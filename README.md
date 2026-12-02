# bait_mcp

An MCP server that exposes a Bluesky/BITS instrument to LLM agents by talking to
its **bluesky-queueserver** over the 0MQ control API. bait_mcp holds **no ophyd
devices of its own**: device reads/writes run in the queueserver's *live* session,
and plans go through the queue. The whole server is an **MCP frontend + one 0MQ
client** — no ophyd, no EPICS, no second device session.

It works with any BITS instrument that meets
[the instrument contract](#what-a-bits-repo-must-provide-the-instrument-contract),
and with any MCP harness: Claude Code, EAA, aida, Claude Desktop, VS Code, Codex and
others ([Connect a harness](#connect-a-harness)).

## What it can do

An agent connected to bait_mcp can:

- **Read and set devices** by their `oregistry` names. Reads work while a plan is
  running. Writes are refused while a plan is running, because the queueserver's
  RunEngine serializes them. That refusal is the safety interlock.
- **Discover** the devices and plans the instrument allows, and each plan's
  parameters.
- **Queue and run plans**, start and stop the queue, and watch its status.
- **Add new plans** at runtime by uploading a Python file, without editing the
  instrument's `startup.py`.

| Tool | Arguments | What it does | Returns on success |
|---|---|---|---|
| `read_device` | `name`; `timeout` (seconds, optional) | Reads every signal of a device. Runs in the background, so it works during a plan. | `value`: `{signal: {value, timestamp}}` |
| `set_device` | `name`; `value` (number or string); `timeout` (optional) | Sets a device and waits until the move finishes. Refused while a plan is running. | `value`: `{device, value}` |
| `list_devices` | none | Names of the devices the user group may use. | `devices` |
| `describe_device` | `name` | The queueserver's description of one device. | `device` |
| `list_plans` | none | Names of the plans the user group may run. | `plans` |
| `describe_plan` | `name` | One plan's parameters, as the queueserver reports them. | `plan` |
| `load_plans` | `path` | Reads a Python file on the bait_mcp machine and uploads it to the worker, so the plans it defines can be queued. Needs an idle worker. | `plans` (refreshed list) |
| `queue_status` | none | Live RE Manager status: state, running item, queue size, whether the environment is open. | `status` |
| `add_plan` | `name`; `args` (list); `kwargs` (object) | Adds a plan to the queue without starting it. | `item`, `qsize` |
| `start_queue` | none | Starts running the queue. | `status` |
| `stop_queue` | none | Stops the queue after the current item finishes. | `status` |
| `run_plan` | `name`; `args`; `kwargs` | Runs a plan immediately, bypassing the queue. Returns as soon as the plan starts. | `item` |

Things to know when calling them:

- **Every tool returns `{"ok": true, ...}` or `{"ok": false, "error": "..."}`** and
  never raises, so a closed environment or an unknown name comes back as an error
  message, not a crash.
- **`timeout`** defaults to `qserver.timeout` (600 s).
- **`run_plan` and `start_queue` report that the plan started, not that it
  finished.** Poll `queue_status` until `manager_state` is `idle`. A plan that fails
  after starting is recorded in the queueserver's history, not in this result.
- **Pass devices to plans by name**, e.g. `args: [["sim_det"]]`. The queueserver
  turns names into devices for ordinary parameters. Some plans that take devices
  through `*args`, such as apstools' `nscan`, receive the plain string instead and
  fail with `KeyError`.
- **Six tools change the instrument's state:** `set_device`, `run_plan`, `add_plan`,
  `start_queue`, `stop_queue` and `load_plans`. bait_mcp has no approval step of its
  own, so set your harness to ask before these (each harness section below shows
  how).

## How it works with the queueserver

```
MCP client (aida / Claude Code / EAA)        reads ~/.aida/mcp.json (command + flags)
        |  stdio (client spawns it)  or  HTTP :8051
        v
+- instrument conda env (bait_mcp + queueserver, same machine) ------------------------------+
| bait-mcp-server                                   reads (only files bait_mcp opens):       |
|   mcp_server.py       MCPServer, 12 tools           * --config site.yaml  (optional)       |
|         | asyncio.to_thread                         * plan file .py  (on load_plans)       |
|   qserver_client.py   REManagerAPI                                                         |
|         |  0MQ request/reply  tcp://localhost:60615                                        |
|         v                                                                                  |
| RE Manager (start-re-manager) -- Redis            reads at start:                          |
|         |                                           * qs-config.yml                        |
|         |  runs plans & functions                   * user_group_permissions.yaml          |
|         v                                           * existing_plans_and_devices.yaml      |
| RE Worker (IPython kernel)                        imports when the env opens:              |
|   oregistry, devices, plans, RE                     * <instrument>/startup.py              |
|   read_device / set_device  <-- from apsbits        * iconfig.yml, devices.yml             |
|                  init_instrument()                                                         |
+--------|-----------------------------------------------------------------------------------+
         |  ophyd read / set
         v
     Hardware (EPICS IOCs)
```

bait_mcp doesn't know about instruments. It knows one address, the RE Manager's 0MQ
port, and **whichever queueserver is listening there decides the instrument**: its
`qs-config.yml` names the `startup_module` that the worker imports. BITS
instruments use the queueserver's standard port `60615`, so bait_mcp's default
(`tcp://localhost:60615`) reaches the instrument on the same machine.

Each tool becomes one kind of queueserver request:

- **Discovery** (`list_*`, `describe_*`) reads the allowed device and plan lists for
  the user group.
- **Plans and queue** (`add_plan`, `run_plan`, `start_queue`, ...) are direct RE
  Manager calls. Clean and boring.
- **Device I/O** calls `read_device` and `set_device`, two functions that BITS
  defines in the worker (see [Device I/O](#device-io)).

**What bait_mcp reads:** the flags its harness passes at launch, a YAML file only if
`--config` is given, and plan files passed to `load_plans`. It never opens the
instrument's files (`qs-config.yml`, `user_group_permissions.yaml`, `startup.py`,
`devices.yml`, ...); the queueserver reads those, and bait_mcp sees their effect in
the queueserver's replies.

### Device I/O

The queueserver has no generic "read/set this device" endpoint. It runs plans and
*permitted functions that exist in the RE Worker namespace*. BITS supplies those
functions: apsbits' `init_instrument()`, which every BITS `startup.py` already
calls, puts `read_device(name)` and `set_device(name, value)` in the worker
namespace. bait_mcp calls them with `function_execute`:

- `read_device` runs in the background, so reads work while a plan is running.
- `set_device` runs in the foreground, so the RunEngine serializes it and the
  queueserver refuses it while a plan is running. That refusal is the safety
  interlock.

bait_mcp sends no code into the worker for device I/O. The only upload it ever
makes is a plan file you pass to `load_plans`.

## What a BITS repo must provide (the instrument contract)

bait_mcp works with **any** BITS instrument that satisfies this contract, with no
edits to the instrument's `startup.py`:

1. **apsbits newer than 2.0.4.** Its `init_instrument("guarneri")` puts
   `read_device` and `set_device` in the worker namespace, and every BITS
   `startup.py` already calls it. Device names passed to the tools are the
   instrument registry's names. (Readings must be JSON-serializable; numpy-valued
   signals may need coercion.)

2. **Permission to call those functions.** The queueserver enforces
   `allowed_functions`, so the group bait_mcp connects as (`qserver.user_group`,
   default `primary`) must list them in `qserver/user_group_permissions.yaml`.
   Instruments created from the current BITS template already do; older ones
   add:

   ```yaml
   primary:
     allowed_functions:
       - "read_device"
       - "set_device"
   ```

   (Alternatively, connect as a group whose `allowed_functions` is `[null]` —
   allow-all, e.g. `root` — which needs no per-name entry but grants broader
   privilege than required.)

3. **The worker running in an IPython kernel** (`use_ipython_kernel: true` in
   `qserver/qs-config.yml`, the BITS template default). BITS puts the functions
   and the devices in `__main__`, which the queueserver only sees under the
   IPython kernel.

4. **A running queueserver with the environment open.** bait_mcp does not manage
   the queueserver lifecycle. If the environment is closed or the RE Manager is
   unreachable, device I/O returns `{"ok": false, "error": ...}`.

Run **`bait-mcp-check`** to verify all of this against a live instrument. It never
moves hardware, and for anything missing it prints the exact fix (the YAML to add,
the `qserver` command to run). Exit code 0 means bait_mcp is ready to use.

## Install

1. Install into the **instrument's conda env**, the one that runs the queueserver:

   ```bash
   conda activate <instrument-env>
   pip install "git+https://github.com/MDecarabas/bait_mcp@0.2.0"
   ```

2. Check that the instrument is ready. It prints the fix for anything missing:

   ```bash
   bait-mcp-check --device <any_device>
   ```

3. Copy the server's full path, which your harness config needs:

   ```bash
   which bait-mcp-server
   ```

4. [Connect a harness](#connect-a-harness).

To see what pip will change in the env before installing, add `--dry-run`. To
upgrade, run the `pip install` again with a newer tag.

## Connect a harness

There are two ways to connect:

- **stdio (most harnesses).** The harness starts `bait-mcp-server` itself, talks to
  it over stdin/stdout, and stops it when it exits. You give the harness the
  command and its arguments; you never run the server by hand.
- **HTTP (one shared server).** You run `bait-mcp` once on the instrument machine,
  and harnesses connect to it by URL. See [Shared HTTP server](#shared-http-server).

Every stdio setup below needs the same two things: the **absolute path** to
`bait-mcp-server` from [Install](#install), and **`--transport stdio`**, because the
server defaults to HTTP. Add `--user`, `--user-group` or `--zmq-control-addr` only
when the defaults don't fit (see the
[command-line reference](#command-line-reference)). Paths in harness configs must
be absolute: harnesses start servers from their own working directory.

End-to-end tested against a live queueserver: EAA over stdio and over HTTP. The
other examples follow each harness's documented config format.

### Claude Code

```bash
claude mcp add --scope user bait -- /path/to/instrument-env/bin/bait-mcp-server --transport stdio
```

- `--scope user` makes bait available in every project. `--scope local` (the
  default) limits it to the current directory. `--scope project` writes a
  `.mcp.json` at the repo root to share, but the env path in it differs per machine.
- Check it: `claude mcp list` in a shell, or `/mcp` inside Claude Code. You should
  see `bait` with 12 tools.

Claude Code asks before every MCP tool call by default. To let the read-only tools
run without asking, add them to `~/.claude/settings.json` (or a project's
`.claude/settings.json`):

```json
{
  "permissions": {
    "allow": [
      "mcp__bait__read_device", "mcp__bait__list_devices", "mcp__bait__describe_device",
      "mcp__bait__list_plans", "mcp__bait__describe_plan", "mcp__bait__queue_status"
    ]
  }
}
```

Leave the six state-changing tools off that list so Claude Code keeps asking before
anything moves, and don't use the blanket rule `mcp__bait`, which allows all 12.

### EAA

EAA's `MCPTool` takes an `mcpServers` dict. bait_mcp has no approval gate of its
own, so require approval in EAA for the state-changing tools; reads stay
unprompted:

```python
from eaa_core.tool.mcp_client import MCPTool

bait = MCPTool({"mcpServers": {"bait": {
    "command": "/path/to/instrument-env/bin/bait-mcp-server",
    "args": ["--transport", "stdio"],
}}})
ACTUATING = {"set_device", "run_plan", "add_plan", "start_queue", "stop_queue", "load_plans"}
for spec in bait.exposed_tools:
    spec.require_approval = spec.name in ACTUATING

task_manager.register_tools(bait)  # set approvals *before* registering
```

EAA copies each tool's approval setting when the tool is registered, so the loop
must run before `register_tools`. To use a [shared HTTP server](#shared-http-server)
instead, replace the server entry with
`{"url": "http://127.0.0.1:8051/mcp", "transport": "http"}`.

### aida

aida keeps its servers in `~/.aida/mcp.json` (or `$AIDA_HOME/mcp.json`). Add bait
with aida's CLI. A value that starts with `-` is written `--arg=--name`:

```bash
aida mcp server add bait \
  --command /path/to/instrument-env/bin/bait-mcp-server \
  --arg=--transport --arg stdio
aida mcp test bait        # starts it and lists the tools
```

Then mark the six state-changing tools "confirm before run" in aida's MCP tool
permissions (the `confirm_tools` list in bait's `mcp.json` entry), so aida asks
before each one.

### Claude Desktop, Cursor and other `mcpServers` clients

Most desktop clients read the same JSON block:

```json
{
  "mcpServers": {
    "bait": {
      "command": "/path/to/instrument-env/bin/bait-mcp-server",
      "args": ["--transport", "stdio"]
    }
  }
}
```

For Claude Desktop the file is
`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS,
`%APPDATA%\Claude\claude_desktop_config.json` on Windows, or
`~/.config/Claude/claude_desktop_config.json` on Linux. Restart Claude Desktop after
editing it. It asks for approval before each tool call, and the server's stderr goes
to `mcp-server-bait.log` in its log folder (`~/Library/Logs/Claude` on macOS). For
Cursor, Windsurf and other clients, check the client's docs for where the file
lives.

### VS Code (GitHub Copilot)

Copilot reads `.mcp.json` at the workspace root, or `~/.copilot/mcp-config.json`
for every workspace. Same `mcpServers` block, with `"type": "stdio"`:

```json
{
  "mcpServers": {
    "bait": {
      "type": "stdio",
      "command": "/path/to/instrument-env/bin/bait-mcp-server",
      "args": ["--transport", "stdio"],
      "tools": ["*"]
    }
  }
}
```

The older `.vscode/mcp.json` file with a `servers` key is deprecated in VS Code.

### Codex

```bash
codex mcp add bait -- /path/to/instrument-env/bin/bait-mcp-server --transport stdio
```

This writes a `[mcp_servers.bait]` table to `~/.codex/config.toml`. **Raise the
tool timeout there.** Codex gives up on a tool call after 60 s by default, and
`set_device` waits for the move to finish:

```toml
[mcp_servers.bait]
command = "/path/to/instrument-env/bin/bait-mcp-server"
args = ["--transport", "stdio"]
tool_timeout_sec = 600
```

Check it with `codex mcp list`, or `/mcp` inside Codex.

### Shared HTTP server

Run one long-lived server on the instrument machine, and point harnesses at its
URL:

```bash
bait-mcp                       # serves http://127.0.0.1:8051/mcp
```

- **Claude Code:** `claude mcp add --transport http bait http://127.0.0.1:8051/mcp`
- **EAA:** `{"mcpServers": {"bait": {"url": "http://127.0.0.1:8051/mcp", "transport": "http"}}}`

Two cautions:

- **The endpoint has no authentication.** It binds `127.0.0.1` (this machine only)
  by default. `--mcp-host 0.0.0.0` exposes it to the network, and then anyone who
  can reach the port can move hardware.
- **Starting `bait-mcp` stops every other `bait-mcp*` process on the machine**,
  including stdio servers that aida or Claude Code started. It does this so a
  stale server can't hold the port.

## Command-line reference

Settings are applied in this order, later ones winning: built-in defaults, then the
`--config` YAML file (if given), then flags.

### `bait-mcp-server`

The MCP server. Harnesses run this one.

| Argument | Values | Default | What it does |
|---|---|---|---|
| `--transport` | `stdio`, `streamable-http` | `streamable-http` | **`stdio`**: speak MCP on stdin/stdout. The harness starts and stops the process, and `--host`/`--port`/`--path` are ignored. Use this in every harness config. **`streamable-http`**: serve an HTTP endpoint at `http://HOST:PORT/PATH` that clients connect to by URL; runs until stopped. |
| `--zmq-control-addr` | `tcp://HOST:PORT` | `tcp://localhost:60615` | Where the RE Manager listens. The default reaches a queueserver on the same machine on the standard BITS port. Change it only for a queueserver on another machine or a non-default port. Use a host name, not the `*` from `qs-config.yml`. |
| `--user` | any name | `bait_mcp` | Name recorded with each queue item and function call, so the queue history shows who ran what. It doesn't affect permissions. |
| `--user-group` | a group in the instrument's `user_group_permissions.yaml` | `primary` | Permission group for every request. It decides which plans, devices and functions bait_mcp may use, and it must allow `read_device` and `set_device`. |
| `--host` | IP address or host name | `127.0.0.1` | HTTP only. Address to listen on. `127.0.0.1` accepts connections from this machine only. `0.0.0.0` accepts them from any network interface, with no authentication. |
| `--port` | port number | `8051` | HTTP only. Port to listen on. |
| `--path` | URL path | `/mcp` | HTTP only. Path of the MCP endpoint. |
| `--config` | path to a YAML file | none | Optional settings file; see [Config file](#config-file). Use an absolute path. |

### `bait-mcp`

The launcher for a [shared HTTP server](#shared-http-server). It always uses HTTP,
so don't use it in a stdio harness config.

| Argument | Default | What it does |
|---|---|---|
| `--mcp-host` | `127.0.0.1` | Passed to the server as `--host`. |
| `--mcp-port` | `8051` | Passed to the server as `--port`. |
| `--mcp-path` | `/mcp` | Passed to the server as `--path`. |
| `--zmq-control-addr`, `--user`, `--user-group` | as above | Passed to the server unchanged. |
| `--config` | none | Read by the launcher and passed to the server. |

On start it stops any other `bait-mcp*` processes, then starts `bait-mcp-server`. On
Ctrl-C or SIGTERM it stops the server, waiting `launcher.shutdown_timeout_s`
(5 s) before killing it.

### `bait-mcp-check`

Checks that bait_mcp can drive the instrument, and prints the fix for each problem
it finds. It never moves hardware.

| Argument | Default | What it does |
|---|---|---|
| `--zmq-control-addr`, `--user`, `--user-group`, `--config` | as above | Same meaning as for `bait-mcp-server`. Pass the same values your harness uses. |
| `--device` | none | Also read this device for real. Without it, the check only runs probes that touch no device. |

It checks, in order: the RE Manager is reachable, the environment is open, the
group can see devices and plans, the manager is idle, and `read_device` and
`set_device` are permitted and present in the worker. It exits with 0 when
everything passes and 1 otherwise, so scripts can use it.

### Config file

Optional. Every setting a site normally changes has a flag, so most sites need no
file. A YAML file passed with `--config` overrides the defaults below, and flags
override it. Keep it **outside this repo** (pip doesn't install `configs/`), and
pass its absolute path. `configs/example.yaml` is a template.

| Key | Default | Flag | Meaning |
|---|---|---|---|
| `mcp.transport` | `streamable-http` | `--transport` | See `--transport` above. |
| `mcp.host` | `127.0.0.1` | `--host` / `--mcp-host` | HTTP listen address. |
| `mcp.port` | `8051` | `--port` / `--mcp-port` | HTTP port. |
| `mcp.path` | `/mcp` | `--path` / `--mcp-path` | HTTP path. |
| `qserver.zmq_control_addr` | `tcp://localhost:60615` | `--zmq-control-addr` | RE Manager address. |
| `qserver.user` | `bait_mcp` | `--user` | Name recorded in the queue history. |
| `qserver.user_group` | `primary` | `--user-group` | Permission group. |
| `qserver.timeout` | `600` | none | Seconds to wait for a device call (the default `timeout` of `read_device`/`set_device`) or a `load_plans` upload to finish. |
| `launcher.shutdown_timeout_s` | `5.0` | none | Seconds `bait-mcp` waits for the server to stop before killing it. |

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

## Potential issues

Device I/O returns `{"ok": false, "error": ...}` instead of raising, so problems show
up as failed tool calls, not crashes. Run `bait-mcp-check` first: it detects the
setup problems below and prints the fix for each. The common ones and how to clear
them quickly:

### Every call fails with a connectivity / closed-environment error

The queueserver must be running **with its environment open** — bait_mcp does not
manage its lifecycle. Open the environment, and check that `--zmq-control-addr`
(default `tcp://localhost:60615`) matches the RE Manager's `qs-config.yml`.

### Device calls fail but plans and discovery work

Either the device functions aren't permitted for your group, or the instrument's
apsbits is too old to provide them ("not found in the worker namespace").
`bait-mcp-check` tells you which. For permissions, add `read_device`/`set_device`
to the group's `allowed_functions` (see [the instrument contract](#what-a-bits-repo-must-provide-the-instrument-contract)).
For a missing function, upgrade apsbits in the instrument's env to a release newer
than 2.0.4 and reopen the environment. After editing any `qserver/*.yaml`, reload
permissions so the change takes effect (see below).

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
  **`user_group_permissions.yaml`** (allowing `read_device`/`set_device`, or changing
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
