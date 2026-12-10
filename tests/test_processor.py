"""
Boundary tests for processor.py: malformed/truncated/changing input CSVs,
interrupted output swaps, retries, cross-filesystem moves, and locking.

Run: python3 -m pytest -q tests/
"""

import errno
import fcntl
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import processor as P  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "processor.py")


@pytest.fixture
def dirs(tmp_path):
    """input/, output/ and processed/ paths under a fresh tmp dir."""
    d = {k: tmp_path / k for k in ("input", "output", "processed")}
    d["input"].mkdir()
    return d


def run(dirs, delete=False):
    """Run extract() in-process with settle disabled."""
    return P.extract(
        str(dirs["input"]), str(dirs["output"]), 80, str(dirs["processed"]),
        delete, settle_seconds=0,
    )


def bcc(dirs):
    """Contents of every bcc_emails*.txt in output/, by name."""
    return {
        p.name: p.read_text()
        for p in sorted(dirs["output"].glob("bcc_emails*.txt"))
    }


# --- input parsing -----------------------------------------------------------

def test_short_rows_do_not_crash_and_surplus_rows_are_kept(dirs):
    (dirs["input"] / "a.csv").write_text(
        "Name,Email,Phone\na,a@x.com,1\nb\nc,c@y.com,3,extra\n"
    )
    assert run(dirs) == 2
    assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com; c@y.com"}


def test_truncated_quoted_field_is_left_in_place(dirs, capsys):
    src = dirs["input"] / "t.csv"
    src.write_text('Name,Email\na,a@x.com\nb,"bob@y.co')
    with pytest.raises(SystemExit):
        run(dirs, delete=True)
    assert src.exists()
    assert "could not read t.csv" in capsys.readouterr().err


def test_empty_file_is_left_in_place(dirs):
    src = dirs["input"] / "e.csv"
    src.write_text("")
    with pytest.raises(SystemExit):
        run(dirs, delete=True)
    assert src.exists()


def test_symlinked_csv_is_refused(dirs, tmp_path):
    target = tmp_path / "elsewhere.csv"
    target.write_text("Email\nz@z.com\n")
    os.chmod(target, 0o644)
    (dirs["input"] / "link.csv").symlink_to(target)
    (dirs["input"] / "real.csv").write_text("Email\na@x.com\n")
    run(dirs)
    assert (dirs["input"] / "link.csv").is_symlink()
    assert os.stat(target).st_mode & 0o777 == 0o644
    assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com"}


def test_file_changing_during_settle_is_left_in_place(dirs, monkeypatch):
    src = dirs["input"] / "d.csv"
    src.write_text("Email\na@x.com\n")
    (dirs["input"] / "ok.csv").write_text("Email\nb@x.com\n")

    def grow(_secs):
        with open(src, "a") as f:
            f.write("c@x.com\n")

    monkeypatch.setattr(P.time, "sleep", grow)
    P.extract(str(dirs["input"]), str(dirs["output"]), 80,
              str(dirs["processed"]), True, settle_seconds=1)
    assert src.exists()
    assert bcc(dirs) == {"bcc_emails1.txt": "b@x.com"}


def test_file_replaced_before_dispose_is_left_in_place(dirs, monkeypatch):
    src = dirs["input"] / "r.csv"
    src.write_text("Email\na@x.com\n")
    real = P.write_chunks

    def replace_then_write(*a):
        tmp = dirs["input"] / "new.tmp"
        tmp.write_text("Email\na@x.com\nnew@x.com\n")
        os.replace(tmp, src)
        return real(*a)

    monkeypatch.setattr(P, "write_chunks", replace_then_write)
    run(dirs, delete=True)
    assert "new@x.com" in src.read_text()


def test_hyphenated_header_and_unused_column_warning(dirs, capsys):
    (dirs["input"] / "h.csv").write_text(
        "Name,E-mail Address,Notes\na,a@x.com,b@x.com\n"
    )
    run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com"}
    assert "column 'Notes' holds 1 address(es)" in capsys.readouterr().err


