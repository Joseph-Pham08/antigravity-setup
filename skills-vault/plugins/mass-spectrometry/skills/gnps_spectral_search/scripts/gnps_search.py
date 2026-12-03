# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

r"""Searches GNPS spectral libraries with fastMASST and annotates the top hits.

Submits an `ms_peaks_v1` MS2 peak list to the GNPS2 fastMASST API (Wang et al.,
Nat. Biotechnol. 2016), drops opposite-polarity matches and annotates the top
hits sequentially via the GNPS2 `/gnpsspectrum` endpoint.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = ["polite-http>=0.1.4"]
# ///

import argparse
from collections.abc import Sequence
import datetime
import json
import math
import os
import re
import sys
import tempfile
import time
from typing import Any, NoReturn
import urllib.parse

import polite_http
from polite_http import http_client

# Retries per HTTP request (polite_http default: 7, backoff up to 180 s).
_HTTP_MAX_RETRIES = 2
_HTTP_BACKOFF_MAX_S = 15.0
_MAX_CONSECUTIVE_ANNOTATION_FAILURES = 3

# Neither API publishes a rate limit; conservative client-side limits.
_FASST_BASE_URL = "https://api.fasst.gnps2.org"
_GNPS_BASE_URL = "https://external.gnps2.org"
_FASST_QPS = 2.0
_GNPS_QPS = 1.0
_FASST_CLIENT = http_client.HttpClient(
    _FASST_BASE_URL,
    qps=_FASST_QPS,
    max_retries=_HTTP_MAX_RETRIES,
    backoff_max=_HTTP_BACKOFF_MAX_S,
)
_GNPS_CLIENT = http_client.HttpClient(
    _GNPS_BASE_URL,
    qps=_GNPS_QPS,
    max_retries=_HTTP_MAX_RETRIES,
    backoff_max=_HTTP_BACKOFF_MAX_S,
)
_HTTP_ERRORS = (http_client.HttpError, OSError, json.JSONDecodeError)

_TAG = "gnps-spectral-search"
_DATABASE = "GNPS"
_POLL_INTERVAL_S = 1.5
# CLI `yes`/`no` -> fastMASST API `Yes`/`No` (`analog` and `cache` fields).
_YES_NO_API = {"yes": "Yes", "no": "No"}
# Cosine tie tolerance for counting matches cut by --max_results; absorbs only
# float noise (fastMASST cosines have 2 decimals).
_COSINE_TIE_TOL = 1e-9
# fastMASST in-progress (`RUNNING` live; the rest are Celery states) and
# success states; anything else fails.
_FASST_IN_PROGRESS = frozenset({"PENDING", "STARTED", "RETRY", "RUNNING"})
_FASST_DONE = "COMPLETED"
# GNPS annotation `create_time` format, e.g. "2014-02-04 17:56:43.0".
_GNPS_TIME_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
# A single-component Hill-style formula layer (no '.', no multiplier).
_SINGLE_FORMULA_RE = re.compile(r"(?:[A-Z][a-z]?\d*)+")
# Charge layer of a single-component InChI, e.g. 'q+1', 'q-2'.
_INCHI_CHARGE_RE = re.compile(r"q([+-])(\d+)")
# Trailing charge sign of a bracketed adduct, e.g. '[M+H]+', '[M+2H]2+',
# '[M-H]-'. Unbracketed spellings such as 'M+H' carry no polarity.
_ADDUCT_POLARITY_RE = re.compile(r"\]\d*([+-])$")
# HOW_TO_FIX for a rejected out-of-range value the caller gave.
_REJECTED_VALUE_FIX = (
    "Report the rejected value as given; never change its sign or magnitude; "
    "rerun only with a valid value from the measurement metadata or the "
    "user's request, or report it as missing or invalid."
)


# --- canonical: ms_peaks_v1 reader v3 (keep byte-identical across skills) ---
def _fail_loudly(
    error_type: str,
    what_was_received: str,
    why_rejected: str,
    how_to_fix: str,
) -> NoReturn:
  """Print a loud, structured validation error to stderr and exit with code 2."""
  sys.stderr.write(
      f"ERROR_TYPE: {error_type}\n"
      f"WHAT_WAS_RECEIVED: {what_was_received}\n"
      f"WHY_REJECTED: {why_rejected}\n"
      f"HOW_TO_FIX: {how_to_fix}\n"
  )
  sys.exit(2)


def _load_ms_peaks_v1(path: str) -> list[dict[str, float]]:
  """Load and strictly validate an `ms_peaks_v1` MS2 spectrum JSON file.

  Contract:
    * a JSON object with `schema_version == "ms_peaks_v1"`;
    * `ms_level` is the integer 2 — this tool is MS2-only, so MS1
      spectra (or a missing / non-integer level) are rejected loudly;
    * `peaks` is a non-empty list of objects with exactly the keys `mz` and
      `intensity` (numbers), finite values, `mz > 0`, `intensity >= 0`, at
      least one `intensity > 0`, sorted by strictly ascending m/z. Other
      top-level keys are ignored.

  Args:
    path: Path of the `ms_peaks_v1` JSON file.

  Returns:
    The validated peaks as `[{"mz": float, "intensity": float}, ...]`.
    Any contract violation exits with code 2 and a structured message.
  """
  if not os.path.isfile(path):
    _fail_loudly(
        error_type="MISSING_PEAKS_FILE",
        what_was_received=f"peaks file path {path!r}",
        why_rejected="The peaks JSON file does not exist or is not a file.",
        how_to_fix=(
            "Pass the path of an existing `ms_peaks_v1` JSON file (convert "
            "other peak-list formats to `ms_peaks_v1` first)."
        ),
    )
  try:
    with open(path, "r", encoding="utf-8-sig") as f:
      data = json.load(f)
  # ValueError covers JSONDecodeError, UnicodeDecodeError and integer
  # literals beyond Python's int-conversion limit; RecursionError covers
  # deeply nested arrays.
  except (OSError, ValueError, RecursionError) as exc:
    _fail_loudly(
        error_type="INVALID_PEAKS_JSON",
        what_was_received=f"peaks file {path!r} ({exc})",
        why_rejected="The file could not be read and parsed as JSON.",
        how_to_fix="Pass a valid `ms_peaks_v1` JSON file.",
    )
  if not isinstance(data, dict):
    _fail_loudly(
        error_type="INVALID_PEAKS_SCHEMA",
        what_was_received=(
            f"JSON root of type {type(data).__name__} in {path!r}"
        ),
        why_rejected="Expected a JSON object conforming to `ms_peaks_v1`.",
        how_to_fix=(
            "Pass a JSON object with `schema_version`, `ms_level` and `peaks`."
        ),
    )
  if data.get("schema_version") != "ms_peaks_v1":
    _fail_loudly(
        error_type="INVALID_PEAKS_SCHEMA",
        what_was_received=(
            f"schema_version={data.get('schema_version')!r} in {path!r}"
        ),
        why_rejected='The file must declare `schema_version: "ms_peaks_v1"`.',
        how_to_fix=(
            'Write the peak list as `{"schema_version": "ms_peaks_v1", '
            '"ms_level": 2, "peaks": [{"mz": ..., "intensity": ...}]}`.'
        ),
    )
  ms_level = data.get("ms_level")
  if type(ms_level) is not int or ms_level != 2:  # rejects bool and 2.0
    _fail_loudly(
        error_type="UNSUPPORTED_MS1_SPECTRUM",
        what_was_received=f"ms_level={ms_level!r} in {path!r}",
        why_rejected=(
            "Only MS2 (tandem MS/MS fragment) spectra are supported, declared "
            "as the integer `ms_level: 2`. MS1-only workflows are out of "
            "scope, and a missing or non-integer level is not assumed to be 2."
        ),
        how_to_fix=(
            "Provide an MS2 fragment spectrum declared as `ms_level: 2`. Do "
            "not relabel an MS1 spectrum or a spectrum of unknown level."
        ),
    )
  raw_peaks = data.get("peaks")
  if not isinstance(raw_peaks, list) or not raw_peaks:
    _fail_loudly(
        error_type="EMPTY_PEAKS_LIST",
        what_was_received=f"peaks={raw_peaks!r} in {path!r}",
        why_rejected="`peaks` must be a non-empty list of MS2 fragment peaks.",
        how_to_fix="Provide a spectrum with at least one fragment peak.",
    )
  peaks: list[dict[str, float]] = []
  for idx, p in enumerate(raw_peaks):
    if (
        not isinstance(p, dict)
        or set(p) != {"mz", "intensity"}
        or not isinstance(p.get("mz"), (int, float))
        or not isinstance(p.get("intensity"), (int, float))
        or isinstance(p.get("mz"), bool)
        or isinstance(p.get("intensity"), bool)
    ):
      _fail_loudly(
          error_type="INVALID_PEAKS_SCHEMA",
          what_was_received=f"peaks[{idx}]={p!r} in {path!r}",
          why_rejected=(
              "Each peak must be exactly `{'mz': number, 'intensity': number}`"
              " (no other keys)."
          ),
          how_to_fix=(
              "Provide numeric `mz` and `intensity` for every peak and no "
              "other keys."
          ),
      )
    try:
      mz = float(p["mz"])
      intensity = float(p["intensity"])
    except OverflowError:  # An integer literal beyond the float range.
      _fail_loudly(
          error_type="INVALID_PEAKS_SCHEMA",
          what_was_received=f"peaks[{idx}] in {path!r}",
          why_rejected=(
              "A peak value is an integer too large for a floating-point "
              "number; peak values must be finite."
          ),
          how_to_fix=(
              "Remove non-finite, non-positive m/z or negative intensities."
          ),
      )
    if (
        not math.isfinite(mz)
        or not math.isfinite(intensity)
        or mz <= 0
        or intensity < 0
    ):
      _fail_loudly(
          error_type="INVALID_PEAKS_SCHEMA",
          what_was_received=(
              f"peaks[{idx}]={{'mz': {mz}, 'intensity': {intensity}}} in"
              f" {path!r}"
          ),
          why_rejected=(
              "Peak values must be finite with `mz > 0` and `intensity >= 0`."
          ),
          how_to_fix=(
              "Remove non-finite, non-positive m/z or negative intensities."
          ),
      )
    if peaks and mz <= peaks[-1]["mz"]:
      _fail_loudly(
          error_type="UNSORTED_PEAKS_INPUT",
          what_was_received=(
              f"peaks[{idx - 1}].mz={peaks[-1]['mz']} followed by "
              f"peaks[{idx}].mz={mz} in {path!r}"
          ),
          why_rejected="Peaks must be sorted by strictly ascending m/z.",
          how_to_fix=(
              "Provide peaks sorted by strictly ascending m/z with no "
              "duplicate m/z values (merge duplicates with a spectrum "
              "preprocessing tool)."
          ),
      )
    peaks.append({"mz": mz, "intensity": intensity})
  if not any(p["intensity"] > 0 for p in peaks):
    _fail_loudly(
        error_type="EMPTY_PEAKS_LIST",
        what_was_received=(
            f"{len(peaks)} peaks, all with intensity 0 in {path!r}"
        ),
        why_rejected="At least one peak must have a positive intensity.",
        how_to_fix="Provide a spectrum with non-zero fragment intensities.",
    )
  return peaks


# --- end canonical: ms_peaks_v1 reader v3 ---


def _float_or_none(val: Any) -> float | None:
  """Parses a GNPS value as a finite float, else None."""
  try:
    value = float(val)
  except (TypeError, ValueError):
    return None
  return value if math.isfinite(value) else None


def _clean_str(val: Any) -> str:
  """Returns a stripped string; None, 'N/A'/'NA' (any case) and whitespace yield ''."""
  if val is None:
    return ""
  text = str(val).strip()
  return "" if text.upper() in ("N/A", "NA") else text


def _normalise_inchi(inchi: str) -> str:
  """Strips surrounding quotes and adds the `InChI=` prefix GNPS often omits."""
  cleaned = inchi.strip().strip('"').strip()
  if not cleaned or cleaned.upper() in ("N/A", "NA"):
    return ""
  if cleaned.startswith(("1S/", "1/")):
    return "InChI=" + cleaned
  return cleaned


def _adduct_polarity(adduct: str) -> str | None:
  """Returns 'positive'/'negative' from a bracketed adduct's sign, else None."""
  match = _ADDUCT_POLARITY_RE.search(adduct.strip())
  if match is None:
    return None
  return "positive" if match.group(1) == "+" else "negative"


