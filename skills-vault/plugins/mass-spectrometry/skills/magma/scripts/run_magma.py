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

"""MAGMa 1.3 FragmentEngine wrapper for MS2 substructure annotation.

Thin wrapper around MAGMa 1.3 (Ridder et al., Rapid Commun. Mass Spectrom.
2012, 26, 2461-2471; Ridder et al., Anal. Chem. 2014, 86, 4767-4774;
https://github.com/NLeSC/MAGMa), pinned to commit bfad0cc; upstream line
numbers in comments refer to that commit. All chemistry (fragment enumeration,
hydrogen shifts, fragment mass windows, hit scoring) is MAGMa's
`fragmentation_py.FragmentEngine` and `pars`; the only window built here is the
ppm-only precursor gate. MAGMa's MsDataEngine intensity cutoffs and its
intensity-weighted candidate score are not used.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "rdkit==2026.9.1",
#     "numpy",
#     "setuptools<70",
#     "ppft",
#     "macauthlib",
#     "lxml",
#     "sqlalchemy",
#     "requests",
# ]
# ///

import argparse
import contextlib
import fcntl
import importlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from typing import Any, Final, NoReturn

from rdkit import Chem

# MAGMa source pinned to one upstream commit (setup.py version 1.3).
_MAGMA_COMMIT: Final = "bfad0ccf165e4af0b9f69e4a0f9235c0b28576d3"
_MAGMA_LABEL: Final = "MAGMa 1.3 (commit bfad0cc)"
_MAGMA_REPO_URL: Final = (
    f"https://github.com/NLeSC/MAGMa/archive/{_MAGMA_COMMIT}.tar.gz"
)
_MAGMA_EXTRACTED_DIR: Final = f"MAGMa-{_MAGMA_COMMIT}"

# MAGMa floor on `mz_precision_abs` (magma/__init__.py L548).
_MAGMA_MIN_MZ_PRECISION_ABS: Final = 1e-6

# Elements `FragmentEngine.get_fragment_info` can build formulas from.
_MAGMA_ELEMENTS = frozenset(
    {"C", "H", "N", "O", "F", "P", "S", "Cl", "Br", "I"}
)

# Bond types MAGMa scores (`magma/pars.py::typew`); others raise KeyError.
_MAGMA_BOND_TYPES = frozenset({"SINGLE", "DOUBLE", "TRIPLE", "AROMATIC"})

# Fiehn name -> (MAGMa ionisation_mode, `magma/pars.py::ionmasses` key).
_SUPPORTED_MAGMA_ADDUCTS: dict[str, tuple[int, str]] = {
    "[M+H]+": (1, "+H"),
    "[M+NH4]+": (1, "+NH4"),
    "[M+Na]+": (1, "+Na"),
    "[M+K]+": (1, "+K"),
    "[M-H]-": (-1, "-H"),
    "[M+Cl]-": (-1, "+Cl"),
}

# Accepted `--monomer_adduct` spellings (Fiehn name or MAGMa key) -> Fiehn.
_ADDUCT_SPELLINGS: dict[str, str] = {
    **{fiehn: fiehn for fiehn in _SUPPORTED_MAGMA_ADDUCTS},
    **{key: fiehn for fiehn, (_, key) in _SUPPORTED_MAGMA_ADDUCTS.items()},
}

# Fiehn notation with explicit charge: group 1 = charge number, group 2 = sign.
_FIEHN_CHARGE_RE = re.compile(r"^\[[^\]]+\](\d*)([+\-])$")

# Multimer adducts (`[2M+H]+`, `[3M-H]-`, ...).
_MULTIMER_ADDUCT_RE = re.compile(r"^\[\d+M[+\-\]]")

_ION_MODE_NAMES = {1: "positive", -1: "negative"}

# MAGMa matches fragments only as [F+nH]+ / [F-nH]- and the intact molecule
# only as [M+H]+/[M]+ or [M-H]-/[M]- (fragmentation_py.py L164-174), so peaks
# carrying the adduct itself can never be explained.
_ADDUCT_NOTES = {
    **{
        adduct: (
            f"MAGMa models fragments as [F+nH]+ only; {metal}-containing "
            f"fragment ions ([F+{metal}]+), common for {adduct} precursors, "
            f"and the intact {adduct} precursor peak are never matched. Few "
            "or no explained peaks are therefore no evidence against the "
            "candidate; use a fragmentation tool that models metal-containing "
            "fragments for this spectrum."
        )
        for adduct, metal in (("[M+Na]+", "Na"), ("[M+K]+", "K"))
    },
    "[M+NH4]+": (
        "MAGMa models fragments as [F+nH]+ only and the unfragmented molecule "
        "only as [M+H]+ or [M]+, so the intact [M+NH4]+ precursor peak is "
        "never matched; an unexplained precursor peak is therefore no "
        "evidence against the candidate."
    ),
    "[M+Cl]-": (
        "MAGMa models fragments as [F-nH]- only and the unfragmented molecule "
        "only as [M-H]- or [M]-, so the intact [M+Cl]- precursor peak is never "
        "matched, and a Cl- peak (m/z about 34.97) is matched only as a "
        "fragment of a chlorine-containing candidate, never as the adduct's "
        "chloride. Such unexplained peaks are no evidence against the "
        "candidate."
    ),
}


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

  Args:
    path: Directory to check.
    purpose: Flag name used in the error message.
    create: Whether to create `path` if it is missing. False for the `--output`
      directory, which must already exist.

  Returns:
    `path`. Exits with code 2 (`UNWRITABLE_DIRECTORY`) otherwise.
  """
  try:
    if create:
      os.makedirs(path, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path, prefix=".probe_w_", delete=True):
      pass
  except OSError as exc:
    if create:
      problem, fix = "cannot be created or written to", "."
    else:
      problem, fix = "does not exist or cannot be written to", (
          " that already exists."
      )
    _fail_loudly(
        error_type="UNWRITABLE_DIRECTORY",
        what_was_received=f"{purpose}={path!r} ({exc})",
        why_rejected=(
            f"The directory {problem}; no fallback location is assumed."
        ),
        how_to_fix=f"Pass a writable directory for {purpose}{fix}",
    )
  return path


