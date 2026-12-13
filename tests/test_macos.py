import sys
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from claude_geo_guard import installer
from claude_geo_guard import desktop_launcher
from claude_geo_guard.checker import Verdict
from claude_geo_guard.paths import Paths
from claude_geo_guard.platforms.macos import dialogs, environment, networking


def test_cli_install_roundtrip(isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(environment.shutil, "which", lambda name: name)
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\necho '2.1.295 (Claude Code)'\n")
    binary.chmod(0o755)
    paths = Paths.current()
    with pytest.raises(ValueError, match="skip-desktop"):
        installer.preflight(paths, skip_desktop=True, desktop_app="/unused")
    assert not paths.guard_config.exists()
    for _ in range(2):
        plan = installer.preflight(paths, skip_desktop=True, claude_binary=str(binary))
        installer.install(paths, plan)
    assert "Application Support" in str(paths.manifest)
    assert paths.settings.exists()
    installer.uninstall(paths)
    assert not paths.settings.exists() and not paths.manifest.exists()


def test_ipv4_only(monkeypatch):
    responses = [
        (0, "<dictionary> {\n}\n", ""),
        (0, "interface: utun0", ""),
        (0, "flags=UP\n inet 10.0.0.1", ""),
        (1, "", "not in table"),
    ]
    monkeypatch.setattr(
        networking, "run", Mock(side_effect=[CompletedProcess([], *r) for r in responses])
    )
    assert networking.snapshot().families == (4,)


def test_ipv4_only_when_missing_ipv6_route_exits_successfully(monkeypatch):
    responses = [
        (0, "<dictionary> {\n}\n", ""),
        (0, "interface: utun0", ""),
        (0, "flags=UP\n inet 10.0.0.1", ""),
        (0, "", "route: writing to routing socket: not in table\n"),
    ]
    monkeypatch.setattr(
        networking, "run", Mock(side_effect=[CompletedProcess([], *r) for r in responses])
    )

    assert networking.snapshot().families == (4,)


@pytest.mark.parametrize("output", ["", "<dictionary> {\n ProxyAutoConfigEnable : 1\n}"])
def test_ambiguous_proxy_denies(monkeypatch, output):
    monkeypatch.setattr(networking, "run", Mock(return_value=CompletedProcess([], 0, output, "")))
    with pytest.raises(ValueError, match="proxy"):
        networking.snapshot()


def test_runtime_dialog_describes_unverified_connection_without_python_dicts():
    verdict = Verdict(
        False,
        "verification failed (ValueError)",
        {},
        "GB",
        allowed_ips=["194.62.249.75"],
    )
    error = desktop_launcher.LaunchBlocked(verdict.reason, kind="verification", verdict=verdict)

    message = dialogs.describe(error, runtime=True)

    assert "Claude was closed by the guard" in message
    assert "Allowed country: GB" in message
    assert "Detected country / IP: Not verified · IP not returned" in message
    assert "IP filter: Enabled" in message
    assert "Technical details: verification failed (ValueError)" in message
    assert "{}" not in message


def test_runtime_alert_requests_focus_until_dismissed(monkeypatch):
    present = Mock(return_value=True)
    monkeypatch.setattr(dialogs, "present", present)
    assert dialogs.show_error(ValueError("timeout"), runtime=True)
    script = present.call_args.args[0]
    assert script.startswith("activate\n") and "giving up" not in script


def test_dialog_describes_signature_failure_with_reinstall_guidance():
    error = ValueError(
        "Claude.app failed macOS signature verification; "
        "reinstall Claude from its official source, then open it again"
    )

    message = dialogs.describe(error)

    assert "did not pass Apple’s signature checks, so Claude stayed closed." in message
    assert "Reinstall Claude from its official source, then open it again." in message


def test_runtime_dialog_formats_detected_family():
    verdict = Verdict(
        False,
        "egress outside configured country GB",
        {4: "DE"},
        "GB",
        {4: "1.2.3.4"},
    )
    error = desktop_launcher.LaunchBlocked(verdict.reason, kind="verification", verdict=verdict)

    message = dialogs.describe(error, runtime=True)

    assert "Detected IPv4: DE · 1.2.3.4" in message
    assert "Use a connection in the allowed country" in message


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS routing tools")
def test_native_cli_only_prerequisites():
    environment.preflight(skip_desktop=True, desktop_app=None)


@pytest.mark.parametrize(
    "case", ["allowed", "denied", "inactive", "updated", "stopped", "disabled", "tampered"]
)
def test_guarded_launch(isolated, monkeypatch, case):
    from claude_geo_guard.platforms.macos import application
    from claude_geo_guard.checker import Verdict
    from claude_geo_guard.storage import atomic_write, json_bytes

    from claude_geo_guard.config import DEFAULTS

    atomic_write(
        isolated.guard_config,
        json_bytes(dict(DEFAULTS, enabled=case != "disabled", timezone="Europe/London")),
    )
    record = {
        "path": str(isolated.home / "Claude Test.app"),
        "executable": str(isolated.home / "Claude Test.app/Contents/MacOS/Claude"),
        "identity": "a1b2c3",
        "inode": 11,
        "modified": 12,
    }
    updated_record = dict(record, identity="d4f5e6", inode=22, modified=33)
    atomic_write(isolated.manifest, json_bytes({"mac_app": record}))
    monkeypatch.setattr(
        application.service, "healthy", Mock(side_effect=[case != "inactive", case != "stopped"])
    )
    monkeypatch.setattr(
        application,
        "check",
        lambda: Verdict(case != "denied", "policy", {4: "GB"}, "GB", {4: "1.1.1.1"}),
    )
    if case == "tampered":
        monkeypatch.setattr(
            application,
            "identify",
            Mock(
                side_effect=ValueError(
                    "Claude.app failed macOS signature verification; "
                    "reinstall Claude from its official source, then open it again"
                )
            ),
        )
    else:
        monkeypatch.setattr(
            application, "identify", lambda _: updated_record if case == "updated" else record
        )
    monkeypatch.setattr(application.dialogs, "progress_command", lambda _: None)
    launch = Mock()
    monkeypatch.setattr(application.subprocess, "run", launch)
    monkeypatch.setattr(application.dialogs, "notify", Mock())
    if case == "disabled":
        warning = Mock()
        monkeypatch.setattr(application.dialogs, "present", warning)
        application.launch(isolated, [])
        assert "claude-geo-guard enable" in warning.call_args.args[1]
        application.service.healthy.assert_not_called()
        launch.assert_called_once_with(
            ["/usr/bin/open", "-a", record["path"]], check=True, timeout=15
        )
    elif case in ("allowed", "updated"):
        application.launch(isolated, [])
        assert launch.call_args.args[0] == [
            "/usr/bin/open",
            "--env",
            "TZ=Europe/London",
            "-a",
            record["path"],
        ]
        if case == "updated":
            import json

            # A verified update is recorded, so the next launch needs no reinstall.
            manifest = json.loads(isolated.manifest.read_text())
            assert manifest["mac_app"] == updated_record
            assert (
                "Claude.app was updated; the guard verified the new version."
                in application.dialogs.notify.call_args.args[0]
            )
        else:
            assert "Claude.app was updated" not in application.dialogs.notify.call_args.args[0]
            assert (
                "Timezone for new launches: Europe/London"
                in application.dialogs.notify.call_args.args[0]
            )
    else:
        with pytest.raises(ValueError):
            application.launch(isolated, [])
        launch.assert_not_called()


def test_accept_update_rewrites_only_the_mac_app_record(isolated):
    import json

    from claude_geo_guard.platforms.macos import application
    from claude_geo_guard.storage import atomic_write, json_bytes

    old = {
        "path": "/Applications/Claude.app",
        "executable": "Claude",
        "identity": "a",
        "inode": 1,
        "modified": 2,
    }
    new = dict(old, identity="b", inode=3, modified=4)
    atomic_write(isolated.manifest, json_bytes({"mac_app": old, "files": {"kept": True}}))
    assert application.accept_update(isolated, old, new)
    manifest = json.loads(isolated.manifest.read_text())
    assert manifest["mac_app"] == new
    assert manifest["files"] == {"kept": True}


def test_accept_update_follows_a_changed_executable_path(isolated):
    import json

    from claude_geo_guard.platforms.macos import application
    from claude_geo_guard.storage import atomic_write, json_bytes

    old = {"path": "/Applications/Claude.app", "executable": "Claude", "identity": "a"}
    new = dict(old, executable="/Applications/Claude.app/Contents/MacOS/Renamed", identity="b")
    atomic_write(isolated.manifest, json_bytes({"mac_app": old, "binaries": [old["executable"]]}))
    assert application.accept_update(isolated, old, new)
    manifest = json.loads(isolated.manifest.read_text())
    assert manifest["binaries"] == [new["executable"]]


def test_accept_update_leaves_a_replaced_manifest_alone(isolated):
    import json

    from claude_geo_guard.platforms.macos import application
    from claude_geo_guard.storage import atomic_write, json_bytes

    old = {"path": "/Applications/Claude.app"}
    new = dict(old, inode=2)
    foreign = {"path": "/Other.app"}
    atomic_write(isolated.manifest, json_bytes({"mac_app": foreign}))
    assert not application.accept_update(isolated, old, new)
    assert json.loads(isolated.manifest.read_text())["mac_app"] == foreign


@pytest.mark.skipif(sys.platform != "darwin", reason="requires native macOS applet compiler")
def test_native_bundle_and_monitor(isolated, tmp_path):
    import subprocess
    from claude_geo_guard.platforms.macos import application, processes, service
    from claude_geo_guard.storage import atomic_write
    import plistlib

    import shlex

    marker = tmp_path / "guard-invoked"
    atomic_write(
        isolated.bin / "claude-geo-guard",
        ("#!/bin/sh\nprintf '%s' \"$1\" > " + shlex.quote(str(marker)) + "\n").encode(),
        0o755,
    )
    application.build(isolated, atomic_write)
    app = application.destination(isolated)
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(app)], check=True)
    subprocess.run(
        ["/usr/bin/osascript", str(app / "Contents/Resources/Scripts/main.scpt")],
        check=True,
        timeout=15,
    )
    assert marker.read_text() == "desktop"
    assert plistlib.loads(service.contents(isolated))["ProgramArguments"] == [
        str(isolated.bin / "claude-geo-guard"),
        "monitor",
    ]
    exe = tmp_path / "synthetic-app"
    subprocess.run(
        ["/usr/bin/cc", "-x", "c", "-", "-o", str(exe)],
        input="#include <unistd.h>\nint main(void) { sleep(20); return 0; }\n",
        text=True,
        check=True,
        timeout=60,
    )
    with subprocess.Popen([exe, "20"]) as child:
        try:
            found = processes.scan({str(exe.resolve())})
            assert [p.pid for p in found] == [child.pid]
            processes.terminate(found, grace=0.1)
            assert child.wait(timeout=3) < 0
        finally:
            if child.poll() is None:
                child.kill()


