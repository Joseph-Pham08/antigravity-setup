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

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Standalone CLI tool to match MS2 m/z differences against neutral losses.

The atlas is a curated closed-shell subset of MS2Analyzer Table S-1 (Ma et al.,
Anal. Chem. 2014, https://doi.org/10.1021/ac502818e) with AME2012 exact masses
(SCINE Utilities ElementInfo.cpp, https://github.com/qcscine/utilities,
BSD-3-Clause).
"""

import argparse
from collections.abc import Iterator, Sequence
import hashlib
import json
import math
import os
import sys
import tempfile
from typing import Any, Final, NoReturn

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_RESOURCES_DIR = os.path.join(_SCRIPT_DIR, "..", "resources")
_ATLAS_PATH = os.path.join(_RESOURCES_DIR, "neutral_losses_atlas.json")
_MODES = ("precursor_only", "all_pairs")
_EXIT_TOOL_FAILURE: Final = 1  # Tool failures; rejected inputs exit with 2.
_ATLAS_REQUIRED_KEYS = ("formula", "hill_formula", "name", "exact_mass")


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


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser that reports usage errors as a structured ERROR_TYPE."""

  def error(self, message: str) -> NoReturn:
    self.print_usage(sys.stderr)
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received="the command-line arguments",
        why_rejected=message,
        how_to_fix=(
            "Pass every flag listed by --help with a valid value. A value "
            "such as -1e5 or -inf is read as a flag: --precursor_mz and "
            "--loss_tolerance_da must be numbers > 0, so report such a value "
            "as invalid; never change its sign."
        ),
    )


def _tool_failure(message: str) -> NoReturn:
  """Reports a tool failure (stderr detail, stdout manifest) and exits 1."""
  sys.stderr.write(f"[neutral-loss-lookup] TOOL_FAILURE: {message}\n")
  sys.stdout.write(
      json.dumps({
          "status": "tool_failure",
          "skill": "neutral-loss-lookup",
          "output_file": None,
          "error": message,
      })
      + "\n"
  )
  sys.exit(_EXIT_TOOL_FAILURE)


def _load_atlas() -> tuple[list[dict[str, Any]], str]:
  """Loads the atlas and its SHA-256; a malformed atlas is a tool failure."""
  try:
    with open(_ATLAS_PATH, "rb") as f:
      raw_atlas = f.read()
    atlas = json.loads(raw_atlas.decode("utf-8"))
  except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    _tool_failure(f"could not read the atlas {_ATLAS_PATH}: {exc}")
  if not isinstance(atlas, list) or not atlas:
    _tool_failure(f"the atlas {_ATLAS_PATH} is not a non-empty JSON list")
  for idx, entry in enumerate(atlas):
    if (
        not isinstance(entry, dict)
        or any(key not in entry for key in _ATLAS_REQUIRED_KEYS)
        or isinstance(entry["exact_mass"], bool)
        or not isinstance(entry["exact_mass"], (int, float))
    ):
      _tool_failure(
          f"atlas entry {idx} in {_ATLAS_PATH} lacks one of the keys "
          f"{', '.join(_ATLAS_REQUIRED_KEYS)} or has a non-numeric exact_mass"
      )
  return atlas, hashlib.sha256(raw_atlas).hexdigest()


