---
name: spectral-coverage
description: >-
  Computes how much of a measured MS/MS spectrum a list of explained fragment
  peaks covers, by peak count and by intensity. Use when comparing how well
  candidate annotations or structures explain the same spectrum. Don't use for
  predicting fragments, annotating peaks, or searching spectral libraries.
metadata:
  publisher: google
---

# Spectral Coverage

Computes the fraction of observed MS2 peaks (by count and by summed intensity)
that a list of theoretical or annotated explained peaks accounts for.

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Denominator**: Every observed peak counts, including a precursor peak if
    the peak list contains one. Fragment isotope peaks and noise are usually not
    explained and stay in the denominator, so low coverage on an unfiltered peak
    list can reflect the peak list rather than the candidate; filter it with a
    spectrum preprocessing tool first if that is not intended, and say so.
-   **Comparability**: The numerator depends on what the explained list
    contains. Producers differ: some include the precursor ion itself, some
    never explain it, some ignore peaks close to the precursor m/z, and
    loss-based explanations are not specific to a candidate structure. Coverage
    values are only comparable when the explained lists come from the same kind
    of source and were matched against the same peak list (explanations computed
    on a filtered list give a lower coverage against the unfiltered one). Say
    which producer you used when you report a coverage value. For a
    fragment-only comparison, remove the precursor peak from the peak list first
    and say so.
-   **Empty explained list**: It gives a coverage of 0 only with a top-level
    `"status": "success"`; otherwise the script fails with
    `EMPTY_EXPLAINED_PEAKS` and its `HOW_TO_FIX` says how to proceed. Keep the
    producer's `status` field as written, and leave it absent if the producer
    wrote none.

## Quick Start

```bash
uv run scripts/compute_spectral_coverage.py \
  --peaks_file peaks.json \
  --explained_peaks explained.json \
  --fragment_tolerance_ppm 5 \
  --fragment_tolerance_da 0.001 \
  --output coverage.json
jq '{matched_count, total_count, coverage_count_ratio,
  coverage_intensity_ratio, unexplained_peaks: .unexplained_peaks[:10]}' \
  coverage.json
```

Values are examples for the test spectrum; see Deriving Parameters.

## Input

-   **`--peaks_file`**: an `ms_peaks_v1` JSON file:

    ```json
    {"schema_version": "ms_peaks_v1", "ms_level": 2,
     "peaks": [{"mz": 105.0338, "intensity": 0.3},
               {"mz": 149.0236, "intensity": 1.0}]}
    ```

    `ms_level` must be the integer 2; peaks must have finite `mz > 0`,
    `intensity >= 0` (any intensity scale, at least one peak `> 0`) and be
    sorted by strictly ascending m/z with no duplicate m/z values. Each peak
    object has exactly the keys `mz` and `intensity` (any other peak key is
    rejected with `INVALID_PEAKS_SCHEMA`); other top-level keys are ignored.

-   **`--explained_peaks`**: any JSON object with a top-level `explained_peaks`
    list of `{"mz": <explained peak m/z>, "annotation": <string or null>}`
    (`null` = explained without a label). The m/z values are used as written by
    the producing tool: the observed peak m/z it matched (typical for
    fragmentation tools) or theoretical fragment m/z. Other keys are ignored,
    except `status` when the list is empty (see **Core Rules**).

-   **Several candidates**: a producer's top-level `explained_peaks` usually
    belongs to its rank-1 candidate. To score another candidate, write that
    candidate's list into a new object with the producer's `status`, e.g. for
    index 2 of a `candidates` array:

    ```bash
    jq '{status, explained_peaks: .candidates[2].explained_peaks}' \
      producer.json > candidate_2.json
    ```

-   **Other inputs** (pasted peak text, `.mgf` / `.msp` files, tables, peak
    lists read from images): convert them into these formats yourself. Exact
    input: copy every peak and explanation exactly as given (no added, rounded
    or dropped peaks or explanations). Merge duplicate m/z values with a
    spectrum preprocessing tool first. If it is unclear which spectrum or
    explanation list is meant, clarify it first.

