---
name: gnps-spectral-search
description: >-
  Searches the public GNPS spectral libraries for experimental reference MS2
  spectra that match a measured MS2 spectrum, directly or as mass-shifted
  analogs, and annotates the top hits. Use when identifying a compound by
  library matching of its MS2 spectrum, as the first identification step after
  spectrum preprocessing and before formula prediction or in-silico
  fragmentation. Don't use for MS1 spectra, in-silico or de novo
  fragmentation, or molecular formula determination.
metadata:
  publisher: google
---

# GNPS Spectral Search

Searches GNPS libraries via UC San Diego's live hosted GNPS2 fastMASST web APIs
(not a local database copy), transmitting the user's complete MS2 spectrum
(`precursor_mz` and all `{mz, intensity}` peaks) to
`https://api.fasst.gnps2.org` and retrieving compound annotations for the top
hits from `https://external.gnps2.org`.

> **Stop if the MS level is not stated.** When writing or converting a peaks
> file, add `ms_level: 2` only when the user, the file or its metadata (e.g. MGF
> `MSLEVEL=2`) says the spectrum is MS2. A precursor m/z, a fragment-like peak
> pattern or the request for a library search alone is not enough. Otherwise ask
> the user to confirm before searching.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **External spectrum upload**: Running `gnps_search.py` uploads the complete
    MS2 peak list (`precursor_mz` and all `{mz, intensity}` peaks) to UCSD's
    hosted GNPS2 servers (`https://api.fasst.gnps2.org`). If the user did not
    explicitly request GNPS or indicated the spectrum must not be shared, tell
    the user and confirm before running the search.

-   **Search first; no built-in confidence threshold**: Run the library search
    right after spectrum preprocessing; no formula is needed. The skill applies
    only the caller's `--min_cosine` and `--min_matched_peaks`. Whether a hit
    identifies the compound is the caller's judgement from `cosine_score`,
    `matched_peaks`, `polarity_matches_query`, `delta_mass` (near 0 for a direct
    match) and an `adduct` that fits the measured ion; report these values with
    the structure. Do not run formula, fragmentation or neutral-loss analysis
    unless further confirmation is requested.
-   **Read errors first**: After an error, read the `ERROR_TYPE` block or the
    `error` field and fix the cause; do not retry blindly or change the caller's
    values to make a run pass.
-   **Polarity**: fastMASST receives `abs(charge)` (GNPS stores |charge|); the
    sign sets the query polarity, and matches whose library adduct ends in the
    opposite sign (e.g. `[M+H]+` for `-1`) are dropped before `--max_results`
    (unsigned adducts such as `M+H` are kept). A hit with
    `polarity_matches_query: false` does not identify the query; check
    `ion_mode_counts` and report hits of unknown polarity as such. If all
    reported hits have `polarity_matches_query: false` and
    `truncated_by_max_results` is true, rerun with a higher `--max_results`.
-   **Analog hits are hints**: Analog searches return thousands of matches,
    including spurious ones at cosine near 1.0; treat them as structural hints,
    not identifications. `delta_mass` is query minus library precursor m/z, so a
    window of L Da below and U Da above the query (`--lower_delta` L,
    `--upper_delta` U) gives `delta_mass` from −U to +L; state this definition
    and window when reporting analog hits.
-   **Values from the file**: Copy every reported identifier (`spectrum_id`,
    `usi`), name and score from the output file; report only fields that are
    present there, exactly as written.
-   **State the parameters**: Report every flag value used; mark each value
    chosen without the information it depends on (mass accuracy, time budget) as
    an assumption (see Deriving Parameters).
-   **Truncation**: If `truncated_by_max_results` is true, do not present the
    reported hits as all matches.
-   **Sequential runs**: Run GNPS searches one at a time; requests are
    rate-limited client-side (fastMASST 2 requests/s, annotations 1 request/s).
-   **Output handling**: Always write via `--output` and inspect the file with
    `jq` (or Python if `jq` is unavailable) instead of printing it in full.
