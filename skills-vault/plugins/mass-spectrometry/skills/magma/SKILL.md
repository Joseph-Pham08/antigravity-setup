---
name: magma
description: >-
  Annotates the MS2 fragment peaks of one candidate structure (SMILES) with
  in-silico substructures from MAGMa. Use when checking how well a known
  candidate explains a tandem mass spectrum of a singly charged protonated,
  deprotonated or common salt-adduct ion. Don't use for MS1 spectra, multiply
  charged ions, other adducts, or for retrieving or ranking candidates.
metadata:
  publisher: google
---

# MAGMa MS2 Substructure Annotation

Annotates every peak of one MS2 spectrum with the substructures of a candidate
molecule that MAGMa 1.3 (commit bfad0cc) generates by bond cleavage, including
hydrogen rearrangements; all masses, windows and scores come from MAGMa.

> **Stop if the precursor m/z or the adduct is not stated.** Ask the user for
> it, or report that the annotation cannot be run, before running anything. Take
> them only from the user or the spectrum file, not from a filename, a peak in
> the spectrum, the candidate structure or the Quick Start example.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Adduct scope**: MAGMa models every MS2 fragment as `[F+nH]+` / `[F-nH]-`
    regardless of the precursor adduct, and the unfragmented molecule only as
    `[M+H]+` / `[M]+` or `[M-H]-` / `[M]-`. For metal adducts (e.g. `[M+Na]+`),
    say so in the answer and suggest a fragmentation tool that models
    metal-containing fragments. Other adducts (formate, acetate, `[M+H-H2O]+`,
    pre-charged `[M]+` / `[M]-`) are rejected; do not substitute a supported
    adduct (e.g. `[M-H]-` for `[M+FA-H]-`).
-   **Structures**: only C, H, N, O, F, P, S, Cl, Br and I. Pass one neutral,
    unlabelled, connected structure (e.g. the free acid or base instead of a
    salt). For amino acids and other zwitterion-forming compounds pass the
    uncharged covalent form (e.g. `CC(N)C(=O)O`, not `CC([NH3+])C(=O)[O-]`):
    MAGMa takes the hydrogens of `[NH3+]` / `[O-]` literally. Permanently
    charge-separated species such as betaines are outside MAGMa's neutral model.
-   **No intensity cutoff, no ranking**: unlike MAGMa's full pipeline, every
    input peak is matched (filter low-intensity peaks first if wanted), and no
    intensity-weighted candidate score is computed. The output reports counts
    only, no coverage ratios.
-   **Output to file & JSON processing**: always write the output via `--output`
    and inspect it with `jq` (or Python if `jq` is unavailable).
-   **Citation & Terms**: when reporting MAGMa results, state that MAGMa 1.3 was
    used, cite Ridder et al., *Rapid Commun. Mass Spectrom.* 2012, 26, 2461-2471
    and Ridder et al., *Anal. Chem.* 2014, 86, 4767-4774, and note the MAGMa
    license terms when downloading via `--auto_setup yes` or on user request
    (https://github.com/NLeSC/MAGMa/blob/bfad0ccf165e4af0b9f69e4a0f9235c0b28576d3/LICENSE).

## Quick Start

```bash
cat > caffeine_ms2.json <<'EOF'
{"schema_version": "ms_peaks_v1", "ms_level": 2, "peaks": [
  {"mz": 83.0604, "intensity": 0.002302},
  {"mz": 110.0714, "intensity": 0.023686},
  {"mz": 138.0664, "intensity": 1.0},
  {"mz": 151.0984, "intensity": 0.006146},
  {"mz": 163.0617, "intensity": 0.004557},
  {"mz": 177.0162, "intensity": 0.008612},
  {"mz": 195.088, "intensity": 0.042052}
]}
EOF
uv run scripts/run_magma.py \
  --peaks_file caffeine_ms2.json \
  --smiles "Cn1cnc2c1c(=O)n(C)c(=O)n2C" \
  --monomer_precursor_mz 195.088 --precursor_tolerance_ppm 10 \
  --monomer_adduct "[M+H]+" \
  --fragment_tolerance_ppm 10 --fragment_tolerance_da 0.002 \
  --max_broken_bonds 3 --max_water_losses 1 \
  --binary_install_directory <tools_dir> --auto_setup no --timeout_s 120 \
  --output magma_caffeine.json
jq '{summary, precursor_match, adduct_note: .computation_metadata.adduct_note,
  explained: [.explained_peaks[] | {mz, annotation}], unexplained_peaks}' \
  magma_caffeine.json
```

The values are examples that fit the example spectrum (see Sources) only; see
Deriving Parameters for every flag.

## Input

-   **Spectrum**: one MS2 spectrum as an `ms_peaks_v1` JSON file:

    ```json
    {"schema_version": "ms_peaks_v1", "ms_level": 2,
     "peaks": [{"mz": 138.0664, "intensity": 1.0},
               {"mz": 195.088, "intensity": 0.042}]}
    ```

    Peak objects have exactly the keys `mz` and `intensity` (any other peak key
    is rejected with `INVALID_PEAKS_SCHEMA`); other top-level keys are ignored.
    Peaks must have finite `mz > 0`, `intensity >= 0` (at least one > 0) and
    strictly ascending m/z without duplicates. Intensities may be absolute or
    relative; they are copied to the output but do not affect the annotation.
-   **Other formats** (pasted peak lists, `.mgf` / `.msp` blocks, tables, peaks
    read from an image): convert them to this format yourself. Exact input: copy
    every peak's m/z and intensity exactly as measured (no added, rounded or
    dropped peaks). Merge or remove duplicate m/z values explicitly and say so.