def _find_magma_source(install_dir: str) -> str | None:
  """Returns `<install_dir>/magma/job` if it holds the MAGMa source, or None.

  Only the final `magma/` directory is accepted: a download is extracted in a
  staging directory and renamed to `magma/` in one step, so a parallel run
  never sees a partially extracted tree.
  """
  candidate_dir = os.path.join(install_dir, "magma", "job")
  if os.path.isfile(os.path.join(candidate_dir, "magma", "pars.py")):
    return candidate_dir
  return None


def _extract_magma_archive(tar_path: str, dest_dir: str) -> None:
  """Extracts the MAGMa archive with tarfile's safe `data` filter."""
  if not hasattr(tarfile, "data_filter"):
    raise tarfile.TarError(
        "this Python's tarfile module has no extraction filters (needs "
        "Python 3.10.12+, 3.11.4+ or 3.12+)"
    )
  with tarfile.open(tar_path, "r:gz") as archive:
    archive.extractall(dest_dir, filter="data")


def _get_magma_source(
    binary_install_directory: str,
    auto_setup: bool,
    timeout_s: int,
) -> str | None:
  """Locates (or, if `auto_setup`, downloads) the MAGMa `job/` directory.

  Returns None if it is missing and could not be downloaded.
  """
  install_dir = os.path.abspath(binary_install_directory)
  found = _find_magma_source(install_dir)
  if found or not auto_setup:
    return found

  writable_dir = _require_writable_dir(
      install_dir, "--binary_install_directory", create=True
  )
  final_root = os.path.join(writable_dir, "magma")

  # Serialize parallel downloads; re-check after acquiring the lock.
  with open(
      os.path.join(writable_dir, ".magma.lock"), "w", encoding="utf-8"
  ) as lock_f:
    fcntl.flock(lock_f, fcntl.LOCK_EX)
    found = _find_magma_source(writable_dir)
    if found:
      return found

    print(
        f"[magma/setup] Downloading {_MAGMA_LABEL} source to {writable_dir} "
        f"(--auto_setup yes) from {_MAGMA_REPO_URL} ...",
        file=sys.stderr,
    )
    # Download and extract in a staging directory, then rename the checkout
    # to `magma/` in one step; a failure leaves no partial installation.
    staging_dir = None
    try:
      staging_dir = tempfile.mkdtemp(dir=writable_dir, prefix=".magma_extract_")
      tar_path = os.path.join(staging_dir, f"{_MAGMA_EXTRACTED_DIR}.tar.gz")
      subprocess.run(
          ["curl", "-fsSL", "-o", tar_path, _MAGMA_REPO_URL],
          check=True,
          capture_output=True,
          text=True,
          timeout=timeout_s,
      )
      _extract_magma_archive(tar_path, staging_dir)
      extracted_root = os.path.join(staging_dir, _MAGMA_EXTRACTED_DIR)
      if not os.path.isfile(
          os.path.join(extracted_root, "job", "magma", "pars.py")
      ):
        raise tarfile.TarError(
            f"the archive has no {_MAGMA_EXTRACTED_DIR}/job/magma/pars.py"
        )
      if os.path.lexists(final_root):
        raise OSError(
            f"{final_root} exists but holds no MAGMa source "
            "(job/magma/pars.py); remove it or pass another directory"
        )
      os.rename(extracted_root, final_root)
    except (subprocess.SubprocessError, OSError, tarfile.TarError) as exc:
      print(f"[magma/setup] Download failed: {exc}", file=sys.stderr)
      return None
    finally:
      if staging_dir is not None:
        shutil.rmtree(staging_dir, ignore_errors=True)
    return _find_magma_source(writable_dir)