## Arguments

All five flags are required; there are no built-in defaults. Use the peak list
the explanations were computed from and one explanation source (e.g. one
candidate) per run. `--peaks_file` and `--explained_peaks` are described in
Input; `--output` must name a file in an existing directory. The two tolerance
flags are described in Deriving Parameters.

## Deriving Parameters

The caller obtains the **measurement metadata** (precursor m/z as reported with
`d` decimals, adduct, polarity, MS level, instrument type, precursor and
fragment mass accuracy in ppm) from the user or the data, which this skill
cannot know; the caller takes them only from the user or the data. The caller
chooses each flag with the rules below; a value chosen without the information
it depends on is an assumption and is reported as one. A single value is the
recommended choice for the stated purpose, not a default; deviate when the
purpose differs. Either tolerance may be `0` (that part of the window is off),
but not both.

-   `--fragment_tolerance_ppm`: relative matching window in ppm of the observed
    m/z; finite and `>= 0`. Derive: the fragment accuracy, normally the value
    given to the producing tool; if the accuracy is unknown, assume the SIRIUS
    6.2.2 instrument profile deviation (5 ppm Orbitrap or FT-ICR, 10 ppm Q-TOF
    or unknown instrument).
-   `--fragment_tolerance_da`: absolute window floor in Da that dominates at low
    m/z; finite and `>= 0`. Derive: at least the ppm window at m/z 200
    (`ppm × 2e-4` Da, the floor SIRIUS applies).
-   For both: with observed m/z in the explained peaks any small window
    reproduces the producer's matches; for theoretical m/z wider windows add
    chance matches.

## Output

**Matching rule:**

-   The window of an observed peak at `mz_i` is
    `max(mz_i * fragment_tolerance_ppm * 1e-6, fragment_tolerance_da)`.
-   Each explained peak is assigned to the nearest observed peak whose window
    contains it (on a tie the lower m/z). Explained peaks without such a peak
    are counted in `unmatched_explained_count`.
-   An observed peak with at least one assigned explanation counts once in
    `matched_count` and its intensity once in `matched_intensity`.
-   `coverage_count_ratio = matched_count / total_count` and
    `coverage_intensity_ratio = matched_intensity / total_intensity`.

The stdout manifest (one JSON line) has `status`, `skill`, `output_file`, the
counts and both ratios, and a `jq_hint`. The output file
(`schema_version: "spectral_coverage_v1"`) additionally has `total_intensity`,
`matched_intensity`, `unexplained_peaks[]` (`mz`, `intensity`), and
`matched_peaks[]` with `best_annotation`, `best_error_da`, `best_error_ppm`
(unsigned, relative to the observed m/z; `0.0` when the explained peaks carry
the observed m/z) and all `matching_explanations[]`. Annotations are passed
through unchanged, so their notation differs between producers.
`computation_metadata.parameters_used` records the two tolerances.

## Errors

Invalid input exits with code 2 and prints `ERROR_TYPE`, `WHAT_WAS_RECEIVED`,
`WHY_REJECTED` and `HOW_TO_FIX` to stderr. Follow `HOW_TO_FIX`; do not retry
with altered values unless the fix says so (never relabel an MS1 spectrum). A
rejected tolerance or other value the caller gave (e.g. a negative ppm,
`INVALID_FRAGMENT_TOLERANCE_PPM`) is reported as given, with why it is invalid,
and the run stops: never change its sign or substitute your own value, and
report no coverage for it. An `--output` that is empty, ends with a path
separator or is an existing directory exits with code 2 (`INVALID_ARGUMENTS`)
before any input is read. If the output file cannot be written, the script exits
with code 1 and prints a one-line `status: "tool_failure"` manifest (`skill`,
`output_file: null`, `error`); the output is written atomically, so no partial
or temporary file is left behind.
