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

"""SIRIUS 6.2.2 wrapper for MS2 formula identification and fragmentation trees.

Every number comes from SIRIUS 6.2.2 (Dührkop et al., Nat. Methods 2019;
Böcker & Dührkop, J. Cheminf. 2016); this wrapper only converts inputs/outputs.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

import argparse
import csv
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, NoReturn
import zipfile

import sirius_setup

# Field size limit (128 MB) for reading SIRIUS summary TSV files.
_MAX_TSV_FIELD_BYTES = 2**27
# Max length of the manifest `error` text; the full text goes to stderr.
_MAX_MANIFEST_ERROR_CHARS = 2000

# SIRIUS 6.2.2 ships only orbitrap/qtof profiles; `-p fticr` fails.
VALID_PROFILES = ("orbitrap", "qtof")

# `sirius formula --bottom-up-search` values (SIRIUS 6.2.2 `formula --help`).
BOTTOM_UP_SEARCH_MODES = ("DISABLED", "CUSTOM", "BOTTOM_UP_ONLY")
# Applies the -E/-e alphabet to bottom-up (database) formulas too (default
# `false` in SIRIUS 6.2.2).
_BOTTOM_UP_ALPHABET_CONFIG = (
    "--FormulaSearchSettings.applyFormulaConstraintsToBottomUp=true"
)
# Result-affecting SIRIUS 6.2.2 settings, passed explicitly so a different
# SIRIUS default cannot change results silently. Profile-dependent values come
# from orbitrap.profile (chemistry_base-5.4.0); qtof.profile overrides nothing,
# so qtof uses chemistry_base.auto.config. Allowed deviations come from
# --ppm-max / --ppm-max-ms2 and are not pinned.
_PROFILE_PINNED_SIRIUS_CONFIG: dict[str, dict[str, str]] = {
    "orbitrap": {
        "MedianNoiseIntensity": "0.01",
        "MS1MassDeviation.standardMassDeviation": "5.0 ppm",
        "MS1MassDeviation.massDifferenceDeviation": "2.0 ppm",
        "MS2MassDeviation.standardMassDeviation": "5.0 ppm",
    },
    "qtof": {
        "MedianNoiseIntensity": "0.015",
        "MS1MassDeviation.standardMassDeviation": "10.0 ppm",
        "MS1MassDeviation.massDifferenceDeviation": "5.0 ppm",
        "MS2MassDeviation.standardMassDeviation": "10.0 ppm",
    },
}
# Profile-independent defaults of the SIRIUS 6.2.2 JARs (`*.auto.config` in
# chemistry_base, preprocessing and fragmentation_tree_construction 5.4.0).
_PINNED_SIRIUS_CONFIG: dict[str, str] = {
    # Peak preprocessing: relative intensity threshold and top-N peak cutoff.
    "NoiseThresholdSettings.intensityThreshold": "0.005",
    "NoiseThresholdSettings.maximalNumberOfPeaks": "60",
    "NoiseThresholdSettings.basePeak": "NOT_PRECURSOR",
    "NoiseThresholdSettings.absoluteThreshold": "0",
    # Hypothesis-driven MS2 recalibration (changes tree scores).
    "ForbidRecalibration": "ALLOWED",
    # Heuristic tree computation above these precursor m/z values.
    "UseHeuristic.useHeuristicAboveMz": "300",
    "UseHeuristic.useOnlyHeuristicAboveMz": "650",
    # CUSTOM bottom-up mode: de novo only below 400 m/z, database above 0 m/z.
    "FormulaSearchSettings.performDeNovoBelowMz": "400",
    "FormulaSearchSettings.performBottomUpAboveMz": "0",
    # Adduct switches allowed within the MS2 spectrum.
    "PossibleAdductSwitches": "[M+Na]+:[M+H]+,[M+K]+:[M+H]+,[M+Cl]-:[M-H]-",
    # At least one candidate per ionization is reported.
    "NumberOfCandidatesPerIonization": "1",
}
# Logged by SIRIUS 6.2.2 when `--compound-timeout` cancels a compound (exit 0).
_SIRIUS_COMPOUND_TIMEOUT_MESSAGE = "Timeout reached!"
# SIRIUS 6.2.2 can log an error and still exit 0 without results (e.g.
# `-p fticr`). Only a `SEVERE` line marks this: harmless exceptions (e.g. a
# read-only `sirius.log.0.lck`) also occur in runs that find no candidate.
_SIRIUS_SEVERE_MARKER = "SEVERE"
_SIRIUS_ERROR_MARKERS = (_SIRIUS_SEVERE_MARKER, "Exception")


def _pinned_sirius_config(profile: str) -> dict[str, str]:
  """Returns the SIRIUS config values pinned for the `-p` `profile`."""
  return {**_PROFILE_PINNED_SIRIUS_CONFIG[profile], **_PINNED_SIRIUS_CONFIG}


def _sirius_error_lines(stderr: str) -> list[str]:
  """Returns SEVERE/Exception lines (no `at ...` frames); [] without SEVERE."""
  lines = [
      line.strip()
      for line in stderr.splitlines()
      if any(marker in line for marker in _SIRIUS_ERROR_MARKERS)
      and not line.strip().startswith("at ")
  ]
  if not any(_SIRIUS_SEVERE_MARKER in line for line in lines):
    return []
  return lines


# Monomeric singly charged adducts supported by SIRIUS 6.2.2 tree scoring, keyed
# by Fiehn name: (SIRIUS spelling written as `>ionization`, elements of SIRIUS'
# adduct part that must be in a de novo alphabet, else SIRIUS silently returns
# no candidates). `[M+IsoProp+H]+` is spelled `[M+C3H8O+H]+` because SIRIUS
# parses "IsoProp" as I + Pr. Each entry was verified on caffeine with SIRIUS
# 6.2.2. `[M]+`/`[M]-` are excluded: radical ions in Fiehn notation but
# intrinsically charged ions in SIRIUS, giving formulas off by one H.
_SUPPORTED_SIRIUS_ADDUCTS: dict[str, tuple[str, frozenset[str]]] = {
    "[M+H]+": ("[M+H]+", frozenset()),
    "[M+Na]+": ("[M+Na]+", frozenset()),
    "[M+K]+": ("[M+K]+", frozenset()),
    "[M+NH4]+": ("[M+NH4]+", frozenset({"H", "N"})),
    "[M+H-H2O]+": ("[M+H-H2O]+", frozenset()),
    "[M+H-2H2O]+": ("[M+H-2H2O]+", frozenset()),
    "[M+CH3OH+H]+": ("[M+CH3OH+H]+", frozenset({"C", "H", "O"})),
    "[M+ACN+H]+": ("[M+ACN+H]+", frozenset({"C", "H", "N"})),
    "[M+ACN+Na]+": ("[M+ACN+Na]+", frozenset({"C", "H", "N"})),
    "[M+2ACN+H]+": ("[M+2ACN+H]+", frozenset({"C", "H", "N"})),
    "[M+DMSO+H]+": ("[M+DMSO+H]+", frozenset({"C", "H", "O", "S"})),
    "[M+IsoProp+H]+": ("[M+C3H8O+H]+", frozenset({"C", "H", "O"})),
    "[M+2Na-H]+": ("[M+2Na-H]+", frozenset({"Na"})),
    "[M+2K-H]+": ("[M+2K-H]+", frozenset({"K"})),
    "[M-H]-": ("[M-H]-", frozenset()),
    "[M-H2O-H]-": ("[M-H2O-H]-", frozenset()),
    "[M+Cl]-": ("[M+Cl]-", frozenset()),
    "[M+Br]-": ("[M+Br]-", frozenset()),
    "[M+FA-H]-": ("[M+HCOO]-", frozenset({"C", "H", "O"})),
    "[M+Hac-H]-": ("[M+CH3COO]-", frozenset({"C", "H", "O"})),
    "[M+TFA-H]-": ("[M+TFA-H]-", frozenset({"C", "H", "O", "F"})),
    "[M+Na-2H]-": ("[M+Na-2H]-", frozenset({"Na"})),
    "[M+K-2H]-": ("[M+K-2H]-", frozenset({"K"})),
}
# SIRIUS spelling -> Fiehn name (the inverse of `_SUPPORTED_SIRIUS_ADDUCTS`).
_SIRIUS_TO_FIEHN_ADDUCT: dict[str, str] = {
    spelling: fiehn
    for fiehn, (spelling, _) in _SUPPORTED_SIRIUS_ADDUCTS.items()
}
# Trailing charge of a bracket adduct name, e.g. `2+` in `[M+2H]2+` or `++`.
_ADDUCT_CHARGE_RE = re.compile(r"^\[.*\](\d*)([+-]+)$")

# Element symbols accepted in `--elements` and `--formula` (IUPAC, Z = 1-118).
_ELEMENT_SYMBOLS = frozenset("""
    H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni
    Cu Zn Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe
    Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au
    Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf Es Fm Md No Lr Rf
    Db Sg Bh Hs Mt Ds Rg Cn Nh Fl Mc Lv Ts Og
