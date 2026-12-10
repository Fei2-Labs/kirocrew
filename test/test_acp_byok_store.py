"""The BYOK key store validates names, stores owner-only, and injects without leaking.

Every credential value here comes from ``synthetic_credentials`` and every file
lives under ``tmp_path``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from kiro_crew import platform_compat
from kiro_crew.acp import byok
from kiro_crew.testing.synthetic_credentials import aws_secret, github_classic, synth

OPENAI_VALUE = synth(32, seed=5)
ANTHROPIC_VALUE = aws_secret(seed=9)
OTHER_VALUE = github_classic()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home" / byok.BYOK_FILENAME
    monkeypatch.setattr(byok, "byok_path", lambda: path)
    return path


# -- names ------------------------------------------------------------------


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "_x", "a1", "A"])
def test_a_posix_identifier_is_a_valid_key_name(name: str) -> None:
    assert byok.is_valid_key_name(name) is True


@pytest.mark.parametrize("name", ["", "1ABC", "A=B", "A B", "A\x00B", "A-B", "A\n", "KEY\n"])
def test_a_name_that_is_not_an_identifier_is_not_a_valid_key_name(name: str) -> None:
    assert byok.is_valid_key_name(name) is False


def test_every_known_key_hint_is_a_valid_key_name() -> None:
    assert byok.KNOWN_KEY_HINTS
    assert all(byok.is_valid_key_name(hint) for hint in byok.KNOWN_KEY_HINTS)


def test_byok_path_lives_under_the_data_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("kiro_crew.config.data_home", lambda: tmp_path)
    assert byok.byok_path() == tmp_path / byok.BYOK_FILENAME


# -- loading ----------------------------------------------------------------


def test_a_missing_store_loads_as_empty(store: Path) -> None:
    assert byok.load_byok_keys() == {}
    assert byok.load_byok_keys(for_update=True) == {}


def test_a_store_that_is_not_json_loads_as_empty_and_logs_without_the_value(
    store: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store.parent.mkdir(parents=True)
    store.write_text("not json " + OPENAI_VALUE, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=byok.logger.name):
        assert byok.load_byok_keys() == {}
    assert "not valid JSON" in caplog.text
    assert OPENAI_VALUE not in caplog.text


def test_a_strict_read_refuses_a_store_that_is_not_json(store: Path) -> None:
    store.parent.mkdir(parents=True)
    store.write_text("{", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        byok.load_byok_keys(for_update=True)


def test_a_store_that_is_not_utf8_loads_as_empty_and_logs_without_the_value(
    store: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store.parent.mkdir(parents=True)
    store.write_bytes(b"\xff\xfe" + OPENAI_VALUE.encode("utf-8"))
    with caplog.at_level(logging.WARNING, logger=byok.logger.name):
        assert byok.load_byok_keys() == {}
    assert "not valid UTF-8" in caplog.text
    assert OPENAI_VALUE not in caplog.text


def test_a_strict_read_refuses_a_store_that_is_not_utf8(store: Path) -> None:
    store.parent.mkdir(parents=True)
    store.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(UnicodeDecodeError):
        byok.load_byok_keys(for_update=True)


def test_a_spawn_with_a_store_that_is_not_utf8_injects_no_key(store: Path) -> None:
    store.parent.mkdir(parents=True)
    store.write_bytes(b"\xff\xfe\x00bad")
    env: dict[str, str] = {}
    byok.inject_byok_env(env)
    assert env == {}


def test_an_unreadable_store_loads_as_empty_but_a_strict_read_raises(
    store: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store.mkdir(parents=True)  # a directory where the file should be
    with caplog.at_level(logging.WARNING, logger=byok.logger.name):
        assert byok.load_byok_keys() == {}
    assert "unreadable" in caplog.text
    with pytest.raises(OSError):
        byok.load_byok_keys(for_update=True)


@pytest.mark.parametrize("document", ["[]", '"x"', "null", "{}", '{"keys": []}', '{"keys": 3}'])
def test_a_store_with_an_unexpected_shape_loads_as_empty(store: Path, document: str) -> None:
    store.parent.mkdir(parents=True)
    store.write_text(document, encoding="utf-8")
    assert byok.load_byok_keys() == {}


def test_entries_with_a_bad_name_or_a_non_string_value_are_dropped_individually(
    store: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store.parent.mkdir(parents=True)
    store.write_text(
        json.dumps(
            {
                "keys": {
                    "OPENAI_API_KEY": OPENAI_VALUE,
                    "bad name": OTHER_VALUE,
                    "ANTHROPIC_API_KEY": 12345,
                }
            }
        ),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING, logger=byok.logger.name):
        loaded = byok.load_byok_keys()
    assert loaded == {"OPENAI_API_KEY": OPENAI_VALUE}
    assert "invalid key name" in caplog.text
    assert "non-string value for ANTHROPIC_API_KEY" in caplog.text
    assert OTHER_VALUE not in caplog.text


# -- saving -----------------------------------------------------------------


def test_saved_keys_round_trip_and_the_parent_directory_is_created(store: Path) -> None:
    byok.save_byok_keys({"OPENAI_API_KEY": OPENAI_VALUE, "ANTHROPIC_API_KEY": ANTHROPIC_VALUE})
    assert byok.load_byok_keys() == {
        "OPENAI_API_KEY": OPENAI_VALUE,
        "ANTHROPIC_API_KEY": ANTHROPIC_VALUE,
    }
    document = json.loads(store.read_text(encoding="utf-8"))
    assert document["version"] == 1


def test_a_save_leaves_no_temp_file_behind(store: Path) -> None:
    byok.save_byok_keys({"OPENAI_API_KEY": OPENAI_VALUE})
    assert [p.name for p in store.parent.iterdir()] == [byok.BYOK_FILENAME]


@pytest.mark.skipif(os.name != "posix", reason="owner-only modes are a POSIX concept")
def test_the_store_is_owner_only_even_when_it_pre_existed_world_readable(store: Path) -> None:
    store.parent.mkdir(parents=True)
    store.write_text("{}", encoding="utf-8")
    store.chmod(0o644)
    byok.save_byok_keys({"OPENAI_API_KEY": OPENAI_VALUE})
    assert store.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("name", ["", "A=B", "1X", "A B"])
def test_saving_an_invalid_name_is_refused_before_anything_is_written(
    store: Path, name: str
) -> None:
    with pytest.raises(byok.ByokError, match="invalid BYOK key name"):
        byok.save_byok_keys({"OPENAI_API_KEY": OPENAI_VALUE, name: OTHER_VALUE})
    assert not store.exists()
    assert not store.parent.exists()


def test_saving_a_non_string_value_is_refused_before_anything_is_written(store: Path) -> None:
    with pytest.raises(byok.ByokError, match="must be a string"):
        byok.save_byok_keys({"OPENAI_API_KEY": 7})  # type: ignore[dict-item]
    assert not store.exists()


def test_a_save_still_lands_when_restricting_permissions_fails(
    store: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(_path: Path) -> None:
        raise OSError("no chmod here")

    monkeypatch.setattr(platform_compat, "restrict_to_owner", refuse)
    with caplog.at_level(logging.WARNING, logger=byok.logger.name):
        byok.save_byok_keys({"OPENAI_API_KEY": OPENAI_VALUE})
    assert byok.load_byok_keys() == {"OPENAI_API_KEY": OPENAI_VALUE}
    assert caplog.text.count("could not restrict BYOK store permissions") == 2


def test_a_failed_rename_propagates_leaves_the_old_store_and_removes_the_temp_file(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    byok.save_byok_keys({"OPENAI_API_KEY": OPENAI_VALUE})

    def fail(_src: Path, _dst: Path) -> None:
        raise OSError("rename refused")

    with monkeypatch.context() as patched:
        patched.setattr(byok, "replace_with_retry", fail)
        with pytest.raises(OSError, match="rename refused"):
            byok.save_byok_keys({"OPENAI_API_KEY": OTHER_VALUE})
    assert byok.load_byok_keys() == {"OPENAI_API_KEY": OPENAI_VALUE}
    assert [p.name for p in store.parent.iterdir()] == [byok.BYOK_FILENAME]


# -- single-key operations --------------------------------------------------


def test_setting_a_key_preserves_the_others_and_replaces_a_same_named_one(store: Path) -> None:
    byok.set_byok_key("OPENAI_API_KEY", OPENAI_VALUE)
    byok.set_byok_key("ANTHROPIC_API_KEY", ANTHROPIC_VALUE)
    byok.set_byok_key("OPENAI_API_KEY", OTHER_VALUE)
    assert byok.load_byok_keys() == {
        "OPENAI_API_KEY": OTHER_VALUE,
        "ANTHROPIC_API_KEY": ANTHROPIC_VALUE,
    }


def test_setting_a_key_with_an_invalid_name_is_refused_and_writes_nothing(store: Path) -> None:
    with pytest.raises(byok.ByokError, match="invalid BYOK key name"):
        byok.set_byok_key("BAD=NAME", OPENAI_VALUE)
    assert not store.exists()


def test_setting_a_key_never_overwrites_a_store_it_could_not_parse(store: Path) -> None:
    store.parent.mkdir(parents=True)
    store.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        byok.set_byok_key("OPENAI_API_KEY", OPENAI_VALUE)
    assert store.read_text(encoding="utf-8") == "{corrupt"


def test_removing_a_key_reports_whether_it_existed(store: Path) -> None:
    byok.set_byok_key("OPENAI_API_KEY", OPENAI_VALUE)
    byok.set_byok_key("ANTHROPIC_API_KEY", ANTHROPIC_VALUE)
    assert byok.remove_byok_key("OPENAI_API_KEY") is True
    assert byok.remove_byok_key("OPENAI_API_KEY") is False
    assert byok.load_byok_keys() == {"ANTHROPIC_API_KEY": ANTHROPIC_VALUE}


def test_removing_from_a_missing_store_returns_false_without_creating_it(store: Path) -> None:
    assert byok.remove_byok_key("OPENAI_API_KEY") is False
    assert not store.exists()


def test_clearing_leaves_an_empty_store_file_rather_than_deleting_it(store: Path) -> None:
    byok.set_byok_key("OPENAI_API_KEY", OPENAI_VALUE)
    byok.clear_byok_keys()
    assert store.exists()
    assert byok.load_byok_keys() == {}
    assert OPENAI_VALUE not in store.read_text(encoding="utf-8")


# -- injection --------------------------------------------------------------


def test_injection_lets_the_stored_value_win_over_an_inherited_variable(store: Path) -> None:
    byok.set_byok_key("OPENAI_API_KEY", OPENAI_VALUE)
    env = {"OPENAI_API_KEY": "inherited", "PATH": "/bin"}
    returned = byok.inject_byok_env(env)
    assert returned is env
    assert env == {"OPENAI_API_KEY": OPENAI_VALUE, "PATH": "/bin"}


def test_injection_skips_a_blank_stored_value_so_it_cannot_shadow_an_inherited_key(
    store: Path,
) -> None:
    byok.save_byok_keys({"OPENAI_API_KEY": "", "ANTHROPIC_API_KEY": ANTHROPIC_VALUE})
    env = {"OPENAI_API_KEY": "inherited"}
    byok.inject_byok_env(env)
    assert env == {"OPENAI_API_KEY": "inherited", "ANTHROPIC_API_KEY": ANTHROPIC_VALUE}


def test_injection_touches_nothing_when_no_store_exists_and_never_reaches_os_environ(
    store: Path,
) -> None:
    env: dict[str, str] = {"PATH": "/bin"}
    byok.inject_byok_env(env)
    assert env == {"PATH": "/bin"}
    byok.set_byok_key("OPENAI_API_KEY", OPENAI_VALUE)
    byok.inject_byok_env({})
    assert os.environ.get("OPENAI_API_KEY") != OPENAI_VALUE
