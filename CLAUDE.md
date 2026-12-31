# CLAUDE.md

## What this is

`mcp-server-harmony`: an MCP server that controls one or more Logitech Harmony Hubs (one per
TV) over their local websocket API (via `aioharmony`). Sibling of `mcp-server-onkyo`,
`mcp-server-shieldtv` and `mcp-server-sofabaton`.

**This is a learning project.** The owner wants to understand how MCP servers are built, so
explain the reasoning behind non-obvious changes instead of only making them.

## Layout

The per-file map is [docs/code-map.md](docs/code-map.md): one bullet per module, test file, and simulator piece,
with what it holds and the design notes that belong to it. Open it when you need to find where something lives, and
read a module's bullet before you change that module. When you add a module, a tool, a setting, or a test file, add
or update its bullet there, not here. Two bullets stay here because they are rules:

- **Shared with the siblings; the source of truth is mcp-server-shared.** `src/harmony_mcp/remote.py`,
  `logsafe.py`, `tasks.py` (`stop_task`), `ratelimit.py`, `lookup.py` (unknown-name suggestions), `tools.py` (annotation
  presets and `trim_tools`), `feedback.py` (the feedback store and issue link), `registry.py` (the assumption record and its
  queries; `assumptions.py` is only Harmony's list, with `unverified()`/`contradicted()` defaulting the
  shared queries to it), `scripts/sync_shared.py`, and
  `tests/test_remote.py`, `test_logsafe.py`, `test_tasks.py`, `test_ratelimit.py`, `test_registry.py`, `test_lookup.py`, `test_tool_annotations.py`,
  `test_authorization.py`, `test_feedback.py`
  (rendered with this package's name); mcp-server-shared's
  `shared.toml` is the full list. Don't edit them here: change them in mcp-server-shared, then run
  `python scripts/sync_shared.py --update` here and commit the files together with `shared.lock`.
  `python scripts/sync_shared.py --check` (CI's `shared-drift` job) fails on any difference from the
  locked commit; a weekly scheduled run also fails once mcp-server-shared `main` has moved past it.
- `deploy/app.toml`, `deploy/release/`: continuous deployment through ha-deploy's release mode (its
  `docs/contract.md` is the format). `build.sh` builds one release unprivileged into `$HADEPLOY_OUT`
  (a `--copies` venv and `run.sh`); `rehearse.sh` (the CI `release` job) runs a real adopt, deploy, and
  rollback. The init script uses `/opt/mcp-server-harmony/current` when it exists. The state directory
  (`config.json`, the hub list) is in the manifest's `data_dirs`, so a deploy snapshots it. A release is
  built in one place and run from another, so nothing may start the server through
  `venv/bin/mcp-server-harmony`: use `python -m harmony_mcp`.

## Rules for changes

- **The hub's config is the allow-list.** Every activity, device and command name is resolved
  through `Catalog`; a tool argument never becomes a device id or command string directly. No
  raw IR, no `change_channel` (`harmony_tune_channel` presses the digit commands the config lists instead,
  ASSUMPTION H-DIGITS), no `sync` (it talks to Logitech's cloud). Widen deliberately and
  update README and tests together.
- **Multiple hubs: never guess.** Every action tool takes an optional `hub`. Without it, act
  only when exactly one hub matches (the name, or the running activity); otherwise raise an
  error naming the hubs. `power_off` with several hubs on needs `hub` or `hub="all"`. Each hub
  is a different TV, so a guess turns off the wrong room.
- Hub names: `config.json` name if set, else the hub's own `friendlyName`, else its address.
  `check` saves the friendlyName but never overwrites a name already there.
- Activity-first: `send_command` without `device` resolves through the *running activity's*
  control groups, so the model doesn't need to know which device handles volume.
- Commands are refused (per hub) while `starting_id` is set (an activity's start/power-off
  sequence is running). Keep that guard: a press mid-sequence can hit a device still warming up.
  The only bypass is `power_off(force=True)` (ASSUMPTION H-FORCE-OFF), which still takes a rate-limit
  token. A start it overtakes raises "interrupted" instead of writing its state back (`_runs`).
  H-FORCE-OFF is `hardware-contradicted` (2026-11-04): during a normal start the hub itself answered
  "Activity in progress" and refused the power off, so `force` only skips *our* guard; it does not make
  the hub interrupt a start. Don't describe it as doing more than that.
- **Sleep timer** (`harmony_set_sleep_timer`, in `client.py`): one task per hub from `spawn_task`, held in
  memory only (never persist it: a TV that switches off after a restart is worse than a lost timer). When
  due it calls the normal `power_off()`, so the busy guard, rate limit and dry run apply; busy or
  unreachable is retried for `sleep_retry_window`, then recorded as failed with the reason. The hub going
  off drops it (`_drop_timer_if_off`), an activity switch does not, and the timer's own power off must not
  drop itself (`firing`). Tests shrink `sleep_unit`, `sleep_retry_window` and `sleep_retry_delay`.
- Several presses that make one action (a channel number) go through `HubClient.send_sequence`: one busy
  check, one rate-limit charge refused whole, one dry-run report. Don't loop over `send`.
- **`harmony_fix_device` never reads a device's real state and never guesses.** The caller says what is true; the
  tool only acts when that disagrees with a known expectation (`fixit`), and refuses (sending nothing) when it agrees,
  when the expectation is unknown, for `manual_power`, for `wrong_input` on `relative_input`, with no activity
  running, mid-sequence (`require_idle` before reading the activity, since mid-start it is still the old one), and
  when no single command matches the expected input. Input matching is `Input` + the label, normalised, exactly one
  hit (ASSUMPTION H-COMMAND-NAMES); don't loosen it to a "closest" match: a real LG's fixit said "Smart TV", and
  InputTv there is the antenna. It never restarts the activity (that is `fix_stuck_remote`).
- `catalog.find_command` tries the exact name, then the exact label, before the normalised match, and never
  matches on an empty key: `norm("-")` and `norm(".")` are both `""`.
- Raise `HarmonyError` (a `ToolError`) for anything the model or user can act on.
- **Don't invent protocol details.** Anything not confirmed on hardware is an `Assumption`, cited
  as `# ASSUMPTION <id>` where code depends on it, in README's table and HARDWARE_VALIDATION.md.
  `test_assumptions` enforces it.
- Log to **stderr only**, through `logsafe` (IPs and MACs redacted; secrets always). stdout is the MCP stdio
  transport.
- Every tool has a `title`, explicit `ToolAnnotations`, and constrained args via
  `Annotated[..., Field(...)]`. `test_tools.py` enforces this. Nothing is destructive.

## aioharmony facts the code depends on

- `HarmonyAPI(...)` needs a running event loop at construction (it grabs it).
- `name` is the hub's `friendlyName` from its discovery info, or the IP when it has none.
- `connect()` returns False (or raises `TimeOut`) on first failure and does *not* retry; we
  do that with backoff. After the first success its websocket connector reconnects on its own
  and calls the connect/disconnect callbacks.
- Callbacks are called with one argument: connect/disconnect get the IP, the two activity
  callbacks get `(activity_id, name)`, `config_updated` gets the raw config dict.
- Config ids are strings; the API's ids are ints. Each function's `action` is a JSON string.
  Activity `-1` is the built-in PowerOff.
- `start_activity(id)` resolves only when the sequence finishes, returning `(ok, msg)`.
  `power_off()` is `start_activity(-1)`.
- `send_commands([...])` takes `SendCommandDevice(device, command, delay)` where `delay` is
  how long the button is *held*; a bare float in the list is a pause. It returns only the
  presses the hub rejected (the hub is silent on success).
- No type hints shipped (mypy override in pyproject).
- The port is one module-level constant, `hubconnector_websocket.DEFAULT_HUB_PORT`, for every hub.
  Anything that connects (registry, `check`, `doctor`) must apply `settings.port` to it.
- After an automatic reconnect it does *not* re-read the current activity or config; `HubClient`
  calls `refresh_info_from_hub()` itself (`_resync`).
- At DEBUG it logs every payload sent and received (`call -v` / `doctor -v` show the frames).

## Harmony-NG facts the code depends on (docs/API.md at v4.0.0, activity keys at v4.0.1; all `H-NG-*`, simulator-only)

- Everything but `/health` wants the token; `user` role suffices for what we do. A 401/403 on the WebSocket upgrade
  is a refused upgrade, not a socket. After v4.0.0 the hub also closes a socket (1008) whose token is revoked.
- `activity_state`: 0 idle (activity -1), 1 starting (activity is still the *previous* one), 2 running, 3 stopping;
  it is pushed on every change and is the first frame's (`snapshot`) too. Nothing is replayed after a reconnect.
- A start or power off while a transition runs is *queued* by the hub, not refused (our busy guard refuses first);
  `force` power off therefore waits behind a running start on Harmony-NG.
- `send_command` acks when the job is taken, not when it is done; one device per frame.
- Activities route no buttons and have no fixit. The per-remote maps stay unread (`/api/rf-mapping`,
  `/api/remote-mapping`), and the activity keys routes (4.12, 10.7f at v4.0.1, `user` role) are what we use: the hub
  looks a key up in a remote slot's map for the running activity and answers what it ran (`kind`), which may be an activity start or stop,
  Help, the hub's own sleep timer or a layer, not only a device command. `PowerOffActivity` is never pressed there.

## Status

Partly verified on real hubs (2026-10-14: connect, status, names, power off; 2026-11-04: presses, activity
start/switch, the busy guard, multi-hub rules, config push, reconnect; 2026-11-12: `fixit` against the app, channel digits
on the Office LG, the sleep timer, activity history; 2026-11-24: start time under 60 s, and steps 5 to 8 and 11 re-run on the
Bedroom Hub after it moved to Melodious 2.1.0 beside stock 4.15.600; see the `hardware-verified` and `hardware-contradicted` entries in
`assumptions.py`); everything else against the simulator only (SSDP, frames, held buttons, the re-read after a
reconnect; favorites and Bedroom channel entry are untried). HARDWARE_VALIDATION.md is the checklist (`doctor` points at
its step 3, so keep the numbering). Captures from `doctor --dump` go in
`tests/fixtures/recorded/`. Cross-project fact from mcp-server-shieldtv: the hub is also the
Shield's Bluetooth keyboard ("Harmony Keyboard"); after a Shield reboot it can be stuck, and the
fix is power off then start the activity again (the `fix_stuck_remote` prompt).

## Releases

Version lives only in `src/harmony_mcp/__init__.py` (`pyproject.toml` reads it). Bump it and add a
CHANGELOG.md section for every release: pip treats a same-version install as already satisfied. Pushing
tag `vX.Y.Z` runs `.github/workflows/release.yml` (PyPI trusted publishing, then a GitHub release).
CONTRIBUTING.md has the steps and the one-time PyPI setup.

## Commands

```sh
pip install -e ".[dev]" && pytest && ruff check . && ruff format --check . && mypy
mcp-server-harmony simulate --write-config /tmp/hcfg   # fake hubs on 127.0.0.1/.2
mcp-server-harmony check --host <ip> | discover | doctor | call <tool> k=v | serve [--http]
mcp-server-harmony export [--dir DIR] [--host IP] [--redact]   # <hub>.json + <hub>.md worksheet
python scripts/sync_shared.py --check [--latest]   # shared files vs mcp-server-shared
python scripts/sync_shared.py --update             # take mcp-server-shared main
```
