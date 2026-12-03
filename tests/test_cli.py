import json
from unittest.mock import Mock

import pytest

from claude_geo_guard import cli, installer


def test_no_command_prints_guide_without_probing(monkeypatch, capsys):
    probe = Mock(side_effect=AssertionError("help must not probe the system"))
    monkeypatch.setattr(cli, "backend", probe)
    assert cli.main([]) == 0
    output = capsys.readouterr()
    assert "claude-geo-guard logs -f" in output.out
    assert "bootstrap.py" not in output.out
    assert not output.err


def test_logs_filters_and_exit_status(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    run = Mock(return_value=Mock(returncode=7))
    monkeypatch.setattr(cli.subprocess, "run", run)
    assert cli.main(["logs", "-f", "-n", "0", "--since", "10 minutes ago", "--json"]) == 7
    assert run.call_args.args[0] == [
        "journalctl",
        "--user",
        "--unit=claude-geo-guard.service",
        "--lines=0",
        "--output=json",
        "--follow",
        "--since",
        "10 minutes ago",
        "--no-pager",
    ]


def test_logs_interrupt_is_success(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.subprocess, "Popen", Mock(side_effect=KeyboardInterrupt))
    assert cli.main(["logs", "-f"]) == 0


@pytest.mark.parametrize("value", ["-1", "oops"])
def test_invalid_log_count_is_rejected(value, capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(["logs", "-n", value])
    assert error.value.code == 2
    assert "claude-geo-guard logs" in capsys.readouterr().err


def test_logs_missing_journalctl_is_readable(monkeypatch, capsys):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli.subprocess, "Popen", Mock(side_effect=FileNotFoundError("journalctl")))
    assert cli.main(["logs"]) == 2
    assert "journalctl" in capsys.readouterr().err


@pytest.mark.parametrize(
    "distro_id,version,missing,issue,note",
    [
        (
            "fedora",
            "44",
            "desktop-file-validate",
            None,
            "Optional tool desktop-file-validate is missing. "
            "Install desktop-file-utils to validate desktop entries.",
        ),
        (
            "fedora",
            "44",
            "systemctl",
            None,
            "Optional tool systemctl is missing. Install systemd to enable Desktop monitoring.",
        ),
        ("fedora", "44", "ip", "Missing ip. Install iproute.", None),
        ("debian", "12", "ip", "Missing ip. Install iproute2.", None),
    ],
)
def test_doctor_cli_only_package_advice(
    environment, monkeypatch, capsys, distro_id, version, missing, issue, note
):
    paths = environment["paths"]
    tools = environment["bins"]
    monkeypatch.setattr(
        "platform.freedesktop_os_release", lambda: {"ID": distro_id, "VERSION_ID": version}
    )
    environment["entry"].unlink()
    installer.install(paths, installer.preflight(paths, skip_desktop=True))
    monkeypatch.setenv("PATH", f"{paths.bin}:{tools}")
    if missing != "desktop-file-validate":
        (tools / "desktop-file-validate").symlink_to("/bin/true")
        (tools / missing).unlink()

    assert cli.main(["doctor", "--json"]) == (2 if issue else 0)
    result = json.loads(capsys.readouterr().out)
    assert result["healthy_configuration"] is (issue is None)
    assert result["issues"] == ([issue] if issue else [])
    assert result["notes"] == ([note] if note else [])


@pytest.mark.parametrize("mode", ["color", "no-color", "dumb", "pipe", "json"])
def test_check_destination_country_colors(monkeypatch, capsys, mode):
    from claude_geo_guard import reports

    verdict = dict(
        allowed=False,
        reason="country mismatch",
        allowed_country="GB",
        allowed_ips=[],
        observations={
            "claude.ai": {
                "4": {"country": "GB", "ip": "1.1.1.1"},
                "6": {"country": "DE", "ip": "2606:4700:4700::1111"},
            }
        },
        errors={},
    )
    monkeypatch.setattr(cli, "check", lambda: Mock(allowed=False, as_dict=lambda: verdict))
    monkeypatch.setattr(reports.sys.stdout, "isatty", lambda: mode != "pipe")
    monkeypatch.setenv("TERM", "dumb" if mode == "dumb" else "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.delenv("NO_COLOR", raising=False)
    if mode == "no-color":
        monkeypatch.setenv("NO_COLOR", "1")
    assert cli.main(["check", "--json"] if mode == "json" else ["check"]) == 2
    output = capsys.readouterr().out
    if mode == "color":
        rows = [line for line in output.splitlines() if "claude.ai" in line]
        assert "\033[38;2;0;135;95m" in rows[0] and rows[0].endswith("\033[0m")
        assert "\033[38;2;206;68;68m" in rows[1] and rows[1].endswith("\033[0m")
    else:
        assert "\033" not in output
        if mode == "json":
            assert json.loads(output) == verdict
