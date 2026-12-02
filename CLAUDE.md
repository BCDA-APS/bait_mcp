# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Architecture

bait_mcp is an MCP server that exposes a Bluesky/BITS instrument to LLM agents by
talking to its **bluesky-queueserver** over the 0MQ control API. It holds **no
ophyd devices of its own** — device reads/writes run as permitted functions in
the queueserver's *live* RE Worker session, and plans go through the queue. The
whole server is an **MCP frontend + one 0MQ client**.

- **MCP frontend** (`mcp_server.py`): asyncio `MCPServer` from MCP SDK 2.x (the
  HTTP options go to `run()`, not the constructor). SDK 2.x is required: SDK 2
  clients open with `server/discover`, which an SDK 1.x server rejects with ~90
  lines of pydantic errors (`tests/test_protocol.py` covers both protocol eras). Registers the
  tools and forwards each to the client via `asyncio.to_thread` (the client is
  synchronous/blocking). Holds no state beyond the client.
- **Queueserver client** (`qserver_client.py`): thin synchronous wrapper over
  `bluesky_queueserver_api.zmq.REManagerAPI`. Normalizes every call to
  `{"ok": bool, ...}` so tools never raise across the boundary.
  - **Device I/O** runs the instrument's `read_device`/`set_device` functions via
    `function_execute`. **Reads use `run_in_background=True`** (safe while a plan
    runs); **writes run in the foreground** so the RunEngine serializes them — a
    write attempted mid-plan is refused/deferred by the queueserver. *That* is the
    safety interlock; there is no separate interlock code.
  - **Plans/queue** use `plans_allowed`/`devices_allowed`, `status`, `item_add`,
    `queue_start`/`queue_stop`, `item_execute`.
- **Launcher** (`launcher.py`): now just cleans up stale servers and spawns the
  frontend, forwarding signals with a bounded shutdown. The frontend can also run
  standalone (`bait-mcp-server`).
- **Diagnostics** (`check.py`, `bait-mcp-check`): checks reachability, environment
  open, group visibility, idle state, and that `read_device`/`set_device` are
  permitted and present in the worker. Each failure prints its fix. It never moves
  hardware: it probes `read_device` with a device name that can't exist and
  `set_device` with no arguments, and both fail inside the function before any
  device is touched. Failures are classified by matching tokens in the
  queueserver's messages.

### Requirements this places on the instrument

bait_mcp sends **no code** into the worker for device I/O. BITS provides the
functions: apsbits (newer than 2.0.4) `init_instrument()` defines
`read_device`/`set_device` (with `@with_registry`) and puts them in `__main__`, the
same way `make_devices` publishes devices. Every BITS `startup.py` already calls
`init_instrument("guarneri")`, so the instrument's `startup.py` is **not** modified.
The instrument must:

- run apsbits newer than 2.0.4 (older ones lack the functions; device calls then
  fail with "not found in the worker namespace", and `bait-mcp-check` says so);
- **permit** `read_device`/`set_device` in the connecting group's
  `allowed_functions` (`user_group_permissions.yaml`). The current BITS template
  already lists them for `primary`; and
- keep `use_ipython_kernel: true` in `qs-config.yml` (the BITS template default).
  BITS puts devices *and* the device functions in `__main__`, which the queueserver
  only sees under the IPython kernel. Without it, `list_devices` is empty and the
  functions are missing. This was observed live with the apsbits demo instrument.

Device I/O also requires the queueserver **environment to be open**. bait_mcp does
not manage the queueserver lifecycle; if the env is closed, the call fails and the
error surfaces in `{"ok": false}`. See `README.md` → "What a BITS repo must provide."

### Tools exposed

`read_device`, `set_device`, `list_devices`, `describe_device`, `list_plans`,
`describe_plan`, `load_plans`, `queue_status`, `add_plan`, `start_queue`,
`stop_queue`, `run_plan`. All return `{"ok": bool, ...}`.

`load_plans(path)` reads a Python file on the bait_mcp host and `script_upload`s it
with `update_lists=True` (see `qserver_client.py:load_plans`) so newly defined plans
appear in `list_plans` and can be queued. It needs the env open, an idle worker,
and the plan name permitted. This is the only code bait_mcp ever uploads.

## Configuration

YAML config (`configs/example.yaml`) deep-merges over `DEFAULT_CONFIG` in
`config.py`; CLI flags override YAML per process. The YAML is optional:
`--zmq-control-addr`/`--user`/`--user-group` (shared by all three entry points via
`config.add_qserver_args`; the launcher forwards them) plus `--transport` cover
what a site normally sets. So site settings live in each site's MCP client config,
**never in this repo**. `configs/local.yaml` is gitignored, and users install
from a git tag with pip into the instrument's conda env (README → "Install").
Active sections:

- `mcp` — `transport` (`streamable-http` default, or `stdio` for Claude Code / a
  harness; `--transport` overrides) and the HTTP `host`/`port`/`path`. `host`
  defaults to `127.0.0.1` because this endpoint can write devices and run plans and
  is unauthenticated; set `0.0.0.0` explicitly to expose it. `host`/`port`/`path`
  are ignored under stdio.
- `qserver` — `zmq_control_addr` (RE Manager 0MQ, keep in sync with the
  instrument's `qs-config.yml`), `timeout` (seconds to await a task), `user`,
  `user_group` (must permit the device functions + plans).
- `launcher` — shutdown timeout.

## Commands

```bash
uv sync
uv run bait-mcp --config configs/example.yaml        # launch the frontend (HTTP)
uv run bait-mcp-server --config configs/example.yaml  # frontend only (standalone, HTTP)
uv run bait-mcp-server --transport stdio --zmq-control-addr tcp://localhost:60615  # stdio, flags only
uv run bait-mcp-check --zmq-control-addr tcp://localhost:60615 --device sim_motor  # diagnose an instrument
./scripts/kill_bait.sh                                # kill strays

# In the shared conda env (has bluesky-queueserver-api etc.):
conda run -n bait_mcp_dev pip install -e .
PYTHONPATH=src python -m pytest tests/ -q             # unit tests
python -m ruff check src/bait_mcp tests               # lint
```

Tests live in `tests/` (mock `REManagerAPI`; no live qserver needed). Ruff config
is in `pyproject.toml`.

## HITL is a consumer concern — not implemented here

`set_device` and `run_plan` actuate immediately. There is **no** approval gate on
this side; the consumer (e.g. EAA) must gate actuation. bait_mcp only enforces the
machine-level interlock (foreground writes serialize behind the RE).
