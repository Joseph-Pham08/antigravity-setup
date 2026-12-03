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

"""MS2 spectral coverage calculator (spectral-coverage skill).

Matches observed `ms_peaks_v1` peaks against explained peaks and reports
count and intensity-weighted coverage, matched and unexplained peaks.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

import argparse
from collections.abc import Sequence
import json
import math
import os
import shlex
import sys
import tempfile
from typing import Any, Final, NoReturn

_OUTPUT_SCHEMA_VERSION = "spectral_coverage_v1"
_PPM_FACTOR: Final[float] = 1e-6
# Top-level `status` with which a producer records a completed run; required
# to accept an empty `explained_peaks` list as coverage 0.
_COMPLETED_RUN_STATUS: Final[str] = "success"
# HOW_TO_FIX for a rejected tolerance value given by the caller.
_REJECTED_VALUE_FIX: Final[str] = (
    "Report the rejected value as given; never change its sign or magnitude; "
    "rerun only with a valid value from the measurement metadata, or report "
    "it as missing or invalid."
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


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser that reports usage errors as a structured ERROR_TYPE."""

  def error(self, message: str) -> NoReturn:
    self.print_usage(sys.stderr)
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received="the command-line arguments",
        why_rejected=message,
        how_to_fix=(
            "Pass every required flag listed by --help with a valid value. A "
            "value such as -1e5 or -inf is read as a flag: tolerances must be "
            "numbers >= 0, so report such a value as invalid; never change "
            "its sign."
        ),
    )


def _load_explained_peaks(path: str) -> list[dict[str, Any]]:
  """Loads and validates a JSON object with an `explained_peaks` list.

  An empty list is ambiguous (failed run vs. nothing explained), so it is
  accepted only if top-level `status` is `_COMPLETED_RUN_STATUS`.
  """
  try:
    with open(path, "r", encoding="utf-8-sig") as f:
      data = json.load(f)
  # ValueError covers JSONDecodeError, UnicodeDecodeError and integer
  # literals beyond Python's int-conversion limit; RecursionError covers
  # deeply nested arrays.
  except (OSError, ValueError, RecursionError) as exc:
    _fail_loudly(
        error_type="INVALID_EXPLAINED_PEAKS_FILE",
        what_was_received=f"--explained_peaks={path!r} ({exc})",
        why_rejected="Could not read or parse explained peaks JSON file.",
        how_to_fix="Pass a readable JSON file with an 'explained_peaks' array.",
    )

  if not isinstance(data, dict) or not isinstance(
      data.get("explained_peaks"), list
  ):
    received = (
        f"JSON keys={sorted(data)}"
        if isinstance(data, dict)
        else f"JSON root of type {type(data).__name__}"
    )
    _fail_loudly(
        error_type="INVALID_EXPLAINED_PEAKS_SCHEMA",
        what_was_received=f"{received} in {path!r}",
        why_rejected="Expected a JSON object with an 'explained_peaks' list.",
        how_to_fix=(
            "Use {'explained_peaks': [{'mz': <float>, 'annotation': <str or "
            "null>}, ...]} with m/z values as written by the producing tool."
        ),
    )

  if not data["explained_peaks"]:
    status = data.get("status")
    if status != _COMPLETED_RUN_STATUS:
      _fail_loudly(
          error_type="EMPTY_EXPLAINED_PEAKS",
          what_was_received=(
              f"explained_peaks=[] in {path!r} (status={status!r})"
          ),
          why_rejected=(
              "Empty list without 'status': "
              f"'{_COMPLETED_RUN_STATUS}'; tools also write [] when they "
              "failed or found no candidate, so coverage 0 would mislead."
          ),
          how_to_fix=(
              "Check the producing tool's status and output. If it failed or "
              "found no candidate, report that instead of a coverage value. "
              "If the output shows that a candidate was evaluated and "
              "explained no peak (also under a status other than 'success', "
              "e.g. a partial run that still scored candidates), ask the user "
              "to confirm, then report a coverage of 0 with that reason. "
              "Do not add or change a 'status' field in the file."
          ),
      )
    return []

  explained: list[dict[str, Any]] = []
  for idx, entry in enumerate(data["explained_peaks"]):
    mz = entry.get("mz") if isinstance(entry, dict) else None
    try:
      valid_mz = (
          isinstance(mz, (int, float))
          and not isinstance(mz, bool)
          and math.isfinite(mz)
          and mz > 0
      )
    except OverflowError:  # An integer literal beyond the float range.
      valid_mz = False
    if (
        not valid_mz
        or "annotation" not in entry
        # null is allowed: some producers explain a peak without a formula.
        or not isinstance(entry["annotation"], (str, type(None)))
    ):
      _fail_loudly(
          error_type="INVALID_EXPLAINED_PEAKS_SCHEMA",
          what_was_received=f"explained_peaks[{idx}]={entry!r} in {path!r}",
          why_rejected=(
              "Each entry must be {'mz': finite number > 0, 'annotation': "
              "str or null}."
          ),
          how_to_fix="Fix the entry's 'mz' and 'annotation' values.",
      )
    explained.append({"mz": float(mz), "annotation": entry["annotation"]})

  return explained


