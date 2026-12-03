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

"""RDKit SMILES syntax/valence validator and formula/mass extractor.

All structure chemistry is delegated to RDKit (https://www.rdkit.org). The only
non-RDKit quantity is the formula RDBE = 1 + sum_i n_i * (v_i - 2) / 2 with the
lowest standard valences (Kind & Fiehn, BMC Bioinformatics 2007, 8:105, eq. 1).
"""

# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "rdkit==2026.9.1",
# ]
# ///

import argparse
from collections.abc import Iterator, Sequence
import contextlib
import json
import logging
import os
import re
import shlex
import stat
import sys
import tempfile
from typing import Any, NoReturn

import rdkit
from rdkit import Chem
from rdkit import rdBase
from rdkit.Chem import Descriptors
from rdkit.Chem import rdMolDescriptors

# Kind & Fiehn (2007) standard valences used for the formula RDBE.
_RDBE_VALENCES: dict[str, int] = {
    "C": 4,
    "Si": 4,
    "N": 3,
    "P": 3,
    "O": 2,
    "S": 2,
    "H": 1,
    "F": 1,
    "Cl": 1,
    "Br": 1,
    "I": 1,
}

# --expected_formula syntax: element symbols, each with an optional count
# >= 1, then an optional net charge suffix ('+', '-', '+2', '-2', ...).
_FORMULA_TOKEN_RE = re.compile(r"([A-Z][a-z]?)(\d*)")
_FORMULA_RE = re.compile(r"^((?:[A-Z][a-z]?\d*)+)([+-]\d*)?$")
_CHARGE_SUFFIX_RE = re.compile(r"[+-]\d*$")
_PERIODIC_TABLE = Chem.GetPeriodicTable()
_ELEMENT_SYMBOLS = frozenset(
    _PERIODIC_TABLE.GetElementSymbol(z) for z in range(1, 119)
)

_RDKIT_LOGGER_NAME = "rdkit"
# RDKit prefixes every log line with a "[hh:mm:ss] " timestamp.
_RDKIT_LOG_TIMESTAMP = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]\s*")

_PARSE_HINT = (
    "The SMILES string is not syntactically valid. Check parenthesis and "
    "square-bracket balance, that every ring-closure digit is opened and "
    "closed, and that every atom symbol exists."
)
_WILDCARD_HINT = (
    "Wildcard/attachment atoms ('*') have no defined element or mass. Replace "
    "every '*' with a concrete element symbol."
)
_SANITIZE_HINT = (
    "The SMILES parses but describes an impossible structure. Check atom "
    "valences and formal charges at the reported atom indices (0-based, in "
    "SMILES order), and that lowercase aromatic atoms form rings that can be "
    "written with alternating single/double bonds (add [nH] where needed)."
)

# Manifest keys copied from the result, by validity.
_VALID_MANIFEST_KEYS = (
    "canonical_smiles",
    "formula",
    "monoisotopic_mass",
    "formal_charge",
    "num_fragments",
    "inchi_key",
)
_INVALID_MANIFEST_KEYS = ("error_stage", "error", "hint")
_MATCH_MANIFEST_KEYS = ("formula_match", "formula_match_ignoring_charge")


def _fail_loudly(
    error_type: str,
    what_was_received: str,
    why_rejected: str,
    how_to_fix: str,
) -> NoReturn:
  """Print a loud, structured error to stderr and exit with code 2."""
  sys.stderr.write(
      f"ERROR_TYPE: {error_type}\nWHAT_WAS_RECEIVED: {what_was_received}\n"
      f"WHY_REJECTED: {why_rejected}\nHOW_TO_FIX: {how_to_fix}\n"
  )
  sys.exit(2)


