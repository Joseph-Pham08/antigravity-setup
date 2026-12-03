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

"""MS2 spectrum preprocessing using matchms.filtering.

Merges identical m/z values, applies the matchms filter pipeline with explicit
parameters and writes ms_peaks_v1 JSON with intensities in [0.0, 1.0].

Citation:
  Huber, F. et al. matchms - processing and similarity evaluation of mass
  spectrometry data. Journal of Open Source Software 5(52), 2411 (2020).
  https://doi.org/10.21105/joss.02411
"""

# numpy<2.5: matchms 0.33.1 pulls numba, which uses removed np.row_stack.
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "matchms==0.33.1",
#   "numpy>=2.0.0,<2.5",
# ]
# ///

import argparse
import dataclasses
import json
import math
import os
import sys
import tempfile
from typing import Any, Literal, NoReturn

# numba JIT compilation dominates the run time for one small peak list
# (matchms 0.33.1: about 30-50 s with JIT, 5-17 s without).
os.environ["NUMBA_DISABLE_JIT"] = "1"

import matchms
from matchms import filtering
import numpy as np

_MS_LEVEL = 2

# Absorbs float formatting drift only (e.g. 153.05510000000001 vs 153.0551).
_PRECURSOR_MZ_AGREEMENT_TOLERANCE_DA = 1e-6

_LAYOUT_KEYS = {
    "A": ("peaks_mz", "peaks_intensities"),
    "B": ("peaks",),
    "C": ("mzs", "intensities"),
}
# Array layouts: (m/z key, intensity key, comma-separated strings allowed).
_ARRAY_LAYOUTS = {
    "A": ("peaks_mz", "peaks_intensities", False),
    "C": ("mzs", "intensities", True),
}
# schema_version/computation_metadata are accepted (and ignored) so that an
# ms_peaks_v1 file can be preprocessed as layout B.
_ALLOWED_INPUT_KEYS = frozenset(
    [k for keys in _LAYOUT_KEYS.values() for k in keys]
    + ["ms_level", "precursor_mz", "schema_version", "computation_metadata"]
)

_LAYOUT_HELP = (
    "exactly one of (A) 'peaks_mz' + 'peaks_intensities' arrays, (B) a "
    "'peaks' array of {'mz', 'intensity'} objects, or (C) 'mzs' + "
    "'intensities' arrays or comma-separated strings"
)
_ASK_USER_FIX = (
    "Report the parameters_used and the peak counts to the user and ask "
    "which filter value to change; do not loosen filters on your own."
)


@dataclasses.dataclass(frozen=True)
class PreprocessConfig:
  """User-supplied filter parameters (see SKILL.md Arguments)."""

  mz_from: float
  mz_to: float
  intensity_from: float
  n_max: int
  n_required: int
  mz_tolerance: float
  merge_duplicate_mz: Literal["sum", "max"]
  precursor_mz: float


@dataclasses.dataclass(frozen=True)
class StandardizedSpectrum:
  """Validated MS2 peak arrays (input order) and embedded precursor_mz."""

  peaks_mz: list[float]
  peaks_intensities: list[float]
  embedded_precursor_mz: float | None


class PreprocessingError(ValueError):
  """Rejected input or filter result; subclasses set ERROR_TYPE and fix."""

  error_type = "PREPROCESSING_ERROR"
  how_to_fix = (
      "Correct the input or flag value named in WHY_REJECTED and run again."
  )


class UnknownInputLayoutError(PreprocessingError):
  error_type = "UNKNOWN_INPUT_LAYOUT"
  how_to_fix = f"Rewrite the input as one JSON object with {_LAYOUT_HELP}."


class UnknownInputKeyError(PreprocessingError):
  error_type = "UNKNOWN_INPUT_KEY"
  how_to_fix = (
      "Rename the key to 'ms_level' or 'precursor_mz' if it carries that "
      "concept, otherwise remove it."
  )


class InvalidPeakArraysError(PreprocessingError):
  error_type = "INVALID_PEAK_ARRAYS"
  how_to_fix = (
      "Provide numeric m/z and intensity values of equal count, copied "
      "exactly from the measured spectrum."
  )


class MissingMsLevelError(PreprocessingError):
  error_type = "MISSING_MS_LEVEL"
  how_to_fix = (
      'Add `"ms_level": 2` only if it is an MS2 spectrum; if the MS level is '
      "unknown, ask the user."
  )