def test_input_dir_with_glob_metacharacters(tmp_path):
    d = {k: tmp_path / f"[x]{k}" for k in ("input", "output", "processed")}
    d["input"].mkdir()
    (d["input"] / "a.csv").write_text("Email\na@x.com\n")
    assert run(d) == 1


# --- output swap / retries ---------------------------------------------------

def test_identical_rerun_does_not_create_duplicate_archive(dirs):
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    assert not list(dirs["output"].glob("archive_*"))


def test_interrupted_swap_is_archived_as_incomplete(dirs):
    dirs["output"].mkdir(mode=0o700)
    (dirs["output"] / "bcc_emails1.txt").write_text("partial@x.com")
    (dirs["output"] / P.INCOMPLETE_MARKER).write_text("")
    (dirs["output"] / ".tmp_stale").mkdir()
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    archives = list(dirs["output"].glob("archive_*_INCOMPLETE*"))
    assert len(archives) == 1
    assert not (dirs["output"] / P.INCOMPLETE_MARKER).exists()
    assert not (dirs["output"] / ".tmp_stale").exists()
    assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com"}


def test_marker_cleared_when_set_already_complete(dirs):
    dirs["output"].mkdir(mode=0o700)
    (dirs["output"] / "bcc_emails1.txt").write_text("a@x.com")
    (dirs["output"] / P.INCOMPLETE_MARKER).write_text("")
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    assert not (dirs["output"] / P.INCOMPLETE_MARKER).exists()
    assert not list(dirs["output"].glob("archive_*"))


def test_write_failure_keeps_old_set_and_sources(dirs, monkeypatch):
    dirs["output"].mkdir(mode=0o700)
    (dirs["output"] / "bcc_emails1.txt").write_text("old@x.com")
    src = dirs["input"] / "a.csv"
    src.write_text("Email\na@x.com\n")

    def boom(_fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(P.os, "fsync", boom)
    with pytest.raises(OSError):
        run(dirs, delete=True)
    assert src.exists()
    assert bcc(dirs) == {"bcc_emails1.txt": "old@x.com"}
    assert not list(dirs["output"].glob(".tmp_*"))


# --- disposal ----------------------------------------------------------------

def test_cross_device_move_copies_then_unlinks(dirs, monkeypatch):
    src = dirs["input"] / "a.csv"
    src.write_text("Email\na@x.com\n")
    dirs["processed"].mkdir()
    (dirs["processed"] / ".partial_stale.csv").write_text("x")
    real_rename = os.rename

    def exdev(a, b):
        if str(a) == str(src):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_rename(a, b)

    monkeypatch.setattr(P.os, "rename", exdev)
    run(dirs)
    moved = list(dirs["processed"].glob("a_*.csv"))
    assert not src.exists() and len(moved) == 1
    assert moved[0].read_text() == "Email\na@x.com\n"
    assert os.stat(moved[0]).st_mode & 0o777 == 0o600
    assert not list(dirs["processed"].glob(".partial_*"))


def test_unusable_processed_dir_leaves_sources(dirs, capsys):
    dirs["processed"].write_text("not a dir")
    src = dirs["input"] / "a.csv"
    src.write_text("Email\na@x.com\n")
    run(dirs)
    assert src.exists()
    assert "SUCCESS|1|0|1" in capsys.readouterr().out


# --- locking -----------------------------------------------------------------

def test_lock_contention_exits_75(dirs):
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    fd = os.open(dirs["input"] / P.LOCK_NAME, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        r = subprocess.run(
            [sys.executable, "-I", SCRIPT, "--input", str(dirs["input"]),
             "--output", str(dirs["output"]), "--settle-seconds", "0"],
            capture_output=True, text=True,
        )
    finally:
        os.close(fd)
    assert r.returncode == P.EX_LOCKED
    assert (dirs["input"] / "a.csv").exists()
