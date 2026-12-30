"""Render journal records in arrival order, including older and unknown messages."""

import json
import shutil
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime


def value(item):
    return json.dumps(item, ensure_ascii=False)


def summary(e):
    kind = e["event"]
    reason = e.get("reason", "")
    if kind == "runtime_check":
        countries = e["countries"]
        policy = e["allowed_country"]
        observations = [f"IPv{family} {country}" for family, country in countries.items()]
        if e["allowed"] is True:
            label = "VERIFIED"
        elif any(country != policy for country in countries.values()):
            label = "MISMATCH"
        elif reason == "public IP does not match configured allowed_ips":
            label = "MISMATCH"
            observations.append(reason)
        else:
            label = "UNVERIFIED"
            observations.append(reason)
        return label, " · ".join(
            [*observations, f"policy {policy}", f"{e['process_count']} processes"]
        )
    if kind == "provider_request_failed":
        code = e["curl_exit"]
        label = {28: "TIMEOUT", 7: "CONNECT FAILED"}.get(code, "REQUEST FAILED")
        total = e.get("timing_seconds", {}).get("time_total")
        timing = f" · {float(total):.3f} s" if total is not None else ""
        return label, f"{e['host']} · IPv{e['family']}{timing} · curl {code}"
    if kind == "runtime_paused":
        return "PAUSED", f"{e['paused_count']} of {e['process_count']} processes paused"
    if kind == "runtime_resumed":
        return "RESUMED", f"{reason} · paused for {e['paused_seconds']} s"
    if kind == "recheck_scheduled":
        return "RETRY", f"Recheck scheduled · failure count {e['failures']}"
    if kind == "offline_mode":
        return "OFFLINE", "Monitor entered offline mode"
    if kind == "runtime_stop_requested":
        return (
            "STOP REQUESTED",
            f"{reason} · {e['process_count']} processes · grace {e['grace_seconds']} s",
        )
    if kind == "runtime_stop_finished":
        count = f"{e['process_count']} processes"
        if e.get("verified") is True and e.get("survivors") == []:
            return "CLOSED", f"Termination verified · {count} · 0 survivors"
        return "STOP FINISHED", f"{count} · survivors {value(e.get('survivors', 'unknown'))}"
    if kind == "runtime_pause_escalated":
        return "WINDOW PAUSED", reason
    if kind == "runtime_pause_ended":
        return "PAUSE ENDED", reason
    if kind == "runtime_pause_recovered":
        return "PAUSE RECOVERED", f"Monitor recovered {e['paused_count']} paused processes"
    if kind == "monitor_ready":
        return "READY", "Monitor ready"
    if kind == "connection_restored":
        return "ONLINE", "Connection verified again"
    return None


def plain(text):
    # Keep one physical row per message and prevent terminal control sequences.
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def render(lines, details=False):
    previous_day = None
    for line in lines:
        raw = line.rstrip("\n")
        try:
            record = json.loads(raw)
        except (ValueError, RecursionError):
            record = None
        clock = "??:??:??"
        message = raw
        if isinstance(record, dict):
            try:
                instant = datetime.fromtimestamp(
                    int(record["__REALTIME_TIMESTAMP"]) // 1000000
                ).astimezone()
                offset = instant.strftime("%z")
                day = f"{instant:%Y-%m-%d} · local time UTC{offset[:3]}:{offset[3:]}"
                if day != previous_day:
                    yield day
                    previous_day = day
                clock = instant.strftime("%H:%M:%S")
            except (KeyError, ValueError, OverflowError, TypeError, OSError):
                pass
            message = record.get("MESSAGE", raw)
        if isinstance(message, list) and all(type(b) is int and 0 <= b < 256 for b in message):
            message = bytes(message).decode("utf-8", "backslashreplace")
        if not isinstance(message, str):
            message = value(message)
        event = None
        result = None
        try:
            event = json.loads(message)
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                result = summary(event)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            pass
        label, text = result or ("MESSAGE", message)
        yield f"{clock}  {label:15} {plain(text if isinstance(text, str) else value(text))}"
        if details and isinstance(event, dict):
            for key, item in event.items():
                yield f"          {plain(key):20} {plain(value(item))}"


def display(command, args):
    with ExitStack() as stack:
        output = sys.stdout
        if sys.stdout.isatty() and not args.no_pager and not args.follow and shutil.which("less"):
            pager = stack.enter_context(
                subprocess.Popen(["less", "-FX"], stdin=subprocess.PIPE, text=True)
            )
            output = pager.stdin
        source = stack.enter_context(
            subprocess.Popen(
                [*command, "--output-fields=MESSAGE", "--all", "--no-pager"],
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="backslashreplace",
            )
        )
        try:
            for row in render(source.stdout, args.details):
                print(row, file=output, flush=args.follow)
            output.flush()
            return source.wait()
        except BrokenPipeError:
            return 0
        finally:
            if source.poll() is None:
                source.terminate()
