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
import codecs
import contextlib
import csv
import errno
import fcntl
import glob
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Iterator, NamedTuple

try:
    import pandas as pd
except ImportError as e:
    # Typical after an OS upgrade: the venv still points at the system python3,
    # which is now a newer version with an empty site-packages.
    sys.exit(
        f"ERROR: cannot import pandas ({e}). Nothing was changed. If the system "
        f"Python was upgraded, recreate the venv (README, Setup step 2)."
    )

# Applied to lowercased tokens with fullmatch(). Requires a dotted domain with
# an alphabetic TLD of 2+ chars, which rejects junk like "a@b.c" or "user@1.2"
# while still accepting real single-character local parts ("j@gmail.com") and
# apostrophes ("o'brien@x.com"). Leading, trailing or doubled dots in the local
# part are rejected: mail clients refuse them.
EMAIL_RE = re.compile(
    r"[a-z0-9_%+&'-]+(?:\.[a-z0-9_%+&'-]+)*@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.[a-z]{2,}"
)
# A single cell may hold several addresses ("a@x.com; b@y.com").
CELL_SPLIT_RE = re.compile(r"[;,\s]+")
TOKEN_STRIP = "<>\"'()[]"
# One bare word, a space, then an address: "john smith@x.com" may be a typo for
# john.smith@x.com, in which case smith@x.com is somebody else.
SPLIT_LOCAL_RE = re.compile(r"(?:^|[;,])\s*[^\s;,<>@]*[^\s;,<>@:]\s+[^\s;,<>@]+@")
# "Email", "E-mail", "E mail", "Patient_Email", ...
EMAIL_HEADER_RE = re.compile(r"e[\s_-]?mail", re.IGNORECASE)

DEFAULT_CHUNK = 80
# Wait this long between first seeing a CSV and reading it; a file whose size,
# mtime or inode changes in between is still being downloaded and is skipped.
DEFAULT_SETTLE_SECONDS = 2.0
# utf-8-sig handles Valant's BOM; cp1252 covers Windows-saved files; latin-1
# never fails to decode, so it is the last resort (emails are ASCII anyway).
ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")
# Warn when more than this fraction of the previous set's addresses is gone from
# the new one: a CSV cut off exactly at a row boundary looks valid otherwise, and
# so does a set built only from the CSV that an earlier run had to skip.
DROPPED_WARN_RATIO = 0.1

PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600

LOCK_NAME = ".pull_emails.lock"
# Present in the output dir only while the BCC set is being swapped; finding
# it at startup means the previous run was interrupted mid-swap. The name is
# visible so nobody mails from a partial set before the next run.
INCOMPLETE_MARKER = "DO_NOT_SEND_incomplete.txt"
LEGACY_MARKER = ".write_in_progress"  # name used by earlier versions
MARKER_TEXT = (
    b"The BCC files in this folder are being replaced, or the run replacing\n"
    b"them was interrupted. Do not mail from them. Run pull_emails.sh again.\n"
)
# Present in the input dir from the moment a BCC set is complete until every
# CSV it came from has been moved/deleted. See finish_interrupted_run().
JOURNAL_NAME = ".pull_emails.journal"
TMP_PREFIX = ".tmp_"          # staged output dirs (output dir)
PARTIAL_PREFIX = ".partial_"  # cross-filesystem copies in flight (processed dir)

EX_LOCKED = 75  # EX_TEMPFAIL


class SourceChanged(Exception):
    """A source CSV changed (or was replaced) between snapshot and use."""


class Source(NamedTuple):
    """A CSV whose addresses are in the current BCC set."""

    path: str
    fp: tuple     # fingerprint() when it was read
    sha256: str   # of the bytes that were read


