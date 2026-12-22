# Hardware validation (Harmony)

This repo is tested against a wire-level fake hub (`src/harmony_mcp/sim/fake_hub.py`) driven by the
real aioharmony library, and on two physical Harmony Hubs (2026-10-14, 2026-11-04, 2026-11-12 and, for
steps 5 to 8 and 11 on the Bedroom Hub after it moved to the Melodious firmware, 2026-11-24),
which confirmed the `hardware-verified` entries in `assumptions.py`. This is the checklist for
confirming the rest. The steps are ordered so each one depends only on the
ones before it. Each step names the assumptions it confirms (ids and sources in
`src/harmony_mcp/assumptions.py`).

Plan on about 40 minutes for two hubs. `doctor` points at step 3 when a connection fails, so
keep the numbering if you edit this file.

## Before you start

- Both hubs powered, with the Harmony app able to control them (so the hubs themselves work)
- Their IP addresses (your router's client list; DHCP reservations save trouble later)
- The TVs in view, so you can see what each command does

```sh
git clone https://github.com/SDNick484/mcp-server-harmony.git && cd mcp-server-harmony
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q          # expect: all passed, 1 skipped (no recordings yet)
```

**Recording a result.** When a step confirms an assumption, set its `status` to
`"hardware-verified"` in `assumptions.py`. When it contradicts one, set
`"hardware-contradicted"`, put what you saw in `note`, and keep the output. Commit both. A
misspelled status fails at import, and `doctor` then lists a contradicted assumption on its own line
rather than counting it as unconfirmed (it was checked, and the code should no longer rely on it).

**Tool calls** use `mcp-server-harmony call <tool> key=value ...`. It runs the tool through the
same MCP layer the model uses. `--dry-run` shows what would be sent. `call tools` lists the
tools.

---

## 1. Discovery

```sh
mcp-server-harmony discover
```

Expected: one line per hub, with its address, the SSDP `SERVER` string and the `LOCATION` URL.
`--raw` prints each full reply.

If nothing comes back, try `mcp-server-harmony discover --st ssdp:all --raw`. If the hubs answer
that but not the Harmony search target, **H-SSDP is contradicted**: record what they answered.
If nothing answers at all, multicast may be blocked between this machine and the hubs (a VLAN,
or Wi-Fi isolation). That's inconclusive rather than a contradiction. Use `--host` below.

Confirms: **H-SSDP**.

## 2. Add the hubs

```sh
mcp-server-harmony check --host <living room ip>
mcp-server-harmony check --host <den ip>
```

Expected for each: `<Name> (firmware <x>, WEBSOCKETS, backend stock) at x.x.x.<n>`, then its activities and
devices, then `Saved to .../config.json`. The name should be the one set in the Harmony app.

`check` first asks the hub whether it runs Harmony-NG (`GET :8089/health`, **H-NG-HEALTH**). A stock
hub, or one with Melodious, should say `backend stock` as above. A hub on Harmony-NG should instead print
`<ip> runs Harmony-NG <version>. ...` and not be saved (add it by hand, with its token: step 15). If you
have one, keep the output: it is the first hardware evidence for **H-NG-HEALTH**.

Confirms: **H-PORT**, **H-PROVISION**, **H-NAME** (if the name matches the app's).

## 3. Each layer, per hub

```sh
mcp-server-harmony doctor
```

Expected:

```
OK   config
Hub Living Room at x.x.x.60:
       backend   stock: Logitech protocol on 8088; no Harmony-NG: nothing answered on port 8089 (connection refused)
  OK   tcp       port 8088 open (<n> ms)
  OK   provision activeRemoteId <n>
  OK   connect   websocket up in <n> ms; firmware <x>; running: <activity or nothing (off)>
  OK   catalog   <n> activities, <n> devices
Hub Den at x.x.x.61:
  ...
All checks passed.
```

The `backend` line is **H-NG-HEALTH**: on stock firmware and on Melodious it should say `connection
refused` on 8089. Anything else there (a timeout, an HTTP answer) means something does listen on 8089:
record what. A Harmony-NG hub stops at `FAIL firmware  Harmony-NG <version>: hub_daemon answered /health
on port 8089`, with nothing sent to its 8088.

A `WARN Activity '<name>' exists on Living Room and Den` line is fine. It means tools will
ask which hub, or take `Den/<name>`.

If `connect` fails after `provision` passed, rerun with the frames visible and keep the output
(addresses aren't redacted, so look it over before sharing; secrets still are):

```sh
mcp-server-harmony doctor -v --no-redact 2> doctor-debug.log
```

Then record what each hub returns, and replay it:

```sh
mcp-server-harmony doctor --dump captures/
cp captures/*.json tests/fixtures/recorded/
pytest -q tests/test_recorded.py      # each capture: parsed, and served back through aioharmony
```

Look the files over before committing them. They contain your activity and device names;
account details, emails and tokens are removed.

Confirms: **H-FRAMES**, **H-CONFIG-SHAPE** (if `test_recorded` passes), and the stock half of **H-NG-HEALTH**.

## 4. Dry run, and the names the model will use

```sh
mcp-server-harmony call list_activities
mcp-server-harmony call --dry-run start_activity activity="Living Room/Watch Shield"    # yours here
```

Expected: every activity with a `ref` such as `"Den/Watch TV"`. The dry run returns
`"outcome": "dry_run"` with `sent: ["runactivity activityId=<id> (<name>)"]`, and nothing
happens on the TV.

```sh
ACT="Living Room/Watch Shield"; HUB="Living Room"; DEV="Onkyo AV Receiver"    # yours here
```

## 5. Start an activity

```sh
time mcp-server-harmony call -v start_activity activity="$ACT" 2> start.log
grep -oE '(startActivity|stateDigest)[^}]{0,80}' start.log | head -40
```

Expected: the TV and devices power on, and the call returns `"outcome": "done"` only after
they're all on. Note the time. `start.log` has every frame the hub sent (`-v` turns on
aioharmony's debug log; addresses are redacted). The `grep` should show, in order: a
`stateDigest` notify with `activityStatus` 1, some `startActivity` frames with code `100`
(progress), one with code `200`, then `startActivityFinished`.

Confirms: **H-START-SEQUENCE** (if the order matches, or record the order you see),
**H-TIMING** (if the time was under 60 s).

**Observed (2026-11-24 (2026-11-25 UTC), Bedroom Hub on firmware 4.15.600 with Melodious 2.1.0 installed beside it; LG OLED65C7, Shield TV (2019) and a Polk sound bar; `call -v` from a development machine, where this hub is named "Harmony Hub"; the owner in the room).** In the hub's config the TV is still labelled "LG OLED TV / OLED 77G1PUA": the hub moved
rooms and the two models share IR codes.

- `start_activity activity="SHIELD TV"` returned `"outcome": "done"` with `runactivity activityId=53859675`;
  the whole call took 8.9 s. The owner confirmed everything was on. Home Assistant, an independent source,
  showed the TV on HDMI 1 afterwards. Not asked: whether every device was on by the time the call returned.
- Frames, in order: the `runactivity` reply (code 200, "OK"), a `stateDigest` notify with `activityStatus` 1,
  four `startActivity` frames with code 100 (`done` 1 to 4 of `total` 5), then one with code 200 (`done` 5).
  A second start later in the run gave the same order and was followed once by a `stateDigest` notify with
  `activityStatus` 2.
- **No `startActivityFinished` frame** was seen in any of five sequences (two starts, two switches, one
  power off). Each `call` disconnects right after its reply, so this does not show the hub never sends it.
  **H-START-SEQUENCE stays `simulator-only`** with this in its note; the log of a long-lived connection
  would settle it.
- **A switch reported as refused, every time (four of four).** The first two switches from "SHIELD TV" to "Bedroom TV" ended with
  `startActivity` code 505, "Bluetooth device not reachable" (`done` 4 of 4), in place of code 200, and the
  tool failed with `Harmony Hub refused 'Bedroom TV': Bluetooth device not reachable`. The hub did switch:
  the owner saw the TV on "Bedroom TV" and `get_status` showed it running. After the first switch the Shield
  was still showing. Not explained (a guess: the hub could not reach the Shield over Bluetooth to put it to
  sleep), and not compared with stock firmware.
- **H-TIMING verified**: starts 8.9 s and about 10 s, switches about 9 s, power off 4.7 s, each the whole
  call including its connection.

## 6. Presses

```sh
mcp-server-harmony call send_command command=VolumeUp repeat=3 hub="$HUB"
mcp-server-harmony call send_command command=Mute device="$DEV" hub="$HUB"
mcp-server-harmony call send_command command=Mute device="$DEV" hub="$HUB"
```

Expected: volume up three steps; mute, then unmute. Each returns `"outcome": "done"` with no
error. The hub says nothing when a press works.

**H-PRESS-ERROR** (what a rejected press looks like) can't be triggered from here: every
command comes from the hub's own config, so the hub accepts them. If you ever see a press
fail, the error text and the `-v` log lines are what to record.

Confirms: **H-PRESS-SILENT**.

**Observed (2026-11-04, Office Hub with an Onkyo receiver and an LG TV, through the server from a Claude
session).** The tool names carry the `harmony_` prefix there.

- Mute twice, then four in a burst, then `repeat=10 delay_ms=100`: all returned `"outcome": "done"` with the
  presses listed in `sent`; nothing was refused or throttled.
- A harder run: five `send_command` calls in a row, each `Mute` with `repeat=10 delay_ms=100` (50 presses).
  All five returned `done` with 10 `sent` entries. Mute is a toggle and 50 is even, and the owner confirmed
  the Onkyo ended unmuted, as it started, so every press took effect and none was dropped.
- That run did **not** show whether this server's own limiter fires. The press bucket is 20 in a burst, then
  4 a second per hub (`limits.py`), and the five calls were not timed, so it is unknown whether they landed
  close enough together to exceed it. Treat the limiter as covered by `test_safety.py` only. A real check
  would time the calls and send more than 20 presses inside one second or two.
- Device-targeted and activity-routed commands both worked. A wrong command or device name returned an
  error listing the valid names. Activity, device and command refs are case-insensitive, and a bare device
  name resolves when only one hub has it.
- `send_command` with no `device` and no running activity was refused: "No activity is running on
  <hub>. Name a device, or start an activity first."

No press was ever rejected, so **H-PRESS-ERROR** is still untriggered. **H-PRESS-SILENT** stays
`simulator-only`: that claim is about what is on the wire (no reply frame on success), and no `-v` frames were
captured through the server. Only "no press was reported rejected" is shown.

**Observed (2026-11-24 (2026-11-25 UTC), Bedroom Hub on firmware 4.15.600 with Melodious 2.1.0 installed beside it; LG OLED65C7, Shield TV (2019) and a Polk sound bar; `call -v` from a development machine, where this hub is named "Harmony Hub"; the owner in the room).**

- `send_command command=VolumeUp repeat=3` (routed by "SHIELD TV" to the Polk sound bar), then `Mute` to the
  sound bar twice about 4 s apart: all `"outcome": "done"`, and the owner confirmed they worked.
- On the wire each press was a `holdAction` press frame and a release frame, and the hub sent **no reply
  frame** for any of the five. The same held for the three holds in step 7.
- **H-PRESS-SILENT stays `simulator-only`**, now with the success half seen: each process disconnects soon
  after its last press, so a late reply is not ruled out, and no press has been rejected, so "only on
  failure" is untested.

## 7. Holding a button

```sh
mcp-server-harmony call send_command command=VolumeDown hold_ms=2000 hub="$HUB"
```

Watch the volume. Does it go down **one** step, or keep falling for the two seconds the way a held
button on the physical remote does? Write down which. Either is fine, and the tool description
should say which it is. (This step used `VolumeUp` until the server began refusing a held volume-up press:
"VolumeUp can't be held". If the device shows no volume level, hold a direction button in a menu instead.)

Confirms: **H-HOLD** (record the behavior in `note`).

**Observed (2026-11-04, Office Hub, manual session).** A held press did not repeat:

- `VolumeDown` with `hold_ms=200` on the Onkyo AV Receiver lowered the volume by one step.
- `Settings` pressed twice quickly, then `hold_ms=2000` on the LG TV (OLED65C7P): the held press
  behaved like one tap.
- `2` with `hold_ms=1000` on the LG TV: one press was sent; the on-screen effect was not recorded.

Harmony's detail string reports `held <n> ms`, but that only shows the timing was applied. It
doesn't show what the device received. The likely explanation: a button's hold behavior is its
own configured hold action in the Harmony setup, which falls back to the tap action when none is
set. Not verified: whether any button has a configured hold action. Until it is, `hold_ms` should
be treated as a tap with a timed press, not a sustained hold.

**Observed (2026-11-24 (2026-11-25 UTC), Bedroom Hub on firmware 4.15.600 with Melodious 2.1.0 installed beside it; LG OLED65C7, Shield TV (2019) and a Polk sound bar; `call -v` from a development machine, where this hub is named "Harmony Hub"; the owner in the room).** It depends on the device:

- `VolumeUp` with `hold_ms=2000` was refused by this server before anything was sent ("VolumeUp can't be
  held ..."), which is why the command above changed.
- `VolumeDown` with `hold_ms=2000`, routed to the Polk sound bar (IR): sent as a press frame and a release frame; the
  call took about 2 s longer than a tap. The bar shows no volume level, so **nothing was observed**.
- `DirectionDown` with `hold_ms=2000`, routed to the Shield (Bluetooth): the highlight **kept scrolling**
  for as long as it was held (owner saw it; once).
- `Settings`, then `DirectionDown` with `hold_ms=2000` to the LG TV (IR): the settings menu opened and the
  highlight ended "two down from the top", so one or two items, not a run down the list.

So a hold was sustained over Bluetooth and not over IR. The Office run was IR on stock firmware; this run
differs in both the transport and the firmware (Melodious), so which one makes a hold repeat is not known.
**H-HOLD stays `simulator-only`** with both results in its note.

## 8. Power off

```sh
mcp-server-harmony call start_activity activity="<an activity on the other hub>"
mcp-server-harmony call power_off            # expected: refused, "Several hubs are on (...); pass hub, or hub='all'"
mcp-server-harmony call power_off hub="$HUB" # that TV turns off
mcp-server-harmony call power_off hub=all    # the other one (hubs that are already off aren't listed)
```

Then the forced power off. Start an activity *from the physical remote* and, while the TV is
still powering on, run:

```sh
mcp-server-harmony -v call power_off hub="$HUB" force=true
```

Everything in that activity should end up off, and `call get_status` should show `power: off`
and `transition: null`. Write down what the `-v` log shows for the interrupted start (did the
hub reply to it at all, and with which code), and whether any device was left on.

Confirms: **H-POWEROFF**, **H-FORCE-OFF** (record the reply and any device left on in `note`).

**Observed (2026-11-04, Office Hub and Bedroom Hub, through the server from a Claude session).**

- `start_activity` on the activity that is already running returns `"outcome": "unchanged"` with `sent: []`;
  nothing is sent. Switching activities on a hub needed no power off first.
- `start_activity` once returned "Bad Gateway" although the activity did start; the response was lost, not the
  start. Check `get_status` before retrying.
- With both hubs on, `power_off` with no `hub` was refused ("Several hubs are on (...); pass hub, or
  hub='all'"). `hub="Bedroom Hub"` turned off only that hub, and `hub="all"` turned off both.
- **Forced power off (H-FORCE-OFF), Bedroom Hub.** The owner started "SHIELD TV" from the physical remote.
  `get_status` showed `transition: "starting SHIELD TV"`, and `power_off(hub="Bedroom Hub", force=true)` was
  sent a few seconds into it. It failed with `Bedroom Hub refused 'power off': Activity in progress`. That text
  is the hub's own reply `msg` (aioharmony returns it as `(False, msg)` for any code other than 100 or 200;
  the string does not exist in aioharmony). `get_status` kept showing the transition, and the start then
  finished on its own (within about two minutes of the press; not timed): `power: on`, SHIELD TV running. A plain
  `power_off(hub="Bedroom Hub")` after that returned `done` with `runactivity activityId=-1 (power off)`, and
  `get_status` showed the hub off with `transition: null`. The owner's experience is that the physical remote
  ignores Off during a start too. **H-FORCE-OFF is hardware-contradicted** (one trial). Not captured: the
  reply code, and whether the hub answered the interrupted start separately, since no `-v` log was taken
  through the server. Still untested: `force` on a hub that is actually stuck. It would at least get past
  this server's own busy guard there, but nobody has seen a stuck hub yet.

**Observed (2026-11-24 (2026-11-25 UTC), Bedroom Hub on firmware 4.15.600 with Melodious 2.1.0 installed beside it; LG OLED65C7, Shield TV (2019) and a Polk sound bar; `call -v` from a development machine, where this hub is named "Harmony Hub"; the owner in the room).** Only the Bedroom Hub was on, so the two-hub refusal and the forced power off were
not run.

- `power_off hub="Harmony Hub"` from "Bedroom TV" returned `done` with `runactivity activityId=-1 (power
  off)` in 4.7 s; `get_status` then showed `power: off`. The owner confirmed everything was off.
- Frames: the `runactivity` reply (code 200), a `stateDigest` notify with `activityStatus` 3, one
  `startActivity` frame with code 200 (`done` 1 of `total` 1, naming the sound bar), then a notify with
  `activityId` -1 and `activityStatus` 0.
- **A stale "on".** Earlier the hub reported "SHIELD TV" running while Home Assistant showed the TV
  unreachable and the Shield asleep, so `start_activity` returned `unchanged` and sent nothing. How the
  devices went off was not established. The sound bar has only `PowerToggle`, so a power off and restart
  was not used to recover; the TV's discrete `PowerOn` and a wake of the Shield from Home Assistant were.
- **A press sent mid-sequence by a second process.** While one `call` was switching to "Bedroom TV", a
  second `call` started 3.5 s later read a state digest with `activityStatus` 1 and still sent `VolumeDown`
  to the sound bar (`done`; the hub did not reject it). The busy guard is set by the hub's pushed
  notifications, which a server that connects mid-sequence has missed. This does not contradict the
  2026-11-04 refusal seen on the long-running server; it is a gap at startup and after a reconnect.
  Whether the press reached the sound bar was not observed. Two repeats did not land a press
  mid-sequence: one was refused with "No activity is running" (the hub was between off and "SHIELD TV"), and
  one arrived after a 6 s switch had already finished. The same check with a start from the physical remote
  was not run.
- **A Shield message on a switch.** The owner saw, and photographed, the Shield showing "This accessory is
  not supported to control your TV volume" as it came back on a switch to "SHIELD TV". It appeared on two
  switches where a `VolumeDown` to the sound bar was also sent, and on a switch from "Bedroom TV" and back
  with no press from this server at all; it did not appear on two `VolumeDown` presses with the activity
  settled (the sound bar's light flashed for those, so the IR arrived). So the hub's own switch sequence
  causes it, not a press. Not established: which step of the sequence, whether it happens from the physical
  remote, and whether it happened before Melodious.
- The switch from "SHIELD TV" to "Bedroom TV" gave the code 505 reply described in step 5 every time, four
  out of four by the end of the run.

## 9. With Claude: config changes and reconnects

These need a long-running server, so use Claude Code (or Claude Desktop) with it added:

```sh
claude mcp add harmony -- "$(pwd)/.venv/bin/mcp-server-harmony"
```

1. Ask: *"What's on in the living room?"* Claude should call `get_status` first.
2. **Config push.** In the Harmony app, rename an activity (add " 2" to its name). Wait about 30
   seconds and ask Claude to list the activities. The new name should appear without restarting
   anything. Rename it back.
3. **Reconnect.** Unplug one hub for 30 seconds, plug it back in, and wait a minute. Start an
   activity *from the physical remote* while you wait. Then ask *"What's on?"* The hub should
   show `reachable: true`, and the activity you started on the remote should be shown as
   running, which proves the server re-read the state after reconnecting.
4. **The busy guard.** Start an activity *from the physical remote*, and while the TV is still
   powering on, ask Claude to turn the volume up. The press should be refused with `... is busy
   starting ...`, and Claude should retry once `get_status` shows `transition: null`. (Claude's
   own `start_activity` only returns after the sequence ends, so the guard matters for starts
   from elsewhere. It needs a long-running server, which is why it isn't a `call` step.)
5. **Ambiguity.** Ask *"Put on Listen to Music"*, using a name both hubs have. Claude should ask
   which room, not pick one.
6. **The Shield keyboard.** If the Shield's remote ever stops responding after a Shield reboot,
   try the `fix_stuck_remote` prompt.

Confirms: **H-CONFIG-PUSH** (step 2), **H-RECONNECT** (step 3).

**Observed (2026-11-04, through the server from a Claude session; items 5 and 6 not run).**

- **Step 2, config push: passed.** The Office Hub's "Office Xbox" was renamed to "Office Xbox 2" in the
  Harmony app; `list_activities` showed the new name on the first call after the owner said it was done, with
  the other six names unchanged and no restart of the server. After renaming it back, the original name
  returned the same way. The delay was not timed, only that it was under the time it took to switch to
  Claude. **H-CONFIG-PUSH is hardware-verified** (end to end; the push frame itself wasn't captured).
- **Step 3, reconnect: partly run.** The Bedroom Hub was unplugged for a couple of minutes. `get_status` said
  `reachable: true` for the first two polls after the unplug, then `reachable: false`, so a hub that just
  dropped can look reachable for a minute or two. After it was plugged back in, `reachable` went back to
  `true` by the next check, about a minute later, with no restart. **Deviation from the step:** the
  activity was started from the *Office* remote (that hub stayed up and showed "Office Xbox" correctly),
  not from the unplugged hub's own remote, and the Bedroom Hub was off the whole time. So nothing changed
  on the dropped hub while it was away, and the **re-read after reconnect was not exercised**.
  **H-RECONNECT stays `simulator-only`** with a partial note. To finish it: unplug the hub while an
  activity is running, change what it is running from its remote (or end it), plug it back in, and check
  that `get_status` shows the new state without a restart.
- **Step 4, the busy guard: refusal seen.** During a start from the physical remote a press was refused with
  "Office Hub is busy starting Office Playstation 5; send Exit once it finishes (check get_status)". Parallel
  tool calls in that harness ran one after another, so the guard can only be provoked by a start from
  elsewhere. `get_status` showed `current_activity` lagging the transition, and the owner's remote press
  chained Xbox, then PS5.

## 10. Describe and export, against the Harmony app

This checks the activity expected state (each activity's `fixit` in the hub's config), which
nothing else in this server reads.

```sh
mcp-server-harmony doctor --dump captures/
cp captures/*.json tests/fixtures/recorded/      # look them over first, as in step 3
pytest -q tests/test_recorded.py
mcp-server-harmony export --dir exports/
mcp-server-harmony call describe_activity activity="$ACT"
```

Then pick one activity and open it in the Harmony app (its devices, and each device's input), and
compare:

- Does the activity in the dump have a `fixit` object keyed by device id, with `Power` `"On"` or
  `"Off"` and an `Input` for the devices it switches? (`grep -c fixit captures/*.json`; firmware
  4.15.600 is newer than any published dump.) If there is no `fixit`, or it is shaped differently,
  **H-FIXIT is contradicted**: describe_activity and the worksheet will say `unknown` for
  everything, and the shape you see is what to record.
- In `exports/<hub>.md` and the `describe_activity` output: is every device the app shows for
  that activity listed as `on` with the input the app shows, and the others as `off`? Are the
  button groups going to the devices the app shows (for example Volume to the receiver)?
- `exports/<hub>.json` and `.md` have mode 600, and neither contains your Logitech e-mail address
  (`grep -i "@" exports/*`).

Confirms: **H-FIXIT**.

**Observed (2026-11-12, Office Hub and Bedroom Hub on firmware 4.15.600, through the server from a Claude
session; the owner read the Harmony app).**

- **Shape: present and matching on both hubs.** Every activity in the two real `doctor --dump` captures has a
  `fixit` object keyed by device id, with `Power` and (for the devices it switches) `Input`, as the older
  published dumps showed. The captures are now in `tests/fixtures/recorded/` and replay through
  `test_recorded` (this is also the replay `H-CONFIG-SHAPE` was waiting for). They exposed a scrub gap: the
  dumps carry `uuid`, `setupSession`, `hubId` and `remoteId` values, which `doctor`'s scrub did not mask. That is
  fixed (with a test) before anything was committed; see CHANGELOG.
- **Compared with the app.** Bedroom Hub, "Bedroom TV", and Office Hub, "Watch Office TV": the devices
  `describe_activity` lists as on, and the ones it lists as off, are the ones the app shows. The owner confirmed both.
- **Against the real devices (not only the app).** Office Hub: after starting "Watch Office TV" the Onkyo
  server reported input `tv` and the WebOS server reported the LG on its Smart TV home screen, which is what
  `fixit` says. Bedroom Hub: the LG's input was HDMI 1 while `fixit` says Smart TV. Not resolved: `fixit` is
  the activity's expected state in the hub's config, and the hub is not promised to switch an input that way,
  so this is recorded as an open observation, not a contradiction.
- Not recorded here: the export files' mode (600) and the `@` grep were not re-checked in this run.

## 11. Sleep timer

No new assumption: the timer only calls the power off that step 8 already covers. This checks the
timer itself on a real hub. Use Claude Code or Claude Desktop (or `serve --http`), since the server
must stay running while the timer counts down; a `call` exits first and takes the timer with it.

1. With one TV on, ask Claude: *"Turn the TV off in 2 minutes."* It should call
   `harmony_set_sleep_timer` and say the timer lives in the server's memory.
2. Ask for the status right away. That hub should show `sleep_timer` with `fires_at`, about 2
   `minutes_left` and `retrying: null`; `last_sleep_timer` is null (or the previous timer's end).
3. Switch to another activity on the same hub before it fires. `sleep_timer` should still be there.
4. Watch the TV turn off at the two-minute mark. Then ask for the status: `sleep_timer` null,
   `last_sleep_timer` `fired`, `power` off.
5. Set a 10-minute timer, then ask for it to be cancelled (`minutes=0`): `last_sleep_timer` is `cancelled`
   and the TV stays on. Set another, then turn the TV off from the physical remote: the timer is dropped.
6. Optional, the busy retry: set a 1-minute timer and start an activity from the remote as it comes due.
   Status should show `retrying: "... is busy ..."` and the TV should turn off once the sequence ends.

Confirms nothing new, but record what the two-minute timer did here.

**Observed (2026-11-12, Office Hub and Bedroom Hub, through the server from a Claude session).**

- **Fires.** Three timers (two on the Office Hub, one on the Bedroom Hub) each turned the hub off about 3 s
  after `fires_at`. Afterwards `sleep_timer` was null, `last_sleep_timer` was `fired` and `power` was off.
- **An activity switch keeps it.** Switching activities on the same hub left `sleep_timer` in place, as the
  step says (checked from the Harmony view of what was running).
- **Cancel.** `minutes=0` gave `last_sleep_timer: cancelled` and the TV stayed on.
- **Dropped when the hub goes off.** A `power_off` through the server dropped it, and so did a power off from
  the Harmony app: `last_sleep_timer` was `cancelled` with the reason "powered off before the timer fired, so it
  was dropped".
- **Not run:** the optional busy retry (item 6).
- **Unexplained, once.** On the Office Hub, "Watch Office TV" was started about 45 s after a power off and then
  switched away 9 s later. Harmony reported the activity running but the Onkyo and the LG never came on (the
  owner saw it, and the device servers agreed). A later start from a settled state worked, and an Alexa start
  33 s after an off also worked, so "too soon after a power off" does not explain it. Not reproduced, and not
  called a bug in this server; recorded in case it comes back.

**Observed (2026-11-24, Bedroom Hub on firmware 4.15.600 with Melodious 2.1.0 beside it, through the
`serve --http` service from a Claude session; items 1 to 4 only).**

- A 2-minute timer was set from "Bedroom TV": `sleep_timer` showed `fires_at`, `minutes_left: 2` and
  `retrying: null`, with `last_sleep_timer` null.
- A switch to "SHIELD TV" through the server returned `done` and left `sleep_timer` in place.
- Status 9 s after `fires_at`: `power: off`, `sleep_timer` null, `last_sleep_timer` `fired` at 4 s after
  `fires_at`. The owner saw the TV go off.
- **Not run:** cancel, the drop on a power off from the remote, and the busy retry (items 5 and 6).

## 12. Tune a channel

The owner has no cable box, so this uses an LG TV's own tuner (antenna or cable into the TV). Use the
hub whose TV has one and start its TV activity (Bedroom: "Bedroom TV"), then:

```sh
HUB="Bedroom Hub"    # yours here
mcp-server-harmony call --dry-run tune_channel channel=702 hub="$HUB"
mcp-server-harmony call tune_channel channel=7 hub="$HUB"
mcp-server-harmony call tune_channel channel=5.1 hub="$HUB"     # a sub-channel, if the TV receives one
mcp-server-harmony call tune_channel channel=5-1 hub="$HUB" enter=true
```

Expected: the dry run lists `sent` as the digits (`.../7`, `.../0`, `.../2`) and nothing happens on the TV.
Then watch the TV's channel banner:

- Does the channel change at all? (That is what **H-DIGITS** claims; record it.)
- Does the whole number land, or does the TV take only the first digit or two? If digits are lost or
  merged, `DIGIT_GAP_MS` in `limits.py` (400 ms) is too short or too long for this TV; note which.
- Does a one-digit channel (`7`) change at once, or wait for a timeout or for `enter=true`?
- For `5.1` and `5-1`: which separator does the LG TV accept, and does the fallback to the other
  one (when the activity has only `-`) tune the same sub-channel?
- With `enter=true`: does the TV treat the select press (`OK`, label `Select`) as "go to this channel",
  or does it open a menu or change something else on screen? If it does something else, `enter` is wrong
  for LG TVs; say so in `note`.

Also check the refusals, with the TV on an activity that routes no digits (Bedroom: "Watch Shield" or
another non-TV activity): `call tune_channel channel=702 hub="$HUB"` should fail naming the missing
buttons and suggesting a device that has them; nothing is sent. With favorites in `config.json`
(`"channels": {"KQED": "9.1"}`), `call tune_channel channel=kqed hub="$HUB"` should tune the same way.

Confirms: **H-DIGITS** (record the timing and separator behavior in `note`).

**Observed (2026-11-12, Office Hub only: its LG TV, on LG Channels and on the TV's own tuner; the owner
watched the TV).** The Bedroom Hub was not tested in this session. There is no antenna signal at the Office TV: what it shows is
LG Channels (IPTV, which has real channel numbers), and the DTV tuner only showed its `5-1` entry screen.

- **Digits arrive intact at 400 ms.** The LG's on-screen entry echoed what was sent: `5.1` showed as `5.1`
  and `5-1` as `5-1`, nothing lost or merged. So `DIGIT_GAP_MS` is long enough for this TV (shorter was not tried).
- **Separators.** The LG treated `.` and `-` as the same sub-channel separator. `5.1` took the TV from LG
  Channels to DTV `5-1`, and `5-1` did the same. The `5.1` to `-` fallback was not exercised, because the
  Office activity has both buttons.
- **A channel number tunes, sometimes.** `7` followed by `OK` tuned channel 7 on LG Channels. Single digits
  alone were inconsistent: one `7` changed the channel, and later ones showed the channel list without
  changing it, including after the IPTV app was started directly. `5` alone did nothing. Not explained.
  `OK` worked as the confirm after `7`.
- **Refusal.** On an activity with no digit buttons, `tune_channel` failed naming the missing buttons and
  suggesting a device that has them; nothing was sent.
- **Not run:** favorites (`"channels"` in `config.json`), the Bedroom Hub, and any set-top box. Whether `tune_channel` keeps its fallback
  from `5.1` to `-` on a TV that lacks the typed separator is left to the owner.

---

## 13. With Claude: activity history

Needs a long-running server (Claude Code or Claude Desktop, as in step 9) and one hub with a physical
remote. History is on by default and writes `history.jsonl` in the config directory
(`~/.config/mcp-server-harmony/` unless `HARMONY_CONFIG_DIR` is set).

1. Start the server fresh (restart the MCP client, or `claude mcp remove` and add again). Ask:
   *"Show the activity history."* There should be one `recording_started` event per connected hub, with
   `source: null` and the state each hub was in. Check `ls -l` on `history.jsonl`: mode `-rw-------`.
2. **From the physical remote.** Start an activity with the remote's own button, wait for the TV, and ask
   again. A `change` event should appear with `source: "elsewhere"`, the right `to_activity`, and
   `previous_lasted_at_least: true` (the previous state began before recording).
3. **From Claude.** Ask Claude to start a different activity on that hub. The event should say
   `source: "this_server"`, and there must be exactly one event for it, not two.
4. **Power off from the Harmony app.** Turn the hub's activity off from the app (or the remote's Off
   button). Expect a `change` with `to_activity: null` and `source: "elsewhere"`.
5. **Restart and survive.** Restart the server. Ask for the history: the events from steps 1 to 4 are
   still there, in order, followed by a new `recording_started` per hub. Anything done while the server
   was stopped is not there, which is the point of the marker.
6. **Reconnect.** Unplug a hub whose activity is running, change its activity from the remote (or turn it
   off), plug it back in and wait a minute. Expect a `change` with `noticed_late: true` whose `at` is when
   the server noticed. (This is also the step that finishes `H-RECONNECT`'s re-read.)
7. **Off.** Set `HARMONY_HISTORY=off`, restart, ask: `enabled: false` and a `hint`, and no new lines in the
   file.

Confirms: **H-ACTIVITY-PUSH** (steps 2 and 3, with no call from us), **H-OFF-PUSH** (step 4).

**Observed (2026-11-12, Office Hub and Bedroom Hub, through the server, which ran as the `serve --http`
service on the Alpine host; items 2 and 6 not run as written).**

- **Item 1, baseline.** Each connected hub had one `recording_started` with `source: null`. `history.jsonl`
  was mode `-rw-------`, owned by the service user, and held no IP or MAC address.
- **Item 2, from the remote: not run.** Starts from outside Claude were made with Alexa, which goes through
  the hub the same way, so those were followed with no call from us (`source: elsewhere`). That is not the
  remote's own button; do that one to close the item.
- **Item 3, from Claude.** A start through the server gave `source: this_server` and exactly one event.
- **Item 4, power off from the Harmony app.** One `change` with `to_activity: null` and `source: elsewhere`.
- **Item 5, restart.** After a restart of the service the earlier events were still there, in order, followed
  by a new `recording_started` per hub.
- **Item 6, reconnect: not run as written.** No hub was unplugged. One `noticed_late` event did appear on its
  own (the cause is not known), so the field works; the unplug test is still open for `H-RECONNECT`.
- **Item 7, off.** With `HARMONY_HISTORY=off` in the service's env file and a restart, the history call gave
  `enabled: false` and a `hint`, and the file gained no lines. The setting was then removed and the service restarted.

---

## 14. Fix one device (the Help button)

Needs one hub with a TV whose own remote you have, and the TV in view. Use an activity whose
`describe_activity` shows the TV `on` with an input such as HDMI 2 (not "Smart TV", which no command is
named after). Do it with `call`, as below; step 6 repeats it with Claude.

```sh
HUB="Den"; ACT="Watch TV"; TV="Den TV"    # yours here
mcp-server-harmony call describe_activity activity="$ACT" hub="$HUB"
mcp-server-harmony call start_activity activity="$ACT" hub="$HUB"
```

1. **Refusals first, nothing should happen on screen.** With the activity running and the TV on:
   `call fix_device device="$TV" problem=is_on hub="$HUB"` is refused ("expects Den TV to be on, and you said
   it is on"). Pick a device the activity leaves off and call `problem=is_off` for it: refused the same way. If the
   hub has a hand-powered device, any problem on it is refused as "powered by hand".
2. **Dry run.** `call --dry-run fix_device device="$TV" problem=is_off hub="$HUB"`: `outcome: dry_run`,
   `sent` names `PowerOn` (or `PowerToggle` on a TV with no discrete on), and the TV doesn't change.
3. **Power.** Turn the TV off with **its own remote**. `get_status` still shows the activity running: the hub
   can't see the TV. Then `call fix_device device="$TV" problem=is_off hub="$HUB"`. Expect `done`, the
   command named in `detail`, and the TV on, on the activity's input. Record whether the TV came back on
   the right input by itself or needed step 4.
4. **Input.** With the TV's own remote, switch it to another input. Then
   `call fix_device device="$TV" problem=wrong_input hub="$HUB"`: expect the command for the expected input
   (`InputHdmi2` for HDMI 2) and the TV back on that input. If it was refused as "No single command", record the
   expected input and the input commands it listed: that is `H-COMMAND-NAMES` failing for this device.
5. **The hub still has it right.** Without touching anything else, run `call power_off hub="$HUB"`. Every
   device, the TV included, should go off. Then start the activity again: everything comes on as usual. If the
   TV stays on at the power off, or goes off at the start, the hub's record of it changed when this server
   pressed it, and `H-PRESS-UNTRACKED` is contradicted. A TV with discrete PowerOn and PowerOff passes this
   either way, since the hub sends those regardless of what it thinks; the device that really tests it is a
   toggle-only one (a sound bar is a common one). If you have one, repeat steps 3 and 5 on it, turning it off
   with its own remote.
6. **With Claude.** Turn the TV off with its own remote again and run the `fix_activity` prompt. It should
   describe the activity, ask you (or use the WebOS server, if connected) what each device is doing, and call
   `harmony_fix_device` once for the TV, not restart the activity.

Confirms: **H-COMMAND-NAMES** (step 4, for each input tried; also step 3 for the power names) and
**H-PRESS-UNTRACKED** (step 5).

## 15. A Harmony-NG hub (the native backend)

Needs one hub converted to Harmony-NG v4.0.0, with authentication on and a personal access token with role
`user` (README, [Creating a token](README.md#creating-a-token)), and at least one stock or Melodious hub still
configured beside it. Put the Harmony-NG hub in `config.json` by hand with `"token"` (and `chmod 600` the
file); `check` leaves it alone. Run every `call` with `-v` and keep the output: the `harmony_mcp.ng_client`
lines are the evidence. Never paste the token anywhere: the output should never show it, and if it does, that
is a bug to report (and the token to revoke).

```sh
NG="Office"; ACT="Watch TV"; OTHER="Watch Shield"; DEV="Office TV"    # yours here
mcp-server-harmony doctor
```

1. **Doctor.** For the Harmony-NG hub: `backend harmony-ng`, then `OK firmware Harmony-NG 4.0.0`, `OK token
   accepted`, `OK api` with the version and what is running, `OK catalog` with its activities and devices. Every
   other hub still shows `backend stock` and its 8088 checks. Confirms **H-NG-HEALTH** on a Harmony-NG hub,
   **H-NG-AUTH** and **H-NG-INVENTORY** (the names should match Harmony-NG's web UI).
2. **A bad token.** Change one character of the token in `config.json` and run `doctor` again: `FAIL token the
   hub refused the token (HTTP 401)` with the how-to. Then `call -v get_status`: the hub has `reachable: false`
   and a `problem` saying the token was refused, and the `-v` output shows one refusal, not a retry loop. Put the
   right token back. **H-NG-AUTH**
3. **Status.** `call get_status`: `backend: "harmony-ng"`, `firmware` the Harmony-NG version, `problem: null`,
   and `power`/`current_activity` as the hub shows them.
4. **The physical remote.** Run `serve` (or Claude with the server connected) and start `$ACT` from the
   remote, or from Harmony-NG's web UI. Within a second `get_status` shows `transition` (`starting $ACT`, or
   `starting an activity` before the hub named it) and then `$ACT` running, and `get_history` has the change
   with `source: elsewhere`. **H-NG-STATE**, **H-NG-PROGRESS** (whether the transition was named before it
   finished)
5. **Start, switch and power off from Claude.** `start_activity` `$OTHER` on `$NG`: `done` once the hub reports
   it running (time it); then `$ACT` (a switch, no power off in between); then `power_off hub="$NG"`. Each
   `sent` names `start_activity` or `stop_activity`. **H-NG-START**, **H-NG-STATE**
6. **A press.** With `$ACT` running, `send_command command=VolumeUp device="$DEV" repeat=2 hub="$NG"`: two
   steps, `sent` names `send_command`. (Without `device`, the same call goes through the hub's key map: step 10.)
   Then `tune_channel channel=5 device="$DEV" hub="$NG"` if the TV has digits.
   **H-NG-SEND**
7. **The busy guard.** Start `$OTHER` and, while it is still starting, `send_command command=Mute device="$DEV"
   hub="$NG"`: refused as busy, and nothing reaches the TV. **H-NG-STATE**
8. **Reconnect.** Unplug the hub's power for 30 s and plug it back. `get_status` shows it unreachable, then
   reachable again within about a minute of the hub finishing its boot, showing what the hub runs now (off,
   after a power cut). The `-v` log shows the retries with growing waits and never the token. Then rename an
   activity in the web UI: the new name shows in `list_activities` without a restart. **H-NG-CONFIG-PUSH**
9. **The other hubs.** Throughout, the stock or Melodious hub keeps working (`start_activity` and a press on it),
   and `get_status` shows it `backend: "stock"`.
10. **Through the running activity (activity keys).** Needs a remote paired in slot 1, or a key map saved for slot
    1 in Harmony-NG's web UI (or set `"remote_slot"` to the slot that has one), and the token's role `user`. Write
    down first, from the web UI's key editor, what `$ACT`'s map binds `VolumeUp`, a channel key and one colour key
    to. With `$ACT` running:
    1. `call list_commands hub="$NG"`: `source` ends `(keys of remote slot 1's key map)`, every `device` reads
       `resolved by the hub when pressed`, `PowerOffActivity` is not listed, and the names match the keys the map
       binds in `$ACT` (and the number keys, when the activity has a number-pad device).
    2. `call -v send_command command=VolumeUp repeat=2 hub="$NG"`: two steps on the device the map names, `sent`
       twice `activity_key slot=1 VolumeUp: <device>/<command>` matching the web UI, and the `-v` frames show
       `activity_key` with `"cmdAction": "tap"` and an ack with `"kind": "command"`.
    3. `tune_channel channel=5 hub="$NG"` if the activity's number pad goes to a tuner: `sent` lists `Number5`.
    4. A colour key bound to an activity start or Help in the map (add one in the web UI if none is): `send_command
       command=<that key> hub="$NG"`. The result says what the hub did (switched to the other activity, or Help
       and the devices it asks about), `get_status` follows, and `get_history` has one change with
       `source: this_server`. Put the map back afterwards.
    5. `send_command command=PowerOffActivity hub="$NG"`: refused by name, pointing to `power_off`; nothing happens.
       A key the map doesn't bind in `$ACT` (pick one from 15.10.1's list that is missing): refused before
       anything is sent, pointing to `list_commands`.
    6. Set `"remote_slot": 6` (a slot with no remote and no map), restart, and `send_command command=VolumeUp
       hub="$NG"`: refused, saying slot 6 has no key map and that `device=` still works; nothing happens. Put
       the slot back.
    **H-NG-ACTIVITY-KEYS** (the routes, the role, the capability flag, the answer's shape). If a step disagrees,
    keep the `-v` output: it is the reply shape the simulator should have had.

Confirms: **H-NG-HEALTH** (1), **H-NG-AUTH** (1, 2), **H-NG-INVENTORY** (1), **H-NG-STATE** (4, 5, 7),
**H-NG-PROGRESS** (4), **H-NG-START** (5), **H-NG-SEND** (6), **H-NG-CONFIG-PUSH** (8), **H-NG-ACTIVITY-KEYS** (10).

---

## Which step confirms what

| Assumption         | Step | Confidence before | Notes                                                     |
| ------------------ | ---- | ----------------- | --------------------------------------------------------- |
| `H-PORT`           | 2    | high              |                                                           |
| `H-PROVISION`      | 2    | high              |                                                           |
| `H-FRAMES`         | 3    | high              |                                                           |
| `H-CONFIG-SHAPE`   | 3    | high              | via `test_recorded`; commands resolved on hardware 2026-11-04; two real 4.15.600 captures replayed 2026-11-12 |
| `H-POWEROFF`       | 8    | high              |                                                           |
| `H-NAME`           | 2    | high              |                                                           |
| `H-START-SEQUENCE` | 5    | medium            | 2026-11-24, Bedroom Hub: order matched up to the code 200 frame; no `startActivityFinished` seen from one-shot calls, so still simulator-only |
| `H-FORCE-OFF`      | 8    | low               | **contradicted 2026-11-04**: the hub refused it mid-start ('Activity in progress') |
| `H-PRESS-SILENT`   | 6    | medium            | 2026-11-24: `-v` frames showed no reply to eight presses; a late reply and the failure half are open, so still simulator-only |
| `H-PRESS-ERROR`    | none | low               | can't be triggered with commands from the hub's own config |
| `H-HOLD`           | 7    | low               | Office Hub (IR): one tap. Bedroom Hub 2026-11-24: sustained on the Shield (Bluetooth), one or two steps on the LG (IR); see step 7 |
| `H-CONFIG-PUSH`    | 9    | medium            | **verified 2026-11-04** (rename showed up, no restart)    |
| `H-RECONNECT`      | 9    | high              | also confirms the re-read after reconnect; 2026-11-04 reconnect seen, re-read not exercised |
| `H-SSDP`           | 1    | medium            | no answer can be the network, not the hub                 |
| `H-TIMING`         | 5    | low               | **verified 2026-11-24** on the Bedroom Hub: starts and switches about 9 to 10 s, power off 4.7 s |
| `H-FIXIT`          | 10   | medium            | **verified 2026-11-12** on firmware 4.15.600: shape present, two activities match the app; Bedroom TV input (Smart TV vs HDMI 1) open |
| `H-DIGITS`         | 12   | medium            | **verified 2026-11-12** on the Office LG only: digits intact at 400 ms, `.` and `-` both accepted; single digits alone inconsistent |
| `H-ACTIVITY-PUSH`  | 13   | medium            | **verified 2026-11-04** for starts from the remote (state followed with no call from us); step 13 re-checked 2026-11-12 (Alexa starts followed too; this server's own start gave one event) |
| `H-OFF-PUSH`       | 13   | low               | **verified 2026-11-12** for a power off from the Harmony app (step 13.4); the remote's Off button untried |
| `H-COMMAND-NAMES`  | 14   | medium            | read from the two recorded configs only (every fixit input but "Smart TV" has its command); nothing sent yet |
| `H-PRESS-UNTRACKED` | 14  | low               | step 14.5; a toggle-only device is the case that matters |
| `H-NG-HEALTH`      | 2, 3, 15 | medium       | stock and Melodious hubs: `connection refused` on 8089; a Harmony-NG hub in step 15.1 |
| `H-NG-AUTH`        | 15   | medium            | 15.1 (accepted) and 15.2 (one 401, no loop) |
| `H-NG-INVENTORY`   | 15   | medium            | 15.1: names as Harmony-NG's web UI shows them |
| `H-NG-STATE`       | 15   | medium            | 15.4, 15.5, 15.7 |
| `H-NG-PROGRESS`    | 15   | low               | 15.4: was a start from the remote named before it finished? |
| `H-NG-START`       | 15   | medium            | 15.5 |
| `H-NG-SEND`        | 15   | medium            | 15.6 |
| `H-NG-CONFIG-PUSH` | 15   | medium            | 15.8 (a rename in the web UI) |
| `H-NG-ACTIVITY-KEYS` | 15 | medium            | 15.10: a remote paired or a key map saved for the slot; the user role suffices |

## What to send back if something fails

- The full `doctor` output (redacted by default), or `doctor --json`.
- For a connect failure: `doctor-debug.log` from step 3 (unredacted, so look it over first).
- The `captures/` files from `--dump` (they have your names; secrets are removed).
- The `call` command you ran and its full output.
