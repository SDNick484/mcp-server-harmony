# CLAUDE.md

## What this is

`mcp-server-harmony`: an MCP server that controls one or more Logitech Harmony Hubs (one per
TV) over their local websocket API (via `aioharmony`). Sibling of `mcp-server-onkyo`,
`mcp-server-shieldtv` and `mcp-server-sofabaton`.

**This is a learning project.** The owner wants to understand how MCP servers are built, so
explain the reasoning behind non-obvious changes instead of only making them.

## Layout

- `src/harmony_mcp/config.py`: settings: the hub list (`config.json` `hubs`, or `HARMONY_HOSTS`),
  names, `protocol`, `port` and `ng_port` (simulator only), dry-run; per hub `backend` (`auto`|`stock`|`harmony-ng`)
  and `token` (Harmony-NG's personal access token: only from `config.json`, never argv or env; `repr=False`; its value
  and the `pat_`/`hht_` shape registered with logsafe's custom patterns, which needs no change to the synced file;
  a problem never echoes it; a readable-by-others `config.json` with a token is a problem), and `remote_slot` (1 to 6,
  default 1: the Harmony-NG key map a press without a device uses); validated into `Settings.problems`. `save_hub`
  keeps every key of a hub's entry but `name` as written, and writes 0600
- `src/harmony_mcp/catalog.py`: the hub's config parsed into `Activity`/`Device`/`Command`;
  this is the allow-list. Pure data, no I/O. `Catalog.origin` is `harmony-ng` for one built from Harmony-NG's
  inventory (`ng_client.catalog_from_ng`): no activity buttons, no fixit, `Activity.device_ids` instead
- `src/harmony_mcp/firmware.py`: stock or Harmony-NG. `probe` (one `GET :8089/health`, 2 s, no redirects, body capped
  at 4 KB; only `service == "hub_daemon"` is Harmony-NG, everything else stock, ASSUMPTION H-NG-HEALTH), `Firmware`
  (kind, version, detail without an address), and the sentences a Harmony-NG hub's `problem` is made of: `needs_token`,
  `token_refused` (and `cli_refusal` for `check`/`export`), all ending in `TOKEN_HOWTO`. Callers use `firmware.probe`
  at call time so conftest's autouse stub (every hub stock) reaches them; `test_firmware` keeps the real one.
  Melodious has nothing on the hub's 8089
- `src/harmony_mcp/ng_client.py`: the native Harmony-NG backend. `NgApi` takes HarmonyAPI's place behind `HubClient`
  (connect, close, start_activity -> (ok, msg) once the transition is over, send_commands -> refused presses, the same
  callbacks, `current_activity`, `name`, `fw_version`) plus `catalog`, `transition`, `refresh()`, `ping()`,
  `auth_failed`. REST reads and one WebSocket, token only in the session's `Authorization` header; a trace hook makes
  every request (the WebSocket's too: aiohttp's ws_connect follows redirects by default) refuse a redirect; 401/403 is
  `NgAuthError` and never retried. `_apply_state` is the one place pushed/re-read state lands; `_Waiter` is one start
  of ours waiting for its settle (refuses only after its ack, and ignores settles while queued). `_frames` turns
  aioharmony's press list into send_command frames. `UNKNOWN_TARGET` (-2) is a start begun elsewhere before the hub
  named it. Activity keys (docs/API.md 4.12 at v4.0.1, only with the `activity_keys` capability from `/api/status`):
  `activity_keys(slot)` (the GET, key names only), `press_activity_key(slot, button)` (one `tap` over the WebSocket,
  returning a `KeyAnswer`: what the hub ran), `NgKeyRefused` (4.12's reasons), `settle_key_transition` (a key's
  activity change, waited for like a start). Every wire claim is an `H-NG-*` assumption