# HOW_TO_FIX text per rejected-input ERROR_TYPE (exit code 2).
_HOW_TO_FIX: dict[str, str] = {
    "EMPTY_SMILES": "Pass the SMILES of the candidate structure to --smiles.",
    "INVALID_SMILES_WHITESPACE": (
        "Pass one SMILES without spaces per call; join fragments with '.'."
    ),
    "EMPTY_EXPECTED_FORMULA": (
        "Pass the formula, or omit --expected_formula for no comparison."
    ),
    "INVALID_EXPECTED_FORMULA": (
        "Pass only the formula (e.g. 'C8H10N4O2', 'C4H12N+'), or omit "
        "--expected_formula."
    ),
}


class InputError(ValueError):
  """Input rejected before RDKit runs; maps to an exit-code-2 ERROR_TYPE."""

  def __init__(self, error_type: str, flag: str, value: str, message: str):
    super().__init__(message)
    self.error_type = error_type
    self.flag = flag
    self.value = value


class _ListHandler(logging.Handler):
  """Logging handler that appends RDKit log messages to a list."""

  def __init__(self, messages: list[str]):
    super().__init__()
    self._messages = messages

  def emit(self, record: logging.LogRecord) -> None:
    message = _RDKIT_LOG_TIMESTAMP.sub("", record.getMessage()).strip()
    if message:
      self._messages.append(message)


@contextlib.contextmanager
def _capture_rdkit_log() -> Iterator[list[str]]:
  """Yields a list collecting RDKit log messages emitted inside the block.

  RDKit reports parse/sanitisation/InChI problems only via its log; the log
  is routed back to RDKit's C++ streams on exit.
  """
  rdBase.LogToPythonLogger()
  messages: list[str] = []
  handler = _ListHandler(messages)
  logger = logging.getLogger(_RDKIT_LOGGER_NAME)
  saved_handlers = list(logger.handlers)
  saved_propagate = logger.propagate
  logger.handlers = [handler]
  logger.propagate = False
  try:
    yield messages
  finally:
    logger.handlers = saved_handlers
    logger.propagate = saved_propagate
    rdBase.LogToCppStreams()


def _structure_counts(mol: Any) -> dict[str, Any]:
  """RDKit fragment, ring, bond, charge and radical counts plus formula RDBE."""
  mol_h = Chem.AddHs(mol)
  counts: dict[str, int] = {}
  for atom in mol_h.GetAtoms():
    counts[atom.GetSymbol()] = counts.get(atom.GetSymbol(), 0) + 1
  unmodelled = sorted(sym for sym in counts if sym not in _RDBE_VALENCES)
  num_fragments = len(Chem.GetMolFrags(mol))

  # Chem.GetSSSR gives the true SSSR (cyclomatic number); CalcNumRings
  # over-counts cages. Run on a kekulised copy as it overwrites ring info.
  mol_kek = Chem.Mol(mol)
  Chem.Kekulize(mol_kek, clearAromaticFlags=True)
  bond_types = [b.GetBondType() for b in mol_kek.GetBonds()]

  rdbe: float | None = None
  null_reason: str | None = None
  if num_fragments > 1:
    null_reason = (
        f"the SMILES has {num_fragments} fragments; the formula RDBE is "
        "defined for one connected species."
    )
  elif unmodelled:
    null_reason = (
        f"element(s) {unmodelled} have no standard valence in the Kind & "
        "Fiehn table."
    )
  else:
    rdbe = (
        2 + sum(counts[sym] * (_RDBE_VALENCES[sym] - 2) for sym in counts)
    ) / 2.0
  return {
      "num_fragments": num_fragments,
      "num_rings": len(Chem.GetSSSR(mol_kek)),
      "num_double_bonds": bond_types.count(Chem.BondType.DOUBLE),
      "num_triple_bonds": bond_types.count(Chem.BondType.TRIPLE),
      "rdbe": rdbe,
      "rdbe_null_reason": null_reason,
      "rdbe_unmodelled_elements": unmodelled,
      "formal_charge": int(Chem.GetFormalCharge(mol)),
      "num_radical_electrons": int(Descriptors.NumRadicalElectrons(mol)),
  }