class InvalidMsLevelError(PreprocessingError):
  error_type = "INVALID_MS_LEVEL"
  how_to_fix = 'Write the MS level as the JSON integer 2 (not "2", "MS2", 2.0).'


class UnsupportedMsLevelError(PreprocessingError):
  error_type = "UNSUPPORTED_MS_LEVEL"
  how_to_fix = (
      "Only MS2 spectra are supported; do not relabel the spectrum, tell the "
      "user it is out of scope."
  )


class InvalidEmbeddedPrecursorMzError(PreprocessingError):
  error_type = "INVALID_EMBEDDED_PRECURSOR_MZ"
  how_to_fix = (
      "Make the input 'precursor_mz' a finite number > 0 equal to "
      "--precursor_mz, or remove it."
  )


class PrecursorMzMismatchError(PreprocessingError):
  error_type = "PRECURSOR_MZ_MISMATCH"
  how_to_fix = (
      "Find the correct precursor m/z (ask the user if unsure), pass it as "
      "--precursor_mz and fix or remove the input 'precursor_mz'."
  )


class InvalidPeaksError(PreprocessingError):
  error_type = "INVALID_PEAKS"
  how_to_fix = (
      "Provide the measured peaks: finite m/z > 0 and finite intensities "
      ">= 0 with at least one > 0."
  )


class TooFewPeaksError(PreprocessingError):
  error_type = "TOO_FEW_PEAKS_AFTER_FILTERING"
  how_to_fix = _ASK_USER_FIX


class NoPositiveIntensityError(PreprocessingError):
  error_type = "NO_POSITIVE_INTENSITY_AFTER_FILTERING"
  how_to_fix = _ASK_USER_FIX


def _exit_with_error(
    error_type: str, received: str, why: str, fix: str
) -> NoReturn:
  """Prints an ERROR_TYPE block to stderr and exits with code 2."""
  sys.stderr.write(
      f"ERROR_TYPE: {error_type}\nWHAT_WAS_RECEIVED: {received}\n"
      f"WHY_REJECTED: {why}\nHOW_TO_FIX: {fix}\n"
  )
  sys.exit(2)


def _tool_failure(message: str) -> NoReturn:
  """Reports a tool failure (stderr detail, stdout manifest) and exits 1."""
  sys.stderr.write(f"[spectrum-preprocessing] TOOL_FAILURE: {message}\n")
  sys.stdout.write(
      json.dumps({
          "status": "tool_failure",
          "skill": "spectrum-preprocessing",
          "output_file": None,
          "error": message,
      })
      + "\n"
  )
  sys.exit(1)


def _standardize_format(raw_data: Any) -> StandardizedSpectrum:
  """Validates a raw MS2 spectrum JSON object and converts it to arrays."""
  if not isinstance(raw_data, dict):
    raise UnknownInputLayoutError(
        f"The input JSON root is a {type(raw_data).__name__}, not an object."
    )
  unknown = sorted(set(raw_data) - _ALLOWED_INPUT_KEYS)
  if unknown:
    raise UnknownInputKeyError(
        f"Unknown input key(s) {unknown}. Accepted keys: "
        f"{sorted(_ALLOWED_INPUT_KEYS)}."
    )
  schema_version = raw_data.get("schema_version")
  if schema_version is not None and schema_version != "ms_peaks_v1":
    raise UnknownInputLayoutError(
        f"'schema_version' is {schema_version!r}; only 'ms_peaks_v1' is "
        "understood."
    )
  _check_ms_level(raw_data)
  peaks_mz, peaks_intensities = _parse_peak_arrays(raw_data)
  _validate_peaks(peaks_mz, peaks_intensities)
  return StandardizedSpectrum(
      peaks_mz=peaks_mz,
      peaks_intensities=peaks_intensities,
      embedded_precursor_mz=_parse_embedded_precursor_mz(raw_data),
  )


def _check_ms_level(raw_data: dict[str, Any]) -> None:
  """Requires `ms_level` to be the JSON integer 2."""
  ms_level = raw_data.get("ms_level")
  if ms_level is None:
    raise MissingMsLevelError("Input spectrum JSON has no 'ms_level' field.")
  # bool is a subclass of int in Python; `true` is not an MS level.
  if isinstance(ms_level, bool) or not isinstance(ms_level, int):
    raise InvalidMsLevelError(
        f"'ms_level' is {ms_level!r} ({type(ms_level).__name__}); it must be "
        "the JSON integer 2."
    )
  if ms_level != _MS_LEVEL:
    raise UnsupportedMsLevelError(
        f"Unsupported MS{ms_level} spectrum; only MS2 is supported."
    )


