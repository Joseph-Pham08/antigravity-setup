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

"""Exact ESI adduct mass and charge calculator for MS/MS spectra.

  M = (m/z * |charge| - mass_delta) / mult
  m/z = (mult * M + mass_delta) / |charge|,  mass_delta = delta_m_atoms - z*m_e

Atomic masses: SCINE Utilities ElementInfo.cpp (AME2012 monoisotopic masses;
https://github.com/qcscine/utilities/blob/master/src/Utils/Utils/Geometry/ElementInfo.cpp,
BSD-3-Clause, https://github.com/qcscine/utilities/blob/master/LICENSE.txt).
Electron mass: CODATA 2018 (scipy.constants._codata.txt2018, BSD-3-Clause,
https://github.com/scipy/scipy/blob/main/LICENSE.txt; NIST archive,
https://physics.nist.gov/cuu/Constants/ArchiveASCII/allascii_2018.txt). Adducts
and aliases:
matchms known_adducts_table.csv
(https://github.com/matchms/matchms/blob/master/matchms/data/known_adducts_table.csv)
and known_adduct_conversions.csv
(https://github.com/matchms/matchms/blob/master/matchms/data/known_adduct_conversions.csv),
licensed under Apache 2.0
(https://github.com/matchms/matchms/blob/master/LICENSE); see SKILL.md.
Adduct names use Fiehn bracket notation `[nM+X-Y]z+` / `[nM+X-Y]z-`.
"""

# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

import argparse
from collections.abc import Callable
import dataclasses
import json
import math
import os
import re
import shlex
import sys
import tempfile
from typing import Any, NoReturn

# Exact monoisotopic masses in u (SCINE Utilities / AME2012; CODATA 2018).
MASS_ELECTRON = 0.000548579909065
MASS_H = 1.00782503223
MASS_C = 12.00000000000
MASS_N = 14.00307400443
MASS_O = 15.99491461957
MASS_F = 18.99840316273
MASS_NA = 22.9897692820
MASS_S = 31.9720711744
MASS_CL = 34.968852682
MASS_K = 38.9637064864
MASS_BR = 78.9183376

# Neutral building blocks (sums of monoisotopic atomic masses).
_NH3 = MASS_N + 3 * MASS_H  # 17.02654910112
_H2O = 2 * MASS_H + MASS_O  # 18.01056468403
_CH3OH = MASS_C + 4 * MASS_H + MASS_O  # 32.02621474849
_ACN = 2 * MASS_C + 3 * MASS_H + MASS_N  # CH3CN, 41.02654910112
_FA = MASS_C + 2 * MASS_H + 2 * MASS_O  # HCOOH, 46.00547930360
_HAC = 2 * MASS_C + 4 * MASS_H + 2 * MASS_O  # CH3COOH, 60.02112936806
_ISOPROP = 3 * MASS_C + 8 * MASS_H + MASS_O  # C3H8O, 60.05751487741
_DMSO = 2 * MASS_C + 6 * MASS_H + MASS_O + MASS_S  # 78.01393598735
_TFA = 2 * MASS_C + MASS_H + 3 * MASS_F + 2 * MASS_O  # 113.99286375956


@dataclasses.dataclass(frozen=True)
class AdductEntry:
  """One catalogue adduct; m/z = (mult * M + mass_delta) / |charge|."""

  adduct: str
  ion_mode: str
  charge: int
  mult: int
  mass_delta: float
  description: str


def _make_adduct(
    adduct: str, charge: int, mult: int, atom_delta: float, description: str
) -> AdductEntry:
  """Builds an AdductEntry with mass_delta = atom_delta - z * m_e."""
  ion_mode = "positive" if charge > 0 else "negative"
  mass_delta = atom_delta - charge * MASS_ELECTRON
  return AdductEntry(adduct, ion_mode, charge, mult, mass_delta, description)


