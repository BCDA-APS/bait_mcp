"""bait-mcp-check: verify an instrument's queueserver is ready for bait_mcp.

Prints PASS/FAIL per check with the exact fix for each failure; exits 0 only if
everything passes. It never moves hardware: the two function probes call the
injected helpers with arguments that fail inside the helper before any device
is touched (``read_device`` on a name that cannot exist, ``set_device`` with no
arguments). Reaching the helper at all proves the function is permitted for the
group and injected into the worker.
"""

from __future__ import annotations

import argparse
import sys
from textwrap import indent
from typing import Any

from .config import add_qserver_args, apply_qserver_args, load_config
from .qserver_client import QServerClient

PROBE_DEVICE = "__bait_mcp_check_probe__"

UNREACHABLE_FIX = """\
Start the queueserver, and make --zmq-control-addr (qserver.zmq_control_addr)
match network.zmq_control_addr in the instrument's qserver/qs-config.yml, using
a host name instead of '*' (e.g. tcp://*:60615 -> tcp://localhost:60615)."""

GROUP_FIX = """\
Pass a --user-group that exists in the instrument's
qserver/user_group_permissions.yaml (BITS defaults: primary, root, test_user)."""

PERMISSION_FIX = """\
Add these names to the allowed_functions list of group {group!r} in the
instrument's qserver/user_group_permissions.yaml:

    {group}:
      allowed_functions:
{names}

then reload permissions (no restart needed):

    qserver -a {addr} permissions reload"""

NO_OREGISTRY_FIX = """\
bait_mcp's helpers look devices up with oregistry[name]. A BITS startup.py
creates it (instrument, oregistry = init_instrument(...)); the instrument's
startup module must leave a name 'oregistry' in the worker namespace."""

NOT_INJECTED_FIX = """\
bait_mcp could not inject its helpers (script_upload failed). Check the RE
Manager console output for the script_upload error."""


def _report(ok: bool, label: str, fix: str | None = None) -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {label}")
    if fix:
        print(indent(fix, "       "))
    return ok


def _classify(result: dict[str, Any], expected: str) -> str:
    """What a probe's result means. The probes are built to fail inside the
    helper, so failing with ``expected`` in the error is the good outcome."""
    err = str(result.get("error", ""))
    if result["ok"] or expected in err:
        return "ok"
    if "is not allowed for users" in err:
        return "not_permitted"
    if "oregistry" in err and "not defined" in err:
        return "no_oregistry"
    if "not found in the worker namespace" in err:
        return "not_injected"
    return "other"


def run_checks(client: Any, *, addr: str, group: str, device: str | None = None) -> bool:
    st = client.queue_status()
    if not st["ok"]:
        return _report(False, f"RE Manager reachable at {addr}: {st['error']}", UNREACHABLE_FIX)
    status = st["status"]
    _report(True, f"RE Manager reachable at {addr} (state: {status.get('manager_state')})")

    if not status.get("worker_environment_exists"):
        return _report(
            False, "RE Worker environment open", f"qserver -a {addr} environment open"
        )
    _report(True, "RE Worker environment open")

    devices, plans = client.list_devices(), client.list_plans()
    if not (devices["ok"] and plans["ok"]):
        err = devices.get("error") or plans.get("error")
        return _report(False, f"group {group!r} can list devices and plans: {err}", GROUP_FIX)
    _report(
        True,
        f"group {group!r} sees {len(devices['devices'])} devices "
        f"and {len(plans['plans'])} plans",
    )

    if status.get("manager_state") != "idle":
        return _report(
            False,
            f"RE Manager idle (state: {status.get('manager_state')})",
            "The remaining checks need an idle worker. Rerun when the queue is idle.",
        )

    # The read probe runs first: it is the call that injects the helpers.
    probes = {
        "read_device": (client.read_device(PROBE_DEVICE), PROBE_DEVICE),
        "set_device": (
            client._call_function("set_device", [], background=False, timeout=None),
            "required positional argument",
        ),
    }
    all_ok = True
    not_permitted = []
    for name, (result, expected) in probes.items():
        kind = _classify(result, expected)
        if kind == "ok":
            _report(True, f"{name} permitted for {group!r} and injected")
        elif kind == "not_permitted":
            not_permitted.append(name)
            all_ok = _report(False, f"{name} permitted for {group!r}")
        elif kind == "no_oregistry":
            all_ok = _report(False, "instrument exposes 'oregistry'", NO_OREGISTRY_FIX)
        elif kind == "not_injected":
            all_ok = _report(False, f"{name} injected into the worker", NOT_INJECTED_FIX)
        else:
            all_ok = _report(False, f"{name} probe: {result.get('error')}")
    if not_permitted:
        names = "\n".join(f'        - "{n}"' for n in not_permitted)
        print(indent(PERMISSION_FIX.format(group=group, names=names, addr=addr), "       "))

    if device is None:
        print("[INFO] pass --device NAME to also read a real device")
    else:
        out = client.read_device(device)
        label = f"read {device!r}: {out['value'] if out['ok'] else out['error']}"
        all_ok = _report(out["ok"], label) and all_ok
    return all_ok


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check that bait_mcp can drive an instrument through its "
        "queueserver. Never moves hardware."
    )
    parser.add_argument("--config", help="Path to a YAML configuration file.")
    add_qserver_args(parser)
    parser.add_argument("--device", help="Also read this device (a real, read-only call).")
    args = parser.parse_args()
    config = apply_qserver_args(load_config(args.config), args)
    qs = config["qserver"]
    addr = qs["zmq_control_addr"]
    print(f"bait-mcp-check: {addr} as user {qs['user']!r}, group {qs['user_group']!r}")
    try:
        client = QServerClient(config)
    except Exception as exc:  # noqa: BLE001 - e.g. ZMQError for 'tcp://*:60615'
        _report(False, f"valid RE Manager address {addr!r}: {exc}", UNREACHABLE_FIX)
        print("Some checks failed; fixes are listed above.")
        return 1
    ok = run_checks(client, addr=addr, group=qs["user_group"], device=args.device)
    print("All checks passed." if ok else "Some checks failed; fixes are listed above.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