def _parse_embedded_precursor_mz(raw_data: dict[str, Any]) -> float | None:
  embedded = raw_data.get("precursor_mz")
  if embedded is None:
    return None
  try:
    valid = (
        not isinstance(embedded, bool)
        and isinstance(embedded, (int, float))
        and math.isfinite(embedded)
        and embedded > 0
    )
  except OverflowError:  # An integer literal beyond the float range.
    valid = False
  if not valid:
    raise InvalidEmbeddedPrecursorMzError(
        f"Input JSON 'precursor_mz' is {embedded!r}; it must be a finite JSON "
        "number > 0."
    )
  return float(embedded)


def _json_number(value: Any, what: str) -> float:
  """Returns a JSON number as float; rejects booleans, strings and others."""
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    raise InvalidPeakArraysError(
        f"{what} is {value!r} ({type(value).__name__}); it must be a number."
    )
  try:
    return float(value)
  except OverflowError as exc:  # An integer literal beyond the float range.
    raise InvalidPeakArraysError(
        f"{what} is an integer too large for a floating-point number."
    ) from exc


def _to_float_list(values: Any, field: str, allow_csv: bool) -> list[float]:
  """Parses a JSON number list (or, if allowed, a comma-separated string)."""
  if allow_csv and isinstance(values, str):
    tokens = values.split(",")
    # Tolerate a single trailing comma; an empty interior token would shift
    # every later value and silently re-pair m/z with intensity.
    if len(tokens) > 1 and not tokens[-1].strip():
      tokens.pop()
    empty = [i for i, v in enumerate(tokens) if not v.strip()]
    if empty and values.strip():
      raise InvalidPeakArraysError(
          f"'{field}' has empty comma-separated value(s) at 0-based "
          f"position(s) {empty}."
      )
    tokens = [v for v in tokens if v.strip()]
    try:
      return [float(v) for v in tokens]
    except ValueError as exc:
      raise InvalidPeakArraysError(
          f"Failed to parse '{field}' as comma-separated numbers: {exc}"
      ) from exc
  if not isinstance(values, list):
    raise InvalidPeakArraysError(
        f"'{field}' must be a list of numbers"
        + (" or a comma-separated string." if allow_csv else ".")
    )
  return [_json_number(v, f"'{field}'[{i}]") for i, v in enumerate(values)]


def _detect_layout(data: dict[str, Any]) -> str:
  """Returns the single layout ("A", "B" or "C") whose keys are present."""
  present = [
      name
      for name, keys in _LAYOUT_KEYS.items()
      if any(k in data for k in keys)
  ]
  if len(present) != 1:
    raise UnknownInputLayoutError(
        f"Found peak keys of layout(s) {present or 'none'}; the input must "
        f"contain {_LAYOUT_HELP}."
    )
  layout = present[0]
  missing = [k for k in _LAYOUT_KEYS[layout] if k not in data]
  if missing:
    raise UnknownInputLayoutError(
        f"Layout {layout} is incomplete: missing {missing}."
    )
  return layout


def _parse_peak_arrays(data: dict[str, Any]) -> tuple[list[float], list[float]]:
  """Extracts (m/z, intensity) lists from layout A, B or C."""
  layout = _detect_layout(data)
  if layout == "B":
    peaks_mz, peaks_intensities = _parse_peak_objects(data["peaks"])
  else:
    mz_key, int_key, allow_csv = _ARRAY_LAYOUTS[layout]
    peaks_mz = _to_float_list(data[mz_key], mz_key, allow_csv)
    peaks_intensities = _to_float_list(data[int_key], int_key, allow_csv)
  if len(peaks_mz) != len(peaks_intensities):
    raise InvalidPeakArraysError(
        f"Peak m/z and intensity arrays differ in length ({len(peaks_mz)} vs "
        f"{len(peaks_intensities)})."
    )
  return peaks_mz, peaks_intensities


def _parse_peak_objects(peaks: Any) -> tuple[list[float], list[float]]:
  """Parses layout B (`peaks: [{"mz", "intensity"}, ...]`)."""
  if not isinstance(peaks, list):
    raise InvalidPeakArraysError("'peaks' must be a list of objects.")
  peaks_mz = []
  peaks_intensities = []
  for i, peak in enumerate(peaks):
    if not isinstance(peak, dict) or set(peak) != {"mz", "intensity"}:
      raise InvalidPeakArraysError(
          f"Peak at index {i} must be an object with exactly the keys 'mz' "
          f"and 'intensity'; got {peak!r}."
      )
    peaks_mz.append(_json_number(peak["mz"], f"'mz' of peak {i}"))
    peaks_intensities.append(
        _json_number(peak["intensity"], f"'intensity' of peak {i}")
    )
  return peaks_mz, peaks_intensities


