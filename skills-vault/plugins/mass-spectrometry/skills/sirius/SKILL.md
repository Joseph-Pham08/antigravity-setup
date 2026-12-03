---
name: sirius
description: >-
  Ranks candidate molecular formulas for one singly charged MS2 precursor ion
  and annotates its fragment peaks with fragment formulas, de novo or for a
  known formula. Use when the molecular formula behind an MS2 spectrum is
  unknown or needs confirmation, or to explain fragment peaks by formula. Don't
  use for MS1-only spectra, multiply charged or radical precursor ions, or
  structure identification.
metadata:
  publisher: google
---

# SIRIUS MS2 Formula Identification & Fragmentation Trees

Thin wrapper around SIRIUS 6.2.2: SIRIUS does all chemistry (formula
decomposition, fragmentation tree scoring, peak assignment); the wrapper only
converts input and output.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).
2.  **SIRIUS 6.2.2 and `ExtractTrees.jar`** (pinned versions): found in
    `--binary_install_directory` (`sirius*/bin/sirius` and `ExtractTrees.jar`),
    or downloaded there (SIRIUS Linux x64 build, which bundles its own Java 21
    JRE, and `ExtractTrees.jar` from
    https://github.com/google-deepmind/extract_frag_trees) with
    `--auto_setup yes`. SIRIUS Version 6.2.2 is past its end of support and will
    no longer get bug fixes or security patches. Using an unsupported version
    may create vulnerabilities or compatibility problems that affect how the
    skill works and how secure it is. The user is responsible for keeping
    dependencies supported and secure, and for any risk from using unsupported
    versions.

## Core Rules

-   **Monomer ion only**: pass the singly charged monomer ion (for a multimer
    precursor such as `[2M+Na]+`, the adduct-mass skill's `monomer_adduct` and
    `monomer_precursor_mz`); never a multimer ion type or m/z. With the multimer
    m/z SIRIUS searches near 2M and returns a wrong formula. Multiply charged
    precursors are rejected.
-   **Choosing the alphabet**: MS2-only input has no isotope pattern, so SIRIUS
    has no evidence for or against F, Cl, Br, S or P, and each extra element
    admits near-isobaric formulas (e.g. C3 vs. SH4, 3.4 mDa). Both errors are
    possible: an element missing from the alphabet makes the true formula
    unreachable, and every extra element adds near-isobaric candidates. Choose
    the alphabet from what is known about the compound (compound class, losses
    such as HF or HCl), report the choice, and compare the top candidates
    instead of trusting rank 1 alone.
-   **Fragment evidence**: SIRIUS separates candidates of one mass by the
    fragment peaks below the monomer ion. If the spectrum has none (e.g. only
    the monomer and multimer ions), say so: the ranking then rests on the
    precursor mass alone, and the candidates are not distinguished by fragments.
-   **`no_candidates`**: report that no formula fits the constraints; check
    precursor m/z precision, monomer ion, adduct and alphabet before rerunning.
    Report only formulas that SIRIUS returned.
-   **Output**: always write via `--output` and inspect the JSON with `jq` (or
    Python if `jq` is unavailable).
-   **Citation & Terms**: state that SIRIUS 6.2.2 was used, cite Dührkop et al.,
    *Nature Methods* 2019, 16, 299–302 and Böcker & Dührkop, *J. Cheminf.* 2016,
    8, 5, and note the SIRIUS license terms when downloading via
    `--auto_setup yes` or on user request
    (https://github.com/sirius-ms/sirius/blob/v6.2.2/LICENSE.txt,
    https://bio.informatik.uni-jena.de/software/sirius/).

## Quick Start

The flag values are examples that fit the example spectrum (see Sources); each
flag is described, with the rule for choosing its value, in Deriving Parameters.

De novo formula identification (formula unknown):

```bash
cat > caffeine_ms2.json <<'EOF'
{"schema_version": "ms_peaks_v1", "ms_level": 2, "peaks": [
  {"mz": 83.0604, "intensity": 1530.2},
  {"mz": 110.0714, "intensity": 15741.6},
  {"mz": 138.0664, "intensity": 664590.9},
  {"mz": 151.0984, "intensity": 4084.7},
  {"mz": 163.0617, "intensity": 3028.7},
  {"mz": 177.0162, "intensity": 5723.5},
  {"mz": 195.088, "intensity": 27947.7}
]}
EOF
uv run scripts/sirius_fragmentation.py \
  --peaks_file caffeine_ms2.json \
  --monomer_precursor_mz 195.088 --monomer_adduct "[M+H]+" \
  --profile orbitrap --precursor_tolerance_ppm 10 --fragment_tolerance_ppm 10 \
  --elements CHNOPSFClBrI --bottom_up_search CUSTOM --candidates 10 \
  --binary_install_directory <tools_dir> --auto_setup yes \
  --timeout_s 300 --output sirius_caffeine.json
jq '{status, top_formula_candidate, top_formula_sirius_score,
  fragmentation_trees_status, num_explained_peaks,
  candidates: (.summaries["formula_identifications_top-10.tsv"]
    | map({formulaRank, molecularFormula, SiriusScore})),
  explained_peaks: .explained_peaks[:10]}' sirius_caffeine.json
```

Known formula (fragmentation tree for that formula only; `caffeine_ms2.json`
from the example above):

```bash
uv run scripts/sirius_fragmentation.py \
  --peaks_file caffeine_ms2.json \
  --monomer_precursor_mz 195.088 --monomer_adduct "[M+H]+" \
  --profile orbitrap --precursor_tolerance_ppm 10 --fragment_tolerance_ppm 10 \
  --formula C8H10N4O2 \
  --binary_install_directory <tools_dir> --auto_setup yes \
  --timeout_s 300 --output sirius_caffeine_formula.json
jq '{status, top_formula_candidate, fragmentation_trees_status,
  num_explained_peaks, explained_peaks: .explained_peaks[:10]}' \
  sirius_caffeine_formula.json
```

## Input

-   **Format**: one MS2 spectrum as an `ms_peaks_v1` JSON file (UTF-8, a BOM is
    accepted): `{"schema_version": "ms_peaks_v1", "ms_level": 2, "peaks":
    [{"mz": ..., "intensity": ...}, ...]}` with finite `mz > 0`,
    `intensity >= 0` (absolute or relative scale), at least one positive
    intensity, sorted by strictly ascending m/z without duplicates. Each peak
    object has exactly the keys `mz` and `intensity` (any other key is rejected
    with `INVALID_PEAKS_SCHEMA`); other top-level keys are ignored.
-   **Other inputs** (pasted peak lists, `.mgf` / `.msp` records, tables, peaks
    read from an image): write the peaks into that format yourself. Exact input:
    copy every peak exactly as measured (no added, rounded or dropped peaks).
    Merge duplicate m/z values with a spectrum preprocessing tool first.
-   **Metadata**: take the precursor m/z, adduct (ion type), polarity and MS
    level only from the user or the spectrum file. If they are not given, obtain
    them or report that they are missing; `[M+H]+`, positive mode and MS2 are
    not implied.

## Deriving Parameters

The caller obtains the **measurement metadata** (precursor m/z as reported with
`d` decimals, adduct, polarity, MS level, instrument type, precursor and
fragment mass accuracy in ppm) and the **runtime environment** (install
directory, download and network permission, time budget), which this skill
cannot know; the caller takes them only from the user, the spectrum file or the
environment. The caller chooses each flag with the rules below; a value chosen
without the information it depends on is an assumption and is reported as one. A
single value is the recommended choice for the stated purpose, not a default;
deviate when the purpose differs.

All parameters are explicit; there are no built-in defaults. Conditional flags
apply only in the stated context and are rejected otherwise. Each entry gives
the flag's meaning and range, then **Derive:** the rule for its value.

-   **`--peaks_file`** (required): MS2 spectrum file (see Input).
-   **`--monomer_precursor_mz`** (required): m/z (> 0) of the singly charged
    monomer ion given by `--monomer_adduct` (see Core Rules). **Derive:**
    adduct-mass output (`monomer_precursor_mz`) for the reported precursor m/z
    and adduct.
-   **`--monomer_adduct`** (required): monomer ion type, as Fiehn name or SIRIUS
    spelling (see Supported Adducts). **Derive:** adduct-mass output
    (`monomer_adduct`) for the reported precursor m/z and adduct.
-   **`--profile`** (required): `orbitrap` or `qtof`; selects SIRIUS' scoring
    mass deviations for that instrument. SIRIUS 6.2.2 has no FT-ICR profile.
    **Derive:** `orbitrap` for Orbitrap or FT-ICR (for FT-ICR data report that
    `orbitrap` was passed), `qtof` for Q-TOF; for an unknown instrument `qtof`
    (wider deviations), reported as an assumption.
-   **`--precursor_tolerance_ppm`** (required): maximum precursor mass deviation
    in ppm (> 0); SIRIUS applies a floor of `ppm × 2e-4` Da, so below m/z 200
    the window is wider than ppm × m/z. **Derive:** precursor accuracy +
    `10^-d / precursor m/z × 1e6`, as a reported m/z may be truncated; if the
    accuracy is unknown, assume the SIRIUS 6.2.2 instrument profile deviation (5
    ppm Orbitrap or FT-ICR, 10 ppm Q-TOF or unknown instrument). Too narrow
    drops the true formula.
-   **`--fragment_tolerance_ppm`** (required): maximum fragment mass deviation
    in ppm (> 0), with the same `ppm × 2e-4` Da floor. **Derive:** fragment
    accuracy; if unknown, assume as for the precursor.
-   **`--elements`** (conditional: only without `--formula`): element alphabet
    as concatenated element symbols without separators or counts
    (`CHNOPSFClBrI`, not `C,H,N,O`). No candidate formula, de novo or from
    SIRIUS' database, contains another element. In de novo runs it must contain
    the adduct's own elements (e.g. H, N for `[M+NH4]+`); the error names any
    that are missing. **Derive:** from what is known about the compound (see
    Core Rules → Choosing the alphabet); with nothing known about it, the broad
    alphabet `CHNOPSFClBrI` (MS2 data cannot rule out halogens). Include the
    adduct's elements.
-   **`--bottom_up_search`** (conditional: only without `--formula`): `DISABLED`
    (de novo decomposition only), `CUSTOM` (database formulas plus de novo
    decomposition below precursor m/z 400) or `BOTTOM_UP_ONLY` (database
    formulas only). **Derive:** `CUSTOM` if the compound may be catalogued,
    `DISABLED` for strict de novo, `BOTTOM_UP_ONLY` for known compounds.
-   **`--candidates`** (conditional: only without `--formula`): number of
    formula candidates kept and exported (> 0); the candidate table is
    `formula_identifications_top-<n>.tsv` with n = `--candidates` (n = 1 with
    `--formula`). **Derive:** enough to see how clearly rank 1 is ahead; more
    costs run time.
-   **`--formula`** (optional): one known neutral molecular formula; SIRIUS then
    computes only its fragmentation tree. With `--formula`, `--elements`,
    `--bottom_up_search` and `--candidates` are rejected with exit `2`.
    **Derive:** only a known or accepted formula, then omit those three flags;
    omit `--formula` for de novo identification (formula unknown) and pass
    `--elements`, `--bottom_up_search` and `--candidates` instead.
-   **`--binary_install_directory`** (required): the directory that holds SIRIUS
    6.2.2 (`sirius*/bin/sirius`) and `ExtractTrees.jar`; with `--auto_setup yes`
    missing binaries are downloaded into it. May be read-only when both are
    already installed. **Derive:** the directory that holds the caller's SIRIUS
    installation, or where it may be installed.
-   **`--auto_setup`** (required): `yes` downloads SIRIUS and `ExtractTrees.jar`
    if missing (network needed); `no` never downloads. **Derive:** `yes` only if
    downloading into `--binary_install_directory` is allowed.
-   **`--timeout_s`** (required): timeout as an integer number of seconds (> 0)
    per external step (3 SIRIUS/Java steps; with `--auto_setup yes` the SIRIUS
    download, its extraction, and the `ExtractTrees.jar` download are each
    bounded by it too). **Derive:** from the time budget; up to 3 steps run per
    call (plus setup downloads with `--auto_setup yes`), and larger precursors
    and alphabets need more time (several minutes for larger precursors).
-   **`--output`** (required): output JSON file path; its directory must already
    exist and be writable (checked before SIRIUS is located, downloaded or run).
    An empty path, one ending in a path separator or an existing directory is
    rejected with `INVALID_ARGUMENTS`.

## Supported Adducts

-   **Positive** (Fiehn name and SIRIUS spelling identical): `[M+H]+`,
    `[M+Na]+`, `[M+K]+`, `[M+NH4]+`, `[M+H-H2O]+`, `[M+H-2H2O]+`,
    `[M+CH3OH+H]+`, `[M+ACN+H]+`, `[M+ACN+Na]+`, `[M+2ACN+H]+`, `[M+DMSO+H]+`,
    `[M+2Na-H]+`, `[M+2K-H]+`.
-   **Negative** (identical): `[M-H]-`, `[M-H2O-H]-`, `[M+Cl]-`, `[M+Br]-`,
    `[M+TFA-H]-`, `[M+Na-2H]-`, `[M+K-2H]-`.
-   **Different spellings** (Fiehn name / SIRIUS spelling, both accepted):
    `[M+IsoProp+H]+` / `[M+C3H8O+H]+`; `[M+FA-H]-` / `[M+HCOO]-`; `[M+Hac-H]-` /
    `[M+CH3COO]-`.
-   **Rejected** (`UNSUPPORTED_SIRIUS_ADDUCT`): multiply charged ions,
    multimers, `[M]+` / `[M]-` (radical ions in Fiehn notation, different
    species in SIRIUS) and any other spelling. Get the canonical Fiehn name
    (and, for multimers, the monomer ion) with the adduct-mass skill and pass
    that; keep the adduct itself unchanged.

## Output

The stdout manifest is a single JSON line that repeats `status`, `output_file`,
`top_formula_candidate`, `top_formula_sirius_score`,
`fragmentation_trees_status`, `tree_summary` and the peak counts. The `--output`
JSON (written atomically; never partial) contains:

-   **`status`**: `success` (rank-1 tree exported), `no_candidates` (SIRIUS ran
    without error but no formula fits the precursor m/z, adduct and alphabet or
    formula; a valid result) or `tool_failure`.
-   **`computation_metadata`**: `sirius_version` and `parameters_used` (the
    scientific flag values and `timeout_s`, plus the `*_passed_to_sirius` values
    actually used and `sirius_config_pinned`).
-   **`summaries`**: `formula_identifications.tsv` (rank-1 row) and
    `formula_identifications_top-<n>.tsv` (all candidates) as lists of row dicts
    with SIRIUS' columns verbatim as strings (`formulaRank`, `molecularFormula`,
    `adduct`, `precursorFormula`, `SiriusScore`, `TreeScore`, `IsotopeScore`,
    `numExplainedPeaks`, `explainedIntensity`, `formulaId`, ...).
    `massErrorPrecursor(ppm)` is not meaningful for in-source loss and metal
    exchange ions (`[M+H-H2O]+`, `[M+2Na-H]+`, ...).
-   **`top_formula_candidate`**: rank-1 neutral formula as a bare string (e.g.
    `"C8H10N4O2"`); `top_formula_sirius_score`: its SIRIUS score. Both `null`
    without a candidate.
-   **`fragmentation_trees_status`**: `"ok"`, `"not computed: <reason>"` (no
    candidate) or `"failed: <reason>"`.
-   **`trees`**: SIRIUS trees keyed by `formulaId` (`molecularFormula`,
    `formulaRank`, `precursorIonType`, scores, `fragments[]`, `losses[]`);
    `tree_summary`: tree count, formulas and the rank-1 tree's `formulaId`.
-   **`explained_peaks`**: measured fragments of the rank-1 tree: `mz` (an input
    peak, bitwise equal), `annotation` (neutral fragment formula), `ionization`
    (e.g. `[M + H]+`), `relative_intensity` (relative to the most intense peak
    of SIRIUS' processed spectrum, not the input scale), `neutral_formula_mass`,
    `is_precursor`. `annotation` and `ionization` are SIRIUS' tree values: for
    adducts with an adduct part (e.g. `[M+NH4]+`, `[M+FA-H]-`) or a metal
    exchange (e.g. `[M+2Na-H]+`) they leave out the adduct part or one metal
    atom, so do not derive ion formulas from them; the full ion type is
    `tree_summary.top_tree_precursor_ion_type`. For adducts with an adduct part
    the adduct-loss peak can be missing, so explained coverage may be
    understated.
-   **`num_explained_peaks`**: `len(explained_peaks)`, including the precursor
    peak; `sirius_num_explained_peaks`: SIRIUS' `numExplainedPeaks`, excluding
    it.

## Errors

Exit `0`: `status` `success` or `no_candidates`. Exit `1`: `tool_failure`
(SIRIUS error, also a `SEVERE` line logged with exit 0, timeout, tree export
failure, or `--output` write failure). If `sirius formula` / `write-summaries`
failed or `--output` could not be written, no output file is written and stdout
is the single line `{"status": "tool_failure", "skill": "sirius", "output_file":
null, "error": "<message>"}`; after a tree export failure the output is written
(`output_file` set) and keeps SIRIUS' `summaries` with empty `trees` /
`explained_peaks`. Exit `2`: input, parameter or environment problem found
before SIRIUS ran (e.g. `UNWRITABLE_DIRECTORY` for a missing or read-only
`--output` directory, `INVALID_ARGUMENTS` for an `--output` that is empty, ends
in a path separator or is an existing directory); stderr gives `ERROR_TYPE`,
`WHAT_WAS_RECEIVED`, `WHY_REJECTED` and `HOW_TO_FIX`. Follow `HOW_TO_FIX`,
keeping the adduct, charge state, numeric values and MS level as given: report a
rejected numeric value as given and leave the choice of another value to the
user (never change the sign or magnitude of a rejected value), and keep MS1 data
labelled MS1. After `UNSUPPORTED_SIRIUS_ADDUCT`, get the canonical Fiehn name
with the adduct-mass skill (`adduct_mass.py neutral-mass` reports
`canonical_adduct`, and `monomer_adduct` / `monomer_precursor_mz` for multimers)
and pass that; never substitute a different adduct. After
`UNSUPPORTED_MS1_SPECTRUM`, report no formula; formulas come only from a
successful wrapper run, not from running the `sirius` binary directly (e.g.
`decomp`) or from hand calculation.

## Sources

Example MS2 spectrum (`caffeine_ms2.json`): MassBank record `MSBNK-UFZ-UF408903`
(*Caffeine; LC-ESI-ITFT; MS2; CE: 35; R=15000; [M+H]+*; Schulze, T. & Krauss,
M., Department of Effect-Directed Analysis, Helmholtz Centre for Environmental
Research - UFZ GmbH, Leipzig, Germany; Copyright (C) 2017;
https://massbank.eu/MassBank/RecordDisplay?id=MSBNK-UFZ-UF408903; MassBank:
Neumann, S. et al., *Nucleic Acids Res.* **54**, D601–D606 (2026),
https://doi.org/10.1093/nar/gkaf1193), licensed under CC BY (record field
`LICENSE: CC BY`, unversioned; https://creativecommons.org/licenses/); all 7 m/z
values and absolute intensities reformatted as `ms_peaks_v1` JSON. SIRIUS 6.2.2
binary: AGPL-3.0 (https://github.com/sirius-ms/sirius/blob/v6.2.2/LICENSE.txt,
https://bio.informatik.uni-jena.de/software/sirius/).
