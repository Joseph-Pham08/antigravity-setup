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

"""MetFrag 2.6.11 CLI wrapper for MS2 in-silico combinatorial fragmentation.

Retrieves candidates, writes MetFrag's input files, runs MetFragCommandLine and
parses its result CSV into JSON. All chemistry and scoring is MetFrag's.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "polite-http>=0.1.4",
#     "rdkit==2026.9.1",
# ]
# ///

import argparse
import csv
import fcntl
import importlib.metadata
import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, NoReturn
import urllib.parse

from polite_http import http_client
from rdkit import Chem
from rdkit import RDLogger
from rdkit.Chem import rdMolDescriptors

_METFRAG_VERSION = "2.6.11"
_JAR_NAME = f"MetFragCommandLine-{_METFRAG_VERSION}.jar"
_JAR_URL = (
    "https://github.com/ipb-halle/MetFragRelaunched/releases/download/"
    f"v{_METFRAG_VERSION}/{_JAR_NAME}"
)
_METFRAG_CITATION = (
    "Ruttkies, C. et al., J. Cheminform. 2016, 8, 3, "
    "https://doi.org/10.1186/s13321-016-0115-9 (MetFrag 2.6.11, "
    "https://github.com/ipb-halle/MetFragRelaunched)"
)
# PUG-REST property requests are batched by CID and sent as POST bodies: a GET
# URL with more than ~400 CIDs is rejected (HTTP 403 / 414). Smaller batches
# finish faster when PubChem is under load, and a failed batch costs less.
_PUBCHEM_BATCH_SIZE = 200
# NCBI/PubChem request settings: worst case per request is 3 x 60 s + backoff.
# PubChem `fastformula` and Entrez searches regularly took longer than 15 s
# under load, so a shorter timeout lost whole retrievals.
_NCBI_HTTP_TIMEOUT_S = 60.0
_NCBI_HTTP_MAX_RETRIES = 2
_NCBI_HTTP_BACKOFF_MAX_S = 15.0
# NCBI E-utilities allows 3 req/s (without API key) and PubChem PUG-REST allows
# 5 req/s (400 req/min). polite-http paces client send times via a shared
# per-host lock file (1 / qps interval from t = 0); 2.5 QPS (0.40 s send
# spacing across concurrent processes) and 4.0 QPS (0.25 s send spacing,
# 240 req/min) leave client-side headroom against network jitter.
_ENTREZ_QPS = 2.5
_PUBCHEM_QPS = 4.0
_ENTREZ_TOOL_NAME = "science_skills_metfrag"
# Per-request timeout for one property batch.
_PUBCHEM_PROPERTY_HTTP_TIMEOUT_S = 60.0
# `Title` is PubChem's common name (e.g. a drug or natural-product name); it is
# shown next to the IUPAC name so known compounds are recognizable.
_PUBCHEM_PROPERTIES = (
    "InChI,InChIKey,MolecularFormula,SMILES,MonoisotopicMass,IUPACName,Title"
)
# The identifier search order (PubChem fastformula relevance, or Entrez) breaks
# ties; isomers of one formula share a mass, so in formula mode it alone
# decides which candidates fit under `--max_candidates`.
_PUBCHEM_CANDIDATE_ORDER = (
    "ascending |MonoisotopicMass - neutral_mass|, then identifier search order"
)
# Relative tolerance for mapping MetFrag's printed m/z back to an input peak;
# both sides round-trip exactly, so this only absorbs printing differences.
_EXPLAINED_PEAK_MZ_REL_TOL = 1e-9

# Fiehn adduct name -> (MetFrag `PrecursorIonMode` nominal-mass code,
# `IsPositiveIonMode`, MetFrag adduct type), from MetFrag 2.6.11
# `Constants.ADDUCT_NOMINAL_MASSES`/`ADDUCT_TYPES`. Code 0 resolves to the
# positive `[M]` whatever `IsPositiveIonMode` says, so `[M]+` / `[M]-` are
# passed as `PrecursorIonType` instead. `[M+D]+`, `[M-D]-` and MetFrag's
# inconsistent `[M-2H]-` entry are omitted; anything else is rejected.
_SUPPORTED_METFRAG_ADDUCTS: dict[str, tuple[int, bool, str]] = {
    "[M+H]+": (1, True, "[M+H]+"),
    "[M+NH4]+": (18, True, "[M+NH4]+"),
    "[M+Na]+": (23, True, "[M+Na]+"),
    "[M+K]+": (39, True, "[M+K]+"),
    "[M+CH3OH+H]+": (33, True, "[M+CH3OH+H]+"),
    "[M+ACN+H]+": (42, True, "[M+ACN+H]+"),
    "[M+ACN+Na]+": (64, True, "[M+ACN+Na]+"),
    "[M+2ACN+H]+": (83, True, "[M+2ACN+H]+"),
    "[M]+": (0, True, "[M]"),
    "[M-H]-": (-1, False, "[M-H]-"),
    "[M+Cl]-": (35, False, "[M+Cl]-"),
    "[M+FA-H]-": (45, False, "[M+HCOO]-"),
    "[M+Hac-H]-": (59, False, "[M+CH3COO]-"),
    "[M+Na-2H]-": (21, False, "[M-2H+Na]-"),
    "[M+K-2H]-": (37, False, "[M-2H+K]-"),
    "[M]-": (0, False, "[M]"),
}
# Accepted `--monomer_adduct` spellings -> Fiehn name (MetFrag's polarity-free
# `[M]` is not accepted).
_ADDUCT_SPELLINGS: dict[str, str] = {
    **{name: name for name in _SUPPORTED_METFRAG_ADDUCTS},
    **{
        metfrag_type: name
        for name, (_, _, metfrag_type) in _SUPPORTED_METFRAG_ADDUCTS.items()
        if metfrag_type != "[M]"
    },
}
# Charge suffix of a bracket-notation ion, e.g. `]+`, `]2+`, `]++`, `]+2`.
_ION_CHARGE_RE = re.compile(r"^\[[^\]]+\](?:(\d*)(\++|-+)|([+-])(\d+))$")

# Fixed MetFrag settings, pinned to MetFrag 2.6.11 defaults (`Constants`,
# `VariableNames`, `ClassNames`) unless noted.
_METFRAG_SCORE_TYPES = "FragmenterScore"
_METFRAG_SCORE_WEIGHTS = "1.0"
# Drops disconnected structures and InChIs with an isotope layer (`/i`).
_METFRAG_PRE_FILTER_BASE = "UnconnectedCompoundFilter,IsotopeFilter"
# Keeps candidates whose elements (H included) are a subset of the alphabet.
_METFRAG_ELEMENT_FILTER = "ElementInclusionOptionalFilter"
# One candidate per InChIKey first block (wrapper choice, not a default).
_METFRAG_POST_FILTER = "InChIKeyFilter"
# Keeps peaks with m/z < neutral mass + adduct mass - 5 Da; -1 = no top-N cut.
_METFRAG_PEAK_LIST_READER = (
    "de.ipbhalle.metfraglib.peaklistreader.FilteredTandemMassPeakListReader"
)
_METFRAG_MINIMUM_ABSOLUTE_PEAK_INTENSITY = "0.0"
_METFRAG_NUMBER_MAXIMUM_PEAKS_USED = "-1"
# MetFrag builds each candidate from its InChI, not its SMILES.
_METFRAG_USE_SMILES = "False"
_METFRAG_FRAGMENTER_TYPE = (
    "de.ipbhalle.metfraglib.fragmenter.TopDownNeutralLossFragmenter"
)
_METFRAG_MAX_FRAGMENTS_ADDED_TO_QUEUE = "2"
_METFRAG_UNIQUE_FRAGMENT_MATCHES = "False"
_METFRAG_RESULT_COLUMNS = (
    "Score",
    "FragmenterScore",
    "NoExplPeaks",
    "NumberPeaksUsed",
    "ExplPeaks",
    "FormulasOfExplPeaks",
    "FragmenterScore_Values",
    "Identifier",
    "SMILES",
    "InChIKey",
    "MolecularFormula",
    "MonoisotopicMass",
)
_FORMULA_TOKEN_RE = re.compile(r"([A-Z][a-z]?)(\d*)")
_ELEMENT_SYMBOL_RE = re.compile(r"[A-Z][a-z]?")
_ELEMENT_ALPHABET_RE = re.compile(r"(?:[A-Z][a-z]?)+")
_INCHIKEY_RE = re.compile(r"^[A-Z]{14}-[A-Z]{10}-[A-Z]$")
# Plain symbols of MetFrag 2.6.11 `Constants.ELEMENTS`. MetFrag silently
# disables its element filter for unknown symbols, so those are rejected.
_METFRAG_ELEMENTS = frozenset("""
    Al Am Ar As At Au B Ba Bi Br C Ca Cd Ce Cl Co Cr Cu F Fe Ga Gd Ge H He Hg
    I In K Li Mg Mn Mo N Na Ne Ni O P Pb Po Pt Ra Rb Re Ru S Sb Se Si Sn Tc Te
    Ti Tl U V W Y Zn Zr
