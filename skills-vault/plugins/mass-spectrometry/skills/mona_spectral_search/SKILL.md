---
name: mona-spectral-search
description: >-
  Searches the MassBank of North America (MoNA) library for reference MS2
  spectra (experimental, plus flagged in-silico ones) that match a measured MS2
  fragment spectrum and ranks
  them by cosine similarity. Use when identifying a compound from its MS2
  spectrum and observed precursor m/z, as the first identification step after
  spectrum preprocessing and before formula prediction or in-silico
  fragmentation. Don't use for MS1 spectra, in-silico fragmentation, formula
  or structure prediction, or other spectral libraries.
metadata:
  publisher: google
---

# MoNA Spectral Search

Queries UC Davis's live online MoNA REST API
(`https://mona.fiehnlab.ucdavis.edu`, not a local database copy) with the
precursor m/z window and optional adduct/polarity filters (fragment peaks are
not uploaded), downloads matching MoNA library spectra, and scores them locally
against the query MS2 spectrum with exact bipartite cosine similarity (`matchms`
`CosineHungarian`).

> [!IMPORTANT] A MoNA search can take several minutes (crowded same-mass
> windows, the fallback retrieval, a slow MoNA server). Let it finish and read
> its output before reporting a structure, also when the command moves to the
> background; other analysis can run meanwhile. A search that is stopped early
> or rerun with a smaller `--max_library_spectra` gives an incomplete result.

**When to ask the user:**

-   If the directory for `--output` does not exist, ask the user where to write
    the results. The script does not create it and stops with
    `UNWRITABLE_DIRECTORY`.
-   If `library_retrieval.library_spectra_truncated` is `true`, the hits are not
    final. If the user set the cap, ask before raising it; otherwise rerun once
    with a higher `--max_library_spectra` (see Check Truncation) and say so.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Search first; no built-in confidence threshold**: Run the library search
    right after spectrum preprocessing; no formula is needed. The skill applies
    only the caller's `--min_cosine` and `--min_matched_peaks`. Whether a hit
    identifies the compound is the caller's judgement from `cosine_score`,
    `matched_peaks` and whether the hit's adduct and `library_precursor_mz`
    match the query; report these values with the structure. Do not run formula,
    fragmentation or neutral-loss analysis unless further confirmation is
    requested.
-   **In-silico hits are not experimental references**: MoNA also holds
    predicted spectra (e.g. LipidBlast). A hit with `in_silico: true` supports
    at most a compound class or sum composition; report it as a predicted
    spectrum match, never as a library confirmation.
-   **State the parameters**: Report every flag value used or intended, also
    when a run is rejected; derive tolerances from the instrument as in Deriving
    Parameters (e.g. from 5 ppm accuracy for an Orbitrap) and mark each value
    chosen without the information it depends on as an assumption.
-   **Retrieval**: Records come in MoNA server order, not similarity order;
    records dropped by the window, polarity or MS level checks do not count
    towards `--max_library_spectra`.
-   **Fallback**: Runs only with `yes` and when the restricted retrieval reports
    no hit. Fallback hits (`retrieval: precursor_window_only`) may have another
    adduct, and with `--ion_mode any` another polarity; check `hits[].adduct`
    and `hits[].ion_mode` and report it.
-   **Library Precursor Precision**: Some MoNA records store a rounded precursor
    m/z; with a narrow window they are not retrieved. If an expected reference
    is missing, consider a wider `--precursor_tolerance_ppm` and report the
    change.
-   **Check Truncation**: If `library_retrieval.library_spectra_truncated` is
    `true` (more records follow the cap, a later page failed, or a record was
    returned twice), the true match may be missing even if the top hit scores
    high.
    -   If a retrieval's `partial_timeout` is `true`, MoNA was the cause: retry
        later and say the match may be incomplete.
    -   Otherwise rerun once with `--max_library_spectra` about 2–3× the number
        of spectra retrieved (up to about 3000) and report both runs.
    -   Do not narrow `--precursor_tolerance_ppm` to fix truncation.
    -   If it is still `true`, say that the library match may be incomplete.
-   **Fail Loudly**: A MoNA request failing on the first page of any query
    before the cap is reached, a failed fallback, or a `matchms` error exits `1`
    with no output file. Retry later; do not retry in a loop.
-   **Sequential Runs, Wait for the Result**: Requests are throttled to 1 per
    second per process. Run searches one at a time and let each finish (also
    when it runs in the background); report from its output.
-   **Output**: Always write via `--output` and inspect the file with `jq` (or
    Python if `jq` is unavailable); do not print whole id lists.