def log(msg: str) -> None:
    """
    Write a human-readable message to stderr (stdout is reserved). A closed
    terminal or pipe is ignored: losing a message must not abort a file swap.
    """
    try:
        print(msg, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def sha256(data: bytes) -> str:
    """Hex SHA-256 of data."""
    return hashlib.sha256(data).hexdigest()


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
    """
    Flush directory entries (renames/creates/unlinks) in path to disk.
    Filesystems that don't support this (some FUSE/SMB mounts) are tolerated.
    """
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOTSUP, errno.ENOSYS):
            raise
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
    """Decode UTF-16 if it has a BOM, else the first of ENCODINGS that succeeds."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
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


def parse_csv(text: str) -> tuple[pd.DataFrame, list[str], bool]:
    """
    Parse CSV text into (DataFrame of str cells, surplus_fields, unterminated).

    - Every cell is a str ("" for blanks or for fields missing from short rows);
      there are never NaN/float cells.
    - Rows with more fields than the header keep their row; the surplus
      trailing fields are returned separately so callers can check them.
    - strict=True makes a quoted field cut off by EOF (a truncated download)
      raise csv.Error instead of being silently dropped or accepted.
    - No newline after the last row means the file may be cut off. It is an
      error if that row is short, or if its last field is an unquoted address
      ("bob@y.co" may be a clipped "bob@y.com"); otherwise unterminated
      is returned as True for the caller to warn about.
    - Fully blank lines are skipped.
    - NUL characters are an error: they are what a lost disk block or a
      preallocated, unfinished download leaves behind. Python >= 3.11 would
      accept them and silently merge every row they replaced into one.
    """
    if not text.strip():
        raise ValueError("file is empty (download still in progress?)")
    if "\0" in text:
        raise ValueError("contains NUL characters (damaged or incomplete file); download it again")
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), strict=True) if r]
    names = unique_headers(rows[0])
    width = len(names)
    unterminated = False
    if len(rows) > 1 and not text.endswith(("\n", "\r")):
        if len(rows[-1]) < width:
            raise ValueError("cut off in the middle of the last row (incomplete download?)")
        if "@" in rows[-1][-1] and not text.endswith('"'):
            raise ValueError(
                "ends in an address with no newline after it, so the address may "
                "be cut short; if the file is complete, add a final newline"
            )
        unterminated = True
    body, surplus = [], []
    for r in rows[1:]:
        if len(r) > width:
            surplus.extend(r[width:])
        body.append((r + [""] * (width - len(r)))[:width])
    return pd.DataFrame(body, columns=names, dtype=object), surplus, unterminated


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
    """chmod, but only if needed; warn instead of failing."""
    try:
        if stat.S_IMODE(os.stat(path).st_mode) != mode:
            os.chmod(path, mode)
    except OSError as e:
        log(f"WARNING: could not restrict permissions on {path}: {e}")


def make_private_dir(path: str, own_patterns: tuple[str, ...]) -> None:
    """
    Create (if needed) an owner-only directory, and make owner-only the entries
    matching own_patterns plus the files directly inside matching directories.
    Anything else in there isn't ours (think --output ~/Desktop) and is not
    touched.
    """
    os.makedirs(path, mode=PRIVATE_DIR, exist_ok=True)
    _chmod_quiet(path, PRIVATE_DIR)
    for pattern in own_patterns:
        for p in glob.glob(os.path.join(glob.escape(path), pattern)):
            if os.path.islink(p):
                continue
            if not os.path.isdir(p):
                _chmod_quiet(p, PRIVATE_FILE)
                continue
            _chmod_quiet(p, PRIVATE_DIR)
            for f in glob.glob(os.path.join(glob.escape(p), "*")):
                if os.path.isfile(f) and not os.path.islink(f):
                    _chmod_quiet(f, PRIVATE_FILE)


def remove_stale(directory: str, prefix: str) -> None:
    """
    Remove leftovers named <prefix>* from a run that was killed before its
    cleanup ran. Only called while holding directory's lock, so nothing
    live can match.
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


def write_durably(tmp: str, dest: str, data: bytes) -> None:
    """Write data to tmp, fsync it, rename it over dest, fsync dest's directory."""
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, dest)
    fsync_dir(os.path.dirname(dest))


