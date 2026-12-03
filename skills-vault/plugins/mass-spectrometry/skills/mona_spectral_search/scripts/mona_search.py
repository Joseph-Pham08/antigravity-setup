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

r"""Thin wrapper around MoNA `/rest/spectra/search` + `matchms` CosineHungarian.

Retrieves MoNA spectra in a precursor m/z window (optionally restricted to an
adduct) and scores them locally against the query MS2 spectrum with
`matchms.similarity.CosineHungarian` (Huber et al., JOSS 2020, 5(52), 2411).
MoNA's server-side similarity endpoint is not used: it times out (HTTP 504).
"""

# numpy<2.5: matchms 0.33.1 pulls numba, which uses removed np.row_stack.
# /// script
# requires-python = ">=3.10"
# dependencies = ["polite-http>=0.1.4", "matchms==0.33.1", "numpy>=2.0.0,<2.5"]
# ///

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import datetime
import http.client
import importlib.metadata
import json
import math
import os
import re
import sys
import tempfile
from typing import Any, Final, NoReturn
import urllib.parse

import matchms
import matchms.filtering as ms_filters
from matchms.similarity import CosineHungarian
import numpy as np
from polite_http import http_client

# matchms version pinned in the PEP 723 header above (keep both in sync).
_MATCHMS_PINNED: Final = "0.33.1"

# MoNA publishes no rate limit: 1 QPS, few retries and capped backoff so a
# stalled endpoint fails fast instead of hanging.
_CLIENT = http_client.HttpClient(
    "https://mona.fiehnlab.ucdavis.edu",
    qps=1.0,
    max_retries=2,
    backoff_max=15.0,
)

_TAG = "mona-spectral-search"
_DATABASE = "MoNA"
# Records per request. It changes only the number of requests, not which
# records are retrieved (the cap is --max_library_spectra).
_PAGE_SIZE = 50

# Fiehn canonical adduct name (first entry; Fiehn lab ESI adduct table) -> the
# MoNA `precursor type` spellings queried for it (one query each; MoNA times
# out on `or`-joined filters). MassBank writes [M+HCOO]-, [M+CH3COO]-,
# [M-H2O+H]+; GNPS omits brackets and charge (`M+H`). The alternatives of the
# common adducts were checked against `/rest/metaData/values?name=precursor
# type` on 2026-11-06 (zero-record spellings omitted); the rest follow the same
# conventions. The list is not exhaustive: rare or malformed spellings (e.g.
# `[M-H20-H]-`) and MoNA's computed `[M+HAc-H]-` (added next to original
# `[M+CH3COO]-` records, so it would repeat ids) are not queried and are found
# only by the fallback. Other adducts are rejected.
_MONA_PRECURSOR_TYPE_SPELLINGS: dict[str, tuple[str, ...]] = {
    # Positive mode, multiply charged.
    "[M+3H]3+": ("[M+3H]3+", "M+3H"),
    "[M+2H+Na]3+": ("[M+2H+Na]3+", "M+2H+Na"),
    "[M+H+2Na]3+": ("[M+H+2Na]3+", "M+H+2Na"),
    "[M+3Na]3+": ("[M+3Na]3+", "M+3Na"),
    "[M+2H]2+": ("[M+2H]2+", "M+2H"),
    "[M+H+NH4]2+": ("[M+H+NH4]2+", "M+H+NH4"),
    "[M+H+Na]2+": ("[M+H+Na]2+", "M+H+Na"),
    "[M+H+K]2+": ("[M+H+K]2+", "M+H+K"),
    "[M+ACN+2H]2+": ("[M+ACN+2H]2+", "M+ACN+2H"),
    "[M+2Na]2+": ("[M+2Na]2+", "M+2Na"),
    "[M+2ACN+2H]2+": ("[M+2ACN+2H]2+", "M+2ACN+2H"),
    "[M+3ACN+2H]2+": ("[M+3ACN+2H]2+", "M+3ACN+2H"),
    # Positive mode, singly charged.
    "[M+H]+": ("[M+H]+", "M+H"),
    "[M+NH4]+": ("[M+NH4]+", "M+NH4"),
    "[M+Na]+": ("[M+Na]+", "M+Na"),
    "[M+CH3OH+H]+": ("[M+CH3OH+H]+", "M+CH3OH+H"),
    "[M+K]+": ("[M+K]+", "M+K"),
    "[M+ACN+H]+": ("[M+ACN+H]+", "M+ACN+H"),
    "[M+2Na-H]+": ("[M+2Na-H]+", "[M-H+2Na]+", "M+2Na-H"),
    "[M+IsoProp+H]+": ("[M+IsoProp+H]+", "M+IsoProp+H"),
    "[M+ACN+Na]+": ("[M+ACN+Na]+", "M+ACN+Na"),
    "[M+2K-H]+": ("[M+2K-H]+", "[M-H+2K]+", "M+2K-H"),
    "[M+DMSO+H]+": ("[M+DMSO+H]+", "M+DMSO+H"),
    "[M+2ACN+H]+": ("[M+2ACN+H]+", "M+2ACN+H"),
    "[2M+H]+": ("[2M+H]+", "2M+H"),
    "[2M+NH4]+": ("[2M+NH4]+", "2M+NH4"),
    "[2M+Na]+": ("[2M+Na]+", "2M+Na"),
    "[2M+K]+": ("[2M+K]+", "2M+K"),
    "[2M+ACN+H]+": ("[2M+ACN+H]+", "2M+ACN+H"),
    "[2M+ACN+Na]+": ("[2M+ACN+Na]+", "2M+ACN+Na"),
    "[M+H-H2O]+": ("[M+H-H2O]+", "[M-H2O+H]+", "M+H-H2O", "M-H2O+H"),
    "[M+H-2H2O]+": ("[M+H-2H2O]+", "[M-2H2O+H]+"),
    "[M]+": ("[M]+", "M+"),
    # Negative mode.
    "[M-3H]3-": ("[M-3H]3-", "M-3H"),
    "[M-2H]2-": ("[M-2H]2-", "M-2H"),
    "[M-H2O-H]-": ("[M-H2O-H]-", "[M-H-H2O]-"),
    "[M-H]-": ("[M-H]-", "[M-H]1-", "M-H"),
    "[M+Na-2H]-": ("[M+Na-2H]-", "[M-2H+Na]-", "M+Na-2H"),
    "[M+Cl]-": ("[M+Cl]-", "M+Cl"),
    "[M+K-2H]-": ("[M+K-2H]-", "[M-2H+K]-", "M+K-2H"),
    "[M+FA-H]-": ("[M+FA-H]-", "[M+HCOO]-", "[M+FA]-"),
    "[M+Hac-H]-": (
        "[M+Hac-H]-",
        "[M+CH3COO]-",
        "[M+CH3COOH-H]-",
        "[M+C2H4O2-H]-",
    ),
    "[M+Br]-": ("[M+Br]-", "M+Br"),
    "[M+TFA-H]-": ("[M+TFA-H]-", "M+TFA-H"),
    "[2M-H]-": ("[2M-H]-", "2M-H"),
    "[2M+FA-H]-": ("[2M+FA-H]-",),
    "[2M+Hac-H]-": ("[2M+Hac-H]-",),
    "[3M-H]-": ("[3M-H]-", "3M-H"),
    "[M]-": ("[M]-",),
}