""".split())
# Electron mass in Da (CODATA 2018; NIST allascii_2018.txt; scipy, BSD-3).
_ELECTRON_MASS_DA = 0.000548579909065
# Net formal charges allowed for score-smiles candidates per monomer adduct:
# intrinsically charged candidates only for [M]+ / [M]-, otherwise neutral.
_ALLOWED_CANDIDATE_CHARGES = {
    "[M]+": frozenset({0, 1}),
    "[M]-": frozenset({0, -1}),
}
# InChI isotopic layer (`/i...`), present only for isotope-labelled structures.
_INCHI_ISOTOPE_LAYER_RE = re.compile(r"/i")
# HOW_TO_FIX for a rejected numeric flag value: the value is never adjusted.
_REJECTED_VALUE_FIX = (
    "Report the rejected value as given; never change its sign or magnitude. "
    "Rerun only with a valid value from the task (measurement metadata or "
    "runtime environment), or report it as missing or invalid."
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


class MetFragToolError(RuntimeError):
  """MetFrag (or candidate retrieval) failed; reported as exit code 1."""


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
        why_rejected=f"The directory {problem}.",
        how_to_fix=f"Pass a writable directory for {purpose}{fix}",
    )
  return path


def _get_github_client() -> http_client.HttpClient:
  """HTTP client for the JAR download (2 requests/s, conservative)."""
  return http_client.HttpClient("https://github.com/", qps=2.0)


def _get_entrez_client() -> http_client.HttpClient:
  """Fail-fast NCBI E-utilities client (2.5 QPS client send cap; policy 3/s)."""
  return http_client.HttpClient(
      "https://eutils.ncbi.nlm.nih.gov/",
      qps=_ENTREZ_QPS,
      timeout=_NCBI_HTTP_TIMEOUT_S,
      max_retries=_NCBI_HTTP_MAX_RETRIES,
      backoff_max=_NCBI_HTTP_BACKOFF_MAX_S,
  )


def _get_pubchem_client() -> http_client.HttpClient:
  """Fail-fast PubChem PUG-REST client (4.0 QPS client send cap; policy 5/s)."""
  return http_client.HttpClient(
      "https://pubchem.ncbi.nlm.nih.gov/",
      qps=_PUBCHEM_QPS,
      timeout=_NCBI_HTTP_TIMEOUT_S,
      max_retries=_NCBI_HTTP_MAX_RETRIES,
      backoff_max=_NCBI_HTTP_BACKOFF_MAX_S,
  )


def ensure_metfrag_jar(binary_install_directory: str, auto_setup: bool) -> str:
  """Return the MetFrag JAR path, downloading it if `auto_setup`.

  Raises:
    MetFragToolError: If the JAR is absent and `auto_setup` is False, or the
      download fails (a partial download is removed).
  """
  install_dir = os.path.abspath(binary_install_directory)
  for candidate in (
      os.path.join(install_dir, _JAR_NAME),
      os.path.join(install_dir, "metfrag_cache", _JAR_NAME),
  ):
    if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
      return candidate

  if not auto_setup:
    raise MetFragToolError(
        f"{_JAR_NAME} not found in {install_dir} (--auto_setup no). Re-run "
        "with `--auto_setup yes` to download it, or place it there."
    )

  _require_writable_dir(install_dir, "--binary_install_directory", create=True)
  cache_dir = os.path.join(install_dir, "metfrag_cache")
  jar_path = os.path.join(cache_dir, _JAR_NAME)
  lock_path = os.path.join(cache_dir, "metfrag_jar.lock")
  try:
    os.makedirs(cache_dir, exist_ok=True)
    github_client = _get_github_client()
    with open(lock_path, "w", encoding="utf-8") as lock_file:
      fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
      if os.path.isfile(jar_path) and os.path.getsize(jar_path) > 0:
        return jar_path
      print(
          f"[metfrag/setup] Downloading MetFrag v{_METFRAG_VERSION} "
          f"(--auto_setup yes) from {_JAR_URL} to {jar_path} ...",
          file=sys.stderr,
      )
      tmp_path = jar_path + ".tmp"
      try:
        with open(tmp_path, "wb") as f:
          for chunk in github_client.stream_bytes(_JAR_URL):
            f.write(chunk)
        os.rename(tmp_path, jar_path)
      finally:
        if os.path.exists(tmp_path):
          os.remove(tmp_path)
    return jar_path
  except (http_client.HttpError, OSError) as exc:
    raise MetFragToolError(
        f"Download of {_JAR_URL} to {jar_path} failed (--auto_setup yes): "
        f"{exc!r}"
    ) from exc


def _is_neutral_uncharged_formula(formula: str) -> bool:
  """True if a PubChem MolecularFormula has no charge sign or brackets."""
  return not re.search(r"[+\-\[\]()]", formula)


def parse_element_alphabet(elements: str) -> set[str]:
  """Parses an element alphabet such as 'CHNOPSFClBrI' into symbols.

  Raises:
    ValueError: If malformed or containing a symbol unknown to MetFrag.
  """
  if not elements or not _ELEMENT_ALPHABET_RE.fullmatch(elements):
    raise ValueError(
        f"Invalid element alphabet {elements!r}: expected concatenated element "
        "symbols such as 'CHNOPSFClBrINaKBSe'."
    )
  symbols = set(_ELEMENT_SYMBOL_RE.findall(elements))
  unknown = sorted(symbols - _METFRAG_ELEMENTS)
  if unknown:
    raise ValueError(
        f"Element alphabet {elements!r} contains {unknown}, which MetFrag "
        "2.6.11 does not know (its element filter would then be disabled "
        f"silently). Known: {' '.join(sorted(_METFRAG_ELEMENTS))}."
    )
  return symbols


def canonical_formula(formula: str) -> str:
  """Returns a neutral formula in Hill order (as PubChem), e.g. 'C8H10N4O2'.

  Raises:
    ValueError: On non-element tokens, repeated elements, zero counts or
      symbols unknown to MetFrag.
  """
  tokens = _FORMULA_TOKEN_RE.findall(formula)
  if not formula or "".join(sym + num for sym, num in tokens) != formula:
    raise ValueError(
        f"Formula {formula!r} is not a neutral formula of element symbols and "
        "counts (no charge, brackets, isotopes or spaces)."
    )
  counts: dict[str, int] = {}
  for sym, num in tokens:
    if sym in counts:
      raise ValueError(f"Formula {formula!r} lists {sym} more than once.")
    if num and int(num) == 0:
      raise ValueError(f"Formula {formula!r} has a zero count for {sym}.")
    counts[sym] = int(num) if num else 1
  unknown = sorted(set(counts) - _METFRAG_ELEMENTS)
  if unknown:
    raise ValueError(
        f"Formula {formula!r} contains {unknown}, which MetFrag 2.6.11 does "
        "not know."
    )
  if "C" in counts:
    order = ["C"] + (["H"] if "H" in counts else [])
    order += sorted(sym for sym in counts if sym not in ("C", "H"))
  else:
    order = sorted(counts)
  return "".join(
      sym + (str(counts[sym]) if counts[sym] > 1 else "") for sym in order
  )


def _formula_elements(formula: str) -> set[str]:
  """Returns the element symbols present in a neutral molecular formula."""
  return set(_ELEMENT_SYMBOL_RE.findall(formula))


def _positive_float_or_none(text: str | None) -> float | None:
  """Returns `text` as a finite float > 0, else None (PubChem CSV values)."""
  try:
    value = float(text or "")
  except ValueError:
    return None
  return value if math.isfinite(value) and value > 0 else None


def _split_inchikey(inchikey: str) -> tuple[str, str] | None:
  """Return (block1, block2) of a standard 27-character InChIKey, else None."""
  if not _INCHIKEY_RE.match(inchikey or ""):
    return None
  parts = inchikey.split("-")
  return parts[0], parts[1]


def _search_pubchem_cids_by_formula(
    pubchem_client: Any, formula: str, max_cids: int
) -> tuple[list[str], dict[str, Any]]:
  """PubChem CIDs with exactly `formula` (PUG-REST fastformula).

  `MaxRecords = max_cids + 1` detects truncation (no total count reported).
  """
  url = (
      "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/fastformula/"
      f"{formula}/cids/JSON?MaxRecords={max_cids + 1}"
  )
  # A timeout while reading the response body surfaces as OSError.
  try:
    data = pubchem_client.fetch_json(url)
  except http_client.HttpError as exc:
    # PUG-REST answers a search without hits with 404 `PUGREST.NotFound`.
    if exc.status_code != 404:
      raise MetFragToolError(
          f"PubChem PUG-REST fastformula search failed for {formula}: {exc!r}"
      ) from exc
    data = {"IdentifierList": {"CID": []}}
  except (OSError, json.JSONDecodeError) as exc:
    raise MetFragToolError(
        f"PubChem PUG-REST fastformula search failed for {formula}: {exc!r}"
    ) from exc
  if (
      not isinstance(data, dict)
      or not isinstance(data.get("IdentifierList"), dict)
      or not isinstance(data["IdentifierList"].get("CID"), list)
  ):
    raise MetFragToolError(
        "PubChem PUG-REST fastformula returned an unexpected payload for "
        f"{formula} (no 'IdentifierList.CID' list): {str(data)[:300]}"
    )
  all_cids = [str(c) for c in data["IdentifierList"]["CID"]]
  truncated = len(all_cids) > max_cids
  cids = all_cids[:max_cids]
  return cids, {
      "identifier_search": "pug_rest_fastformula",
      "identifier_search_query": formula,
      "identifier_search_total_count": None if truncated else len(cids),
      "identifier_cids_returned": len(cids),
      "identifier_search_truncated": truncated,
  }


def _search_pubchem_cids_by_mass_window(
    entrez_client: Any, neutral_mass: float, tolerance_da: float, max_cids: int
) -> tuple[list[str], dict[str, Any]]:
  """PubChem CIDs in a neutral monoisotopic mass window (NCBI Entrez)."""
  term = (
      f"{neutral_mass - tolerance_da:.6f}[MIMass]:"
      f"{neutral_mass + tolerance_da:.6f}[MIMass]"
  )
  params: dict[str, str | int] = {
      "db": "pccompound",
      "term": term,
      "retmode": "json",
      "retmax": max_cids,
      "tool": _ENTREZ_TOOL_NAME,
  }
  url = (
      "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?"
      f"{urllib.parse.urlencode(params)}"
  )
  try:
    data = entrez_client.fetch_json(url)
  except (http_client.HttpError, OSError, json.JSONDecodeError) as exc:
    raise MetFragToolError(
        f"NCBI Entrez esearch failed for {term}: {exc!r}"
    ) from exc
  result = data.get("esearchresult", {}) if isinstance(data, dict) else {}
  if "idlist" not in result or "count" not in result:
    raise MetFragToolError(
        "NCBI Entrez esearch returned no 'esearchresult.idlist' / 'count' for "
        f"{term}: {str(data)[:300]}"
    )
  cids = [str(c) for c in result["idlist"]][:max_cids]
  try:
    total_count = int(result["count"])
  except (TypeError, ValueError) as exc:
    raise MetFragToolError(
        f"NCBI Entrez esearch returned a non-integer count for {term}: "
        f"{result['count']!r}"
    ) from exc
  return cids, {
      "identifier_search": "entrez_mimass_window",
      "identifier_search_query": term,
      "identifier_search_total_count": total_count,
      "identifier_cids_returned": len(cids),
      "identifier_search_truncated": total_count > len(cids),
  }


def _pubchem_row_to_candidate(
    cid: str,
    row: dict[str, str],
    stats: dict[str, Any],
    *,
    formula: str | None,
    allowed_elements: set[str] | None,
) -> dict[str, str] | None:
  """Converts one PUG-REST property row to a LocalCSV row, or None if skipped.

  Increments the matching `skipped_*` counter in `stats` for skipped rows.
  """
  inchi = row.get("InChI") or ""
  smiles = row.get("SMILES") or ""
  inchikey = row.get("InChIKey") or ""
  row_formula = row.get("MolecularFormula") or ""
  key_blocks = _split_inchikey(inchikey)
  mono_mass = _positive_float_or_none(row.get("MonoisotopicMass"))
  # MetFrag's LocalCSV reader crashes on an empty or non-numeric mass.
  if (
      not inchi
      or inchi == "N/A"
      or not smiles
      or smiles == "N/A"
      or key_blocks is None
      or mono_mass is None
  ):
    stats["skipped_missing_structure"] += 1
    return None
  if not row_formula or not _is_neutral_uncharged_formula(row_formula):
    stats["skipped_charged_formula"] += 1
    return None
  # Labelled standards carry the unlabelled formula in PubChem and would be
  # fragmented as if unlabelled.
  if _INCHI_ISOTOPE_LAYER_RE.search(inchi):
    stats["skipped_isotope_labelled"] += 1
    return None
  if formula:
    if row_formula != formula:
      stats["skipped_formula_mismatch"] += 1
      return None
  elif not _formula_elements(row_formula) <= allowed_elements:
    stats["skipped_disallowed_elements"] += 1
    return None
  return {
      "Identifier": cid,
      "MonoisotopicMass": repr(mono_mass),
      "SMILES": smiles,
      "InChI": inchi,
      "InChIKey": inchikey,
      "InChIKey1": key_blocks[0],
      "InChIKey2": key_blocks[1],
      "MolecularFormula": row_formula,
      "CompoundName": _pubchem_compound_name(cid, row),
  }


def _pubchem_compound_name(cid: str, row: dict[str, str]) -> str:
  """`Title (IUPAC name)`, either one alone, or `PubChem CID <cid>`."""
  title = (row.get("Title") or "").strip()
  iupac = (row.get("IUPACName") or "").strip()
  if title and iupac and title.casefold() != iupac.casefold():
    return f"{title} ({iupac})"
  return title or iupac or f"PubChem CID {cid}"


def fetch_pubchem_candidates(
    *,
    neutral_mass: float,
    tolerance_da: float | None,
    formula: str | None,
    allowed_elements: set[str] | None,
    max_candidates: int,
    max_cids: int,
    retrieval_timeout_s: int,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
  """Retrieve PubChem candidates via PUG-REST (formula) or Entrez (mass).

  Bypasses MetFrag's unthrottled `OnlinePubChemDatabase`, which is unreliable
  in sandboxes; MetFrag scores the returned LocalCSV rows unchanged. A
  truncated search, timeout or failed batch sets `retrieval_incomplete_reason`.
  """
  if bool(formula) == bool(allowed_elements):
    raise ValueError(
        "Exactly one of `formula` or `allowed_elements` must be given."
    )
  if (tolerance_da is None) != bool(formula):
    raise ValueError(
        "`tolerance_da` is required with `allowed_elements` and must be None "
        "with `formula`."
    )
  deadline = time.monotonic() + retrieval_timeout_s
  pubchem_client = _get_pubchem_client()
  if formula:
    cids, search_stats = _search_pubchem_cids_by_formula(
        pubchem_client, formula, max_cids
    )
  else:
    cids, search_stats = _search_pubchem_cids_by_mass_window(
        _get_entrez_client(), neutral_mass, tolerance_da, max_cids
    )
  # `cids` keeps the identifier search order (PubChem fastformula returns
  # well-annotated records first, Entrez the newest CIDs first); do not re-sort
  # by CID.

  element_filter = None if formula else sorted(allowed_elements or ())
  stats: dict[str, Any] = {
      **search_stats,
      "pubchem_max_cids": max_cids,
      "pubchem_retrieval_timeout_s": retrieval_timeout_s,
      "properties_fetched": 0,
      "skipped_missing_structure": 0,
      "skipped_charged_formula": 0,
      "skipped_isotope_labelled": 0,
      "formula_filter": formula,
      "skipped_formula_mismatch": 0,
      "element_filter": element_filter,
      "skipped_disallowed_elements": 0,
      "candidates_conforming": 0,
      "candidate_order": _PUBCHEM_CANDIDATE_ORDER,
      "candidates_kept": 0,
      "cap_reached": False,
      "retrieval_incomplete_reason": None,
  }
  incomplete_reasons: list[str] = []
  if search_stats["identifier_search_truncated"]:
    incomplete_reasons.append(
        "identifier search found more CIDs than --pubchem_max_cids "
        f"({max_cids}; total {search_stats['identifier_search_total_count']}"
        " or unknown); the server's order decided which were kept"
    )

  conforming: list[dict[str, str]] = []
  attempted_batches = 0
  failed_batches = 0
  last_error: Exception | None = None
  for i in range(0, len(cids), _PUBCHEM_BATCH_SIZE):
    if time.monotonic() > deadline:
      incomplete_reasons.append(
          f"--pubchem_retrieval_timeout_s ({retrieval_timeout_s} s) exhausted "
          f"after property lookups for {i} of {len(cids)} CIDs"
      )
      break
    attempted_batches += 1
    batch = cids[i : i + _PUBCHEM_BATCH_SIZE]
    prop_url = (
        "https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/cid/"
        f"property/{_PUBCHEM_PROPERTIES}/CSV"
    )
    try:
      content = pubchem_client.fetch_text(
          prop_url,
          method="POST",
          headers={"Content-Type": "application/x-www-form-urlencoded"},
          data=urllib.parse.urlencode({"cid": ",".join(batch)}).encode(),
          timeout=_PUBCHEM_PROPERTY_HTTP_TIMEOUT_S,
      )
    except (http_client.HttpError, OSError) as exc:
      # Skip the failed batch and keep going: one slow batch must not discard
      # the rest of the retrieval. Raise only if no batch succeeds.
      failed_batches += 1
      last_error = exc
      incomplete_reasons.append(
          "PubChem PUG-REST property lookup failed for CID batch starting "
          f"{batch[0]}: {exc!r}"
      )
      continue
    rows_by_cid = {
        str(row.get("CID")): row for row in csv.DictReader(io.StringIO(content))
    }
    for cid in batch:
      row = rows_by_cid.get(cid)
      if row is None:
        stats["skipped_missing_structure"] += 1
        continue
      stats["properties_fetched"] += 1
      candidate = _pubchem_row_to_candidate(
          cid,
          row,
          stats,
          formula=formula,
          allowed_elements=allowed_elements,
      )
      if candidate is not None:
        conforming.append(candidate)

  if attempted_batches and failed_batches == attempted_batches:
    raise MetFragToolError(
        f"PubChem PUG-REST property lookup failed for all {failed_batches} "
        f"CID batch(es); last error: {last_error!r}"
    ) from last_error

  # Stable sort: equal mass deviations keep the identifier search order.
  conforming.sort(
      key=lambda c: abs(float(c["MonoisotopicMass"]) - neutral_mass)
  )
  candidates = conforming[:max_candidates]
  stats["candidates_conforming"] = len(conforming)
  stats["candidates_kept"] = len(candidates)
  stats["cap_reached"] = len(conforming) > max_candidates
  if stats["cap_reached"]:
    incomplete_reasons.append(
        f"{len(conforming)} conforming candidates exceed --max_candidates "
        f"({max_candidates}); only the first {max_candidates} are scored"
    )
  if incomplete_reasons:
    stats["retrieval_incomplete_reason"] = "; ".join(incomplete_reasons)
    print(
        "[metfrag] WARNING: PubChem retrieval incomplete "
        f"({stats['retrieval_incomplete_reason']}); scoring the "
        f"{len(candidates)} candidate(s) collected; status will be "
        "`incomplete_retrieval`.",
        file=sys.stderr,
    )
  return candidates, stats


def _candidate_rows_from_smiles(
    smiles_list: list[str], *, monomer_adduct: str
) -> list[dict[str, str]]:
  """Build MetFrag LocalCSV rows (InChI, InChIKey, formula, mass) via RDKit.

  MonoisotopicMass is the atom sum (CalcExactMolWt plus the electrons RDKit
  subtracts for a formal charge). Unscorable candidates exit 2.
  """
  allowed_charges = _ALLOWED_CANDIDATE_CHARGES.get(
      monomer_adduct, frozenset({0})
  )
  RDLogger.DisableLog("rdApp.*")
  rows: list[dict[str, str]] = []
  for idx, smi in enumerate(smiles_list, start=1):
    mol = Chem.MolFromSmiles(smi)
    inchi = Chem.MolToInchi(mol) if mol is not None else ""
    inchikey = Chem.MolToInchiKey(mol) if mol is not None else ""
    key_blocks = _split_inchikey(inchikey)
    if mol is None or not inchi or key_blocks is None:
      _fail_loudly(
          error_type="INVALID_CANDIDATE_SMILES",
          what_was_received=f"candidate #{idx}: {smi!r}",
          why_rejected="RDKit cannot parse it or derive a standard InChIKey.",
          how_to_fix="Fix or remove this SMILES in `--candidates_smiles`.",
      )
    if len(Chem.GetMolFrags(mol)) > 1:
      _fail_loudly(
          error_type="UNSUPPORTED_CANDIDATE_STRUCTURE",
          what_was_received=f"candidate #{idx}: {smi!r} (disconnected)",
          why_rejected="Salts/mixtures would be dropped by MetFrag's filter.",
          how_to_fix="Pass the SMILES of the neutral parent molecule only.",
      )
    if any(atom.GetIsotope() for atom in mol.GetAtoms()):
      _fail_loudly(
          error_type="UNSUPPORTED_CANDIDATE_STRUCTURE",
          what_was_received=f"candidate #{idx}: {smi!r} (isotope-labelled)",
          why_rejected="MetFrag fragments labelled structures as unlabelled.",
          how_to_fix=(
              "MetFrag cannot score isotope-labelled structures; report this "
              "instead of substituting the unlabelled molecule."
          ),
      )
    charge = Chem.GetFormalCharge(mol)
    if charge not in allowed_charges:
      _fail_loudly(
          error_type="UNSUPPORTED_CANDIDATE_STRUCTURE",
          what_was_received=(
              f"candidate #{idx}: {smi!r} (net formal charge {charge:+d}) with "
              f"--monomer_adduct {monomer_adduct}"
          ),
          why_rejected=(
              "A charged candidate would be ionized twice; only [M]+ / [M]- "
              "allow charge +1 / -1."
          ),
          how_to_fix=(
              "Pass the neutral molecule, or use --monomer_adduct [M]+ / [M]- "
              "for an intrinsically charged ion."
          ),
      )
    rows.append({
        "Identifier": f"cand_{idx}",
        "MonoisotopicMass": repr(
            rdMolDescriptors.CalcExactMolWt(mol) + charge * _ELECTRON_MASS_DA
        ),
        "SMILES": smi,
        "InChI": inchi,
        "InChIKey": inchikey,
        "InChIKey1": key_blocks[0],
        "InChIKey2": key_blocks[1],
        "MolecularFormula": rdMolDescriptors.CalcMolFormula(mol),
        "CompoundName": f"cand_{idx}",
    })
  return rows


_METFRAG_COUNT_PATTERNS = {
    "candidates_loaded": re.compile(r"Got (\d+) candidate\(s\)"),
    "discarded_pre_filter": re.compile(
        r"(\d+) candidate\(s\) were discarded before processing"
    ),
    "discarded_errors": re.compile(
        r"(\d+) candidate\(s\) discarded during processing due to errors"
    ),
    "discarded_post_filter": re.compile(
        r"(\d+) candidate\(s\) discarded after processing"
    ),
    "candidates_stored": re.compile(r"Stored (\d+) candidate\(s\)"),
}
_JAVA_EXCEPTION_RE = re.compile(
    r"^\s*((?:[a-zA-Z_$][\w$]*\.)+[A-Z][\w$]*(?:Exception|Error)\b.*)$",
    re.MULTILINE,
)


def _parse_metfrag_process_log(stdout: str, stderr: str) -> dict[str, Any]:
  """Extract MetFragCL's candidate counts and Java exception lines.

  Log4j's `UnknownHostException` for the local host name (common in sandboxes)
  is kept apart in `ignored_java_exceptions`.
  """
  text = f"{stdout}\n{stderr}"
  summary: dict[str, Any] = {}
  for key, pattern in _METFRAG_COUNT_PATTERNS.items():
    match = pattern.search(text)
    summary[key] = int(match.group(1)) if match else None
  hostname = socket.gethostname()
  exceptions = [m.group(1).strip() for m in _JAVA_EXCEPTION_RE.finditer(text)]
  ignored = [
      e
      for e in exceptions
      if e.startswith("java.net.UnknownHostException") and hostname in e
  ]
  summary["java_exceptions"] = [e for e in exceptions if e not in ignored]
  summary["ignored_java_exceptions"] = ignored
  return summary


_LOCAL_CSV_COLUMNS = (
    "Identifier",
    "MonoisotopicMass",
    "SMILES",
    "InChI",
    "InChIKey",
    "InChIKey1",
    "InChIKey2",
    "MolecularFormula",
    "CompoundName",
)


def _write_local_csv(candidates: list[dict[str, str]], csv_path: str) -> str:
  """Write complete candidate rows to a MetFrag LocalCSV file (no fill-ins)."""
  with open(csv_path, "w", newline="", encoding="utf-8") as csv_file:
    writer = csv.writer(csv_file)
    writer.writerow(_LOCAL_CSV_COLUMNS)
    for cand in candidates:
      writer.writerow([cand[col] for col in _LOCAL_CSV_COLUMNS])
  return os.path.abspath(csv_path)


def _build_metfrag_params(
    *,
    peaklist_path: str,
    neutral_mass: float,
    precursor_ion_mode: int,
    is_positive: bool,
    results_dir: str,
    sample_name: str,
    fragment_tolerance_ppm: float,
    fragment_tolerance_da: float,
    maximum_tree_depth: int,
    local_csv_path: str,
    formula: str | None,
    allowed_elements: set[str] | None,
) -> dict[str, str]:
  """Build the MetFrag parameter dict; every fixed setting is passed explicitly.

  MetFrag always reads the candidates from the LocalCSV file; optional
  constraints add `NeutralPrecursorMolecularFormula` or the element filter.
  """
  pre_filters = [_METFRAG_PRE_FILTER_BASE]
  params = {
      "PeakListPath": os.path.abspath(peaklist_path),
      "NeutralPrecursorMass": repr(neutral_mass),
      # MetFrag overwrites `IsPositiveIonMode` from the code, and code 0 is
      # positive; only `PrecursorIonType` selects `[M]-`.
      **(
          {"PrecursorIonType": "[M]+" if is_positive else "[M]-"}
          if precursor_ion_mode == 0
          else {
              "PrecursorIonMode": str(precursor_ion_mode),
              "IsPositiveIonMode": "True" if is_positive else "False",
          }
      ),
      "FragmentPeakMatchAbsoluteMassDeviation": repr(fragment_tolerance_da),
      "FragmentPeakMatchRelativeMassDeviation": repr(fragment_tolerance_ppm),
      "MetFragScoreTypes": _METFRAG_SCORE_TYPES,
      "MetFragScoreWeights": _METFRAG_SCORE_WEIGHTS,
      "MetFragCandidateWriter": "CSV",
      "ResultsPath": os.path.abspath(results_dir),
      "SampleName": sample_name,
      "MaximumTreeDepth": str(maximum_tree_depth),
      "MetFragPeakListReader": _METFRAG_PEAK_LIST_READER,
      "MinimumAbsolutePeakIntensity": _METFRAG_MINIMUM_ABSOLUTE_PEAK_INTENSITY,
      "NumberMaximumPeaksUsed": _METFRAG_NUMBER_MAXIMUM_PEAKS_USED,
      "UseSmiles": _METFRAG_USE_SMILES,
      "MetFragFragmenterType": _METFRAG_FRAGMENTER_TYPE,
      "MaximumNumberOfAFragmentAddedToQueue": (
          _METFRAG_MAX_FRAGMENTS_ADDED_TO_QUEUE
      ),
      "MetFragUniqueFragmentMatches": _METFRAG_UNIQUE_FRAGMENT_MATCHES,
      "MetFragPostProcessingCandidateFilter": _METFRAG_POST_FILTER,
  }
  params["MetFragDatabaseType"] = "LocalCSV"
  params["LocalDatabasePath"] = os.path.abspath(local_csv_path)
  if formula:
    params["NeutralPrecursorMolecularFormula"] = formula
  if allowed_elements:
    pre_filters.append(_METFRAG_ELEMENT_FILTER)
    params["FilterIncludedElements"] = ",".join(sorted(allowed_elements))
  params["MetFragPreProcessingCandidateFilter"] = ",".join(pre_filters)
  return params


def _write_metfrag_params_file(params: dict[str, str], output_path: str) -> str:
  """Write MetFrag parameter key-value pairs to `output_path`."""
  with open(output_path, "w", encoding="utf-8") as f:
    for k, v in params.items():
      f.write(f"{k} = {v}\n")
  return os.path.abspath(output_path)


def _split_metfrag_list(value: str) -> list[str]:
  """Split a MetFrag `;`-separated list column; `NA` / empty -> []."""
  value = (value or "").strip()
  if not value or value == "NA":
    return []
  return [tok.strip() for tok in value.split(";") if tok.strip()]


def _parse_explained_peaks(
    identifier: str,
    expl_peaks_str: str,
    formulas_str: str,
    score_values_str: str,
    input_peaks: list[dict[str, float]],
) -> list[dict[str, Any]]:
  """Parse MetFrag's parallel explained-peak lists, mapped to input peaks.

  Each `<mz>` maps to exactly one input peak within
  `_EXPLAINED_PEAK_MZ_REL_TOL`;
  any inconsistency raises MetFragToolError instead of being patched over.
  """
  peak_tokens = _split_metfrag_list(expl_peaks_str)
  formula_tokens = _split_metfrag_list(formulas_str)
  score_tokens = _split_metfrag_list(score_values_str)
  if not (len(peak_tokens) == len(formula_tokens) == len(score_tokens)):
    raise MetFragToolError(
        f"Candidate {identifier!r}: MetFrag's ExplPeaks ({len(peak_tokens)}), "
        f"FormulasOfExplPeaks ({len(formula_tokens)}) and "
        f"FragmenterScore_Values ({len(score_tokens)}) lists differ in length: "
        f"{expl_peaks_str!r} / {formulas_str!r} / {score_values_str!r}."
    )
  explained: list[dict[str, Any]] = []
  for peak_tok, formula_tok, score_tok in zip(
      peak_tokens, formula_tokens, score_tokens
  ):
    mz_text = peak_tok.split("_", 1)[0]
    if ":" not in formula_tok:
      raise MetFragToolError(
          f"Candidate {identifier!r}: FormulasOfExplPeaks entry "
          f"{formula_tok!r} lacks the `<mz>:<formula>` form."
      )
    formula_mz_text, annotation = formula_tok.split(":", 1)
    if formula_mz_text.strip() != mz_text.strip():
      raise MetFragToolError(
          f"Candidate {identifier!r}: ExplPeaks m/z {mz_text} and "
          f"FormulasOfExplPeaks m/z {formula_mz_text} disagree."
      )
    try:
      mz_printed = float(mz_text)
      score_value = float(score_tok)
    except ValueError as exc:
      raise MetFragToolError(
          f"Candidate {identifier!r}: non-numeric MetFrag output "
          f"{peak_tok!r} / {formula_tok!r} / {score_tok!r}."
      ) from exc
    matches = [
        p
        for p in input_peaks
        if math.isclose(
            p["mz"], mz_printed, rel_tol=_EXPLAINED_PEAK_MZ_REL_TOL, abs_tol=0.0
        )
    ]
    if len(matches) != 1:
      raise MetFragToolError(
          f"Candidate {identifier!r}: MetFrag explained peak m/z {mz_text} "
          f"matches {len(matches)} input peak m/z values within a relative "
          f"tolerance of {_EXPLAINED_PEAK_MZ_REL_TOL} (expected exactly 1)."
      )
    explained.append({
        "mz": matches[0]["mz"],
        "intensity": matches[0]["intensity"],
        "annotation": annotation.strip(),
        "mz_printed_by_metfrag": mz_text,
        "fragmenter_score_value": score_value,
    })
  return explained


def _parse_metfrag_results_csv(
    results_csv: str,
    source_db: str,
    input_peaks: list[dict[str, float]],
    neutral_mass: float,
) -> list[dict[str, Any]]:
  """Parse a MetFrag results CSV into candidate dicts (no rounding).

  Returns candidates sorted by Score, then FragmenterScore, descending.
  """
  candidates: list[dict[str, Any]] = []
  with open(results_csv, "r", encoding="utf-8") as f:
    reader = csv.DictReader(f)
    rows = list(reader)
    header = set(reader.fieldnames or ())
    if not rows:
      # Zero candidates: MetFrag writes its default header without the
      # `<score type>_Values` column.
      if "Identifier" not in header:
        raise MetFragToolError(
            f"MetFrag results CSV {results_csv} has neither rows nor "
            f"MetFrag's default header; header was {sorted(header)}."
        )
      return []
    missing = [c for c in _METFRAG_RESULT_COLUMNS if c not in header]
    if missing:
      raise MetFragToolError(
          f"MetFrag results CSV {results_csv} lacks expected columns "
          f"{missing}; header was {sorted(header)}."
      )
    for row in rows:
      identifier = row["Identifier"]
      try:
        score = float(row["Score"])
        fragmenter_score = float(row["FragmenterScore"])
        num_expl = int(row["NoExplPeaks"])
        peaks_used = int(row["NumberPeaksUsed"])
        mono_mass = float(row["MonoisotopicMass"])
      except (TypeError, ValueError) as exc:
        raise MetFragToolError(
            f"Candidate {identifier!r}: malformed numeric MetFrag column: "
            f"{dict(row)!r}"
        ) from exc
      explained = _parse_explained_peaks(
          identifier,
          row["ExplPeaks"],
          row["FormulasOfExplPeaks"],
          row["FragmenterScore_Values"],
          input_peaks,
      )
      if len(explained) != num_expl:
        raise MetFragToolError(
            f"Candidate {identifier!r}: NoExplPeaks={num_expl} but "
            f"{len(explained)} explained peaks were listed."
        )
      candidates.append({
          "identifier": identifier,
          "name": row.get("CompoundName") or identifier,
          "smiles": row["SMILES"],
          "inchi_key": row["InChIKey"],
          "formula": row["MolecularFormula"],
          "monoisotopic_mass": mono_mass,
          "mass_deviation_ppm_from_neutral_mass": (
              (mono_mass - neutral_mass) / neutral_mass * 1e6
          ),
          "score": score,
          "fragmenter_score": fragmenter_score,
          "num_explained_peaks": num_expl,
          "num_peaks_used_by_metfrag": peaks_used,
          "explained_peaks": explained,
          "source_db": source_db,
      })
  candidates.sort(key=lambda c: (-c["score"], -c["fragmenter_score"]))
  return candidates


def run_metfrag_single(
    *,
    jar_path: str,
    peaks: list[dict[str, float]],
    neutral_mass: float,
    precursor_ion_mode: int,
    is_positive: bool,
    fragment_tolerance_ppm: float,
    fragment_tolerance_da: float,
    maximum_tree_depth: int,
    timeout_s: int,
    source_db: str,
    local_candidates: list[dict[str, str]],
    formula: str | None,
    allowed_elements: set[str] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, str]]:
  """Run MetFragCL once in a fresh system temp directory.

  Returns (candidates, process_summary, params passed to MetFrag). The install
  directory may be read-only, so it is not used as the run directory.
  """
  with tempfile.TemporaryDirectory(
      prefix="metfrag_run_", ignore_cleanup_errors=True
  ) as tmpdir:
    peaklist_path = os.path.join(tmpdir, "peaklist.txt")
    with open(peaklist_path, "w", encoding="utf-8") as f:
      for p in peaks:
        f.write(f"{p['mz']!r} {p['intensity']!r}\n")
    local_csv_path = _write_local_csv(
        local_candidates, os.path.join(tmpdir, "metfrag_candidates.csv")
    )
    sample_name = "metfrag_results"
    params = _build_metfrag_params(
        peaklist_path=peaklist_path,
        neutral_mass=neutral_mass,
        precursor_ion_mode=precursor_ion_mode,
        is_positive=is_positive,
        results_dir=tmpdir,
        sample_name=sample_name,
        fragment_tolerance_ppm=fragment_tolerance_ppm,
        fragment_tolerance_da=fragment_tolerance_da,
        maximum_tree_depth=maximum_tree_depth,
        local_csv_path=local_csv_path,
        formula=formula,
        allowed_elements=allowed_elements,
    )
    params_path = _write_metfrag_params_file(
        params, os.path.join(tmpdir, "parameters.txt")
    )
    cmd = ["java", "-jar", jar_path, params_path]
    print(f"[metfrag] Running: {' '.join(cmd)}", file=sys.stderr)
    try:
      res = subprocess.run(
          cmd,
          capture_output=True,
          text=True,
          timeout=timeout_s,
          check=False,
          cwd=tmpdir,
      )
    except subprocess.TimeoutExpired as exc:
      raise MetFragToolError(
          f"MetFragCL exceeded --timeout_s={timeout_s} s"
          f" (MaximumTreeDepth={maximum_tree_depth},"
          f" {len(local_candidates)} candidates). Increase --timeout_s, lower"
          " --maximum_tree_depth or --max_candidates."
      ) from exc
    tail = f"MetFragCL stderr tail:\n{res.stderr[-2000:]}"
    if res.returncode != 0:
      raise MetFragToolError(
          f"MetFragCL failed (exit {res.returncode}). {tail}"
      )

    summary = _parse_metfrag_process_log(res.stdout, res.stderr)
    exceptions = summary["java_exceptions"]
    problems = []
    if exceptions:
      problems.append(
          f"threw {len(exceptions)} Java exception(s) (first: {exceptions[0]})"
      )
    if summary["discarded_errors"]:
      problems.append(
          f"discarded {summary['discarded_errors']} candidate(s) due to errors"
      )
    if problems:
      what = "MetFragCL " + " and ".join(problems)
      if not summary["candidates_stored"]:
        raise MetFragToolError(
            f"{what} and stored no scored candidates (exit code was 0). {tail}"
        )
      print(
          f"[metfrag] WARNING: {what} while still storing "
          f"{summary['candidates_stored']} candidate(s); affected candidates "
          "are missing from the ranking.",
          file=sys.stderr,
      )

    results_csv = os.path.join(tmpdir, f"{sample_name}.csv")
    if not os.path.isfile(results_csv):
      raise MetFragToolError(
          "MetFragCL exited 0 but did not write its results CSV "
          f"{results_csv}. Files present: {sorted(os.listdir(tmpdir))}. {tail}"
      )
    candidates = _parse_metfrag_results_csv(
        results_csv, source_db, peaks, neutral_mass
    )
    return candidates, summary, params


class _StructuredArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose errors are structured `ERROR_TYPE` blocks (exit 2)."""

  def error(self, message: str) -> NoReturn:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"{self.prog}: {message}",
        why_rejected="The command line is incomplete or malformed.",
        how_to_fix=(
            "Pass every mandatory flag once with a valid value from the task "
            "(see SKILL.md); report any value you chose yourself. A value "
            "such as -1e5 or -inf is read as a flag: masses and tolerances "
            "must be numbers > 0 (fragment tolerances >= 0), so report such a "
            "value as invalid; never change its sign."
        ),
    )