def _ensure_magma_importable(magma_source: str) -> tuple[Any, Any]:
  """Imports `(magma.fragmentation_py, magma.pars)` from the source checkout.

  Raises ImportError if MAGMa or a runtime dependency (`pp`, `macauthlib`)
  is missing.
  """
  if magma_source not in sys.path:
    sys.path.insert(0, magma_source)
  return (
      importlib.import_module("magma.fragmentation_py"),
      importlib.import_module("magma.pars"),
  )


def _smiles_to_molblock(smiles: str) -> str:
  """Converts SMILES to a MolBlock as MAGMa does (magma/__init__.py L340-342).

  Invalid SMILES or structures MAGMa cannot model exit with code 2.
  """
  mol = Chem.MolFromSmiles(smiles)
  if mol is None:
    _fail_loudly(
        error_type="INVALID_CANDIDATE_SMILES",
        what_was_received=f"--smiles={smiles!r}",
        why_rejected="RDKit `Chem.MolFromSmiles` could not parse the SMILES.",
        how_to_fix=(
            "Pass a SMILES string that RDKit can parse; do not guess a "
            "corrected structure."
        ),
    )
  unsupported = sorted(
      {a.GetSymbol() for a in mol.GetAtoms()} - _MAGMA_ELEMENTS
  )
  if unsupported:
    _fail_loudly(
        error_type="UNSUPPORTED_ELEMENT_FOR_MAGMA",
        what_was_received=(
            f"--smiles={smiles!r} contains element(s) {unsupported}"
        ),
        why_rejected=(
            "MAGMa 1.3 can only annotate molecules made of "
            f"{sorted(_MAGMA_ELEMENTS)}."
        ),
        how_to_fix=(
            "This tool cannot annotate this candidate; use another "
            "fragmentation tool."
        ),
    )
  # MAGMa sums the masses of all components, ignores isotope labels
  # (`pars.mims`), knows only `pars.typew` bond types, and is run here with
  # molcharge 0 (neutral molecules only).
  problems = []
  if len(Chem.GetMolFrags(mol)) > 1:
    problems.append(
        "it has several disconnected components (salt or mixture); MAGMa "
        "would add up their masses"
    )
  if Chem.GetFormalCharge(mol) != 0:
    problems.append(
        f"it has a net formal charge of {Chem.GetFormalCharge(mol):+d}; "
        "this wrapper runs MAGMa for neutral molecules only"
    )
  isotopes = sorted({
      f"{a.GetIsotope()}{a.GetSymbol()}"
      for a in mol.GetAtoms()
      if a.GetIsotope()
  })
  if isotopes:
    problems.append(
        f"it has isotope labels {isotopes}; MAGMa uses monoisotopic masses "
        "of the most abundant isotopes only"
    )
  bond_types = sorted(
      {str(b.GetBondType()) for b in mol.GetBonds()} - _MAGMA_BOND_TYPES
  )
  if bond_types:
    problems.append(f"it has bond types {bond_types} unknown to MAGMa")
  if problems:
    _fail_loudly(
        error_type="UNSUPPORTED_STRUCTURE_FOR_MAGMA",
        what_was_received=f"--smiles={smiles!r}",
        why_rejected="This candidate cannot be annotated: "
        + "; ".join(problems)
        + ".",
        how_to_fix=(
            "Pass the neutral, unlabelled parent compound as a single "
            "connected structure, or use another fragmentation tool."
        ),
    )
  return Chem.MolToMolBlock(mol)


def _magma_ion_label(delta_h: int, ionisation_mode: int) -> str:
  """MAGMa's own fragment-ion label, e.g. `[X+H]+`, `[X-2H]-` (L1553-1554)."""
  return (
      "[X"
      + "+" * int(delta_h > 0)
      + "-" * int(delta_h < 0)
      + str(abs(delta_h)) * int(not -2 < delta_h < 2)
      + "H" * int(delta_h != 0)
      + "]"
      + "+" * int(ionisation_mode > 0)
      + "-" * int(ionisation_mode < 0)
  )