def _neutral_formula_mass(mol: Any) -> float:
  """Sums neutral atomic masses (implicit H included), no electron correction.

  Uses `atom.GetMass()` on isotope-labelled atoms so untabulated isotopes (e.g.
  `[99CH4]`, where `GetMassForIsotope` returns 0.0) match `CalcExactMolWt`.
  """
  total = 0.0
  for atom in Chem.AddHs(mol).GetAtoms():
    if atom.GetIsotope():
      total += atom.GetMass()
    else:
      total += _PERIODIC_TABLE.GetMostCommonIsotopeMass(atom.GetAtomicNum())
  return total


def canonical_expected_formula(formula: str) -> str:
  """Rewrites a molecular formula in RDKit `CalcMolFormula` notation.

  Hill order (without carbon: H first, then alphabetical), repeats summed,
  counts of 1 omitted, charge suffix '+'/'-'/'+n'/'-n'. Raises ValueError.
  """
  text = formula.strip()
  match = _FORMULA_RE.match(text)
  if not match:
    if text.lower() == "none":
      raise ValueError(
          f"{formula!r} is not a molecular formula; to skip the formula "
          "comparison, omit the expected formula."
      )
    raise ValueError(
        f"{formula!r} is not a molecular formula: expected element symbols, "
        "each with an optional count, then an optional charge suffix ('+', "
        "'-', '+2', ...), with no spaces, parentheses, isotopes or other text."
    )
  body, charge_text = match.group(1), match.group(2)
  counts: dict[str, int] = {}
  for symbol, count_text in _FORMULA_TOKEN_RE.findall(body):
    if symbol not in _ELEMENT_SYMBOLS:
      raise ValueError(f"{formula!r} contains the unknown element {symbol!r}.")
    count = int(count_text) if count_text else 1
    if count < 1:
      raise ValueError(f"{formula!r} has a zero count for {symbol!r}.")
    counts[symbol] = counts.get(symbol, 0) + count
  if "C" in counts:
    order = ["C", "H"] + sorted(s for s in counts if s not in ("C", "H"))
  else:
    order = ["H"] + sorted(s for s in counts if s != "H")
  canonical = "".join(
      s + (str(counts[s]) if counts[s] > 1 else "")
      for s in order
      if s in counts
  )
  if charge_text:
    magnitude = int(charge_text[1:]) if len(charge_text) > 1 else 1
    if magnitude < 1:
      raise ValueError(f"{formula!r} has a zero charge suffix.")
    canonical += charge_text[0] + (str(magnitude) if magnitude > 1 else "")
  return canonical


def _invalid_result(
    smiles: str, error_stage: str, rdkit_messages: list[str], hint: str
) -> dict[str, Any]:
  """Builds the structured `valid: false` result."""
  return {
      "smiles": smiles,
      "valid": False,
      "error_stage": error_stage,
      "error": (
          "; ".join(rdkit_messages)
          if rdkit_messages
          else "RDKit rejected the SMILES without logging a reason."
      ),
      "rdkit_messages": rdkit_messages,
      "hint": hint,
  }