def archive_old_files(output_dir: str, incomplete: bool) -> None:
    """
    Move existing bcc_emails*.txt into a new, uniquely named archive dir.
    incomplete=True means they are a partial set from an interrupted run;
    the archive dir name gets an _INCOMPLETE suffix so nobody mails from it.
    A complete set also carries that suffix until its last file has arrived,
    so an archive split by an interruption is never mistaken for a full one.
    """
    old = current_bcc_files(output_dir)
    if not old:
        return

    base = os.path.join(output_dir, f"archive_{utc_stamp('%Y-%m-%d_%H%M%S_UTC')}")
    final, n = base, 1
    while os.path.lexists(final) or os.path.lexists(final + "_INCOMPLETE"):
        final, n = f"{base}_{n}", n + 1
    archive = final + "_INCOMPLETE"
    os.mkdir(archive, PRIVATE_DIR)

    for f in old:
        os.replace(f, os.path.join(archive, os.path.basename(f)))
    fsync_dir(archive)
    if not incomplete:
        os.rename(archive, final)
        archive = final
    log(f"Archived {len(old)} previous BCC file(s) to {os.path.basename(archive)}/")
    if incomplete:
        log(
            f"WARNING: the previous run was interrupted while writing its BCC "
            f"files; that partial set is in {os.path.basename(archive)}/ "
            f"— do not mail from it."
        )


def compare_with_previous(emails: list[str], previous: dict[str, bytes]) -> None:
    """Report additions/removals against the previous set; warn if many are gone."""
    old = set()
    for body in previous.values():
        old.update(a for a in body.decode("utf-8", "replace").split("; ") if a.strip())
    if not old:
        return
    new = set(emails)
    dropped = len(old - new)
    log(f"Compared with the previous set: {len(new - old)} added, {dropped} no longer present.")
    if dropped > DROPPED_WARN_RATIO * len(old):
        log(
            f"WARNING: {dropped} of the {len(old)} addresses in the previous set are not in the "
            f"new one ({len(new)}). If that is unexpected, the export may be incomplete, or the "
            f"previous set came from a different CSV; it is kept in the archive folder."
        )


def write_chunks(emails: list[str], output_dir: str, chunk_size: int) -> dict[str, bytes]:
    """
    Write emails into bcc_emails<N>.txt files of chunk_size addresses.

    Files are staged and fsynced in a private temp dir on the same filesystem.
    If the result is byte-identical to the current set, nothing is touched
    (a retry after a crash doesn't create a duplicate archive). Otherwise a
    marker is written, the old set archived, the new set moved in, and the
    marker removed; a marker found at startup means the set on disk is
    partial. Returns the set as {name: bytes}.
    """
    remove_stale(output_dir, TMP_PREFIX)
    marker = os.path.join(output_dir, INCOMPLETE_MARKER)
    legacy = os.path.join(output_dir, LEGACY_MARKER)
    interrupted = os.path.lexists(marker) or os.path.lexists(legacy)

    def clear_markers() -> None:
        for m in (marker, legacy):
            with contextlib.suppress(FileNotFoundError):
                os.remove(m)
        fsync_dir(output_dir)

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

        current = read_current_set(output_dir)
        if current == staged:
            if interrupted:
                clear_markers()
            log("BCC files unchanged since the last run; left as they are.")
            return staged
        if current and not interrupted:
            compare_with_previous(emails, current)

        # Written in full first, then renamed: running out of space here must
        # not leave a marker beside a set that is still complete.
        write_durably(os.path.join(tmp, INCOMPLETE_MARKER), marker, MARKER_TEXT)

        archive_old_files(output_dir, incomplete=interrupted)

        for name in staged:
            os.replace(os.path.join(tmp, name), os.path.join(output_dir, name))
        fsync_dir(output_dir)
        clear_markers()
        return staged
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def unique_dest(directory: str, stem: str, stamp: str, taken: set[str]) -> str:
    """
    First <stem>_<stamp>[_N].csv path in directory that neither exists nor is
    in taken. The stem is shortened so that the name, with PARTIAL_PREFIX and
    the suffix added, stays under the usual 255-byte limit.
    """
    stem = os.fsdecode(os.fsencode(stem)[:200])
    dest = os.path.join(directory, f"{stem}_{stamp}.csv")
    n = 1
    while os.path.lexists(dest) or dest in taken:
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
    _chmod_quiet(src, PRIVATE_FILE)  # caller verified src is not a symlink
    dest_dir = os.path.dirname(dest)
    try:
        os.rename(src, dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    else:
        fsync_dir(dest_dir)
        return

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


def write_journal(input_dir: str, journal: dict) -> None:
    """Atomically replace the journal in input_dir."""
    path = os.path.join(input_dir, JOURNAL_NAME)
    write_durably(path + ".tmp", path, json.dumps(journal).encode("ascii"))


def clear_journal(input_dir: str) -> None:
    """
    Remove the journal. The input dir is flushed first: if a source's removal
    were lost in a power cut after the journal was gone, that CSV would come
    back and be processed again on its own.
    """
    fsync_dir(input_dir)
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(input_dir, JOURNAL_NAME))
    fsync_dir(input_dir)


