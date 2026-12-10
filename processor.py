#!/usr/bin/env python3
"""
Extract unique email addresses from Valant facesheet CSV exports, split them
into BCC-ready text files of N addresses each, then archive (or delete) the
source CSVs that were processed successfully.

Source CSVs that could not be read, were still being written, had no email
column, or yielded no valid addresses are left in place so nothing is lost
silently.

Stdout carries exactly one machine-readable line on success:

    SUCCESS|<unique_emails>|<csvs_processed>|<csvs_left_in_place>

Everything else (progress, warnings, errors) goes to stderr.

Exit codes: 0 success, 1 failure / nothing to do, 75 another run holds the lock.
"""

import argparse
import csv
import errno
import fcntl
import glob
import io
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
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
# "Email", "E-mail", "E mail", "Patient_Email", ...
EMAIL_HEADER_RE = re.compile(r"e[\s_-]?mail", re.IGNORECASE)

DEFAULT_CHUNK = 80
# Wait this long between first seeing a CSV and reading it; a file whose size,
# mtime or inode changes in between is still being downloaded and is skipped.
DEFAULT_SETTLE_SECONDS = 2.0
# utf-8-sig handles Valant's BOM; cp1252 covers Windows-saved files; latin-1
# never fails to decode, so it is the last resort (emails are ASCII anyway).
ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")

PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600

LOCK_NAME = ".pull_emails.lock"
# Present in the output dir only while the BCC set is being swapped; finding
# it at startup means the previous run was interrupted mid-swap.
INCOMPLETE_MARKER = ".write_in_progress"
TMP_PREFIX = ".tmp_"          # staged output dirs (output dir)
PARTIAL_PREFIX = ".partial_"  # cross-filesystem copies in flight (processed dir)

EX_LOCKED = 75  # EX_TEMPFAIL


class SourceChanged(Exception):
    """A source CSV changed (or was replaced) between snapshot and use."""


def log(msg: str) -> None:
    """Write a human-readable message to stderr (stdout is reserved)."""
    print(msg, file=sys.stderr)


def positive_int(value: str) -> int:
    """argparse type: an integer >= 1."""
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def non_negative_float(value: str) -> float:
    """argparse type: a finite float >= 0."""
    x = float(value)
    if not 0 <= x < float("inf"):
        raise argparse.ArgumentTypeError("must be a finite number >= 0")
    return x


