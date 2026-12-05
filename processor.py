#!/usr/bin/env python3
"""
Extract unique email addresses from Valant facesheet CSV exports, split them
into BCC-ready text files of N addresses each, then archive (or delete) the
source CSVs that were processed successfully.

Source CSVs that could not be read, had no email column, or yielded no valid
addresses are left in place so nothing is lost silently.

Stdout carries exactly one machine-readable line on success:

    SUCCESS|<unique_emails>|<csvs_processed>|<csvs_left_in_place>

Everything else (progress, warnings, errors) goes to stderr.
"""

import argparse
import glob
import os
import re
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd

# Applied to lowercased tokens with fullmatch(). Requires a dotted domain with
# an alphabetic TLD of 2+ chars, which rejects junk like "a@b.c" or "user@1.2"
# while still accepting real single-character local parts ("j@gmail.com").
EMAIL_RE = re.compile(
    r"[a-z0-9._%+-]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.[a-z]{2,}"
)
# A single cell may hold several addresses ("a@x.com; b@y.com").
CELL_SPLIT_RE = re.compile(r"[;,\s]+")
TOKEN_STRIP = "<>\"'()[]"

DEFAULT_CHUNK = 80
# utf-8-sig handles Valant's BOM; cp1252 covers Windows-saved files; latin-1
# never fails to decode, so it is the last resort (emails are ASCII anyway).
ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")

PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600


def log(msg: str) -> None:
    """Write a human-readable message to stderr (stdout is reserved)."""
    print(msg, file=sys.stderr)


def positive_int(value: str) -> int:
    """argparse type: an integer >= 1."""
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def read_csv(path: str) -> pd.DataFrame:
    """
    Read a CSV with every cell as a string ("" for blanks).

    Tries each encoding in ENCODINGS. A ParserError (rows with more fields than
    the header) falls back to the python engine, which keeps those rows and
    drops only the surplus trailing fields (pandas emits a ParserWarning that
    says "Skipping line", but the row itself is retained).

    index_col=False stops pandas from silently treating surplus leading fields
    as an index, which would shift every column one place to the right.
    """
    opts = {"dtype": str, "keep_default_na": False, "index_col": False}
    last_err: Exception | None = None
    for enc in ENCODINGS:
        try:
            try:
                return pd.read_csv(path, engine="c", encoding=enc, **opts)
            except pd.errors.ParserError:
                return pd.read_csv(
                    path,
                    engine="python",
                    encoding=enc,
                    on_bad_lines=lambda fields: fields,
                    **opts,
                )
        except UnicodeDecodeError as e:
            last_err = e
    assert last_err is not None
    raise last_err


def find_email_columns(df: pd.DataFrame) -> list:
    """
    Columns whose header contains "email"; failing that, any column with an
    "@" in its first 10 non-blank values.
    """
    cols = [c for c in df.columns if "email" in str(c).lower()]
    if cols:
        return cols
    for c in df.columns:
        sample = df[c][df[c].str.strip() != ""].head(10)
        if sample.str.contains("@", regex=False).any():
            cols.append(c)
    return cols


def parse_cell(cell: str) -> tuple[list[str], list[str]]:
    """
    Split one cell into (valid_emails, rejected_tokens).

    Rejected tokens are only those that contain "@" (likely typos worth
    fixing in the EHR); plain words are ignored.
    """
    valid, rejected = [], []
    for tok in CELL_SPLIT_RE.split(cell.strip().lower()):
        tok = tok.strip(TOKEN_STRIP)
        if tok.startswith("mailto:"):
            tok = tok[len("mailto:"):]
        if not tok:
            continue
        if EMAIL_RE.fullmatch(tok):
            valid.append(tok)
        elif "@" in tok:
            rejected.append(tok)
    return valid, rejected


def restrict_tree(path: str) -> None:
    """chmod a directory tree to owner-only (dirs 0700, files 0600)."""
    os.chmod(path, PRIVATE_DIR)
    for root, dirs, files in os.walk(path):
        for d in dirs:
            p = os.path.join(root, d)
            if not os.path.islink(p):
                os.chmod(p, PRIVATE_DIR)
        for f in files:
            p = os.path.join(root, f)
            if not os.path.islink(p):
                os.chmod(p, PRIVATE_FILE)


def make_private_dir(path: str) -> None:
    """Create (if needed) an owner-only directory and tighten what's inside."""
    os.makedirs(path, mode=PRIVATE_DIR, exist_ok=True)
    restrict_tree(path)


def utc_stamp(fmt: str) -> str:
    return datetime.now(timezone.utc).strftime(fmt)


def archive_old_files(output_dir: str) -> None:
    """Move existing bcc_emails*.txt into a new, uniquely named archive dir."""
    old = glob.glob(os.path.join(output_dir, "bcc_emails*.txt"))
    if not old:
        return

    base = os.path.join(output_dir, f"archive_{utc_stamp('%Y-%m-%d_%H%M%S_UTC')}")
    archive, n = base, 1
    while True:
        try:
            os.mkdir(archive, PRIVATE_DIR)
            break
        except FileExistsError:
            archive, n = f"{base}_{n}", n + 1

    for f in old:
        os.replace(f, os.path.join(archive, os.path.basename(f)))
        log(f"Archived: {os.path.basename(f)} -> {os.path.basename(archive)}/")


