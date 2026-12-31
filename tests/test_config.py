"""Where settings come from, and in what order."""

from __future__ import annotations

import json

from harmony_mcp.config import HubSettings, load_settings, save_hub
from harmony_mcp.limits import VOLUME_UP_LIMIT

from .conftest import DEN, LIVING


def test_hub_list(two_hubs):
    assert load_settings().hubs == (HubSettings(LIVING), HubSettings(DEN, "Den"))


def test_single_hub_form_still_works(config_dir):
    (config_dir / "config.json").write_text(json.dumps({"host": LIVING, "protocol": "WEBSOCKETS"}))
    s = load_settings()
    assert (s.hubs, s.protocol) == ((HubSettings(LIVING),), "WEBSOCKETS")


def test_environment_replaces_the_list_but_keeps_names(two_hubs, monkeypatch):
    monkeypatch.setenv("HARMONY_HOSTS", f"{DEN}, 192.0.2.99, {DEN}")
    assert load_settings().hubs == (HubSettings(DEN, "Den"), HubSettings("192.0.2.99"))
    monkeypatch.delenv("HARMONY_HOSTS")
    monkeypatch.setenv("HARMONY_HOST", LIVING)  # the old single-hub variable
    assert load_settings().hubs == (HubSettings(LIVING),)


def test_bad_entries_are_skipped(config_dir):
    (config_dir / "config.json").write_text(
        json.dumps({"hubs": [LIVING, {"name": "no host"}, 42, {"host": DEN, "name": "  "}], "protocol": "TELNET"})
    )
    s = load_settings()
    assert (s.hubs, s.protocol) == ((HubSettings(LIVING), HubSettings(DEN)), None)


def test_a_malformed_hub_entry_is_named_by_its_place_never_by_what_it_holds(config_dir):
    """A typo in a hub's entry ("hots") leaves its token in an entry nobody can use. The problem, which the CLI
    prints and the server logs, says which entry and what is wrong with its shape, and nothing the entry holds."""
    token = "tok" + "-EXAMPLE-" + "x" * 8  # built here, shaped like nothing a scanner knows
    entries = [
        LIVING,
        {"hots": DEN, "name": "Example Den", "token": token},  # entry 2: the typo
        {"host": ["192.0.2.30", token]},  # 3: a host that isn't a string
        {"host": "  ", "token": token},  # 4
        [token],  # 5
        "",  # 6
        7,  # 7
        None,  # 8
        True,  # 9
    ]
    (config_dir / "config.json").write_text(json.dumps({"hubs": entries}))
    s = load_settings()
    assert s.hubs == (HubSettings(LIVING),)
    assert list(s.problems) == [
        f"ignoring hub entry {n} in config.json ({why}): expected a host or {{host, name}}"
        for n, why in [
            (2, 'an object without "host"'),
            (3, 'its "host" is not a non-empty string'),
            (4, 'its "host" is not a non-empty string'),
            (5, "a list"),
            (6, "an empty string"),
            (7, "a number"),
            (8, "null"),
            (9, "true or false"),
        ]
    ]
    said = "\n".join(s.problems)
    assert token not in said and "Example Den" not in said and "hots" not in said and DEN not in said


def test_the_single_hub_form_is_named_as_such(config_dir):
    (config_dir / "config.json").write_text(json.dumps({"host": " ", "hubs": [{"name": "Example Den"}]}))
    assert list(load_settings().problems) == [
        'ignoring the top-level "host" in config.json (an empty string): expected a host or {host, name}',
        'ignoring hub entry 1 in config.json (an object without "host"): expected a host or {host, name}',
    ]


