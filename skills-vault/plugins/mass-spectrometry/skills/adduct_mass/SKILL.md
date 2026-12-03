---
name: adduct-mass
description: >-
  Converts between the observed precursor m/z of an MS2 ion and the neutral
  monoisotopic mass of the analyte for a known ESI adduct, and looks up an
  adduct's charge, polarity and monomer ion. Use when the adduct is reported
  with the spectrum. Don't use for inferring an unknown adduct or for average
  molecular weights.
metadata:
  publisher: google
---

# ESI Adduct Mass and Charge Calculator (`adduct-mass`)

Computes exact precursor m/z ↔ neutral monoisotopic mass conversions for 49
catalogued electrospray ionization (ESI) adducts, including multimers and
multiply charged ions.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Use the script**: Run `scripts/adduct_mass.py` instead of doing adduct
    arithmetic by hand.
-   **This file and stderr suffice**: After an error, report the `ERROR_TYPE`
    block; do not open the script source or its tests to look for a way around
    it.
-   **Read the output file**: Inspect the JSON with `jq` (or Python if `jq` is
    unavailable).

## Quick Start

Run from the directory containing this `SKILL.md`:

```bash
uv run scripts/adduct_mass.py neutral-mass \
  --precursor_mz 195.087652 --adduct "[M+H]+" --output adduct_info.json
jq '{neutral_mass, precursor_charge, ion_mode, monomer_adduct,
  monomer_precursor_mz}' adduct_info.json
```

## Input

The script takes plain numbers and one adduct string on the command line; it
reads no files.

-   **Adduct notation**: Fiehn bracket notation `[nM+X-Y]z+` / `[nM+X-Y]z-`,
    i.e. the ion composition inside square brackets and the charge after the
    closing bracket (unit charge as a bare sign), e.g. `[M+H]+`, `[2M+Na]+`,
    `[M+2H]2+`, `[M+FA-H]-`. The script accepts every catalogue name and listed
    alias and reports the Fiehn canonical name in all outputs. Whitespace, an
    explicit unit charge and the order of the `+`/`-` terms are ignored, so
    `[M + H]+`, `[M+H]1+` and `[M+Na+H]2+` mean `[M+H]+`, `[M+H]+` and
    `[M+H+Na]2+`; a Unicode minus (`−`) reads as `-`, and a radical mark
    (`[M]+*`, `[M]+•`) is dropped.
-   **Transcribing spectrum metadata** (copy values, do not round them):
    -   `.mgf`: precursor m/z is the first number of `PEPMASS` (a second number
        is an intensity); the adduct is in `ADDUCT`, `PRECURSORTYPE` or `ION`
        (GNPS style); polarity in `IONMODE` and the charge state in `CHARGE`
        (e.g. `1+`, `2-`).
    -   `.msp`: `PrecursorMZ`, `Precursor_type` and `Ion_mode`.
    -   Pasted text, tables or values read from a figure: use the precursor m/z
        and adduct exactly as stated.
    -   Rewrite pure notation variants into bracket notation only when the
        result is unambiguous: e.g. `M+H` with positive mode / charge `1+` is
        `[M+H]+`; `[M+H]+1` is `[M+H]+`; `[M-H]` with negative mode is `[M-H]-`.
        If the charge sign or state cannot be read from the metadata, do not add
        one.
-   **Missing or ambiguous metadata**: if the adduct, the polarity or the
    precursor m/z is not reported, or the adduct is not in the catalogue, do not
    assume one (in particular do not default to `[M+H]+` / `[M-H]-`) and do not
    substitute a "close" catalogue adduct. Obtain it, or report that the value
    is missing. MS1-based adduct inference is out of scope.

## Subcommands and Arguments

All flags are required for their subcommand; there are no defaults. Every
subcommand writes its result to **`--output`**, the path of the output JSON file
(its directory must already exist).