def _supported_adducts_text() -> str:
  """Supported adducts as `Fiehn / MetFrag spelling -> code` for messages."""
  entries = []
  for name, (code, _, metfrag_type) in _SUPPORTED_METFRAG_ADDUCTS.items():
    spellings = name if metfrag_type == "[M]" else f"{name} / {metfrag_type}"
    entries.append(f"{spellings} -> {code}")
  return ", ".join(entries)


def _add_common_arguments(sub: argparse.ArgumentParser) -> None:
  """Flags shared by both subcommands; all mandatory."""
  sub.add_argument(
      "--peaks_file", required=True, help="ms_peaks_v1 MS2 spectrum JSON."
  )
  sub.add_argument(
      "--neutral_precursor_mass",
      type=float,
      required=True,
      help="Neutral monoisotopic mass of one molecule M in Da (> 0).",
  )
  sub.add_argument(
      "--monomer_adduct",
      required=True,
      help="Singly charged monomer adduct (Fiehn or MetFrag spelling).",
  )
  sub.add_argument(
      "--fragment_tolerance_ppm",
      type=float,
      required=True,
      help="Fragment match tolerance in ppm (>= 0), added to the Da part.",
  )
  sub.add_argument(
      "--fragment_tolerance_da",
      type=float,
      required=True,
      help="Fragment match tolerance in Da (>= 0); not both tolerances 0.",
  )
  sub.add_argument(
      "--maximum_tree_depth",
      type=int,
      required=True,
      help="MetFrag MaximumTreeDepth (>= 1).",
  )
  sub.add_argument(
      "--binary_install_directory",
      required=True,
      help=f"Directory containing {_JAR_NAME}.",
  )
  sub.add_argument(
      "--auto_setup",
      choices=["yes", "no"],
      required=True,
      help="yes: download the JAR if missing; no: never download.",
  )
  sub.add_argument(
      "--timeout_s",
      type=int,
      required=True,
      help="Wall-clock limit in seconds (> 0) for the MetFrag JVM.",
  )
  sub.add_argument("--output", required=True, help="Output JSON file path.")


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for metfrag."""
  parser = _StructuredArgumentParser(
      description=f"MetFrag MS2 candidate ranking ({_METFRAG_CITATION}).",
      allow_abbrev=False,
  )
  subparsers = parser.add_subparsers(dest="command", required=True)

  db = subparsers.add_parser(
      "database-search",
      help="Retrieve candidates from PubChem and rank them.",
      allow_abbrev=False,
  )
  _add_common_arguments(db)
  db.add_argument(
      "--database",
      choices=("PubChem",),
      required=True,
      help="Candidate database.",
  )
  db.add_argument(
      "--database_mass_tolerance_ppm",
      type=float,
      help="Neutral-mass window in ppm (> 0); only with --elements.",
  )
  db.add_argument(
      "--max_candidates",
      type=int,
      required=True,
      help="Candidate cap (> 0).",
  )
  db.add_argument(
      "--pubchem_max_cids",
      type=int,
      help="Max CIDs from the PubChem identifier search (> 0); PubChem only.",
  )
  db.add_argument(
      "--pubchem_retrieval_timeout_s",
      type=int,
      help="PubChem retrieval budget in seconds (> 0); PubChem only.",
  )
  constraint = db.add_mutually_exclusive_group(required=True)
  constraint.add_argument(
      "--formula", help="Known neutral molecular formula, e.g. C8H10N4O2."
  )
  constraint.add_argument(
      "--elements", help="Element alphabet, e.g. CHNOPS (include H)."
  )

  sm = subparsers.add_parser(
      "score-smiles",
      help="Score an explicit list of candidate SMILES (offline).",
      allow_abbrev=False,
  )
  _add_common_arguments(sm)
  sm.add_argument(
      "--candidates_smiles",
      required=True,
      help="Comma-separated candidate SMILES.",
  )
  return parser


def _require_flag_in_mode(
    args: argparse.Namespace, flag: str, *, required: bool, mode: str
) -> None:
  """Exit 2 if a mode-dependent flag is missing or given where it is unused."""
  value = getattr(args, flag.lstrip("-"))
  if required and value is None:
    _fail_loudly(
        error_type="MISSING_REQUIRED_FLAG",
        what_was_received=f"{flag} not given ({mode})",
        why_rejected=f"{flag} is mandatory in this mode; nothing is defaulted.",
        how_to_fix=f"Pass {flag} with a value from the task (or a stated one).",
    )
  if not required and value is not None:
    _fail_loudly(
        error_type="FLAG_NOT_APPLICABLE",
        what_was_received=f"{flag}={value!r} ({mode})",
        why_rejected=f"{flag} has no effect in this mode.",
        how_to_fix=f"Remove {flag} from the command line.",
    )


def _check(
    ok: bool, error_type: str, flag: str, value: Any, requirement: str
) -> None:
  """Exit 2 with a structured error for `flag` unless `ok`."""
  if not ok:
    _fail_loudly(
        error_type=error_type,
        what_was_received=f"{flag}={value}",
        why_rejected=f"`{flag}` must be {requirement}.",
        how_to_fix=_REJECTED_VALUE_FIX,
    )


def _canonical_monomer_adduct(monomer_adduct: str) -> str:
  """Canonical (Fiehn) name of `--monomer_adduct`; exit 2 if unsupported."""
  ion_type = monomer_adduct.strip()
  charge_match = _ION_CHARGE_RE.match(ion_type)
  if charge_match:
    count, signs, trailing_sign, trailing_count = charge_match.groups()
    if trailing_sign:  # `]+2` form: sign before the number.
      count, signs = trailing_count, trailing_sign
    charge = int(count) if count else len(signs)
    if charge > 1:
      _fail_loudly(
          error_type="UNSUPPORTED_CHARGE_STATE",
          what_was_received=f"--monomer_adduct={monomer_adduct!r}",
          why_rejected=(
              "This tool models singly charged ions only; the precursor ion "
              f"{ion_type} has charge {charge}{signs[0]}."
          ),
          how_to_fix=(
              "Report that this tool cannot evaluate multiply charged "
              "precursors; do not substitute a singly charged ion."
          ),
      )
  if ion_type not in _ADDUCT_SPELLINGS:
    _fail_loudly(
        error_type="UNSUPPORTED_METFRAG_ADDUCT",
        what_was_received=f"--monomer_adduct={monomer_adduct!r}",
        why_rejected=(
            "MetFrag 2.6.11 only models these adducts (Fiehn / MetFrag "
            f"spelling -> code): {_supported_adducts_text()}."
        ),
        how_to_fix=(
            "Get the canonical Fiehn name with the adduct-mass skill "
            "(`adduct_mass.py neutral-mass --precursor_mz <m/z> --adduct "
            "<adduct>` reports `canonical_adduct`; for a multimer use its "
            "`monomer_adduct` and the `neutral_mass` of one M) and pass that "
            "if it is listed; never substitute a different adduct. If it is "
            "not listed, report that MetFrag cannot model it."
        ),
    )
  return _ADDUCT_SPELLINGS[ion_type]


def _validate_cli_params(
    args: argparse.Namespace,
) -> tuple[str, list[str] | None, str | None, set[str] | None]:
  """Validate CLI values (exit 2 on error).

  Returns:
    (monomer_adduct, smiles_list, formula, allowed_elements), normalized.
  """
  _check(
      math.isfinite(args.neutral_precursor_mass)
      and args.neutral_precursor_mass > 0,
      "INVALID_NEUTRAL_MASS",
      "--neutral_precursor_mass",
      args.neutral_precursor_mass,
      "the finite neutral mass of M in Da (> 0), not an m/z",
  )
  tolerances = (args.fragment_tolerance_ppm, args.fragment_tolerance_da)
  if (
      not all(math.isfinite(t) and t >= 0 for t in tolerances)
      or max(tolerances) <= 0
  ):
    _fail_loudly(
        error_type="INVALID_FRAGMENT_TOLERANCE",
        what_was_received=(
            f"--fragment_tolerance_ppm={args.fragment_tolerance_ppm}, "
            f"--fragment_tolerance_da={args.fragment_tolerance_da}"
        ),
        why_rejected="Both must be finite and >= 0, and not both 0.",
        how_to_fix=_REJECTED_VALUE_FIX,
    )
  _check(
      args.maximum_tree_depth >= 1,
      "INVALID_MAX_TREE_DEPTH",
      "--maximum_tree_depth",
      args.maximum_tree_depth,
      "a positive integer",
  )
  _check(
      args.timeout_s > 0,
      "INVALID_TIMEOUT",
      "--timeout_s",
      args.timeout_s,
      "a positive integer number of seconds",
  )
  monomer_adduct = _canonical_monomer_adduct(args.monomer_adduct)

  if args.command == "database-search":
    formula, allowed_elements = _validate_database_search_params(args)
    return monomer_adduct, None, formula, allowed_elements
  smiles_list = [
      s.strip() for s in args.candidates_smiles.split(",") if s.strip()
  ]
  if not smiles_list:
    _fail_loudly(
        error_type="EMPTY_CANDIDATES_SMILES",
        what_was_received=f"--candidates_smiles={args.candidates_smiles!r}",
        why_rejected="No non-empty SMILES strings were found.",
        how_to_fix="Provide comma-separated SMILES strings.",
    )
  return monomer_adduct, smiles_list, None, None


def _validate_database_search_params(
    args: argparse.Namespace,
) -> tuple[str | None, set[str] | None]:
  """Validate database-search flags; returns (Hill formula, element set)."""
  constraint_mode = "--formula" if args.formula is not None else "--elements"
  _require_flag_in_mode(
      args,
      "--database_mass_tolerance_ppm",
      required=args.elements is not None,
      mode=f"database-search with {constraint_mode}",
  )
  for flag in ("--pubchem_max_cids", "--pubchem_retrieval_timeout_s"):
    _require_flag_in_mode(
        args,
        flag,
        required=True,
        mode=f"database-search --database {args.database}",
    )
  ppm = args.database_mass_tolerance_ppm
  _check(
      ppm is None or (math.isfinite(ppm) and ppm > 0),
      "INVALID_DATABASE_MASS_TOLERANCE",
      "--database_mass_tolerance_ppm",
      ppm,
      "finite and > 0",
  )
  if ppm is not None:
    # The PubChem --elements search queries the neutral-mass window
    # neutral_precursor_mass ± tolerance_da; it must be a finite number.
    tolerance_da = args.neutral_precursor_mass * ppm * 1e-6
    _check(
        math.isfinite(tolerance_da),
        "INVALID_DATABASE_MASS_TOLERANCE",
        "--database_mass_tolerance_ppm",
        ppm,
        "small enough that the neutral-mass window "
        "`--neutral_precursor_mass * ppm * 1e-6` in Da is finite (got "
        f"{tolerance_da})",
    )
  _check(
      args.max_candidates > 0,
      "INVALID_MAX_CANDIDATES",
      "--max_candidates",
      args.max_candidates,
      "a positive integer",
  )
  _check(
      args.pubchem_max_cids > 0,
      "INVALID_PUBCHEM_MAX_CIDS",
      "--pubchem_max_cids",
      args.pubchem_max_cids,
      "a positive integer",
  )
  _check(
      args.pubchem_retrieval_timeout_s > 0,
      "INVALID_TIMEOUT",
      "--pubchem_retrieval_timeout_s",
      args.pubchem_retrieval_timeout_s,
      "a positive integer number of seconds",
  )
  formula = None
  if args.formula is not None:
    try:
      formula = canonical_formula(args.formula.strip())
    except ValueError as exc:
      _fail_loudly(
          error_type="INVALID_MOLECULAR_FORMULA",
          what_was_received=f"--formula={args.formula!r}",
          why_rejected=str(exc),
          how_to_fix="Pass a neutral formula of element symbols with counts.",
      )
  allowed_elements = None
  if args.elements is not None:
    try:
      allowed_elements = parse_element_alphabet(args.elements.strip())
    except ValueError as exc:
      _fail_loudly(
          error_type="INVALID_ELEMENTS",
          what_was_received=f"--elements={args.elements!r}",
          why_rejected=str(exc),
          how_to_fix="Pass concatenated symbols from MetFrag's element table.",
      )
  return formula, allowed_elements


def _tool_failure(message: str) -> NoReturn:
  """Report a tool failure (exit 1) on stderr and as a one-line manifest."""
  print(f"ERROR: {message}", file=sys.stderr)
  print(
      json.dumps({
          "status": "tool_failure",
          "skill": "metfrag",
          "output_file": None,
          "error": message,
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
            "Pass a file path such as metfrag_result.json in an existing "
            "writable directory."
        ),
    )


def main(argv: list[str] | None = None) -> None:
  """Main entry point for MetFrag 2.6.11 MS2 search."""
  args = _build_parser().parse_args(argv)
  # Checked on the raw value: abspath() would drop a trailing separator.
  _validate_output_path(args.output)
  args.peaks_file = os.path.abspath(args.peaks_file)
  args.output = os.path.abspath(args.output)
  args.binary_install_directory = os.path.abspath(args.binary_install_directory)

  ion_type, smiles_list, formula, allowed_elements = _validate_cli_params(args)
  peaks = _load_ms_peaks_v1(args.peaks_file)

  if not shutil.which("java"):
    _fail_loudly(
        error_type="MISSING_JAVA_RUNTIME",
        what_was_received="shutil.which('java') is None",
        why_rejected="MetFrag 2.6.11 requires a Java runtime (`java`) on PATH.",
        how_to_fix="Install Java so `java` is on PATH, or report it missing.",
    )

  precursor_ion_mode, is_positive, metfrag_adduct = _SUPPORTED_METFRAG_ADDUCTS[
      ion_type
  ]

  # Checked before the JAR download and any database request or MetFrag run;
  # the output directory must already exist.
  _require_writable_dir(
      os.path.dirname(os.path.abspath(args.output)),
      "--output directory",
      create=False,
  )

  try:
    jar_path = ensure_metfrag_jar(
        args.binary_install_directory, auto_setup=(args.auto_setup == "yes")
    )
  except MetFragToolError as exc:
    _tool_failure(str(exc))

  common_run_kwargs = dict(
      jar_path=jar_path,
      peaks=peaks,
      neutral_mass=args.neutral_precursor_mass,
      precursor_ion_mode=precursor_ion_mode,
      is_positive=is_positive,
      fragment_tolerance_ppm=args.fragment_tolerance_ppm,
      fragment_tolerance_da=args.fragment_tolerance_da,
      maximum_tree_depth=args.maximum_tree_depth,
      timeout_s=args.timeout_s,
  )
  pubchem_retrieval: dict[str, Any] | None = None
  candidate_smiles_rows: list[dict[str, str]] | None = None

  try:
    if args.command == "score-smiles":
      source_db = "CandidatesSMILES"
      candidate_smiles_rows = _candidate_rows_from_smiles(
          smiles_list, monomer_adduct=ion_type
      )
      candidates, process_summary, metfrag_params = run_metfrag_single(
          **common_run_kwargs,
          source_db=source_db,
          local_candidates=candidate_smiles_rows,
          formula=None,
          allowed_elements=None,
      )
    else:
      source_db = "PubChem"
      # Formula search (PUG-REST fastformula) does not use the measured mass.
      tolerance_da = None
      if not formula:
        tolerance_da = (
            args.neutral_precursor_mass
            * args.database_mass_tolerance_ppm
            * 1e-6
        )
      prefetched, pubchem_retrieval = fetch_pubchem_candidates(
          neutral_mass=args.neutral_precursor_mass,
          tolerance_da=tolerance_da,
          formula=formula,
          allowed_elements=allowed_elements,
          max_candidates=args.max_candidates,
          max_cids=args.pubchem_max_cids,
          retrieval_timeout_s=args.pubchem_retrieval_timeout_s,
      )
      # MetFrag scores exactly the prefetched rows (no MetFrag mass window);
      # the formula or element constraint is passed on as a no-op.
      candidates, process_summary, metfrag_params = run_metfrag_single(
          **common_run_kwargs,
          source_db=source_db,
          local_candidates=prefetched,
          formula=formula,
          allowed_elements=allowed_elements,
      )
  except MetFragToolError as exc:
    _tool_failure(str(exc))
  except OSError as exc:
    _tool_failure(f"I/O failure while running MetFrag: {exc!r}")

  top_explained_peaks = candidates[0]["explained_peaks"] if candidates else []
  if pubchem_retrieval and pubchem_retrieval["retrieval_incomplete_reason"]:
    status = "incomplete_retrieval"
  else:
    status = "success" if candidates else "no_candidates"
  search_mode = (
      "score_smiles"
      if args.command == "score-smiles"
      else ("formula_database" if formula else "mass_window_database")
  )
  parameters_used = {
      **vars(args),
      "monomer_adduct": ion_type,
      "num_input_peaks": len(peaks),
      "metfrag_adduct_type": metfrag_adduct,
      "metfrag_precursor_ion_mode": precursor_ion_mode,
      "metfrag_is_positive_ion_mode": is_positive,
  }
  if args.command == "database-search":
    parameters_used["formula"] = formula
    parameters_used["elements"] = (
        "".join(sorted(allowed_elements)) if allowed_elements else None
    )

  output_payload: dict[str, Any] = {
      "computation_metadata": {
          "parameters_used": parameters_used,
          "fixed_tool_settings": {
              "metfrag_version": _METFRAG_VERSION,
              "metfrag_jar": jar_path,
              "polite_http_version": importlib.metadata.version("polite-http"),
              "rdkit_version": importlib.metadata.version("rdkit"),
              "metfrag_parameters_passed": metfrag_params,
          },
      },
      "status": status,
      "search_mode": search_mode,
      "source_db": source_db,
      "monomer_adduct": ion_type,
      "neutral_mass": args.neutral_precursor_mass,
      "formula": formula,
      "num_candidates": len(candidates),
      "candidates": candidates,
      "explained_peaks": top_explained_peaks,
      "pubchem_retrieval": pubchem_retrieval,
      "metfrag_process_summary": process_summary,
      "candidate_smiles_rows": candidate_smiles_rows,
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
            "[metfrag] WARNING: could not remove the temporary file "
            f"{tmp_path!r}: {cleanup_exc}\n"
        )
    _tool_failure(f"could not write --output {args.output!r}: {exc}")

  top_candidate = None
  if candidates:
    top_candidate = {
        k: candidates[0][k]
        for k in (
            "identifier",
            "smiles",
            "formula",
            "score",
            "fragmenter_score",
            "num_explained_peaks",
        )
    }
  manifest = {
      "status": status,
      "output_file": args.output,
      "search_mode": search_mode,
      "source_db": source_db,
      "num_candidates": len(candidates),
      "top_candidate": top_candidate,
      "jq_hint": (
          "jq '.candidates[:5] | map({identifier, smiles, formula, score, "
          "fragmenter_score, num_explained_peaks})' "
          + args.output
      ),
  }
  print(json.dumps(manifest))


if __name__ == "__main__":
  main()