# (name, charge, mult, atom mass delta, description). 45 of the 47 Fiehn rows
# (30 of 32 positive, all 15 negative) plus 4 non-Fiehn species at the end of
# each polarity: water losses (SIRIUS default set) and [M]+ / [M]- (matchms;
# Ruttkies 2016). Two charge-inconsistent Fiehn rows are excluded:
# "[M+IsoProp+Na+H]+" (listed as 1+, but Na+ + H+ is 2+) and "2M+3H2O+2H"
# (listed as 1+ with m/z = 2M + 28.02312, but 28.02312 = (3 H2O + 2 H+) / 2 is
# a 2+ value).
_ADDUCT_ROWS = (
    ("[M+3H]3+", 3, 1, 3 * MASS_H, "Triply protonated molecule"),
    (
        "[M+2H+Na]3+",
        3,
        1,
        2 * MASS_H + MASS_NA,
        "Doubly protonated + sodium (3+)",
    ),
    ("[M+H+2Na]3+", 3, 1, MASS_H + 2 * MASS_NA, "Protonated + 2 sodium (3+)"),
    ("[M+3Na]3+", 3, 1, 3 * MASS_NA, "Triply sodiated molecule"),
    ("[M+2H]2+", 2, 1, 2 * MASS_H, "Doubly protonated molecule"),
    ("[M+H+NH4]2+", 2, 1, MASS_H + _NH3 + MASS_H, "Protonated + ammonium (2+)"),
    ("[M+H+Na]2+", 2, 1, MASS_H + MASS_NA, "Protonated + sodium (2+)"),
    ("[M+H+K]2+", 2, 1, MASS_H + MASS_K, "Protonated + potassium (2+)"),
    (
        "[M+ACN+2H]2+",
        2,
        1,
        _ACN + 2 * MASS_H,
        "Acetonitrile + doubly protonated (2+)",
    ),
    ("[M+2Na]2+", 2, 1, 2 * MASS_NA, "Doubly sodiated molecule"),
    (
        "[M+2ACN+2H]2+",
        2,
        1,
        2 * _ACN + 2 * MASS_H,
        "2 Acetonitrile + doubly protonated (2+)",
    ),
    (
        "[M+3ACN+2H]2+",
        2,
        1,
        3 * _ACN + 2 * MASS_H,
        "3 Acetonitrile + doubly protonated (2+)",
    ),
    ("[M+H]+", 1, 1, MASS_H, "Protonated molecule"),
    ("[M+NH4]+", 1, 1, _NH3 + MASS_H, "Ammonium adduct"),
    ("[M+Na]+", 1, 1, MASS_NA, "Sodium adduct"),
    ("[M+CH3OH+H]+", 1, 1, _CH3OH + MASS_H, "Methanol + proton adduct"),
    ("[M+K]+", 1, 1, MASS_K, "Potassium adduct"),
    ("[M+ACN+H]+", 1, 1, _ACN + MASS_H, "Acetonitrile + proton adduct"),
    ("[M+2Na-H]+", 1, 1, 2 * MASS_NA - MASS_H, "Disodium minus proton"),
    ("[M+IsoProp+H]+", 1, 1, _ISOPROP + MASS_H, "Isopropanol + proton adduct"),
    ("[M+ACN+Na]+", 1, 1, _ACN + MASS_NA, "Acetonitrile + sodium adduct"),
    ("[M+2K-H]+", 1, 1, 2 * MASS_K - MASS_H, "Dipotassium minus proton"),
    ("[M+DMSO+H]+", 1, 1, _DMSO + MASS_H, "DMSO + proton adduct"),
    ("[M+2ACN+H]+", 1, 1, 2 * _ACN + MASS_H, "2 Acetonitrile + proton"),
    ("[2M+H]+", 1, 2, MASS_H, "Protonated dimer"),
    ("[2M+NH4]+", 1, 2, _NH3 + MASS_H, "Ammonium dimer"),
    ("[2M+Na]+", 1, 2, MASS_NA, "Sodiated dimer"),
    ("[2M+K]+", 1, 2, MASS_K, "Potassiated dimer"),
    ("[2M+ACN+H]+", 1, 2, _ACN + MASS_H, "Acetonitrile + proton dimer"),
    ("[2M+ACN+Na]+", 1, 2, _ACN + MASS_NA, "Acetonitrile + sodium dimer"),
    # Positive, not in the Fiehn table.
    (
        "[M+H-H2O]+",
        1,
        1,
        MASS_H - _H2O,
        (
            "Protonated molecule after in-source loss of one water (not in the "
            "Fiehn table)"
        ),
    ),
    (
        "[M+H-2H2O]+",
        1,
        1,
        MASS_H - 2 * _H2O,
        (
            "Protonated molecule after in-source loss of two waters (not in the"
            " Fiehn table)"
        ),
    ),
    (
        "[M]+",
        1,
        1,
        0.0,
        (
            "Radical cation M+• or intrinsically charged cation (e.g."
            " quaternary ammonium; M = mass of its elemental formula as a"
            " neutral); m/z = M - m_e (not in the Fiehn table)"
        ),
    ),
    # Negative (Fiehn).
    ("[M-3H]3-", -3, 1, -3 * MASS_H, "Triply deprotonated molecule"),
    ("[M-2H]2-", -2, 1, -2 * MASS_H, "Doubly deprotonated molecule"),
    (
        "[M-H2O-H]-",
        -1,
        1,
        -_H2O - MASS_H,
        "In-source water loss + deprotonation",
    ),
    ("[M-H]-", -1, 1, -MASS_H, "Deprotonated molecule"),
    ("[M+Na-2H]-", -1, 1, MASS_NA - 2 * MASS_H, "Sodium di-deprotonated"),
    ("[M+Cl]-", -1, 1, MASS_CL, "Chloride adduct"),
    ("[M+K-2H]-", -1, 1, MASS_K - 2 * MASS_H, "Potassium di-deprotonated"),
    ("[M+FA-H]-", -1, 1, _FA - MASS_H, "Formate adduct ([M+HCOO]-)"),
    ("[M+Hac-H]-", -1, 1, _HAC - MASS_H, "Acetate adduct ([M+CH3COO]-)"),
    ("[M+Br]-", -1, 1, MASS_BR, "Bromide adduct"),
    ("[M+TFA-H]-", -1, 1, _TFA - MASS_H, "Trifluoroacetate adduct"),
    ("[2M-H]-", -1, 2, -MASS_H, "Deprotonated dimer"),
    ("[2M+FA-H]-", -1, 2, _FA - MASS_H, "Formate-adducted dimer"),
    ("[2M+Hac-H]-", -1, 2, _HAC - MASS_H, "Acetate-adducted dimer"),
    ("[3M-H]-", -1, 3, -MASS_H, "Deprotonated trimer"),
    # Negative, not in the Fiehn table.
    (
        "[M]-",
        -1,
        1,
        0.0,
        "Radical anion M-•; m/z = M + m_e (not in the Fiehn table)",
    ),
)