-   **`neutral-mass`**: observed precursor m/z + adduct → neutral mass.
    -   **`--precursor_mz`**: Observed m/z of the fragmented ion (finite, > 0),
        unrounded; few decimals propagate into `neutral_mass`.
    -   **`--adduct`**: The adduct reported with the spectrum (see Input).
-   **`precursor-mz`**: neutral mass + adduct → theoretical precursor m/z.
    -   **`--neutral_mass`**: Monoisotopic mass of one neutral analyte molecule
        in Da (finite, > 0; not the average molecular weight).
    -   **`--adduct`**: As for `neutral-mass`.
-   **`list`**: all catalogue adducts with charge, multiplicity, mass delta and
    accepted aliases.
    -   **`--ion_mode`**: `positive`, `negative` or `any`.

## Deriving Parameters

The caller obtains every value from the **measurement metadata** (see Input),
which this skill cannot know; the caller takes it only from the user or the
spectrum metadata.

-   `--precursor_mz`: the observed value as reported, with all decimals.
-   `--adduct`: the reported adduct, never one picked to make a calculation
    work. `--ion_mode`: the reported polarity, or `any`.
-   `--neutral_mass`: a known neutral monoisotopic mass (e.g. of a candidate).

## Output

On success the script writes the JSON file and prints a one-line manifest
(`status`, `subcommand`, `output_file`, `jq_hint`) to stdout.

`neutral-mass` / `precursor-mz` write a flat object. Key fields: `neutral_mass`
(Da, one molecule), `precursor_mz` (echoed input, `neutral-mass`) or
`theoretical_precursor_mz` (`precursor-mz`), `precursor_charge` (signed z),
`canonical_adduct` (Fiehn name; pass this, not the input spelling, to other
skills), `monomer_adduct` and `monomer_precursor_mz` (same adduct with one
molecule, e.g. `[M+Na]+` for `[2M+Na]+`). Also: `input_adduct`, `description`,
`ion_mode`, `mult`, `is_multimer`, and `mass_delta` (Da, such that m/z = (mult *
neutral_mass + mass_delta) / |precursor_charge|). `list` writes `ion_mode`,
`count`, `aliases` (alias → canonical) and `adducts[]` with `adduct`,
`ion_mode`, `precursor_charge`, `mult`, `mass_delta`, `description`,
`monomer_adduct`. Every output has `computation_metadata.parameters_used` (the
flags passed).

-   Multiply charged precursors (e.g. `[M+2H]2+`) keep their charge:
    `monomer_adduct` is the ion itself. Tools that model only singly charged
    ions reject it; report that instead of converting to a singly charged ion.
-   `[M]+` / `[M]-` cover radical and intrinsically charged ions (e.g.
    quaternary ammonium); `neutral_mass` is the mass of the ion's elemental
    formula as a neutral (observed m/z + electron mass for `[M]+`).

## Supported Adducts

`list --ion_mode any` gives the authoritative catalogue with exact values; check
whether an adduct is supported there or in the list below, not in the scripts.

-   **Positive (33)**: `[M+3H]3+`, `[M+2H+Na]3+`, `[M+H+2Na]3+`, `[M+3Na]3+`,
    `[M+2H]2+`, `[M+H+NH4]2+`, `[M+H+Na]2+`, `[M+H+K]2+`, `[M+ACN+2H]2+`,
    `[M+2Na]2+`, `[M+2ACN+2H]2+`, `[M+3ACN+2H]2+`, `[M+H]+`, `[M+NH4]+`,
    `[M+Na]+`, `[M+CH3OH+H]+`, `[M+K]+`, `[M+ACN+H]+`, `[M+2Na-H]+`,
    `[M+IsoProp+H]+`, `[M+ACN+Na]+`, `[M+2K-H]+`, `[M+DMSO+H]+`, `[M+2ACN+H]+`,
    `[2M+H]+`, `[2M+NH4]+`, `[2M+Na]+`, `[2M+K]+`, `[2M+ACN+H]+`,
    `[2M+ACN+Na]+`, `[M+H-H2O]+`, `[M+H-2H2O]+`, `[M]+`.
