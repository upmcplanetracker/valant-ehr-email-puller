#!/bin/bash
# Wrapper for processor.py: extracts BCC email lists from Valant facesheet CSVs.
# processor.py decides which source CSVs were processed successfully and only
# moves/deletes those; anything it couldn't use is left in place.
set -euo pipefail
umask 077   # outputs contain PHI: owner-only

usage() {
    echo "Usage: ${BASH_SOURCE[0]:-$0} [--delete-original] [--chunk-size N]" >&2
}

DELETE_ORIGINAL=false
CHUNK_SIZE=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --delete-original)
            DELETE_ORIGINAL=true
            shift
            ;;
        --chunk-size)
            [[ $# -ge 2 && "$2" =~ ^[1-9][0-9]*$ ]] || { echo "--chunk-size needs a positive integer" >&2; exit 1; }
            CHUNK_SIZE="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage
            exit 1
            ;;
    esac
done

INPUT_DIR="$HOME/emailpuller"
VENV_PYTHON="$INPUT_DIR/venv/bin/python3"
SCRIPT="$INPUT_DIR/processor.py"
OUTPUT_DIR="$HOME/Desktop/emailpuller"
PROCESSED_DIR="$INPUT_DIR/processed"

if [[ ! -x "$VENV_PYTHON" ]]; then
    echo "ERROR: Python virtual environment not found at $VENV_PYTHON" >&2
    exit 1
fi
if [[ ! -f "$SCRIPT" ]]; then
    echo "ERROR: processor.py not found at $SCRIPT" >&2
    exit 1
fi

PY_ARGS=(--input "$INPUT_DIR" --output "$OUTPUT_DIR" --processed-dir "$PROCESSED_DIR")
$DELETE_ORIGINAL && PY_ARGS+=(--delete-original)
[[ -n "$CHUNK_SIZE" ]] && PY_ARGS+=(--chunk-size "$CHUNK_SIZE")

# Capture stdout only; stderr (progress/warnings) goes straight to the terminal.
# -I (isolated mode) keeps Python from importing stray modules out of
# ~/emailpuller, which doubles as a download drop folder.
# processor.py takes the single-run lock itself (so direct runs are covered
# too) and exits 75 if another run holds it.
PYTHON_EXIT=0
RAW_OUTPUT=$("$VENV_PYTHON" -I "$SCRIPT" "${PY_ARGS[@]}") || PYTHON_EXIT=$?

if [[ $PYTHON_EXIT -eq 75 ]]; then
    echo "Another pull_emails run is in progress. Run this again when it has finished." >&2
    exit 1
fi
if [[ $PYTHON_EXIT -ne 0 ]]; then
    # Sources are only moved/deleted after the BCC files are fully written. If
    # the run stopped between the two, processor.py's journal lets the next run
    # finish moving/deleting them instead of treating the rest as new input.
    echo "Python script failed with exit code $PYTHON_EXIT. Check the messages above;" >&2
    echo "any source CSV not listed as moved/deleted is still in $INPUT_DIR. It is safe to run this again." >&2
    exit 1
fi

SUCCESS_LINE=$(grep -m1 '^SUCCESS|' <<<"$RAW_OUTPUT" || true)
if [[ -z "$SUCCESS_LINE" ]]; then
    echo "Extraction failed: no SUCCESS marker found in output." >&2
    echo "Raw output:" >&2
    echo "$RAW_OUTPUT" >&2
    exit 1
fi

IFS='|' read -r _ TOTAL_EMAILS PROCESSED LEFT <<<"$SUCCESS_LINE"
for v in TOTAL_EMAILS PROCESSED LEFT; do
    if ! [[ "${!v:-}" =~ ^[0-9]+$ ]]; then
        echo "ERROR: malformed SUCCESS line: '$SUCCESS_LINE'" >&2
        exit 1
    fi
done

echo "------------------------------------------"
echo "Extraction complete!"
echo "Total Unique Emails Found: $TOTAL_EMAILS"
echo "Files created in $OUTPUT_DIR"
if $DELETE_ORIGINAL; then
    echo "Source CSVs deleted: $PROCESSED"
else
    echo "Source CSVs moved to $PROCESSED_DIR: $PROCESSED"
fi
if [[ "$LEFT" -gt 0 ]]; then
    echo "WARNING: $LEFT CSV file(s) were NOT used and remain in $INPUT_DIR — see messages above." >&2
fi
echo "------------------------------------------"