_ADDUCT_CATALOGUE: tuple[AdductEntry, ...] = tuple(
    _make_adduct(*row) for row in _ADDUCT_ROWS
)
_ADDUCT_BY_NAME: dict[str, AdductEntry] = {
    entry.adduct: entry for entry in _ADDUCT_CATALOGUE
}
_NON_FIEHN_ADDUCTS: frozenset[str] = frozenset(
    {"[M+H-H2O]+", "[M+H-2H2O]+", "[M]+", "[M]-"}
)
_FIEHN_ADDUCT_COUNT = len(_ADDUCT_CATALOGUE) - len(_NON_FIEHN_ADDUCTS)

# Input aliases (normalized keys) -> canonical name; from matchms tables and
# common MS-software spellings. [M+OAc]- maps to [M+Hac-H]- (+59.0139 Da),
# avoiding the matchms typo that lists it as 243.023 Da. Dimer and trimer
# forms are generated from these below; the order of the +/- terms does not
# matter (see `_term_order_key`).
_MONOMER_ALIASES: dict[str, str] = {
    # Formate
    "[M+HCOO]-": "[M+FA-H]-",
    "[M+HCO2]-": "[M+FA-H]-",
    "[M-H+FA]-": "[M+FA-H]-",
    "[M+HCOOH-H]-": "[M+FA-H]-",
    # Acetate
    "[M+CH3COO]-": "[M+Hac-H]-",
    "[M+CH3CO2]-": "[M+Hac-H]-",
    "[M+OAc]-": "[M+Hac-H]-",
    "[M-H+CH3COOH]-": "[M+Hac-H]-",
    "[M+CH3COOH-H]-": "[M+Hac-H]-",
    "[M+HAc-H]-": "[M+Hac-H]-",
    # Methanol
    "[M+MeOH+H]+": "[M+CH3OH+H]+",
    # In-source water losses (term order as in matchms / SIRIUS)
    "[M-H2O+H]+": "[M+H-H2O]+",
    "[M-2H2O+H]+": "[M+H-2H2O]+",
    "[M+H-H4O2]+": "[M+H-2H2O]+",
    "[M-H-H2O]-": "[M-H2O-H]-",
    # Alkali metal exchange (term order variants)
    "[M-H+2Na]+": "[M+2Na-H]+",
    "[M-H+2K]+": "[M+2K-H]+",
    "[M-2H+Na]-": "[M+Na-2H]-",
    "[M-2H+K]-": "[M+K-2H]-",
}


