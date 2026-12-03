---
name: spectrum-preprocessing
description: >-
  Preprocesses (cleans and validates) a measured MS2 fragment peak list (m/z
  window, noise cut-off, peak-count limits, optional removal of peaks next to
  the precursor, merge of repeated m/z values). Use when an MS2 peak list or
  spectrum file must be preprocessed before formula, structure or
  library-search analysis. Don't use for MS1 spectra or for adduct or
  neutral-mass calculations.
metadata:
  publisher: google
---

# MS2 Spectrum Preprocessing

Cleans an MS2 peak list with the `matchms.filtering` pipeline and writes an
m/z-sorted JSON peak file with relative intensities.

> **Stop if the MS level is not stated.** Write `"ms_level": 2` only when the
> user, the file or its metadata (e.g. MGF `MSLEVEL=2`) says the spectrum is
> MS2. A precursor m/z, a fragment-like peak pattern or the task alone is not
> enough. Otherwise ask the user, or run without `ms_level` and report the
> `MISSING_MS_LEVEL` error. Do not preprocess an MS1 or unconfirmed spectrum by
> hand instead.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Caller's values**: Use the given filter values; otherwise derive them (see
    Deriving Parameters) and report each choice with the results.
-   **Exact input**: Copy every peak exactly as measured (no added, rounded or
    dropped peaks), and take `--precursor_mz` and the MS level only from the
    user or the spectrum file.
-   **Output to file**: Always write the result with `--output` and read it with
    `jq` (or Python if `jq` is unavailable).

## Quick Start

```bash
uv run scripts/preprocess_spectrum.py \
  --raw_spectrum_file raw.json --output preprocessed.json \
  --precursor_mz 153.0551 --merge_duplicate_mz sum \
  --mz_from 10 --mz_to 2000 --intensity_from 0.01 \
  --n_max 50 --n_required 3 --mz_tolerance 0.0
jq '{computation_metadata, peaks}' preprocessed.json
```

The example values fit the test spectrum only; derive the values for other data
as described in Deriving Parameters.

## Input File

The input spectrum file is one JSON object with exactly one peak layout:

-   (A) `"peaks_mz": [...]` and `"peaks_intensities": [...]`;
-   (B) `"peaks": [{"mz": ..., "intensity": ...}, ...]`, each peak object with
    exactly these two keys (an output file of this skill is accepted as layout
    B);
-   (C) `"mzs"` and `"intensities"` as arrays or comma-separated strings (an
    empty value between commas is rejected; one trailing comma is allowed).

Other accepted keys: **`ms_level`** (required; the JSON integer `2`, not `"2"`,
`"MS2"` or `2.0`), **`precursor_mz`** (optional; must agree with
`--precursor_mz` within 1e-6 Da), `schema_version` (only `"ms_peaks_v1"`) and
`computation_metadata` (ignored). Any other key (e.g. `ion_mode`, `adduct`) is
rejected with `UNKNOWN_INPUT_KEY`; remove it. The file is read as UTF-8 (a
byte-order mark is accepted).

Convert pasted peak text, `.mgf`/`.msp` records, tables or peak lists read from
images into one of the layouts, copying every peak exactly (no added, rounded or
dropped peaks). If the MS level is not stated, obtain it or report it as
missing; do not assume it.

## Arguments

All parameters are explicit; there are no built-in defaults. Abbreviated flags
are rejected. The filter flags carry the names, units and semantics of the
matchms parameters they are passed to. Derive every value as described in
Deriving Parameters.

-   **`--raw_spectrum_file`** (required): The input spectrum file (see Input
    File).
-   **`--output`** (required): Path of the output JSON file; its directory must
    already exist.
-   **`--precursor_mz`** (required): Observed m/z of the fragmented ion as
    stated by the user or the file (e.g. MGF `PEPMASS`), finite and > 0; if it
    is not stated, obtain it or report it as missing. Pass the measured value
    also for multimer ions such as [2M+Na]+; do not convert it to a monomer
    value. Used by `remove_peaks_around_precursor_mz`.
-   **`--merge_duplicate_mz`** (required): `sum` adds the intensities of peaks
    with identical m/z (split parts of one signal, e.g. merged scans); `max`
    keeps the highest (repeated listings of one peak). Applied before matchms;
    close but different m/z values are kept apart.
-   **`--mz_from`** (required): `select_by_mz(mz_from=)`, minimum m/z kept in Da
    (finite, >= 0).
-   **`--mz_to`** (required): `select_by_mz(mz_to=)`, maximum m/z kept in Da
    (finite, > `--mz_from`).
-   **`--intensity_from`** (required): `intensity_from` of
    `select_by_relative_intensity`, minimum relative intensity in [0.0, 1.0],
    measured against the strongest peak left after the m/z window and the
    precursor filter.
-   **`--n_max`** (required): `reduce_to_number_of_peaks(n_max=)`, keep at most
    this many most intense peaks (>= 1).
-   **`--n_required`** (required): `n_required` of
    `require_minimum_number_of_peaks`, minimum number of peaks left after
    filtering (1 <= n_required <= n_max).
-   **`--mz_tolerance`** (required): `mz_tolerance` of
    `remove_peaks_around_precursor_mz`, window in Da around `--precursor_mz`
    whose peaks are removed (finite, >= 0; `0.0` disables the filter).

Processing order: duplicate merge and m/z sort, `normalize_intensities`,
`select_by_mz`, `remove_peaks_around_precursor_mz` (only if `--mz_tolerance` >
0), `select_by_relative_intensity`, `reduce_to_number_of_peaks`,
`require_minimum_number_of_peaks`.