def fingerprint(st: os.stat_result) -> tuple:
    """Identity + content-version of a file: (dev, inode, size, mtime_ns)."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def fsync_dir(path: str) -> None:
    """Flush directory entries (renames/creates/unlinks) in path to disk."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_source(path: str, expected: tuple) -> bytes:
    """
    Read a source CSV's bytes, refusing symlinks, and raise SourceChanged if
    the file is no longer the one snapshotted (still downloading, replaced,
    or truncated) before or during the read.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        data = f.read()
        st = os.fstat(f.fileno())
    if fingerprint(st) != expected or len(data) != st.st_size:
        raise SourceChanged("file changed while being read")
    if fingerprint(os.lstat(path)) != expected:
        raise SourceChanged("file was replaced while being read")
    return data


def decode(data: bytes) -> str:
    """Decode with the first encoding in ENCODINGS that succeeds."""
    for enc in ENCODINGS:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise AssertionError("latin-1 cannot fail")  # pragma: no cover


def unique_headers(header: list[str]) -> list[str]:
    """pandas-style column names: blanks -> 'Unnamed: i', dupes -> 'X.1'."""
    names: list[str] = []
    seen: set[str] = set()
    for i, h in enumerate(header):
        base = h if h.strip() else f"Unnamed: {i}"
        name, n = base, 1
        while name in seen:
            name, n = f"{base}.{n}", n + 1
        seen.add(name)
        names.append(name)
    return names


def parse_csv(text: str) -> tuple[pd.DataFrame, list[str]]:
    """
    Parse CSV text into (DataFrame of str cells, surplus_fields).

    - Every cell is a str ("" for blanks or for fields missing from short rows);
      there are never NaN/float cells.
    - Rows with more fields than the header keep their row; the surplus
      trailing fields are returned separately so callers can check them.
    - strict=True makes a quoted field cut off by EOF (a truncated download)
      raise csv.Error instead of being silently dropped or accepted.
    - Fully blank lines are skipped.
    """
    if not text.strip():
        raise ValueError("file is empty (download still in progress?)")
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), strict=True) if r]
    names = unique_headers(rows[0])
    width = len(names)
    body, surplus = [], []
    for r in rows[1:]:
        if len(r) > width:
            surplus.extend(r[width:])
        body.append((r + [""] * (width - len(r)))[:width])
    return pd.DataFrame(body, columns=names, dtype=object), surplus


def find_email_columns(df: pd.DataFrame) -> list:
    """
    Columns whose header looks like "email"/"e-mail"; failing that, any column
    with an "@" in its first 10 non-blank values.
    """
    cols = [c for c in df.columns if EMAIL_HEADER_RE.search(str(c))]
    if cols:
        return cols
    for c in df.columns:
        sample = [v for v in df[c] if v.strip()][:10]
        if any("@" in v for v in sample):
            cols.append(c)
    return cols


def parse_cell(cell: str) -> tuple[list[str], list[str]]:
    """
    Split one cell into (valid_emails, rejected_tokens).

    Rejected tokens are only those that contain "@" (likely typos worth
    fixing in the EHR); plain words are ignored.
    """
    valid, rejected = [], []
    for tok in CELL_SPLIT_RE.split(str(cell).strip().lower()):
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


def valid_in(cells) -> set[str]:
    """All valid addresses in an iterable of cells."""
    out: set[str] = set()
    for cell in cells:
        out.update(parse_cell(cell)[0])
    return out


def _chmod_quiet(path: str, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError as e:
        log(f"WARNING: could not restrict permissions on {path}: {e}")


def restrict_tree(path: str) -> None:
    """chmod a directory tree to owner-only (dirs 0700, files 0600)."""
    _chmod_quiet(path, PRIVATE_DIR)
    for root, dirs, files in os.walk(path):
        for d in dirs:
            p = os.path.join(root, d)
            if not os.path.islink(p):
                _chmod_quiet(p, PRIVATE_DIR)
        for f in files:
            p = os.path.join(root, f)
            if not os.path.islink(p):
                _chmod_quiet(p, PRIVATE_FILE)


def make_private_dir(path: str) -> None:
    """Create (if needed) an owner-only directory and tighten what's inside."""
    os.makedirs(path, mode=PRIVATE_DIR, exist_ok=True)
    restrict_tree(path)


def remove_stale(directory: str, prefix: str) -> None:
    """
    Remove leftovers named <prefix>* from a run that was killed before its
    cleanup ran. Only called while holding the run lock, so nothing live
    can match.
    """
    for p in glob.glob(os.path.join(glob.escape(directory), prefix + "*")):
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
            log(f"Removed leftover from an interrupted run: {os.path.basename(p)}")
        except OSError as e:
            log(f"WARNING: could not remove leftover {p}: {e}")


def utc_stamp(fmt: str) -> str:
    return datetime.now(timezone.utc).strftime(fmt)


def current_bcc_files(output_dir: str) -> list[str]:
    """Existing bcc_emails*.txt paths (regular files or links) in output_dir."""
    return glob.glob(os.path.join(glob.escape(output_dir), "bcc_emails*.txt"))


def read_current_set(output_dir: str) -> dict[str, bytes] | None:
    """{name: bytes} of the current BCC set, or None if any can't be read."""
    out = {}
    for p in current_bcc_files(output_dir):
        try:
            with open(p, "rb") as f:
                out[os.path.basename(p)] = f.read()
        except OSError:
            return None
    return out


