# Changelog

## [Unreleased]

### Added

- `harmony_get_status` reports `server_version` and, when the installer wrote a COMMIT file, `commit`, so a model can tell a stale client tool list from an old server (#45).

### Changed

- The minimum `mcp` is now 2.4 (was 2.3), the release the tests run on, so an upgrade of an existing install moves to it.

### Security

- A hub entry in `config.json` that can't be used (no `host`, or not an entry at all) is now reported by its place in `hubs` and the shape of what is wrong ("ignoring hub entry 2 in config.json (an object without "host")"), never by its contents: the old line printed the whole entry, and with it the entry's `token`. The other config problems no longer echo a list or an object, or a string of more than 40 characters, where a plain value belongs; a short plain value is still shown as written.
- Text a hub supplies is cleaned the same way wherever a tool result or a log line carries it (printable characters only, one line, at most 160 characters). On a Harmony-NG hub that now covers the hub's name and version, every device's name, manufacturer and model, every activity's name, a command's label, and the hub's sentence and code when it refuses a start or a press; on a stock hub, the sentence and code of a refused start or press. Ids and a command's `name` are left as the hub gave them, because they are sent back to it.

## [0.5.0] - 2026-12-22

### Hardware

- Steps 5 to 8 and 11 of `HARDWARE_VALIDATION.md` re-run on the Bedroom Hub (2026-11-24) after it moved to the Melodious 2.1.0 firmware beside stock 4.15.600: everything this server uses still works. `H-TIMING` is `hardware-verified`. `H-START-SEQUENCE`, `H-PRESS-SILENT` and `H-HOLD` stay `simulator-only` with what was seen in their notes: a held press was sustained on the Shield (Bluetooth) and not on the LG TV (IR).
- Recorded, not fixed: a switch from "SHIELD TV" to "Bedroom TV" is reported as refused ("Bluetooth device not reachable", code 505) although the hub switches; a server that connects while a sequence is running does not know the hub is busy and sends a press.
- Step 7 now holds `VolumeDown`: the server refuses a held `VolumeUp`.

### Changed

- The server instructions and `harmony_send_command`'s description now say that turning off a TV or another device in the running activity means `harmony_power_off` for its hub, not that device's own power command and not a question first. In mcp-server-shared's routing eval, a model sent the TV its own `PowerOff` or stopped to ask in about two trials of five.
- CI's `wheel-smoke` job no longer runs on macOS: its hosted runners are so often unavailable that the job sits queued and holds up the PR. It now runs on Linux and Windows only.
- The Alpine service starts the server with `python -m harmony_mcp` from the venv beside `run.sh`, and its init script uses `/opt/mcp-server-harmony/current` when it exists (release mode). A plain `install.sh` install behaves as before.
- Every tool now has an authorization tier (`read`, `power-off`, `everyday` or `costly`; synced `remote.py`, shared `@tier`). None is costly, so no tool asks for confirmation. `harmony_power_off` is `power-off`, and so is `harmony_set_sleep_timer` when it sets a timer (cancelling is `everyday`); `harmony_send_command` is `everyday` because it can press any button, power-on included. The volume-up cap is separate from tiers.
- **Behaviour change:** a Cloudflare Access service token now gets 403 unless its client ID is in `MCP_ALLOWED_SERVICE_TOKENS`, and automated callers get only `MCP_AUTOMATION_TIERS` (default `read,power-off`). People are unaffected.

### Added

- **Through the running activity on a Harmony-NG hub** (issue #60). On firmware whose `/api/status` lists the `activity_keys` capability (Harmony-NG 4.0.0 and later), `harmony_send_command` and `harmony_tune_channel` without a device go through the hub's own key map for the running activity (docs/API.md 4.12 at v4.0.1): the key list is read with `GET /api/activity-keys`, the name is resolved against it like any command name, and the key is tapped with the WebSocket's `activity_key`; the hub picks the device and the result names it. `harmony_list_commands` for the running activity lists those keys, each `resolved by the hub when pressed`. The busy guard, rate limits, the volume-up cap, dry run and `send_sequence` (a channel number is one sequence of `Number` keys) apply as before. Taps only: a hold is refused. `PowerOffActivity` is left out and refused by name (use `harmony_power_off`). A key bound to something other than a device command (an activity start or stop, Help, the hub's sleep timer, a layer) is said plainly in the result, ends the call there, and an activity change is waited for and recorded once in history as this server's; while the hub's activity limit is spent, no key is pressed. The hub's refusals (no map for the slot, nothing bound, no activity, its remote service down) send nothing and say what to do. On older firmware the refusal of before stays, naming the firmware that can do it. New assumption `H-NG-ACTIVITY-KEYS` (simulator-only) and `HARDWARE_VALIDATION.md` step 15.10.
- Per hub in `config.json`: `"remote_slot"` (1 to 6, default 1), the Harmony-NG remote slot whose key map resolves a press without a device. Anything else is a `Settings.problems` entry and slot 1 is used.
- `sim/fake_ng_hub.py` serves the activity keys routes and WebSocket action from a slot 1 key map in `office_ng.json`, with the capability switchable and the hub's error answers.
- **Native Harmony-NG backend** (`ng_client.py`). A hub found running Harmony-NG (or set to `"backend": "harmony-ng"`) is now driven through its own API on port 8089 with its personal access token (`Authorization: Bearer`, on REST and the WebSocket upgrade), instead of being refused. It replaces #49's refusal: the problem a Harmony-NG hub shows now is a missing token, or one the hub refused (401/403, never retried until a restart), each with how to create one. The same `HubClient` drives both backends, so the busy guard (from the hub's pushed `activity_state`), rate limits, the volume-up cap, dry run, the multi-hub rules, the sleep timer and history apply unchanged; only the connection behind it differs. Activity changes made elsewhere arrive over the WebSocket; it reconnects with backoff and re-reads state over REST after a reconnect; an edit in the web UI reloads the catalog. No redirect is followed, and the token is in no log, error, export or tool result. A hub converted while the server runs moves to its own API after the reconnect probe, without a restart.
- On a Harmony-NG hub, activities route no buttons and keep no fixit: `harmony_send_command`, `harmony_tune_channel` and `harmony_list_commands` need a device there (and say so, naming the activity's devices), `harmony_describe_activity` lists the activity's devices with power and input unknown, and `harmony_fix_device` refuses. `doctor` checks such a hub on 8089 (firmware, token, api, catalog); `check` and `export` still leave it alone. New assumptions `H-NG-AUTH`, `H-NG-INVENTORY`, `H-NG-STATE`, `H-NG-PROGRESS`, `H-NG-START`, `H-NG-SEND` and `H-NG-CONFIG-PUSH` (simulator-only), and `HARDWARE_VALIDATION.md` step 15 for the first Harmony-NG hub.
- `sim/fake_ng_hub.py` (renamed from `sim/fake_ng.py` and grown from `/health` to the 8089 API and WebSocket the client uses, with authentication) and the `office_ng` fixture; `simulate --ng` now runs it with a made-up token that `--write-config` puts in `config.json` (written owner-only).
- Harmony-NG detection per hub. Before using a hub's Logitech protocol on 8088, the server asks `GET http://<hub>:8089/health`; only Harmony-NG's answer (`"service": "hub_daemon"`) counts, so a stock hub, and Melodious, which has nothing on 8089, are "stock" as before (new assumption `H-NG-HEALTH`, medium). A Harmony-NG hub is never connected over 8088, where its Logitech shim, if on, has no authentication: it is driven through its own API instead (the native backend, above), and `"backend": "stock"` with the shim on stays the opt-in for 8088. An `auto` hub is asked at startup, before every connection retry, after a drop, and before a reconnect is trusted (commands wait until then), so a hub converted while the server runs is noticed without a restart. Once seen running Harmony-NG, it stays that way until a restart, so a probe that fails later can't send it back to 8088.
- Per hub in `config.json`: `"backend"` (`auto`, the default; `stock`, never asked; or `harmony-ng`) and `"token"`, a Harmony-NG personal access token for the native backend. The token is accepted only from `config.json`, never the command line or the environment, is kept out of the settings' `repr`, is redacted in logs (the configured value, and anything shaped like `pat_`/`hht_` tokens), and appears in no error, tool output, `doctor` output or export. `load_settings` reports a `config.json` holding a token that other users can read, and `check` now writes `config.json` owner-only and keeps every key of a hub's entry. A top-level `"ng_port"` (simulator only) moves the probe off 8089, as `"port"` moves 8088.
- `harmony_get_status` reports `backend` (`stock` or `harmony-ng`, null until known) and `problem` per hub, and `firmware` is the Harmony-NG version for such a hub. `doctor` prints each hub's backend and why, and stops at a failed `firmware` check for a Harmony-NG hub without touching 8088 (`doctor --json` has `backend` and `firmware_version`). `check` and `export` leave a Harmony-NG hub alone and say why; `check` prints `backend stock` for the others.
- `simulate --ng` adds a Harmony-NG hub named Office on 127.0.0.3, with `--ng-port`.
- Continuous deployment with [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode: `deploy/app.toml` (the manifest), `deploy/release/build.sh` (an unprivileged build of one release), and a CI `release` job (`deploy/release/rehearse.sh`) that runs a real adopt, deploy, and rollback in an Alpine container. `python -m harmony_mcp` now runs the command line.
- CI `audit` job: pip-audit scans the runtime dependencies for known vulnerabilities on every push, PR, and weekly run.
- `deploy/docker/`: an optional non-root container (`Dockerfile`, `.dockerignore`), and a CI `docker` job that builds it and checks it serves (`smoke-test.sh`).
- `GET /harmony/mcp/healthz`, the health check under the MCP path (the only one a tunnel routing `/harmony/mcp` reaches), and both health routes report the installed `commit` and `repo` from `/opt/mcp-server-harmony/COMMIT`, which `deploy/alpine/install.sh` now writes (pinning the default source to `main`'s current commit first). `remote.py` and the new `deploy/alpine/commit.sh` synced from mcp-server-shared a48209b.
- Volume up is capped per hub: at most 20 presses in any 5 minutes, counted across calls, whether sent to a device or through the running activity. A hub sends blind IR and can't read the level, so the receiver's own `max_volume` never saw these presses. Over the limit, the call is refused whole and points to the receiver's or TV's own volume tool. A held volume-up press is refused. Volume down and mute are never limited. `"volume_up_limit"` in `config.json` or `HARMONY_VOLUME_UP_LIMIT` lowers the cap (1-20). Uses the shared `WindowLimit` (shared `ratelimit.py` synced).
- `harmony_fix_device(device, problem, hub)` (`everyday`): the remote's Help button for one device. The caller says what is true (`is_off`, `is_on` or `wrong_input`); it resends one `PowerOn`/`PowerOff` (`PowerToggle` when the device has no discrete one) or the expected input's command, toward what the running activity's `fixit` expects, through the normal press path (busy guard, rate limit, dry run). It never reads a device's real state and never restarts the activity. It refuses, sending nothing, when the report agrees with the expectation, the expectation is unknown, the device is powered by hand or steps through its inputs, no activity is running or one is mid-sequence, or no single command clearly selects the expected input (it then lists the device's input commands). New prompt `fix_activity` walks a whole activity device by device, then falls back to `fix_stuck_remote`'s restart. New assumptions `H-COMMAND-NAMES` (an input "HDMI 1" is selected by `InputHdmi1`; medium) and `H-PRESS-UNTRACKED` (a press doesn't change the hub's record of the device; low), and `HARDWARE_VALIDATION.md` step 14. The simulator's Onkyo and TV gained input commands.
- `harmony_send_feedback`, **off by default**, the pilot of the shared `feedback` module (synced `feedback.py` from mcp-server-shared f106e69). With `HARMONY_FEEDBACK=on` (or `"feedback": true` in `config.json`; the environment wins; a bad value is a `Settings.problems` entry) a model can report a problem with this server's tools. The report is kept as one scrubbed line in an owner-only, capped `feedback.jsonl` in the config directory (a repeat is counted, not added), and the tool returns a prefilled issue link for the person to read and open, with a note that the model should offer it and not open it. The tool is registered at startup only when the switch is on, so with it off `tools/list` is unchanged. Nothing is sent anywhere, no hub address is stored, a failed write is reported in the result and never raised, and no tool reads reports back. An `everyday` tool, so an automated caller cannot use it by default.

### Security

- Dependency floors raised to the first versions with the fixes this server relies on: `aioharmony>=1.0.11` (was 1.0.10), `aiohttp>=3.14.4` (was 3.9), and `pyjwt[crypto]>=2.15.0` (was 2.10). aioharmony 1.0.11 times out a hub that accepts the TCP connection and never answers, which in 1.0.10 could stall its reconnect loop for good and leave the hub unreachable until the service restarted; aiohttp 3.14.4 fixes advisories including GHSA-h4cc-hm5h-fmm9 and GHSA-2g87-pp6c-29x5 (unbounded CPU or memory use on crafted responses); PyJWT 2.15.0 fixes GHSA-42vr-xj54-vc7v (a `RecursionError` in `PyJWKClient.get_signing_key_from_jwt`, which the Cloudflare Access check calls on every request to `serve --http`), GHSA-hxm8-2xgr-2p9m, and GHSA-x33g-cr3x-6449. The new minimums matter to an existing install and to a distribution package built from a tagged release, which copies them; CI already installed the newest of each. A new contract test (a fake hub that accepts a connection and stays silent) proves the aioharmony fix is in effect.

## [0.4.0] - 2026-11-15

### Added

- `initialize` reports the package version as `serverInfo.version` (it was empty), so a bug report says which build answered.
- `harmony_get_status` with no hub configured adds a `hint` saying how to add one, instead of an empty list alone.
- `scripts/smoke_stdio.py`: launches an installed server over stdio as an MCP client does and checks the first exchange. CI's new `wheel-smoke` job runs it against the built wheel on Linux, macOS and Windows; the release workflow runs it before publishing.
- Issue templates: a bug report and a hardware report.
- `harmony_describe_activity` (read-only): the devices an activity involves, with expected power (on/off/unknown) and input, and which device gets each button group. The expected state comes from each activity's `fixit` in the hub's config (new assumption `H-FIXIT`, medium); without one it says `unknown`.
- `mcp-server-harmony export`: per hub, the raw config (account identifiers removed; `--redact` masks addresses) and a Markdown worksheet for rebuilding the setup on another remote, both readable by the owner only. A record to rebuild from, not a backup.
- `migrate_to_another_remote(target)` prompt: describes every activity and writes a rebuild checklist for the named remote.
- `harmony_set_sleep_timer(minutes, hub=None)`: turns a hub's TV system off after 1-720 minutes (0 cancels), replacing a timer already set. It runs the normal power off, so the busy guard, rate limit and dry run apply, and retries for five minutes if the hub is busy or unreachable. The hub going off first drops it; switching activities keeps it. Held in the server's memory only (it outlives the chat under `serve --http`, not over stdio).
- `harmony_get_status` gives each hub `sleep_timer` (when it fires, minutes left, or null) and `last_sleep_timer` (how the last one ended: fired, cancelled or failed, and why). Both are always present, null when empty.
- `harmony_tune_channel`: tune by pressing a channel's digits (`702`, `5.1`, `5-1`) through the running activity or a named `device`, or by a favorite's name from the hub's new `channels` map in `config.json` (shown in `harmony://hubs/{hub}`, kept by `check`). The digits go out as one sequence (`HubClient.send_sequence`): one busy check, one rate-limit charge refused whole, one dry-run report. `enter` adds the select button. New assumption `H-DIGITS`.
- `harmony_get_history(hub, limit, after_seq)`: a record of each hub's activity changes (when, from, to, how long the previous state lasted, and whether this server or something else such as the remote or app caused it), newest first or oldest first after `after_seq`, like `sofabaton_get_recent_presses`. The first state read after startup is a `recording_started` marker, not a change; a change found after a reconnect is marked `noticed_late`. Kept in memory and in a capped, owner-only `history.jsonl` in the config directory, names only, never addresses. Turn it off with `HARMONY_HISTORY=off` or `"history": false` in `config.json`. New assumptions `H-ACTIVITY-PUSH` (hardware-verified for starts from the remote) and `H-OFF-PUSH`. HARDWARE_VALIDATION step 10.

### Fixed

- `doctor --dump` could keep the Logitech account's e-mail address: a real config's `global.timeStampHash` embeds it mid-string, where neither the key list nor log redaction caught it. The scrub now drops that key and any value with an address inside it.
- `harmony_send_command` could not tell the `-` and `.` buttons apart (both normalised to nothing, so the first one won). Exact names are now matched before the normalised match.
- `doctor --dump` and `export` kept four more identifiers that a real firmware 4.15.600 config carries: `uuid`, `setupSession`, `hubId` and `remoteId`. They are now masked (test: `test_scrub_masks_hub_and_setup_identifiers`), and the first real captures from both hubs are in `tests/fixtures/recorded/`.
- `mcp-server-harmony call` no longer adds `recording_started` markers to the activity history (every run appended one per hub). `call` now only reads `history.jsonl`, so `call get_history` still shows what a server recorded; `serve` records as before. A history file read while a server is mid-append, even cut inside a multi-byte character, no longer fails to load.
- `harmony://hubs` and `harmony://hubs/{hub}` wait out the same startup connection grace as tool calls when read right after the server starts.

### Documentation

- Hardware run of HARDWARE_VALIDATION steps 10 to 13 on 2026-11-12 (two hubs, firmware 4.15.600): `H-FIXIT`, `H-DIGITS`, `H-OFF-PUSH` and `H-CONFIG-SHAPE` are now `hardware-verified` (scope and open items in each note); `H-ACTIVITY-PUSH` and `H-RECONNECT` gained notes. Untried: favorites, Bedroom channel entry, the remote's own button for history, the unplug test, the sleep timer's busy retry.
- README: the status reflects the 2026-11-04 hardware run; a Claude Desktop config using `uvx`; absolute links, so they work on PyPI.

## [0.3.0] - 2026-11-10

The v0.2.0 tag never reached PyPI (it pointed at a commit still versioned 0.1.0), so this release carries 0.2.0's changes too.

### Breaking Changes

- **Tool Namespacing:** All MCP tools are now prefixed with `harmony_` (`harmony_get_status`, `harmony_list_activities`, `harmony_list_devices`, `harmony_list_commands`, `harmony_start_activity`, `harmony_power_off`, `harmony_send_command`) to avoid naming collisions in MCP clients when run alongside sibling smart home servers.
- **CLI Shorthand:** The `call` CLI subcommand accepts both prefixed (`harmony_get_status`) and legacy/shorthand names (`get_status`, `status`).

### Security

- **Network Topology Masking:** Internal hub LAN IPv4 addresses in `harmony_get_status` payloads are sanitized with `mask_ip` (e.g. `192.0.2.20` -> `x.x.x.20`) to prevent leaking local network topology to LLMs over stdout.

### Documentation

- `HARDWARE_VALIDATION.md` step 7: the Office Hub results for `hold_ms` (held presses acted as one tap on the LG TV and Onkyo). `H-HOLD` is unchanged in `assumptions.py` until a configured hold action is checked.
- `HARDWARE_VALIDATION.md` steps 6, 8 and 9: results of the 2026-11-04 run on the Office and Bedroom hubs (presses, start/switch, multi-hub power off, the busy guard, config push, reconnect), with what each did not show.

### Assumptions (hardware, 2026-11-04)

- `H-FORCE-OFF` is now `hardware-contradicted`: a forced power off sent during a start from the physical remote was refused by the hub ("Activity in progress"). `power_off(force=true)` is unchanged; it still skips this server's own busy guard, but the hub can refuse it. README and CLAUDE.md say so. Whether `force` helps a hub that is really stuck is untested.
- `H-CONFIG-PUSH` is now `hardware-verified`: an activity renamed in the Harmony app showed up in `harmony_list_activities` with no restart.
- `H-RECONNECT` stays `simulator-only`, with a note: a hub unplugged and replugged came back `reachable: true` on its own, but the re-read of state after a reconnect wasn't exercised.

## [0.2.0] - 2026-10-28

### Added

- `power_off(force=true)`: sends the power off even while a hub is mid-sequence (a start stuck warming
  up), skipping the busy guard and the already-off shortcut. Still rate limited; a start it overtakes
  reports "interrupted" instead of restoring its activity. New assumption `H-FORCE-OFF`.
- `serve --http`: `/healthz` returns 503 when no hub is connected (it was always 200).
- `HubClient.ping()`, an active round trip to the hub, and `HubRegistry.healthy_count` /
  `status_summary`; `last_connected_at` and `reconnect_count` diagnostics on each hub.

### Changed

- The assumption registry uses the shared `registry.py` (from mcp-server-shared) for its record and
  queries. `doctor` no longer counts a `hardware-contradicted` assumption as "not yet confirmed"; it lists
  those on their own line (and as `contradicted_assumptions` in `--json`). None are contradicted today, so
  the output is unchanged for now. A misspelled status or a repeated id now fails at import.

### Fixed

- A crash inside a hub's connection task no longer leaves that hub offline until the server restarts:
  the task logs it, closes the half-made connection and starts over with backoff.

## [0.1.0] - 2026-10-28

First release on PyPI.

### Added

- MCP server for one or more Logitech Harmony Hubs over their local websocket API (`aioharmony`):
  `get_status`, `list_activities`, `list_devices`, `list_commands`, `start_activity`, `send_command` and
  `power_off`, allow-listed by each hub's own config and never guessing between hubs.
- CLI: `serve` (stdio, or `--http` behind Cloudflare Access), `check`, `discover`, `doctor`, `call` and
  `simulate` (wire-level fake hubs, no hardware needed).
- `deploy/alpine/`: OpenRC service and install script, shared layout with mcp-server-webos.
- Hardware-verified on two hubs (2026-10-14): connect, status, names, power off. Everything else has run
  against the simulator only; HARDWARE_VALIDATION.md is the checklist.