Precursor peak: matchms removes peaks within `--mz_tolerance` of
`--precursor_mz` but keeps a peak whose m/z equals `--precursor_mz` exactly; a
measured precursor peak at a slightly different m/z is removed. To remove the
residual precursor peak itself (e.g. before a library cosine search), set
`--mz_to` to `--precursor_mz` minus its m/z uncertainty, e.g. `--mz_to 152.9551`
for precursor m/z 153.0551 and 0.1 Da; a positive `--mz_tolerance` does not
remove a precursor peak whose m/z equals `--precursor_mz`. The `--mz_to` route
removes the precursor before the `--intensity_from` cut-off, which then refers
to the strongest remaining fragment. It removes every peak above the cut-off, so
do not use it for multiply charged precursors (their lower-charge fragments can
lie above the precursor m/z). Report the removal with the results.

## Deriving Parameters

The caller obtains the **measurement metadata** (precursor m/z as reported, MS
level, how the peak list was produced) and the intended use of the cleaned
spectrum, which this skill cannot know; the caller takes them only from the
user, the spectrum file or the environment. The caller chooses each flag with
the rules below; a value chosen without the information it depends on is an
assumption and is reported as one. A single value is the recommended choice for
the stated purpose, not a default; deviate when the purpose differs.

-   `--precursor_mz`: the observed value as reported.
-   `--merge_duplicate_mz`: `sum` for split signals or merged scans, `max` for
    repeated listings of one peak.
-   `--mz_from`, `--mz_to`: keep every informative fragment; `--mz_to` above the
    precursor m/z keeps the precursor region, just below it removes the residual
    precursor peak.
-   `--intensity_from`, `--n_max`, `--n_required`: stricter values remove noise
    and weak fragments alike. The `--intensity_from` cut-off refers to the
    strongest peak left after the m/z window and precursor removal, so with the
    precursor removed it refers to the strongest fragment. For comparison,
    SIRIUS 6.2.2 keeps peaks of at least 0.005 relative intensity, measured
    against the strongest non-precursor peak, and at most 60 peaks.
-   `--mz_tolerance`: `0.0` keeps the precursor region; a positive window
    removes peaks near the precursor (e.g. before a library search).

## Output

The output JSON has exactly these keys:

-   **`schema_version`**: `"ms_peaks_v1"`.
-   **`ms_level`**: `2`.
-   **`peaks`**: `[{"mz": ..., "intensity": ...}, ...]` with strictly ascending
    m/z and full float precision. Intensities are relative to the most intense
    (merged) input peak, scaled before any peak is removed, so they stay
    comparable with the raw spectrum. If the m/z window or the precursor filter
    removes that peak, the largest output intensity is below 1.0 and kept peaks
    can lie below `--intensity_from`.
-   **`computation_metadata`**: `parameters_used` (every flag value except the
    paths), `matchms_version`, `duplicate_mz_peaks_merged`,
    `peaks_before_filtering` (after the merge) and `peaks_after_filtering`.

The output carries no precursor, adduct or polarity fields; pass these values to
downstream skills through their own arguments. On success (exit 0) stdout is a
manifest with `status`, the three peak counts and `output_file`.

## Errors

On exit code 2 stderr holds an `ERROR_TYPE` block with `WHAT_WAS_RECEIVED`,
`WHY_REJECTED` and `HOW_TO_FIX`, and no output file is written. Follow
`HOW_TO_FIX`; do not change filter values on your own.

-   **`INVALID_ARGUMENTS`**: Missing, unknown, abbreviated or mistyped flag.
-   **`INVALID_PRECURSOR_MZ`**, **`INVALID_MZ_RANGE`**,
    **`INVALID_INTENSITY_FROM`**, **`INVALID_PEAK_COUNTS`**,
    **`INVALID_MZ_TOLERANCE`**: A flag value is outside its range.
-   **`INPUT_FILE_NOT_FOUND`**, **`INPUT_FILE_UNREADABLE`**,
    **`INVALID_INPUT_JSON`**: Input file problems.
-   **`UNKNOWN_INPUT_LAYOUT`**, **`UNKNOWN_INPUT_KEY`**,
    **`INVALID_PEAK_ARRAYS`**, **`INVALID_PEAKS`**: Input structure or peak
    values (see Input File).
-   **`MISSING_MS_LEVEL`**, **`INVALID_MS_LEVEL`**, **`UNSUPPORTED_MS_LEVEL`**:
    Add `"ms_level": 2` only for a stated MS2 spectrum; never relabel MS1/MSn
    (out of scope; report it).
-   **`INVALID_EMBEDDED_PRECURSOR_MZ`**, **`PRECURSOR_MZ_MISMATCH`**: Input
    `precursor_mz` invalid or disagrees with `--precursor_mz`; find the correct
    value (obtain it if unsure).
-   **`TOO_FEW_PEAKS_AFTER_FILTERING`**,
    **`NO_POSITIVE_INTENSITY_AFTER_FILTERING`**: Report the parameters and peak
    counts and obtain the value to change.

If the output file cannot be written (e.g. its directory does not exist; it is
not created), the script exits with code 1, prints a `TOOL_FAILURE` line to
stderr and the one-line manifest `{"status": "tool_failure", "skill":
"spectrum-preprocessing", "output_file": null, "error": "..."}` to stdout; no
output file is written. Rerun with an `--output` path in an existing writable
directory.

## Sources

Spectrum filtering pipeline and filter parameter conventions: `matchms`
(Apache-2.0, https://github.com/matchms/matchms/blob/master/LICENSE; Huber, F.
et al., *JOSS* **5**(52), 2411 (2020), https://doi.org/10.21105/joss.02411, CC
BY 4.0).