def _validate_peaks(
    peaks_mz: list[float], peaks_intensities: list[float]
) -> None:
  """Rejects values that normalize_intensities would silently turn invalid."""
  if not peaks_mz:
    raise InvalidPeaksError("The input spectrum contains no peaks.")
  bad_mz = [m for m in peaks_mz if not math.isfinite(m) or m <= 0]
  if bad_mz:
    raise InvalidPeaksError(
        f"Peak m/z values must be finite and > 0; got {bad_mz[:5]}."
    )
  bad_int = [i for i in peaks_intensities if not math.isfinite(i) or i < 0]
  if bad_int:
    raise InvalidPeaksError(
        f"Peak intensities must be finite and >= 0; got {bad_int[:5]}."
    )
  if max(peaks_intensities) <= 0:
    raise InvalidPeaksError(
        "All peak intensities are 0; the spectrum cannot be normalized."
    )


def _merge_duplicate_mz(
    peaks_mz: list[float],
    peaks_intensities: list[float],
    *,
    mode: Literal["sum", "max"],
) -> tuple[list[float], list[float]]:
  """Sorts peaks by m/z and merges exactly identical m/z ("sum" or "max").

  Exact equality is deliberate: merging merely close peaks would be a
  centroiding decision this tool does not make.
  """
  if mode not in ("sum", "max"):
    raise ValueError(f"mode must be 'sum' or 'max', got {mode!r}.")
  merged: dict[float, float] = {}
  for mz, intensity in zip(peaks_mz, peaks_intensities):
    if mz not in merged:
      merged[mz] = intensity
    elif mode == "sum":
      merged[mz] += intensity
    else:
      merged[mz] = max(merged[mz], intensity)
  mz_sorted = sorted(merged)
  return mz_sorted, [merged[mz] for mz in mz_sorted]


def _check_embedded_precursor(
    embedded_precursor_mz: float | None, precursor_mz: float
) -> None:
  """Rejects an input JSON precursor_mz that disagrees with --precursor_mz."""
  if embedded_precursor_mz is None:
    return
  diff = abs(embedded_precursor_mz - precursor_mz)
  if diff > _PRECURSOR_MZ_AGREEMENT_TOLERANCE_DA:
    raise PrecursorMzMismatchError(
        f"--precursor_mz {precursor_mz!r} disagrees with the input JSON "
        f"'precursor_mz' {embedded_precursor_mz!r} by {diff:.3g} Da (> "
        f"{_PRECURSOR_MZ_AGREEMENT_TOLERANCE_DA} Da)."
    )


def _apply_filters(
    spectrum: matchms.Spectrum, config: PreprocessConfig
) -> tuple[matchms.Spectrum | None, int]:
  """Runs the matchms pipeline.

  Returns the result (None if rejected) and the peak count before
  require_minimum_number_of_peaks, which returns None without a count.
  """
  # Normalising before the m/z window keeps output intensities relative to
  # the measured base peak whatever window is chosen.
  spectrum = filtering.normalize_intensities(spectrum, scaling=None)
  if spectrum is not None:
    spectrum = filtering.select_by_mz(
        spectrum, mz_from=config.mz_from, mz_to=config.mz_to
    )
  # Precursor removal runs before select_by_relative_intensity, so the
  # relative cut-off refers to the strongest peak left after both peak
  # removals, whether the precursor is cut by --mz_to or by --mz_tolerance.
  if spectrum is not None and config.mz_tolerance > 0.0:
    spectrum = filtering.remove_peaks_around_precursor_mz(
        spectrum, mz_tolerance=config.mz_tolerance
    )

  # All-zero remaining peaks would make select_by_relative_intensity compute
  # 0/0 (numpy RuntimeWarning, all peaks dropped); name the real cause instead.
  if (
      spectrum is not None
      and len(spectrum.peaks.mz) > 0
      and float(np.max(spectrum.peaks.intensities)) <= 0.0
  ):
    raise NoPositiveIntensityError(
        f"All {len(spectrum.peaks.mz)} peaks left after the m/z window "
        f"[{config.mz_from}, {config.mz_to}] and the precursor filter have "
        f"intensity 0. parameters_used={dataclasses.asdict(config)}."
    )

  if spectrum is not None:
    # intensity_to=1.0: after normalisation only intensity_from removes peaks.
    spectrum = filtering.select_by_relative_intensity(
        spectrum, intensity_from=config.intensity_from, intensity_to=1.0
    )
  if spectrum is not None:
    # The cap is n_max alone; the minimum is enforced by the next filter.
    spectrum = filtering.reduce_to_number_of_peaks(
        spectrum, n_required=1, n_max=config.n_max, ratio_desired=None
    )

  peaks_passing_filters = 0 if spectrum is None else len(spectrum.peaks.mz)
  if spectrum is not None:
    spectrum = filtering.require_minimum_number_of_peaks(
        spectrum, n_required=config.n_required, ratio_required=None
    )
  return spectrum, peaks_passing_filters