def _normalise_ion_mode(raw: str, spectrum_id: str) -> str | None:
  """Maps a GNPS `Ion_Mode` to 'positive'/'negative' (case-insensitive).

  Returns None; an unrecognised non-empty value also warns on stderr.
  """
  value = raw.lower()
  if value in ("positive", "negative"):
    return value
  if value:
    sys.stderr.write(
        f"[{_TAG}] WARNING: unrecognised GNPS Ion_Mode {raw!r} for "
        f"{spectrum_id or 'a hit without accession'}; ion_mode set to null.\n"
    )
  return None


def _formula_from_inchi(inchi: str) -> str:
  """Returns the species formula from a standard InChI's formula/charge layers.

  Only a v1 single-component formula layer without `/p` or `/i` layers (and no
  fixed-H `/q`/`/p` sublayer) qualifies; a `/q` charge is appended RDKit-style
  ('C5H14NO+', 'Ca+2'). Otherwise (salts, isotopes, malformed) returns ''.
  """
  layers = inchi.split("/")
  if len(layers) < 2 or layers[0] not in ("InChI=1S", "InChI=1"):
    return ""
  main_layers = []
  fixed_h_layers = []
  in_fixed_h = False
  for layer in layers[2:]:
    if layer.startswith("f"):
      in_fixed_h = True
    elif in_fixed_h:
      fixed_h_layers.append(layer)
    else:
      main_layers.append(layer)
  if any(layer.startswith(("p", "i")) for layer in main_layers):
    return ""
  if any(layer.startswith(("p", "q")) for layer in fixed_h_layers):
    return ""
  formula = layers[1].strip()
  if not _SINGLE_FORMULA_RE.fullmatch(formula):
    return ""
  charge_layers = [layer for layer in main_layers if layer.startswith("q")]
  if not charge_layers:
    return formula
  match = _INCHI_CHARGE_RE.fullmatch(charge_layers[0])
  if len(charge_layers) > 1 or match is None:
    return ""
  sign, magnitude = match.group(1), int(match.group(2))
  if magnitude == 0:
    return formula
  return formula + sign + (str(magnitude) if magnitude > 1 else "")


