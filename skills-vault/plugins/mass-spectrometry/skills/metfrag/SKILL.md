---
name: metfrag
description: >-
  Ranks candidate molecular structures for an MS2 fragment spectrum by MetFrag
  in-silico fragmentation, with candidates from PubChem or a given list of
  SMILES. Use when identifying the structure behind a tandem mass spectrum
  whose neutral precursor mass and singly charged adduct are known. Don't use
  for MS1 spectra, multiply charged precursor ions, or to determine the
  molecular formula or the adduct.
metadata:
  publisher: google
---

# MetFrag In-Silico Fragmentation

Thin wrapper around MetFragCommandLine 2.6.11: MetFrag fragments every candidate
by bond disconnection, matches the fragments to the MS2 peaks and ranks the
candidates by its `FragmenterScore`; the wrapper only retrieves candidates and
converts input and output. In `database-search` mode, candidate structures are
queried from live online NCBI PubChem / Entrez web services (sending the
molecular formula or neutral-mass window, rather than using a local database
copy); `score-smiles` runs completely offline on caller-supplied SMILES.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).
2.  **Java**: Java 21+ with `java` on PATH (otherwise exit 2,
    `MISSING_JAVA_RUNTIME`).
3.  **MetFrag JAR**: `MetFragCommandLine-2.6.11.jar` in
    `--binary_install_directory` (or in its `metfrag_cache/` subdirectory). With
    `--auto_setup yes` it is downloaded there from the official GitHub release
    if missing.

## Core Rules

-   **Fixed MetFrag settings**: candidates are ranked by `FragmenterScore` only,
    and candidates with the same InChIKey first block (e.g. stereoisomers)
    collapse to one. All fixed settings are listed in
    `computation_metadata.fixed_tool_settings.metfrag_parameters_passed`.
-   **No silent fallbacks**: Java exceptions or candidates discarded due to
    errors fail the run if nothing was stored; otherwise they give a stderr
    warning and the affected candidates are missing from the ranking. Mention
    such warnings.
-   **Rate limits**: run database searches one at a time; the script throttles
    PubChem (4 req/s) and Entrez (2.5 req/s) requests per host via a shared file
    lock.
-   **Output to file & JSON processing**: always write the output via `--output`
    and inspect it with `jq` (or a short script if `jq` is unavailable). With
    thousands of candidates the file is tens of MB (~5 kB per candidate), so
    select slices (e.g. `.candidates[:10]`) instead of printing it whole.
