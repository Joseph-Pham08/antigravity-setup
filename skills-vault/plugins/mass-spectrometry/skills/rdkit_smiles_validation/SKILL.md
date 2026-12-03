---
name: rdkit-smiles-validation
description: >-
  Validates a SMILES structure with RDKit and reports its canonical SMILES,
  molecular formula, monoisotopic mass, ring and double-bond counts and degrees
  of unsaturation (RDBE). Use when asked whether a SMILES or structure is valid
  or chemically sensible (valences, charges), when checking a candidate
  structure, comparing it with a known or predicted formula, or counting its
  rings or degrees of unsaturation. Don't use for converting between ion m/z
  and neutral mass, compound lookup or scoring a structure against a spectrum.
metadata:
  publisher: google
---

# RDKit SMILES Validation

Validates one SMILES string with RDKit and reports its canonical form, formula,
masses, ring and unsaturation counts and InChI.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Use the script**: Compute formula, masses, ring and bond counts and RDBE
    with `scripts/validate_smiles.py`, not with ad-hoc RDKit code or by hand.
-   **Charged structures**: Report which mass (ion or neutral) and which formula
    comparison (`formula_match` or `formula_match_ignoring_charge`) you use. If
    it is not specified whether the charge should count, choose one and state
    it.
-   **JSON Processing**: Inspect the `--output` JSON file using `jq` (or Python
    if `jq` is unavailable).
-   **Keep the results**: Leave the `--output` JSON file in place; do not delete
    it.

## Quick Start

```bash
uv run scripts/validate_smiles.py \
  --smiles "Cn1c(=O)c2c(ncn2C)n(C)c1=O" \
  --expected_formula C8H10N4O2 \
  --output caffeine.json
```

Values are examples; see Deriving Parameters for every flag. A short JSON
manifest is printed to stdout; the full result is in `--output`.

## Input

-   **One SMILES per call, no whitespace.** For several candidates, run the
    script once per candidate (sequentially) with a separate `--output` file
    each.
-   **Other representations**: if the structure is given as a name, a drawing,
    an image, InChI or a table, write it as SMILES first. Exact input: write
    exactly the atoms, charges and stereocentres shown in the source (none added
    or dropped); if the structure is ambiguous, clarify or report the ambiguity.
-   **Salts and multi-fragment SMILES** (`.`-separated) are evaluated exactly as
    written: `formula` and `monoisotopic_mass` include every fragment
    (`num_fragments` > 1) and `rdbe` is `null`. If only the parent compound is
    meant (e.g. the species observed in a mass spectrum), pass only that
    fragment and say so in the report.
-   **Charged species** (`[N+]`, `[O-]`, ...) are also evaluated as written:
    `monoisotopic_mass` is the ion mass and `formula` carries a charge suffix
    (`C4H12N+`). Check `formal_charge` before using the mass.
    `neutral_formula_mass` (no electron correction) is the neutral mass adduct
    calculators expect for an intrinsically charged `[M]+` / `[M]-`.
-   **Isotope labels** (`[13C]`, `[2H]`) are counted under their element symbol
    in `formula`; both masses use the labelled isotope's mass and
    `has_isotope_labels` is `true`. Wildcard/attachment atoms (`*`) have no
    defined element or mass and return `valid: false` (`error_stage: "parse"`).

## Deriving Parameters

Each flag is documented here once (meaning, accepted values, how to derive it).
The caller takes the structure and any expected formula only from the user or a
tool result, which this skill cannot know.

-   **`--smiles`** (required): One SMILES string, without whitespace. Derive:
    the candidate structure as given (see Input).
-   **`--output`** (required): Path of the result JSON regular file (not a
    directory, symlink or special device). Its directory must exist; it is not
    created. Derive: a new file name per candidate.