def preprocess_spectrum(
    raw_data: Any,
    config: PreprocessConfig,
) -> dict[str, Any]:
  """Applies the preprocessing pipeline; returns an ms_peaks_v1 dict."""
  standardized = _standardize_format(raw_data)
  _check_embedded_precursor(
      standardized.embedded_precursor_mz, config.precursor_mz
  )
  mz_merged, intensities_merged = _merge_duplicate_mz(
      standardized.peaks_mz,
      standardized.peaks_intensities,
      mode=config.merge_duplicate_mz,
  )
  spectrum = matchms.Spectrum(
      mz=np.array(mz_merged, dtype=np.float64),
      intensities=np.array(intensities_merged, dtype=np.float64),
      metadata={"precursor_mz": float(config.precursor_mz)},
      metadata_harmonization=False,
  )
  peaks_before = len(mz_merged)

  filtered_spectrum, peaks_passing = _apply_filters(spectrum, config)
  if filtered_spectrum is None or peaks_passing < config.n_required:
    raise TooFewPeaksError(
        f"Spectrum rejected: fewer than {config.n_required} peaks remained "
        f"after filtering ({peaks_passing}/{peaks_before} peaks retained) "
        f"with parameters_used={dataclasses.asdict(config)}."
    )

  mz_out = [float(x) for x in filtered_spectrum.peaks.mz.tolist()]
  int_out = [float(x) for x in filtered_spectrum.peaks.intensities.tolist()]
  peaks = [{"mz": m, "intensity": i} for m, i in zip(mz_out, int_out)]

  return {
      "schema_version": "ms_peaks_v1",
      "ms_level": _MS_LEVEL,
      "computation_metadata": {
          "matchms_version": matchms.__version__,
          "parameters_used": dataclasses.asdict(config),
          "duplicate_mz_peaks_merged": (
              len(standardized.peaks_mz) - peaks_before
          ),
          "peaks_before_filtering": peaks_before,
          "peaks_after_filtering": len(peaks),
      },
      "peaks": peaks,
  }


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser that reports usage errors as an ERROR_TYPE block."""

  def error(self, message: str) -> NoReturn:
    self.print_usage(sys.stderr)
    _exit_with_error(
        error_type="INVALID_ARGUMENTS",
        received="the command-line arguments",
        why=message,
        fix="Pass every required flag once by full name; see --help.",
    )


# (flag, type, choices, help); every flag is required.
_FLAGS = (
    ("--raw_spectrum_file", str, None, "Raw MS2 spectrum JSON (layout A/B/C)."),
    ("--output", str, None, "Output ms_peaks_v1 JSON path."),
    ("--precursor_mz", float, None, "Observed precursor m/z (Da, > 0)."),
    (
        "--merge_duplicate_mz",
        str,
        ("sum", "max"),
        "Merge identical m/z: sum or max intensity.",
    ),
    ("--mz_from", float, None, "select_by_mz mz_from: min m/z (Da, >= 0)."),
    ("--mz_to", float, None, "select_by_mz mz_to: max m/z (Da, > mz_from)."),
    (
        "--intensity_from",
        float,
        None,
        "select_by_relative_intensity intensity_from in [0.0, 1.0].",
    ),
    ("--n_max", int, None, "reduce_to_number_of_peaks n_max (>= 1)."),
    (
        "--n_required",
        int,
        None,
        "require_minimum_number_of_peaks n_required (1..n_max).",
    ),
    (
        "--mz_tolerance",
        float,
        None,
        "remove_peaks_around_precursor_mz tolerance (Da, >= 0; 0.0 = off).",
    ),
)


def _build_parser() -> argparse.ArgumentParser:
  parser = _ArgumentParser(
      description="Preprocess an MS2 spectrum with matchms into ms_peaks_v1.",
      allow_abbrev=False,
  )
  for name, type_, choices, help_text in _FLAGS:
    parser.add_argument(
        name, type=type_, choices=choices, required=True, help=help_text
    )
  return parser


def _validate_args(args: argparse.Namespace) -> None:
  """Rejects out-of-range parameters loudly (exit 2) before any processing."""
  checks = [
      (
          math.isfinite(args.precursor_mz) and args.precursor_mz > 0,
          "INVALID_PRECURSOR_MZ",
          f"--precursor_mz={args.precursor_mz}",
          "--precursor_mz finite and > 0",
      ),
      (
          math.isfinite(args.mz_from)
          and math.isfinite(args.mz_to)
          and 0 <= args.mz_from < args.mz_to,
          "INVALID_MZ_RANGE",
          f"--mz_from={args.mz_from}, --mz_to={args.mz_to}",
          "finite values with 0 <= --mz_from < --mz_to",
      ),
      (
          math.isfinite(args.intensity_from)
          and 0.0 <= args.intensity_from <= 1.0,
          "INVALID_INTENSITY_FROM",
          f"--intensity_from={args.intensity_from}",
          "--intensity_from in [0.0, 1.0]",
      ),
      (
          args.n_max >= 1 and 1 <= args.n_required <= args.n_max,
          "INVALID_PEAK_COUNTS",
          f"--n_max={args.n_max}, --n_required={args.n_required}",
          "integers with 1 <= --n_required <= --n_max",
      ),
      (
          math.isfinite(args.mz_tolerance) and args.mz_tolerance >= 0.0,
          "INVALID_MZ_TOLERANCE",
          f"--mz_tolerance={args.mz_tolerance}",
          "--mz_tolerance finite and >= 0 (0.0 disables it)",
      ),
  ]
  for ok, error_type, received, rule in checks:
    if not ok:
      _exit_with_error(
          error_type, received, f"Required: {rule}.", f"Pass {rule}."
      )


def main(argv: list[str] | None = None) -> None:
  args = _build_parser().parse_args(argv)
  _validate_args(args)
  received = f"--raw_spectrum_file {args.raw_spectrum_file!r}"

  if not os.path.isfile(args.raw_spectrum_file):
    _exit_with_error(
        error_type="INPUT_FILE_NOT_FOUND",
        received=received,
        why="The file does not exist or is not a regular file.",
        fix="Provide the path of an existing MS2 spectrum JSON file.",
    )
  fields = dataclasses.fields(PreprocessConfig)
  config = PreprocessConfig(**{f.name: getattr(args, f.name) for f in fields})

  try:
    with open(args.raw_spectrum_file, "r", encoding="utf-8-sig") as f:
      raw_data = json.load(f)
  # ValueError covers JSONDecodeError, UnicodeDecodeError and integer
  # literals beyond Python's int-conversion limit; RecursionError covers
  # deeply nested arrays.
  except (ValueError, RecursionError) as exc:
    _exit_with_error(
        error_type="INVALID_INPUT_JSON",
        received=received,
        why=f"The file is not valid UTF-8 JSON: {exc}",
        fix=f"Convert the spectrum into one JSON object with {_LAYOUT_HELP}.",
    )
  except OSError as exc:
    _exit_with_error(
        error_type="INPUT_FILE_UNREADABLE",
        received=received,
        why=f"The file could not be read: {exc}",
        fix="Make the file readable or pass a readable copy.",
    )

  try:
    result = preprocess_spectrum(raw_data, config)
  except PreprocessingError as exc:
    _exit_with_error(
        exc.error_type,
        f"{received}, --precursor_mz {args.precursor_mz!r}",
        str(exc),
        exc.how_to_fix,
    )

  out_abs = os.path.abspath(args.output)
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
      json.dump(result, f, indent=2, allow_nan=False)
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
            "[spectrum-preprocessing] WARNING: could not remove the "
            f"temporary file {tmp_path!r}: {cleanup_exc}\n"
        )
    _tool_failure(f"could not write --output {args.output!r}: {exc}")

  info = result["computation_metadata"]
  print(
      json.dumps({
          "status": "success",
          "duplicate_mz_peaks_merged": info["duplicate_mz_peaks_merged"],
          "peaks_before_filtering": info["peaks_before_filtering"],
          "peaks_after_filtering": info["peaks_after_filtering"],
          "output_file": out_abs,
      })
  )


if __name__ == "__main__":
  main()