def test_a_list_or_an_object_where_a_plain_value_belongs_is_never_echoed(config_dir):
    token = "tok" + "-EXAMPLE-" + "x" * 40
    wrong = {"token": token}
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "hubs": [{"host": LIVING, "backend": wrong, "remote_slot": [token]}],
                "protocol": token,  # a long string is only counted
                "port": wrong,
                "ng_port": "8089",  # a short plain value is still shown as written
                "history": wrong,
                "feedback": [token],
                "volume_up_limit": wrong,
            }
        )
    )
    said = list(load_settings().problems)
    assert said == [
        f"ignoring backend an object for hub {LIVING} in config.json: expected auto, stock or harmony-ng",
        f"ignoring remote_slot a list for hub {LIVING} in config.json: expected a whole number from 1 to 6",
        f"ignoring protocol a string of {len(token)} characters in config.json: expected WEBSOCKETS or XMPP",
        "ignoring port an object in config.json: expected a number from 1 to 65535",
        "ignoring ng_port '8089' in config.json: expected a number from 1 to 65535",
        "ignoring history an object in config.json: expected true or false",
        "ignoring feedback a list in config.json: expected true or false",
        f"ignoring volume_up_limit an object in config.json: expected a whole number from 1 to {VOLUME_UP_LIMIT}",
    ]
    assert token not in "\n".join(said)


def test_save_hub_adds_and_fills_names_but_never_renames(config_dir):
    (config_dir / "config.json").write_text(json.dumps({"host": LIVING, "protocol": "XMPP"}))
    save_hub(DEN, "Den")
    save_hub(LIVING, "Living Room")  # fills the missing name
    save_hub(DEN, "Renamed In The App")  # a name you have is kept
    data = json.loads((config_dir / "config.json").read_text())
    assert data == {
        "protocol": "XMPP",
        "hubs": [{"host": LIVING, "name": "Living Room"}, {"host": DEN, "name": "Den"}],
    }


def test_missing_or_corrupt_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HARMONY_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("HARMONY_HOST", raising=False)
    monkeypatch.delenv("HARMONY_HOSTS", raising=False)
    assert load_settings().configured is False
    (tmp_path / "config.json").write_text("{not json")
    assert load_settings().hubs == ()


# --- the feedback switch (off by default, the reverse of history) ---------------------------------
def test_feedback_is_off_by_default(config_dir):
    s = load_settings()
    assert s.feedback is False and s.problems == ()


def test_the_feedback_switch_in_config_and_env(config_dir, monkeypatch):
    (config_dir / "config.json").write_text(json.dumps({"hubs": [{"host": LIVING}], "feedback": True}))
    assert load_settings().feedback is True
    monkeypatch.setenv("HARMONY_FEEDBACK", "off")  # the environment wins over the file, both ways
    assert load_settings().feedback is False
    (config_dir / "config.json").write_text(json.dumps({"hubs": [{"host": LIVING}], "feedback": False}))
    monkeypatch.setenv("HARMONY_FEEDBACK", "ON")
    assert load_settings().feedback is True
    monkeypatch.setenv("HARMONY_FEEDBACK", "  ")  # blank is unset: the file decides
    assert load_settings().feedback is False


def test_a_bad_feedback_value_is_a_problem_and_leaves_it_off(config_dir, monkeypatch):
    monkeypatch.setenv("HARMONY_FEEDBACK", "maybe")
    s = load_settings()
    assert s.feedback is False and any("HARMONY_FEEDBACK" in p for p in s.problems)
    # A bad environment value is ignored, not obeyed as "off": a valid file value still applies.
    (config_dir / "config.json").write_text(json.dumps({"hubs": [{"host": LIVING}], "feedback": True}))
    s = load_settings()
    assert s.feedback is True and any("HARMONY_FEEDBACK" in p for p in s.problems)
    monkeypatch.delenv("HARMONY_FEEDBACK")
    (config_dir / "config.json").write_text(json.dumps({"hubs": [{"host": LIVING}], "feedback": "yes"}))
    s = load_settings()
    assert s.feedback is False and any("config.json" in p and "feedback" in p for p in s.problems)


def test_remote_slot_per_hub(config_dir):
    """Harmony-NG's remote slot for presses through its key map: 1 to 6, default 1; anything else is a problem."""
    hubs = [
        {"host": LIVING},
        {"host": DEN, "remote_slot": 3},
        {"host": "192.0.2.24", "remote_slot": 7},
        {"host": "192.0.2.22", "remote_slot": "2"},
        {"host": "192.0.2.23", "remote_slot": True},
    ]
    (config_dir / "config.json").write_text(json.dumps({"hubs": hubs}))
    s = load_settings()
    assert [h.remote_slot for h in s.hubs] == [1, 3, 1, 1, 1]
    bad = [p for p in s.problems if "remote_slot" in p]
    assert len(bad) == 3 and all("expected a whole number from 1 to 6" in p for p in bad)
