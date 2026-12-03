---
name: neutral-loss-lookup
description: >-
  Matches m/z differences in a tandem mass spectrum (MS/MS) against a curated
  list of literature neutral losses, such as water, carbon dioxide, or sugar,
  sulfate and phosphate conjugate losses. Use when screening the MS/MS spectrum
  of a singly charged precursor ion for characteristic neutral losses. Don't use
  for multiply charged precursor ions, MS1-only spectra, or ranking candidate
  structures.
metadata:
  publisher: google
---

# Neutral Loss Lookup

Matches precursor-to-fragment (and optionally fragment-to-fragment) m/z
differences against a curated subset of the closed-shell neutral losses in the
MS2Analyzer literature table (Ma, Y., Kind, T., Yang, D., Leon, C. & Fiehn, O.,
*Analytical Chemistry* 86, 10724–10731 (2014),
https://doi.org/10.1021/ac502818e, Supporting Information Table S-1).

## Prerequisites

1.  **`uv`**: Ensure `uv` is installed and on `PATH` (only read the `uv` skill
    if `uv` is missing).

## Core Rules

-   **Use the tool output**: Report formulas, names and mass errors exactly as
    they appear in the output file, and only those. Report peaks without a match
    as unassigned, as they are: explain them neither by combining atlas losses
    (e.g. `HCl` + `CO`) nor by theoretical masses computed by hand.
-   **Ambiguous matches**: Every atlas entry within the window is reported, so
    one m/z difference can match several entries. `SO3` (79.956815 Da) and
    `HPO3` (79.966331 Da) are 9.5 mDa apart, so with a window wider than half
    that (about 4.8 mDa) an 80 Da loss can match both; then report both as
    candidates. A sulfate-vs-phosphate call needs a window below about 4 mDa,
    and only then do the `signed_error_da` values tell them apart.

## Quick Start

```bash
cat > sample_ms2.json <<'EOF'
{"schema_version": "ms_peaks_v1", "ms_level": 2, "peaks": [
  {"mz": 155.0345, "intensity": 0.2},
  {"mz": 271.109, "intensity": 0.5},
  {"mz": 271.1216, "intensity": 0.6},
  {"mz": 299.1039, "intensity": 1.0}
]}
EOF
uv run scripts/lookup_losses.py \
  --peaks_file sample_ms2.json \
  --precursor_mz 317.1145 \
  --precursor_charge 1 \
  --loss_tolerance_da 0.002 \
  --mode all_pairs \
  --output neutral_losses.json
jq '{precursor_losses: .precursor_losses[:10],
     fragment_pair_losses: .fragment_pair_losses[:10]}' neutral_losses.json
```

The values are examples for the example spectrum only; see Deriving Parameters.

## Input

-   **Accepted format**: an `ms_peaks_v1` JSON file:

    ```json
    {"schema_version": "ms_peaks_v1", "ms_level": 2,
     "peaks": [{"mz": 271.109, "intensity": 0.5},
               {"mz": 299.1039, "intensity": 1.0}]}
    ```

    `ms_level` must be the integer 2; peaks must have finite `mz > 0`,
    `intensity >= 0` (any intensity scale, at least one peak `> 0`) and be
    sorted by strictly ascending m/z (exact duplicates are rejected; merge them
    with a spectrum preprocessing tool). Each peak object has exactly the keys
    `mz` and `intensity` (a peak with any other key, e.g. `charge`, is rejected
    with `INVALID_PEAKS_SCHEMA`); other top-level keys are ignored.
-   **Other inputs** (pasted peak text, `.mgf` / `.msp` files, tables, peak
    lists read from images): convert them into this format yourself.
-   **Exact input**: copy every peak exactly as measured (no added, rounded or
    dropped peaks); take the precursor m/z, the precursor charge (or adduct) and
    the MS level only from the user or the spectrum file.
-   **Missing metadata**: the precursor m/z, the precursor charge and the MS
    level are needed. If any of them is missing or ambiguous, obtain it or
    report it instead of assuming a value (such as charge +1 or MS2).

## Arguments

All parameters are explicit and required; there are no built-in defaults.
`--peaks_file` is the input file (see Input) and `--output` the path of the
output JSON file (its directory must exist). Every other flag is described once,
with its meaning, range and derivation rule, in Deriving Parameters.

## Deriving Parameters

The caller obtains the **measurement metadata** (precursor m/z as reported with
`d` decimals, adduct, polarity, MS level, instrument type, precursor and
fragment mass accuracy in ppm), which this skill cannot know; the caller takes
them only from the user, the spectrum file or the environment. The caller
chooses each flag with the rules below; a value chosen without the information
it depends on is an assumption and is reported as one. A single value is the
recommended choice for the stated purpose, not a default; deviate when the
purpose differs.

-   **`--precursor_mz`** (required): Observed m/z of the fragmented precursor
    ion (> 0). Derive: the observed value as reported with the spectrum, also
    for multimer ions such as [2M+Na]+ (pass the measured multimer m/z, never a
    monomer value).
-   **`--precursor_charge`** (required): Signed charge of the fragmented
    precursor ion, `1` or `-1`. Only singly charged ions are modelled, because
    an m/z difference equals the neutral mass loss only for |z| = 1. Derive:
    adduct-mass `precursor_charge` for the reported adduct; keep that charge
    even if the tool rejects it (never change it to make the tool run).
-   **`--loss_tolerance_da`** (required): Absolute tolerance in Da on |Δ(m/z) −
    loss mass| (finite, > 0). Derive: a loss carries the errors of both m/z
    values: precursor plus fragment accuracy in Da (`ppm × m/z × 1e-6` each),
    plus `10^-d` for losses from a possibly truncated precursor m/z; if the
    accuracy is unknown, assume the SIRIUS 6.2.2 instrument profile deviation (5
    ppm Orbitrap or FT-ICR, 10 ppm Q-TOF or unknown instrument). Wider windows
    give more chance matches (see Core Rules).
-   **`--mode`** (required): `precursor_only` (precursor_mz − peak_mz) is the
    more conservative screen. `all_pairs` also compares every sub-precursor
    fragment pair (`mz < precursor_mz - loss_tolerance_da`, skipping the
    precursor window and supra-precursor peaks); it finds sequential losses but
    gives many more chance matches, especially for small losses. Derive:
    `precursor_only` unless sequential losses are wanted.

## Output

The output file has `schema_version: "explained_peaks_v1"` and contains:

-   `precursor_losses[]`: `loss_mz` (= `precursor_mz - peak_mz`), `peak_mz`,
    `peak_intensity`, `matched_formula`, `hill_formula` (Hill order, e.g. `ClH`
    for `HCl`), `matched_name`, `exact_mass` (Da), `signed_error_da`
    (`loss_mz - exact_mass`, Da); sorted by ascending `|signed_error_da|`. Peaks
    at or above `--precursor_mz` are skipped.
-   `fragment_pair_losses[]`: `loss_mz` (= `peak1_mz - peak2_mz`), `peak1_mz`
    (higher), `peak1_intensity`, `peak2_mz` (lower), `peak2_intensity`, and the
    same match fields; empty with `--mode precursor_only`. Only sub-precursor
    peaks (`mz < precursor_mz - loss_tolerance_da`) participate, so residual
    precursor and supra-precursor peaks do not duplicate precursor losses or
    explain the precursor peak.
-   `explained_peaks[]`: `{"mz", "annotation"}` for every explained peak (for a
    pair, the lower peak). It is not specific to any candidate structure, and
    never contains the precursor or supra-precursor peaks.
-   `status`: always `"success"` (the file is only written on success); an empty
    `explained_peaks` then means no peak matched (coverage 0), not a failed run.
-   `precursor_mz`, `precursor_charge`, `loss_tolerance_da`, `mode`, and
    `computation_metadata` (`parameters_used` with all flag values except
    `--output`, `atlas_entries`, `atlas_sha256`).
-   Stdout: a small one-line JSON manifest (`status`, `skill`, `output_file`,
    `what_was_computed`, counts, `jq_hint`).

## Errors

Invalid input exits with code 2 and prints `ERROR_TYPE`, `WHAT_WAS_RECEIVED`,
`WHY_REJECTED` and `HOW_TO_FIX` to stderr; follow `HOW_TO_FIX` and do not retry
with altered values unless it says so. Error types: `INVALID_ARGUMENTS` (also an
empty `--output`, one ending in a path separator or naming a directory),
`INVALID_PRECURSOR_CHARGE` (charge 0, checked first; pass the real charge or ask
the user, do not assume one), `UNSUPPORTED_CHARGE_STATE` (|charge| >= 2; report
that multiply charged precursors cannot be evaluated, do not substitute a singly
charged ion), `INVALID_PRECURSOR_MZ`, `INVALID_LOSS_TOLERANCE_DA` (if the caller
gave the value, report it; do not substitute one), `MISSING_PEAKS_FILE`,
`INVALID_PEAKS_JSON`, `INVALID_PEAKS_SCHEMA`, `UNSUPPORTED_MS1_SPECTRUM`,
`EMPTY_PEAKS_LIST`, `UNSORTED_PEAKS_INPUT`.

A failure of the tool itself (unreadable atlas, an `--output` in a missing or
unwritable directory) exits with code 1 and prints the one-line JSON `{"status":
"tool_failure", "skill": "neutral-loss-lookup", "output_file": null, "error":
...}` to stdout; no partial or temporary output file is left behind.