def _select_best_hit_like_magma(
    engine: Any, hits: list[dict[str, Any]], parent_bits: int
) -> dict[str, Any]:
  """Replicates MAGMa's order-dependent best-hit rule (L1557-1561).

  Lower score, then smaller |delta_h|, then lower `score_fragment_rel2parent`
  (equal to the score for MS2; kept for fidelity).
  """
  best: dict[str, Any] | None = None
  for hit in hits:
    # Exact `==` is safe: scores are sums of integer-valued bond weights.
    if (
        best is None
        or best["bond_break_score"] > hit["bond_break_score"]
        or (
            best["bond_break_score"] == hit["bond_break_score"]
            and abs(best["hydrogen_shift"]) > abs(hit["hydrogen_shift"])
        )
        or engine.score_fragment_rel2parent(best["atom_bits"], parent_bits)
        > engine.score_fragment_rel2parent(hit["atom_bits"], parent_bits)
    ):
      best = hit
  assert best is not None
  return best


class _MagmaTimeoutError(Exception):
  pass


class _PrecursorMismatchError(Exception):
  """The candidate's MAGMa precursor m/z is outside the tolerance window."""

  def __init__(self, theoretical_mz: float, low: float, high: float):
    super().__init__(theoretical_mz, low, high)
    self.theoretical_mz = theoretical_mz
    self.low = low
    self.high = high