-   **Citation & Terms**: Cite GNPS (https://gnps2.org,
    https://doi.org/10.1038/nbt.3597) when reporting results, and include one
    note for the user that users are responsible for complying with external
    service terms and rate limits (https://gnps2.org) and with any per-record
    licenses that apply to retrieved library hits.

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
uv run scripts/gnps_search.py \
  --peaks_file caffeine_ms2.json \
  --precursor_mz 195.0877 --precursor_charge 1 --library gnpslibrary \
  --precursor_tolerance_da 0.02 --fragment_tolerance_da 0.02 \
  --min_cosine 0.7 --min_matched_peaks 2 --analog no --cache no \
  --max_results 5 --task_timeout_s 120 --request_timeout_s 30 \
  --output gnps_results.json
jq '{match_counts, ion_mode_counts, top_hits: [.hits[:5][] | {compound_name, spectrum_id, adduct, ion_mode, polarity_matches_query, cosine_score, matched_peaks, delta_mass, annotation_status}]}' gnps_results.json
```

Values are examples for the example spectrum (see Sources); see Deriving
Parameters.

## Input

-   **Peaks file**: an `ms_peaks_v1` JSON object with
    `schema_version: "ms_peaks_v1"`, integer `ms_level: 2` and a non-empty
    `peaks` list sorted by strictly ascending m/z (no duplicate m/z). Each peak
    object has exactly the keys `mz` and `intensity` (numbers); a peak with any
    other key (e.g. `charge`) is rejected with `INVALID_PEAKS_SCHEMA`. Other
    top-level keys are ignored. Intensities may be absolute or relative.
-   **Other inputs** (pasted peak text, `.mgf` / `.msp` files, tables, peaks
    read off an image): convert them into this format. Exact input: copy every
    peak exactly as measured (no added, rounded or dropped peaks). Merge
    duplicate m/z values with a spectrum preprocessing tool first. The query is
    sent as given, so remove noise or a residual precursor peak before if
    wanted.
-   **Metadata**: take the precursor m/z, the signed charge and the MS level
    only from the user, the data or its description (e.g. `.mgf` `PEPMASS` /
    `CHARGE`). Set `ms_level: 2` only for a known MS2 spectrum: the data or the
    caller must say MS2 (or MS/MS); a precursor m/z alone does not. If a value
    is missing, obtain it or report it as missing.

## Deriving Parameters

Every flag below is required (no built-in defaults); abbreviated flags are
rejected, and conditional flags are rejected outside their context. The caller
obtains the **measurement metadata** (precursor m/z as reported with `d`
decimals, adduct, polarity, MS level, instrument type, precursor and fragment
mass accuracy in ppm) and the **runtime environment** (network permission, time
budget), which this skill cannot know; the caller takes them only from the user,
the spectrum file or the environment. The caller chooses each flag with its
"Derive" rule below; a value chosen without the information it depends on is an
assumption and is reported as one. A single value is the recommended choice for
the stated purpose, not a default; deviate when the purpose differs.

-   **`--peaks_file`** (required): Path to the `ms_peaks_v1` MS2 file (see
    Input).
-   **`--precursor_mz`** (required): Observed m/z of the fragmented ion (> 0).
    Derive: the observed value as reported, also for multimer ions such as
    [2M+Na]+ (never converted to a monomer value).
-   **`--precursor_charge`** (required): Signed, non-zero charge (e.g. `1`,
    `-1`); see Core Rules → Polarity. Derive: adduct-mass `precursor_charge`.
-   **`--library`** (required): fastMASST library identifier. `gnpslibrary` is
    the annotated GNPS spectral library (compound identification);
    `gnpsdata_index` holds unannotated public GNPS/MassIVE spectra (where a
    spectrum occurs, not what it is). Further indices exist (e.g.
    `massivedata_index`) but are not verified here; an unknown identifier fails
    with exit `1`. Derive: `gnpslibrary` for compound identification.
-   **`--precursor_tolerance_da`** (required): Precursor m/z window in Da (> 0;
    x ppm at m/z M is x × M × 1e-6 Da), sent as `pm_tolerance`. Derive: at least
    precursor accuracy in Da (`ppm × m/z × 1e-6`) + `10^-d`; if the accuracy is
    unknown, assume the SIRIUS 6.2.2 instrument profile deviation (5 ppm
    Orbitrap or FT-ICR, 10 ppm Q-TOF or unknown instrument). Library records
    come from many instruments, so wider windows find more references.
-   **`--fragment_tolerance_da`** (required): Fragment m/z window in Da (> 0),
    sent as `fragment_tolerance`. Derive: at least the fragment accuracy in Da
    at the largest fragment m/z, widened like the precursor window.
-   **`--min_cosine`** (required): Minimum cosine in (0, 1], sent as
    `cosine_threshold`. Derive: 0.7 is the default GNPS library-search threshold
    (GNPS Documentation,
    https://ccms-ucsd.github.io/GNPSDocumentation/librarysearch/, MIT License).
-   **`--min_matched_peaks`** (required): Minimum fastMASST matching peaks (>=
    1), applied by the script. Derive: small molecules match few peaks.
-   **`--analog`** (required): `yes` / `no`. `no` restricts hits to direct
    matches within the precursor window (identification); `yes` searches
    mass-shifted structural analogs. Derive: `no` for identification.
-   **`--lower_delta`**, **`--upper_delta`** (conditional: only with
    `--analog yes`): Analog window widths in Da (>= 0) below / above the query
    precursor m/z. A negative width is rejected (`INVALID_ANALOG_DELTA`); never
    flip its sign ("-10 Da below" is not "10 Da below" or "10 Da above").
    Derive: wider analog windows return more, less reliable analogs.
-   **`--cache`** (required): `yes` lets fastMASST answer an identical query
    from its server-side cache (possibly an earlier library state); `no` forces
    a fresh search. Derive: `yes` for repeated queries, `no` for the current
    library.
-   **`--max_results`** (required): Maximum number of hits reported and
    annotated (>= 1); each hit costs one annotation request at 1 request/s.
    Derive: from the time budget.
-   **`--task_timeout_s`** (required): Seconds (> 0) to wait for the fastMASST
    search. Derive: from the time budget; analog searches take longer.
-   **`--request_timeout_s`** (required): Per-attempt timeout in seconds (> 0)
    of every HTTP request (retried at most twice). Derive: from the time budget.
-   **`--output`** (required): Path of the output JSON file (not a directory);
    its directory must already exist and be writable (it is not created).

## Output

The script writes the result to `--output` (atomically: the file appears only
when complete) and prints a one-line manifest to stdout (`status`, `skill`
(`gnps-spectral-search`), `output_file`, `fastmasst_matches`, `num_hits`,
`ion_mode_counts`, `top_hit`, `jq_hint`).

The output file contains:

-   **`status`**: `success` (at least one hit) or `no_matches`.
-   **`database`**: Always `GNPS`.
-   **`query_precursor_mz`**, **`query_precursor_charge`**: The query as passed.
-   **`match_counts`**: `fastmasst_matches`, `below_min_cosine` (sanity check,
    normally 0), `opposite_polarity`, `below_min_matched_peaks`, `qualified`,
    `truncated_by_max_results`, and `ties_cut_by_max_results` (dropped matches
    tying the last reported cosine; raise `--max_results` if non-zero).
-   **`ion_mode_counts`**: Reported hits per `ion_mode` (`unknown` for null).
-   **`num_hits`**: Number of reported hits (length of `hits`).
-   **`hits[]`**: Sorted by `cosine_score` (ties keep fastMASST's order):
    -   `cosine_score`, `matched_peaks`: fastMASST's own values, passed through
        unchanged.
    -   `compound_name`, `smiles`, `inchi` (with `InChI=` prefix), `formula`
        (GNPS formula, else read from a single-component InChI, with a charge
        suffix such as `C5H14NO+` for charged species; empty if unknown),
        `adduct` (GNPS spelling), `instrument`.
    -   `ion_mode` (`positive`, `negative`, or null) and
        `polarity_matches_query` (true, false, or null if unknown or if
        `ion_mode` and `adduct` disagree).
    -   `library_precursor_mz` (of the library record, not the query) and
        `delta_mass` (query minus library precursor m/z, Da).
    -   `spectrum_id` (`CCMSLIB…`), `usi`, `dataset`, `source_database`,
        `source_url`.
    -   `annotation_status`: `library_accession` (annotated reference spectrum),
        `no_library_accession` (data-index hit without compound fields),
        `annotation_fetch_failed` or `annotation_ambiguous` (only fastMASST
        fields set; reason in `annotation_error`). After 3 consecutive failed
        annotation requests the remaining ones are skipped.
-   **`computation_metadata`**: `query_timestamp_utc` (provenance: GNPS
    libraries change and fastMASST exposes no version), `tool_versions`,
    `parameters_used`.

## Errors

Rejected inputs exit `2` with `ERROR_TYPE`, `WHAT_WAS_RECEIVED`, `WHY_REJECTED`
and `HOW_TO_FIX` on stderr; follow `HOW_TO_FIX`. A rejected out-of-range value
the caller gave (e.g. `INVALID_PRECURSOR_MZ`, `INVALID_MIN_COSINE`) is reported
as given, with the valid range, and the search stops: never change its sign or
magnitude (a negative m/z is not a typo for a positive one), never rerun with a
value of your own, and report no hits for it. A flag that does not apply (e.g.
`--lower_delta` / `--upper_delta` with `--analog no`, `INVALID_ARGUMENTS`) is
different: explain why it does not apply, rerun without it, and say so. Never
relabel MS1 data to bypass `UNSUPPORTED_MS1_SPECTRUM`, and merge duplicate m/z
values with a spectrum preprocessing tool for `UNSORTED_PEAKS_INPUT`. An empty
`--output`, one ending in a path separator, or an existing directory stops with
`INVALID_ARGUMENTS`; if the directory of `--output` does not exist or is not
writable, the run stops with `UNWRITABLE_DIRECTORY`. Both happen before any
search request is sent; the directory is not created. Report this; never claim
results for the requested path.

External failures exit `1` and print the one-line manifest `{"status":
"tool_failure", "skill": "gnps-spectral-search", "output_file": null, "error":
...}` to stdout: fastMASST HTTP or API errors, a search state other than in
progress or `COMPLETED` (an unknown `--library` gives a terse error such as
`'Delta Mass'`), exceeding `--task_timeout_s`, an unexpected result payload
(never reported as `no_matches`), or a failure to write `--output` after the
search (no partial file is left behind).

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
base-peak intensity (`664590.9` at m/z `138.0664`) and rounded to 6 decimal
places.