def _with_multimer_aliases(aliases: dict[str, str]) -> dict[str, str]:
  """Adds the [2M...] / [3M...] form of each alias whose multimer exists."""
  extended = dict(aliases)
  for alias, target in aliases.items():
    for n in ("2", "3"):
      multimer_target = f"[{n}M{target[2:]}"
      if multimer_target in _ADDUCT_BY_NAME:
        extended.setdefault(f"[{n}M{alias[2:]}", multimer_target)
  return extended


_ADDUCT_ALIASES: dict[str, str] = _with_multimer_aliases(_MONOMER_ALIASES)

_UNIT_CHARGE_RE = re.compile(r"\]1([+-])$")
_DIMER_PREFIX_RE = re.compile(r"^\[([23])M([+-].*)$")
# A radical mark on [M]+ / [M]- ("[M]+*", "[M]+•", "[M]•+").
_RADICAL_ION_RE = re.compile(r"^\[M\](?:([+-])[*•]|[*•]([+-]))$")
# "[nM<terms>]<charge>" with +/- terms, e.g. "[2M+FA-H]-".
_NAME_PARTS_RE = re.compile(r"^\[(\d*M)((?:[+-][^+\-\[\]]+)*)\](\d*[+-])$")
_TERM_RE = re.compile(r"[+-][^+-]+")


def _term_order_key(name: str) -> tuple[str, tuple[str, ...], str] | None:
  """Returns a key of a normalized name that ignores the order of its terms.

  "[M+Na+H]2+" and "[M+H+Na]2+" get the same key. Names that are not in
  "[nM<terms>]<charge>" form get None.

  Args:
    name: A normalized adduct name.

  Returns:
    (multimer prefix, sorted terms, charge suffix), or None.
  """
  match = _NAME_PARTS_RE.match(name)
  if match is None:
    return None
  multimer, terms, charge = match.groups()
  return multimer, tuple(sorted(_TERM_RE.findall(terms))), charge