-   **Citation & Terms**: when reporting results, state that MetFrag 2.6.11 was
    used (LGPL-2.1, https://github.com/ipb-halle/MetFragRelaunched) and cite
    Ruttkies et al., *J. Cheminform.* 2016, 8, 3
    (https://doi.org/10.1186/s13321-016-0115-9); when `database-search` queries
    PubChem / Entrez, note that candidate structures were retrieved from live
    NCBI services and that users are responsible for complying with applicable
    service terms, rate limits, and data licenses
    (https://www.ncbi.nlm.nih.gov/home/about/policies/,
    https://pubchem.ncbi.nlm.nih.gov/docs/programmatic-access).

## Quick Start

```bash
cat > caffeine_ms2.json <<'EOF'
{"schema_version": "ms_peaks_v1", "ms_level": 2, "peaks": [
  {"mz": 83.0604, "intensity": 0.0023024690828598467},
  {"mz": 110.0714, "intensity": 0.023686150382137342},
  {"mz": 138.0664, "intensity": 1.0},
  {"mz": 151.0984, "intensity": 0.006146187075387279},
  {"mz": 163.0617, "intensity": 0.004557239649233836},
  {"mz": 177.0162, "intensity": 0.008612064956050406},
  {"mz": 195.088, "intensity": 0.04205248672529221}
]}
EOF
uv run scripts/metfrag_search.py score-smiles \
  --peaks_file caffeine_ms2.json \
  --neutral_precursor_mass 194.08037556 --monomer_adduct "[M+H]+" \
  --fragment_tolerance_ppm 5 --fragment_tolerance_da 0.001 \
  --maximum_tree_depth 2 \
  --candidates_smiles "Cn1cnc2c1c(=O)n(C)c(=O)n2C,CSc1ncnc2[nH]cnc12,CCO" \
  --binary_install_directory <tools_dir> --auto_setup no --timeout_s 600 \
  --output metfrag_caffeine.json
jq '{status, top: .candidates[:5] | map({identifier, smiles, formula, score,
  fragmenter_score, num_explained_peaks})}' metfrag_caffeine.json
```

A database search uses `database-search` instead of `score-smiles` and
`--candidates_smiles`, with the flags listed in Deriving Parameters. The values
above are examples that fit the example spectrum (see Sources) only; see
Deriving Parameters.

## Input

-   **Spectrum** (`--peaks_file`): one MS2 spectrum as an `ms_peaks_v1` JSON
    file `{"schema_version": "ms_peaks_v1", "ms_level": 2, "peaks": [{"mz": ...,
    "intensity": ...}, ...]}` with finite `mz > 0`, `intensity >= 0` (at least
    one > 0), sorted by strictly ascending m/z without duplicates. Any intensity
    scale works. Each peak object has exactly the keys `mz` and `intensity`
    (other peak keys exit 2 `INVALID_PEAKS_SCHEMA`); other top-level keys are
    ignored.
-   **Other formats** (pasted peak text, `.mgf` / `.msp` files, tables, peaks
    read from an image): write the peaks into that format first.
-   **Exact input**: copy every peak exactly as measured (no added, rounded or
    dropped peaks); take the precursor m/z, adduct and MS level only from the
    user or the spectrum file. Merge duplicate m/z values with a spectrum
    preprocessing tool.
-   **Missing metadata**: if the MS level, the precursor (m/z or neutral mass),
    the adduct or the polarity is missing or ambiguous, obtain it from the user
    or the spectrum file, or report what is missing, before running.
-   **Precursor input**: Pass the singly charged monomer ion. For a monomer
    precursor this is the observed ion; for a multimer precursor (e.g.
    `[2M+Na]+`) use the adduct-mass skill's `monomer_adduct` and `neutral_mass`.
    Multiply charged precursors are rejected. `--neutral_precursor_mass` is the
    adduct-mass `neutral_mass` (the neutral monoisotopic mass of one molecule
    M), not an m/z.
-   **Peaks MetFrag uses**: MetFrag derives the precursor ion m/z from
    `--neutral_precursor_mass` and the adduct and ignores every peak at or above
    that m/z minus 5 Da (`num_peaks_used_by_metfrag`). A wrong neutral mass
    therefore changes the score. For a multimer precursor, peaks between the
    monomer and the multimer ion m/z are ignored as well.

## Deriving Parameters

The caller obtains the **measurement metadata** (precursor m/z as reported with
`d` decimals, adduct, polarity, MS level, instrument type, precursor and
fragment mass accuracy in ppm) and the **runtime environment** (install
directory, download and network permission, time budget), which this skill
cannot know; the caller takes them only from the user, the spectrum file or the
environment. Each flag is described once below, with its meaning, valid range
and a **Derive:** rule. A value chosen without the information it depends on is
an assumption and is reported as one. A single value is the recommended choice
for the stated purpose, not a default; deviate when the purpose differs. Keep
values consistent across related runs.

All parameters are explicit; there are no built-in defaults. Conditional flags
apply only in the stated context and are rejected otherwise. Choose exactly one
subcommand: `database-search` (candidates from PubChem) or `score-smiles`
(explicit candidates, offline).

### Flags of both subcommands

-   **`--peaks_file`** (required): MS2 spectrum file (see Input).
-   **`--neutral_precursor_mass`** (required): MetFrag `NeutralPrecursorMass`,
    the neutral monoisotopic mass of M in Da (> 0). Derive: the adduct-mass
    `neutral_mass` for the reported precursor.
-   **`--monomer_adduct`** (required): singly charged monomer adduct, as its
    Fiehn name or MetFrag's own spelling; no other spelling is accepted. The
    output reports the Fiehn name. Derive: the adduct-mass `monomer_adduct` for
    the reported precursor.
    -   `[M+H]+`, `[M+NH4]+`, `[M+Na]+`, `[M+K]+`, `[M+CH3OH+H]+`, `[M+ACN+H]+`,
        `[M+ACN+Na]+`, `[M+2ACN+H]+`, `[M-H]-`, `[M+Cl]-` (same spelling in
        both)
    -   `[M+FA-H]-` or `[M+HCOO]-`
    -   `[M+Hac-H]-` or `[M+CH3COO]-`
    -   `[M+Na-2H]-` or `[M-2H+Na]-`
    -   `[M+K-2H]-` or `[M-2H+K]-`
    -   `[M]+` and `[M]-` for intrinsically charged molecules (MetFrag's `[M]`
        carries no polarity and is not accepted)
-   **`--fragment_tolerance_ppm`** (required): MetFrag
    `FragmentPeakMatchRelativeMassDeviation` in ppm (>= 0). Derive: the fragment
    mass accuracy; if unknown, assume the precursor accuracy.
-   **`--fragment_tolerance_da`** (required): MetFrag
    `FragmentPeakMatchAbsoluteMassDeviation` in Da (>= 0). The match window is
    the sum `fragment_tolerance_da + m/z * fragment_tolerance_ppm * 1e-6`, so
    one of the two may be 0, but not both. Derive: a low-m/z floor (MetFragCL's
    documented example: 5 ppm with 0.001 Da). The two add up; too wide a window
    flattens the ranking.
-   **`--maximum_tree_depth`** (required): MetFrag `MaximumTreeDepth`, the
    maximum number of successive bond disconnections (>= 1). Derive: MetFragCL's
    documented example uses 2; run time grows steeply with depth (depth 3 can
    exceed 300 s for tens of candidates), so use 2 for searches with hundreds or
    thousands of candidates.
-   **`--binary_install_directory`** (required): the directory with the JAR or
    with its `metfrag_cache/` subdirectory (see Prerequisites). It may be
    read-only when the JAR is present; MetFrag runs in the system temp
    directory. Derive: the directory that holds the caller's MetFrag
    installation as the JAR or `metfrag_cache/<JAR>`, or where it may be
    installed.
-   **`--auto_setup`** (required): `yes` downloads a missing JAR (network access
    needed); `no` never downloads and exits 1 if the JAR is missing. Derive:
    `yes` only if downloading into `--binary_install_directory` is allowed.
-   **`--timeout_s`** (required): limit in seconds (> 0) for the MetFrag run
    only; PubChem retrieval and a first download come on top. Derive: from the
    time budget; run time grows with candidates, molecule size and depth. At
    depth 2, scoring took 25–45 ms per candidate for a ~400 Da molecule (5000
    candidates: 2–4 min; 15000 candidates: 6–11 min); allow about 1.5x that,
    e.g. 1000 s for 15000 candidates, and more for larger molecules.
-   **`--output`** (required): output JSON file path; an empty value, one ending
    in a path separator or an existing directory exits 2 `INVALID_ARGUMENTS`.
    Its directory must already exist and be writable (checked before any
    download, database request or MetFrag run; else exit 2
    `UNWRITABLE_DIRECTORY`).

### Flags of `database-search`

-   **`--database`** (required): `PubChem`, the only supported database (very
    large, many isomers). It needs network access to `pubchem.ncbi.nlm.nih.gov`,
    plus `eutils.ncbi.nlm.nih.gov` with `--elements`; without it, score known
    candidates with `score-smiles`.
-   **`--formula`** / **`--elements`** (exactly one required): `--formula` is a
    known neutral formula (normalized to Hill order, e.g. `H10C8O2N4` →
    `C8H10N4O2`); only candidates with exactly this formula are scored, with no
    mass window. `--elements` is an element alphabet such as `CHNOPS` for an
    unknown formula; only candidates whose elements are a subset are scored.
    Hydrogen is filtered like every other element, so include `H`. Both accept
    only elements of MetFrag's element table. Derive: `--formula` only for a
    known or accepted formula; otherwise an alphabet including `H` from what is
    known about the compound (a missing element excludes the true structure,
    extra elements add candidates).
-   **`--database_mass_tolerance_ppm`** (conditional: only with `--elements`,
    where it is required): neutral-mass search window in ppm (finite, > 0)
    around `--neutral_precursor_mass`; the window
    `--neutral_precursor_mass * ppm * 1e-6` in Da must also be finite (else exit
    2 `INVALID_DATABASE_MASS_TOLERANCE`). Derive: (precursor accuracy in ppm ×
    precursor m/z + `10^-d` × 1e6) / (n × M) with M = `--neutral_precursor_mass`
    and n the number of molecules in the precursor ion, as the window is applied
    to M, while the accuracy refers to the measured m/z, which may also be
    truncated to d decimals; if the accuracy is unknown, assume the SIRIUS 6.2.2
    instrument profile deviation (5 ppm Orbitrap or FT-ICR, 10 ppm Q-TOF or
    unknown instrument).
-   **`--max_candidates`** (required): candidate cap (> 0): the first N
    candidates in the retrieval order, before scoring. Derive: see the limits
    rule below.
-   **`--pubchem_max_cids`** (required): maximum number of PubChem identifiers
    (> 0) taken from the identifier search. Derive: see the limits rule below.
-   **`--pubchem_retrieval_timeout_s`** (required): time budget in seconds (> 0)
    for the PubChem property lookups (batches of 200 identifiers; a batch that
    has started is finished, so the budget can be exceeded by one request).
    Derive: see the limits rule below.
-   **Limits rule** (`--max_candidates`, `--pubchem_max_cids`,
    `--pubchem_retrieval_timeout_s`): higher limits make it more likely that the
    true structure is scored, at the cost of run time; check `status` for
    `incomplete_retrieval`. With `--formula`, set `--max_candidates` and
    `--pubchem_max_cids` to the same value (identifiers beyond
    `--max_candidates` are looked up but never scored). For a PubChem formula
    search of an unknown, use 15000 for both, with
    `--pubchem_retrieval_timeout_s 600`: PubChem formula listings of drug-like
    molecules commonly hold 5000–15000 isomers, and the true structure is often
    far down the listing, so 15000 covers the complete listing in most cases
    (the lookup takes a few minutes; 600 s leaves room for a slow PubChem). Use
    a smaller cap only when the time budget is short, and report the cap.

### Flag of `score-smiles`

-   **`--candidates_smiles`** (required): comma-separated SMILES, each one
    connected, unlabelled molecule with net charge 0 (charge +1 / -1 only with
    `[M]+` / `[M]-`). Candidates are named `cand_<n>` in input order.

## Candidate Retrieval

-   **PubChem**: with `--formula`, all records with exactly that formula; with
    `--elements`, records in the neutral-mass window
    `neutral_precursor_mass * (1 ± ppm * 1e-6)` whose elements fit the alphabet.
    Records without a structure, with a charged formula or with an isotope label
    are skipped and counted. The rest is sorted by mass deviation, then by the
    order of the identifier search (with `--formula`, PubChem ranks
    well-annotated records such as approved drugs and named natural products
    first; with `--elements`, the newest records come first, so a search cut by
    `--pubchem_max_cids` loses the long-known compounds), and the first
    `--max_candidates` are scored. Isomers of one formula share a mass, so with
    `--formula` the search order alone decides which are scored: records of
    screening libraries and vendor catalogues often come after several thousand
    isomers, so a small cap can exclude the true structure. Charged compounds
    (e.g. quaternary ammonium) cannot be found this way; score them with
    `score-smiles`.
-   **Incomplete PubChem retrieval**: if more identifiers exist than
    `--pubchem_max_cids`, more candidates conform than `--max_candidates`
    (`cap_reached`), the retrieval time runs out, or a lookup batch fails (it is
    skipped; if every batch fails, the run is a `tool_failure`), the collected
    candidates are scored and `status` is `incomplete_retrieval`. Report this
    instead of presenting the ranking as complete. If the limits were below the
    values in Deriving Parameters and the time budget allows, rerun once with
    those values; otherwise ask before raising limits.
-   **No mass window** applies in `score-smiles` and `--formula` mode: check
    each candidate's `mass_deviation_ppm_from_neutral_mass` and present as the
    result only a candidate whose mass fits the precursor.

## Output

The stdout manifest is one single-line JSON object holding `status`,
`output_file`, `search_mode`, `source_db`, `num_candidates`, `top_candidate` and
`jq_hint`; on exit 1 it is `{"status": "tool_failure", "skill": "metfrag",
"output_file": null, "error": "<message>"}` (the message is also printed to
stderr).

The `--output` file (written atomically) contains:

-   **`status`**: `success` (at least one scored candidate), `no_candidates` (a
    valid result) or `incomplete_retrieval` (`database-search` only, see
    Candidate Retrieval).
-   **`search_mode`** (`formula_database`, `mass_window_database`,
    `score_smiles`), **`source_db`** (`PubChem`, `CandidatesSMILES`),
    **`monomer_adduct`** (Fiehn name), **`neutral_mass`** (the
    `--neutral_precursor_mass` value), **`formula`**, **`num_candidates`**.
-   **`candidates`**, in MetFrag order (`score`, then `fragmenter_score`
    descending): `identifier` (PubChem CID or `cand_<n>`), `name` (PubChem:
    `<Title> (<IUPAC name>)`, the common name first), `smiles`, `inchi_key`,
    `formula`, `monoisotopic_mass`, `mass_deviation_ppm_from_neutral_mass`,
    `score` (normalized per run, best = 1.0), `fragmenter_score` (raw; compare
    this one across runs), `num_explained_peaks`, `num_peaks_used_by_metfrag`,
    `explained_peaks`, `source_db`.
-   **`explained_peaks`** (per candidate, and at top level for rank 1): `mz` and
    `intensity` (exact input peak values), `annotation` (MetFrag's fragment
    formula, e.g. `[C6H7N3O]+H+`), `mz_printed_by_metfrag`,
    `fragmenter_score_value`.
-   **`pubchem_retrieval`** (`database-search` only): identifier search details,
    skip counts per reason, `candidates_kept`, `cap_reached`,
    `retrieval_incomplete_reason`.
-   **`metfrag_process_summary`**: MetFrag's candidate counts and Java exception
    lines.
-   **`candidate_smiles_rows`** (`score-smiles` only): the candidate rows given
    to MetFrag.
-   **`computation_metadata`**: `parameters_used` (flags plus normalized values
    and MetFrag adduct code) and `fixed_tool_settings` (versions, JAR,
    `metfrag_parameters_passed`: the exact MetFrag parameters).

## Errors

-   **Exit `0`**: MetFrag ran; see `status`.
-   **Exit `1`**: tool failure (`tool_failure` manifest): JAR missing or
    download failed, MetFrag failed, timed out or gave inconsistent output,
    PubChem failed (or returned an unexpected payload) before any candidate was
    collected, or the `--output` file could not be written. Report it; retry or
    switch `--auto_setup` only with the caller's consent.
-   **Exit `2`**: input rejected; stderr carries `ERROR_TYPE`,
    `WHAT_WAS_RECEIVED`, `WHY_REJECTED` and `HOW_TO_FIX`, which say what to fix.
    A rejected numeric value the caller gave (e.g.
    `INVALID_DATABASE_MASS_TOLERANCE` for a 0 ppm window or a window that is not
    finite in Da, `INVALID_FRAGMENT_TOLERANCE` for 0 ppm and 0 Da) is reported
    as given, with the valid range, and the run stops: rerun only with a valid
    value from the task, never change its sign or magnitude, and report no
    scores for it. A negative value such as `-1e5` or `-inf` is read as a flag
    (`INVALID_ARGUMENTS`): report it as invalid. Resolve an exit `2` only by
    fixing the input as `HOW_TO_FIX` says, not by running MetFrag, Java or the
    JAR directly, inspecting the JAR or writing your own scoring code. Rules not
    to infer otherwise:
    -   `INVALID_ARGUMENTS`: also an empty `--output`, one ending in a path
        separator or naming an existing directory.
    -   `FLAG_NOT_APPLICABLE`: the flag has no meaning in this mode (e.g.
        `--database_mass_tolerance_ppm` is the mass window of an `--elements`
        search; a known `--formula` already fixes the mass). Explain this, and
        if you rerun without the flag, say so in the answer.
    -   `UNSUPPORTED_METFRAG_ADDUCT`: adduct matching is strict. Get the
        canonical Fiehn name with the adduct-mass skill
        (`adduct_mass.py neutral-mass` reports `canonical_adduct`; for a
        multimer use its `monomer_adduct` and the `neutral_mass` of one M) and
        pass that if it is listed; never substitute a different adduct. If it is
        not listed, report that MetFrag cannot model it.
    -   `UNSUPPORTED_CHARGE_STATE`: report that multiply charged precursors
        cannot be evaluated; keep the given charge state (no singly charged
        substitute).
    -   `UNSUPPORTED_CANDIDATE_STRUCTURE` for an isotope label: report it and
        keep the structure as given (no unlabelled substitute). For a
        permanently charged candidate with a protonated or deprotonated
        precursor: explain that it fits only `[M]+` / `[M]-`, and report no
        score for it.
    -   `UNSUPPORTED_MS1_SPECTRUM`: report that MetFrag needs an MS2 spectrum;
        keep the MS level as given.
    -   `UNSORTED_PEAKS_INPUT`: sort the peaks and merge duplicate m/z values
        with a spectrum preprocessing tool; every other peak stays as measured.

## Sources

Example MS2 spectrum (`caffeine_ms2.json`): adapted from MassBank record
`MSBNK-UFZ-UF408903` (*Caffeine; LC-ESI-ITFT; MS2; CE: 35; R=15000; [M+H]+*;
Schulze, T. & Krauss, M., Department of Effect-Directed Analysis, Helmholtz
Centre for Environmental Research - UFZ GmbH, Leipzig, Germany; Copyright (C)
2017; https://massbank.eu/MassBank/RecordDisplay?id=MSBNK-UFZ-UF408903;
MassBank: Neumann, S. et al., *Nucleic Acids Res.* **54**, D601–D606 (2026),
https://doi.org/10.1093/nar/gkaf1193), licensed under CC BY (record field
`LICENSE: CC BY`, unversioned; https://creativecommons.org/licenses/); all 7 m/z
values reformatted as `ms_peaks_v1` JSON with intensities divided by the
base-peak intensity (`664590.9` at m/z `138.0664`).