- `src/harmony_mcp/client.py`: `HubClient`, one hub's long-lived connection plus pushed-state cache;
  re-reads state after a reconnect; `_connect_forever` restarts a crashed connection cycle with backoff;
  `ping()` is an active round trip (stock: a full `refresh_info_from_hub`, so not for every request; Harmony-NG: one WebSocket ping);
  `last_connected_at`/`reconnect_count` are diagnostics, not in `Status`; rate limits per hub; `stop()`
  ends its tasks (the sleep timer's too) with `stop_task`. `Status` was kept stable on purpose; the
  additions are `sleep_timer`/`last_sleep_timer`, because only `get_status` can tell the model a timer fired, and
  `backend`/`problem` (with `firmware` the Harmony-NG version for such a hub), because only status can tell the model
  why a hub behaves differently (unreachable on purpose, and what the user can do). Add to it only for a reason as
  strong. Backend: `_detect` probes an `auto` hub at startup, before each `_establish` retry, after a drop
  (`_watch_while_down`, backoff from `probe_retry`) and on a reconnect (`_confirming` makes `_require` refuse until
  `_resync` has asked); Harmony-NG closes the aioharmony API (`_switch_to_harmony_ng`, its own reconnects would find
  the shim) and runs `_run_harmony_ng`: `NgApi` from `ng_factory` with the hub's token, or `_hold_harmony_ng` (no
  token, or `_ng_refused`). `_seen_ng` is sticky: never back to 8088 without a restart. `stock` never probes;
  `harmony-ng` probes only for the version. Never fall back to 8088 silently. Both backends share every guard; the
  `isinstance(api, NgApi)` branches are only where the catalog comes from (`_catalog_of`), how state is re-read
  (`ping`, `_resync`), `starting_id` after a read (`api.transition`), and the `sent` wording. One `HubClient` per
  hub for its whole life, on purpose: an `auto` hub can change backend while running, and the timer and history
  must not move between objects. A `HUB_RESOLVED` Command (a Harmony-NG activity key) goes through `send`/
  `send_sequence` like any press, then `_press_keys` instead of `send_commands`: taps only, refused while the
  activity bucket is empty (a key may start or stop an activity; one that did takes a token), and the first answer
  that isn't a device command ends the call (`_key_did` says what the hub did; `_settle_key` waits for an activity
  change and records it through `_set_activity`; `_key_in_flight` makes a change pushed before the answer ours).
  `Outcome.note` carries that sentence to the tool's detail
- `src/harmony_mcp/hubs.py`: `HubRegistry`, all the hubs, the rule for which one a call means,
  hub-qualified refs (`Den/Watch TV`), the first-call startup grace, bounded shutdown,
  `healthy_count`/`status_summary` (from `available`; they send nothing); `buttons` is what "through an activity"
  can press: the routed buttons on stock, the hub's activity keys for the running activity on a Harmony-NG hub with
  the capability (`HubClient.activity_keys`: Commands with device `catalog.HUB_RESOLVED`, `PowerOffActivity` left
  out), else `activity_buttons`' refusal (`server.harmony_fix_device` refuses on Harmony-NG before anything else)
- `src/harmony_mcp/server.py`: MCP tools, resources and prompts (`MCPServer` from `mcp` 2.x). No tool returns
  the raw config on purpose (tens of KB the model can't use); `harmony_describe_activity` is the useful part
- `src/harmony_mcp/export.py`: `describe_activity` (one activity's devices with expected power/input from its
  `fixit`, ASSUMPTION H-FIXIT, and where each button group goes; the tool and the worksheet share it) and the
  `export` CLI command's files (`<hub>.json` scrubbed with doctor's `scrub`, `<hub>.md` worksheet, both 0600).
  Expected state is "unknown" whenever the config doesn't say; never inferred. Not a backup: names, not IR
  codes, and nothing writes back to a hub; keep saying so
- `src/harmony_mcp/fix.py`: `harmony_fix_device`'s decision, pure: the one command (PowerOn/PowerOff, PowerToggle
  only without a discrete one, or the expected input's command) that brings a device back to what the running
  activity expects, given what the caller says is true; otherwise a `HarmonyError` naming the reason. The tool sends
  it with `HubClient.send` like any press
- `src/harmony_mcp/assumptions.py`: every unverified protocol claim (id, source, confidence, status); the
  `Assumption` record and the queries are shared `registry.py`. `unverified()` is `simulator-only` only:
  `hardware-contradicted` ones were checked, and `doctor` lists them apart