def _build_term_order_index() -> dict[tuple[str, tuple[str, ...], str], str]:
  """Maps the term-order key of every catalogue name and alias to its target."""
  index = {}
  for name in [*_ADDUCT_BY_NAME, *_ADDUCT_ALIASES]:
    canonical = _ADDUCT_ALIASES.get(name, name)
    key = _term_order_key(name)
    if key is None:
      raise RuntimeError(f"Adduct name {name!r} is not in [nM...]z form.")
    previous = index.setdefault(key, canonical)
    if previous != canonical:
      raise RuntimeError(
          f"Adduct names {previous!r} and {canonical!r} differ only in term "
          "order."
      )
  return index


_TERM_ORDER_INDEX = _build_term_order_index()


class UnsupportedAdductError(ValueError):
  """Raised when an adduct string is neither a catalogue entry nor an alias."""


class NonPhysicalMassError(ValueError):
  """Raised when an input or computed mass / m/z is not finite and > 0."""


class InvalidInputValueError(NonPhysicalMassError):
  """Raised when an input mass / m/z is not a finite number > 0."""


def _fail_loudly(
    error_type: str,
    what_was_received: str,
    why_rejected: str,
    how_to_fix: str,
) -> NoReturn:
  """Print loud self-explanatory error to stderr and exit with code 2."""
  sys.stderr.write(
      f"ERROR_TYPE: {error_type}\n"
      f"WHAT_WAS_RECEIVED: {what_was_received}\n"
      f"WHY_REJECTED: {why_rejected}\n"
      f"HOW_TO_FIX: {how_to_fix}\n"
  )
  sys.exit(2)


def _require_positive_finite(name: str, value: float) -> None:
  """Raise InvalidInputValueError unless value is a finite number > 0."""
  if not math.isfinite(value) or value <= 0:
    raise InvalidInputValueError(
        f"{name} must be a finite number > 0, got {value}"
    )


def _normalize_notation(adduct: str) -> str:
  """Normalizes pure notation variants of an adduct name.

  Drops whitespace and an explicit unit charge ("[M + H]1+" -> "[M+H]+"),
  reads the Unicode minus sign as "-" and drops a radical mark of [M]+ / [M]-
  ("[M]+*" -> "[M]+").

  Args:
    adduct: The adduct name as given.

  Returns:
    The normalized name.
  """
  cleaned = _UNIT_CHARGE_RE.sub(
      r"]\1", "".join(adduct.split()).replace("\u2212", "-")
  )
  radical = _RADICAL_ION_RE.match(cleaned)
  if radical:
    return f"[M]{radical.group(1) or radical.group(2)}"
  return cleaned


def resolve_adduct(adduct: str) -> AdductEntry:
  """Resolves an adduct name or alias (any term order) to its catalogue entry."""
  cleaned = _normalize_notation(adduct)
  if not cleaned:
    raise UnsupportedAdductError("Adduct string cannot be empty.")
  canonical = _ADDUCT_ALIASES.get(cleaned, cleaned)
  key = _term_order_key(cleaned)
  if canonical not in _ADDUCT_BY_NAME and key is not None:
    canonical = _TERM_ORDER_INDEX.get(key, canonical)
  if canonical in _ADDUCT_BY_NAME:
    return _ADDUCT_BY_NAME[canonical]
  raise UnsupportedAdductError(
      f"Unsupported or unknown ESI adduct '{adduct}' (not a catalogue adduct "
      "or alias)."
  )


def list_adducts(ion_mode: str) -> list[AdductEntry]:
  """Return catalogue adducts filtered by 'positive', 'negative' or 'any'."""
  mode = ion_mode.strip().lower()
  if mode not in ("positive", "negative", "any"):
    raise ValueError(f"Invalid ion_mode {ion_mode!r}.")
  return [a for a in _ADDUCT_CATALOGUE if mode in ("any", a.ion_mode)]


def get_monomer_adduct_name(canonical_adduct: str) -> str:
  """Returns the same adduct with one analyte molecule ([2M+Na]+ -> [M+Na]+).

  Charge is kept, so multiply charged monomers (e.g. [M+2H]2+) map to
  themselves, never to a singly charged ion.
  """
  match = _DIMER_PREFIX_RE.match(canonical_adduct)
  return f"[M{match.group(2)}" if match else canonical_adduct


