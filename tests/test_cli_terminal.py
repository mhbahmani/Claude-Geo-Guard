"""Exercise shell job control and terminal cleanup using only disposable processes."""

import errno
import os
import pty
import select
import shlex
import shutil
import signal
import sys
import time
from pathlib import Path

import pytest


@pytest.mark.parametrize("shell", ["bash", "zsh", "dash"])
@pytest.mark.parametrize(
    "action, expected", [("kill", 137), ("interrupt", 17), ("suspend", 23), ("exit", 23)]
)
def test_terminal_after_cli(shell, action, expected, tmp_path):
    shell_path = shutil.which(shell)
    if shell_path is None:
        pytest.skip(f"{shell} is unavailable")
    source = Path(__file__).resolve().parents[1] / "src"
    fake = tmp_path / "fake.py"
    fake.write_text(
        "import os, sys, tty, signal\n"
        "signal.alarm(15)\n"
        "if sys.argv[1] == 'kill':\n"
        "    tty.setraw(0)\n"
        "    os.write(1, b'\\x1b[?1000h\\x1b[?1006h')\n"
        "elif sys.argv[1] == 'interrupt':\n"
        "    signal.signal(signal.SIGINT, lambda *_: sys.exit(17))\n"
        "elif sys.argv[1] == 'suspend':\n"
        "    os.killpg(os.getpgrp(), signal.SIGTSTP)\n"
        "if sys.argv[1] in ('kill', 'interrupt'):\n"
        "    print('READY', os.getpid(), flush=True)\n"
        "    signal.pause()\n"
        "sys.exit(23)\n"
    )
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        f"import sys, os\nsys.path.insert(0, {str(source)!r})\n"
        "from claude_geo_guard.cli_launcher import run_cli\n"
        "sys.exit(run_cli(sys.executable, sys.argv[1:], os.environ))\n"
    )
    command = shlex.join([sys.executable, str(launcher), str(fake), action])
    if action == "suspend":
        command += "\nfg"
    # stty runs in the surviving shell after it has reclaimed the foreground.
    script = (
        f"set -m\nbefore=$(stty -g)\n{command}\nresult=$?\n"
        "after=$(stty -g)\n"
        'test "$before" = "$after" && echo TTY_OK || echo "before=$before after=$after"\n'
        "echo RESULT=$result\n"
    )
    flags = {"bash": ["--norc"], "zsh": ["-f"], "dash": []}[shell]
    env = dict(os.environ, ENV="", HOME=str(tmp_path), ZDOTDIR=str(tmp_path))
    pid, master = pty.fork()
    if pid == 0:
        os.execve(shell_path, [shell, *flags, "-i", "-c", script], env)
    output = b""
    target = None
    reaped = False
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not select.select([master], [], [], 0.2)[0]:
                continue
            try:
                chunk = os.read(master, 4096)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                break
            if not chunk:
                break
            output += chunk
            if target is None and b"READY " in output and b"\n" in output.split(b"READY ")[1]:
                target = int(output.split(b"READY ")[1].splitlines()[0])
                if action == "interrupt":
                    os.write(master, b"\x03")
                else:
                    os.kill(target, signal.SIGSTOP)
                    os.kill(target, signal.SIGKILL)
        else:
            pytest.fail(f"shell did not finish: {output!r}")
        _, status = os.waitpid(pid, 0)
        reaped = True
        assert os.waitstatus_to_exitcode(status) == 0
        assert b"TTY_OK" in output
        assert f"RESULT={expected}".encode() in output
        for mode in (1000, 1006):
            assert (f"\x1b[?{mode}l".encode() in output) == (action == "kill")
    finally:
        os.close(master)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