-   **Attribution & Terms**: Cite MoNA (https://mona.fiehnlab.ucdavis.edu/) and
    the `source_url` of each reported hit, and include one note for the user
    that users are responsible for complying with external service terms and
    rate limits and with the per-record licenses that apply to retrieved MoNA
    spectra (https://mona.fiehnlab.ucdavis.edu/documentation/license).

## Quick Start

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
uv run scripts/mona_search.py \
  --peaks_file caffeine_ms2.json \
  --precursor_mz 195.0877 --adduct "[M+H]+" --ion_mode positive \
  --fallback_without_precursor_type no \
  --precursor_tolerance_ppm 10 --fragment_tolerance_da 0.01 \
  --min_cosine 0.7 --min_matched_peaks 3 \
  --intensity_power 1 --mz_power 0 \
  --max_results 20 --max_library_spectra 1500 --timeout_s 120 \
  --output mona_results.json
```

Then run the `jq_hint` printed in the stdout manifest. The flag values are
examples for this spectrum (see Sources); see Deriving Parameters.

## Input

-   `--peaks_file` is an `ms_peaks_v1` JSON object:
    `"schema_version": "ms_peaks_v1"`, the integer `"ms_level": 2`, and
    `"peaks": [{"mz": ..., "intensity": ...}, ...]` with finite values,
    `mz > 0`, `intensity >= 0` (at least one `> 0`), sorted by strictly
    ascending m/z without duplicate m/z. Intensities may be absolute or
    relative. Each peak object has exactly the keys `mz` and `intensity` (any
    other peak key gives `INVALID_PEAKS_SCHEMA`); other top-level keys are
    ignored.
-   **Exact input**: Convert other inputs (pasted peak text, `.mgf` / `.msp`
    blocks, tables, peak lists read from images) into this format by copying
    every peak exactly as measured (no added, rounded or dropped peaks), sorting
    by m/z, and merging or asking about duplicate m/z.

## Deriving Parameters

Every flag below is required; there are no defaults. The caller obtains the
**measurement metadata** (precursor m/z as reported with `d` decimals, adduct,
polarity, MS level, instrument type, precursor and fragment mass accuracy in
ppm) and the **runtime environment** (network permission, time budget), which
this skill cannot know; the caller takes them only from the user, the spectrum
file or the environment. The caller chooses each flag with its "Derive:" rule; a
value chosen without the information it depends on is an assumption and is
reported as one. A single value is the recommended choice for the stated
purpose, not a default; deviate when the purpose differs.

-   **`--peaks_file`**: Query `ms_peaks_v1` file (see Input), scored as given.
    Derive: if the MS level is unknown, ask; a spectrum is not relabelled as
    MS2. A residual precursor peak is often the most intense peak and raises the
    cosine when the library spectrum also has it; remove it (or apply other
    filtering) before the search if wanted.
-   **`--precursor_mz`**: Observed m/z of the fragmented ion (`> 0`). Derive:
    the observed m/z as measured, also for multimer ions such as [2M+Na]+ (never
    converted to a monomer value); if it is missing, ask.
-   **`--adduct`**: Adduct of the measured ion as the Fiehn canonical name or a
    listed MoNA spelling (see Adduct Notation), or `none`. Derive: the reported
    adduct; `none` only if it is still unknown. Keep the stated adduct; never
    substitute another one to get a match.
-   **`--ion_mode`**: `positive`, `negative` or `any`. `positive` / `negative`
    keep only MoNA records of that polarity in every retrieval and must agree
    with the charge sign of `--adduct`; `any` applies no filter. Derive: the
    reported polarity; `any` only if it is still unknown.
-   **`--fallback_without_precursor_type`** (required with an `--adduct` other
    than `none`; rejected with `none`): `yes` retrieves the same window again
    without the adduct restriction when the restricted retrieval reports no hit;
    `no` never does. Derive: `yes` unless the search must stay restricted to the
    stated adduct.
-   **`--precursor_tolerance_ppm`**: Window half-width in ppm (`> 0` and
    `< 1e6`). Derive: precursor accuracy + `10^-d / precursor m/z × 1e6`, as a
    reported m/z may be truncated; if the accuracy is unknown, assume the SIRIUS
    6.2.2 instrument profile deviation (5 ppm Orbitrap or FT-ICR, 10 ppm Q-TOF
    or unknown instrument). Avoid tens to hundreds of ppm.
-   **`--fragment_tolerance_da`**: Fragment m/z tolerance in Da (`> 0`). Derive:
    at least the fragment accuracy in Da at the largest fragment m/z; library
    spectra come from many instruments, so wider windows find more references
    and more chance matches.
-   **`--min_cosine`**: Minimum cosine in `(0, 1]` for a hit. Derive: 0.7 is the
    default GNPS library-search threshold (GNPS Documentation,
    https://ccms-ucsd.github.io/GNPSDocumentation/librarysearch/, MIT License);
    lower values raise recall and false hits.
-   **`--min_matched_peaks`**: Minimum matched fragment peaks for a hit
    (`>= 1`). Derive: small molecules match few peaks.
-   **`--intensity_power`** / **`--mz_power`**: `CosineHungarian` exponents
    (`>= 0`). Derive: always 1 and 0 (plain cosine); both flags are required.
-   **`--max_results`**: Number of top hits returned (`>= 1`). Derive: enough
    hits to compare the top candidates.
-   **`--max_library_spectra`**: Cap on library spectra kept per retrieval
    (`>= 1`), counted after the window, ion mode and MS level checks. Derive: at
    least 1500, so that crowded same-mass windows (more than 1000 spectra) are
    read completely (check `library_spectra_truncated`).
-   **`--timeout_s`**: Per-request HTTP timeout in seconds (`> 0`). Derive: MoNA
    can be slow; the whole search can take several minutes; wait for it (see the
    note at the top).
-   **`--output`**: Output JSON file path; its directory must already exist and
    be writable (it is not created).

## Adduct Notation

Pass one of these Fiehn canonical names (or `none`):

-   Positive: `[M+3H]3+`, `[M+2H+Na]3+`, `[M+H+2Na]3+`, `[M+3Na]3+`, `[M+2H]2+`,
    `[M+H+NH4]2+`, `[M+H+Na]2+`, `[M+H+K]2+`, `[M+ACN+2H]2+`, `[M+2Na]2+`,
    `[M+2ACN+2H]2+`, `[M+3ACN+2H]2+`, `[M+H]+`, `[M+NH4]+`, `[M+Na]+`,
    `[M+CH3OH+H]+`, `[M+K]+`, `[M+ACN+H]+`, `[M+2Na-H]+`, `[M+IsoProp+H]+`,
    `[M+ACN+Na]+`, `[M+2K-H]+`, `[M+DMSO+H]+`, `[M+2ACN+H]+`, `[2M+H]+`,
    `[2M+NH4]+`, `[2M+Na]+`, `[2M+K]+`, `[2M+ACN+H]+`, `[2M+ACN+Na]+`,
    `[M+H-H2O]+`, `[M+H-2H2O]+`, `[M]+`.
-   Negative: `[M-3H]3-`, `[M-2H]2-`, `[M-H2O-H]-`, `[M-H]-`, `[M+Na-2H]-`,
    `[M+Cl]-`, `[M+K-2H]-`, `[M+FA-H]-`, `[M+Hac-H]-`, `[M+Br]-`, `[M+TFA-H]-`,
    `[2M-H]-`, `[2M+FA-H]-`, `[2M+Hac-H]-`, `[3M-H]-`, `[M]-`.

This is the complete list of accepted canonical names. Some MoNA spellings are
also accepted: unbracketed forms where MoNA uses them (e.g. `M+H`, `M-H`,
`2M+Na`) and MassBank forms such as `[M+HCOO]-`, `[M+CH3COO]-`, `[M-H2O+H]+`,
`[M+FA]-`. The retrieval queries every MoNA spelling of the adduct and the
output reports the canonical name. Any other string exits with
`UNSUPPORTED_ADDUCT`; use `--adduct none` for adducts not listed. Records stored
under spellings the script does not accept are found only by the fallback.

## Output

Inspect the `--output` file with `jq` (the stdout manifest prints a `jq_hint`
and the `top_hit`). Key fields:

-   `status` (`success` or `no_matches`), `num_hits`, `ion_mode_counts` (hits
    per `hits[].ion_mode`; `unknown` for `null`), `query_adduct`.
-   `hits[]`, ranked by `cosine_score` then `matched_peaks`: `compound_name`,
    `smiles`, `inchi_key`, `formula`, `adduct` (MoNA `precursor type`,
    verbatim), `ion_mode` (`positive` / `negative` / `null`),
    `library_precursor_mz`, `in_silico` (`true` for a predicted spectrum),
    `cosine_score`, `matched_peaks`, `source_url`, `retrieval`
    (`precursor_type_filtered` or `precursor_window_only`).
-   `library_retrieval`: `library_spectra_retrieved`,
    `library_spectra_truncated`, `fallback_without_precursor_type` (`true` only
    if the fallback ran), `fallback_reason`, `fallback_skipped_reason`,
    `retrieved_at_utc` (stands in for the unversioned MoNA), and `retrievals[]`
    (per retrieval: `queries`, `partial_timeout`, counts and dropped / skipped
    id lists).
-   `computation_metadata`: `parameters_used` (flags as given) and
    `fixed_tool_settings` (pinned / installed `matchms`, `polite-http`
    versions).

## Errors

Exit codes: `0` ran to completion (`success` or `no_matches`); `1` MoNA HTTP /
API or unexpected `matchms` failure, or failure to write `--output` after the
search (one-line `{"status": "tool_failure", "skill": "mona-spectral-search",
"output_file": null, "error": ...}` on stdout, no output file and no partial
file); `2` rejected input. Every exit-`2` error prints `ERROR_TYPE`,
`WHAT_WAS_RECEIVED`, `WHY_REJECTED` and `HOW_TO_FIX` to stderr. Fix the cause
once; do not retry blindly or change values the caller gave. `INVALID_ARGUMENTS`
means a missing, unknown or invalid-choice flag (including a missing
`--fallback_without_precursor_type` with an adduct), or an `--output` that is
empty, ends with a path separator or is an existing directory (checked before
any MoNA request). A negative value written with an exponent or as `-inf` (e.g.
`-1e5`) is read as a flag and also gives `INVALID_ARGUMENTS`: report it as
invalid; never change its sign. `NON_FINITE_ARGUMENT` and the numeric
`INVALID_*` errors mean a value is outside the range given in Deriving
Parameters (e.g. `--max_results 0`, `--min_matched_peaks 0`, a negative
`--precursor_mz`, or a precursor window that is too large to compute or reaches
m/z 0): report the rejected value as given and the valid range from
`WHY_REJECTED`, then stop. Never change its sign or magnitude (a negative m/z is
not a typo for a positive one), do not probe the script with other values, and
report no hits for it. `MISSING_PEAKS_FILE`, `INVALID_PEAKS_JSON`,
`INVALID_PEAKS_SCHEMA` and `EMPTY_PEAKS_LIST` concern the peaks file. Rules for
the others:

-   **`UNSUPPORTED_ADDUCT`**: Matching is strict. Get the canonical Fiehn name
    with the adduct-mass skill
    (`adduct_mass.py neutral-mass --precursor_mz ... --adduct ...` reports
    `canonical_adduct`) and pass that if it is listed; otherwise use
    `--adduct none` and report it. Never substitute a different adduct.
-   **`CONTRADICTORY_ADDUCT_ION_MODE`**: Obtain the correct one, or use
    `--ion_mode any` if the polarity is unknown.
-   **`FALLBACK_NOT_APPLICABLE`**: Omit `--fallback_without_precursor_type` with
    `--adduct none`, or pass the known adduct.
-   **`UNSUPPORTED_MS1_SPECTRUM`**: Do not relabel an MS1 spectrum or one of
    unknown level.
-   **`UNSORTED_PEAKS_INPUT`**: Sort and merge duplicate m/z without changing
    values.
-   **`UNWRITABLE_DIRECTORY`**: The directory of `--output` does not exist or is
    not writable (checked before any MoNA request; it is not created). Pass a
    path in an existing, writable directory.

## Sources

Example MS2 spectrum (`caffeine_ms2.json`): MassBank record `MSBNK-UFZ-UF408903`
(*Caffeine; LC-ESI-ITFT; MS2; CE: 35; R=15000; [M+H]+*; Schulze, T. & Krauss,
M., Department of Effect-Directed Analysis, Helmholtz Centre for Environmental
Research - UFZ GmbH, Leipzig, Germany; Copyright (C) 2017;
https://massbank.eu/MassBank/RecordDisplay?id=MSBNK-UFZ-UF408903, mirrored in
MoNA as `UF408903`, https://mona.fiehnlab.ucdavis.edu/spectra/display/UF408903;
MassBank: Neumann, S. et al., *Nucleic Acids Res.* **54**, D601–D606 (2026),
https://doi.org/10.1093/nar/gkaf1193), licensed under CC BY (record field
`LICENSE: CC BY`, unversioned; https://creativecommons.org/licenses/); all 7 m/z
values and absolute intensities reformatted as `ms_peaks_v1` JSON. Local cosine
scoring uses `matchms` (Apache 2.0,
https://github.com/matchms/matchms/blob/master/LICENSE).