def archive_old_files(output_dir: str, incomplete: bool) -> None:
    """
    Move existing bcc_emails*.txt into a new, uniquely named archive dir.
    incomplete=True means they are a partial set from an interrupted run;
    the archive dir name gets an _INCOMPLETE suffix so nobody mails from it.
    """
    old = current_bcc_files(output_dir)
    if not old:
        return

    suffix = "_INCOMPLETE" if incomplete else ""
    base = os.path.join(
        output_dir, f"archive_{utc_stamp('%Y-%m-%d_%H%M%S_UTC')}{suffix}"
    )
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
    fsync_dir(archive)
    if incomplete:
        log(
            f"WARNING: the previous run was interrupted while writing its BCC "
            f"files; that partial set is in {os.path.basename(archive)}/ "
            f"— do not mail from it."
        )


def write_chunks(emails: list[str], output_dir: str, chunk_size: int) -> int:
    """
    Write emails into bcc_emails<N>.txt files of chunk_size addresses.

    Files are staged and fsynced in a private temp dir on the same filesystem.
    If the result is byte-identical to the current set, nothing is touched
    (a retry after a crash doesn't create a duplicate archive). Otherwise a
    marker is written, the old set archived, the new set moved in, and the
    marker removed; a marker found at startup means the set on disk is
    partial. Returns the file count.
    """
    remove_stale(output_dir, TMP_PREFIX)
    marker = os.path.join(output_dir, INCOMPLETE_MARKER)
    interrupted = os.path.lexists(marker)

    tmp = tempfile.mkdtemp(dir=output_dir, prefix=TMP_PREFIX)
    try:
        staged: dict[str, bytes] = {}
        for n, i in enumerate(range(0, len(emails), chunk_size), start=1):
            name = f"bcc_emails{n}.txt"
            body = "; ".join(emails[i : i + chunk_size]).encode("utf-8")
            with open(os.path.join(tmp, name), "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            staged[name] = body

        if read_current_set(output_dir) == staged:
            if interrupted:
                os.remove(marker)
                fsync_dir(output_dir)
            log("BCC files unchanged since the last run; left as they are.")
            return len(staged)

        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, PRIVATE_FILE)
        os.fsync(fd)
        os.close(fd)
        fsync_dir(output_dir)

        archive_old_files(output_dir, incomplete=interrupted)

        for name in staged:
            os.replace(os.path.join(tmp, name), os.path.join(output_dir, name))
        fsync_dir(output_dir)

        os.remove(marker)
        fsync_dir(output_dir)
        return len(staged)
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


def move_private(src: str, dest: str) -> None:
    """
    Move a regular file to dest (which must not exist) as mode 0600.

    Same filesystem: atomic rename. Across filesystems: copy to a
    .partial_ name, fsync, rename into place, fsync the directory, and only
    then unlink the source, so a crash never leaves zero complete copies.
    """
    os.chmod(src, PRIVATE_FILE)  # caller verified src is not a symlink
    dest_dir = os.path.dirname(dest)
    try:
        os.rename(src, dest)
        fsync_dir(dest_dir)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise

    st = os.stat(src)
    part = os.path.join(dest_dir, PARTIAL_PREFIX + os.path.basename(dest))
    try:
        with open(src, "rb") as fi, open(part, "xb") as fo:
            shutil.copyfileobj(fi, fo)
            fo.flush()
            os.fsync(fo.fileno())
        os.chmod(part, PRIVATE_FILE)
        os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.rename(part, dest)
        fsync_dir(dest_dir)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    os.remove(src)


def dispose_sources(
    sources: list[tuple[str, tuple]], processed_dir: str, delete: bool
) -> int:
    """
    Delete, or move into processed_dir with a UTC timestamp suffix, each of
    the given (path, fingerprint) source CSVs. A file that no longer matches
    its fingerprint (re-downloaded or edited since it was read) is left in
    place. Never raises for per-file problems. Returns how many could NOT be
    disposed of.
    """
    if not delete:
        try:
            make_private_dir(processed_dir)
            remove_stale(processed_dir, PARTIAL_PREFIX)
        except OSError as e:
            log(f"WARNING: cannot use processed dir {processed_dir}: {e}")
            log("WARNING: all source CSVs left in place.")
            return len(sources)
    stamp = utc_stamp("%Y%m%d_%H%M%S_UTC")

    failures = 0
    for p, fp in sources:
        name = os.path.basename(p)
        try:
            if fingerprint(os.lstat(p)) != fp:
                raise SourceChanged("changed since it was read")
            if delete:
                os.remove(p)
                log(f"Deleted source: {name}")
            else:
                dest = unique_dest(processed_dir, os.path.splitext(name)[0], stamp)
                move_private(p, dest)
                log(f"Moved source: {name} -> {os.path.basename(dest)}")
        except (OSError, SourceChanged) as e:
            failures += 1
            log(f"WARNING: could not {'delete' if delete else 'move'} {name}: {e} — left in place.")
    return failures