def compute_neutral_losses(
    *,
    peaks: list[dict[str, float]],
    precursor_mz: float,
    precursor_charge: int,
    loss_tolerance_da: float,
    mode: str,
    atlas: Sequence[dict[str, Any]],
) -> dict[str, Any]:
  """Matches m/z differences of validated MS2 peaks against the atlas.

  Precursor losses skip peaks with `mz >= precursor_mz`. In 'all_pairs' mode
  every peak pair is also compared (including the precursor peak) and the
  lower peak of a matched pair is explained. Inputs are validated by the CLI.
  """
  precursor_losses: list[dict[str, Any]] = []
  fragment_pair_losses: list[dict[str, Any]] = []
  explained_by_mz: dict[float, list[str]] = {}

  def matches(
      loss_mz: float,
  ) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Yields (atlas entry, shared match fields) within the tolerance."""
    for item in atlas:
      signed_err = loss_mz - item["exact_mass"]
      if abs(signed_err) <= loss_tolerance_da:
        yield item, {
            "matched_formula": item["formula"],
            "hill_formula": item["hill_formula"],
            "matched_name": item["name"],
            "exact_mass": item["exact_mass"],
            "signed_error_da": signed_err,
        }

  # 1. Precursor-to-fragment neutral losses: precursor_mz - peak_mz
  for peak in peaks:
    mz = peak["mz"]
    if mz >= precursor_mz:
      continue
    loss_mz = precursor_mz - mz
    for item, fields in matches(loss_mz):
      precursor_losses.append({
          "loss_mz": loss_mz,
          "peak_mz": mz,
          "peak_intensity": peak["intensity"],
          **fields,
      })
      explained_by_mz.setdefault(mz, []).append(
          f"[Precursor - {item['formula']}] ({item['name']})"
      )

  # 2. Fragment-to-fragment differences between sub-precursor peaks
  # (`high_mz < precursor_mz - loss_tolerance_da`), so neither a residual
  # precursor peak nor a supra-precursor peak acts as `peak1_mz` or `peak2_mz`.
  if mode == "all_pairs":
    max_fragment_mz = precursor_mz - loss_tolerance_da
    for i, low_p in enumerate(peaks):
      low_mz = low_p["mz"]
      if low_mz >= max_fragment_mz:
        break
      for high_p in peaks[i + 1 :]:
        high_mz = high_p["mz"]
        if high_mz >= max_fragment_mz:
          break
        loss_mz = high_mz - low_mz
        for item, fields in matches(loss_mz):
          fragment_pair_losses.append({
              "loss_mz": loss_mz,
              "peak1_mz": high_mz,
              "peak1_intensity": high_p["intensity"],
              "peak2_mz": low_mz,
              "peak2_intensity": low_p["intensity"],
              **fields,
          })
          explained_by_mz.setdefault(low_mz, []).append(
              f"[{high_mz} - {item['formula']}] ({item['name']})"
          )

  precursor_losses.sort(key=lambda x: abs(x["signed_error_da"]))
  fragment_pair_losses.sort(key=lambda x: abs(x["signed_error_da"]))

  explained_peaks = [
      {"mz": mz, "annotation": "; ".join(notes)}
      for mz, notes in sorted(explained_by_mz.items())
  ]

  return {
      "precursor_mz": precursor_mz,
      "precursor_charge": precursor_charge,
      "loss_tolerance_da": loss_tolerance_da,
      "mode": mode,
      "precursor_losses": precursor_losses,
      "fragment_pair_losses": fragment_pair_losses,
      "explained_peaks": explained_peaks,
  }


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for neutral-loss-lookup."""
  parser = _ArgumentParser(
      description="Match MS2 m/z differences against a neutral loss atlas.",
      allow_abbrev=False,
  )
  parser.add_argument(
      "--peaks_file", required=True, help="ms_peaks_v1 MS2 peak list JSON."
  )
  parser.add_argument(
      "--precursor_mz", type=float, required=True, help="Precursor m/z (> 0)."
  )
  parser.add_argument(
      "--precursor_charge",
      type=int,
      required=True,
      help="Signed precursor charge (1 or -1).",
  )
  parser.add_argument(
      "--loss_tolerance_da",
      type=float,
      required=True,
      help="Absolute m/z difference tolerance in Da (> 0).",
  )
  parser.add_argument(
      "--mode",
      required=True,
      choices=list(_MODES),
      help="precursor_only or all_pairs (also every peak pair).",
  )
  parser.add_argument("--output", required=True, help="Output JSON path.")
  return parser


