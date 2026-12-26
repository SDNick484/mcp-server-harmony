# mcp-server-harmony

[![CI](https://github.com/SDNick484/mcp-server-harmony/actions/workflows/ci.yml/badge.svg)](https://github.com/SDNick484/mcp-server-harmony/actions/workflows/ci.yml)

An [MCP](https://modelcontextprotocol.io) server for **Logitech Harmony Hubs**, one or many
(say, one per TV). It talks to each hub directly over its local websocket API, with no Home
Assistant and no Logitech cloud. It lets an MCP client such as Claude start and stop
activities, press buttons, and read what's on. It works with any remote paired to a hub (Elite,
Companion, 950), since the server talks to the hub, not the remote.

> **Status: alpha, looking for testers.** Run on two Harmony Hubs (2026-10-14, 2026-11-04 and 2026-11-12):
> connecting, status and names, starting and switching activities, button presses (routed through
> the running activity and sent to a named device), power off on one hub and on `all`, the busy
> guard, an activity renamed in the Harmony app showing up without a restart, the activity
> expected state (`fixit`) against the app, channel digits on one LG TV, the sleep timer, and the
> activity history. Still simulator-only: SSDP discovery, the exact frames of a start and a press,
> held buttons (a hold was sustained on a Bluetooth device and not on IR ones), and re-reading state after a reconnect.
> One hub was re-checked on 2026-11-24 after moving to the open Melodious firmware, which runs beside the stock one. Not yet tried on hardware: favorites, channel
> entry on the Bedroom Hub or a set-top box, and a start from the remote's own button for history. Every protocol detail is a named assumption (see
> [Verification status](#verification-status)), and
> [HARDWARE_VALIDATION.md](https://github.com/SDNick484/mcp-server-harmony/blob/main/HARDWARE_VALIDATION.md)
> is the checklist for confirming them. If you have a hub, a
> [hardware report](https://github.com/SDNick484/mcp-server-harmony/issues/new?template=hardware_report.yml)
> of what worked on yours is the most useful thing you can send.

Not affiliated with Logitech. Built on [aioharmony](https://github.com/Harmony-Libs/aioharmony),
the library behind Home Assistant's Harmony integration.

## Design: activity-first

A Harmony is built around *activities* ("Watch Shield", "Listen to Music"): starting one
powers the right devices and sets their inputs. That's also the right level for a model:

- `harmony_start_activity("Watch Shield")` is one call; the hub handles the device choreography.
- `harmony_send_command("VolumeUp")` with no device goes **through the running activity**, so volume
  reaches the receiver and Pause reaches the Shield without the model knowing your wiring.
- `harmony_send_command(device="Onkyo AV Receiver", ...)` is there for the cases activities don't cover.

## Several hubs

One server drives all your hubs, each by its own name (the one set in the Harmony app). Tools
take an optional `hub`, and the model only needs it when a name is ambiguous:

- **Unique names just work.** `harmony_start_activity("Watch TV")` finds the one hub that has it.
- **A repeated name asks.** If both hubs have "Listen to Music", the tool returns an error
  naming both hubs, and the model asks you or retries with `hub`.
- **Hub-qualified refs.** The list tools return a `ref` such as `"Den/Listen to Music"`, which
  works anywhere a name does, so the model can copy one string.
- **Buttons follow the running activity**, when exactly one hub has one running. With both
  TVs on, `harmony_send_command("VolumeUp")` asks which.
- **`harmony_power_off`** turns off the one hub that's on, asks if several are, and takes `hub="all"`
  for every one. With `all`, each hub is reported separately, so one unreachable hub doesn't
  stop the others. `force=true` is the escape hatch for a hub stuck mid-sequence: it sends the
  power off even while busy (see [Safety design](#safety-design)).

The server never guesses between hubs: each one is a different TV, and a guess turns off the
wrong room.

## Harmony-NG hubs

[Harmony-NG](https://github.com/iranl/harmony-ng) is open firmware for the same hub. Its own API is HTTP
and a WebSocket on port 8089, with token authentication; it can also speak Logitech's protocol on 8088,
through a shim that is **off by default and never authenticated** (with it on, anyone on your network can
start activities and send any command, whatever Harmony-NG's own login says). This server talks to a
Harmony-NG hub through its own API, with a personal access token, and never through the shim unless you
tell it to.

Before it connects to a hub, the server asks it `GET http://<hub>:8089/health`. Only Harmony-NG's
answer (`"service": "hub_daemon"`) counts; stock firmware and [Melodious](https://github.com/schlambos/harmony-hub-control),
which keeps Logitech's protocol, have nothing on 8089 and are used through aioharmony as before. The
backend each hub uses is `backend` in `harmony_get_status`:

| Hub runs                      | `backend` in config.json | What the server uses                                                   |
| ----------------------------- | ------------------------ | ---------------------------------------------------------------------- |
| Stock firmware, or Melodious  | `auto` (default)         | Logitech's protocol on 8088 (aioharmony)                                |
| Harmony-NG                    | `auto` or `harmony-ng`   | Harmony-NG's API on 8089 with the hub's `token`; nothing on 8088        |
| Harmony-NG, shim on           | `stock`                  | The shim on 8088, **unauthenticated**, by your choice; never asks 8089  |

A Harmony-NG hub without a token, or whose token the hub refuses (HTTP 401 or 403), shows as
`reachable: false` with a `problem` that says how to fix it, and every action on it is refused with
that sentence; the server doesn't retry a refused token until it restarts. A hub converted to
Harmony-NG while the server runs is noticed after its connection drops (it reboots), with no restart;
once a hub has answered as Harmony-NG it stays on its own API until the server restarts, so a hub
that reboots or times out can't slip back onto its shim.

### Creating a token

Tokens exist only while the hub's authentication is on (Harmony-NG's docs/API.md, section 11). Until
then every client on your network is an admin on port 8089, so turn it on anyway:

1. In Harmony-NG's web UI (`http://<hub>:8089/`), System page, "User Accounts & Access Control": set an
   admin name and password, tick "Require authentication", save.
2. Ask the hub for a personal access token with role `user`, which is all this server needs (it reads
   status, devices and activities, starts and powers off activities, and sends commands). From any
   machine on your network (curl asks for the admin password):

   ```sh
   curl -u admin -H "Content-Type: application/json" \
     -d '{"name": "mcp-server-harmony", "role": "user"}' http://<hub>:8089/api/auth/tokens
   ```

   The answer's `"token"` (`pat_` and 32 hex digits) is shown only this once.
3. Put it in `config.json` for that hub (never on the command line or in the environment), keep the
   file readable only by you, and restart the server:

   ```json
   { "host": "192.0.2.62", "name": "Office", "backend": "harmony-ng", "token": "pat_..." }
   ```

4. `mcp-server-harmony doctor` should show the hub with `firmware`, `token`, `api` and `catalog` OK.

The token travels to the hub in plain HTTP (an `Authorization: Bearer` header, on the REST calls and
the WebSocket upgrade), as Harmony-NG's API offers no TLS: anyone who can watch your LAN traffic can
read it. That is the trust model of the LAN itself, the same one the stock hub's unauthenticated 8088
already has; put the hubs on a network you trust. To revoke it, delete the token on the hub
(`DELETE /api/auth/tokens?id=tok_...`, as the admin).

### What works on a Harmony-NG hub

Harmony-NG stores less than a Logitech hub about each activity: it names the activity's devices and its
start and stop sequences, but not which device gets which button, nor what power and input each device
should be on (the `fixit` a Logitech config has). So, tool by tool:

| Tool | On a Harmony-NG hub |
| ---- | ------------------- |
| `harmony_get_status`, `harmony_list_activities`, `harmony_list_devices`, `harmony_get_history` | As on a stock hub; `firmware` is the Harmony-NG version |
| `harmony_start_activity`, `harmony_power_off`, `harmony_set_sleep_timer` | As on a stock hub. `force` on a power off skips this server's busy guard only: Harmony-NG queues a power off behind a running start (`H-FORCE-OFF` was already contradicted on stock) |
| `harmony_send_command`, `harmony_tune_channel` | With `device`, as on a stock hub. Without it, through the hub's own key map for the running activity ([below](#through-the-running-activity-on-harmony-ng)), when its firmware lists the `activity_keys` capability (Harmony-NG 4.0.0 and later); taps only. On older firmware they refuse, list the activity's devices, and say which firmware can do it |
| `harmony_list_commands` | For a device; for the running activity, the keys of the hub's key map, each with device `resolved by the hub when pressed`. Another activity has no buttons to list, so it refuses |
| `harmony_describe_activity` | Lists the activity's devices with power and input `unknown`, and no button groups |
| `harmony_fix_device` | Refuses: nothing on the hub says what the activity expects of the device. Press the command yourself |
| `check`, `export` (CLI) | Leave the hub alone: they speak only Logitech's protocol. `doctor` checks it on 8089 |

Every safety rule applies the same way on both backends: the busy guard during a start or power off
(from the hub's pushed `activity_state`), rate limits, the volume-up cap, dry run, the multi-hub
rules, the sleep timer and history.

#### Through the running activity on Harmony-NG

A Harmony-NG activity doesn't say which device gets which button, but the hub can look a key up the way
its remote does: in a remote slot's key map, for the running activity (Harmony-NG's docs/API.md 4.12,
open to a `user` token). So `harmony_send_command("VolumeUp")` without a device reads the keys the map
runs now (`GET /api/activity-keys`), resolves the name against them (the exact name, then the same
loose match as everywhere else), and asks the hub to tap it (the WebSocket's `activity_key`). The hub
picks the device and says which, and the result says it too. Which slot is the hub's `remote_slot` in
`config.json` (default 1). This server never reads the key maps themselves, which are admin-only.
None of this has been tried on a Harmony-NG hub yet (`H-NG-ACTIVITY-KEYS`, HARDWARE_VALIDATION step 15.10).

A key in a map can be bound to more than a device command: an activity start or stop, Help, the hub's own
sleep timer, or a layer that sends other keys elsewhere. Only the hub's answer says which, so:

- The result says plainly what the hub did ("Red is bound to an activity start ...: Office switched from
  Watch TV to Watch Shield"). The first key that isn't a device command ends the call: the presses after
  it are not sent, and the result says so. An activity change is waited for, like `harmony_start_activity`,
  and history records it once, as this server's.
- Such a key goes through every guard a press has (busy guard, rate limit, volume-up cap, dry run), and is
  refused while this hub's activity limit is spent, since any key may turn out to start or stop an
  activity; one that did takes that limit's token.
- The remote's Off key, `PowerOffActivity`, is not offered and is refused by name: that is
  `harmony_power_off`. Holding a key is refused: taps only.
- `harmony_send_command` stays `everyday`: what a key can cause is a press, an activity start
  (`everyday`), a power off or the hub's sleep timer (`power-off`), Help or a layer, none above it.

When the hub can't resolve a key it sends nothing and says why: no map for the slot (`device=` still
works, or set `remote_slot`), nothing bound to the key (the result lists the keys that are), no activity
running, or its remote service is down.

### Sleep timer

"Turn the bedroom TV off in 45 minutes" is `harmony_set_sleep_timer(minutes=45)`. A model only acts when
it is called, so the server, which is long-lived and holds the hub connection, keeps the timer.

- It runs the same power off as `harmony_power_off`, so the busy guard, the rate limit and dry run apply.
  If the hub is mid-sequence or unreachable when it fires, it retries every 15 s for 5 minutes, then
  gives up and keeps the reason.
- With no `hub`, exactly one hub must be on (the `harmony_power_off` rule). A hub that is off is refused.
  `minutes=0` cancels (with no `hub`, the one hub that has a timer). A new timer replaces the old one.
- The hub being powered off before it fires, by anyone, drops the timer. Switching activities keeps it.
- Nothing can notify the model when it fires, so `harmony_get_status` shows each hub's `sleep_timer`
  (`fires_at`, `minutes_left`, `retrying`) while pending and `last_sleep_timer` (fired, cancelled or
  failed, and why) afterwards.
- **It lives in this server's memory only, and is not saved.** Under `serve --http` it outlives the chat;
  over stdio the server exits when the MCP client closes, and the timer goes with it. A TV that turns
  itself off after a restart, long after anyone remembers asking, is worse than a lost timer.

## Install

```sh
python -m venv ~/.venvs/harmony && . ~/.venvs/harmony/bin/activate
pip install mcp-server-harmony
```

From source instead (for the newest code, or to run the tests):

```sh
git clone https://github.com/SDNick484/mcp-server-harmony.git && cd mcp-server-harmony
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]" && pytest
```

Requires Python 3.11+.

## First contact

There's no pairing: a hub's local API answers anything on the LAN at **TCP 8088**.

```sh
mcp-server-harmony discover                       # SSDP: lists hubs that answer
mcp-server-harmony check --discover               # ...and adds them all
mcp-server-harmony check --host 192.0.2.60      # or one at a time, by IP
mcp-server-harmony doctor                         # each hub, layer by layer, with hints
mcp-server-harmony call start_activity activity="Den/Watch TV"     # one tool, as the model calls it
```

`check` connects, prints the hub's name, activities and devices (the exact names the model
will use), and adds the hub to `~/.config/mcp-server-harmony/config.json` with its name. Plain
`check` rechecks every configured hub. SSDP is multicast, so it doesn't cross VLANs or guest
networks; `--host` always works.

Before any of that, both ask the hub whether it runs [Harmony-NG](#harmony-ng-hubs), and leave one that
does alone (`check` doesn't save it): add it to `config.json` with its token by hand.

`doctor` shows each hub's backend (stock or Harmony-NG, and why), then checks TCP, provisioning, the
websocket and the catalog for each stock hub, and the token, the API on 8089 and the catalog for each
Harmony-NG hub, and warns about
activity names that more than one hub has. `doctor --dump DIR` saves a redacted copy of each
hub's config for `tests/fixtures/recorded/`.

## Export your setup

Logitech stopped making Harmony in 2021, and a hub can only be set up through Logitech's cloud,
so your setup (devices, what each activity turns on and which input it picks, where each button
goes) lives only on the hub and in that cloud. `export` writes it down:

```sh
mcp-server-harmony export                       # every configured hub, into export/ in the config folder
mcp-server-harmony export --dir ~/harmony --host 192.0.2.60 --redact
```

For each hub it writes two files, readable by you only:

- `<hub>.json`: the hub's full config as it returned it, with Logitech account identifiers removed
  (the same scrub as `doctor --dump`). Addresses stay in, since this is your own record; `--redact`
  masks IPs and MACs for sharing.
- `<hub>.md`: a worksheet for rebuilding the setup on another remote (Sofabaton, Unfolded Circle,
  Home Assistant, ...): a devices table, then each activity with every device's expected power
  and input and which device gets each group of buttons, then every device's command names.

**What it is not: a backup.** The hub's local API returns command *names*, not the IR codes behind
them, and nothing can be written back to a hub. It is a record to rebuild from: the new remote
finds each device in its own database by manufacturer and model, or learns the codes from your
Harmony remote. Expected power and input come from each activity's `fixit` data (`H-FIXIT`);
where an activity has none, the worksheet says unknown.

## Use it with an MCP client

Local (stdio): Claude Code and Claude Desktop launch it themselves. With
[uv](https://docs.astral.sh/uv/) installed, `uvx` fetches and runs the published package, so there's no
venv to manage. In Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "harmony": { "command": "uvx", "args": ["mcp-server-harmony"] }
  }
}
```

Or point `command` at the venv you installed into (`~/.venvs/harmony/bin/mcp-server-harmony`; on
Windows, `...\Scripts\mcp-server-harmony.exe`). Run `check` first (`uvx mcp-server-harmony check --host <ip>`):
the server reads the hubs from its `config.json`, so the client config needs no settings. Alternatively,
pass the hub addresses directly in the client config with `"env": {"HARMONY_HOSTS": "192.0.2.60,192.0.2.61"}`.
Claude Desktop doesn't see your shell's `PATH`, so if it can't start `uvx`, give its full path (`which uvx`, or
`where uvx` on Windows).

For Claude Code: `claude mcp add harmony -- uvx mcp-server-harmony`.

Things you can ask:

- *"What's on in the living room?"*
- *"Start Watch Shield in the den and turn the volume down 3 steps."*
- *"Tune the living room TV to ESPN"* (or *"tune to 9.1"*).
- *"Turn the bedroom TV off in 45 minutes."*
- *"How long was the office TV on today, and was it turned on from the remote?"*
- *"The den TV didn't come on with the activity. Fix it."*
- *"I'm moving to a Sofabaton X2 — write a checklist for rebuilding all my Harmony activities there."*

As a service (Streamable HTTP), to share one instance between Claude Code, Claude Desktop and
the mobile app through a Cloudflare Tunnel with Cloudflare Access in front:

```sh
CF_ACCESS_TEAM_DOMAIN=<team>.cloudflareaccess.com CF_ACCESS_AUD=<aud tag> \
  mcp-server-harmony serve --http --public-host mcp.example.com     # 127.0.0.1:8713/harmony/mcp
```

`GET /healthz` answers 200 while at least one hub is connected and 503 when none is (or before
the server has started), for a load balancer or `supervise-daemon` check. `GET /harmony/mcp/healthz`
(the route under the MCP path, the one a tunnel that routes only that path reaches) answers the same.
It doesn't contact the hubs, and it's answered before the Access check, so its body is only
`{"status": ...}` plus `"commit"` and `"repo"` when the install script stamped them (from
`/opt/mcp-server-harmony/COMMIT`).

Every request must carry a valid Access JWT (`Cf-Access-Jwt-Assertion`). The checks and the
flags are documented in `src/harmony_mcp/remote.py`. The Host-header (DNS-rebinding) checks stay on
even with `--bind 0.0.0.0`: for LAN clients, also pass `--public-host <this machine's LAN IP>`.

### As an OpenRC service on Alpine (e.g. a Proxmox LXC)

`deploy/alpine/` installs it the same way as mcp-server-webos, so the two can share an LXC: a venv
in `/opt/mcp-server-harmony`, a `mcp-harmony` system user, settings in
`/etc/mcp-server-harmony/env`, the hub list in `/var/lib/mcp-server-harmony/config.json`, and
`supervise-daemon` restarting it if it exits. The LXC needs TCP 8088 to each hub.

```sh
git clone https://github.com/SDNick484/mcp-server-harmony.git && cd mcp-server-harmony
sh deploy/alpine/install.sh                                # as root; re-run to upgrade
su -s /bin/sh mcp-harmony -c 'HARMONY_CONFIG_DIR=/var/lib/mcp-server-harmony \
  /opt/mcp-server-harmony/venv/bin/mcp-server-harmony check --host <hub ip>'    # once per hub
vi /etc/mcp-server-harmony/env                             # public host and Access settings
rc-update add mcp-server-harmony default && rc-service mcp-server-harmony start
```

Logs are in `/var/log/mcp-server-harmony/server.log`. CI runs `deploy/alpine/smoke-test.sh` in a
stock `python:3.12-alpine` container: install, the test suite on musl, the service under OpenRC,
and an MCP call over HTTP reaching a simulated hub.

#### Deployed on every merge (optional)

`deploy/app.toml` is the manifest for [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release
mode, which deploys every merge to `main` whose checks passed and puts the previous release back if
the new one does not come up reporting its commit on `/healthz`. It builds each commit as an
unprivileged user with `deploy/release/build.sh` (a venv and `run.sh`, nothing else), installs it as
`/opt/mcp-server-harmony/releases/<sha>`, and points `/opt/mcp-server-harmony/current` at it. The
OpenRC script uses `current` when it exists and the plain install otherwise, so one host can move
from `install.sh` to release mode without a reinstall: the settings in
`/etc/mcp-server-harmony/env` and the hub list in `/var/lib/mcp-server-harmony` are never touched
(the deployer snapshots the state directory before each deploy and restores it with a failed one).
On the deploy host, once:

```sh
# as root, after `sh deploy/alpine/install.sh` has been run at some point (user, settings, service)
vim /etc/ha-deploy/projects.conf      # this server's line: mode=release repo=... user=mcp-harmony health=...
rc-service ha-deploy reload
su -s /bin/sh deploy -c 'git -C /srv/mcp/mcp-server-harmony pull --ff-only'
su -s /bin/sh deploy -c 'ha-deploy adopt mcp-harmony --sha "$(git -C /srv/mcp/mcp-server-harmony rev-parse HEAD)"'
rc-update add mcp-server-harmony default
```

From then on, run the one-off commands from the release:
`su -s /bin/sh mcp-harmony -c 'HARMONY_CONFIG_DIR=/var/lib/mcp-server-harmony /opt/mcp-server-harmony/current/venv/bin/python -m harmony_mcp check --host <hub ip>'`.

The CI `release` job (`deploy/release/rehearse.sh`) runs that adoption with the real deployer in an
`alpine:3.24` container, then a deploy of a second commit, and a deploy of a commit that cannot start,
which must end with the previous release running again.

### In a container (optional)

`deploy/docker/Dockerfile` builds a non-root image (user 10001) with the hub list in the `/data` volume:

```sh
docker build -f deploy/docker/Dockerfile -t mcp-server-harmony .
docker run --rm -v harmony-data:/data mcp-server-harmony check --host <hub ip>    # once per hub
docker run -d --name harmony -p 127.0.0.1:8713:8713 -v harmony-data:/data \
  -e MCP_HTTP_BIND=0.0.0.0 -e CF_ACCESS_TEAM_DOMAIN=<team>.cloudflareaccess.com -e CF_ACCESS_AUD=<aud tag> \
  mcp-server-harmony
```

Inside the container the server has to listen on `0.0.0.0`, which it refuses without the Access settings.
The container needs TCP 8088 to each hub; `discover` (SSDP) only finds hubs with `--network host`. CI builds
the image and checks that it runs as non-root and that `serve --http` answers `/healthz`
(`deploy/docker/smoke-test.sh`).

## Configuration

| Setting                  | Default                               | What it does                                                    |
| ------------------------ | ------------------------------------- | --------------------------------------------------------------- |
| `HARMONY_HOSTS`          | *(from `config.json`)*                | Comma-separated hub addresses; replaces the file's list         |
| `HARMONY_CONFIG_DIR`     | `$XDG_CONFIG_HOME/mcp-server-harmony` | Where `config.json` lives                                       |
| `HARMONY_DRY_RUN`        | off                                   | Read the hubs, send nothing that changes anything (`serve --dry-run` too) |
| `HARMONY_LOG_UNREDACTED` | off                                   | Don't mask IPs and MACs in logs (`--no-redact`); secrets stay masked |
| `HARMONY_HISTORY`        | on                                    | `off` stops recording activity changes (see Activity history); beats `"history"` in `config.json` |
| `HARMONY_FEEDBACK`       | off                                   | `on` adds the `harmony_send_feedback` tool (see [Feedback](#feedback-off-by-default)); beats `"feedback"` in `config.json` |
| `HARMONY_VOLUME_UP_LIMIT` | 20                                   | Volume-up presses allowed per hub in any 5 minutes, 1-20; beats `"volume_up_limit"` in `config.json` |
| `MCP_ALLOWED_SERVICE_TOKENS` | *(none)*                          | `serve --http` only: comma-separated Cloudflare Access service-token client IDs (e.g. `token-1.access`) admitted as automated callers; unset admits none (403) |
| `MCP_AUTOMATION_TIERS`   | `read,power-off`                      | `serve --http` only: what an admitted service token may use; may add `everyday`, never `costly` (see [Who may call what](#who-may-call-what)) |

`config.json` (written by `check`, safe to edit by hand):

```json
{
  "hubs": [
    { "host": "192.0.2.60", "name": "Living Room" },
    { "host": "192.0.2.61", "name": "Den" }
  ]
}
```

Per hub, also:

| Key       | Default | What it does |
| --------- | ------- | ------------ |
| `backend` | `auto`  | `auto`: ask the hub whether it runs Harmony-NG (see [Harmony-NG hubs](#harmony-ng-hubs)) and use its own API if so. `stock`: use Logitech's protocol on 8088 and never ask; on a Harmony-NG hub that is its **unauthenticated** shim, by your choice. `harmony-ng`: always Harmony-NG's API, never 8088 |
| `token`   | *(none)* | A Harmony-NG personal access token (`pat_...`), for its own API ([Creating a token](#creating-a-token)). Only here: never on the command line or in the environment. Redacted in logs and shown nowhere |
| `remote_slot` | `1` | Harmony-NG only: the remote slot (1 to 6) whose key map resolves a press without a device ([Through the running activity on Harmony-NG](#through-the-running-activity-on-harmony-ng)). Slot 1 is the first remote paired with the hub |

```json
{ "host": "192.0.2.62", "name": "Office", "backend": "harmony-ng", "token": "pat_..." }
```

A `config.json` holding a token should be readable by you only (`chmod 600`; the Alpine service's
state directory already is). The server reports one that isn't, and `check` writes the file
owner-only. A top-level `"ng_port"` moves the Harmony-NG probe and API off 8089; like `"port"`, only
the simulator needs it.

`name` is optional: without it, the hub's own name is used once it connects. Write your own to
call a hub something else; `check` fills in missing names but never replaces one. A hub also
answers to its address. Optionally add `"protocol": "WEBSOCKETS"` (or `"XMPP"`) to skip the
transport race. `HARMONY_HOST` (one hub) and the older `{"host": ...}` form still work.
Problems (a host with a port, duplicate hosts or names, invalid JSON) are reported by name at
startup and by `doctor`. `"history": false` turns off the activity history (or `HARMONY_HISTORY=off`).

**Channel favorites.** A hub may also have a `channels` map, a name for each channel number
`harmony_tune_channel` can press (lineups differ per TV provider, so they belong to a hub):

```json
{ "host": "192.0.2.60", "name": "Living Room", "channels": { "ESPN": "702", "KQED": "9.1" } }
```

Numbers are strings of up to 6 digits with at most one `-` or `.`; a bad entry is skipped and reported
like any other config problem. `check` keeps the map when it rewrites the file, and
`harmony://hubs/{hub}` shows it.

## Tools

| Tool                      | What it does                                                                                     |
| ------------------------- | ------------------------------------------------------------------------------------------------ |
| `harmony_get_status`      | Start here: every hub's name, reachable, backend (`stock` or `harmony-ng`), any `problem`, firmware, on/off, running activity, and any `transition`; also `server_version` and, when the installer recorded it, `commit` |
| `harmony_list_activities` | Activities on each hub, with `ref`, marking the running ones                                    |
| `harmony_list_devices`    | Devices on each hub, with `ref`, manufacturer, model and command count                          |
| `harmony_list_commands`   | Commands for an activity or device (default: the running activity), and which device gets each  |
| `harmony_start_activity`  | Start an activity and wait until its hub finishes; `unchanged` if it's already running          |
| `harmony_power_off`       | Run a hub's power-off (or `hub="all"`); `unchanged` if it's already off; `force` sends it anyway |
| `harmony_send_command`    | Press a command 1-10 times (`repeat`), optionally held (`hold_ms`) or spaced (`delay_ms`)      |
| `harmony_describe_activity` | Read-only: the devices an activity involves with expected power (on/off/unknown) and input, and which device gets each button group |
| `harmony_set_sleep_timer` | Turn a hub's TV system off in 1-720 minutes (`minutes`; 0 cancels); a new one replaces the old; see [Sleep timer](#sleep-timer) |
| `harmony_tune_channel`    | Press a channel number (`702`, `5.1`, `5-1`) or a favorite's name as one digit sequence; `enter` adds a select press |
| `harmony_get_history`     | What each hub's activity changed from and to, and when, newest first (or `after_seq` to catch up) |
| `harmony_fix_device`      | The Help button for one device: given what is true (`is_off`, `is_on`, `wrong_input`), resend its power or input toward what the running activity expects; see [Fixing one device](#fixing-one-device) |
| `harmony_send_feedback`   | **Off by default** (`HARMONY_FEEDBACK=on`; not listed otherwise). Saves a report about this server's tools in a local file and returns a prefilled issue link for you to read and open; see [Feedback](#feedback-off-by-default) |

Every tool except `harmony_get_status` and `harmony_send_feedback` takes an optional `hub`. Actions return
`{hub, outcome: done | unchanged | dry_run | error, detail, sent}`, where `sent` lists the frames
that went to the hub. The server also offers resources (`harmony://hubs`,
`harmony://hubs/{hub}`) with each hub's catalog, a `fix_stuck_remote` prompt for the
Shield's Bluetooth keyboard getting stuck, a `fix_activity` prompt that checks each device in the
running activity and calls `harmony_fix_device` where one is out of step, and a
`migrate_to_another_remote(target)` prompt that describes every activity and writes a rebuild
checklist for the remote you name (the chat version of [`export`](#export-your-setup)).

There is deliberately no tool that returns a hub's raw config: it is tens of kilobytes that a
model has no use for. `harmony_describe_activity` returns the part that matters, and `export`
writes the whole config to a file.

`harmony_describe_activity` reads each activity's `fixit` data from the hub's config (`H-FIXIT`,
checked against the Harmony app on two activities, firmware 4.15.600). When an activity has none, it says `expected_state:
"unknown"` and reports power as `unknown` rather than guessing.

### Fixing one device

A hub can't see its devices: it remembers what it last told each one. When a TV misses its power-on,
or someone uses the TV's own remote, the activity looks on and the screen is dark. The physical
remote's Help button asks "is the TV on?" and resends one command. `harmony_fix_device(device,
problem)` is that button for a model:

- **It never reads a device's real state.** The caller says what is true: `is_off`, `is_on` or
  `wrong_input`, from the user ("the TV didn't come on") or from another server in the session that
  can read that TV or receiver. Checking across servers is the client's job, not this one's.
- **It only fixes toward what the running activity expects** (its `fixit`, the same data
  `harmony_describe_activity` shows). `is_off` for a device the activity wants on sends `PowerOn`, or
  `PowerToggle` when the device has no discrete on; `is_on` for a device it wants off sends `PowerOff`
  or `PowerToggle`; `wrong_input` sends the expected input's command. One press, through the same busy
  guard, rate limit and dry run as `harmony_send_command`. It doesn't restart the activity or change what
  the hub believes (`H-PRESS-UNTRACKED`).
- **The input is matched conservatively.** The hub names an input "HDMI 1" and its command
  `InputHdmi1`; only a command named `Input` plus the input's name (ignoring case, spaces and
  punctuation) counts, and only when exactly one does (`H-COMMAND-NAMES`). Otherwise nothing is sent and
  the device's input commands are listed so you can pick one with `harmony_send_command`. On a real LG
  the expected input was "Smart TV", which no command is named after; that is refused, not guessed.

The `fix_activity` prompt walks a whole activity this way, then falls back to restarting it.

### Who may call what

Every tool has an authorization tier. People (an Access login, or stdio) may use all of them; an Access
service token, if you admit one, gets only `MCP_AUTOMATION_TIERS` (default `read,power-off`):

- `read`: `harmony_get_status`, `harmony_list_activities`, `harmony_list_devices`, `harmony_list_commands`,
  `harmony_describe_activity`, `harmony_get_history`.
- `power-off`: `harmony_power_off`, and `harmony_set_sleep_timer` when it sets a timer (`minutes` above 0; 0
  cancels, which is `everyday`).
- `everyday`: `harmony_start_activity`, `harmony_send_command` (it can press any button, power-on and
  power-toggle included, so it is never `power-off`; on a Harmony-NG hub a key of its key map can also start
  or stop an activity, run Help, or set the hub's sleep timer, none of them above `everyday`),
  `harmony_tune_channel`, `harmony_fix_device` (it can send `PowerOn` or `PowerToggle`, so the same reasoning
  applies), and `harmony_send_feedback` when it is
  switched on (so an automated caller cannot file reports unless you add `everyday` to `MCP_AUTOMATION_TIERS`).
- `costly`: none is costly; no tool asks for confirmation.

A service token now gets 403 unless its client ID is in `MCP_ALLOWED_SERVICE_TOKENS`, even with no email
allow-list. The volume-up cap is separate from tiers and applies to every caller. More in
[mcp-server-shared](https://github.com/SDNick484/mcp-server-shared#what-each-caller-may-do).

### A session against the simulator

Two hubs that both have "Listen to Music". (Output from `simulate`, trimmed.)

```
> harmony_get_status
  {"dry_run": false, "hubs": [
    {"hub": "Living Room", "reachable": true, "power": "off", "current_activity": null, "transition": null, ...},
    {"hub": "Den", "reachable": true, "power": "off", "current_activity": null, "transition": null, ...}]}

> harmony_start_activity {"activity": "Listen to Music"}
  ERROR: Activity 'Listen to Music' exists on Living Room, Den; pass hub to choose.

> harmony_list_activities {"hub": "Den"}
  [{"hub": "Den", "name": "Watch TV", "ref": "Den/Watch TV", "running": false},
   {"hub": "Den", "name": "Listen to Music", "ref": "Den/Listen to Music", "running": false}]

> harmony_start_activity {"activity": "Den/Listen to Music"}
  {"hub": "Den", "outcome": "done", "detail": "Start Listen to Music on Den",
   "sent": ["runactivity activityId=39000002 (Listen to Music)"]}

> harmony_start_activity {"activity": "Watch Shield"}
  {"hub": "Living Room", "outcome": "done", "detail": "Start Watch Shield on Living Room", ...}

> harmony_send_command {"command": "VolumeUp", "repeat": 3}
  ERROR: Activities are running on Living Room (Watch Shield), Den (Listen to Music); pass hub to choose.

> harmony_send_command {"command": "VolumeUp", "hub": "Living Room", "repeat": 3}
  {"hub": "Living Room", "outcome": "done", "detail": "Send VolumeUp x3 to Onkyo AV Receiver on Living Room",
   "sent": ["holdAction press+release Onkyo AV Receiver/VolumeUp", ...]}

> harmony_power_off
  ERROR: Several hubs are on (Living Room, Den); pass hub, or hub='all' for every one.

> harmony_power_off {"hub": "all"}
  {"results": [{"hub": "Living Room", "outcome": "done", "detail": "Power off Living Room", ...},
               {"hub": "Den", "outcome": "done", "detail": "Power off Den", ...}]}
```

### Activity history

`harmony_get_history(hub, limit, after_seq)` answers "what was on at 9 last night?", "how long was the
office TV on today?" and "did someone turn the bedroom TV on from the remote?". The hub pushes every
activity change over the websocket this server already holds open, including ones made with the
physical remote or the Harmony app, and the server keeps them. It is the counterpart of
`sofabaton_get_recent_presses`: newest first, or oldest first after `after_seq`, with `last_seq` to
poll from.

Each change records when (UTC), the hub, what it changed from and to (`null` is everything off), how
long the previous state lasted, and where it came from. `source` is `this_server` for a start or power
off this server sent and `elsewhere` for everything else (the remote, the Harmony app, Home
Assistant); the hub doesn't say who asked, so those three can't be told apart. A change found only by
re-reading the state after a reconnect is marked `noticed_late`: it happened at an unknown time while
the socket was down, and `at` is when it was noticed.

The first state read after the server starts is not a change. It is recorded as `recording_started`
with that state, so a gap reads as "not recorded" and not "nothing happened". Over stdio the server
only runs while the MCP client does, so those gaps are normal. `previous_lasted_at_least` is true when
the previous state began before recording did, so its duration is a minimum.

`mcp-server-harmony call` only reads the history: `call get_history` shows what a server recorded,
but a `call` never adds to the file, not even the `recording_started` marker (otherwise a few
`call get_status` runs would fill it with markers). `serve` (stdio and `--http`) records as above. If a
server is running, a change a `call` makes is pushed to it by the hub and recorded there as `elsewhere`,
so it is not written twice. A `call` made while no server runs leaves no record. Because a server may be
appending while a `call` reads, a half-written last line is skipped, never an error.

### Feedback (off by default)

`harmony_send_feedback(kind, summary, tool, detail, source)` is an experiment, so it is off: with the switch
off the tool is not in `tools/list` at all. A model that works around a flaw in a tool (five calls because a
list has no filter, a guess because an error did not say what to try) still gets the right result, and nobody
learns the flaw exists; this tool lets it say so. It is the pilot of a module shared with the sibling servers.

- **Switch.** `HARMONY_FEEDBACK=on` or `"feedback": true` in `config.json`; the environment wins, and a value
  that is neither on nor off is reported at startup and by `doctor` and leaves it off. Restart to change it. For
  the OpenRC service, add `HARMONY_FEEDBACK=on` to `/etc/mcp-server-harmony/env` and
  `rc-service mcp-server-harmony restart`; remove the line (or set `off`) and restart to turn it off again.
- **File.** Each report is one line of `feedback.jsonl` in the config directory, readable by you only (mode
  0600), newest 200 kept, at most 5 new reports per hour. A repeat of a report adds to its count instead of a
  line. A record has the kind, the tool, the summary, an optional detail, whether the model or you asked for it,
  this server's version and when. Never a hub address: every configured hub's host is taken out, and addresses,
  MACs, e-mail addresses and secrets in a recognised form (`logsafe`) are masked. Hub and activity names are
  your own words and stay as written. A failure to write is reported in the result and never an error. To forget
  what was kept, delete the file.
- **Nothing is sent.** There is no telemetry and no API call. The tool returns a prefilled "new issue" link for
  this repository and tells the model to offer it to you, not to open it. Opening it is the only step where text
  can become public, so read what it contains first: it was written by an assistant, and the scrub cannot know
  what is private in free text (a password written as `password=...`, say).
- **Nothing reads reports back.** No tool lists earlier reports: they are data for a person to judge, and a tool
  returning them would hand model-written text back to a model as if it were fact.

## Safety design

- **The hub's own config is the allow-list.** Activity, device and command names are resolved
  against what the hub already knows. There's no way to send a raw IR code, an unknown device
  id, or a command from one device to another.
- **Left out on purpose:** `sync` (talks to Logitech's cloud), the hub's `change_channel` engine
  command, and anything that edits the hub's configuration. Tuning works by digit presses
  (`harmony_tune_channel`), each one a command the hub's config already lists and resolved through
  the catalog like any other press, so the allow-list still bounds it; `change_channel` would hand
  the hub a free-form channel and skip that.
- **No interleaving with activity sequences.** While a hub is starting an activity or powering
  off, its commands are refused with "busy, try again", since a press mid-sequence can land on
  a device that's still warming up. The one exception is `harmony_power_off(force=true)`, for a sequence
  that never finishes (a device that never answers its warm-up): it skips this server's own busy
  guard and sends the power off anyway. It still counts against the rate limit, and with no `hub`
  it only acts on hubs that are on or mid-sequence. The hub itself can still say no: on a real hub
  a forced power off during a normal start was refused with "Activity in progress", just as the
  physical remote ignores Off then (`H-FORCE-OFF`, hardware-contradicted). Whether `force` helps a
  hub that is truly stuck hasn't been tested.
- **Rate limits and caps, per hub.** Per call: at most 10 repeats, held up to 3 s, 100-2000 ms
  apart, 15 s in total. Across calls (a model in a loop): 20 presses in a burst, then 4 a
  second; 4 activity changes in a burst, then one per 15 s. A call over the limit is refused
  whole, never half-sent. A channel number is one sequence of up to 8 presses, 400 ms apart, charged
  and refused as a whole.
- **Volume up is capped, per hub: at most 20 presses in any 5 minutes.** A hub can't read the
  receiver's level, so every press is one step louder; the receiver's own server caps a level it is
  set to (`max_volume`), but not presses sent through the hub. A held volume-up press is refused
  (most receivers keep turning up while it's held). Volume down and mute are never limited.
  `"volume_up_limit"` in `config.json` or `HARMONY_VOLUME_UP_LIMIT` lowers the cap (1-20).
- **Activity history is a record of viewing habits, kept on your own disk.** It stores, per change: the
  time, the hub's name, the activity names before and after, how long the previous one lasted, and
  whether this server or something else caused it. No addresses (a hub known only by its address is
  stored masked, `x.x.x.20`), no commands, no device names. It is held in memory (the newest 1000
  events) and appended to `history.jsonl` in the config directory (`HARMONY_CONFIG_DIR`, by default
  `~/.config/mcp-server-harmony`), which is created readable by you only (mode 0600) and trimmed to
  the newest events. To turn it off, set `HARMONY_HISTORY=off` or `"history": false` in
  `config.json`: nothing is then recorded, in memory or on disk, and `harmony_get_history` says so.
  To forget what was kept, delete the file. If the file can't be written (a read-only disk), that is
  logged once and history carries on in memory.
- **Fixing a device sends power only on a report that disagrees with the activity.**
  `harmony_fix_device` acts on the caller's word, so it refuses, sending nothing, when that word agrees
  with what the activity expects (`is_off` for a device it leaves off: a toggle then would turn it on),
  when the activity's expected state is unknown (no `fixit`, or that device's power isn't given), when
  the device is powered by hand or steps through its inputs, when no activity is running or one is
  starting or powering off, and when no single command clearly selects the expected input. Its arguments
  never become a command string: the device is resolved through the catalog and the command is one that
  device already has. A toggle flips whatever the device is in, so a second call is a second flip; the
  tool says so when it sends one.
- **Dry run.** `serve --dry-run` (or `call --dry-run`) reads the hubs and reports what it
  would send.
- **Resilient.** Each hub reconnects with backoff, and re-reads its state after a reconnect. If the
  connection task itself crashes, it's logged and restarted (also with backoff) instead of leaving the
  hub offline until the server restarts.
  An offline hub doesn't block the others, and shutdown is bounded per hub.
- **No unauthenticated port by surprise.** A hub running Harmony-NG is driven through its own API with
  its token, never over 8088 (its Logitech shim has no authentication) unless `config.json` says
  `"backend": "stock"` for it, and a hub that once answered as Harmony-NG isn't sent back there by a
  later failed probe. The token goes only in the `Authorization` header: no redirect is followed (it
  would carry the header elsewhere), a refused token (401/403) is not retried, and it is never in a log
  line, an error, `export` or a tool result.
- **Logs are redacted**: IP addresses and MACs (unless `--no-redact`), and always secrets (JWTs,
  bearer tokens, keys, URL passwords, and Harmony-NG tokens: the configured one and anything shaped
  like one). They go to stderr; stdout is the MCP transport.
- Every tool carries a title and MCP annotations. Nothing is marked destructive (activities and
  button presses change what's on, not data). `harmony_send_command` is non-idempotent,
  since VolumeUp twice is +2.

## Troubleshooting

| Message                                                   | Meaning                                                                                       |
| --------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| `No Harmony hub configured.`                              | Run `check --host <ip>` once per hub, or set `HARMONY_HOSTS` (in the client's config)         |
| `Can't reach the Harmony hub 'Den' at ...`                | Offline, its IP changed, or TCP 8088 is blocked (a VLAN in between). Other hubs keep working |
| `Office runs Harmony-NG <version>. ... none ...`           | The hub runs [Harmony-NG](#harmony-ng-hubs) and `config.json` has no `token` for it: [create one](#creating-a-token) |
| `Office runs Harmony-NG and refused this server's token`   | The token is mistyped, revoked, or its account is gone. Create a new one and restart the server |
| `... runs Harmony-NG, whose activities don't say which device gets which button` | Name the device (`device=`): a Harmony-NG activity routes no buttons |
| `... exists on Living Room, Den; pass hub to choose.`     | The name is on more than one hub: the model should ask which TV, or use a ref                |
| `Den is busy starting ...`                                | An activity is mid-sequence. Wait until `harmony_get_status` shows `transition: null`; if it never clears, `harmony_power_off(force=true)` (the hub may still refuse a power off mid-start, "Activity in progress") |
| `Rate limit: refusing to ...`                             | Many presses in a short time. Wait and retry if it was deliberate                            |
| `Volume-up limit on ...`                                  | 20 volume-up presses in 5 minutes. Set a level with the receiver's or TV's own volume tool instead |

`doctor` says which layer failed for each hub and what to check.

## Development

```sh
pip install -e ".[dev]"
pytest -q           # everything, no hardware: real aioharmony against fake hubs over real sockets
ruff check . && ruff format --check . && mypy
```

The simulator runs the same fake hubs as real services on 127.0.0.1 and 127.0.0.2:

```sh
mcp-server-harmony simulate --write-config /tmp/hcfg     # two hubs; --hubs 1 for one, --flaky N to drop connections
HARMONY_CONFIG_DIR=/tmp/hcfg mcp-server-harmony doctor
```

(On macOS, add the second loopback address first: `sudo ifconfig lo0 alias 127.0.0.2`.)
`simulate --ng` adds a Harmony-NG hub, Office, on 127.0.0.3 (`sim/fake_ng_hub.py`: its 8089 API and
WebSocket, with authentication on and a made-up token that `--write-config` puts in `config.json`); on
macOS alias 127.0.0.3 too.

What the tests cover:

| File                  | Covers                                                                                           |
| --------------------- | ------------------------------------------------------------------------------------------------ |
| `test_contract.py`    | The real aioharmony against the fake hub over a socket: the wire protocol, faults, reconnects     |
| `test_catalog.py`     | Parsing a hub's config into the allow-list                                                       |
| `test_client.py`      | One hub: start, power off, presses, the busy guard                                               |
| `test_multi_hub.py`   | Several hubs: ambiguity, refs, an offline hub, partial failures                                  |
| `test_tools.py`       | The MCP contract the model sees (schemas, annotations, structured results)                      |
| `test_safety.py`      | Dry run, rate limits, caps, config validation, shutdown                                          |
| `test_sleep_timer.py` | The sleep timer: firing, replace, cancel, retries, dropping, shutdown, several hubs              |
| `test_tooling.py`     | `doctor`, `discover`, `call`, `simulate`, log redaction                                           |
| `test_recorded.py`    | Replays configs captured from real hubs (`doctor --dump`)                                        |
| `test_assumptions.py` | Every assumption appears here and in HARDWARE_VALIDATION.md                                     |
| `test_export.py`      | `export` against the fake hub: both files, owner-only, no account identifiers, `--redact`        |
| `test_channels.py`    | Tuning: channel numbers, favorites, the digit sequence, and the `-`/`.` lookup fix                |
| `test_fix_device.py`  | `harmony_fix_device`: each problem, every refusal, input matching (also on the recorded configs), dry run, the `fix_activity` prompt |
| `test_feedback_tool.py` | `harmony_send_feedback`: off by default, the switch, scrubbing, repeats, a failed write          |
| `test_firmware.py`    | The Harmony-NG probe against every answer (Melodious's included), `backend` and `token`, a hub converted while running, mixed hubs, `doctor`/`check`/`export`, the token never shown |
| `test_ng_client.py`   | `NgApi` against the fake Harmony-NG hub over sockets: the catalog, auth (401, 403, no redirects), pushed state, presses as frames, reconnects |
| `test_ng_contract.py` | Every tool through MCP on a Harmony-NG hub: dry run, the busy guard, rate limits, the sleep timer, history, the refusals, mixed hubs, the token never shown |

## Verification status

These are the protocol assumptions the code depends on (claim, source, and for verified ones the
evidence, in `src/harmony_mcp/assumptions.py`). `hardware-verified` means seen working on a real hub;
`hardware-contradicted` means a real hub did something else; the rest are verified against the
simulator only:

| Assumption         | Confidence | Status         |
| ------------------ | ---------- | -------------- |
| `H-PORT`           | high       | hardware-verified |
| `H-PROVISION`      | high       | hardware-verified |
| `H-FRAMES`         | high       | hardware-verified |
| `H-CONFIG-SHAPE`   | high       | hardware-verified |
| `H-POWEROFF`       | high       | hardware-verified |
| `H-NAME`           | high       | hardware-verified |
| `H-START-SEQUENCE` | medium     | simulator-only |
| `H-FORCE-OFF`      | low        | hardware-contradicted |
| `H-PRESS-SILENT`   | medium     | simulator-only |
| `H-PRESS-ERROR`    | low        | simulator-only |
| `H-HOLD`           | low        | simulator-only |
| `H-CONFIG-PUSH`    | medium     | hardware-verified |
| `H-RECONNECT`      | high       | simulator-only |
| `H-SSDP`           | medium     | simulator-only |
| `H-TIMING`         | low        | hardware-verified |
| `H-FIXIT`          | medium     | hardware-verified |
| `H-DIGITS`         | medium     | hardware-verified |
| `H-ACTIVITY-PUSH`  | medium     | hardware-verified |
| `H-OFF-PUSH`       | low        | hardware-verified |
| `H-COMMAND-NAMES`  | medium     | simulator-only |
| `H-PRESS-UNTRACKED` | low       | simulator-only |
| `H-NG-HEALTH`      | medium     | simulator-only |
| `H-NG-AUTH`        | medium     | simulator-only |
| `H-NG-INVENTORY`   | medium     | simulator-only |
| `H-NG-STATE`       | medium     | simulator-only |
| `H-NG-PROGRESS`    | low        | simulator-only |
| `H-NG-START`       | medium     | simulator-only |
| `H-NG-SEND`        | medium     | simulator-only |
| `H-NG-CONFIG-PUSH` | medium     | simulator-only |
| `H-NG-ACTIVITY-KEYS` | medium   | simulator-only |

"High" means aioharmony itself depends on it, and Home Assistant's Harmony integration runs on
aioharmony. `test_assumptions.py` fails if this table and `assumptions.py` disagree.

## Roadmap

- Validate on hardware ([HARDWARE_VALIDATION.md](https://github.com/SDNick484/mcp-server-harmony/blob/main/HARDWARE_VALIDATION.md))
- Surface activity changes as MCP resource updates, once the Claude apps support subscriptions
- Publish to the MCP registry

## License

MIT. See [LICENSE](https://github.com/SDNick484/mcp-server-harmony/blob/main/LICENSE).