-   **Measurement metadata**: take the precursor m/z, the adduct, the polarity
    and the MS level only from the user or the spectrum file (there is no
    `[M+H]+` or MS2 default). If one is missing, obtain it, or report that the
    annotation cannot be run.
-   **Precursor input**: Pass the singly charged monomer ion. For a monomer
    precursor this is the observed ion; for a multimer precursor (e.g.
    `[2M+Na]+`) use the adduct-mass skill's `monomer_adduct` and
    `monomer_precursor_mz`. Multiply charged precursors are rejected. The
    precursor m/z always comes from the measurement, never from the candidate.

## Deriving Parameters

Every flag is required; there are no built-in defaults. This section is the one
place that describes each flag: its meaning, its range and how to derive it. The
caller obtains the **measurement metadata** (precursor m/z as reported with `d`
decimals, adduct, polarity, MS level, instrument type, precursor and fragment
mass accuracy in ppm) and the **runtime environment** (install directory,
download and network permission, time budget), which this skill cannot know; the
caller takes them only from the user, the spectrum file or the environment. A
value chosen without the information it depends on is an assumption and is
reported as one. A single value is the recommended choice for the stated
purpose, not a default; deviate when the purpose differs.

-   **`--peaks_file`**: MS2 spectrum JSON (see Input).
-   **`--smiles`**: Candidate structure SMILES (see Core Rules).
-   **`--monomer_precursor_mz`**: m/z (> 0) of the singly charged monomer ion
    given by `--monomer_adduct` (see Precursor input). Derive: the adduct-mass
    output for the reported precursor m/z and adduct.
-   **`--monomer_adduct`**: Fiehn name or MAGMa `ionmasses` key; no other
    spelling is accepted. The output reports the Fiehn name. Derive: the
    adduct-mass output (`monomer_adduct`) for the reported adduct.
    -   `[M+H]+` or `+H`
    -   `[M+NH4]+` or `+NH4`
    -   `[M+Na]+` or `+Na`
    -   `[M+K]+` or `+K`
    -   `[M-H]-` or `-H` (write `--monomer_adduct=-H`, because a value starting
        with `-` is otherwise read as a flag)
    -   `[M+Cl]-` or `+Cl`
-   **`--precursor_tolerance_ppm`**: Tolerance in ppm (> 0) for matching the
    candidate's precursor ion m/z to `--monomer_precursor_mz`; ppm only and
    separate from the fragment tolerances. Derive: precursor accuracy +
    `10^-d / precursor m/z × 1e6`, as a reported m/z may be truncated; if the
    accuracy is unknown, assume the SIRIUS 6.2.2 instrument profile deviation (5
    ppm Orbitrap or FT-ICR, 10 ppm Q-TOF or unknown instrument).
-   **`--fragment_tolerance_ppm`**: Relative MS2 fragment tolerance in ppm (>
    0). Derive: the fragment accuracy; if unknown, assume as for the precursor.
-   **`--fragment_tolerance_da`**: Absolute MS2 fragment tolerance in Da (> 0).
    MAGMa uses the wider of the two fragment windows. Derive: a low-m/z floor of
    at least the ppm window at m/z 200 (`ppm × 2e-4` Da, the floor SIRIUS
    applies); wider windows give more chance matches.
-   **`--max_broken_bonds`**: Maximum number of bond cleavages (integer >= 1).
    Derive: more cleavages explain more peaks with less specific explanations;
    run time grows steeply with molecule size.