def _tool_failure(message: str) -> int:
  """Reports a tool failure (exit 1, `tool_failure` manifest on stdout)."""
  sys.stderr.write(f"[spectral-coverage] TOOL_FAILURE: {message}\n")
  sys.stdout.write(
      json.dumps({
          "status": "tool_failure",
          "skill": "spectral-coverage",
          "output_file": None,
          "error": message,
      })
      + "\n"
  )
  return 1


def calculate_spectral_coverage(
    observed_peaks: Sequence[dict[str, float]],
    explained_peaks: Sequence[dict[str, Any]],
    *,
    fragment_tolerance_ppm: float,
    fragment_tolerance_da: float,
) -> dict[str, Any]:
  """Computes MS2 peak-count and intensity-weighted spectral coverage.

  Each explained peak mz_j is assigned to the nearest observed peak mz_i (tie:
  lower m/z) with |mz_i - mz_j| <= max(mz_i * ppm * 1e-6, da), so one
  explanation never marks two observed peaks. An observed peak with any
  assigned explanation counts once (count and intensity). Inputs are assumed
  validated by the CLI loaders; error_ppm is unsigned, relative to mz_i.

  Args:
    observed_peaks: Sorted {'mz', 'intensity'} dicts, positive total intensity.
    explained_peaks: {'mz', 'annotation'} dicts; empty gives coverage 0.
    fragment_tolerance_ppm: Relative m/z tolerance in ppm (>= 0).
    fragment_tolerance_da: Absolute m/z tolerance floor in Da (>= 0).

  Returns:
    Dictionary with coverage metrics, matched_peaks, and unexplained_peaks.
  """
  matched_peaks: list[dict[str, Any]] = []
  unexplained_peaks: list[dict[str, float]] = []
  matched_explained_count = 0
  total_intensity = sum(p["intensity"] for p in observed_peaks)

  observed_mz = [obs["mz"] for obs in observed_peaks]
  windows_da = [
      max(mz * fragment_tolerance_ppm * _PPM_FACTOR, fragment_tolerance_da)
      for mz in observed_mz
  ]

  # Assign every explained peak to its nearest observed peak whose window
  # contains it (ties: lower observed m/z, i.e. the first in sorted order).
  assigned: list[list[dict[str, Any]]] = [[] for _ in observed_peaks]
  for expl in explained_peaks:
    expl_mz = expl["mz"]
    best_obs_idx: int | None = None
    best_error_da = math.inf
    for obs_idx, obs_mz in enumerate(observed_mz):
      error_da = abs(obs_mz - expl_mz)
      if error_da <= windows_da[obs_idx] and error_da < best_error_da:
        best_obs_idx = obs_idx
        best_error_da = error_da
    if best_obs_idx is None:
      continue
    matched_explained_count += 1
    assigned[best_obs_idx].append({
        "explained_mz": expl_mz,
        "annotation": expl["annotation"],
        "error_da": best_error_da,
        "error_ppm": best_error_da / observed_mz[best_obs_idx] / _PPM_FACTOR,
    })

  for obs, obs_mz, window_da, matches in zip(
      observed_peaks, observed_mz, windows_da, assigned
  ):
    obs_intensity = obs["intensity"]
    if matches:
      matches.sort(key=lambda m: (m["error_da"], m["explained_mz"]))
      matched_peaks.append({
          "mz": obs_mz,
          "intensity": obs_intensity,
          "matching_window_da": window_da,
          "best_annotation": matches[0]["annotation"],
          "best_error_da": matches[0]["error_da"],
          "best_error_ppm": matches[0]["error_ppm"],
          "matching_explanations": matches,
      })
    else:
      unexplained_peaks.append({"mz": obs_mz, "intensity": obs_intensity})

  matched_intensity = sum(p["intensity"] for p in matched_peaks)
  return {
      "total_count": len(observed_peaks),
      "matched_count": len(matched_peaks),
      "unexplained_count": len(unexplained_peaks),
      "explained_input_count": len(explained_peaks),
      "unmatched_explained_count": (
          len(explained_peaks) - matched_explained_count
      ),
      "total_intensity": total_intensity,
      "matched_intensity": matched_intensity,
      "coverage_count_ratio": len(matched_peaks) / len(observed_peaks),
      "coverage_intensity_ratio": matched_intensity / total_intensity,
      "matched_peaks": matched_peaks,
      "unexplained_peaks": unexplained_peaks,
  }


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser; every flag is required."""
  parser = _ArgumentParser(
      description="Compute MS2 spectral coverage of explained peaks.",
      allow_abbrev=False,
  )
  parser.add_argument(
      "--peaks_file", required=True, help="Observed MS2 peaks (ms_peaks_v1)."
  )
  parser.add_argument(
      "--explained_peaks",
      required=True,
      help="JSON object with an 'explained_peaks' list of {mz, annotation}.",
  )
  parser.add_argument(
      "--fragment_tolerance_ppm",
      required=True,
      type=float,
      help="Relative m/z tolerance in ppm (>= 0).",
  )
  parser.add_argument(
      "--fragment_tolerance_da",
      required=True,
      type=float,
      help="Absolute m/z tolerance floor in Da (>= 0).",
  )
  parser.add_argument(
      "--output", required=True, help="Path of the output JSON file."
  )
  return parser


def _validate_args(args: argparse.Namespace) -> None:
  """Validates --output and the tolerance flags; exits 2 on invalid values."""
  if (
      not args.output
      or args.output.endswith(os.sep)
      or (os.altsep is not None and args.output.endswith(os.altsep))
      or os.path.isdir(args.output)
  ):
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"--output {args.output!r}",
        why_rejected=(
            "--output must name a file; it is empty, ends with a path "
            "separator or is an existing directory."
        ),
        how_to_fix=(
            "Pass a file path such as coverage.json in an existing directory."
        ),
    )
  tolerance_fix = (
      _REJECTED_VALUE_FIX
      + " Only if the task gives no tolerance at all, choose one that matches "
      "the instrument's fragment mass accuracy (the same tolerance the "
      "explanations were computed with, if known) and report the choice."
  )
  for flag, error_type, label in (
      ("fragment_tolerance_ppm", "INVALID_FRAGMENT_TOLERANCE_PPM", "ppm"),
      ("fragment_tolerance_da", "INVALID_FRAGMENT_TOLERANCE_DA", "Da"),
  ):
    value = getattr(args, flag)
    if not math.isfinite(value) or value < 0:
      _fail_loudly(
          error_type=error_type,
          what_was_received=f"--{flag}={value}",
          why_rejected=f"The {label} tolerance must be a finite number >= 0.",
          how_to_fix=tolerance_fix,
      )
  # Exact comparison: a user-supplied 0 disables that part of the window.
  if args.fragment_tolerance_ppm == 0 and args.fragment_tolerance_da == 0:
    _fail_loudly(
        error_type="INVALID_FRAGMENT_TOLERANCE",
        what_was_received=(
            f"--fragment_tolerance_ppm={args.fragment_tolerance_ppm}, "
            f"--fragment_tolerance_da={args.fragment_tolerance_da}"
        ),
        why_rejected="Both tolerances are 0, so the matching window is empty.",
        how_to_fix="At least one tolerance must be > 0. " + tolerance_fix,
    )


def _check_finite_window(
    observed_peaks: Sequence[dict[str, float]], args: argparse.Namespace
) -> None:
  """Rejects a ppm tolerance whose window overflows float64 (exit 2).

  The window `mz * ppm * 1e-6` is largest at the highest observed m/z, so this
  check covers every observed peak, matched or not, before any matching.
  """
  max_mz = max(p["mz"] for p in observed_peaks)
  if not math.isfinite(max_mz * args.fragment_tolerance_ppm * _PPM_FACTOR):
    _fail_loudly(
        error_type="INVALID_FRAGMENT_TOLERANCE_PPM",
        what_was_received=(
            f"--fragment_tolerance_ppm={args.fragment_tolerance_ppm} at "
            f"observed m/z {max_mz}"
        ),
        why_rejected="The matching window overflows float64.",
        how_to_fix=_REJECTED_VALUE_FIX,
    )


def _check_finite_result(
    result: dict[str, Any], args: argparse.Namespace
) -> None:
  """Rejects matched errors in ppm that overflow float64 (exit 2).

  An error in ppm can overflow only when the Da floor sets the window (an error
  within a ppm window is at most that ppm value); windows are checked up front
  by `_check_finite_window`.
  """
  for peak in result["matched_peaks"]:
    if not all(
        math.isfinite(m["error_ppm"]) for m in peak["matching_explanations"]
    ):
      _fail_loudly(
          error_type="INVALID_FRAGMENT_TOLERANCE_DA",
          what_was_received=(
              f"--fragment_tolerance_da={args.fragment_tolerance_da} at "
              f"observed m/z {peak['mz']}"
          ),
          why_rejected=(
              "A matched error in ppm overflows float64: the Da window is "
              "far wider than the observed m/z."
          ),
          how_to_fix=_REJECTED_VALUE_FIX,
      )


def main(argv: Sequence[str] | None = None) -> int:
  parser = _build_parser()
  args = parser.parse_args(argv)
  _validate_args(args)

  observed_peaks = _load_ms_peaks_v1(args.peaks_file)
  _check_finite_window(observed_peaks, args)
  explained_peaks = _load_explained_peaks(args.explained_peaks)
  total_intensity = sum(p["intensity"] for p in observed_peaks)
  if not math.isfinite(total_intensity):
    _fail_loudly(
        error_type="NON_FINITE_TOTAL_INTENSITY",
        what_was_received=(
            f"intensities in {args.peaks_file!r} summing to {total_intensity}"
        ),
        why_rejected="The intensities overflow float64 when summed.",
        how_to_fix=(
            "Rescale the intensities (e.g. relative to the base peak) with "
            "a spectrum preprocessing tool before computing the coverage."
        ),
    )

  result = calculate_spectral_coverage(
      observed_peaks=observed_peaks,
      explained_peaks=explained_peaks,
      fragment_tolerance_ppm=args.fragment_tolerance_ppm,
      fragment_tolerance_da=args.fragment_tolerance_da,
  )
  _check_finite_result(result, args)
  payload = {
      "schema_version": _OUTPUT_SCHEMA_VERSION,
      "computation_metadata": {
          "parameters_used": {
              "fragment_tolerance_ppm": args.fragment_tolerance_ppm,
              "fragment_tolerance_da": args.fragment_tolerance_da,
          },
      },
      **result,
  }
  # The output directory must exist; it is not created silently.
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
            "[spectral-coverage] WARNING: could not remove the temporary "
            f"file {tmp_path!r}: {cleanup_exc}\n"
        )
    return _tool_failure(f"could not write --output {args.output!r}: {exc}")

  manifest = {
      "status": "success",
      "skill": "spectral-coverage",
      "output_file": args.output,
      "matched_count": result["matched_count"],
      "total_count": result["total_count"],
      "unexplained_count": result["unexplained_count"],
      "explained_input_count": result["explained_input_count"],
      "unmatched_explained_count": result["unmatched_explained_count"],
      "coverage_count_ratio": result["coverage_count_ratio"],
      "coverage_intensity_ratio": result["coverage_intensity_ratio"],
      "jq_hint": (
          "jq '{matched_count, total_count, coverage_count_ratio, "
          "coverage_intensity_ratio, unexplained_peaks: "
          f".unexplained_peaks[:10]}}' {shlex.quote(args.output)}"
      ),
  }
  sys.stdout.write(json.dumps(manifest) + "\n")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