def test_disposable_runner_launchagent(isolated, tmp_path, monkeypatch):
    """A temporary HOME alone cannot isolate launchd; opt in on disposable CI only."""
    import os
    import uuid
    from claude_geo_guard.platforms.macos import application, service

    if (
        sys.platform != "darwin"
        or os.environ.get("GUARD_CI_LAUNCHD") != "1"
        or os.environ.get("GITHUB_ACTIONS") != "true"
    ):
        pytest.skip("requires disposable macOS runner with a GUI domain")
    monkeypatch.setattr(service, "LABEL", "local.guard-ci." + uuid.uuid4().hex)
    fake = tmp_path / "unused-claude"
    fake.write_text("#!/bin/sh\necho '2.1.295 (Claude Code)'\n")
    fake.chmod(0o755)
    record = {"path": str(tmp_path / "Example.app"), "executable": str(tmp_path / "nonrunning-app")}
    monkeypatch.setattr(application, "identify", lambda path: record)
    plan = installer.preflight(isolated, claude_binary=str(fake), desktop_app=record["path"])
    try:
        installer.install(isolated, plan)
        assert service.healthy(isolated)
        assert application.destination(isolated).is_dir()
        installer.uninstall(isolated)
        assert not service.status(isolated)
        assert not application.destination(isolated).exists()
    finally:
        service.stop(isolated)


def test_launchagent_stop_waits_until_job_is_unregistered(monkeypatch):
    from claude_geo_guard.platforms.macos import service

    monkeypatch.setattr(service, "status", Mock(side_effect=["loaded", "loaded", ""]))
    launchctl = Mock()
    delay = Mock()
    monkeypatch.setattr(service, "run", launchctl)
    monkeypatch.setattr(service.time, "sleep", delay)

    service.stop(Mock())

    launchctl.assert_called_once_with("bootout", service.domain() + "/" + service.LABEL)
    delay.assert_called_once_with(0.1)