def _validate_structure(smiles: str) -> dict[str, Any]:
  """Parses and sanitises `smiles` with RDKit and computes its properties."""
  with _capture_rdkit_log() as parse_messages:
    unsanitized = Chem.MolFromSmiles(smiles, sanitize=False)
  if unsanitized is None:
    return _invalid_result(smiles, "parse", parse_messages, _PARSE_HINT)
  if any(atom.GetAtomicNum() == 0 for atom in unsanitized.GetAtoms()):
    return _invalid_result(
        smiles,
        "parse",
        [
            "Wildcard/dummy atom '*' (atomic number 0) has no defined element "
            "or mass."
        ],
        _WILDCARD_HINT,
    )

  # Parse with full sanitisation first (runs SANITIZE_CLEANUP_ORGANOMETALLICS
  # and stereo, which DetectChemistryProblems skips); use DetectChemistryProblems
  # only to diagnose why sanitisation failed. Warnings are kept, not printed.
  with _capture_rdkit_log() as sanitize_messages:
    mol = Chem.MolFromSmiles(smiles, sanitize=True)
  if mol is None:
    with _capture_rdkit_log():
      problems = Chem.DetectChemistryProblems(unsanitized)
    messages = (
        [f"{p.GetType()}: {p.Message()}" for p in problems]
        if problems
        else sanitize_messages
    )
    return _invalid_result(smiles, "sanitize", messages, _SANITIZE_HINT)

  with _capture_rdkit_log() as inchi_messages:
    inchi_str = Chem.MolToInchi(mol, options="")  # Standard InChI.
    inchi_key_str = Chem.InchiToInchiKey(inchi_str) if inchi_str else ""
  inchi_error: str | None = None
  if not inchi_str or not inchi_key_str:
    inchi_error = "RDKit returned an empty InChI/InChIKey for this molecule."

  with _capture_rdkit_log() as property_messages:
    # Isotope-labelled atoms count under their element symbol in `formula`
    # ([13CH4] -> "CH4"), while the mass uses the labelled isotope's mass.
    formula = rdMolDescriptors.CalcMolFormula(
        mol, separateIsotopes=False, abbreviateHIsotopes=False
    )
    monoisotopic_mass = float(
        rdMolDescriptors.CalcExactMolWt(mol, onlyHeavy=False)
    )
    structure_counts = _structure_counts(mol)
    neutral_formula_mass = _neutral_formula_mass(mol)
    canonical_smiles = Chem.MolToSmiles(
        mol, isomericSmiles=True, canonical=True
    )

  return {
      "smiles": smiles,
      "canonical_smiles": canonical_smiles,
      "valid": True,
      "formula": formula,
      "monoisotopic_mass": monoisotopic_mass,
      "neutral_formula_mass": neutral_formula_mass,
      "has_isotope_labels": any(
          atom.GetIsotope() != 0 for atom in mol.GetAtoms()
      ),
      **structure_counts,
      "inchi": inchi_str or None,
      "inchi_key": inchi_key_str or None,
      "inchi_error": inchi_error,
      "inchi_warnings": inchi_messages,
      "rdkit_warnings": sanitize_messages + property_messages,
      "message": "Valid SMILES string",
  }


def validate_smiles(
    smiles: str, *, expected_formula: str | None = None
) -> dict[str, Any]:
  """Validates a SMILES with RDKit; optionally compares with a formula.

  Raises InputError for empty/whitespace SMILES or a bad expected formula
  (RDKit would accept '' and ignore text after whitespace), RuntimeError if
  RDKit fails after its own checks passed.
  """
  if not smiles.strip():
    raise InputError(
        "EMPTY_SMILES",
        "--smiles",
        smiles,
        "An empty SMILES describes no structure (RDKit accepts it as zero "
        "atoms).",
    )
  if any(ch.isspace() for ch in smiles):
    raise InputError(
        "INVALID_SMILES_WHITESPACE",
        "--smiles",
        smiles,
        "RDKit ignores everything after the first whitespace as a name.",
    )
  expected_normalized: str | None = None
  if expected_formula is not None:
    if not expected_formula.strip():
      raise InputError(
          "EMPTY_EXPECTED_FORMULA",
          "--expected_formula",
          expected_formula,
          "An empty formula cannot be compared.",
      )
    try:
      expected_normalized = canonical_expected_formula(expected_formula)
    except ValueError as exc:
      raise InputError(
          "INVALID_EXPECTED_FORMULA",
          "--expected_formula",
          expected_formula,
          str(exc),
      ) from exc

  result = _validate_structure(smiles)
  if expected_formula is not None:
    match = match_ignoring_charge = None
    if result["valid"]:
      formula = result["formula"]
      match = formula == expected_normalized
      match_ignoring_charge = _CHARGE_SUFFIX_RE.sub(
          "", formula
      ) == _CHARGE_SUFFIX_RE.sub("", expected_normalized)
    result["expected_formula"] = expected_formula.strip()
    result["expected_formula_normalized"] = expected_normalized
    result["formula_match"] = match
    result["formula_match_ignoring_charge"] = match_ignoring_charge
  return result


