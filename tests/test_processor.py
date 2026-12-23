"""
Boundary tests for processor.py: malformed/truncated/changing input CSVs,
interrupted output swaps, retries, cross-filesystem moves, and locking.

Run: python3 -m pytest -q tests/
"""

import errno
import fcntl
import os
import shutil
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


# --- interrupted runs ----------------------------------------------------------

MUTATORS = ("replace", "rename", "remove", "mkdir", "fsync")


def run_killed_at(dirs, n, delete, cross_device):
    """
    Run extract() in a forked child that dies, with no cleanup, just before its
    n-th filesystem mutation. Returns True if it got that far.
    """
    pid = os.fork()
    if pid:
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    count = [0]

    def wrap(real, name):
        def f(a, *rest, **kw):
            count[0] += 1
            if count[0] == n:
                os._exit(9)
            if cross_device and name == "rename" and str(a).startswith(str(dirs["input"])):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(a, *rest, **kw)
        return f

    for m in MUTATORS:
        setattr(os, m, wrap(getattr(os, m), m))
    try:
        run(dirs, delete)
    except BaseException:
        os._exit(1)
    os._exit(0)


@pytest.mark.parametrize("delete,cross", [(False, False), (False, True), (True, False)])
def test_kill_at_every_step_then_rerun(tmp_path, delete, cross):
    """Wherever a run dies, one re-run converges with nothing lost or doubled."""
    old = {f"bcc_emails{i}.txt": f"old{i}@x.com" for i in (1, 2, 3)}
    n = 0
    while True:
        n += 1
        dirs = {k: tmp_path / str(n) / k for k in ("input", "output", "processed")}
        dirs["input"].mkdir(parents=True)
        dirs["output"].mkdir()
        for name, body in old.items():
            (dirs["output"] / name).write_text(body)
        for x in "abc":
            (dirs["input"] / f"{x}.csv").write_text(f"Email\n{x}@x.com\n")

        killed = run_killed_at(dirs, n, delete, cross)
        try:
            run(dirs, delete)
        except SystemExit:
            pass  # the first run had already finished everything

        assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com; b@x.com; c@x.com"}, n
        assert not list(dirs["input"].glob("*.csv")), n
        assert not (dirs["input"] / P.JOURNAL_NAME).exists(), n
        assert not (dirs["output"] / P.INCOMPLETE_MARKER).exists(), n
        moved = sorted(p.read_text() for p in dirs["processed"].glob("*.csv"))
        assert moved == ([] if delete else [f"Email\n{x}@x.com\n" for x in "abc"]), n
        archived = [p.read_text() for p in dirs["output"].glob("archive_*/*.txt")]
        assert set(old.values()) <= set(archived), n
        for a in dirs["output"].glob("archive_*"):
            if "_INCOMPLETE" not in a.name:
                assert {p.name: p.read_text() for p in a.iterdir()} == old, n
        if not killed:
            break
    assert n > 20


def interrupt_after_first_move(dirs, monkeypatch):
    """Process a.csv + b.csv but stop once a.csv has been moved."""
    for x in "ab":
        (dirs["input"] / f"{x}.csv").write_text(f"Email\n{x}@x.com\n")
    real, calls = P.move_private, []

    def move(src, dest):
        if calls:
            raise SystemExit(143)
        calls.append(src)
        real(src, dest)

    with monkeypatch.context() as m:
        m.setattr(P, "move_private", move)
        with pytest.raises(SystemExit):
            run(dirs)


def test_resume_then_new_export_archives_the_full_set(dirs, monkeypatch):
    interrupt_after_first_move(dirs, monkeypatch)
    (dirs["input"] / "new.csv").write_text("Email\nn@x.com\n")
    run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "n@x.com"}
    (full,) = dirs["output"].glob("archive_*/bcc_emails1.txt")
    assert full.read_text() == "a@x.com; b@x.com"


def test_resume_does_not_dispose_when_bcc_set_is_gone(dirs, monkeypatch, capsys):
    interrupt_after_first_move(dirs, monkeypatch)
    (dirs["output"] / "bcc_emails1.txt").unlink()
    run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "b@x.com"}
    err = capsys.readouterr().err
    assert "will NOT be in the new set" in err and "a.csv (now " in err


def test_resume_treats_re_downloaded_file_as_new_input(dirs, monkeypatch):
    interrupt_after_first_move(dirs, monkeypatch)
    (dirs["input"] / "b.csv").write_text("Email\nb2@x.com\n")
    run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "b2@x.com"}