-   **`--max_water_losses`**: Maximum number of extra terminal OH / NH2 removals
    (H2O / NH3 losses) beyond `--max_broken_bonds` (integer >= 0), applied only
    to substructures already at the cleavage limit. Derive: as for
    `--max_broken_bonds`, more losses explain more peaks with less specific
    explanations; run time grows steeply with molecule size.
-   **`--output`**: Output JSON file path (not empty, not ending in a path
    separator, not an existing directory); its directory must already exist and
    be writable (checked before any download or MAGMa run).
-   **`--binary_install_directory`**: The directory that holds the MAGMa source
    as `magma/job/magma/pars.py` (the parent of the source directory); with
    `--auto_setup yes` a missing source is downloaded into it. It may be
    read-only when the source is already there. Derive: the directory of the
    caller's MAGMa installation, or where it may be installed.
-   **`--auto_setup`**: `yes` downloads MAGMa 1.3 (commit bfad0cc) from GitHub
    if missing (network access needed); `no` never downloads and exits `1` if
    the source is missing. Derive: `yes` only if downloading into
    `--binary_install_directory` is allowed.
-   **`--timeout_s`**: Wall-clock limit as an integer number of seconds (> 0, at
    most 2147483647) for fragment generation and peak matching (and the
    download). Derive: from the time budget; more for larger molecules and more
    broken bonds.

## Output

The stdout manifest is one single-line JSON object: `status`, `output_file`,
`summary`, `adduct_note` and `jq_hint` on success; on exit `1` `{"status":
"tool_failure", "skill": "magma", "output_file": null, "error": "<message>"}`
(the message is also printed to stderr).

The `--output` file (written atomically, only on success) contains:

-   **`status`**: always `"success"`; an empty `explained_peaks` means MAGMa
    explained no peak, not a failed run.
-   **`input_smiles`**, **`monomer_adduct`** (Fiehn name), **`ion_mode`**
    (`positive` / `negative`).
-   **`precursor_match`**: `monomer_precursor_mz`, `candidate_precursor_mz` and
    `mass_error_ppm` (input minus candidate, relative to the input).
-   **`summary`**: `total_peaks`, `num_explained_peaks`,
    `num_unexplained_peaks`, `total_fragments` (substructures MAGMa enumerated),
    `total_hits`.
-   **`explained_peaks`**: MAGMa's best hit per explained peak: `mz`,
    `annotation` (`"<formula> <magma_ion> (<smiles>)"`), `fragment_formula`,
    `fragment_smiles`, `hydrogen_shift`, `theoretical_mz`, `bond_break_score`
    (lower is more plausible), `num_bond_breaks`.
-   **`unexplained_peaks`**: observed peaks (`mz`, `intensity`) without a hit.
-   **`peak_annotations`**: every MAGMa hit: `matched_mz`, `matched_intensity`,
    `theoretical_mz`, `mass_error_da`, `mass_error_ppm` (both observed minus
    theoretical), `fragment_formula`, `fragment_smiles`,
    `neutral_fragment_mass`, `hydrogen_shift`, `magma_ion` (e.g. `[X+H]+`),
    `bond_break_score`, `num_bond_breaks`, `num_heavy_atoms`, `atom_bits`,
    `is_magma_best_hit`. `fragment_formula` is the substructure (atoms with
    their hydrogens in the candidate) before the hydrogen shift, not the ion
    formula; `hydrogen_shift` (MAGMa `deltaH`) includes the ionising proton.
-   **`computation_metadata`**: `magma_version`, `adduct_note` and
    `parameters_used` (the adduct as passed, tolerances, bond/water limits,
    timeout). `adduct_note` (also in the manifest) states, for `[M+Na]+`,
    `[M+K]+`, `[M+NH4]+` and `[M+Cl]-`, which peaks MAGMa can never explain;
    else `null`. Such unexplained peaks are no evidence against the candidate.

The best hit per peak follows MAGMa's rule: lower `bond_break_score`, then
smaller absolute `hydrogen_shift`. For equally scored hits the chosen
`fragment_smiles` can differ between spellings of the same candidate SMILES; the
formula and m/z do not. `fragment_smiles` are substructure strings cut out of
the candidate and mostly do not parse as standalone molecules. Use
`fragment_formula`, `theoretical_mz` and `hydrogen_shift` for further analysis.

## Errors