# Every accepted `--adduct` string -> Fiehn canonical name (unique; tested).
_ADDUCT_BY_SPELLING: dict[str, str] = {
    spelling: adduct
    for adduct, spellings in _MONA_PRECURSOR_TYPE_SPELLINGS.items()
    for spelling in spellings
}


def _precursor_type_polarity(precursor_type: str) -> str | None:
  """Returns 'positive' / 'negative' for a MoNA `precursor type`, or None.

  Uses the trailing charge sign, else looks up unbracketed GNPS spellings.
  """
  pt = precursor_type.strip()
  if pt.endswith("+"):
    return "positive"
  if pt.endswith("-"):
    return "negative"
  for adduct, spellings in _MONA_PRECURSOR_TYPE_SPELLINGS.items():
    if pt.lower() in (s.lower() for s in spellings):
      return "positive" if adduct.endswith("+") else "negative"
  return None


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


def parse_mona_peaks(spectrum_string: str) -> list[dict[str, float]]:
  """Parses a MoNA 'mz:intensity' string into peaks sorted by m/z.

  Duplicate m/z values are kept; zero-intensity peaks are dropped. Raises
  ValueError on malformed tokens, non-finite values, m/z <= 0 or intensity < 0.
  """
  if not spectrum_string or not spectrum_string.strip():
    return []

  peaks: list[dict[str, float]] = []
  for token in spectrum_string.strip().split():
    parts = token.split(":")
    if len(parts) != 2:
      raise ValueError(
          f"Malformed peak token {token!r}: expected 'mz:intensity' format"
      )
    try:
      mz = float(parts[0])
      intensity = float(parts[1])
    except ValueError as exc:
      raise ValueError(
          f"Non-numeric peak token {token!r}: could not parse as floats"
      ) from exc
    if (
        not math.isfinite(mz)
        or not math.isfinite(intensity)
        or mz <= 0
        or intensity < 0
    ):
      raise ValueError(
          f"Invalid peak token {token!r}: values must be finite with m/z > 0 "
          "and intensity >= 0"
      )
    if intensity > 0:
      peaks.append({"mz": mz, "intensity": intensity})

  peaks.sort(key=lambda p: p["mz"])
  return peaks


# Library peaks closer than this are reported as duplicate m/z (informational;
# scored unchanged). MoNA peak strings carry at most ~6 decimals.
_DUPLICATE_MZ_TOLERANCE_DA = 1e-6


def _has_duplicate_mz(peaks: Sequence[dict[str, float]]) -> bool:
  """Returns True if two adjacent m/z-sorted peaks share an m/z."""
  return any(
      b["mz"] - a["mz"] <= _DUPLICATE_MZ_TOLERANCE_DA
      for a, b in zip(peaks, peaks[1:])
  )


def ppm_to_da(precursor_mz: float, tolerance_ppm: float) -> float:
  """Converts a ppm tolerance to a half-width in Da at precursor_mz."""
  return precursor_mz * tolerance_ppm * 1e-6


def precursor_window_bounds(
    precursor_mz: float, precursor_tolerance_ppm: float
) -> tuple[float, float]:
  """Returns the (lo, hi) precursor m/z window in Da."""
  tol_da = ppm_to_da(precursor_mz, precursor_tolerance_ppm)
  return precursor_mz - tol_da, precursor_mz + tol_da


def _power_of_ten_boundaries(lo: float, hi: float) -> list[int]:
  """Returns the powers of ten 10**k (k >= 1) with lo < 10**k <= hi.

  There the integer digit count changes, so string order diverges from numeric.
  """
  boundaries: list[int] = []
  b = 10
  while b <= lo:
    b *= 10
  # `<=`: a window ending exactly at 10**k must also be split; as one range
  # ("99.99..." to "100.0...") it would match nothing as strings.
  while b <= hi:
    boundaries.append(b)
    b *= 10
  return boundaries


# Server-side query bounds are written with 6 decimals. This half-width is
# added to the client-side numeric window check (a record at a rounded bound
# is kept) and is the gap below 10**k where a split lower sub-range ends.
_WINDOW_ROUNDING_TOLERANCE_DA = 1e-6


def build_precursor_window_queries(
    *,
    precursor_mz: float,
    precursor_tolerance_ppm: float,
    mona_precursor_type: str | None,
) -> list[str]:
  """Builds one MoNA Spring Filter query per precursor window sub-range.

  MoNA compares `metaData.value` as strings, so a window crossing 10**k
  matches nothing as one range; it is split at each boundary (not `or`-joined:
  MoNA times out with HTTP 504). String ranges can also leak numerically
  distant values (observed: "999.8" for "99.95".."99.999999"); the caller
  drops those numerically. No `ionization mode` clause: a third EXISTS join
  causes timeouts, so ion mode is checked client-side.
  """
  lo, hi = precursor_window_bounds(precursor_mz, precursor_tolerance_ppm)
  # Strict `>` / `<` only: MoNA rejects `>=` with HTTP 400. A library
  # precursor m/z exactly equal to 10**k is therefore not retrieved.
  segments: list[tuple[float, float]] = []
  seg_lo = lo
  for b in _power_of_ten_boundaries(lo, hi):
    segments.append((seg_lo, b - _WINDOW_ROUNDING_TOLERANCE_DA))
    seg_lo = float(b)
  segments.append((seg_lo, hi))
  filter_clause = ""
  if mona_precursor_type:
    clean = mona_precursor_type.strip().replace("'", "")
    filter_clause = (
        " and exists(metaData.name:'precursor type' and "
        f"metaData.value:'{clean}')"
    )
  return [
      f"exists(metaData.name:'precursor m/z' and metaData.value>{start:.6f} "
      f"and metaData.value<{end:.6f}){filter_clause}"
      for start, end in segments
  ]