def _tool_failure(message: str) -> int:
  """Reports a tool failure (not a rejected input); returns exit code 1."""
  sys.stderr.write(f"[rdkit-smiles-validation] TOOL_FAILURE: {message}\n")
  manifest = {
      "status": "tool_failure",
      "skill": "rdkit-smiles-validation",
      "output_file": None,
      "error": message,
  }
  sys.stdout.write(json.dumps(manifest) + "\n")
  return 1


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose usage errors print an ERROR_TYPE block."""

  def error(self, message: str) -> NoReturn:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"command line {sys.argv[1:]!r}",
        why_rejected=message,
        how_to_fix=f"Pass --smiles and --output; {self.format_usage().strip()}",
    )


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser."""
  parser = _ArgumentParser(
      description="Validate a SMILES with RDKit; report formula, mass, InChI.",
      allow_abbrev=False,
  )
  parser.add_argument(
      "--smiles", required=True, help="One SMILES string (no whitespace)."
  )
  parser.add_argument(
      "--expected_formula",
      default=None,
      help="Optional formula to compare, e.g. 'C8H10N4O2' or 'C4H12N+'.",
  )
  parser.add_argument(
      "--output",
      required=True,
      help="Path to write the result JSON (directory must exist).",
  )
  return parser


def _is_non_regular_existing_path(path: str) -> bool:
  """True if `path` exists (via lstat) and is not a regular file."""
  try:
    mode = os.lstat(path).st_mode
  except (OSError, ValueError):
    return False
  return not stat.S_ISREG(mode)


def _validate_output_path(output: str) -> None:
  """Rejects an --output that cannot name a regular file (exit 2)."""
  if (
      not output
      or output.endswith(os.sep)
      or (os.altsep is not None and output.endswith(os.altsep))
      or _is_non_regular_existing_path(output)
  ):
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=f"--output {output!r}",
        why_rejected=(
            "--output must name a file (regular file); it is empty, ends with "
            "a path separator, or names an existing directory, symlink, or "
            "special file."
        ),
        how_to_fix=(
            "Pass a regular file path such as result.json in an existing "
            "directory."
        ),
    )


def main(argv: Sequence[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  _validate_output_path(args.output)

  try:
    result = validate_smiles(
        args.smiles, expected_formula=args.expected_formula
    )
  except InputError as exc:
    _fail_loudly(
        error_type=exc.error_type,
        what_was_received=f"{exc.flag} {exc.value!r}",
        why_rejected=str(exc),
        how_to_fix=_HOW_TO_FIX[exc.error_type],
    )
  except RuntimeError as exc:
    return _tool_failure(str(exc))

  payload = {
      "computation_metadata": {
          "parameters_used": {"expected_formula": args.expected_formula},
          "rdkit_version": rdkit.__version__,
      },
      **result,
  }
  # Atomic write: a temp file next to --output (directory must exist), given
  # the mode open() would use under the current umask, then renamed.
  tmp_path: str | None = None
  try:
    with tempfile.NamedTemporaryFile(
        "w",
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
    if _is_non_regular_existing_path(args.output):
      raise OSError(f"refusing to replace non-regular path {args.output!r}")
    os.replace(tmp_path, args.output)
  except (OSError, ValueError) as exc:
    if tmp_path is not None:
      with contextlib.suppress(OSError):
        os.remove(tmp_path)
    return _tool_failure(f"could not write --output {args.output!r}: {exc}")

  keys = _VALID_MANIFEST_KEYS if result["valid"] else _INVALID_MANIFEST_KEYS
  manifest: dict[str, Any] = {
      "status": "success",
      "skill": "rdkit-smiles-validation",
      "output_file": args.output,
      "valid": result["valid"],
      "jq_hint": f"jq 'del(.computation_metadata)' {shlex.quote(args.output)}",
  }
  for key in keys + _MATCH_MANIFEST_KEYS:
    if key in result:
      manifest[key] = result[key]
  sys.stdout.write(json.dumps(manifest) + "\n")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