def _run_magma_analysis(
    *,
    magma_fragmentation: Any,
    magma_pars: Any,
    peaks: list[dict[str, float]],
    smiles: str,
    molblock: str,
    monomer_precursor_mz: float,
    precursor_tolerance_ppm: float,
    ionisation_mode: int,
    ionmass_key: str,
    fragment_tolerance_ppm: float,
    fragment_tolerance_da: float,
    max_broken_bonds: int,
    max_water_losses: int,
) -> dict[str, Any]:
  """Runs MAGMa's precursor match, `generate_fragments` and `find_fragments`.

  Raises _PrecursorMismatchError if the candidate does not match
  `monomer_precursor_mz`, and RuntimeError if MAGMa rejects the molecule.
  """
  engine = magma_fragmentation.FragmentEngine(
      mol=molblock,
      max_broken_bonds=max_broken_bonds,
      max_water_losses=max_water_losses,
      ionisation_mode=ionisation_mode,
      skip_fragmentation=False,
      molcharge=0,
  )
  if not engine.accepted():
    raise RuntimeError(f"MAGMa FragmentEngine rejected molecule: {smiles}")

  # MAGMa AnnotateEngine: `precision = 1 + mz_precision / 1e6`
  # (magma/__init__.py L927); `parent` is the full molecule bitmask.
  parent_bits = (1 << engine.natoms) - 1
  precision = 1.0 + fragment_tolerance_ppm * 1e-6
  mz_precision_abs = max(fragment_tolerance_da, _MAGMA_MIN_MZ_PRECISION_ABS)
  elmass = magma_pars.elmass
  hmass = magma_pars.Hmass

  # Precursor ion m/z as in MAGMa `massmatch` (magma/__init__.py L1525-1534,
  # charge 1, molcharge 0), but with a separate ppm-only precursor window so
  # rounded precursor values are covered without widening fragment matching.
  ionmass = magma_pars.ionmasses[ionisation_mode][ionmass_key]
  molecule_mass = engine.calc_fragment_mass(parent_bits)
  candidate_precursor_mz = molecule_mass + ionmass - ionisation_mode * elmass
  low = monomer_precursor_mz * (1.0 - precursor_tolerance_ppm * 1e-6)
  high = monomer_precursor_mz * (1.0 + precursor_tolerance_ppm * 1e-6)
  if not low <= candidate_precursor_mz <= high:
    raise _PrecursorMismatchError(candidate_precursor_mz, low, high)

  engine.generate_fragments()
  # `fragment_info[0]` is MAGMa's [0, 0, 0] "missing fragment" placeholder;
  # count only the enumerated substructures.
  total_fragments = sum(1 for info in engine.fragment_info if info[0])

  peak_annotations: list[dict[str, Any]] = []
  explained_peaks: list[dict[str, Any]] = []
  unexplained_peaks: list[dict[str, float]] = []

  for peak in peaks:
    exp_mz = peak["mz"]
    # magma/__init__.py L1549: neutral matching mass of the observed ion.
    mz_neutral = exp_mz + ionisation_mode * elmass
    raw_hits = engine.find_fragments(
        mz_neutral, parent_bits, precision, mz_precision_abs
    )

    hits: list[dict[str, Any]] = []
    for atom_bits, score, bond_breaks, neutral_mass, delta_h in raw_hits:
      atom_bits = int(atom_bits)
      if atom_bits == 0:  # The "missing fragment" placeholder.
        continue
      delta_h = int(delta_h)
      neutral_mass = float(neutral_mass)
      # magma/__init__.py L1263-1264 (charge 1): theoretical m/z of the hit
      # and MAGMa's signed `deltappm` = (observed - theoretical) / observed.
      theoretical_mz = neutral_mass + delta_h * hmass - ionisation_mode * elmass
      delta_ppm = (exp_mz - theoretical_mz) / exp_mz * 1e6
      _, atom_indices, frag_formula, frag_smiles = engine.get_fragment_info(
          atom_bits, delta_h
      )
      hits.append({
          "matched_mz": exp_mz,
          "matched_intensity": peak["intensity"],
          "theoretical_mz": theoretical_mz,
          "mass_error_da": exp_mz - theoretical_mz,
          "mass_error_ppm": delta_ppm,
          "fragment_formula": frag_formula,
          "fragment_smiles": frag_smiles,
          "neutral_fragment_mass": neutral_mass,
          "hydrogen_shift": delta_h,
          "magma_ion": _magma_ion_label(delta_h, ionisation_mode),
          "bond_break_score": float(score),
          "num_bond_breaks": int(bond_breaks),
          "num_heavy_atoms": len(atom_indices),
          "atom_bits": atom_bits,
      })

    if not hits:
      unexplained_peaks.append(peak)
      continue

    best = _select_best_hit_like_magma(engine, hits, parent_bits)
    for h in hits:
      h["is_magma_best_hit"] = h is best
    peak_annotations.extend(hits)
    explained_peaks.append({
        "mz": exp_mz,
        "annotation": (
            f"{best['fragment_formula']} {best['magma_ion']} "
            f"({best['fragment_smiles']})"
        ),
        "fragment_formula": best["fragment_formula"],
        "fragment_smiles": best["fragment_smiles"],
        "hydrogen_shift": best["hydrogen_shift"],
        "theoretical_mz": best["theoretical_mz"],
        "bond_break_score": best["bond_break_score"],
        "num_bond_breaks": best["num_bond_breaks"],
    })

  return {
      "precursor_match": {
          "monomer_precursor_mz": monomer_precursor_mz,
          "candidate_precursor_mz": candidate_precursor_mz,
          "mass_error_ppm": (
              (monomer_precursor_mz - candidate_precursor_mz)
              / monomer_precursor_mz
              * 1e6
          ),
      },
      "summary": {
          "total_peaks": len(peaks),
          "num_explained_peaks": len(explained_peaks),
          "num_unexplained_peaks": len(unexplained_peaks),
          "total_fragments": total_fragments,
          "total_hits": len(peak_annotations),
      },
      "peak_annotations": peak_annotations,
      "explained_peaks": explained_peaks,
      "unexplained_peaks": unexplained_peaks,
  }


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose usage errors print an ERROR_TYPE block (exit 2)."""

  def error(self, message: str) -> NoReturn:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"command-line arguments ({message})",
        why_rejected=(
            "The command line does not match the CLI: every flag is required "
            "and nothing is defaulted."
        ),
        how_to_fix=(
            "Pass every required flag exactly once with a value of the right "
            "type (see --help). A value such as -1e5 or -inf is read as a "
            "flag: m/z values and tolerances must be numbers > 0, so report "
            "such a value as invalid; never change its sign. "
            f"{' '.join(self.format_usage().split())}"
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for magma."""
  parser = _ArgumentParser(
      description=(
          "Annotate MS2 peaks with MAGMa 1.3 substructures of a candidate."
      ),
      allow_abbrev=False,
  )
  parser.add_argument(
      "--peaks_file", required=True, help="MS2 spectrum JSON (ms_peaks_v1)."
  )
  parser.add_argument(
      "--smiles", required=True, help="Candidate molecule SMILES."
  )
  parser.add_argument(
      "--monomer_precursor_mz",
      type=float,
      required=True,
      help="m/z (> 0) of the singly charged monomer ion --monomer_adduct.",
  )
  parser.add_argument(
      "--precursor_tolerance_ppm",
      type=float,
      required=True,
      help="Precursor match tolerance in ppm (> 0).",
  )
  parser.add_argument(
      "--monomer_adduct",
      required=True,
      help="Monomer ion adduct: Fiehn name or MAGMa key (e.g. [M+H]+, +H).",
  )
  parser.add_argument(
      "--fragment_tolerance_ppm",
      type=float,
      required=True,
      help="Relative MS2 fragment tolerance in ppm (> 0).",
  )
  parser.add_argument(
      "--fragment_tolerance_da",
      type=float,
      required=True,
      help="Absolute MS2 fragment tolerance in Da (> 0).",
  )
  parser.add_argument(
      "--max_broken_bonds",
      type=int,
      required=True,
      help="Maximum number of bond cleavages (>= 1).",
  )
  parser.add_argument(
      "--max_water_losses",
      type=int,
      required=True,
      help="Maximum extra terminal OH/NH2 losses (>= 0).",
  )
  parser.add_argument("--output", required=True, help="Output JSON file path.")
  parser.add_argument(
      "--binary_install_directory",
      required=True,
      help="Directory holding (or receiving) the MAGMa source.",
  )
  parser.add_argument(
      "--auto_setup",
      choices=["yes", "no"],
      required=True,
      help="yes: download MAGMa if missing; no: never download.",
  )
  parser.add_argument(
      "--timeout_s",
      type=int,
      required=True,
      help="Wall-clock limit in seconds (> 0) for MAGMa and the download.",
  )
  return parser


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
  """Parse command-line arguments."""
  return _build_parser().parse_args(argv)