""".split())
_FORMULA_TOKEN_RE = re.compile(r"([A-Z][a-z]?)(\d*)")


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


def _require_writable_dir(path: str, purpose: str, *, create: bool) -> str:
  """Verify `path` is a writable directory (created first if `create`).

  Exits 2 with `UNWRITABLE_DIRECTORY` otherwise.
  """
  try:
    if create:
      os.makedirs(path, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path, prefix=".probe_w_", delete=True):
      pass
  except OSError as exc:
    _fail_loudly(
        error_type="UNWRITABLE_DIRECTORY",
        what_was_received=f"{purpose}={path!r} ({exc})",
        why_rejected=(
            "The directory cannot be created or written to."
            if create
            else "The directory does not exist or cannot be written to."
        ),
        how_to_fix=(
            "Pass a writable directory, or (for --binary_install_directory) "
            "one that already contains SIRIUS 6.2.2 and ExtractTrees.jar."
            if create
            else (
                "Create the directory first or pass an --output path in an "
                "existing, writable directory."
            )
        ),
    )
  return path


def _tool_failure(error: str) -> NoReturn:
  """Print `error` to stderr and a single-line tool_failure manifest; exit 1."""
  print(f"ERROR: {error}", file=sys.stderr)
  if len(error) > _MAX_MANIFEST_ERROR_CHARS:
    error = (
        error[:_MAX_MANIFEST_ERROR_CHARS]
        + " ... (truncated; full message on stderr)"
    )
  print(
      json.dumps({
          "status": "tool_failure",
          "skill": "sirius",
          "output_file": None,
          "error": error,
      })
  )
  sys.exit(1)


def write_sirius_ms_file(
    *,
    peaks: list[dict[str, float]],
    precursor_mz: float,
    adduct: str,
    output_path: str,
) -> None:
  """Write a SIRIUS `.ms` input file (no `>charge`, no `>formula` header).

  SIRIUS derives the charge from `>ionization`; a `>formula` header could be
  silently changed by SIRIUS' input auto-repair, so it goes to `--formulas`.
  """
  lines = [
      ">compound unknown_query",
      f">parentmass {precursor_mz}",
      f">ionization {adduct.strip()}",
      "",
      ">ms2",
  ]
  for peak in peaks:
    lines.append(f"{peak['mz']} {peak['intensity']}")
  with open(output_path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")


def _run(cmd: list[str], timeout_s: int) -> subprocess.CompletedProcess[str]:
  """Logs and runs `cmd` with captured text output (exit code not checked)."""
  print(f"[sirius] Running: {' '.join(cmd)}", file=sys.stderr)
  return subprocess.run(
      cmd, capture_output=True, text=True, timeout=timeout_s, check=False
  )


def run_sirius_formulas(
    sirius_bin: str,
    *,
    ms_file: str,
    project_dir: str,
    profile: str,
    precursor_tolerance_ppm: float,
    fragment_tolerance_ppm: float,
    elements: str,
    candidates: int,
    bottom_up_search: str,
    formula: str | None,
    timeout_s: int,
) -> subprocess.CompletedProcess[str]:
  """Runs `sirius formula` (process result not checked).

  `elements` goes to both -E (de novo alphabet) and -e (detectable/fallback
  elements, so SIRIUS cannot add S, Br, Cl, B or Se on its own).
  """
  # fmt: off
  cmd = [
      sirius_bin,
      "--input", ms_file,
      "--output", project_dir,
      "config",
      _BOTTOM_UP_ALPHABET_CONFIG,
      *(
          f"--{key}={value}"
          for key, value in _pinned_sirius_config(profile).items()
      ),
      "formula",
      "-p", profile,
      "--ppm-max", str(precursor_tolerance_ppm),
      "--ppm-max-ms2", str(fragment_tolerance_ppm),
      "-E", elements,
      "-e", elements,
      f"--bottom-up-search={bottom_up_search}",
      "-c", str(candidates),
      f"--compound-timeout={timeout_s}",
  ]
  # fmt: on
  if formula:
    cmd.extend(["--formulas", formula.strip()])
  return _run(cmd, timeout_s)


def run_sirius_export_summaries(
    sirius_bin: str,
    *,
    project_dir: str,
    output_dir: str,
    candidates: int,
    timeout_s: int,
) -> subprocess.CompletedProcess[str]:
  """Runs `sirius write-summaries` (process result not checked)."""
  # fmt: off
  cmd = [
      sirius_bin,
      "--project", project_dir,
      "write-summaries",
      "--output", output_dir,
      f"--top-k-summary={candidates}",
  ]
  # fmt: on
  return _run(cmd, timeout_s)


def _extract_jars_from_boot_jar(
    boot_jar_path: str, extract_dir: str
) -> list[str]:
  """Extracts all `BOOT-INF/lib/*.jar` of the SIRIUS boot JAR; returns paths.

  ExtractTrees needs the complete SIRIUS runtime classpath; any subset risks
  `NoClassDefFoundError`.
  """
  os.makedirs(extract_dir, exist_ok=True)
  extracted_paths: list[str] = []
  with zipfile.ZipFile(boot_jar_path, "r") as zf:
    for name in zf.namelist():
      if name.startswith("BOOT-INF/lib/") and name.endswith(".jar"):
        dest_path = os.path.join(extract_dir, os.path.basename(name))
        with zf.open(name) as src, open(dest_path, "wb") as dst:
          shutil.copyfileobj(src, dst)
        extracted_paths.append(dest_path)
  return extracted_paths


def extract_fragmentation_trees(
    sirius_bin: str,
    extract_trees_jar: str,
    *,
    project_db: str,
    work_dir: str,
    timeout_s: int,
) -> dict[str, Any]:
  """Exports the trees of a `.sirius` project via precompiled `ExtractTrees.jar`.

  SIRIUS runtime JARs are unpacked into `work_dir`, so the SIRIUS install may
  be read-only.

  Returns:
    Mapping `{formulaId: tree}` parsed from the `ExtractTrees` JSON output.

  Raises:
    RuntimeError: If the project database, JAR, SIRIUS boot JAR, or output JSON
      is missing or invalid, or if `ExtractTrees` exits non-zero.
  """
  if not os.path.isfile(project_db):
    raise RuntimeError(f"No .sirius project database at {project_db}")
  if not os.path.isfile(extract_trees_jar):
    raise RuntimeError(f"ExtractTrees.jar not found at {extract_trees_jar}")

  real_bin = os.path.realpath(sirius_bin)
  sirius_home = os.path.normpath(os.path.join(os.path.dirname(real_bin), ".."))
  boot_jars = sorted(
      glob.glob(os.path.join(sirius_home, "lib", "app", "*boot*.jar"))
  )
  if len(boot_jars) != 1:
    raise RuntimeError(
        f"Expected exactly one SIRIUS boot JAR in {sirius_home}/lib/app/, "
        f"found {boot_jars}"
    )
  boot_jar = boot_jars[0]

  jar_dir = os.path.join(work_dir, "sirius_jars")
  _extract_jars_from_boot_jar(boot_jar, jar_dir)
  classpath = os.pathsep.join(
      [extract_trees_jar, os.path.join(jar_dir, "*"), boot_jar]
  )

  bundled_java = os.path.join(sirius_home, "lib", "runtime", "bin", "java")
  java_bin = (
      bundled_java
      if os.path.isfile(bundled_java) and os.access(bundled_java, os.X_OK)
      else shutil.which("java")
  )
  if not java_bin:
    raise RuntimeError(
        "No Java runtime found (checked SIRIUS bundled JRE and PATH)."
    )

  output_json = os.path.join(work_dir, "trees.json")
  cmd = [java_bin, "-cp", classpath, "ExtractTrees", project_db, output_json]
  res = subprocess.run(
      cmd, capture_output=True, text=True, timeout=timeout_s, check=False
  )
  if res.returncode != 0:
    raise RuntimeError(f"ExtractTrees execution failed: {res.stderr}")
  if not os.path.isfile(output_json):
    raise RuntimeError("ExtractTrees did not produce an output JSON file.")
  try:
    with open(output_json, "r", encoding="utf-8") as f:
      data = json.load(f)
  except (ValueError, RecursionError) as exc:
    raise RuntimeError(f"ExtractTrees output is not valid JSON: {exc}") from exc
  if not isinstance(data, dict):
    raise RuntimeError("ExtractTrees output JSON is not a dictionary.")
  return data


def _select_top_tree(
    trees: dict[str, Any], top_row: dict[str, str] | None
) -> tuple[dict[str, Any] | None, str]:
  """Returns `(tree, "ok")` for the rank-1 `formulaId`, else `(None, reason)`.

  No "first tree" fallback: a missing tree or one without `formulaRank` 1 is
  reported, not replaced.
  """
  if top_row is None:
    return None, "no rank-1 row in formula_identifications.tsv"
  formula_id = str(top_row.get("formulaId", "")).strip()
  if not formula_id:
    return None, "rank-1 row has no formulaId column"
  tree = trees.get(formula_id)
  if not isinstance(tree, dict):
    return None, f"no fragmentation tree stored for formulaId {formula_id}"
  rank = tree.get("formulaRank")
  if rank not in (1, "1"):
    return None, (
        f"tree for formulaId {formula_id} has formulaRank={rank!r} in the "
        "SIRIUS project, which contradicts rank 1 in the summary table"
    )
  return tree, "ok"


def _explained_peaks_from_tree(tree: dict[str, Any]) -> list[dict[str, Any]]:
  """Converts the measured fragments of a SIRIUS tree into `explained_peaks`.

  Values are copied from SIRIUS' fragment annotations; unmeasured (synthetic)
  fragments are skipped; the precursor peak is flagged `is_precursor`: the root,
  or for in-source loss and metal exchange ions, where SIRIUS' root (M) is
  synthetic, the root's measured child.
  """
  synthetic_roots = {
      frag.get("fragmentId")
      for frag in tree.get("fragments", [])
      if isinstance(frag, dict)
      and frag.get("isRoot")
      and not frag.get("isMeasured")
  }
  precursor_ids = {
      loss.get("targetFragmentId")
      for loss in tree.get("losses", [])
      if isinstance(loss, dict)
      and loss.get("sourceFragmentId") in synthetic_roots
  }
  explained: list[dict[str, Any]] = []
  for frag in tree.get("fragments", []):
    if not isinstance(frag, dict) or not frag.get("isMeasured"):
      continue
    explained.append({
        "mz": frag["measuredMz"],
        "annotation": frag.get("formula"),
        "ionization": frag.get("ionization"),
        "relative_intensity": frag.get("relativeIntensity"),
        "neutral_formula_mass": frag.get("neutralFormulaMass"),
        "is_precursor": (
            bool(frag.get("isRoot")) or frag.get("fragmentId") in precursor_ids
        ),
    })
  return explained


class _LoudArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose usage errors use the structured ERROR_TYPE format."""

  def error(self, message: str) -> NoReturn:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"command line {sys.argv[1:]!r}",
        why_rejected=f"Argument parsing failed: {message}.",
        how_to_fix=(
            "Pass every required flag exactly once with a documented value "
            "(see --help); do not abbreviate or invent flag names. A value "
            "such as -1e5 or -inf is read as a flag: m/z and ppm values must "
            "be numbers > 0, so report such a value as invalid; never change "
            "its sign."
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for sirius."""
  parser = _LoudArgumentParser(
      description="SIRIUS 6.2.2 formula ranking and fragmentation trees (MS2).",
      allow_abbrev=False,
  )
  parser.add_argument(
      "--peaks_file", required=True, help="MS2 spectrum JSON (ms_peaks_v1)."
  )
  parser.add_argument(
      "--monomer_precursor_mz",
      type=float,
      required=True,
      help="m/z (> 0) of the singly charged monomer ion.",
  )
  parser.add_argument(
      "--monomer_adduct",
      type=str,
      required=True,
      help="Monomer ion type as Fiehn name or SIRIUS spelling, e.g. '[M+H]+'.",
  )
  parser.add_argument(
      "--profile",
      choices=VALID_PROFILES,
      required=True,
      help="SIRIUS instrument profile (use orbitrap for FT-ICR).",
  )
  parser.add_argument(
      "--precursor_tolerance_ppm",
      type=float,
      required=True,
      help="Max precursor mass deviation in ppm (> 0; floor ppm x 2e-4 Da).",
  )
  parser.add_argument(
      "--fragment_tolerance_ppm",
      type=float,
      required=True,
      help="Max fragment mass deviation in ppm (> 0; floor ppm x 2e-4 Da).",
  )
  parser.add_argument(
      "--elements",
      type=str,
      default=None,
      help="Element alphabet, e.g. CHNOPS (required iff no --formula).",
  )
  parser.add_argument(
      "--bottom_up_search",
      choices=BOTTOM_UP_SEARCH_MODES,
      default=None,
      help="SIRIUS bottom-up search mode (required iff no --formula).",
  )
  parser.add_argument(
      "--candidates",
      type=int,
      default=None,
      help="Formula candidates to keep, > 0 (required iff no --formula).",
  )
  parser.add_argument(
      "--formula",
      type=str,
      default=None,
      help="Optional known neutral formula; omit for de novo identification.",
  )
  parser.add_argument(
      "--output", type=str, required=True, help="Output JSON file path."
  )
  env = parser.add_argument_group("environment parameters (required)")
  env.add_argument(
      "--binary_install_directory",
      type=str,
      required=True,
      help=(
          "Directory with SIRIUS 6.2.2 and ExtractTrees.jar (read-only ok) "
          "or receiving them."
      ),
  )
  env.add_argument(
      "--auto_setup",
      choices=("yes", "no"),
      required=True,
      help=(
          "yes: download SIRIUS and ExtractTrees.jar if missing; no: never "
          "download."
      ),
  )
  env.add_argument(
      "--timeout_s",
      dest="timeout_s",
      type=int,
      required=True,
      help="Timeout in seconds (> 0) per external step.",
  )
  return parser


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  """Parse CLI flags."""
  return _build_parser().parse_args(argv)


def _parse_element_tokens(text: str) -> list[tuple[str, str]] | None:
  """Splits `text` into (symbol, count) tokens; None unless all are elements."""
  tokens = _FORMULA_TOKEN_RE.findall(text)
  if not text or "".join(sym + num for sym, num in tokens) != text:
    return None
  if any(sym not in _ELEMENT_SYMBOLS for sym, _ in tokens):
    return None
  return tokens


def _resolve_fiehn_adduct(adduct: str) -> str | None:
  """Returns the Fiehn name for a Fiehn name or SIRIUS spelling, else None."""
  if adduct in _SUPPORTED_SIRIUS_ADDUCTS:
    return adduct
  return _SIRIUS_TO_FIEHN_ADDUCT.get(adduct)


def _element_symbols(text: str) -> list[str]:
  """Returns the element symbols of a formula or alphabet, in order, unique."""
  symbols: list[str] = []
  for symbol, _ in _FORMULA_TOKEN_RE.findall(text):
    if symbol not in symbols:
      symbols.append(symbol)
  return symbols


def _sirius_inputs(args: argparse.Namespace) -> tuple[str, int, str]:
  """Returns the SIRIUS `-E/-e` alphabet, `-c` count and bottom-up mode.

  With --formula: the formula's own elements (SIRIUS does not restrict a
  `--formulas` candidate by the alphabet), 1 candidate and DISABLED.
  """
  if args.formula is not None:
    return "".join(_element_symbols(args.formula.strip())), 1, "DISABLED"
  return args.elements.strip(), args.candidates, args.bottom_up_search


def _is_finite_positive(value: float) -> bool:
  """Returns True if `value` is finite and > 0."""
  return math.isfinite(value) and value > 0


def _validate_cli_params(args: argparse.Namespace) -> None:
  """Validate CLI parameter values and exit with code 2 on invalid inputs."""
  adduct = args.monomer_adduct.strip()
  charge_match = _ADDUCT_CHARGE_RE.match(adduct)
  charge_digits, charge_signs = (
      charge_match.groups() if charge_match else ("", "")
  )
  charge_number = int(charge_digits) if charge_digits else len(charge_signs)
  if charge_number > 1:
    charge = f"{charge_number}{charge_signs[0]}"
    _fail_loudly(
        error_type="UNSUPPORTED_CHARGE_STATE",
        what_was_received=f"--monomer_adduct={args.monomer_adduct!r}",
        why_rejected=(
            "This tool models singly charged ions only; the precursor ion "
            f"{adduct} has charge {charge}."
        ),
        how_to_fix=(
            "Report that this tool cannot evaluate multiply charged "
            "precursors; do not substitute a singly charged ion."
        ),
    )
  for flag, value in (
      ("--elements", args.elements),
      ("--candidates", args.candidates),
      ("--bottom_up_search", args.bottom_up_search),
  ):
    if args.formula is None and value is None:
      _fail_loudly(
          error_type="INVALID_ARGUMENTS",
          what_was_received=f"{flag} missing and no --formula",
          why_rejected=f"{flag} is required without --formula.",
          how_to_fix=f"Pass {flag}, or --formula if the formula is known.",
      )
    if args.formula is not None and value is not None:
      _fail_loudly(
          error_type="INVALID_ARGUMENTS",
          what_was_received=f"{flag}={value!r} together with --formula",
          why_rejected=f"{flag} does not apply when --formula is given.",
          how_to_fix=f"Omit {flag} when passing --formula.",
      )
  ppm = (args.precursor_tolerance_ppm, args.fragment_tolerance_ppm)
  report_as_given = (
      "Report the rejected value as given; never change its sign or "
      "magnitude. Rerun only with a valid value (> 0) taken from the "
      "measurement metadata, or report the value as missing or invalid."
  )
  range_checks = (
      (
          "INVALID_PRECURSOR_MZ",
          f"--monomer_precursor_mz={args.monomer_precursor_mz}",
          _is_finite_positive(args.monomer_precursor_mz),
          report_as_given,
      ),
      (
          "INVALID_PPM_TOLERANCE",
          (
              f"--precursor_tolerance_ppm={ppm[0]}, "
              f"--fragment_tolerance_ppm={ppm[1]}"
          ),
          all(_is_finite_positive(v) for v in ppm),
          report_as_given,
      ),
      (
          "INVALID_CANDIDATES_COUNT",
          f"--candidates={args.candidates}",
          args.candidates is None or args.candidates > 0,
          "Pass `--candidates >= 1`.",
      ),
      (
          "INVALID_TIMEOUT",
          f"--timeout_s={args.timeout_s}",
          args.timeout_s > 0,
          "Pass `--timeout_s >= 1`.",
      ),
  )
  for error_type, received, ok, how_to_fix in range_checks:
    if not ok:
      _fail_loudly(
          error_type, received, "The value must be finite and > 0.", how_to_fix
      )
  if args.elements is not None:
    element_tokens = _parse_element_tokens(args.elements.strip())
    if element_tokens is None or any(num for _, num in element_tokens):
      _fail_loudly(
          error_type="INVALID_ELEMENT_ALPHABET",
          what_was_received=f"--elements={args.elements!r}",
          why_rejected="The alphabet must be concatenated element symbols.",
          how_to_fix="Pass symbols only (e.g. 'CHNOPS'), without counts.",
      )
  fiehn_adduct = _resolve_fiehn_adduct(adduct)
  if fiehn_adduct is None:
    _fail_loudly(
        error_type="UNSUPPORTED_SIRIUS_ADDUCT",
        what_was_received=f"--monomer_adduct={args.monomer_adduct!r}",
        why_rejected=(
            "Not a supported monomeric singly charged SIRIUS 6.2.2 adduct "
            f"(Fiehn names: {sorted(_SUPPORTED_SIRIUS_ADDUCTS)}; SIRIUS "
            f"spellings: {sorted(_SIRIUS_TO_FIEHN_ADDUCT)})."
        ),
        how_to_fix=(
            "Get the canonical Fiehn name with the adduct-mass skill "
            "(`adduct_mass.py neutral-mass --precursor_mz <m/z> --adduct "
            "<adduct> --output <file>` reports `canonical_adduct`, and "
            "`monomer_adduct` / `monomer_precursor_mz` for multimers) and pass "
            "that; never substitute a different adduct or analyse radicals."
        ),
    )
  if args.formula is None:
    elements = args.elements.strip()
    _, required = _SUPPORTED_SIRIUS_ADDUCTS[fiehn_adduct]
    missing = required - set(_element_symbols(elements))
    if missing:
      _fail_loudly(
          error_type="ADDUCT_ELEMENTS_NOT_IN_ALPHABET",
          what_was_received=(
              f"--monomer_adduct={adduct!r}, --elements={elements!r}"
          ),
          why_rejected=(
              f"De novo SIRIUS needs the adduct's elements {sorted(missing)} "
              "in the alphabet, else it silently finds no candidates."
          ),
          how_to_fix=f"Add {''.join(sorted(missing))} to `--elements`.",
      )
  else:
    formula = args.formula.strip()
    formula_tokens = _parse_element_tokens(formula)
    if formula_tokens is None or any(
        num and int(num) == 0 for _, num in formula_tokens
    ):
      _fail_loudly(
          error_type="INVALID_MOLECULAR_FORMULA",
          what_was_received=f"--formula={args.formula!r}",
          why_rejected="Not a neutral formula of element symbols, counts >= 1.",
          how_to_fix="Pass e.g. `C8H10N4O2`, without charge or adduct parts.",
      )


def _find_or_install_sirius(args: argparse.Namespace) -> str:
  """Returns the SIRIUS binary path; exits 2 if SIRIUS is not available."""
  install_dir = args.binary_install_directory
  sirius_bin = sirius_setup.get_sirius_binary(
      binary_install_directory=install_dir,
      auto_setup=False,
      timeout_s=args.timeout_s,
  )
  if not sirius_bin and args.auto_setup == "yes":
    _require_writable_dir(
        install_dir, "--binary_install_directory", create=True
    )
    sirius_bin = sirius_setup.get_sirius_binary(
        binary_install_directory=install_dir,
        auto_setup=True,
        timeout_s=args.timeout_s,
    )
  if not sirius_bin:
    version = sirius_setup.SIRIUS_VERSION
    _fail_loudly(
        error_type="MISSING_SIRIUS_BINARY",
        what_was_received=(
            f"--binary_install_directory={install_dir!r}, "
            f"--auto_setup={args.auto_setup}"
        ),
        why_rejected=(
            f"No executable SIRIUS {version} binary at"
            f" {os.path.join(install_dir, 'sirius*', 'bin', 'sirius')}."
        ),
        how_to_fix=(
            "Pass the directory that contains the SIRIUS installation"
            " directory (its parent, not the SIRIUS directory itself), or"
            " re-run with `--auto_setup yes` (network needed)."
            if args.auto_setup == "no"
            else (
                "The download failed (see above); check network access, raise "
                "--timeout_s (it also bounds the download and extraction), or "
                f"install SIRIUS {version} there and use `--auto_setup no`."
            )
        ),
    )
  return sirius_bin


def _find_or_install_extract_trees_jar(args: argparse.Namespace) -> str:
  """Returns the `ExtractTrees.jar` path; exits 2 if it is not available."""
  install_dir = args.binary_install_directory
  jar_path = sirius_setup.get_extract_trees_jar(
      binary_install_directory=install_dir,
      auto_setup=False,
      timeout_s=args.timeout_s,
  )
  if not jar_path and args.auto_setup == "yes":
    _require_writable_dir(
        install_dir, "--binary_install_directory", create=True
    )
    jar_path = sirius_setup.get_extract_trees_jar(
        binary_install_directory=install_dir,
        auto_setup=True,
        timeout_s=args.timeout_s,
    )
  if not jar_path:
    version = sirius_setup.EXTRACT_TREES_VERSION
    jar_name = sirius_setup.EXTRACT_TREES_JAR_NAME
    if args.auto_setup == "no":
      how_to_fix = (
          f"Place {jar_name} in --binary_install_directory, or re-run with"
          " `--auto_setup yes` (network needed)."
      )
    else:
      how_to_fix = (
          "The download failed (see above); check network access, raise "
          f"--timeout_s, or place {jar_name} (v{version}) there and use "
          "`--auto_setup no`."
      )
    _fail_loudly(
        error_type="MISSING_EXTRACT_TREES_JAR",
        what_was_received=(
            f"--binary_install_directory={install_dir!r}, "
            f"--auto_setup={args.auto_setup}"
        ),
        why_rejected=(
            f"No {jar_name} (v{version}) found at"
            f" {os.path.join(install_dir, jar_name)}."
        ),
        how_to_fix=how_to_fix,
    )
  return jar_path


def _read_formula_summaries(
    summary_dir: str,
) -> dict[str, list[dict[str, str]]]:
  """Reads the SIRIUS formula tables as `{rel_path: [row, ...]}` (strings).

  Other tables (structure, CANOPUS, ...) are empty placeholders and skipped.
  """
  csv.field_size_limit(_MAX_TSV_FIELD_BYTES)
  summaries: dict[str, list[dict[str, str]]] = {}
  for tsv_path in sorted(
      glob.glob(os.path.join(summary_dir, "**", "*.tsv"), recursive=True)
  ):
    rel_path = os.path.relpath(tsv_path, summary_dir)
    if "formula_identifications" not in os.path.basename(rel_path):
      continue
    with open(tsv_path, "r", encoding="utf-8") as f:
      summaries[rel_path] = list(csv.DictReader(f, delimiter="\t"))
  return summaries


def _top_row_fields(
    top_row: dict[str, str] | None,
) -> tuple[str | None, float | None, int | None]:
  """Returns rank-1 `(molecularFormula, SiriusScore, numExplainedPeaks)`.

  Each value is None if absent or unparsable (the score also if non-finite).
  """
  if top_row is None:
    return None, None, None
  formula = top_row.get("molecularFormula") or None
  try:
    score = float(top_row.get("SiriusScore", ""))
  except ValueError:
    score = None
  if score is not None and not math.isfinite(score):
    score = None
  try:
    num_explained_peaks = int(top_row.get("numExplainedPeaks", ""))
  except ValueError:
    num_explained_peaks = None
  return formula, score, num_explained_peaks


def _run_sirius(
    args: argparse.Namespace,
    *,
    sirius_bin: str,
    extract_trees_jar: str,
    peaks: list[dict[str, float]],
    sirius_adduct: str,
    sirius_elements: str,
    sirius_candidates: int,
    sirius_bottom_up_search: str,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, Any], str, bool]:
  """Runs `sirius formula`, `write-summaries` and ExtractTrees in a temp dir.

  Returns `(summaries, trees, trees_status, no_candidates)`. Raises
  RuntimeError, subprocess.TimeoutExpired or OSError if a SIRIUS step fails.
  """
  formula = args.formula.strip() if args.formula else None
  trees: dict[str, Any] = {}
  no_candidates = False
  with tempfile.TemporaryDirectory(
      prefix="sirius_work_", ignore_cleanup_errors=True
  ) as tmpdir:
    ms_file = os.path.join(tmpdir, "spectrum.ms")
    project_dir = os.path.join(tmpdir, "project")
    summary_dir = os.path.join(tmpdir, "summaries")
    os.makedirs(project_dir, exist_ok=True)
    os.makedirs(summary_dir, exist_ok=True)

    write_sirius_ms_file(
        peaks=peaks,
        precursor_mz=args.monomer_precursor_mz,
        adduct=sirius_adduct,
        output_path=ms_file,
    )

    project_db = os.path.join(project_dir, "project.sirius")
    res_formula = run_sirius_formulas(
        sirius_bin=sirius_bin,
        ms_file=ms_file,
        project_dir=project_db,
        profile=args.profile,
        precursor_tolerance_ppm=args.precursor_tolerance_ppm,
        fragment_tolerance_ppm=args.fragment_tolerance_ppm,
        elements=sirius_elements,
        candidates=sirius_candidates,
        bottom_up_search=sirius_bottom_up_search,
        formula=formula,
        timeout_s=args.timeout_s,
    )
    if res_formula.returncode != 0:
      raise RuntimeError(
          f"SIRIUS `formula` failed (exit {res_formula.returncode}): "
          f"{res_formula.stderr}"
      )
    # SIRIUS' own compound timeout exits 0 without results; it must not be
    # mistaken for "no formula candidate".
    if _SIRIUS_COMPOUND_TIMEOUT_MESSAGE in res_formula.stderr:
      raise RuntimeError(
          f"SIRIUS `formula` reached --timeout_s={args.timeout_s} s "
          "(SIRIUS --compound-timeout) and returned no results. Increase "
          "--timeout_s or narrow the search (--precursor_tolerance_ppm, "
          "--elements)."
      )

    res_export = run_sirius_export_summaries(
        sirius_bin=sirius_bin,
        project_dir=project_db,
        output_dir=summary_dir,
        candidates=sirius_candidates,
        timeout_s=args.timeout_s,
    )
    if res_export.returncode != 0:
      raise RuntimeError(
          f"SIRIUS `write-summaries` failed (exit {res_export.returncode}): "
          f"{res_export.stderr}"
      )

    summaries = _read_formula_summaries(summary_dir)
    if not summaries.get("formula_identifications.tsv"):
      # A logged SEVERE error with exit 0 is a failure, not "no candidate".
      sirius_errors = _sirius_error_lines(res_formula.stderr)
      if sirius_errors:
        trees_status = (
            "failed: SIRIUS `formula` exited 0 without formula candidates "
            "and logged errors: "
            + " | ".join(sirius_errors)
        )
        print(
            "ERROR: SIRIUS `formula` logged errors:\n"
            + "\n".join(sirius_errors),
            file=sys.stderr,
        )
      else:
        no_candidates = True
        if formula:
          constraint = f"--formula {formula}"
          to_check = "the adduct and the formula"
        else:
          constraint = f"--elements {sirius_elements}"
          to_check = "the adduct and the element alphabet"
        trees_status = (
            "not computed: SIRIUS found no formula candidate for "
            f"--monomer_precursor_mz {args.monomer_precursor_mz} as "
            f"{sirius_adduct} within --precursor_tolerance_ppm "
            f"{args.precursor_tolerance_ppm} and {constraint}. Check that "
            "the precursor m/z has full precision (not rounded) and is the "
            f"monomer ion m/z, {to_check}."
        )
    else:
      try:
        trees = extract_fragmentation_trees(
            sirius_bin=sirius_bin,
            extract_trees_jar=extract_trees_jar,
            project_db=project_db,
            work_dir=tmpdir,
            timeout_s=args.timeout_s,
        )
        trees_status = "ok"
      except (RuntimeError, subprocess.TimeoutExpired, OSError) as tree_exc:
        trees = {}
        trees_status = f"failed: {tree_exc}"
  return summaries, trees, trees_status, no_candidates


def _build_output_payload(
    args: argparse.Namespace,
    *,
    fiehn_adduct: str,
    sirius_adduct: str,
    sirius_elements: str,
    sirius_candidates: int,
    sirius_bottom_up_search: str,
    status: str,
    summaries: dict[str, list[dict[str, str]]],
    trees: dict[str, Any],
    trees_status: str,
    top_row: dict[str, str] | None,
    top_tree: dict[str, Any] | None,
) -> dict[str, Any]:
  """Assembles the `--output` JSON document (see SKILL.md, Output)."""
  top_formula_candidate, top_formula_sirius_score, sirius_num_explained = (
      _top_row_fields(top_row)
  )
  explained_peaks = _explained_peaks_from_tree(top_tree) if top_tree else []
  tree_summary = {
      "total_trees_extracted": len(trees),
      "tree_formulas": [
          str(t.get("molecularFormula"))
          for t in trees.values()
          if isinstance(t, dict)
      ],
      "top_tree_formula_id": top_tree.get("formulaId") if top_tree else None,
      "top_tree_precursor_ion_type": (
          top_tree.get("precursorIonType") if top_tree else None
      ),
  }
  return {
      "computation_metadata": {
          "sirius_version": sirius_setup.SIRIUS_VERSION,
          "parameters_used": {
              "monomer_precursor_mz": args.monomer_precursor_mz,
              "monomer_adduct": fiehn_adduct,
              "adduct_passed_to_sirius": sirius_adduct,
              "profile": args.profile,
              "precursor_tolerance_ppm": args.precursor_tolerance_ppm,
              "fragment_tolerance_ppm": args.fragment_tolerance_ppm,
              "elements": args.elements.strip() if args.elements else None,
              "elements_passed_to_sirius": sirius_elements,
              "bottom_up_search": args.bottom_up_search,
              "bottom_up_search_passed_to_sirius": sirius_bottom_up_search,
              "candidates": args.candidates,
              "candidates_passed_to_sirius": sirius_candidates,
              "formula": args.formula.strip() if args.formula else None,
              "timeout_s": args.timeout_s,
              "sirius_config_pinned": _pinned_sirius_config(args.profile),
          },
      },
      # Also in the file so readers can tell a completed run from a failed one.
      "status": status,
      "summaries": summaries,
      "fragmentation_trees_status": trees_status,
      "trees": trees,
      "top_formula_candidate": top_formula_candidate,
      "top_formula_sirius_score": top_formula_sirius_score,
      "tree_summary": tree_summary,
      "explained_peaks": explained_peaks,
      "num_explained_peaks": len(explained_peaks),
      "sirius_num_explained_peaks": sirius_num_explained,
  }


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
            "Pass a file path such as sirius_result.json in an existing, "
            "writable directory."
        ),
    )


def main(argv: list[str] | None = None) -> None:
  """Main entry point for SIRIUS 6.2.2 MS2 analysis."""
  args = _parse_args(argv)
  _validate_output_path(args.output)
  args.peaks_file = os.path.abspath(args.peaks_file)
  args.output = os.path.abspath(args.output)
  args.binary_install_directory = os.path.abspath(args.binary_install_directory)

  _validate_cli_params(args)
  peaks = _load_ms_peaks_v1(args.peaks_file)

  # Before any download or SIRIUS run: the --output directory must exist.
  _require_writable_dir(
      os.path.dirname(os.path.abspath(args.output)),
      "--output directory",
      create=False,
  )
  sirius_bin = _find_or_install_sirius(args)
  extract_trees_jar = _find_or_install_extract_trees_jar(args)

  fiehn_adduct = _resolve_fiehn_adduct(args.monomer_adduct.strip())
  sirius_adduct, _ = _SUPPORTED_SIRIUS_ADDUCTS[fiehn_adduct]
  sirius_elements, sirius_candidates, sirius_bottom_up_search = _sirius_inputs(
      args
  )

  try:
    summaries, trees, trees_status, no_candidates = _run_sirius(
        args,
        sirius_bin=sirius_bin,
        extract_trees_jar=extract_trees_jar,
        peaks=peaks,
        sirius_adduct=sirius_adduct,
        sirius_elements=sirius_elements,
        sirius_candidates=sirius_candidates,
        sirius_bottom_up_search=sirius_bottom_up_search,
    )
  except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
    # No output file: SIRIUS produced no results.
    if isinstance(exc, subprocess.TimeoutExpired):
      exc = RuntimeError(f"exceeded --timeout_s={args.timeout_s} s: {exc}")
    _tool_failure(f"SIRIUS execution failed: {exc}")

  # SIRIUS writes the rank-1 formula to formula_identifications.tsv; there is
  # no fallback to another table.
  top_rows = summaries.get("formula_identifications.tsv") or []
  top_row: dict[str, str] | None = top_rows[0] if top_rows else None
  top_tree, top_tree_status = _select_top_tree(trees, top_row)
  if trees_status == "ok" and top_tree is None:
    trees_status = f"failed: {top_tree_status}"
  if trees_status == "ok":
    status = "success"
  elif no_candidates:
    status = "no_candidates"
  else:
    status = "tool_failure"

  output_payload = _build_output_payload(
      args,
      fiehn_adduct=fiehn_adduct,
      sirius_adduct=sirius_adduct,
      sirius_elements=sirius_elements,
      sirius_candidates=sirius_candidates,
      sirius_bottom_up_search=sirius_bottom_up_search,
      status=status,
      summaries=summaries,
      trees=trees,
      trees_status=trees_status,
      top_row=top_row,
      top_tree=top_tree,
  )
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
      json.dump(output_payload, f, indent=2, allow_nan=False)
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
            "[sirius] WARNING: could not remove the temporary "
            f"file {tmp_path!r}: {cleanup_exc}\n"
        )
    _tool_failure(f"could not write --output {args.output!r}: {exc}")

  manifest = {
      "status": status,
      "output_file": args.output,
      "top_formula_candidate": output_payload["top_formula_candidate"],
      "top_formula_sirius_score": output_payload["top_formula_sirius_score"],
      "summary_tables_available": list(summaries.keys()),
      "fragmentation_trees_status": trees_status,
      "tree_summary": output_payload["tree_summary"],
      "num_explained_peaks": output_payload["num_explained_peaks"],
      "sirius_num_explained_peaks": output_payload[
          "sirius_num_explained_peaks"
      ],
      "jq_hint": (
          "jq '{top: .top_formula_candidate, trees: .tree_summary, "
          f"explained: (.explained_peaks | length)}}' {args.output}"
      ),
  }
  print(json.dumps(manifest))

  if status == "tool_failure":
    print(f"ERROR: no rank-1 tree: {trees_status}", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
  main()
