import pytest

from bait_mcp import check

NOT_ALLOWED = (
    "RequestFailedError: Request failed: Error: Function '{}' is not allowed "
    "for users from 'primary' group."
)


class FakeClient:
    """Healthy instrument by default; tests override one piece at a time."""

    def __init__(self):
        self.status = {"ok": True, "status": {"manager_state": "idle",
                                              "worker_environment_exists": True}}
        self.devices = {"ok": True, "devices": ["motor"]}
        self.plans = {"ok": True, "plans": ["count"]}
        self.read_probe = {"ok": False, "error": f"KeyError: '{check.PROBE_DEVICE}'"}
        self.set_probe = {"ok": False, "error": "TypeError: set_device() missing 2 "
                                                "required positional arguments"}
        self.reads = {}
        self.set_calls = []

    def queue_status(self):
        return self.status

    def list_devices(self):
        return self.devices

    def list_plans(self):
        return self.plans

    def read_device(self, name, timeout=None):
        if name == check.PROBE_DEVICE:
            return self.read_probe
        return self.reads[name]

    def _call_function(self, name, args, *, background, timeout):
        self.set_calls.append((name, args, background))
        return self.set_probe


def run(client, capsys, device=None):
    ok = check.run_checks(client, addr="tcp://h:1", group="primary", device=device)
    return ok, capsys.readouterr().out


def test_healthy_instrument_passes(capsys):
    client = FakeClient()
    ok, out = run(client, capsys)
    assert ok and "FAIL" not in out
    # The set probe passes no arguments, so set_device can't move anything.
    assert client.set_calls == [("set_device", [], False)]


def test_unreachable_stops_with_address_fix(capsys):
    client = FakeClient()
    client.status = {"ok": False, "error": "RequestTimeoutError: timeout"}
    ok, out = run(client, capsys)
    assert not ok and "qs-config.yml" in out
    assert "environment" not in out  # stops at the first hard failure


def test_closed_environment_prints_open_command(capsys):
    client = FakeClient()
    client.status["status"]["worker_environment_exists"] = False
    ok, out = run(client, capsys)
    assert not ok and "qserver -a tcp://h:1 environment open" in out


def test_unknown_group_prints_group_fix(capsys):
    client = FakeClient()
    client.devices = {"ok": False, "error": "Unknown user group: 'nope'"}
    ok, out = run(client, capsys)
    assert not ok and "--user-group" in out


def test_busy_manager_stops_before_probes(capsys):
    client = FakeClient()
    client.status["status"]["manager_state"] = "executing_queue"
    ok, out = run(client, capsys)
    assert not ok and "idle" in out and client.set_calls == []


def test_unpermitted_functions_print_one_yaml_fix(capsys):
    client = FakeClient()
    client.read_probe = {"ok": False, "error": NOT_ALLOWED.format("read_device")}
    client.set_probe = {"ok": False, "error": NOT_ALLOWED.format("set_device")}
    ok, out = run(client, capsys)
    assert not ok
    assert '- "read_device"' in out and '- "set_device"' in out
    assert out.count("permissions reload") == 1


def test_missing_functions_point_to_apsbits(capsys):
    # The instrument's apsbits predates the built-in read_device/set_device.
    client = FakeClient()
    missing = "Function '{}' is not found in the worker namespace"
    client.read_probe = {"ok": False, "error": missing.format("read_device")}
    client.set_probe = {"ok": False, "error": missing.format("set_device")}
    ok, out = run(client, capsys)
    assert not ok
    assert "Upgrade apsbits" in out and "init_instrument" in out


@pytest.mark.parametrize("failing", ["read_device", "set_device"])
@pytest.mark.parametrize("error", [
    NOT_ALLOWED,
    "Function '{}' is not found in the worker namespace",
    "TimeoutError: {} timed out",
])
def test_one_failed_probe_fails_the_run(monkeypatch, capsys, failing, error):
    # The other probe passes; it must not mask the failure in the exit status.
    client = FakeClient()
    broken = {"ok": False, "error": error.format(failing)}
    if failing == "read_device":
        client.read_probe = broken
    else:
        client.set_probe = broken
    monkeypatch.setattr(check, "QServerClient", lambda config: client)
    monkeypatch.setattr("sys.argv", ["bait-mcp-check"])
    assert check.main() == 1
    out = capsys.readouterr().out
    assert f"[FAIL] {failing}" in out and "All checks passed." not in out


def test_invalid_address_is_reported_not_raised(monkeypatch, capsys):
    def bad_client(config):
        raise ValueError("Invalid argument (addr='tcp://*:60615')")

    monkeypatch.setattr(check, "QServerClient", bad_client)
    monkeypatch.setattr("sys.argv", ["bait-mcp-check", "--zmq-control-addr", "tcp://*:60615"])
    assert check.main() == 1
    assert "tcp://localhost:60615" in capsys.readouterr().out


def test_optional_device_read(capsys):
    client = FakeClient()
    client.reads["motor"] = {"ok": True, "value": {"motor": {"value": 1.0}}}
    ok, out = run(client, capsys, device="motor")
    assert ok and "read 'motor'" in out

    client.reads["motor"] = {"ok": False, "error": "TimeoutError: not connected"}
    ok, out = run(client, capsys, device="motor")
    assert not ok and "not connected" in out