-   **`0`**: Success.
-   **`1`**: Tool failure; the manifest `error` says that the MAGMa source was
    not found or could not be imported, that MAGMa exceeded `--timeout_s`
    (increase `--timeout_s` or reduce `--max_broken_bonds`), that MAGMa rejected
    the molecule or failed (with MAGMa's error), or that the `--output` file
    could not be written.
-   **`2`**: Input or parameter rejected; stderr carries `ERROR_TYPE`,
    `WHAT_WAS_RECEIVED`, `WHY_REJECTED` and `HOW_TO_FIX` (follow it; do not
    retry blindly). Types: `INVALID_ARGUMENTS` (also an empty `--output`, one
    ending in a path separator, or an existing directory), `MISSING_PEAKS_FILE`,
    `INVALID_PEAKS_JSON`, `INVALID_PEAKS_SCHEMA`, `UNSUPPORTED_MS1_SPECTRUM`,
    `EMPTY_PEAKS_LIST`, `UNSORTED_PEAKS_INPUT`, `EMPTY_SMILES`,
    `INVALID_CANDIDATE_SMILES`, `UNSUPPORTED_ELEMENT_FOR_MAGMA`,
    `UNSUPPORTED_STRUCTURE_FOR_MAGMA`, `UNSUPPORTED_CHARGE_STATE`,
    `UNSUPPORTED_MAGMA_ADDUCT`, `INVALID_MONOMER_PRECURSOR_MZ`,
    `INVALID_PRECURSOR_TOLERANCE`, `INVALID_FRAGMENT_TOLERANCE`,
    `INVALID_MAX_BROKEN_BONDS`, `INVALID_MAX_WATER_LOSSES`, `INVALID_TIMEOUT`,
    `CANDIDATE_PRECURSOR_MISMATCH`, `UNWRITABLE_DIRECTORY`.

Decisions:

-   **Rejected values**: a rejected numeric value (m/z, tolerance, bond or
    water-loss count, timeout) the caller gave is reported as given, with the
    reason from `WHY_REJECTED`, and the run stops: never change the value, rerun
    with one of your own, or report annotations for it. A negative value such as
    `-1e5` or `-inf` is read as a flag (`INVALID_ARGUMENTS`); report it as
    invalid the same way and never change its sign.
-   **`UNSORTED_PEAKS_INPUT`**: sort the peaks and merge or remove duplicate m/z
    values (keep every other value unchanged), say so, and rerun.
-   **`UNSUPPORTED_STRUCTURE_FOR_MAGMA`** for a salt or other `.`-separated
    SMILES: annotate the parent fragment that forms the measured ion (e.g. the
    free base of a hydrochloride) and state that the results are for it, not for
    the salt.
-   **`UNSUPPORTED_MS1_SPECTRUM`**: MAGMa annotates MS2 fragments only. Report
    this and stop; never relabel the spectrum (`ms_level`) or copy its peaks
    into an MS2 file, and do not annotate it by hand instead.
-   **`CANDIDATE_PRECURSOR_MISMATCH`**: the candidate's precursor ion m/z lies
    outside `--precursor_tolerance_ppm` of `--monomer_precursor_mz`; nothing is
    fragmented. The candidate does not fit; check formula, adduct and precursor
    m/z (see the precursor allowance in Deriving Parameters). Never derive the
    precursor m/z from the candidate.
-   **`UNSUPPORTED_MAGMA_ADDUCT`** / **`UNSUPPORTED_CHARGE_STATE`**: for a
    multimer, pass the monomer ion and its m/z; for a supported ion written
    differently, use an accepted spelling; otherwise report that MAGMa cannot
    evaluate it. Never substitute another adduct or charge state.

## Sources

Example MS2 spectra (`caffeine_ms2.json` in Quick Start and the 2-peak excerpt
in Input): adapted from MassBank record `MSBNK-UFZ-UF408903` (*Caffeine;
LC-ESI-ITFT; MS2; CE: 35; R=15000; [M+H]+*; Schulze, T. & Krauss, M., Department
of Effect-Directed Analysis, Helmholtz Centre for Environmental Research - UFZ
GmbH, Leipzig, Germany; Copyright (C) 2017;
https://massbank.eu/MassBank/RecordDisplay?id=MSBNK-UFZ-UF408903; MassBank:
Neumann, S. et al., *Nucleic Acids Res.* **54**, D601–D606 (2026),
https://doi.org/10.1093/nar/gkaf1193), licensed under CC BY (record field
`LICENSE: CC BY`, unversioned; https://creativecommons.org/licenses/); m/z
values reformatted as `ms_peaks_v1` JSON with intensities divided by the
base-peak intensity (`664590.9` at m/z `138.0664`) and rounded to 6 decimal
places (3 decimal places for the 2-peak excerpt). MAGMa 1.3 (`bfad0cc`):
Apache-2.0
(https://github.com/NLeSC/MAGMa/blob/bfad0ccf165e4af0b9f69e4a0f9235c0b28576d3/LICENSE).