def snapshot_sources(input_dir: str) -> tuple[list[tuple[str, tuple]], list[str]]:
    """
    List candidate CSVs as (path, fingerprint), plus symlinked CSVs, which
    are refused (moving/chmod-ing them would act on the link target).
    """
    found, links = [], []
    for p in sorted(glob.glob(os.path.join(glob.escape(input_dir), "*.[cC][sS][vV]"))):
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            links.append(p)
        elif stat.S_ISREG(st.st_mode):
            found.append((p, fingerprint(st)))
    return found, links


def extract(
    input_dir: str,
    output_dir: str,
    chunk_size: int,
    processed_dir: str,
    delete_original: bool,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
) -> int:
    """Run the whole pipeline. Returns the number of unique emails written."""
    csvs, links = snapshot_sources(input_dir)
    left: list[str] = []      # left in place for the user to look at
    for p in links:
        log(f"WARNING: {os.path.basename(p)} is a symlink — not read, left in place.")
        left.append(p)
    if not csvs:
        log(f"No CSV files found in {input_dir}.")
        sys.exit(1)

    if settle_seconds:
        time.sleep(settle_seconds)

    emails: set[str] = set()
    used: list[tuple[str, tuple]] = []  # contributed at least one address

    for path, fp in csvs:
        name = os.path.basename(path)
        try:
            df, surplus = parse_csv(decode(read_source(path, fp)))
        except SourceChanged as e:
            log(f"WARNING: {name}: {e} (still downloading?) — left in place; re-run when it's finished.")
            left.append(path)
            continue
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

        # Addresses outside the chosen columns are not used, but say so:
        # they usually mean a misaligned row or an unexpected header.
        for c in df.columns:
            if c in cols:
                continue
            extra = valid_in(df[c]) - found
            if extra:
                log(f"WARNING: {name}: column '{c}' holds {len(extra)} address(es) not in the email column(s); not used.")
        extra = valid_in(surplus) - found
        if extra:
            log(f"WARNING: {name}: {len(extra)} address(es) in fields beyond the header (misaligned rows?); not used.")

        if not found:
            log(f"WARNING: no valid addresses in {name} — left in place.")
            left.append(path)
            continue

        emails |= found
        used.append((path, fp))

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


def acquire_lock(input_dir: str) -> int:
    """
    Take an exclusive, non-blocking flock on <input>/.pull_emails.lock, so
    two runs (wrapper or direct) never race on archiving/moving. The lock
    is released by the kernel when the process exits, however it exits.
    """
    fd = os.open(
        os.path.join(input_dir, LOCK_NAME),
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        PRIVATE_FILE,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("ERROR: another pull_emails run is already in progress.")
        sys.exit(EX_LOCKED)
    return fd


def _exit_on_signal(signum, _frame) -> None:
    """Turn SIGTERM/SIGHUP into SystemExit so finally-blocks clean up."""
    raise SystemExit(128 + signum)


def main() -> None:
    # Output and archived CSVs contain PHI: never create group/world-readable files.
    os.umask(0o077)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _exit_on_signal)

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
    p.add_argument(
        "--settle-seconds",
        type=non_negative_float,
        default=DEFAULT_SETTLE_SECONDS,
        help="skip CSVs that change within this many seconds (unfinished downloads)",
    )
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

    acquire_lock(input_dir)
    extract(
        input_dir,
        output_dir,
        args.chunk_size,
        processed_dir,
        args.delete_original,
        args.settle_seconds,
    )


if __name__ == "__main__":
    main()