-   **`--expected_formula`** (optional; omit for no comparison): Known or
    predicted formula to compare with `formula`, in any element order (`ClH`,
    `H6C2O`, `CH3CH2OH` all work); it is rewritten in RDKit notation
    (`expected_formula_normalized`: Hill order, H first without carbon, e.g.
    `HCl`). Add the charge suffix (`+`, `-`, `+2`, ...) for a charged species.
    Rejected: spaces, parentheses (write `C4H12N+`, not `(CH3)4N+`), scores or
    other text, isotope labels, unknown elements, zero counts and `none`.
    Derive: a formula the caller knows or a tool predicted (e.g. a
    formula-identification result); omit it otherwise.

## Output

The stdout manifest has `status`, `output_file`, `valid`, `jq_hint` and a short
summary of the result. The `--output` file contains `smiles`, `valid` and:

With `valid: true`:

-   **`canonical_smiles`**: RDKit canonical isomeric SMILES.
-   **`formula`**: RDKit `CalcMolFormula` formula over all fragments, with net
    charge suffix (`C4H12N+`, `H8N2+2`).
-   **`monoisotopic_mass`**: Mass in Da of the species as written (electron mass
    corrected); **`neutral_formula_mass`**: neutral atomic masses of the same
    formula (equal for uncharged species).
-   **`num_fragments`**, **`num_rings`** (true SSSR ring count: cubane 5),
    **`num_double_bonds`**, **`num_triple_bonds`** (kekulised graph),
    **`formal_charge`**, **`num_radical_electrons`**, **`has_isotope_labels`**.
-   **`rdbe`**: Formula ring + double bond equivalents (Kind & Fiehn 2007
    valences); half-integer when `|formal_charge| + num_radical_electrons` is
    odd. Not compared with ring/bond counts (they differ for S=O, P=O). `null`
    with `rdbe_null_reason` / `rdbe_unmodelled_elements` for multi-fragment
    SMILES or elements outside the table (B, Se, metals).
-   **`inchi`**, **`inchi_key`**, **`inchi_error`**, plus `inchi_warnings`,
    `rdkit_warnings` (RDKit log messages) and a constant `message`.

With `valid: false`: **`error_stage`** (`parse` = syntax, `sanitize` =
impossible valence/charge/aromaticity), **`error`** and **`rdkit_messages`**
(the specific RDKit message, e.g. `AtomValenceException: ...`) and **`hint`**.

With `--expected_formula` (both cases): **`expected_formula`** (trimmed),
**`expected_formula_normalized`**, **`formula_match`** (exact, including the
charge suffix) and **`formula_match_ignoring_charge`** (charge suffix removed
from both, e.g. `C4H12N` vs `C4H12N+`); both matches are `null` for an invalid
SMILES.

`computation_metadata` holds `parameters_used` (`expected_formula`) and
`rdkit_version`.

## Errors

Exit code 0 for both `"valid": true` and `"valid": false`: an invalid SMILES is
a result; read `error_stage`, `error` and `hint`, fix the SMILES and rerun. Exit
code 1 is a tool failure (e.g. unwritable `--output`) with
`{"status": "tool_failure", "output_file": null, "error": ...}` on stdout. Exit
code 2 prints an `ERROR_TYPE` block with `HOW_TO_FIX` on stderr and writes no
file: `INVALID_ARGUMENTS` (also an empty `--output`, one ending in a path
separator, or naming a directory, symlink or special file), `EMPTY_SMILES`,
`INVALID_SMILES_WHITESPACE`, `EMPTY_EXPECTED_FORMULA`,
`INVALID_EXPECTED_FORMULA`.

## Sources

Structure validation and properties: RDKit (BSD-3-Clause,
https://github.com/rdkit/rdkit/blob/master/license.txt, https://www.rdkit.org).
Formula RDBE definition: Kind, T. & Fiehn, O., *BMC Bioinformatics* **8**, 105
(2007), eq. 1 (https://doi.org/10.1186/1471-2105-8-105, CC BY 2.0).