def _record_polarity(meta: Any) -> str | None:
  """Returns 'positive' / 'negative' for a MoNA record's metaData, or None.

  MoNA can store several `ionization mode` entries, some without a polarity
  (e.g. `ESI` followed by `positive`, or `N/A`). All entries are read and only
  `positive` / `negative` (case ignored) count. If exactly one polarity
  remains, it is used; otherwise the `precursor type` charge sign decides.
  None means the polarity cannot be determined.
  """
  if not isinstance(meta, list):
    return None
  modes = {
      str(entry.get("value", "")).strip().lower()
      for entry in meta
      if isinstance(entry, dict)
      and isinstance(entry.get("name"), str)
      and entry["name"].lower() == "ionization mode"
  } & {"positive", "negative"}
  if len(modes) == 1:
    return modes.pop()
  prec_type = extract_metadata(meta, "precursor type")
  return None if prec_type is None else _precursor_type_polarity(prec_type)


def _record_matches_ion_mode(record: dict[str, Any], ion_mode: str) -> bool:
  """Client-side ion mode check on a retrieved MoNA record.

  Uses `_record_polarity`; records with no determinable polarity are kept.
  """
  if ion_mode == "any":
    return True
  polarity = _record_polarity(record.get("metaData", []))
  return polarity is None or polarity == ion_mode


# A MoNA `ms level` value that names a numeric MS level, e.g. `MS1`, `ms3`,
# `2` (case-insensitive, optional `MS` prefix).
_NUMERIC_MS_LEVEL_RE = re.compile(r"^(?:ms)?\s*(\d+)$")


def _record_ms_level_is_not_ms2(record: dict[str, Any]) -> bool:
  """True if `ms level` names a numeric level other than 2 (e.g. `MS1`).

  Missing, MS2 or non-numeric values such as `MS/MS` are kept (False).
  """
  meta = record.get("metaData", [])
  if not isinstance(meta, list):
    return False
  level = extract_metadata(meta, "ms level")
  if level is None:
    return False
  match = _NUMERIC_MS_LEVEL_RE.match(level.strip().lower())
  return match is not None and int(match.group(1)) != 2


def _record_precursor_mz(record: dict[str, Any]) -> float | None:
  """Returns the parsed `precursor m/z` metadata of a MoNA record, or None."""
  meta = record.get("metaData", [])
  if not isinstance(meta, list):
    return None
  return _float_or_none(extract_metadata(meta, "precursor m/z"))


def _record_window_status(record: dict[str, Any], lo: float, hi: float) -> str:
  """Numeric window check of a record: 'inside', 'outside' or 'missing'.

  'inside' allows +/- `_WINDOW_ROUNDING_TOLERANCE_DA`; 'missing' (no parseable
  `precursor m/z`) records are kept for scoring.
  """
  mz = _record_precursor_mz(record)
  if mz is None:
    return "missing"
  if (
      lo - _WINDOW_ROUNDING_TOLERANCE_DA
      <= mz
      <= hi + _WINDOW_ROUNDING_TOLERANCE_DA
  ):
    return "inside"
  return "outside"


def _fetch_json(url: str, timeout_s: float, what: str) -> Any:
  """GETs a MoNA REST URL; request failures and error objects raise.

  polite-http wraps only connection errors in HttpError; reading and decoding
  the body can also raise `http.client.HTTPException` (e.g. IncompleteRead on
  a dropped chunked response), EOFError (truncated gzip) and ValueError
  (JSONDecodeError, UnicodeDecodeError). All become RuntimeError.
  """
  try:
    data = _CLIENT.fetch_json(url, timeout=timeout_s)
  except (
      http_client.HttpError,
      http.client.HTTPException,
      OSError,
      EOFError,
      ValueError,
  ) as exc:
    raise RuntimeError(
        f"MoNA {what} error: {type(exc).__name__}: {exc}"
    ) from exc
  if isinstance(data, dict):
    error_msg = data.get("error", data.get("message", str(data)))
    raise RuntimeError(f"MoNA {what} returned an error: {error_msg}")
  return data


def _fetch_page(query: str, page: int, timeout_s: float) -> list[Any]:
  """Fetches one `/rest/spectra/search` page in MoNA server order.

  No `/count` call (it times out) and no `sort` (ignored by MoNA, checked
  2026-10-15). Raises RuntimeError on failure or a non-list response.
  """
  params = urllib.parse.urlencode(
      {"query": query, "size": _PAGE_SIZE, "page": page}
  )
  data = _fetch_json(
      f"/rest/spectra/search?{params}", timeout_s, f"search page {page}"
  )
  if not isinstance(data, list):
    raise RuntimeError(
        "MoNA /rest/spectra/search returned unexpected type "
        f"{type(data).__name__} on page {page} (expected a JSON list)."
    )
  return data


