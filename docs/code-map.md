# Code map

Where everything in this repository lives: one bullet per module, test file, and simulator piece, with what it
holds and the design notes that belong to it. Agents: open this when you need to find where something lives, and
read a module's bullet before you change that module. When you add a module, a tool, a setting, or a test file,
add or update its bullet here.

The rules for changes are in [CLAUDE.md](../CLAUDE.md), which also keeps two Layout bullets that are rules: the
files shared with the sibling servers (never edited here), and the release layout under `deploy/`.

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
