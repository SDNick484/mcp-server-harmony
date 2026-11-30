"""harmony_fix_device's decision: which one command, if any, puts a device back in step with its activity.

A Harmony hub can't see its devices. It remembers what it last told each one, so when a TV misses
its power-on, or someone uses the TV's own remote, the hub's picture is wrong: the activity looks
on and the screen is dark. The physical remote's Help button fixes that by asking "is the TV on?"
and resending one command. This is that decision, for a model.

The design rule: this server never looks up a device's real state. It knows what the running
activity expects (its ``fixit``, ASSUMPTION H-FIXIT), and the caller says what is actually true
(``problem``): the user's word, or another server in the session that can read the TV or the
receiver. So every check here is about the *report against the expectation*, and a report that
contradicts the expectation is refused rather than acted on: fixing toward something the
activity doesn't want is just a press, and harmony_send_command already does that.

Pure: no I/O. ``plan`` returns the one command to send, or raises ``HarmonyError`` with the reason
and what to do instead. The tool then sends it through ``HubClient.send`` like any press (busy
guard, rate limit, dry run). Nothing here changes what the hub believes, and nothing restarts the
activity: the hub already expects the right thing, and the device is what was wrong.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .catalog import Activity, Catalog, Command, Device, ExpectedState, norm
from .client import HarmonyError

Problem = Literal["is_off", "is_on", "wrong_input"]

# ASSUMPTION H-COMMAND-NAMES: the power commands' names, discrete first, then the toggle.
POWER_ON = ("PowerOn", "PowerToggle")
POWER_OFF = ("PowerOff", "PowerToggle")
TOGGLE = "PowerToggle"
INPUT_PREFIX = "Input"

# Where every refusal points when there is nothing better to say.
BY_HAND = "use the device's own remote or button"


@dataclass(frozen=True)
class Fix:
    """The one press that fixes the device, and how to describe it."""

    command: Command
    done: str  # completes "Would ..."/"..." in the tool's detail, e.g. "send PowerOn to Living Room TV on ..."


def _power_command(device: Device, wanted: tuple[str, ...]) -> Command | None:
    # The hub's exact names only, never a looser match: a receiver's "Zone 2 Power" must not stand in for
    # PowerOn, and a toggle is used only when the device has no discrete command.
    for name in wanted:
        for c in device.commands:
            if c.name == name:
                return c
    return None


def input_command(device: Device, label: str) -> tuple[Command | None, list[str]]:
    """The command that selects input `label` on `device`, when exactly one does: (command, []).

    Otherwise (None, the device's input commands) so the caller can choose one. ASSUMPTION
    H-COMMAND-NAMES: the fixit label "HDMI 1" is selected by InputHdmi1, "BD/DVD" by InputBd/Dvd and
    "STRM BOX" by InputStrmBox: Input, then the label, compared ignoring case, spaces and punctuation.
    Deliberately nothing looser: on a real hub an LG TV's fixit said "Smart TV", which no command is
    named after, and guessing InputTv (the antenna input) there would be wrong. A label that normalises
    to nothing is never matched, or it would select a bare "Input" button, which steps through inputs.
    """
    inputs = [c.name for c in device.commands if norm(c.name).startswith(norm(INPUT_PREFIX))]
    key = norm(label)
    if not key:
        return None, inputs
    wanted = norm(INPUT_PREFIX) + key
    hits = {c.name: c for c in device.commands if norm(c.name) == wanted or norm(c.label) == wanted}
    if len(hits) == 1:
        return next(iter(hits.values())), []
    return None, inputs


def plan(hub: str, catalog: Catalog, activity: Activity, device: Device, problem: Problem) -> Fix:
    """The press that brings `device` back to what `activity` expects, given what the caller saw.

    Raises HarmonyError, sending nothing, whenever the answer isn't one confident command.
    """
    dev, act = device.name, activity.name
    if activity.expected is None:
        raise HarmonyError(
            f"{hub}'s config doesn't say what {act} expects of its devices (it has no fixit), so there is "
            f"nothing to fix {dev} toward and this won't guess. To press a button on it anyway, use "
            "harmony_send_command with device; to start over, restart the activity as the fix_stuck_remote "
            "prompt does."
        )
    # expected_states, not activity.expected: a device the activity routes buttons to but fixit leaves out is
    # involved, with power "unknown" (as harmony_describe_activity reports it), not "not involved".
    e = next((x for x in catalog.expected_states(activity) if x.device_id == device.device_id), None)
    if e is None:
        raise HarmonyError(
            f"{act} on {hub} doesn't involve {dev}, so it expects nothing of it. harmony_describe_activity lists "
            "the devices it does involve."
        )
    if e.manual_power:
        raise HarmonyError(
            f"{dev} is powered by hand in {act}: the hub never switches it, so this server can't either. "
            f"Switch it yourself ({BY_HAND})."
        )
    if e.power == "unknown":
        raise HarmonyError(
            f"{hub}'s config doesn't say whether {act} wants {dev} on or off, so this won't guess. Check it "
            "with harmony_describe_activity; to press a button anyway, use harmony_send_command with device."
        )
    if problem == "wrong_input":
        return _input_fix(hub, act, device, e)
    want_on = e.power == "on"
    if (problem == "is_off") != want_on:
        # The report agrees with the expectation: is_off for a device the activity leaves off, or is_on for
        # one it wants on. Nothing is out of step, and a toggle sent now would *make* it wrong.
        state = "on" if want_on else "off"
        hint = (
            " If the picture or sound is still wrong, the input may be: call again with problem='wrong_input'."
            if want_on
            else " To turn it on anyway, start an activity that uses it, or use harmony_send_command with "
            f"device={dev!r}."
        )
        raise HarmonyError(
            f"{act} on {hub} expects {dev} to be {state}, and you said it is {state}, so there is nothing to fix "
            f"and nothing was sent.{hint}"
        )
    cmd = _power_command(device, POWER_ON if want_on else POWER_OFF)
    if cmd is None:
        wanted = " or ".join(POWER_ON if want_on else POWER_OFF)
        raise HarmonyError(
            f"{dev} has no {wanted} command on {hub}, so this can't turn it {'on' if want_on else 'off'}; "
            f"{BY_HAND}. Nothing was sent."
        )
    done = f"send {cmd.name} to {dev} on {hub} ({act} expects it {'on' if want_on else 'off'})"
    if cmd.name == TOGGLE:
        done += (
            f". {dev} has no discrete power {'on' if want_on else 'off'}, so this is a toggle: it flips whatever "
            "state the device is in. Check it before calling again, since a second toggle undoes the first"
        )
    return Fix(cmd, done)


def _input_fix(hub: str, act: str, device: Device, e: ExpectedState) -> Fix:
    dev = device.name
    if e.power != "on":
        raise HarmonyError(
            f"{act} on {hub} leaves {dev} off, so it expects no input on it. If it is on when it shouldn't be, "
            "call again with problem='is_on'."
        )
    if e.input is None:
        raise HarmonyError(
            f"{act} on {hub} doesn't set an input on {dev}, so there is none to resend. Nothing was sent."
        )
    if e.relative_input:
        raise HarmonyError(
            f"{dev} reaches its inputs by stepping through them in {act} (relative input), so no single command "
            f"selects {e.input}. Step to it with the input button through harmony_send_command, or restart the "
            "activity as the fix_stuck_remote prompt does. Nothing was sent."
        )
    cmd, inputs = input_command(device, e.input)
    if cmd is None:
        have = f"Its input commands: {', '.join(inputs)}." if inputs else f"{dev} has no input commands."
        raise HarmonyError(
            f"No single command on {dev} clearly selects {e.input!r}, the input {act} expects, so nothing was "
            f"sent. {have} If one of them is {e.input}, send it with harmony_send_command (command=..., "
            f"device={dev!r})."
        )
    return Fix(cmd, f"send {cmd.name} to {dev} on {hub} ({act} expects input {e.input})")