def test_undisposable_source_is_not_reprocessed_alone(dirs, capsys):
    dirs["processed"].write_text("not a dir")
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    (dirs["input"] / "b.csv").write_text("Email\nb@x.com\n")
    with pytest.raises(SystemExit):
        run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com"}
    dirs["processed"].unlink()
    run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "b@x.com"}


@pytest.mark.parametrize("junk", ["", "{", "[]", '{"version": 1}', '{"version": 2}'])
def test_corrupt_journal_is_ignored(dirs, junk):
    (dirs["input"] / P.JOURNAL_NAME).write_text(junk)
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    assert run(dirs) == 1
    assert not (dirs["input"] / P.JOURNAL_NAME).exists()


# --- more input shapes ---------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Name,Email\na,a@x.com\nb,bob@y.co",       # address may be clipped
    "Name,Email,Phone\na,a@x.com,1\nb,bob@y",  # row is short
])
def test_file_cut_off_at_eof_is_refused(dirs, text):
    src = dirs["input"] / "t.csv"
    src.write_text(text)
    with pytest.raises(SystemExit):
        run(dirs, delete=True)
    assert src.exists() and not bcc(dirs)


@pytest.mark.parametrize("text", [
    "Email,Phone\na@x.com,1",
    'Phone,Email\n1,"a@x.com"',
])
def test_complete_last_row_without_newline_is_used_with_warning(dirs, text, capsys):
    (dirs["input"] / "t.csv").write_text(text)
    run(dirs)
    assert bcc(dirs) == {"bcc_emails1.txt": "a@x.com"}
    assert "t.csv: no newline after the last row" in capsys.readouterr().err


@pytest.mark.parametrize("enc", ["utf-8-sig", "utf-16", "cp1252"])
def test_encodings(dirs, enc):
    (dirs["input"] / "a.csv").write_bytes("Name,Email\nJosé,a@x.com\n".encode(enc))
    assert run(dirs) == 1


@pytest.mark.parametrize("cell,valid,rejected", [
    ("O'Brien@x.com", ["o'brien@x.com"], []),
    ("'a@x.com'", ["a@x.com"], []),
    ("Ann Lee <a.l@x.com>", ["a.l@x.com"], []),
    ("john..doe@x.com", [], ["john..doe@x.com"]),
    ("john.@x.com", [], ["john.@x.com"]),
    (".john@x.com", [], [".john@x.com"]),
])
def test_parse_cell(cell, valid, rejected):
    assert P.parse_cell(cell) == (valid, rejected)


def test_stray_space_and_blank_rows_are_reported(dirs, capsys):
    (dirs["input"] / "a.csv").write_text(
        "Name,Email\na,john smith@x.com\nb,\nc,Ann Lee <c@x.com>\nd,home: d@x.com\n"
    )
    run(dirs)
    err = capsys.readouterr().err
    assert "1 cell(s) have a word before the address" in err
    assert "1 row(s) have no usable address" in err


def test_shrunken_set_warns(dirs, capsys):
    for count, warns in ((20, False), (19, False), (5, True)):
        (dirs["input"] / "a.csv").write_text(
            "Email\n" + "".join(f"u{i}@x.com\n" for i in range(count))
        )
        run(dirs)
        assert ("the export may be incomplete" in capsys.readouterr().err) is warns


def test_same_size_set_of_other_addresses_warns(dirs, capsys):
    """Run 1 skipped b.csv; run 2 finds only b.csv, so nobody from a.csv is in the new set."""
    for name in "ab":
        (dirs["input"] / f"{name}.csv").write_text(
            "Email\n" + "".join(f"{name}{i}@x.com\n" for i in range(20))
        )
        run(dirs)
    assert "20 of the 20 addresses in the previous set are not in the new one" in capsys.readouterr().err


def test_file_with_a_lost_block_is_refused(dirs, capsys):
    """NULs in place of rows must not pass as one odd row (the default on Python >= 3.11)."""
    data = bytearray(b"Name,Email\n" + b"".join(b"n%d,u%d@x.com\n" % (i, i) for i in range(300)))
    data[1000:3000] = bytes(2000)
    src = dirs["input"] / "a.csv"
    src.write_bytes(data)
    with pytest.raises(SystemExit):
        run(dirs, delete=True)
    assert src.exists() and bcc(dirs) == {}
    assert "NUL" in capsys.readouterr().err


