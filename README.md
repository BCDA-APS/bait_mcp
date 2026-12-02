# bait_mcp

An MCP server that exposes a Bluesky/BITS instrument to LLM agents by talking to
its **bluesky-queueserver** over the 0MQ control API. bait_mcp holds **no ophyd
devices of its own**: device reads/writes run in the queueserver's *live* session,
and plans go through the queue. The whole server is an **MCP frontend + one 0MQ
client** — no ophyd, no EPICS, no second device session.

- **Device I/O** runs bait_mcp's injected `read_device`/`set_device` helpers in the
  RE Worker (`function_execute`; see [How stuff works](#how-stuff-works)). Reads run
  in the background (safe during a plan); writes run in the foreground, so the
  RunEngine serializes them — a write during a running plan is refused by the
  queueserver. That is the safety interlock.
- **Plans** are listed, enqueued, and run through the queueserver.

## What a BITS repo must provide (the instrument contract)

bait_mcp works with **any** BITS instrument that satisfies this contract, and it
does **not** require editing the instrument's `startup.py`. bait_mcp injects its
`read_device`/`set_device` helpers into the running RE Worker namespace via
`script_upload` (they read/set the live `oregistry`). The instrument must provide:

1. **Permission to call the injected functions.** The queueserver enforces
   `allowed_functions` regardless of how a function was defined, so add the names
   to the `allowed_functions` of the group bait_mcp connects as
   (`qserver.user_group`, default `primary`) in
   `qserver/user_group_permissions.yaml`:

   ```yaml
   primary:
     allowed_functions:
       - "read_device"
       - "set_device"
   ```

   (Alternatively, connect as a group whose `allowed_functions` is `[null]` —
   allow-all, e.g. `root` — which needs no per-name entry but grants broader
   privilege than required.)

2. **An `oregistry` in the worker namespace.** The injected helpers resolve
   devices via `oregistry[name]` — the standard BITS/Guarneri registry that
   `startup.py` builds. Device names passed to the tools are its names. (Readings
   must be JSON-serializable; numpy-valued signals may need coercion.)

3. **A running queueserver with the environment open.** bait_mcp does not manage
   the queueserver lifecycle. If the environment is closed or the RE Manager is
   unreachable, device I/O returns `{"ok": false, "error": ...}`.

Run **`bait-mcp-check`** to verify all three against a live instrument. It never
moves hardware, and for anything missing it prints the exact fix (the YAML to add,
the `qserver` command to run). Exit code 0 means bait_mcp is ready to use.

## How stuff works

bait_mcp is a thin 0MQ client of the queueserver. Two kinds of operation:

- **Plans / queue** — direct RE Manager calls (`list_plans`, `add_plan`,
  `start_queue`, `run_plan`, …). Clean and boring.
- **Device I/O** — the ugly part, described below.

### Device I/O by function injection (the ugly bit)

The queueserver has no generic "read/set this device" endpoint. It runs *plans*
and *permitted functions that already exist in the RE Worker namespace*. We want
ad-hoc reads/writes against the live devices **without** (a) standing up a second
ophyd session inside bait_mcp, or (b) editing the instrument's `startup.py`.

So bait_mcp does something a bit gross: on the first device call it
**`script_upload`s a small string of Python** (`qserver_client.py:_DEVICE_IO_SCRIPT`)
that *defines* `read_device`/`set_device` **into the running worker namespace**,
then invokes them with `function_execute`. They run in the worker — where the live
`oregistry` is — and hand the value back via the task result.

Per device call (`_call_function`):

1. `_ensure_device_functions()` — if not already done this session, `script_upload`
   the definitions and cache a flag (one upload per environment, not per call).
2. `function_execute(read_device|set_device, …)` → wait for the task → return value.
3. If it fails because the function is missing (the environment was closed/reopened,
   wiping the injected functions), reset the flag, re-inject once, and retry. The
   check (`_is_missing_function`) matches stable tokens in the queueserver error —
   the function name plus a "not available" phrase — rather than one exact string,
   so a reworded message still self-heals.

### Why it's ugly, and the sharp edges

- **It `exec`s a code string into a live process.** That's a side channel, not an
  API — bait_mcp carries device-I/O source as a string constant.
- **The queueserver still gates it.** `function_execute` enforces
  `allowed_functions` no matter how the function was defined, so the names must be
  permitted (or you connect as an allow-all group). Injection buys "no `startup.py`
  edit," **not** "no config at all."
- **It assumes `oregistry`** exists in the worker namespace (BITS/Guarneri builds it).
- **A first call while a plan is running may not inject** (the worker is busy). In
  practice the functions inject on the first idle call and persist for the
  environment's life, so this is a rare edge.

### The clean alternative we rejected

The obvious clean design is to define the two functions in the instrument's
`startup.py`. The constraint is that `startup.py` must not be modified — so the
injection is the price of keeping the instrument untouched.

## Install

Install bait_mcp with pip **into the instrument's conda env**, the same env that
has bluesky-queueserver and the `*-bits` package. Pin a release tag:

```bash
conda activate <instrument-env>
pip install "git+https://github.com/MDecarabas/bait_mcp@0.2.0"
```

That puts three commands in the env:

- `bait-mcp-server`: the MCP server
- `bait-mcp`: a launcher for the long-lived HTTP mode
- `bait-mcp-check`: diagnostics

MCP clients start servers with a minimal `PATH`, so give them the absolute path:

```bash
conda run -n <instrument-env> which bait-mcp-server
```

Upgrade by installing a newer tag:
`pip install --upgrade "git+https://github.com/MDecarabas/bait_mcp@<tag>"`.

**What it adds to the env.** bait_mcp brings in the MCP SDK (`mcp`). In a stock
BITS env (Python 3.11, apsbits 1.0.3) that installed `mcp`, `sse-starlette`,
`httpx-sse`, `PyJWT` and `cryptography`. It also upgraded one existing package,
`cffi` 1.17 → 2.x, which `cryptography` requires. `pip check` stayed clean. To
preview what it will change in your env, run
`pip install --dry-run "git+https://github.com/MDecarabas/bait_mcp@0.2.0"` first.

Then confirm the instrument is ready (see
[the instrument contract](#what-a-bits-repo-must-provide-the-instrument-contract)):

```bash
bait-mcp-check --zmq-control-addr tcp://localhost:60615 --device <any_device>
```

## Launch

There are two transports:

- **stdio** is what most MCP clients use. The client (Claude Code, aida, EAA)
  starts `bait-mcp-server` itself and talks over stdin/stdout, so you never run it
  by hand. See [MCP client configuration](#mcp-client-configuration).
- **streamable-http** (the default) serves a long-lived HTTP endpoint that clients
  connect to by URL.

Every site setting is a flag, so no config file is needed:

```bash
bait-mcp-server --transport stdio --zmq-control-addr tcp://localhost:60615   # stdio
bait-mcp --zmq-control-addr tcp://localhost:60615                            # HTTP via the launcher
bait-mcp-server --zmq-control-addr tcp://localhost:60615                     # HTTP, frontend only
```

With the defaults the HTTP endpoint is `http://127.0.0.1:8051/mcp`.

For stdio, use **`bait-mcp-server`**, not `bait-mcp`. The launcher manages an HTTP
subprocess and a port, which is the wrong lifecycle for stdio: the client owns the
process and the pipes. `host`/`port`/`path` are ignored under stdio.

## MCP client configuration

Site settings go in the args of **your** client config, not in this repo. Replace
`/path/to/env` with the instrument env (see [Install](#install)). Only pass the
flags whose defaults don't fit your site. The defaults are `tcp://localhost:60615`,
user `bait_mcp` and group `primary`.

### stdio (aida, and any client that uses the `mcpServers` format)

```json
{
  "mcpServers": {
    "bait": {
      "command": "/path/to/env/bin/bait-mcp-server",
      "args": ["--transport", "stdio",
               "--zmq-control-addr", "tcp://localhost:60615",
               "--user", "my_beamline"]
    }
  }
}
```

### Claude Code

```bash
claude mcp add --scope user bait -- /path/to/env/bin/bait-mcp-server \
    --transport stdio --zmq-control-addr tcp://localhost:60615
```

`--scope user` makes it available in every project. `--scope project` writes a
shareable `.mcp.json` instead.

### HTTP

```json
{
  "mcpServers": {
    "bait": { "url": "http://127.0.0.1:8051/mcp", "transport": "http" }
  }
}
```

### EAA

EAA's `MCPTool` takes the same `mcpServers` dict, for stdio or HTTP. bait_mcp has
no approval gate of its own, so require approval in EAA for the tools that
actuate. Reads stay unprompted:

```python
from eaa_core.tool.mcp_client import MCPTool

bait = MCPTool({"mcpServers": {"bait": {
    "command": "/path/to/env/bin/bait-mcp-server",
    "args": ["--transport", "stdio", "--zmq-control-addr", "tcp://localhost:60615"],
}}})
ACTUATING = {"set_device", "run_plan", "add_plan", "start_queue", "stop_queue", "load_plans"}
for spec in bait.exposed_tools:
    spec.require_approval = spec.name in ACTUATING

task_manager.register_tools(bait)  # set approvals *before* registering
```

EAA copies each tool's approval setting when the tool is registered, so the loop
must run before `register_tools`.

## Migrating from a clone with `configs/local.yaml`

Before 0.2.0, sites cloned this repo and edited `configs/local.yaml` inside it. That
file is no longer tracked, so **`git pull` deletes it**. If your client still
passes `--config .../configs/local.yaml`, bait_mcp will then fail to start. Do
these steps in order:

1. **Move the settings into your client config first.** Turn each value in
   `local.yaml` into a flag: `qserver.zmq_control_addr` becomes
   `--zmq-control-addr`, `qserver.user` becomes `--user`, `qserver.user_group`
   becomes `--user-group`, and `mcp.transport` becomes `--transport`. For example,
   a `local.yaml` with `transport: stdio` and `user: usaxs` becomes:

   ```json
   "bait": {"command": "/path/to/env/bin/bait-mcp-server",
            "args": ["--transport", "stdio", "--user", "usaxs"]}
   ```

2. **Install from the tag into the instrument env:**
   `pip install "git+https://github.com/MDecarabas/bait_mcp@0.2.0"`. This replaces
   an editable install from the clone.

3. **Restart the client** and confirm the bait tools appear. After that the clone
   is no longer needed.

## Tools

All tools return `{"ok": true, ...}` on success or `{"ok": false, "error": ...}`
on failure (e.g. queueserver unreachable, environment closed, unknown name).

| Tool | Purpose |
|---|---|
| `read_device(name, timeout=None)` | Read a device's value (background; works during a plan). Returns `{ok, value}`. |
| `set_device(name, value, timeout=None)` | Set a device (foreground; refused mid-plan). Actuates immediately — no HITL. |
| `list_devices()` | Device names exposed to this user group. |
| `describe_device(name)` | The queueserver's description of one device. |
| `list_plans()` | Plan names exposed to this user group. |
| `describe_plan(name)` | A plan's parameter signature. |
| `load_plans(path)` | Upload a Python plan file (read on the bait_mcp host) into the worker so its plans become queueable; returns the refreshed allowed-plans list. Needs env open + idle worker; the plan name must be permitted. |
| `queue_status()` | RE Manager status (`manager_state`, running item, queue size). |
| `add_plan(name, args=None, kwargs=None)` | Enqueue a plan (does not start it). |
| `start_queue()` / `stop_queue()` | Start / stop queue execution. |
| `run_plan(name, args=None, kwargs=None)` | Execute a plan immediately. Requires the env open. Actuates — no HITL. |

**Preconditions:** the queueserver must be running with its environment open, and
the instrument must satisfy the contract above — permit the injected functions and
expose an `oregistry`. When they aren't met, tools return
`{"ok": false, "error": ...}` rather than hanging.

## Configuration reference

Config layering, per process: `DEFAULT_CONFIG` (`config.py`), then YAML
(`--config`), then CLI flags. The YAML file is optional, because every setting a
site normally changes has a flag. If you do use one, keep it **outside this repo**
(`configs/example.yaml` is a template).

| Key | Meaning | Default | CLI override |
|---|---|---|---|
| `mcp.transport` | `streamable-http` or `stdio` (stdio for Claude Code / a harness) | `streamable-http` | `--transport` |
| `mcp.host` | HTTP bind host (loopback by default; it can write/run) | `127.0.0.1` | `--mcp-host` / `--host` |
| `mcp.port` | HTTP bind port | `8051` | `--mcp-port` / `--port` |
| `mcp.path` | HTTP path | `/mcp` | `--mcp-path` / `--path` |
| `qserver.zmq_control_addr` | RE Manager 0MQ control address | `tcp://localhost:60615` | `--zmq-control-addr` |
| `qserver.timeout` | Seconds to await a task/function | `600` | — |
| `qserver.user` | Identity bait_mcp presents | `bait_mcp` | `--user` |
| `qserver.user_group` | Permission group (must allow the functions/plans) | `primary` | `--user-group` |
| `launcher.shutdown_timeout_s` | Grace period before children are killed | `5.0` | — |

## Potential issues

Device I/O returns `{"ok": false, "error": ...}` instead of raising, so problems show
up as failed tool calls, not crashes. Run `bait-mcp-check` first: it detects the
setup problems below and prints the fix for each. The common ones and how to clear
them quickly:

### First device call during a running plan fails to inject

**Symptom.** Right after bait_mcp starts, the *first* `read_device`/`set_device` call
returns `{"ok": false}` with a "not found in the worker namespace" error — but only
when that first call happens while a plan is running.

**Cause.** bait_mcp injects its `read_device`/`set_device` helpers lazily, on the
first device call, via `script_upload` — which needs an **idle** worker. If the very
first call lands mid-plan, the worker is busy and injection can't happen, so the call
fails. It is *not* a permissions or connectivity problem.

**Fix / avoid.** Warm up the injection once while the queueserver is idle, **before**
starting a plan — e.g. call `read_device` on any device once after the environment
opens. The helpers then persist for the life of the environment, so later reads work
normally *during* plans. If you hit the error mid-plan, just retry the call once the
queue goes idle and it will self-heal. (An environment restart wipes the helpers; the
next call re-injects them automatically.)

### Every call fails with a connectivity / closed-environment error

The queueserver must be running **with its environment open** — bait_mcp does not
manage its lifecycle. Open the environment, and check `qserver.zmq_control_addr`
matches the RE Manager's `qs-config.yml`.

### Device calls fail but plans and discovery work

The injected functions aren't permitted for your group. Add `read_device`/`set_device`
to the group's `allowed_functions` (see [the instrument contract](#what-a-bits-repo-must-provide-the-instrument-contract))
— injection buys "no `startup.py` edit," not "no config." After editing any
`qserver/*.yaml`, reload permissions so the change takes effect (see below).

### Edited a permissions/devices YAML but the change isn't visible

**Symptom.** You edited `qserver/user_group_permissions.yaml` (e.g. permitted
`read_device`/`set_device`, or changed which devices/plans bait_mcp's group may use)
or `qserver/existing_plans_and_devices.yaml`, but `list_devices`/`list_plans` — or a
device call — behave exactly as before.

**Cause.** Discovery and the function gate read the RE Manager's **in-memory**
permissions, not the files on disk. Editing a YAML changes nothing until the
*running* queueserver reloads it. (bait_mcp itself does **not** need a restart — see
Fix.)

**Fix.** Tell the running queueserver to reload, then just call the tool again:

```bash
qserver permissions reload         # reload user_group_permissions.yaml (permissions only)
qserver permissions reload lists   # also reload existing_plans_and_devices.yaml from disk
```

(Run `qserver` where it can reach the RE Manager; if the manager isn't at the
default `tcp://localhost:60615`, pass `-a <qserver.zmq_control_addr>`.)

- Plain `permissions reload` covers the common case — editing
  **`user_group_permissions.yaml`** (allowing the injected functions, or changing
  which *existing* devices/plans a group may use). No environment restart.
- Use `permissions reload lists` when you also edited
  **`existing_plans_and_devices.yaml`**. Note that list is generated when the
  **environment opens** from the instrument's `startup.py`, so a *brand-new*
  device/plan added in the instrument won't appear until you close and reopen the
  environment (or regenerate the file) — a reload alone can't surface a device the
  worker hasn't imported.

No bait_mcp restart is needed: `permissions reload` always bumps the queueserver's
`plans_allowed_uid`/`devices_allowed_uid`, and bait_mcp's discovery cache (inside
`REManagerAPI`) invalidates on that UID — so the next `list_devices`/`list_plans`
(within ~0.5 s, the client's status-cache TTL) refetches the new lists automatically.
The API equivalents are `RM.permissions_reload()` and
`RM.permissions_reload(restore_plans_devices=True)`.

### `list_devices` is empty even though the instrument loaded its devices

**Symptom.** The environment opens and the startup log shows devices being added,
but `list_devices` returns `[]` and `bait-mcp-check` reports 0 devices.

**Cause.** BITS's `make_devices` adds devices to the `__main__` namespace. The
queueserver only sees `__main__` when its worker runs in an IPython kernel, so with
`use_ipython_kernel: false` its device list stays empty.

**Fix.** Keep the BITS template's `worker: use_ipython_kernel: true` in
`qserver/qs-config.yml` (the env needs `ipykernel`), then reopen the environment.

### Pydantic "server/discover" errors in the server log when EAA connects

Newer MCP clients, including the `fastmcp` that EAA uses, first try a newer
protocol request (`server/discover`). bait_mcp's MCP SDK (pinned `<2.0`) rejects
it, logs a block of pydantic validation errors to stderr, and the client falls back
to the standard handshake. This is harmless: all tools are listed and work.

## Safety / HITL

`set_device` and `run_plan` actuate immediately. There is **no** human-in-the-loop
approval gate here — the consumer (e.g. EAA) must gate actuation. bait_mcp only
enforces the machine-level interlock: foreground writes serialize behind the
RunEngine, so a write during a running plan is refused by the queueserver.

### Interlock scope: the queueserver, not the hardware

That interlock is **scoped to the queueserver's own RunEngine**, not to the
hardware. It stops bait_mcp from colliding with the queueserver's plans and
writes; it does **not** see motion started outside the queueserver — a manual
`caput`, another EPICS client, or an operator jogging a motor. bait_mcp assumes the
**queueserver is the sole controller of the hardware** (the standard
bluesky-queueserver model). If that does not hold at your beamline, fix it at the
access-control layer (EPICS access security, or route all writes through the
queueserver) — **not** with a per-device check here.

### Do not add a per-device "is it moving?" guard

It is tempting to make the instrument's `set_device` refuse when `device.moving` is
true, to catch external motion. Don't — it does more harm than good:

- **False safety (race).** "Check `moving`, then set" is a time-of-check/time-of-use
  race: the device can start moving in the gap. It looks like an interlock but does
  not guarantee one.
- **Partial, inconsistent coverage.** Only devices with a busy signal
  (`EpicsMotor.moving`) are covered; plain `Signal`s, detectors, and sim devices
  (`SynAxis`) have none, so the guard is a silent no-op there. Protection that
  exists for some devices but not others is worse than none, because it gets
  trusted.
- **Blocks legitimate retargeting.** An agent intentionally changing a moving
  motor's target — a valid operation — would be refused.
- **False confidence.** It masks the real problem (two independent controllers on
  one PV is unsafe regardless) and discourages the actual fix: single-controller
  enforcement.

The safe default is the operational model above, not a `.moving` check.

## Development

```bash
git clone https://github.com/MDecarabas/bait_mcp && cd bait_mcp
uv sync                    # or, inside a conda env: pip install -e .
PYTHONPATH=src python -m pytest tests/ -q    # unit tests (mocked REManagerAPI)
python -m ruff check src/bait_mcp tests      # lint
```

**Releasing.** Bump `version` in `pyproject.toml` and `__version__` in
`src/bait_mcp/__init__.py`, run `uv lock`, commit, then tag the commit with the
bare version (`git tag 0.2.0`, no `v` prefix) and push the tag. Users install by
tag, so a release isn't available until its tag is on GitHub.