-   **Negative (16)**: `[M-3H]3-`, `[M-2H]2-`, `[M-H2O-H]-`, `[M-H]-`,
    `[M+Na-2H]-`, `[M+Cl]-`, `[M+K-2H]-`, `[M+FA-H]-`, `[M+Hac-H]-`, `[M+Br]-`,
    `[M+TFA-H]-`, `[2M-H]-`, `[2M+FA-H]-`, `[2M+Hac-H]-`, `[3M-H]-`, `[M]-`.

Common alternative spellings (e.g. `[M+HCOO]-`, `[M+OAc]-`, `[M-H2O+H]+`,
`[M-H+2Na]+`), also in their dimer form (e.g. `[2M+OAc]-`), are accepted and
resolved to the canonical name; `list` reports them under `aliases`.

## Errors

Rejected input exits with code 2 and prints `ERROR_TYPE`, `WHAT_WAS_RECEIVED`,
`WHY_REJECTED` and `HOW_TO_FIX` to stderr; no output file is created. Types:
`UNSUPPORTED_ADDUCT`, `INVALID_PRECURSOR_MZ`, `INVALID_NEUTRAL_MASS`,
`NONPHYSICAL_MASS` (adduct does not fit the value, also for the monomer ion of a
multimer), `INVALID_ARGUMENTS` (also an empty `--output`, one ending in a path
separator or naming a directory). Two charge-inconsistent Fiehn rows are
unsupported: `[M+IsoProp+Na+H]+` (listed as 1+, but Na⁺ and H⁺ imply 2+) and
`2M+3H2O+2H` (listed as 1+ with m/z 2M + 28.02312, a 2+ value); `[M+IsoProp+H]+`
is supported. Never substitute another adduct for an unsupported one, and obtain
missing values. A rejected m/z or mass is reported as given: never change its
sign or magnitude (a negative neutral mass is not a typo for a positive one),
and report no converted value for it (none computed by hand or with your own
code).

If the output file cannot be written (e.g. its directory does not exist; it is
not created), the script exits with code 1, prints a `TOOL_FAILURE` line to
stderr and the one-line manifest `{"status": "tool_failure", "skill":
"adduct-mass", "output_file": null, "error": "..."}` to stdout; no output file
is created. Rerun with an `--output` path in an existing writable directory.

## Sources

Atomic masses: SCINE Utilities `ElementInfo.cpp`
(https://github.com/qcscine/utilities/blob/master/src/Utils/Utils/Geometry/ElementInfo.cpp,
BSD-3-Clause, https://github.com/qcscine/utilities/blob/master/LICENSE.txt;
AME2012 monoisotopic masses). Electron mass: CODATA 2018 (`scipy.constants`
`txt2018["electron mass in u"]`,
https://github.com/scipy/scipy/blob/main/scipy/constants/_codata.py,
BSD-3-Clause, https://github.com/scipy/scipy/blob/main/LICENSE.txt; NIST
archive, https://physics.nist.gov/cuu/Constants/ArchiveASCII/allascii_2018.txt).
Adducts and aliases: matchms `known_adducts_table.csv`
(https://github.com/matchms/matchms/blob/master/matchms/data/known_adducts_table.csv)
and `known_adduct_conversions.csv`
(https://github.com/matchms/matchms/blob/master/matchms/data/known_adduct_conversions.csv),
licensed under Apache 2.0
(https://github.com/matchms/matchms/blob/master/LICENSE; Huber, F. et al.,
*JOSS* **5**, 2411 (2020)); water losses from SIRIUS (Dührkop, K. et al., *Nat.
Methods* **16**, 299 (2019)); `[M]+` / `[M]-` from matchms and Ruttkies, C. et
al., *J. Cheminform.* **8**, 3 (2016).
