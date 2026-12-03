import json

import pytest

from claude_geo_guard import cli
from claude_geo_guard.log_timeline import render


def test_timeline_preserves_order_duplicates_and_unknown_entries(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    event = {
        "event": "runtime_check",
        "countries": {"4": "DE"},
        "allowed_country": "GB",
        "allowed": False,
        "process_count": 11,
        "future_field": {"count": 42},
    }
    messages = [
        json.dumps(event),
        "service restarting",
        json.dumps(event),
        '{"event":"new_event","x":1}',
    ]
    records = "".join(
        json.dumps({"__REALTIME_TIMESTAMP": "1000000", "MESSAGE": m, "_PID": "42"}) + "\n"
        for m in messages
    )
    fixture = tmp_path / "records"
    fixture.write_text(records)
    journal = tmp_path / "journalctl"
    journal.write_text('#!/bin/sh\ncat "$JOURNAL_FIXTURE"\nexit 7\n')
    journal.chmod(0o755)
    monkeypatch.setenv("JOURNAL_FIXTURE", str(fixture))
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
    assert cli.main(["logs"]) == 7
    timeline = capfd.readouterr().out.splitlines()
    assert len(timeline) == 5
    assert "MISMATCH" in timeline[1] and "IPv4 DE · policy GB · 11 processes" in timeline[1]
    assert "service restarting" in timeline[2] and timeline[3] == timeline[1]
    assert messages[-1] in timeline[4]
    assert cli.main(["logs", "--details"]) == 7
    detailed = capfd.readouterr().out
    for key in event:
        assert key in detailed
    assert detailed.count('{"count": 42}') == 2
    assert cli.main(["logs", "--json"]) == 7
    assert capfd.readouterr().out == records


@pytest.mark.parametrize(
    "event,label",
    [
        ({"event": "runtime_stop_finished", "process_count": 2}, "STOP FINISHED"),
        (
            {
                "event": "runtime_stop_finished",
                "process_count": 2,
                "verified": False,
                "survivors": [9],
            },
            "STOP FINISHED",
        ),
        (
            {
                "event": "runtime_stop_finished",
                "process_count": 2,
                "verified": True,
                "survivors": [],
            },
            "CLOSED",
        ),
        (
            {
                "event": "runtime_check",
                "allowed": False,
                "allowed_country": "GB",
                "countries": {},
                "reason": "timeout",
                "process_count": 11,
            },
            "UNVERIFIED",
        ),
        (
            {
                "event": "provider_request_failed",
                "host": "claude.ai",
                "family": 4,
                "curl_exit": 28,
                "timing_seconds": {"time_total": 3.02512},
            },
            "TIMEOUT",
        ),
    ],
)
def test_labels_match_recorded_outcomes(event, label):
    assert label in next(render([json.dumps({"MESSAGE": json.dumps(event)})]))


def test_unexpected_and_multiline_messages_stay_visible():
    lines = [
        "plain text",
        json.dumps({"MESSAGE": [97, 10, 98]}),
        json.dumps({"MESSAGE": '{"event":"runtime_check"}'}),
    ]
    output = list(render(lines))
    assert len(output) == 3
    assert "plain text" in output[0] and r"a\nb" in output[1] and "runtime_check" in output[2]