# Largest timeout `signal.alarm` accepts on every platform.
_MAX_TIMEOUT_S: Final = 2**31 - 1


def _is_positive_finite(value: float) -> bool:
  return math.isfinite(value) and value > 0


# HOW_TO_FIX for a rejected flag value: never adjust the caller's value.
_REJECTED_VALUE_FIX: Final = (
    "Report the rejected value as given; never change its sign or magnitude; "
    "rerun only with a valid value from the measurement metadata or the "
    "user's request, or report it as missing or invalid."
)

# (ERROR_TYPE, flags, validity check, requirement, HOW_TO_FIX), in check order.
_PARAM_CHECKS = (
    (
        "INVALID_MONOMER_PRECURSOR_MZ",
        ("monomer_precursor_mz",),
        _is_positive_finite,
        "must be a finite number > 0",
        _REJECTED_VALUE_FIX,
    ),
    (
        "INVALID_PRECURSOR_TOLERANCE",
        ("precursor_tolerance_ppm",),
        _is_positive_finite,
        "must be a finite number > 0",
        _REJECTED_VALUE_FIX,
    ),
    (
        "INVALID_FRAGMENT_TOLERANCE",
        ("fragment_tolerance_ppm", "fragment_tolerance_da"),
        _is_positive_finite,
        "must be finite numbers > 0",
        _REJECTED_VALUE_FIX,
    ),
    (
        "INVALID_MAX_BROKEN_BONDS",
        ("max_broken_bonds",),
        lambda v: v >= 1,
        "must be >= 1",
        _REJECTED_VALUE_FIX,
    ),
    (
        "INVALID_MAX_WATER_LOSSES",
        ("max_water_losses",),
        lambda v: v >= 0,
        "must be >= 0",
        _REJECTED_VALUE_FIX,
    ),
    (
        "INVALID_TIMEOUT",
        ("timeout_s",),
        lambda v: 0 < v <= _MAX_TIMEOUT_S,
        (
            "must be a positive integer number of seconds, at most "
            f"{_MAX_TIMEOUT_S} (the limit of the alarm used for the timeout)"
        ),
        _REJECTED_VALUE_FIX,
    ),
)