def _neutral_mass_from_entry(precursor_mz: float, entry: AdductEntry) -> float:
  """Computes M from a validated precursor m/z and a resolved entry."""
  neutral_mass = (
      precursor_mz * abs(entry.charge) - entry.mass_delta
  ) / entry.mult
  if not math.isfinite(neutral_mass) or neutral_mass <= 0:
    raise NonPhysicalMassError(
        f"precursor_mz {precursor_mz} does not fit adduct {entry.adduct}: "
        f"it implies a neutral mass of {neutral_mass:.6f} Da, which is not a "
        "finite number > 0."
    )
  return neutral_mass


def _precursor_mz_from_entry(neutral_mass: float, entry: AdductEntry) -> float:
  """Computes the m/z from a validated neutral mass and a resolved entry."""
  precursor_mz = (entry.mult * neutral_mass + entry.mass_delta) / abs(
      entry.charge
  )
  if not math.isfinite(precursor_mz) or precursor_mz <= 0:
    raise NonPhysicalMassError(
        f"neutral_mass {neutral_mass} does not fit adduct {entry.adduct}: it "
        f"implies a precursor m/z of {precursor_mz:.6f}, which is not a finite "
        "number > 0."
    )
  return precursor_mz


def calculate_neutral_mass(precursor_mz: float, adduct: str) -> float:
  """Returns M = (m/z * |z| - mass_delta) / mult; validates m/z first."""
  _require_positive_finite("precursor_mz", precursor_mz)
  return _neutral_mass_from_entry(precursor_mz, resolve_adduct(adduct))


def calculate_precursor_mz(neutral_mass: float, adduct: str) -> float:
  """Returns m/z = (mult * M + mass_delta) / |z|; validates M first."""
  _require_positive_finite("neutral_mass", neutral_mass)
  return _precursor_mz_from_entry(neutral_mass, resolve_adduct(adduct))


def _build_record(
    entry: AdductEntry,
    input_adduct: str,
    neutral_mass: float,
    precursor_mz_field: str,
    precursor_mz: float,
) -> dict[str, Any]:
  """Assembles the conversion record shared by both conversion subcommands."""
  monomer_adduct = get_monomer_adduct_name(entry.adduct)
  try:
    monomer_precursor_mz = _precursor_mz_from_entry(
        neutral_mass, _ADDUCT_BY_NAME[monomer_adduct]
    )
  except NonPhysicalMassError as exc:
    # Only multimers can get here (e.g. [3M-H]- at m/z 1.5 gives M = 0.84 Da).
    raise NonPhysicalMassError(
        f"Adduct {entry.adduct} implies M = {neutral_mass:.6f} Da, for which "
        f"the monomer-equivalent ion {monomer_adduct} has no finite m/z > 0."
    ) from exc
  return {
      "input_adduct": input_adduct,
      "canonical_adduct": entry.adduct,
      "description": entry.description,
      "ion_mode": entry.ion_mode,
      "precursor_charge": entry.charge,
      "mult": entry.mult,
      "is_multimer": entry.mult > 1,
      "mass_delta": entry.mass_delta,
      precursor_mz_field: precursor_mz,
      "neutral_mass": neutral_mass,
      "monomer_adduct": monomer_adduct,
      "monomer_precursor_mz": monomer_precursor_mz,
  }


def compute_neutral_mass_record(
    precursor_mz: float, adduct: str
) -> dict[str, Any]:
  """Full record for an observed precursor m/z (validated before the adduct)."""
  _require_positive_finite("precursor_mz", precursor_mz)
  entry = resolve_adduct(adduct)
  neutral_mass = _neutral_mass_from_entry(precursor_mz, entry)
  return _build_record(
      entry, adduct, neutral_mass, "precursor_mz", precursor_mz
  )