- `src/harmony_mcp/channels.py`: what a channel is (digits, at most one `-` or `.`, or a favorite's name) and
  the favorite lookup; pure functions. Favorites live per hub in `config.json` `channels` (`HubSettings.channels`)
- `src/harmony_mcp/history.py`: `History`, the record of activity changes (per hub; memory plus a capped,
  owner-only `history.jsonl` in the config dir; off with `HARMONY_HISTORY=off` / `"history": false`). Every
  change of `HubClient.activity_id` goes through `HubClient._set_activity`, the one place it is recorded, so
  the pushed callback and `_run_activity` can't record it twice; `_own_target` marks a change as
  `this_server`. A baseline (first read after startup) is `recording_started`, not a change. Names only, never
  an address; a write failure is logged once and never breaks anything. `call` is read-only
  (`History.read_only`, set by `cli._cmd_call` through `server.record_history`): it loads the file but records nothing,
  so one-shot runs add no `recording_started` noise; a loader must tolerate a line another process is still writing
- `src/harmony_mcp/server.py` also holds `harmony_send_feedback`, the pilot of the shared `feedback.py`. It is **off by default
  and not decorated with `@mcp.tool`**: `_enable_feedback` (called from the lifespan, after settings load) registers it with
  `mcp.add_tool` only when `Settings.feedback` is on (`HARMONY_FEEDBACK=on` / `"feedback": true`; default off, the reverse of
  history) and `_disable_feedback` removes it at shutdown, so with the switch off `tools/list` is exactly `TOOL_NAMES`. Keep it
  out of `TOOL_NAMES` (that set is the default list). It is `ACT` (open_world false: nothing leaves the machine) and
  `@tier("everyday")`. Reports go to `feedback.jsonl` in the config dir through the shared `FeedbackStore`, scrubbed by
  `_feedback_scrub` (every configured hub host, then `logsafe.redact`). The issue link's repo is the package's Homepage
  metadata, not a second copy. No tool reads reports back, on purpose: a report is model-written text for a person to judge.
- `src/harmony_mcp/limits.py`: this server's rate-limit numbers and per-call caps (the mechanism,
  `TokenBucket` and `refusal`, is shared `ratelimit.py`)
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
- `doctor.py` prints each hub's backend; a Harmony-NG hub is checked on 8089 instead of 8088 (`firmware`, `token`,
  `api`, `catalog` through a short-lived `NgApi`; no tcp step, `--dump` writes nothing for it); `check` and `export`
  leave such a hub alone (`cli.harmony_ng_refusal`, `firmware.cli_refusal`), and `check` doesn't save it
- `src/harmony_mcp/discovery.py` (SSDP), `doctor.py`, `cli.py`: `serve` (default), `check`,
  `call`, `discover`, `doctor`, `simulate`, `export`; `cli.check_health` is `serve --http`'s `/healthz` (any hub
  `available`; a bare bool, since `/healthz` is answered before the Access check)
- `src/harmony_mcp/sim/fake_hub.py` + `fixtures/`: a wire-level fake hub (aiohttp) that the real
  aioharmony talks to; used by tests *and* `simulate`. `sim/fake_ng_hub.py` + `fixtures/office_ng.json`: the 8089 API
  and WebSocket `NgApi` uses, with auth (`token=None` is auth off); helpers play the remote (`remote_start`), a blip
  (`drop`), a revoked token (`revoke`), a web UI edit (`push_config_changed`), a slow device (`gate`) (`simulate --ng`,
  Office on 127.0.0.3). Activity keys from slot 1's map in the fixture (`remote_maps`), written from the docs, not
  from `ng_client.py`: `capabilities` (drop `activity_keys` to play older firmware), `rf_running`, `list_extra`
- `deploy/alpine/`: OpenRC service, install script and the container smoke test CI runs; same
  layout as mcp-server-webos's, so both can share an LXC
- `deploy/app.toml`, `deploy/release/`: continuous deployment through ha-deploy's release mode (its
  `docs/contract.md` is the format). `build.sh` builds one release unprivileged into `$HADEPLOY_OUT`
  (a `--copies` venv and `run.sh`); `rehearse.sh` (the CI `release` job) runs a real adopt, deploy, and
  rollback. The init script uses `/opt/mcp-server-harmony/current` when it exists. The state directory
  (`config.json`, the hub list) is in the manifest's `data_dirs`, so a deploy snapshots it. A release is
  built in one place and run from another, so nothing may start the server through
  `venv/bin/mcp-server-harmony`: use `python -m harmony_mcp`.
- `tests/`: `conftest.py` (`FakeHarmonyAPI` per hub for fast unit tests, fixtures loaded from the
  package; "Listen to Music" is on both hubs on purpose), `test_contract` (real aioharmony vs the
  fake hub over sockets), `test_catalog`, `test_channels`, `test_config`, `test_client`, `test_tools` (in-process
  MCP `Client`), `test_multi_hub`, `test_safety`, `test_tooling`, `test_recorded` (replays
  `doctor --dump` captures), `test_assumptions`, `test_history` (injected clock; the file
  round trip, cap, off switch), `test_cli`, `test_stdio`, `test_remote`,
  `test_logsafe`, `test_tasks`, `test_export`,
  `test_sleep_timer`, `test_fix_device` (every refusal checks nothing was pressed), `test_feedback_tool` (the switch, the
  tool's contract, scrubbing, a failed write), `test_firmware` (the probe on real sockets, Melodious's answers, backend
  and token, conversion while running, mixed hubs, the token never shown), `test_ng_client` (`NgApi` against the fake
  over sockets), `test_ng_contract` (every tool on a Harmony-NG hub through MCP). The Harmony-NG fake runs on
  127.0.0.1 with its own port, so those run without extra loopback addresses. Async tests use anyio's plugin.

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