def _validate_cli_params(args: argparse.Namespace) -> str:
  """Validate CLI parameter values; return the Fiehn name of the adduct."""
  if not args.smiles or not args.smiles.strip():
    _fail_loudly(
        error_type="EMPTY_SMILES",
        what_was_received=f"--smiles={args.smiles!r}",
        why_rejected="Candidate SMILES string must be non-empty.",
        how_to_fix="Provide a valid SMILES string via `--smiles`.",
    )
  for error_type, flags, is_valid, requirement, how_to_fix in _PARAM_CHECKS:
    values = {f"--{flag}": getattr(args, flag) for flag in flags}
    if not all(is_valid(v) for v in values.values()):
      _fail_loudly(
          error_type=error_type,
          what_was_received=", ".join(f"{k}={v}" for k, v in values.items()),
          why_rejected=" and ".join(f"`{k}`" for k in values)
          + f" {requirement}.",
          how_to_fix=how_to_fix,
      )

  monomer_adduct = args.monomer_adduct.strip()
  # Multiply charged precursors are rejected before the adduct lookup.
  charge_match = _FIEHN_CHARGE_RE.match(monomer_adduct)
  if charge_match and int(charge_match.group(1) or "1") > 1:
    _fail_loudly(
        error_type="UNSUPPORTED_CHARGE_STATE",
        what_was_received=f"--monomer_adduct={args.monomer_adduct!r}",
        why_rejected=(
            "This tool models singly charged ions only; the precursor ion "
            f"{monomer_adduct} has charge "
            f"{charge_match.group(1)}{charge_match.group(2)}."
        ),
        how_to_fix=(
            "Report that this tool cannot evaluate multiply charged "
            "precursors; do not substitute a singly charged ion."
        ),
    )
  if monomer_adduct not in _ADDUCT_SPELLINGS:
    accepted = "; ".join(
        f"{fiehn} or {key}"
        for fiehn, (_, key) in _SUPPORTED_MAGMA_ADDUCTS.items()
    )
    if _MULTIMER_ADDUCT_RE.match(monomer_adduct):
      how_to_fix = (
          "Pass the monomer form of the adduct (e.g. `[M+H]+` for "
          "`[2M+H]+`) and that monomer ion's m/z at the same neutral mass; "
          "if it is unsupported too, this tool cannot model this adduct; use "
          "another fragmentation tool."
      )
    else:
      how_to_fix = (
          "If it is a supported ion written differently, pass exactly one of "
          f"these spellings: {accepted}. Otherwise this tool cannot model this "
          "adduct; use another fragmentation tool (do not substitute one)."
      )
    _fail_loudly(
        error_type="UNSUPPORTED_MAGMA_ADDUCT",
        what_was_received=f"--monomer_adduct={args.monomer_adduct!r}",
        why_rejected=(
            "MAGMa 1.3 only knows these singly charged monomer adducts "
            f"(`magma/pars.py::ionmasses`): {accepted}."
        ),
        how_to_fix=how_to_fix,
    )
  return _ADDUCT_SPELLINGS[monomer_adduct]


def _tool_failure(error: str) -> NoReturn:
  """Prints `error` to stderr and a one-line tool_failure manifest; exits 1."""
  print(f"ERROR: {error}", file=sys.stderr)
  print(
      json.dumps({
          "status": "tool_failure",
          "skill": "magma",
          "output_file": None,
          "error": error,
      })
  )
  sys.exit(1)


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
            "Pass a file path such as magma_out.json in an existing writable "
            "directory."
        ),
    )


