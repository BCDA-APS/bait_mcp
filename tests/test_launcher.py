import sys

from bait_mcp import launcher


class FakeProcess:
    """A frontend that exits immediately, so launcher.main() returns."""

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


def test_launcher_forwards_only_given_qserver_flags(monkeypatch):
    spawned = []

    def fake_popen(cmd):
        spawned.append(cmd)
        return FakeProcess()

    monkeypatch.setattr(launcher, "kill_stale_servers", lambda timeout_s: None)
    monkeypatch.setattr(launcher, "_resolve_mcp_server_script", lambda: "bait-mcp-server")
    monkeypatch.setattr(launcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        sys, "argv", ["bait-mcp", "--zmq-control-addr", "tcp://h:1", "--user-group", "g"]
    )

    assert launcher.main() == 0
    cmd = spawned[0]
    assert cmd[cmd.index("--zmq-control-addr") + 1] == "tcp://h:1"
    assert cmd[cmd.index("--user-group") + 1] == "g"
    assert "--user" not in cmd  # flags that weren't given aren't forwarded
