import errno
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from analint.backends.fast import native
from analint.cli import app

CLOAK = Path(__file__).parent.parent / "examples" / "cloak"


def test_unavailable_core_reports_compiler_diagnostic(tmp_path, monkeypatch):
    compiler = (
        "import sys; sys.stderr.write('first diagnostic\\nsecond diagnostic\\n'); sys.exit(1)"
    )
    monkeypatch.setenv("CC", shlex.join([sys.executable, "-c", compiler]))
    monkeypatch.setenv("ANALINT_FAST_CACHE_DIR", str(tmp_path / "cache"))
    entry = tmp_path / "spec.py"
    entry.write_bytes((CLOAK / "spec.py").read_bytes())
    args = ["check", str(entry), "--fast", "--check", "win_is_reachable"]

    cli = CliRunner().invoke(app, [*args, "-f", "json"])
    assert cli.exit_code == 0, cli.exception
    [notice] = cli.stderr.splitlines()
    assert notice.startswith("analint: fast backend unavailable (")
    assert "first diagnostic" in notice
    assert "second diagnostic" not in notice
    assert notice.endswith(
        "); running the stock checker. "
        "Set ANALINT_FAST_CACHE_DIR to a writable directory or install a C compiler."
    )
    report = json.loads(cli.stdout)
    [warning] = [f for f in report["exploration"] if f["code"] == "fast.unavailable"]
    assert warning["message"] == notice
    assert report["summary"]["warnings"] == 1

    terminal_entry = tmp_path / "terminal.py"
    terminal_entry.write_bytes(entry.read_bytes())
    cli = CliRunner().invoke(
        app, ["check", str(terminal_entry), "--fast", "--check", "win_is_reachable"]
    )
    assert cli.exit_code == 0, cli.exception
    summary = next(line for line in cli.stdout.splitlines() if line.startswith("Results:"))
    assert "1 warning" in summary
    assert "fast backend unavailable" in summary


def test_compiler_timeout_preserves_first_diagnostic(tmp_path, monkeypatch):
    def time_out(args, *, timeout, **kwargs):
        raise subprocess.TimeoutExpired(args, timeout, stderr=b"first line\nsecond line\n")

    monkeypatch.setattr(native.subprocess, "run", time_out)
    with pytest.raises(native.NativeUnavailable, match=r"timed out.*first line") as failure:
        native._library(str(tmp_path / "cache"), "cc")
    assert "second line" not in str(failure.value)


@pytest.mark.parametrize("override", [False, True])
def test_read_only_cache_falls_back_only_for_default(tmp_path, monkeypatch, override):
    home = tmp_path / "home"
    default = home / ".cache" / "analint-fast"
    temp = tmp_path / "temp"
    temp.mkdir()
    fallback = temp / f"analint-fast-{os.getuid()}"
    mkdtemp = native.tempfile.mkdtemp

    def deny_default(suffix=None, prefix=None, dir=None):
        if dir == default.resolve():
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(default))
        return mkdtemp(suffix, prefix, dir)

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(native.tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(native.tempfile, "mkdtemp", deny_default)

    if override:
        with pytest.raises(native.NativeUnavailable, match=r"Read-only file system.*analint-fast"):
            native._library.__wrapped__(str(default), "cc")
        assert not fallback.exists()
    else:
        native._library.__wrapped__(None, "cc")
        assert list(fallback.glob("bdd-*.so"))