# --- directories, filesystems, environment -------------------------------------

def test_unrelated_files_in_output_dir_keep_their_mode(dirs):
    (dirs["output"] / "sub").mkdir(parents=True)
    ours = dirs["output"] / "bcc_emails1.txt"
    ours.write_text("old@x.com")
    foreign = [dirs["output"] / "tool.sh", dirs["output"] / "sub" / "tool.sh"]
    for p in (ours, *foreign):
        p.touch()
        p.chmod(0o755)
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    assert [p.stat().st_mode & 0o777 for p in foreign] == [0o755, 0o755]
    (archived,) = dirs["output"].glob("archive_*/bcc_emails1.txt")
    assert archived.stat().st_mode & 0o777 == 0o600


def cli(dirs, *extra, **kw):
    """Run processor.py as a subprocess with settle disabled."""
    return subprocess.run(
        [sys.executable, SCRIPT, "--input", str(dirs["input"]), "--output",
         str(dirs["output"]), "--settle-seconds", "0", *extra],
        capture_output=True, text=True, **kw,
    )


def test_processed_dir_equal_to_input_is_refused(dirs):
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    r = cli(dirs, "--processed-dir", str(dirs["input"] / "."))
    assert r.returncode == 1 and "must differ" in r.stderr
    assert (dirs["input"] / "a.csv").exists()


@pytest.mark.parametrize("shared", ["output", "processed"])
def test_shared_dirs_are_locked_too(dirs, shared):
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    dirs[shared].mkdir()
    live = dirs[shared] / ".tmp_live"
    live.mkdir()
    fd = os.open(dirs[shared] / P.LOCK_NAME, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        r = cli(dirs, "--processed-dir", str(dirs["processed"]))
    finally:
        os.close(fd)
    assert r.returncode == P.EX_LOCKED
    assert live.exists() and (dirs["input"] / "a.csv").exists()


def test_all_dirs_may_be_the_same_when_deleting(dirs):
    dirs["output"] = dirs["processed"] = dirs["input"]
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    assert run(dirs, delete=True) == 1


def test_directory_fsync_unsupported_is_tolerated(dirs, monkeypatch, capsys):
    real = os.fsync

    def fsync(fd):
        if P.stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Invalid argument")
        real(fd)

    monkeypatch.setattr(P.os, "fsync", fsync)
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    run(dirs)
    assert "SUCCESS|1|1|0" in capsys.readouterr().out


def test_very_long_source_name_is_moved(dirs):
    (dirs["input"] / ("é" * 120 + ".csv")).write_text("Email\na@x.com\n")
    run(dirs)
    assert len(list(dirs["processed"].glob("*.csv"))) == 1


def test_dead_stderr_does_not_stop_the_run(dirs, monkeypatch):
    class Dead:
        def write(self, _):
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")

        flush = write

    monkeypatch.setattr(sys, "stderr", Dead())
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    assert run(dirs) == 1
    assert not (dirs["input"] / "a.csv").exists()


def test_unusable_output_dir_is_a_clean_error(dirs):
    dirs["output"].write_text("not a dir")
    (dirs["input"] / "a.csv").write_text("Email\na@x.com\n")
    r = cli(dirs)
    assert r.returncode == 1 and "Traceback" not in r.stderr
    assert (dirs["input"] / "a.csv").exists()


# --- pull_emails.sh -------------------------------------------------------------

WRAPPER = os.path.join(os.path.dirname(__file__), "..", "pull_emails.sh")


def wrapper(home, **env):
    return subprocess.run(
        ["/bin/bash", WRAPPER], env={**os.environ, "HOME": str(home), **env},
        capture_output=True, text=True,
    )


def test_wrapper_needs_only_the_system_python(tmp_path):
    src = tmp_path / "emailpuller"
    src.mkdir()
    shutil.copy(SCRIPT, src / "processor.py")
    (src / "a.csv").write_text("Name,Email\na,a@x.com\n")
    r = wrapper(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "Total Unique Emails Found: 1" in r.stdout
    assert (tmp_path / "Desktop/emailpuller/bcc_emails1.txt").read_text() == "a@x.com"


def test_wrapper_without_python_is_a_clean_error(tmp_path):
    r = wrapper(tmp_path, PATH=str(tmp_path))
    assert r.returncode == 1 and "python3 (3.10 or newer) not found" in r.stderr