def read_journal(input_dir: str) -> dict | None:
    """The journal left by an interrupted run, or None if absent or unusable."""
    path = os.path.join(input_dir, JOURNAL_NAME)
    try:
        with open(path, "rb") as f:
            j = json.loads(f.read())
        if (
            j["version"] != 1
            or not isinstance(j["output_dir"], str)
            or not isinstance(j["emails"], int)
            or not j["bcc"]
            or not all(isinstance(h, str) for h in j["bcc"].values())
            or not all(
                os.path.basename(s["name"]) == s["name"] != ""
                and isinstance(s["sha256"], str)
                and isinstance(s["dest"], (str, type(None)))
                for s in j["sources"]
            )
        ):
            raise ValueError("unexpected contents")
        return j
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        log(f"WARNING: ignoring unreadable {JOURNAL_NAME}: {e}")
        return None


def holds_content(path: str | None, digest: str) -> bool:
    """True if path is a readable regular file whose SHA-256 is digest."""
    if path is None or os.path.islink(path) or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as f:
            return sha256(f.read()) == digest
    except OSError:
        return False


def dispose_sources(
    sources: list[Source],
    input_dir: str,
    processed_dir: str,
    delete: bool,
    journal: dict,
    done: list[dict] | None = None,
) -> tuple[int, int]:
    """
    Delete, or move into processed_dir with a UTC timestamp suffix, each source
    CSV. A file that no longer matches its fingerprint (re-downloaded or edited
    since it was read) is left in place. Per-file problems never raise.

    journal describes the BCC set these sources are in. It is written, with
    each source's destination, before the first one is touched, and removed
    once none is left to dispose of. done holds the journal entries of sources
    an earlier run already dealt with. Returns (failed, changed) counts.
    """
    with contextlib.ExitStack() as stack:
        usable = True
        if not delete:
            try:
                make_private_dir(processed_dir, ("*.[cC][sS][vV]",))
                stack.enter_context(dir_lock(processed_dir))
                remove_stale(processed_dir, PARTIAL_PREFIX)
            except OSError as e:
                usable = False
                log(f"WARNING: cannot use processed dir {processed_dir}: {e}")
                log("WARNING: all source CSVs left in place.")

        stamp = utc_stamp("%Y%m%d_%H%M%S_UTC")
        dests: list[str | None] = []
        for s in sources:
            stem = os.path.splitext(os.path.basename(s.path))[0]
            dests.append(
                None if delete or not usable
                else unique_dest(os.path.abspath(processed_dir), stem, stamp, set(filter(None, dests)))
            )
        journal["sources"] = (done or []) + [
            {"name": os.path.basename(s.path), "sha256": s.sha256, "dest": dest}
            for s, dest in zip(sources, dests)
        ]
        write_journal(input_dir, journal)
        if not usable:
            return len(sources), 0

        failed = changed = 0
        for s, dest in zip(sources, dests):
            name = os.path.basename(s.path)
            try:
                if fingerprint(os.lstat(s.path)) != s.fp:
                    changed += 1
                    log(f"WARNING: {name} changed since it was read — left in place for the next run.")
                    continue
            except FileNotFoundError:
                log(f"{name} is already gone from {input_dir}.")
                continue
            try:
                if dest is None:
                    os.remove(s.path)
                    log(f"Deleted source: {name}")
                else:
                    move_private(s.path, dest)
                    log(f"Moved source: {name} -> {os.path.basename(dest)}")
            except OSError as e:
                failed += 1
                log(f"WARNING: could not {'delete' if delete else 'move'} {name}: {e} — left in place.")
        if not failed:
            clear_journal(input_dir)
        return failed, changed