def write_chunks(emails: list[str], output_dir: str, chunk_size: int) -> int:
    """
    Write emails into bcc_emails<N>.txt files of chunk_size addresses.

    Files are staged in a private temp dir on the same filesystem, the old
    set is archived, then the new set is moved in. Returns the file count.
    """
    tmp = tempfile.mkdtemp(dir=output_dir, prefix=".tmp_")
    try:
        names = []
        for n, i in enumerate(range(0, len(emails), chunk_size), start=1):
            name = f"bcc_emails{n}.txt"
            with open(os.path.join(tmp, name), "w", encoding="utf-8") as f:
                f.write("; ".join(emails[i : i + chunk_size]))
            names.append(name)

        archive_old_files(output_dir)

        for name in names:
            os.replace(os.path.join(tmp, name), os.path.join(output_dir, name))
        return len(names)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def unique_dest(directory: str, stem: str, stamp: str) -> str:
    """First non-existing <stem>_<stamp>[_N].csv path in directory."""
    dest = os.path.join(directory, f"{stem}_{stamp}.csv")
    n = 1
    while os.path.lexists(dest):
        dest = os.path.join(directory, f"{stem}_{stamp}_{n}.csv")
        n += 1
    return dest


def dispose_sources(paths: list[str], processed_dir: str, delete: bool) -> int:
    """
    Delete, or move into processed_dir with a UTC timestamp suffix, each of
    the given source CSVs. Returns how many could NOT be disposed of.
    """
    failures = 0
    if not delete:
        make_private_dir(processed_dir)
    stamp = utc_stamp("%Y%m%d_%H%M%S_UTC")

    for p in paths:
        name = os.path.basename(p)
        try:
            if delete:
                os.remove(p)
                log(f"Deleted source: {name}")
            else:
                dest = unique_dest(processed_dir, os.path.splitext(name)[0], stamp)
                shutil.move(p, dest)
                os.chmod(dest, PRIVATE_FILE)  # mv keeps the download's 0644
                log(f"Moved source: {name} -> {os.path.basename(dest)}")
        except OSError as e:
            failures += 1
            log(f"WARNING: could not {'delete' if delete else 'move'} {name}: {e}")
    return failures


def extract(
    input_dir: str,
    output_dir: str,
    chunk_size: int,
    processed_dir: str,
    delete_original: bool,
) -> int:
    """Run the whole pipeline. Returns the number of unique emails written."""
    csvs = sorted(
        p
        for p in glob.glob(os.path.join(input_dir, "*.[cC][sS][vV]"))
        if os.path.isfile(p)
    )
    if not csvs:
        log(f"No CSV files found in {input_dir}.")
        sys.exit(1)

    emails: set[str] = set()
    used: list[str] = []      # contributed at least one address
    left: list[str] = []      # left in place for the user to look at

    for path in csvs:
        name = os.path.basename(path)
        try:
            df = read_csv(path)
        except Exception as e:  # noqa: BLE001 - report and keep going
            log(f"ERROR: could not read {name}: {e} — left in place.")
            left.append(path)
            continue

        cols = find_email_columns(df)
        if not cols:
            log(f"WARNING: no email column in {name} — left in place.")
            left.append(path)
            continue
        log(f"{name}: {len(df)} rows, using column(s): {', '.join(map(str, cols))}")

        found: set[str] = set()
        rejected: list[str] = []
        for c in cols:
            for cell in df[c]:
                ok, bad = parse_cell(cell)
                found.update(ok)
                rejected.extend(bad)

        if rejected:
            log(f"WARNING: {name}: {len(rejected)} malformed address(es) skipped:")
            for r in sorted(set(rejected)):
                log(f"    {r}")

        if not found:
            log(f"WARNING: no valid addresses in {name} — left in place.")
            left.append(path)
            continue

        emails |= found
        used.append(path)

    if not emails:
        log("No valid email addresses found in any CSV. Nothing written.")
        sys.exit(1)

    sorted_emails = sorted(emails)
    make_private_dir(output_dir)
    n_files = write_chunks(sorted_emails, output_dir, chunk_size)
    log(f"Wrote {n_files} file(s) of up to {chunk_size} addresses to {output_dir}")

    failed = dispose_sources(used, processed_dir, delete_original)

    print(f"SUCCESS|{len(sorted_emails)}|{len(used) - failed}|{len(left) + failed}")
    return len(sorted_emails)


def main() -> None:
    # Output and archived CSVs contain PHI: never create group/world-readable files.
    os.umask(0o077)

    p = argparse.ArgumentParser(description="Chunk emails from Valant facesheet CSVs.")
    p.add_argument("--input", default="~/emailpuller", help="dir holding the CSVs")
    p.add_argument("--output", default="~/Desktop/emailpuller", help="dir for bcc files")
    p.add_argument(
        "--processed-dir",
        default=None,
        help="where processed CSVs are moved (default: <input>/processed)",
    )
    p.add_argument(
        "--delete-original",
        action="store_true",
        help="delete processed CSVs instead of moving them",
    )
    p.add_argument("--chunk-size", type=positive_int, default=DEFAULT_CHUNK)
    args = p.parse_args()

    input_dir = os.path.expanduser(args.input)
    output_dir = os.path.expanduser(args.output)
    processed_dir = os.path.expanduser(
        args.processed_dir or os.path.join(input_dir, "processed")
    )

    if not os.path.isdir(input_dir):
        log(f"Input directory does not exist: {input_dir}")
        sys.exit(1)
    # Facesheets are full of PHI: keep the drop folder owner-only too.
    if stat.S_IMODE(os.stat(input_dir).st_mode) & 0o077:
        os.chmod(input_dir, PRIVATE_DIR)

    extract(input_dir, output_dir, args.chunk_size, processed_dir, args.delete_original)


if __name__ == "__main__":
    main()