def _validate_args(args: argparse.Namespace) -> None:
  """Validates numeric flags; exits with code 2 on invalid values."""
  # A charge of 0 is a missing or placeholder value, not an ion; checked first.
  if args.precursor_charge == 0:
    _fail_loudly(
        error_type="INVALID_PRECURSOR_CHARGE",
        what_was_received=f"--precursor_charge={args.precursor_charge}",
        why_rejected=(
            "A precursor ion cannot have charge 0; this is a missing or "
            "placeholder value."
        ),
        how_to_fix=(
            "Pass the signed charge of the precursor ion (adduct-mass "
            "`precursor_charge` for its adduct); if it is unknown, ask the "
            "user. Do not assume a charge."
        ),
    )
  # Δ(m/z) equals the neutral mass loss only for |z| == 1.
  if abs(args.precursor_charge) != 1:
    _fail_loudly(
        error_type="UNSUPPORTED_CHARGE_STATE",
        what_was_received=f"--precursor_charge={args.precursor_charge}",
        why_rejected=(
            "This tool models singly charged ions only; the precursor ion at "
            f"m/z {args.precursor_mz} has charge {args.precursor_charge}."
        ),
        how_to_fix=(
            "Report that this tool cannot evaluate multiply charged "
            "precursors; do not substitute a singly charged ion."
        ),
    )
  if not math.isfinite(args.precursor_mz) or args.precursor_mz <= 0:
    _fail_loudly(
        error_type="INVALID_PRECURSOR_MZ",
        what_was_received=f"--precursor_mz={args.precursor_mz}",
        why_rejected="The precursor m/z must be a finite number > 0.",
        how_to_fix=(
            "Report the rejected value as given; never change its sign or "
            "magnitude; rerun only with a valid value from the measurement "
            "metadata, or report it as missing or invalid."
        ),
    )
  if not math.isfinite(args.loss_tolerance_da) or args.loss_tolerance_da <= 0:
    _fail_loudly(
        error_type="INVALID_LOSS_TOLERANCE_DA",
        what_was_received=f"--loss_tolerance_da={args.loss_tolerance_da}",
        why_rejected="The loss tolerance must be a finite number of Da > 0.",
        how_to_fix=(
            "Report the rejected value as given; never change its sign or "
            "magnitude. If the task gave this value, ask the user for a "
            "valid loss tolerance and do not substitute one; otherwise "
            "choose one from the instrument's mass accuracy and report it."
        ),
    )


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
        what_was_received=f"--output {output!r}",
        why_rejected=(
            "--output must name a file; it is empty, ends with a path "
            "separator or is an existing directory."
        ),
        how_to_fix=(
            "Pass a file path such as neutral_losses.json in an existing "
            "directory."
        ),
    )


def main() -> None:
  args = _build_parser().parse_args()
  _validate_args(args)
  _validate_output_path(args.output)
  peaks = _load_ms_peaks_v1(args.peaks_file)
  atlas, atlas_sha256 = _load_atlas()
  result = compute_neutral_losses(
      peaks=peaks,
      precursor_mz=args.precursor_mz,
      precursor_charge=args.precursor_charge,
      loss_tolerance_da=args.loss_tolerance_da,
      mode=args.mode,
      atlas=atlas,
  )
  payload = {
      "schema_version": "explained_peaks_v1",
      "computation_metadata": {
          "parameters_used": {
              "peaks_file": args.peaks_file,
              "precursor_mz": args.precursor_mz,
              "precursor_charge": args.precursor_charge,
              "loss_tolerance_da": args.loss_tolerance_da,
              "mode": args.mode,
          },
          "atlas_entries": len(atlas),
          "atlas_sha256": atlas_sha256,
      },
      "status": "success",
      **result,
  }
  # Atomic write: temp file in the (existing) output dir, then rename.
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
            "[neutral-loss-lookup] WARNING: could not remove the temporary "
            f"file {tmp_path!r}: {cleanup_exc}\n"
        )
    _tool_failure(f"could not write --output {args.output!r}: {exc}")

  manifest = {
      "status": "success",
      "skill": "neutral-loss-lookup",
      "output_file": args.output,
      "what_was_computed": (
          f"Matched m/z differences ({args.mode}) against {len(atlas)} atlas "
          "neutral losses within loss_tolerance_da."
      ),
      "peaks_evaluated": len(peaks),
      "precursor_losses_count": len(result["precursor_losses"]),
      "fragment_pair_losses_count": len(result["fragment_pair_losses"]),
      "explained_peaks_count": len(result["explained_peaks"]),
      "jq_hint": (
          "jq '{precursor_losses: .precursor_losses[:10], "
          f"fragment_pair_losses: .fragment_pair_losses[:10]}}' {args.output}"
      ),
  }
  print(json.dumps(manifest))


if __name__ == "__main__":
  main()