def finish_interrupted_run(
    input_dir: str, processed_dir: str, delete: bool
) -> tuple[int, int] | None:
    """
    If a previous run completed its BCC set but stopped before disposing of
    every CSV in it, dispose of the rest now. Treating them as new input would
    replace that complete set with one built from the leftovers only.

    Returns (addresses in that set, CSVs disposed of now), or None if there was
    nothing to finish. Exits 1 if a CSV still can't be moved/deleted.
    """
    journal = read_journal(input_dir)
    if journal is None:
        return None

    pending: list[Source] = []
    done: list[dict] = []
    finished_copies: list[str] = []
    for entry in journal["sources"]:
        path = os.path.join(input_dir, entry["name"])
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                continue
            digest = sha256(read_source(path, fingerprint(st)))
        except FileNotFoundError:
            done.append(entry)
            continue
        except SourceChanged:
            continue  # being replaced by a new download: ordinary input
        if digest != entry["sha256"]:
            continue  # a new export under the same name: ordinary input
        if holds_content(entry["dest"], digest):
            finished_copies.append(path)  # copied across filesystems, not yet unlinked
            done.append(entry)
        else:
            pending.append(Source(path, fingerprint(st), digest))

    out = journal["output_dir"]
    if not all(holds_content(os.path.join(out, n), h) for n, h in journal["bcc"].items()):
        if not pending and not finished_copies:
            clear_journal(input_dir)  # nothing left over, so nothing to mix up
            return None
        gone = [e for e in done if os.path.join(input_dir, e["name"]) not in finished_copies]
        if gone:
            log(
                f"WARNING: an earlier run was interrupted and its BCC set is no longer in {out}. "
                f"These CSVs were in it and will NOT be in the new set:"
            )
            for entry in gone:
                log(f"    {entry['name']} (now {entry['dest'] or 'deleted'})")
        return None

    log(f"Finishing an interrupted run; its BCC set in {out} is complete.")
    for path in finished_copies:
        os.remove(path)
        log(f"Removed source already copied to the processed dir: {os.path.basename(path)}")
    failed, _ = dispose_sources(pending, input_dir, processed_dir, delete, journal, done)
    if failed:
        log(
            f"ERROR: {failed} CSV(s) already in that set still can't be moved or deleted. "
            f"Fix the problem above, or move them out of {input_dir} yourself, then run again."
        )
        sys.exit(1)
    return journal["emails"], len(pending) + len(finished_copies)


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
    resumed = finish_interrupted_run(input_dir, processed_dir, delete_original)
    csvs, links = snapshot_sources(input_dir)
    left: list[str] = []      # left in place for the user to look at
    for p in links:
        log(f"WARNING: {os.path.basename(p)} is a symlink — not read, left in place.")
        left.append(p)
    if not csvs and resumed is not None:
        n_emails, n_sources = resumed
        print(f"SUCCESS|{n_emails}|{n_sources}|{len(left)}", flush=True)
        return n_emails
    if not csvs:
        log(f"No CSV files found in {input_dir}.")
        sys.exit(1)

    if settle_seconds:
        time.sleep(settle_seconds)

    emails: set[str] = set()
    used: list[Source] = []  # contributed at least one address

    for path, fp in csvs:
        name = os.path.basename(path)
        try:
            data = read_source(path, fp)
            df, surplus, unterminated = parse_csv(decode(data))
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
        if unterminated:
            log(f"WARNING: {name}: no newline after the last row; the file may be missing rows.")

        found: set[str] = set()
        rejected: list[str] = []
        suspect: set[str] = set()
        without = 0
        for row in zip(*(df[c] for c in cols)):
            row_has_address = False
            for cell in row:
                ok, bad = parse_cell(cell)
                found.update(ok)
                rejected.extend(bad)
                row_has_address = row_has_address or bool(ok)
                if ok and SPLIT_LOCAL_RE.search(cell):
                    suspect.add(cell.strip())
            without += not row_has_address

        if without:
            log(f"{name}: {without} row(s) have no usable address.")
        if suspect:
            log(f"WARNING: {name}: {len(suspect)} cell(s) have a word before the address; check for a stray space:")
            for cell in sorted(suspect):
                log(f"    {cell}")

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
        used.append(Source(path, fp, sha256(data)))

    if not emails:
        log("No valid email addresses found in any CSV. Nothing written.")
        sys.exit(1)

    sorted_emails = sorted(emails)
    make_private_dir(output_dir, ("bcc_emails*.txt", "archive_[0-9]*"))
    with dir_lock(output_dir):
        bcc = write_chunks(sorted_emails, output_dir, chunk_size)
        log(f"{len(bcc)} file(s) of up to {chunk_size} addresses are in {output_dir}")
        journal = {
            "version": 1,
            "output_dir": os.path.abspath(output_dir),
            "bcc": {n: sha256(body) for n, body in bcc.items()},
            "emails": len(sorted_emails),
        }
        failed, changed = dispose_sources(
            used, input_dir, processed_dir, delete_original, journal
        )

    remaining = failed + changed
    print(
        f"SUCCESS|{len(sorted_emails)}|{len(used) - remaining}|{len(left) + remaining}",
        flush=True,
    )
    return len(sorted_emails)