def search_mona_spectra(
    *,
    precursor_mz: float,
    precursor_tolerance_ppm: float,
    mona_precursor_types: Sequence[str] | None,
    ion_mode: str,
    max_library_spectra: int,
    timeout_s: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
  """Retrieves MoNA spectra in a precursor window; returns (records, stats).

  One paged query per spelling and sub-range. Records outside the window, of
  another ion mode or MS level, or repeated are listed in `stats` and do not
  count towards `max_library_spectra`. Truncation is exact: once the cap is
  reached, retrieval continues until one more record that would be kept
  appears (truncated) or the records run out (not truncated). Raises
  RuntimeError if any query fails on its first page before the cap is reached.
  """
  spellings: list[str | None] = (
      list(mona_precursor_types) if mona_precursor_types else [None]
  )
  queries = [
      query
      for spelling in spellings
      for query in build_precursor_window_queries(
          precursor_mz=precursor_mz,
          precursor_tolerance_ppm=precursor_tolerance_ppm,
          mona_precursor_type=spelling,
      )
  ]
  lo, hi = precursor_window_bounds(precursor_mz, precursor_tolerance_ppm)
  kept: list[Any] = []
  seen_ids: set[str] = set()
  outside_ids: list[str] = []
  ion_mode_ids: list[str] = []
  ms_level_ids: list[str] = []
  missing_ids: list[str] = []
  repeated_ids: list[str] = []
  pages_fetched = 0
  num_retrieved = 0
  num_examined = 0
  stopped_at_cap = False
  partial_timeout = False
  for query in queries:
    if stopped_at_cap:
      break
    page = 0
    while True:
      try:
        data = _fetch_page(query, page, timeout_s)
      except RuntimeError as exc:
        # A failed first page is a tool failure (a whole spelling or sub-range
        # would be silently missing). A failed later page, or any failure once
        # the cap is reached, truncates.
        if page == 0 and len(kept) < max_library_spectra:
          raise
        partial_timeout = True
        sys.stderr.write(
            f"[{_TAG}] WARNING: {exc}; preserving {len(kept)} already-fetched "
            "spectra and marking retrieval as truncated.\n"
        )
        break
      pages_fetched += 1
      num_retrieved += len(data)
      for record in data:
        num_examined += 1
        if not isinstance(record, dict):
          if len(kept) >= max_library_spectra:
            stopped_at_cap = True
            break
          kept.append(record)  # Reported as malformed during scoring.
          continue
        record_id = str(record.get("id", ""))
        if record_id and record_id in seen_ids:
          repeated_ids.append(record_id)
          continue
        seen_ids.add(record_id)
        if not _record_matches_ion_mode(record, ion_mode):
          ion_mode_ids.append(record_id)
          continue
        if _record_ms_level_is_not_ms2(record):
          ms_level_ids.append(record_id)
          continue
        status = _record_window_status(record, lo, hi)
        if status == "outside":
          outside_ids.append(record_id)
          continue
        if len(kept) >= max_library_spectra:
          # One more record would be kept: the cap truncates. Reaching the cap
          # exactly at the end of the records is not truncation, so retrieval
          # continues past the cap only until such a record appears.
          stopped_at_cap = True
          break
        if status == "missing":
          missing_ids.append(record_id)
        kept.append(record)
      if stopped_at_cap or len(data) < _PAGE_SIZE:
        break
      page += 1
    if partial_timeout and len(kept) >= max_library_spectra:
      break
  # A repeated id means unstable paging, so another record may be missing.
  truncated = stopped_at_cap or partial_timeout or bool(repeated_ids)
  if truncated:
    sys.stderr.write(
        f"[{_TAG}] WARNING: MoNA retrieval was truncated "
        f"(stopped_at_cap={stopped_at_cap}, partial_timeout={partial_timeout}, "
        f"{len(repeated_ids)} repeated ids; "
        f"--max_library_spectra={max_library_spectra} in-window spectra "
        "kept, server order, not similarity order); the true match may be "
        "missing.\n"
    )
  stats = {
      "mona_precursor_type_filters": (
          list(mona_precursor_types) if mona_precursor_types else None
      ),
      "ion_mode_filter": ion_mode,
      "queries": queries,
      "page_size": _PAGE_SIZE,
      "pages_fetched": pages_fetched,
      "library_spectra_retrieved": num_retrieved,
      "library_spectra_examined": num_examined,
      "library_spectra_in_precursor_window": len(kept),
      "max_library_spectra": max_library_spectra,
      "library_spectra_truncated": truncated,
      "partial_timeout": partial_timeout,
      "library_spectra_dropped_outside_precursor_window": outside_ids,
      "library_spectra_dropped_ion_mode": ion_mode_ids,
      "library_spectra_dropped_ms_level": ms_level_ids,
      "library_spectra_without_precursor_mz": missing_ids,
      "library_spectra_repeated_ids_skipped": repeated_ids,
  }
  return kept, stats


def _peaks_to_normalized_spectrum(
    peaks: Sequence[dict[str, float]],
) -> matchms.Spectrum | None:
  """Converts a list of {'mz', 'intensity'} dicts into a normalized Spectrum."""
  sorted_peaks = sorted(
      (float(p["mz"]), float(p["intensity"]))
      for p in peaks
      if float(p["intensity"]) > 0
  )
  if not sorted_peaks:
    return None
  mzs = np.array([m for m, _ in sorted_peaks], dtype=np.float64)
  intensities = np.array([i for _, i in sorted_peaks], dtype=np.float64)
  # metadata_harmonization=False: the default harmonization logs an
  # "add_precursor_mz: No precursor_mz found" warning per spectrum.
  spec = matchms.Spectrum(
      mz=mzs, intensities=intensities, metadata_harmonization=False
  )
  return ms_filters.normalize_intensities(spec)


def score_with_cosine_hungarian(
    query_spec: matchms.Spectrum,
    library_peaks: Sequence[dict[str, float]],
    scorer: CosineHungarian,
) -> dict[str, Any]:
  """Scores one library spectrum with matchms CosineHungarian.

  Returns `{"score", "matched_peaks", "total_query", "total_library"}`.
  """
  lib_spec = _peaks_to_normalized_spectrum(library_peaks)
  if lib_spec is None:
    return {
        "score": 0.0,
        "matched_peaks": 0,
        "total_query": len(query_spec.peaks.mz),
        "total_library": 0,
    }
  try:
    pair_result = scorer.pair(query_spec, lib_spec)
  except (
      ValueError,
      FloatingPointError,
      OverflowError,
      ZeroDivisionError,
  ) as e:
    # E.g. a large --mz_power overflows the peak weights to inf and scipy's
    # linear_sum_assignment rejects the matrix.
    raise RuntimeError(
        f"matchms CosineHungarian.pair failed: {type(e).__name__}: {e}"
    ) from e
  # The pinned matchms returns a structured ('score', 'matches') scalar; any
  # other shape means a different matchms (silent chemistry change): fail.
  names = getattr(getattr(pair_result, "dtype", None), "names", None) or ()
  if "score" not in names or "matches" not in names:
    raise RuntimeError(
        f"unexpected CosineHungarian.pair result (dtype names {names!r}); "
        f"pinned matchms=={_MATCHMS_PINNED}, installed "
        f"{getattr(matchms, '__version__', 'unknown')}."
    )
  return {
      "score": float(pair_result["score"]),
      "matched_peaks": int(pair_result["matches"]),
      "total_query": len(query_spec.peaks.mz),
      "total_library": len(lib_spec.peaks.mz),
  }


def extract_metadata(
    meta_array: Sequence[dict[str, Any]],
    name: str,
) -> str | None:
  """Finds a value in a MoNA metadata array by name (case-insensitive)."""
  name_lower = name.lower()
  for entry in meta_array:
    entry_name = entry.get("name", "")
    if isinstance(entry_name, str) and entry_name.lower() == name_lower:
      val = entry.get("value")
      if val is None:
        return None
      val_str = str(val).strip()
      return val_str if val_str else None
  return None


def _float_or_none(val: Any) -> float | None:
  if val is None:
    return None
  if isinstance(val, str) and not val.strip():
    return None
  try:
    return float(val)
  except (TypeError, ValueError):
    return None


def _normalise_hit(
    mona_record: dict[str, Any],
    score_info: dict[str, Any],
) -> dict[str, Any]:
  """Maps a MoNA spectrum record and CosineHungarian score to hit format."""
  compound_names: list[str] = []
  inchi = None
  smiles = None
  formula = None

  compounds = mona_record.get("compound", [])
  if isinstance(compounds, dict):
    compounds = [compounds]

  is_mixture = len(compounds) > 1
  comp = compounds[0] if compounds else {}

  for c in compounds:
    for name_obj in c.get("names", []):
      n = name_obj.get("name", "")
      if n and n not in compound_names:
        compound_names.append(n)

  # MoNA compound records carry `inchi` / `inchiKey` as top-level fields and
  # usually also as `InChI` / `InChIKey` metadata entries.
  inchi = comp.get("inchi") or None
  inchi_key = comp.get("inchiKey") or None
  comp_meta = comp.get("metaData", [])
  if isinstance(comp_meta, list):
    inchi = inchi or extract_metadata(comp_meta, "InChI")
    inchi_key = inchi_key or extract_metadata(comp_meta, "InChIKey")
    smiles = extract_metadata(comp_meta, "SMILES")
    formula = extract_metadata(comp_meta, "molecular formula")

  spec_meta = mona_record.get("metaData", [])
  if isinstance(spec_meta, list):
    adduct = extract_metadata(spec_meta, "precursor type")
    instrument = extract_metadata(spec_meta, "instrument type")
    precursor_mz_str = extract_metadata(spec_meta, "precursor m/z")
  else:
    adduct = None
    instrument = None
    precursor_mz_str = None
  # Same polarity rule as the ion mode filter (all `ionization mode` entries,
  # else the `precursor type` sign); None if undetermined.
  ion_mode = _record_polarity(spec_meta)
  # MoNA marks predicted spectra (e.g. LipidBlast) with an `In-Silico` tag.
  tags = mona_record.get("tags")
  in_silico = any(
      isinstance(tag, dict) and str(tag.get("text", "")).lower() == "in-silico"
      for tag in (tags if isinstance(tags, list) else [])
  )

  mona_id = mona_record.get("id", "")
  return {
      "spectrum_id": mona_id,
      "compound_name": compound_names[0] if compound_names else "",
      "all_names": compound_names,
      "is_mixture": is_mixture,
      "formula": formula,
      "smiles": smiles,
      "inchi": inchi,
      "inchi_key": inchi_key,
      "adduct": adduct,
      "ion_mode": ion_mode,
      "library_precursor_mz": _float_or_none(precursor_mz_str),
      "instrument": instrument,
      "in_silico": in_silico,
      "cosine_score": score_info["score"],
      "matched_peaks": score_info["matched_peaks"],
      "total_query_peaks": score_info["total_query"],
      "total_library_peaks": score_info["total_library"],
      "source_database": _DATABASE,
      "source_url": (
          f"https://mona.fiehnlab.ucdavis.edu/spectra/display/{mona_id}"
          if mona_id
          else None
      ),
  }


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose usage errors print an ERROR_TYPE block (exit 2).

  `received_argv` holds the arguments passed to `main(argv)` so that the error
  reports them rather than the process's `sys.argv`; `None` means `sys.argv`.
  """

  received_argv: list[str] | None = None

  def error(self, message: str) -> NoReturn:
    received = (
        sys.argv[1:] if self.received_argv is None else self.received_argv
    )
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"command line {received!r}",
        why_rejected=f"argparse: {message}",
        how_to_fix=(
            "Pass every required flag exactly once with its full name and a"
            " valid value (see SKILL.md, Deriving Parameters, or run with"
            " --help); abbreviated or unknown flags are rejected. A value such"
            " as -1e5 or -inf is read as a flag: the numeric flags take values"
            " > 0 (>= 0 for --intensity_power and --mz_power), so report such a"
            " value as invalid; never change its sign."
        ),
    )


def _build_parser() -> _ArgumentParser:
  """Builds the CLI argument parser (see SKILL.md, Deriving Parameters)."""
  parser = _ArgumentParser(
      description="Search MoNA by precursor window; score with CosineHungarian",
      allow_abbrev=False,
  )
  parser.add_argument(
      "--peaks_file", required=True, help="Query MS2 ms_peaks_v1 JSON file."
  )
  parser.add_argument(
      "--precursor_mz",
      required=True,
      type=float,
      help="Observed m/z of the fragmented ion, also for multimers (> 0).",
  )
  parser.add_argument(
      "--adduct",
      required=True,
      help="Fiehn canonical adduct or a listed MoNA spelling, or 'none'.",
  )
  parser.add_argument(
      "--fallback_without_precursor_type",
      choices=["yes", "no"],
      help="Required unless --adduct none: retry unrestricted if no hit.",
  )
  parser.add_argument(
      "--precursor_tolerance_ppm",
      required=True,
      type=float,
      help="Precursor window half-width in ppm (> 0).",
  )
  parser.add_argument(
      "--min_cosine",
      required=True,
      type=float,
      help="Minimum cosine score for a hit, in (0, 1].",
  )
  parser.add_argument(
      "--fragment_tolerance_da",
      required=True,
      type=float,
      help="Fragment m/z tolerance in Da (> 0).",
  )
  parser.add_argument(
      "--intensity_power",
      required=True,
      type=float,
      help="CosineHungarian intensity exponent (>= 0).",
  )
  parser.add_argument(
      "--mz_power",
      required=True,
      type=float,
      help="CosineHungarian m/z exponent (>= 0).",
  )
  parser.add_argument(
      "--max_results",
      required=True,
      type=int,
      help="Number of top hits returned (>= 1).",
  )
  parser.add_argument(
      "--max_library_spectra",
      required=True,
      type=int,
      help="Cap on library spectra kept per retrieval (>= 1).",
  )
  parser.add_argument(
      "--min_matched_peaks",
      required=True,
      type=int,
      help="Minimum matched fragment peaks for a hit (>= 1).",
  )
  parser.add_argument(
      "--ion_mode",
      required=True,
      choices=["positive", "negative", "any"],
      help="Polarity filter; must agree with the --adduct charge sign.",
  )
  parser.add_argument(
      "--timeout_s",
      required=True,
      type=float,
      help="Per-request HTTP timeout in seconds (> 0).",
  )
  parser.add_argument(
      "--output", required=True, help="Path to write the output JSON file."
  )
  return parser


# Retrieval labels, attached to each hit as `retrieval`.
_RETRIEVAL_FILTERED = "precursor_type_filtered"
_RETRIEVAL_WINDOW_ONLY = "precursor_window_only"

# Floating-point slack for the `--min_cosine` comparison: an identical
# spectrum can score 0.9999999999999998, which must pass `--min_cosine 1`.
_COSINE_ABS_TOL = 1e-9


def _tool_failure(message: str) -> int:
  """Reports an external (MoNA / matchms) failure: exit 1, no output file."""
  sys.stderr.write(f"[{_TAG}] TOOL_FAILURE: {message}\n")
  sys.stdout.write(
      json.dumps({
          "status": "tool_failure",
          "skill": "mona-spectral-search",
          "output_file": None,
          "error": message,
      })
      + "\n"
  )
  return 1


def _validate_output_path(output: str) -> None:
  """Rejects an --output that cannot name a file (exit 2, no file written)."""
  if (
      not output
      or output.endswith(os.sep)
      or (os.altsep is not None and output.endswith(os.altsep))
      or os.path.isdir(output)
  ):
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"--output={output!r}",
        why_rejected=(
            "--output must name a file; it is empty, ends with a path "
            "separator or is an existing directory."
        ),
        how_to_fix=(
            "Pass a file path such as mona_results.json in an existing, "
            "writable directory."
        ),
    )


def _require_writable_output_dir(output: str) -> None:
  """Verifies the --output parent directory exists and is writable; exit 2."""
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


def _score_records(
    records: Sequence[Any],
    *,
    query_spec: matchms.Spectrum,
    scorer: CosineHungarian,
    min_cosine: float,
    min_matched_peaks: int,
    retrieval_label: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
  """Scores MoNA records as stored; returns (hits, scoring stats).

  A hit needs cosine >= `min_cosine` (within `_COSINE_ABS_TOL`) and matched
  peaks >= `min_matched_peaks`.
  """
  hits: list[dict[str, Any]] = []
  num_scored = 0
  num_below_min_cosine = 0
  num_below_min_matched_peaks = 0
  skipped_unparseable: list[str] = []
  skipped_empty: list[str] = []
  duplicate_mz: list[str] = []
  for record in records:
    if not isinstance(record, dict):
      skipped_unparseable.append(repr(record)[:80])
      continue
    record_id = str(record.get("id", ""))
    try:
      lib_peaks = parse_mona_peaks(record.get("spectrum", ""))
    except ValueError:
      skipped_unparseable.append(record_id)
      continue
    if not lib_peaks:
      skipped_empty.append(record_id)
      continue
    if _has_duplicate_mz(lib_peaks):
      duplicate_mz.append(record_id)

    score_info = score_with_cosine_hungarian(query_spec, lib_peaks, scorer)
    num_scored += 1
    passes_min_cosine = score_info["score"] >= min_cosine or math.isclose(
        score_info["score"], min_cosine, rel_tol=0.0, abs_tol=_COSINE_ABS_TOL
    )
    if not passes_min_cosine:
      num_below_min_cosine += 1
    elif score_info["matched_peaks"] < min_matched_peaks:
      num_below_min_matched_peaks += 1
    else:
      hit = _normalise_hit(record, score_info)
      hit["retrieval"] = retrieval_label
      hits.append(hit)

  if skipped_unparseable or skipped_empty:
    sys.stderr.write(
        f"[{_TAG}] WARNING ({retrieval_label}): skipped "
        f"{len(skipped_unparseable)} library spectra with malformed peak "
        f"strings and {len(skipped_empty)} with no positive peaks (ids: "
        f"{(skipped_unparseable + skipped_empty)[:10]}).\n"
    )
  stats = {
      "library_spectra_scored": num_scored,
      "library_spectra_reported": len(hits),
      "library_spectra_below_min_cosine": num_below_min_cosine,
      "library_spectra_below_min_matched_peaks": num_below_min_matched_peaks,
      "library_spectra_skipped_malformed": skipped_unparseable,
      "library_spectra_skipped_empty": skipped_empty,
      "library_spectra_with_duplicate_mz": duplicate_mz,
  }
  return hits, stats


# Numeric range checks: (flag, ERROR_TYPE, is_valid, requirement, extra
# HOW_TO_FIX sentence appended to _REJECTED_VALUE_FIX). Split in two to keep
# the original order around the adduct checks.
_RangeCheck = tuple[str, str, Callable[[float], bool], str, str]

# HOW_TO_FIX for a numeric flag value outside its range or not finite: the
# value is reported as given, never "corrected" to a nearby valid one.
_REJECTED_VALUE_FIX: Final = (
    "Report the rejected value as given; never change its sign or magnitude; "
    "rerun only with a valid value from the measurement metadata or the "
    "user's request, or report it as missing or invalid."
)
_RANGE_CHECKS_BEFORE_ADDUCT: tuple[_RangeCheck, ...] = (
    (
        "precursor_mz",
        "INVALID_PRECURSOR_MZ",
        lambda v: v > 0,
        "> 0",
        " If the precursor m/z is unknown, ask the user.",
    ),
    (
        "precursor_tolerance_ppm",
        "INVALID_PRECURSOR_TOLERANCE_PPM",
        lambda v: v > 0,
        "> 0",
        "",
    ),
    (
        "fragment_tolerance_da",
        "INVALID_TOLERANCE_DA",
        lambda v: v > 0,
        "> 0",
        "",
    ),
)
_RANGE_CHECKS_AFTER_ADDUCT: tuple[_RangeCheck, ...] = (
    ("min_cosine", "INVALID_MIN_COSINE", lambda v: 0 < v <= 1, "in (0, 1]", ""),
    ("intensity_power", "INVALID_WEIGHT_POWER", lambda v: v >= 0, ">= 0", ""),
    ("mz_power", "INVALID_WEIGHT_POWER", lambda v: v >= 0, ">= 0", ""),
    ("max_results", "INVALID_MAX_RESULTS", lambda v: v >= 1, ">= 1", ""),
    (
        "min_matched_peaks",
        "INVALID_MIN_MATCHED_PEAKS",
        lambda v: v >= 1,
        ">= 1",
        "",
    ),
    (
        "max_library_spectra",
        "INVALID_MAX_LIBRARY_SPECTRA",
        lambda v: v >= 1,
        ">= 1",
        "",
    ),
    ("timeout_s", "INVALID_TIMEOUT", lambda v: v > 0, "> 0", ""),
)


def _check_ranges(
    args: argparse.Namespace, checks: Sequence[_RangeCheck]
) -> None:
  """Exits with code 2 on the first flag outside its allowed range."""
  for flag, error_type, is_valid, requirement, hint in checks:
    value = getattr(args, flag)
    if not is_valid(value):
      _fail_loudly(
          error_type=error_type,
          what_was_received=f"--{flag}={value}",
          why_rejected=f"--{flag} must be {requirement}.",
          how_to_fix=f"{_REJECTED_VALUE_FIX}{hint}",
      )


def _validate_args(args: argparse.Namespace) -> tuple[str, ...] | None:
  """Validates CLI arguments (exit 2); returns the MoNA spellings or None."""
  for flag in (
      "precursor_mz",
      "precursor_tolerance_ppm",
      "min_cosine",
      "fragment_tolerance_da",
      "intensity_power",
      "mz_power",
      "timeout_s",
  ):
    value = getattr(args, flag)
    if not math.isfinite(value):
      _fail_loudly(
          error_type="NON_FINITE_ARGUMENT",
          what_was_received=f"--{flag}={value}",
          why_rejected="Numeric arguments must be finite (not nan or inf).",
          how_to_fix=_REJECTED_VALUE_FIX,
      )
  _check_ranges(args, _RANGE_CHECKS_BEFORE_ADDUCT)
  # Finite, positive flags can still overflow the window half-width in Da, or
  # give a window that starts at or below m/z 0 (ppm >= 1e6).
  tol_da = ppm_to_da(args.precursor_mz, args.precursor_tolerance_ppm)
  # The ppm itself is compared: precursor m/z × 1e6 × 1e-6 can round below the
  # precursor m/z.
  if not math.isfinite(tol_da) or args.precursor_tolerance_ppm >= 1e6:
    _fail_loudly(
        error_type="INVALID_PRECURSOR_TOLERANCE_PPM",
        what_was_received=(
            f"--precursor_mz={args.precursor_mz} with "
            f"--precursor_tolerance_ppm={args.precursor_tolerance_ppm}"
        ),
        why_rejected=(
            "The precursor window half-width in Da (precursor m/z × ppm × "
            f"1e-6 = {tol_da}) must be finite and smaller than the precursor "
            "m/z (ppm < 1e6), so that the window lies above m/z 0."
        ),
        how_to_fix=_REJECTED_VALUE_FIX,
    )
  adduct_arg = args.adduct.strip()
  if adduct_arg.lower() == "none":
    spellings = None
  elif adduct_arg in _ADDUCT_BY_SPELLING:
    spellings = _MONA_PRECURSOR_TYPE_SPELLINGS[_ADDUCT_BY_SPELLING[adduct_arg]]
  else:
    _fail_loudly(
        error_type="UNSUPPORTED_ADDUCT",
        what_was_received=f"--adduct={args.adduct!r}",
        why_rejected=(
            "Not a supported Fiehn canonical name or listed MoNA spelling "
            "(exact match); canonical names: "
            f"{', '.join(_MONA_PRECURSOR_TYPE_SPELLINGS)}."
        ),
        how_to_fix=(
            "Get the canonical Fiehn name with the adduct-mass skill "
            "(`adduct_mass.py neutral-mass --precursor_mz ... --adduct ...` "
            "reports `canonical_adduct`) and pass that if it is listed; "
            "otherwise pass --adduct none (without "
            "--fallback_without_precursor_type) and tell the user. Never "
            "substitute a different adduct."
        ),
    )
  if spellings is not None and args.ion_mode != "any":
    adduct_polarity = _precursor_type_polarity(spellings[0])
    if adduct_polarity != args.ion_mode:
      _fail_loudly(
          error_type="CONTRADICTORY_ADDUCT_ION_MODE",
          what_was_received=(
              f"--adduct={args.adduct!r} together with "
              f"--ion_mode={args.ion_mode}"
          ),
          why_rejected=(
              f"The adduct charge sign is {adduct_polarity}, contradicting "
              f"--ion_mode {args.ion_mode}."
          ),
          how_to_fix=(
              "Ask the user which is correct, or pass --ion_mode any if the "
              "polarity is unknown; do not change values just to get a match."
          ),
      )
  _check_ranges(args, _RANGE_CHECKS_AFTER_ADDUCT)
  if spellings is None and args.fallback_without_precursor_type is not None:
    _fail_loudly(
        error_type="FALLBACK_NOT_APPLICABLE",
        what_was_received=(
            f"--adduct={args.adduct!r} together with "
            "--fallback_without_precursor_type="
            f"{args.fallback_without_precursor_type}"
        ),
        why_rejected="With --adduct none there is no restriction to drop.",
        how_to_fix=(
            "Omit --fallback_without_precursor_type, or pass the known adduct."
        ),
    )
  if spellings is not None and args.fallback_without_precursor_type is None:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=(
            f"--adduct={args.adduct!r} without "
            "--fallback_without_precursor_type"
        ),
        why_rejected=(
            "--fallback_without_precursor_type is required with an --adduct "
            "other than 'none'."
        ),
        how_to_fix=(
            "Pass --fallback_without_precursor_type yes or no, following the "
            "user's wording."
        ),
    )
  return spellings


def main(argv: Sequence[str] | None = None) -> int:
  parser = _build_parser()
  if argv is not None:
    parser.received_argv = list(argv)
  args = parser.parse_args(argv)
  spellings = _validate_args(args)
  # Fail before the slow MoNA retrieval if the output cannot be written.
  _validate_output_path(args.output)
  _require_writable_output_dir(args.output)
  adduct = None if spellings is None else spellings[0]
  fallback_enabled = args.fallback_without_precursor_type == "yes"

  # The query is scored as given: precursor peak removal or other filtering
  # must happen before this skill.
  query_spec = _peaks_to_normalized_spectrum(_load_ms_peaks_v1(args.peaks_file))
  scorer = CosineHungarian(
      tolerance=args.fragment_tolerance_da,
      mz_power=args.mz_power,
      intensity_power=args.intensity_power,
  )

  # Restricted retrieval, then (only with fallback 'yes' and no hit) the same
  # window unrestricted; --adduct none runs one unrestricted retrieval.
  retrievals: list[dict[str, Any]] = []
  hits: list[dict[str, Any]] = []
  plan: list[tuple[str, tuple[str, ...] | None]] = []
  if spellings is not None:
    plan.append((_RETRIEVAL_FILTERED, spellings))
    if fallback_enabled:
      plan.append((_RETRIEVAL_WINDOW_ONLY, None))
  else:
    plan.append((_RETRIEVAL_WINDOW_ONLY, None))

  # MoNA has no version number; the retrieval time stands in for it.
  retrieved_at_utc = datetime.datetime.now(datetime.timezone.utc).isoformat(
      timespec="seconds"
  )
  fallback_reason = None
  fallback_skipped_reason = None
  no_hit_msg = (
      f"No library spectrum retrieved with adduct {adduct!r} (MoNA "
      f"precursor type spellings {list(spellings or ())}) reached "
      f"--min_cosine={args.min_cosine} with "
      f"--min_matched_peaks={args.min_matched_peaks}"
  )
  for label, label_spellings in plan:
    if label == _RETRIEVAL_WINDOW_ONLY and spellings is not None:
      if hits:
        break
      fallback_reason = (
          f"{no_hit_msg}; retrieving the "
          "same precursor window without the precursor type filter because "
          "--fallback_without_precursor_type yes (hits may have a different "
          "adduct or polarity; check hits[].adduct)."
      )
      sys.stderr.write(f"[{_TAG}] FALLBACK: {fallback_reason}\n")
    try:
      records, stats = search_mona_spectra(
          precursor_mz=args.precursor_mz,
          precursor_tolerance_ppm=args.precursor_tolerance_ppm,
          mona_precursor_types=label_spellings,
          ion_mode=args.ion_mode,
          max_library_spectra=args.max_library_spectra,
          timeout_s=args.timeout_s,
      )
      tier_hits, score_stats = _score_records(
          records,
          query_spec=query_spec,
          scorer=scorer,
          min_cosine=args.min_cosine,
          min_matched_peaks=args.min_matched_peaks,
          retrieval_label=label,
      )
    except RuntimeError as exc:
      return _tool_failure(f"retrieval {label!r} failed: {exc}")
    stats.update(score_stats)
    stats["retrieval"] = label
    retrievals.append(stats)
    hits.extend(tier_hits)

  if spellings is not None and not fallback_enabled and not hits:
    fallback_skipped_reason = (
        f"{no_hit_msg} and "
        "--fallback_without_precursor_type no was given, so the window was "
        "NOT retrieved again without the precursor type restriction. Re-run "
        "with --fallback_without_precursor_type yes to broaden the retrieval "
        "(hits may then have a different adduct or polarity)."
    )
    sys.stderr.write(f"[{_TAG}] NOTE: {fallback_skipped_reason}\n")

  # No cross-retrieval de-duplication: the fallback runs only without hits.
  hits.sort(
      key=lambda h: (h.get("cosine_score", 0.0), h.get("matched_peaks", 0)),
      reverse=True,
  )
  hits = hits[: args.max_results]
  ion_mode_counts: dict[str, int] = {}
  for hit in hits:
    key = hit["ion_mode"] or "unknown"
    ion_mode_counts[key] = ion_mode_counts.get(key, 0) + 1

  total_retrieved = sum(r["library_spectra_retrieved"] for r in retrievals)
  any_truncated = any(r["library_spectra_truncated"] for r in retrievals)
  retrieval_summary = {
      "adduct": adduct,
      "mona_precursor_type_spellings": (
          None if spellings is None else list(spellings)
      ),
      "ion_mode": args.ion_mode,
      "precursor_tolerance_da_at_precursor": ppm_to_da(
          args.precursor_mz, args.precursor_tolerance_ppm
      ),
      "retrieved_at_utc": retrieved_at_utc,
      "fallback_without_precursor_type_policy": (
          args.fallback_without_precursor_type
      ),
      "fallback_without_precursor_type": fallback_reason is not None,
      "fallback_reason": fallback_reason,
      "fallback_skipped_reason": fallback_skipped_reason,
      "library_spectra_retrieved": total_retrieved,
      "library_spectra_truncated": any_truncated,
      "library_spectra_dropped_outside_precursor_window": sum(
          len(r["library_spectra_dropped_outside_precursor_window"])
          for r in retrievals
      ),
      "retrievals": retrievals,
  }
  status_str = "success" if hits else "no_matches"
  payload = {
      "computation_metadata": {
          "parameters_used": {
              k: v for k, v in vars(args).items() if k != "output"
          },
          "fixed_tool_settings": {
              "matchms_version_pinned": _MATCHMS_PINNED,
              "matchms_version_installed": getattr(
                  matchms, "__version__", None
              ),
              "polite_http_version_installed": importlib.metadata.version(
                  "polite-http"
              ),
          },
      },
      "status": status_str,
      "database": _DATABASE,
      "query_precursor_mz": args.precursor_mz,
      "query_adduct": adduct,
      "library_retrieval": retrieval_summary,
      "num_hits": len(hits),
      "ion_mode_counts": ion_mode_counts,
      "hits": hits,
  }

  out_dir = os.path.dirname(os.path.abspath(args.output))
  tmp_path = None
  try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=out_dir,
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
      "skill": "mona-spectral-search",
      "output_file": args.output,
      "adduct": adduct,
      "fallback_without_precursor_type_policy": (
          args.fallback_without_precursor_type
      ),
      "fallback_without_precursor_type": fallback_reason is not None,
      "ion_mode": args.ion_mode,
      "library_spectra_retrieved": total_retrieved,
      "library_spectra_truncated": any_truncated,
      "num_hits": len(hits),
      "ion_mode_counts": ion_mode_counts,
      "top_hit": (
          {
              "compound_name": hits[0]["compound_name"],
              "smiles": hits[0]["smiles"],
              "formula": hits[0]["formula"],
              "adduct": hits[0]["adduct"],
              "ion_mode": hits[0]["ion_mode"],
              "cosine_score": hits[0]["cosine_score"],
              "matched_peaks": hits[0]["matched_peaks"],
              "spectrum_id": hits[0]["spectrum_id"],
              "retrieval": hits[0]["retrieval"],
          }
          if hits
          else None
      ),
      "jq_hint": (
          "jq '{status, num_hits, ion_mode_counts, retrieved: "
          ".library_retrieval.library_spectra_retrieved, truncated: "
          ".library_retrieval.library_spectra_truncated, fallback_ran: "
          ".library_retrieval.fallback_without_precursor_type, top_hits: "
          "[.hits[:5][] | {compound_name, adduct, ion_mode, cosine_score, "
          f"matched_peaks, retrieval}}]}}' {args.output}"
      ),
  }
  sys.stdout.write(json.dumps(manifest) + "\n")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