def _latest_annotation(
    annotations: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
  """Selects the current GNPS annotation (latest `create_time`).

  `/gnpsspectrum` lists annotations unordered (e.g. CCMSLIB00000004610).
  Returns `(annotation, None)`, or `(None, error)` if a date is unparsable.
  """
  if len(annotations) == 1:
    return annotations[0], None
  dated = []
  for annot in annotations:
    try:
      dated.append((
          datetime.datetime.strptime(
              str(annot.get("create_time")), _GNPS_TIME_FORMAT
          ),
          annot,
      ))
    except ValueError:
      return None, (
          f"annotation create_time {annot.get('create_time')!r} is not "
          f"'{_GNPS_TIME_FORMAT}'; cannot tell which of "
          f"{len(annotations)} annotations is current"
      )
  return max(dated, key=lambda pair: pair[0])[1], None


def search_fastmasst(
    *,
    peaks: Sequence[dict[str, float]],
    precursor_mz: float,
    precursor_charge: int,
    library: str,
    precursor_tolerance_da: float,
    fragment_tolerance_da: float,
    min_cosine: float,
    analog: str,
    lower_delta: float | None,
    upper_delta: float | None,
    cache: str,
    poll_interval_s: float,
    task_timeout_s: float,
    request_timeout_s: float,
) -> list[dict[str, Any]]:
  """Submits MS2 peaks to fastMASST, polls the task and returns result rows.

  Sends abs(precursor_charge) (GNPS stores |charge|); the analog window is sent
  only with analog 'yes'. Raises RuntimeError on HTTP, task or schema errors
  and ValueError on an inconsistent analog window.
  """
  window = (lower_delta, upper_delta)
  if (analog == "yes" and None in window) or (
      analog == "no" and window != (None, None)
  ):
    raise ValueError(
        "lower_delta and upper_delta are required with analog 'yes' and must "
        f"be None with analog 'no' (got analog={analog!r}, "
        f"lower_delta={lower_delta!r}, upper_delta={upper_delta!r})"
    )
  query_spectrum = json.dumps({
      "precursor_mz": precursor_mz,
      "precursor_charge": abs(precursor_charge),
      "peaks": [[p["mz"], p["intensity"]] for p in peaks],
  })
  payload = {
      "library": library,
      "usi": None,
      "query_spectrum": query_spectrum,
      "analog": _YES_NO_API[analog],
      "pm_tolerance": precursor_tolerance_da,
      "fragment_tolerance": fragment_tolerance_da,
      "cosine_threshold": min_cosine,
      "cache": _YES_NO_API[cache],
  }
  if analog == "yes":
    payload["lower_delta"] = lower_delta
    payload["upper_delta"] = upper_delta
  sys.stderr.write(f"[{_TAG}] Submitting fastMASST search ({library}).\n")

  try:
    resp = _FASST_CLIENT.fetch_json(
        "/search",
        method="POST",
        json_body=payload,
        timeout=request_timeout_s,
    )
  except _HTTP_ERRORS as exc:
    raise RuntimeError(f"Error submitting fastMASST search: {exc}") from exc

  task_id = resp.get("id") if isinstance(resp, dict) else None
  if not isinstance(task_id, str) or not task_id.strip():
    raise RuntimeError(
        f"Unexpected fastMASST response (no task id): {resp!r:.200}"
    )
  quoted_id = urllib.parse.quote(task_id, safe="")
  start_time = time.monotonic()
  status_url = f"/search/status/{quoted_id}"
  completed = False

  while time.monotonic() - start_time < task_timeout_s:
    time.sleep(poll_interval_s)
    try:
      status_data = _FASST_CLIENT.fetch_json(
          status_url, timeout=request_timeout_s
      )
    except _HTTP_ERRORS as exc:
      raise RuntimeError(f"Error during fastMASST status check: {exc}") from exc

    if not isinstance(status_data, dict):
      raise RuntimeError(
          f"Unexpected fastMASST status response: {status_data!r:.200}"
      )
    status = status_data.get("status")
    if status == _FASST_DONE:
      completed = True
      break
    if status not in _FASST_IN_PROGRESS:
      # FAILURE carries a terse `error` (e.g. "'Delta Mass'" for an unknown
      # --library); any other state is unexpected. Report it verbatim.
      hint = (
          f" (check that --library {library!r} is a valid fastMASST library)"
          if status == "FAILURE"
          else ""
      )
      raise RuntimeError(f"fastMASST search failed: {status_data!r:.300}{hint}")

  if not completed:
    raise RuntimeError(
        f"fastMASST search timed out after {task_timeout_s:.1f}s "
        "(--task_timeout_s)"
    )

  result_url = f"/search/result/{quoted_id}"
  try:
    result_data = _FASST_CLIENT.fetch_json(
        result_url, timeout=request_timeout_s
    )
  except _HTTP_ERRORS as exc:
    raise RuntimeError(f"Error fetching fastMASST results: {exc}") from exc

  rows = result_data.get("results") if isinstance(result_data, dict) else None
  if not isinstance(rows, list):
    raise RuntimeError(
        "Unexpected fastMASST result format (expected a dict with a "
        f"'results' list): {type(result_data).__name__} {result_data!r:.200}"
    )
  for row in rows:
    if (
        not isinstance(row, dict)
        or _float_or_none(row.get("Cosine")) is None
        or _float_or_none(row.get("Matching Peaks")) is None
    ):
      raise RuntimeError(
          "Unexpected fastMASST result row (expected finite numeric 'Cosine' "
          f"and 'Matching Peaks'): {row!r:.200}"
      )
  return rows


def _gnpsspectrum_path(spectrum_id: str) -> str:
  """Returns the GNPS2 `/gnpsspectrum` path (with query) for an accession."""
  return f"/gnpsspectrum?{urllib.parse.urlencode({'SpectrumID': spectrum_id})}"


def fetch_spectra_sequential(
    spectrum_ids: Sequence[str],
    request_timeout_s: float,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
  """Fetches GNPS `/gnpsspectrum` records one by one (1 request/s).

  Returns `(records, errors)` keyed by accession; duplicates are fetched once.
  """
  records: dict[str, dict[str, Any]] = {}
  errors: dict[str, str] = {}
  consecutive_failures = 0
  last_error = ""
  for sid in dict.fromkeys(spectrum_ids):
    if consecutive_failures >= _MAX_CONSECUTIVE_ANNOTATION_FAILURES:
      errors[sid] = (
          f"Skipped after {_MAX_CONSECUTIVE_ANNOTATION_FAILURES} consecutive "
          f"/gnpsspectrum failures (last error: {last_error})"
      )
      continue
    try:
      data = _GNPS_CLIENT.fetch_json(
          _gnpsspectrum_path(sid), timeout=request_timeout_s
      )
    except _HTTP_ERRORS as exc:
      last_error = f"Could not fetch spectrum {sid}: {exc}"
    else:
      if isinstance(data, dict):
        records[sid] = data
        consecutive_failures = 0
        continue
      last_error = f"Unexpected /gnpsspectrum response for {sid}: {data!r:.200}"
    errors[sid] = last_error
    consecutive_failures += 1
    aborting = consecutive_failures == _MAX_CONSECUTIVE_ANNOTATION_FAILURES
    suffix = "; aborting remaining /gnpsspectrum fetches." if aborting else ""
    sys.stderr.write(
        f"[{_TAG}] WARNING: could not fetch the library annotation of "
        f"{sid}: {last_error}{suffix}\n"
    )
  return records, errors


def _normalise_hit(
    row: dict[str, Any],
    spec_details: dict[str, Any] | None,
) -> tuple[dict[str, Any], str | None]:
  """Maps a fastMASST row and its `/gnpsspectrum` record to an output hit.

  The current annotation is authoritative; fastMASST `CompoundName`/`Adduct`
  fill only empty values. Returns `(hit, annotation_error)`.
  """
  spectrum_id = _clean_str(row.get("GNPSLibraryAccession"))
  compound_name = _clean_str(row.get("CompoundName"))
  adduct = _clean_str(row.get("Adduct"))
  smiles = inchi = formula = instrument = ""
  ion_mode = None
  library_precursor_mz = None

  annotations = (spec_details or {}).get("annotations")
  annot_dicts = (
      [a for a in annotations if isinstance(a, dict)]
      if isinstance(annotations, list)
      else []
  )
  annot, annotation_error = (
      _latest_annotation(annot_dicts) if annot_dicts else (None, None)
  )
  if spec_details is not None and not annot_dicts:
    annotation_error = "/gnpsspectrum returned no annotations"
  if annot is not None:
    compound_name = _clean_str(annot.get("Compound_Name")) or compound_name
    adduct = _clean_str(annot.get("Adduct")) or adduct
    smiles = _clean_str(annot.get("Smiles"))
    inchi = _normalise_inchi(_clean_str(annot.get("INCHI")))
    formula = _clean_str(annot.get("MolecularFormula")) or _clean_str(
        annot.get("Formula")
    )
    instrument = _clean_str(annot.get("Instrument"))
    ion_mode = _normalise_ion_mode(
        _clean_str(annot.get("Ion_Mode")), spectrum_id
    )
    library_precursor_mz = _float_or_none(annot.get("Precursor_MZ"))
  if not formula:
    # GNPS records rarely carry a formula; read the InChI formula layer.
    formula = _formula_from_inchi(inchi)
  source_url = None
  if spectrum_id:
    source_url = _GNPS_BASE_URL + _gnpsspectrum_path(spectrum_id)

  hit = {
      "compound_name": compound_name,
      "smiles": smiles,
      "inchi": inchi,
      "formula": formula,
      "adduct": adduct,
      "instrument": instrument,
      "ion_mode": ion_mode,
      "library_precursor_mz": library_precursor_mz,
      "spectrum_id": spectrum_id,
      "usi": _clean_str(row.get("USI")),
      "dataset": _clean_str(row.get("Dataset")),
      "cosine_score": float(row["Cosine"]),
      "matched_peaks": int(float(row["Matching Peaks"])),
      "delta_mass": _float_or_none(row.get("Delta Mass")),
      "source_database": _DATABASE,
      "source_url": source_url,
  }
  return hit, annotation_error


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose usage errors print an ERROR_TYPE block (exit 2)."""

  def error(self, message: str) -> NoReturn:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=message,
        why_rejected=(
            "A flag is missing, unknown or abbreviated, or a value has the "
            "wrong type or is not an allowed choice."
        ),
        how_to_fix=(
            "Pass every required flag by full name (see SKILL.md). A value "
            "such as -1e5 or -inf is read as a flag: m/z values, tolerances, "
            "the minimum cosine and timeouts must be numbers > 0, so report "
            "such a value as invalid; never change its sign."
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser (all flags explicit, no defaults)."""
  parser = _ArgumentParser(
      description="Search GNPS libraries via fastMASST and annotate hits.",
      allow_abbrev=False,
  )
  parser.add_argument(
      "--peaks_file", required=True, help="Input ms_peaks_v1 MS2 JSON file."
  )
  parser.add_argument(
      "--precursor_mz",
      required=True,
      type=float,
      help="Observed precursor m/z (> 0).",
  )
  parser.add_argument(
      "--precursor_charge",
      required=True,
      type=int,
      help="Signed non-zero charge; abs() is sent, sign sets polarity.",
  )
  parser.add_argument(
      "--library", required=True, help="fastMASST library, e.g. gnpslibrary."
  )
  parser.add_argument(
      "--precursor_tolerance_da",
      required=True,
      type=float,
      help="Precursor m/z tolerance in Da (> 0).",
  )
  parser.add_argument(
      "--fragment_tolerance_da",
      required=True,
      type=float,
      help="Fragment m/z tolerance in Da (> 0).",
  )
  parser.add_argument(
      "--min_cosine",
      required=True,
      type=float,
      help="Minimum cosine in (0, 1].",
  )
  parser.add_argument(
      "--min_matched_peaks",
      required=True,
      type=int,
      help="Minimum fastMASST matching peaks (>= 1).",
  )
  parser.add_argument(
      "--analog",
      required=True,
      choices=["yes", "no"],
      help="Analog (mass-shifted) search.",
  )
  parser.add_argument(
      "--lower_delta",
      type=float,
      help="Analog window below precursor in Da (>= 0; only --analog yes).",
  )
  parser.add_argument(
      "--upper_delta",
      type=float,
      help="Analog window above precursor in Da (>= 0; only --analog yes).",
  )
  parser.add_argument(
      "--cache",
      required=True,
      choices=["yes", "no"],
      help="Allow fastMASST server-side result cache.",
  )
  parser.add_argument(
      "--max_results",
      required=True,
      type=int,
      help="Maximum hits returned and annotated (>= 1).",
  )
  parser.add_argument(
      "--task_timeout_s",
      required=True,
      type=float,
      help="Seconds to wait for the fastMASST task (> 0).",
  )
  parser.add_argument(
      "--request_timeout_s",
      required=True,
      type=float,
      help="Per-attempt HTTP request timeout in seconds (> 0).",
  )
  parser.add_argument("--output", required=True, help="Output JSON file path.")
  return parser


def _tool_failure(message: str) -> int:
  """Reports a fastMASST/HTTP failure (stderr + stdout manifest); returns 1."""
  sys.stderr.write(f"[{_TAG}] TOOL_FAILURE: {message}\n")
  sys.stdout.write(
      json.dumps({
          "status": "tool_failure",
          "skill": _TAG,
          "output_file": None,
          "error": message,
      })
      + "\n"
  )
  return 1


def _require_writable_output_dir(output: str) -> None:
  """Verifies --output names a file in an existing, writable dir; exit 2."""
  if (
      not output
      or output.endswith(os.sep)
      or (os.altsep is not None and output.endswith(os.altsep))
      or os.path.isdir(output)
  ):
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"--output {output!r}",
        why_rejected=(
            "--output must name a file; it is empty, ends with a path "
            "separator or is an existing directory."
        ),
        how_to_fix=(
            "Pass a file path such as gnps_results.json in an existing "
            "directory."
        ),
    )
  out_dir = os.path.dirname(os.path.abspath(output))
  try:
    if not os.path.isdir(out_dir):
      raise FileNotFoundError(f"no such directory: {out_dir!r}")
    with tempfile.NamedTemporaryFile(dir=out_dir, prefix=".probe_w_"):
      pass
  except OSError as exc:
    _fail_loudly(
        error_type="UNWRITABLE_DIRECTORY",
        what_was_received=f"--output={output!r} ({exc})",
        why_rejected=(
            "The parent directory of --output does not exist or is not "
            "writable; it is not created and no fallback location is assumed."
        ),
        how_to_fix=(
            "Pass an --output file path inside an existing, writable directory."
        ),
    )


def _received(args: argparse.Namespace, *flags: str) -> str:
  """Formats flag values for WHAT_WAS_RECEIVED, e.g. '--a=1, --b=2'."""
  return ", ".join(f"--{flag}={getattr(args, flag)!r}" for flag in flags)


def _validate_args(args: argparse.Namespace) -> None:
  """Rejects inconsistent or out-of-range arguments (exit 2)."""
  # The analog window is required with --analog yes, rejected with --analog no.
  want_window = args.analog == "yes"
  window = {
      "--lower_delta": args.lower_delta,
      "--upper_delta": args.upper_delta,
  }
  bad = [flag for flag, v in window.items() if (v is None) == want_window]
  if bad:
    joined = " and ".join(bad)
    _fail_loudly(
        "INVALID_ARGUMENTS",
        f"--analog yes without {joined}"
        if want_window
        else f"--analog no with {joined}",
        "--lower_delta and --upper_delta (the analog window) are required "
        "with --analog yes and meaningless with --analog no.",
        "Pass both (Da, >= 0) with --analog yes; omit both with --analog no.",
    )
  for flag in (
      "precursor_mz",
      "precursor_tolerance_da",
      "fragment_tolerance_da",
      "min_cosine",
      "lower_delta",
      "upper_delta",
      "task_timeout_s",
      "request_timeout_s",
  ):
    value = getattr(args, flag)
    if value is not None and not math.isfinite(value):
      _fail_loudly(
          error_type="NON_FINITE_ARGUMENT",
          what_was_received=f"--{flag}={value}",
          why_rejected="Numeric arguments must be finite (not nan or inf).",
          how_to_fix=_REJECTED_VALUE_FIX,
      )
  # (is_invalid, ERROR_TYPE, flags, WHY_REJECTED, HOW_TO_FIX), checked in order.
  checks = (
      (
          not args.library.strip(),
          "INVALID_LIBRARY",
          ("library",),
          "The fastMASST library identifier must not be empty.",
          _REJECTED_VALUE_FIX,
      ),
      (
          args.precursor_mz <= 0,
          "INVALID_PRECURSOR_MZ",
          ("precursor_mz",),
          "Precursor m/z must be strictly positive.",
          _REJECTED_VALUE_FIX,
      ),
      (
          args.precursor_charge == 0,
          "INVALID_PRECURSOR_CHARGE",
          ("precursor_charge",),
          "Precursor ion charge cannot be zero.",
          _REJECTED_VALUE_FIX,
      ),
      (
          args.precursor_tolerance_da <= 0 or args.fragment_tolerance_da <= 0,
          "INVALID_TOLERANCE_DA",
          ("precursor_tolerance_da", "fragment_tolerance_da"),
          "Mass tolerances in Daltons must be strictly positive.",
          _REJECTED_VALUE_FIX,
      ),
      (
          not 0.0 < args.min_cosine <= 1.0,
          "INVALID_MIN_COSINE",
          ("min_cosine",),
          "Minimum cosine threshold must be in (0.0, 1.0].",
          _REJECTED_VALUE_FIX,
      ),
      (
          want_window and (args.lower_delta < 0 or args.upper_delta < 0),
          "INVALID_ANALOG_DELTA",
          ("lower_delta", "upper_delta"),
          "The analog window bounds are distances in Da and must be >= 0.",
          _REJECTED_VALUE_FIX,
      ),
      (
          args.min_matched_peaks < 1 or args.max_results < 1,
          "INVALID_COUNT_PARAMETER",
          ("min_matched_peaks", "max_results"),
          "min_matched_peaks and max_results must be >= 1.",
          _REJECTED_VALUE_FIX,
      ),
      (
          args.task_timeout_s <= 0 or args.request_timeout_s <= 0,
          "INVALID_TIMEOUT",
          ("task_timeout_s", "request_timeout_s"),
          "Timeouts must be strictly positive (seconds).",
          _REJECTED_VALUE_FIX,
      ),
  )
  for is_invalid, error_type, flags, why, fix in checks:
    if is_invalid:
      _fail_loudly(error_type, _received(args, *flags), why, fix)


def main(argv: Sequence[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  _validate_args(args)
  # Fail before the slow fastMASST search if the output cannot be written.
  _require_writable_output_dir(args.output)
  peaks = _load_ms_peaks_v1(args.peaks_file)

  # GNPS libraries change and fastMASST exposes no version: time is provenance.
  query_timestamp_utc = datetime.datetime.now(datetime.timezone.utc).isoformat(
      timespec="seconds"
  )
  try:
    raw_matches = search_fastmasst(
        peaks=peaks,
        precursor_mz=args.precursor_mz,
        precursor_charge=args.precursor_charge,
        library=args.library,
        precursor_tolerance_da=args.precursor_tolerance_da,
        fragment_tolerance_da=args.fragment_tolerance_da,
        min_cosine=args.min_cosine,
        analog=args.analog,
        lower_delta=args.lower_delta,
        upper_delta=args.upper_delta,
        cache=args.cache,
        poll_interval_s=_POLL_INTERVAL_S,
        task_timeout_s=args.task_timeout_s,
        request_timeout_s=args.request_timeout_s,
    )
  except RuntimeError as exc:
    return _tool_failure(str(exc))

  # min_cosine re-check is a sanity check (fastMASST applies it server-side).
  # Drop opposite-polarity and low-peak matches, sort by cosine (stable) and
  # truncate BEFORE the one-by-one annotation fetches.
  query_polarity = "positive" if args.precursor_charge > 0 else "negative"
  num_below_min_cosine = 0
  num_opposite_polarity = 0
  num_below_min_matched_peaks = 0
  qualified_matches = []
  for m in raw_matches:
    row_polarity = _adduct_polarity(_clean_str(m.get("Adduct")))
    if float(m["Cosine"]) < args.min_cosine:
      num_below_min_cosine += 1
    elif row_polarity is not None and row_polarity != query_polarity:
      num_opposite_polarity += 1
    elif float(m["Matching Peaks"]) < args.min_matched_peaks:
      num_below_min_matched_peaks += 1
    else:
      qualified_matches.append(m)
  qualified_matches.sort(key=lambda m: float(m["Cosine"]), reverse=True)
  top_matches = qualified_matches[: args.max_results]
  # Matches cut by --max_results that tie with the last reported cosine.
  ties_cut = 0
  if top_matches:
    cutoff = float(top_matches[-1]["Cosine"])
    ties_cut = sum(
        math.isclose(
            float(m["Cosine"]), cutoff, rel_tol=0.0, abs_tol=_COSINE_TIE_TOL
        )
        for m in qualified_matches[args.max_results :]
    )
  if num_opposite_polarity:
    sys.stderr.write(
        f"[{_TAG}] NOTE: {num_opposite_polarity} fastMASST matches have a "
        "library adduct of the opposite polarity and were not reported.\n"
    )

  accessions = [_clean_str(m.get("GNPSLibraryAccession")) for m in top_matches]
  spec_details_map, fetch_errors = fetch_spectra_sequential(
      [a for a in accessions if a], args.request_timeout_s
  )

  hits = []
  for m, accession in zip(top_matches, accessions):
    hit, annotation_error = _normalise_hit(m, spec_details_map.get(accession))
    if not accession:
      # Data-index hits (e.g. `gnpsdata_index`) carry no library accession.
      hit["annotation_status"] = "no_library_accession"
    elif accession in fetch_errors:
      hit["annotation_status"] = "annotation_fetch_failed"
      hit["annotation_error"] = fetch_errors[accession]
    elif annotation_error is not None:
      hit["annotation_status"] = "annotation_ambiguous"
      hit["annotation_error"] = annotation_error
    else:
      hit["annotation_status"] = "library_accession"
    adduct_polarity = _adduct_polarity(hit["adduct"])
    if (
        hit["ion_mode"] is not None
        and adduct_polarity is not None
        and hit["ion_mode"] != adduct_polarity
    ):
      hit_polarity = None
    else:
      hit_polarity = hit["ion_mode"] or adduct_polarity
    hit["polarity_matches_query"] = (
        None if hit_polarity is None else hit_polarity == query_polarity
    )
    hits.append(hit)
  num_without_accession = sum(
      h["annotation_status"] == "no_library_accession" for h in hits
  )
  if num_without_accession:
    sys.stderr.write(
        f"[{_TAG}] WARNING: {num_without_accession}/{len(hits)} hits have no "
        "GNPS library accession (no compound annotation); use an annotated "
        "library such as `gnpslibrary` for identification.\n"
    )

  ion_mode_counts: dict[str, int] = {}
  for hit in hits:
    key = hit["ion_mode"] or "unknown"
    ion_mode_counts[key] = ion_mode_counts.get(key, 0) + 1

  status_str = "success" if hits else "no_matches"
  payload = {
      "computation_metadata": {
          "query_timestamp_utc": query_timestamp_utc,
          "tool_versions": {
              "polite_http": getattr(polite_http, "__version__", "unknown"),
          },
          "parameters_used": {
              "peaks_file": args.peaks_file,
              "precursor_mz": args.precursor_mz,
              "precursor_charge": args.precursor_charge,
              "library": args.library,
              "precursor_tolerance_da": args.precursor_tolerance_da,
              "fragment_tolerance_da": args.fragment_tolerance_da,
              "min_cosine": args.min_cosine,
              "min_matched_peaks": args.min_matched_peaks,
              "analog": args.analog,
              "lower_delta": args.lower_delta,
              "upper_delta": args.upper_delta,
              "cache": args.cache,
              "max_results": args.max_results,
              "task_timeout_s": args.task_timeout_s,
              "request_timeout_s": args.request_timeout_s,
          },
      },
      "status": status_str,
      "database": _DATABASE,
      "query_precursor_mz": args.precursor_mz,
      "query_precursor_charge": args.precursor_charge,
      "match_counts": {
          "fastmasst_matches": len(raw_matches),
          "below_min_cosine": num_below_min_cosine,
          "opposite_polarity": num_opposite_polarity,
          "below_min_matched_peaks": num_below_min_matched_peaks,
          "qualified": len(qualified_matches),
          "truncated_by_max_results": len(qualified_matches) > len(hits),
          "ties_cut_by_max_results": ties_cut,
      },
      "ion_mode_counts": ion_mode_counts,
      "num_hits": len(hits),
      "hits": hits,
  }

  tmp_path = None
  try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=os.path.dirname(os.path.abspath(args.output)),
        prefix=f".{os.path.basename(args.output)}.",
        suffix=".tmp",
        delete=False,
    ) as f:
      tmp_path = f.name
      json.dump(payload, f, indent=2, allow_nan=False)
      f.write("\n")
    # NamedTemporaryFile creates the file with mode 0600. Give it the mode a
    # plain open() would (0666 minus the umask). Python can read the umask only
    # by setting it, so it is set to 0 and restored at once.
    umask = os.umask(0)
    os.umask(umask)
    os.chmod(tmp_path, 0o666 & ~umask)
    os.replace(tmp_path, args.output)
  except (OSError, ValueError) as exc:
    if tmp_path is not None and os.path.exists(tmp_path):
      try:
        os.remove(tmp_path)
      except OSError as cleanup_exc:
        sys.stderr.write(
            f"[{_TAG}] WARNING: could not remove the temporary "
            f"file {tmp_path!r}: {cleanup_exc}\n"
        )
    return _tool_failure(f"could not write --output {args.output!r}: {exc}")

  manifest = {
      "status": status_str,
      "skill": _TAG,
      "output_file": args.output,
      "fastmasst_matches": len(raw_matches),
      "num_hits": len(hits),
      "ion_mode_counts": ion_mode_counts,
      "top_hit": (
          {
              "compound_name": hits[0]["compound_name"],
              "smiles": hits[0]["smiles"],
              "formula": hits[0]["formula"],
              "cosine_score": hits[0]["cosine_score"],
              "matched_peaks": hits[0]["matched_peaks"],
              "spectrum_id": hits[0]["spectrum_id"],
              "annotation_status": hits[0]["annotation_status"],
              "polarity_matches_query": hits[0]["polarity_matches_query"],
          }
          if hits
          else None
      ),
      "jq_hint": (
          "jq '{match_counts, ion_mode_counts, hits: .hits[:5]}' "
          f"{args.output}"
      ),
  }
  sys.stdout.write(json.dumps(manifest) + "\n")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