def compute_precursor_mz_record(
    neutral_mass: float, adduct: str
) -> dict[str, Any]:
  """Full record with the theoretical m/z (M validated before the adduct)."""
  _require_positive_finite("neutral_mass", neutral_mass)
  entry = resolve_adduct(adduct)
  mz = _precursor_mz_from_entry(neutral_mass, entry)
  return _build_record(
      entry, adduct, neutral_mass, "theoretical_precursor_mz", mz
  )


class _ArgumentParser(argparse.ArgumentParser):
  """ArgumentParser whose usage errors print a structured ERROR_TYPE block."""

  def error(self, message: str) -> NoReturn:
    _fail_loudly(
        error_type="INVALID_ARGUMENTS",
        what_was_received=" ".join(sys.argv[1:]),
        why_rejected=f"{self.prog}: {message}",
        how_to_fix=(
            "Pass a subcommand and all its required flags with values from "
            "the task (see `--help`); do not invent values. A value such as "
            "-1e5 or -inf is read as a flag: masses and m/z values must be "
            "numbers > 0, so report such a value as invalid; never change "
            "its sign."
        ),
    )


def _build_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for adduct-mass."""
  parser = _ArgumentParser(
      description="Exact ESI adduct m/z <-> neutral monoisotopic mass.",
      allow_abbrev=False,
  )
  sub = parser.add_subparsers(dest="subcommand", required=True)
  p_nm = sub.add_parser(
      "neutral-mass",
      help="Precursor m/z + adduct -> neutral mass.",
      allow_abbrev=False,
  )
  p_nm.add_argument(
      "--precursor_mz",
      type=float,
      required=True,
      help="Observed precursor m/z (> 0), as reported.",
  )
  p_mz = sub.add_parser(
      "precursor-mz",
      help="Neutral mass + adduct -> theoretical m/z.",
      allow_abbrev=False,
  )
  p_mz.add_argument(
      "--neutral_mass",
      type=float,
      required=True,
      help="Neutral monoisotopic mass in Da (> 0).",
  )
  for p in (p_nm, p_mz):
    p.add_argument(
        "--adduct", required=True, help='Fiehn notation, e.g. "[M+H]+".'
    )
  p_list = sub.add_parser(
      "list", help="List catalogue adducts and aliases.", allow_abbrev=False
  )
  p_list.add_argument(
      "--ion_mode",
      required=True,
      choices=["positive", "negative", "any"],
      help="Polarity filter.",
  )
  for p in (p_nm, p_mz, p_list):
    p.add_argument("--output", required=True, help="Output JSON file path.")
  return parser


def _tool_failure(message: str) -> NoReturn:
  """Reports a tool failure (stderr detail, stdout manifest) and exits 1."""
  sys.stderr.write(f"[adduct-mass] TOOL_FAILURE: {message}\n")
  sys.stdout.write(
      json.dumps({
          "status": "tool_failure",
          "skill": "adduct-mass",
          "output_file": None,
          "error": message,
      })
      + "\n"
  )
  sys.exit(1)


def _write_output_or_fail(output: str, payload: dict[str, Any]) -> None:
  """Atomically writes the JSON payload; write errors are tool failures."""
  tmp_path = None
  try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=os.path.dirname(os.path.abspath(output)),
        prefix=f".{os.path.basename(output)}.",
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
    os.replace(tmp_path, output)
  except (OSError, ValueError) as exc:
    if tmp_path is not None and os.path.exists(tmp_path):
      try:
        os.remove(tmp_path)
      except OSError as cleanup_exc:
        sys.stderr.write(
            "[adduct-mass] WARNING: could not remove the temporary "
            f"file {tmp_path!r}: {cleanup_exc}\n"
        )
    _tool_failure(f"could not write --output {output!r}: {exc}")


def _compute_record_or_fail(
    compute_fn: Callable[[float, str], dict[str, Any]],
    value_flag: str,
    value: float,
    adduct: str,
    invalid_value_error_type: str,
) -> dict[str, Any]:
  """Runs a compute_*_record function and maps errors to loud CLI failures."""
  try:
    return compute_fn(value, adduct)
  except InvalidInputValueError as exc:
    _fail_loudly(
        error_type=invalid_value_error_type,
        what_was_received=f"{value_flag} {value}",
        why_rejected=str(exc),
        how_to_fix=(
            "Report the rejected value as given; never change its sign or "
            "magnitude. Rerun only with a valid value (> 0) taken from the "
            "measurement metadata, or report the value as missing or invalid."
        ),
    )
  except UnsupportedAdductError as exc:
    _fail_loudly(
        error_type="UNSUPPORTED_ADDUCT",
        what_was_received=f"--adduct {adduct!r}",
        why_rejected=str(exc),
        how_to_fix=(
            "Rewrite pure notation variants as [nM+X-Y]z+/- (see "
            "`adduct_mass.py list --ion_mode any --output <file>`); never "
            "substitute a different adduct, report it as unsupported instead."
        ),
    )
  except NonPhysicalMassError as exc:
    _fail_loudly(
        error_type="NONPHYSICAL_MASS",
        what_was_received=f"{value_flag} {value} --adduct {adduct!r}",
        why_rejected=str(exc),
        how_to_fix=(
            "Check the adduct against the spectrum (polarity, charge, "
            "multimer) and that the value is an m/z or a neutral mass in Da."
        ),
    )


# subcommand -> (compute function, value flag, invalid-value error, jq filter).
_CONVERSIONS = {
    "neutral-mass": (
        compute_neutral_mass_record,
        "precursor_mz",
        "INVALID_PRECURSOR_MZ",
        (
            "{neutral_mass, ion_mode, precursor_charge, mult, monomer_adduct, "
            "monomer_precursor_mz}"
        ),
    ),
    "precursor-mz": (
        compute_precursor_mz_record,
        "neutral_mass",
        "INVALID_NEUTRAL_MASS",
        (
            "{theoretical_precursor_mz, neutral_mass, ion_mode,"
            " precursor_charge, mult}"
        ),
    ),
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
            "Pass a file path such as adduct_info.json in an existing "
            "directory."
        ),
    )


def main() -> None:
  args = _build_parser().parse_args()
  _validate_output_path(args.output)
  out_abs = os.path.abspath(args.output)

  if args.subcommand == "list":
    entries = list_adducts(args.ion_mode)
    listed = {e.adduct for e in entries}
    adducts = [
        {
            "adduct": e.adduct,
            "ion_mode": e.ion_mode,
            "precursor_charge": e.charge,
            "mult": e.mult,
            "mass_delta": e.mass_delta,
            "description": e.description,
            "monomer_adduct": get_monomer_adduct_name(e.adduct),
        }
        for e in entries
    ]
    payload = {
        "computation_metadata": {
            "parameters_used": {"ion_mode": args.ion_mode}
        },
        "ion_mode": args.ion_mode,
        "count": len(adducts),
        "aliases": {
            alias: target
            for alias, target in _ADDUCT_ALIASES.items()
            if target in listed
        },
        "adducts": adducts,
    }
    jq_filter = ".adducts[] | {adduct, precursor_charge, mult, mass_delta}"
  else:
    compute_fn, name, error_type, jq_filter = _CONVERSIONS[args.subcommand]
    value = getattr(args, name)
    record = _compute_record_or_fail(
        compute_fn, f"--{name}", value, args.adduct, error_type
    )
    payload = {
        "computation_metadata": {
            "parameters_used": {name: value, "adduct": args.adduct}
        },
        **record,
    }

  _write_output_or_fail(out_abs, payload)
  print(
      json.dumps({
          "status": "success",
          "subcommand": args.subcommand,
          "output_file": out_abs,
          "jq_hint": f"jq '{jq_filter}' {shlex.quote(out_abs)}",
      })
  )


if __name__ == "__main__":
  main()