def main(argv: list[str] | None = None) -> None:
  """Entry point for MAGMa 1.3 MS2 substructure annotation."""
  args = _parse_args(argv)
  # Checked before abspath(), which would drop a trailing separator.
  _validate_output_path(args.output)
  args.peaks_file = os.path.abspath(args.peaks_file)
  args.output = os.path.abspath(args.output)
  args.binary_install_directory = os.path.abspath(args.binary_install_directory)

  monomer_adduct = _validate_cli_params(args)
  ionisation_mode, ionmass_key = _SUPPORTED_MAGMA_ADDUCTS[monomer_adduct]
  smiles = args.smiles.strip()
  peaks = _load_ms_peaks_v1(args.peaks_file)

  # Converted and checked before any MAGMa work (and outside the timeout).
  molblock = _smiles_to_molblock(smiles)

  # Checked before the (possibly slow) download and MAGMa run; the output
  # directory must already exist.
  _require_writable_dir(
      os.path.dirname(os.path.abspath(args.output)),
      "--output directory",
      create=False,
  )

  magma_source = _get_magma_source(
      args.binary_install_directory,
      auto_setup=(args.auto_setup == "yes"),
      timeout_s=args.timeout_s,
  )
  if not magma_source:
    if args.auto_setup == "no":
      hint = (
          "Pass the directory that contains the MAGMa source directory (its"
          " parent, not the source directory itself), re-run with"
          " `--auto_setup yes` to download it, or install it there."
      )
    else:
      hint = "The automatic download failed; see messages above."
    _tool_failure(
        f"{_MAGMA_LABEL} source not found in"
        f" {args.binary_install_directory} (checked `magma/job/magma/pars.py`;"
        f" --auto_setup={args.auto_setup}). {hint}"
    )

  try:
    magma_fragmentation, magma_pars = _ensure_magma_importable(magma_source)
  except ImportError as exc:
    _tool_failure(
        f"importing MAGMa from {magma_source} failed: {exc!r}. MAGMa or one "
        "of its runtime dependencies is missing from the environment."
    )

  def _on_alarm(signum, frame):
    raise _MagmaTimeoutError()

  signal.signal(signal.SIGALRM, _on_alarm)
  try:
    signal.alarm(args.timeout_s)
    # MAGMa prints debug lines to stdout; keep stdout for the JSON manifest.
    with contextlib.redirect_stdout(sys.stderr):
      results = _run_magma_analysis(
          magma_fragmentation=magma_fragmentation,
          magma_pars=magma_pars,
          peaks=peaks,
          smiles=smiles,
          molblock=molblock,
          monomer_precursor_mz=args.monomer_precursor_mz,
          precursor_tolerance_ppm=args.precursor_tolerance_ppm,
          ionisation_mode=ionisation_mode,
          ionmass_key=ionmass_key,
          fragment_tolerance_ppm=args.fragment_tolerance_ppm,
          fragment_tolerance_da=args.fragment_tolerance_da,
          max_broken_bonds=args.max_broken_bonds,
          max_water_losses=args.max_water_losses,
      )
  except _PrecursorMismatchError as exc:
    signal.alarm(0)
    _fail_loudly(
        error_type="CANDIDATE_PRECURSOR_MISMATCH",
        what_was_received=(
            f"--smiles={smiles!r} as {monomer_adduct} -> precursor m/z "
            f"{exc.theoretical_mz:.6f}; --monomer_precursor_mz="
            f"{args.monomer_precursor_mz}"
        ),
        why_rejected=(
            "MAGMa only annotates a candidate whose precursor ion m/z lies in "
            f"the --precursor_tolerance_ppm window [{exc.low:.6f}, "
            f"{exc.high:.6f}] (MAGMa `massmatch`)."
        ),
        how_to_fix=(
            "The candidate does not fit: check its formula, `--monomer_adduct`"
            " and `--monomer_precursor_mz`, widen --precursor_tolerance_ppm "
            "only for a rounded precursor m/z, and never derive the precursor "
            "m/z from the candidate."
        ),
    )
  except _MagmaTimeoutError:
    _tool_failure(
        f"MAGMa fragmentation exceeded --timeout_s={args.timeout_s} s "
        f"(SMILES {smiles!r}, max_broken_bonds={args.max_broken_bonds}, "
        f"max_water_losses={args.max_water_losses}). Increase --timeout_s or "
        "reduce --max_broken_bonds."
    )
  except RuntimeError as exc:  # MAGMa FragmentEngine rejected the molecule.
    _tool_failure(f"MAGMa execution failed — {exc!r}")
  except Exception as exc:
    # Any other MAGMa error still ends with the one-line tool_failure manifest.
    _tool_failure(f"MAGMa execution failed — {exc!r}")
  finally:
    signal.alarm(0)

  adduct_note = _ADDUCT_NOTES.get(monomer_adduct)
  output_payload: dict[str, Any] = {
      "computation_metadata": {
          "magma_version": (
              f"1.3 (commit {_MAGMA_COMMIT[:7]}, Python FragmentEngine)"
          ),
          "adduct_note": adduct_note,
          "parameters_used": {
              "monomer_adduct": args.monomer_adduct.strip(),
              "precursor_tolerance_ppm": args.precursor_tolerance_ppm,
              "fragment_tolerance_ppm": args.fragment_tolerance_ppm,
              "fragment_tolerance_da": args.fragment_tolerance_da,
              "max_broken_bonds": args.max_broken_bonds,
              "max_water_losses": args.max_water_losses,
              "timeout_s": args.timeout_s,
          },
      },
      # Written only on success: an empty explained_peaks is a real result.
      "status": "success",
      "input_smiles": smiles,
      "monomer_adduct": monomer_adduct,
      "ion_mode": _ION_MODE_NAMES[ionisation_mode],
      **results,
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
            "[magma] WARNING: could not remove the temporary file "
            f"{tmp_path!r}: {cleanup_exc}\n"
        )
    _tool_failure(f"could not write --output {args.output!r}: {exc}")

  manifest = {
      "status": "success",
      "output_file": args.output,
      "summary": results["summary"],
      "adduct_note": adduct_note,
      "jq_hint": (
          "jq '{summary: .summary, explained: .explained_peaks[:5]}' "
          f"{args.output}"
      ),
  }
  print(json.dumps(manifest))


if __name__ == "__main__":
  main()