_held_locks: set[tuple[int, int]] = set()


@contextlib.contextmanager
def dir_lock(directory: str) -> Iterator[None]:
    """
    Hold an exclusive, non-blocking flock on <directory>/.pull_emails.lock, or
    exit EX_LOCKED. Input, output and processed dirs are each locked, because
    runs with different --input can still share the other two. Re-entrant, as
    they may also be the same directory. The kernel drops the lock when the
    process exits, however it exits.
    """
    fd = os.open(
        os.path.join(directory, LOCK_NAME),
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        PRIVATE_FILE,
    )
    st = os.fstat(fd)
    key = (st.st_dev, st.st_ino)
    try:
        if key in _held_locks:
            yield
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"ERROR: another pull_emails run is already using {directory}.")
            sys.exit(EX_LOCKED)
        _held_locks.add(key)
        try:
            yield
        finally:
            _held_locks.discard(key)
    finally:
        os.close(fd)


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
    if not args.delete_original and os.path.realpath(processed_dir) == os.path.realpath(input_dir):
        log("ERROR: --processed-dir must differ from --input, or every run would re-read the archived CSVs.")
        sys.exit(1)
    # Facesheets are full of PHI: keep the drop folder owner-only too.
    if stat.S_IMODE(os.stat(input_dir).st_mode) & 0o077:
        _chmod_quiet(input_dir, PRIVATE_DIR)

    try:
        with dir_lock(input_dir):
            extract(
                input_dir,
                output_dir,
                args.chunk_size,
                processed_dir,
                args.delete_original,
                args.settle_seconds,
            )
    except OSError as e:
        log(f"ERROR: {e}. Run again once that is fixed; it will pick up where this one stopped.")
        sys.exit(1)


if __name__ == "__main__":
    main()
