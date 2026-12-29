"""JSON round-trip and message formatting in utils/helpers."""
import json
import os
import time

import pytest

from utils import helpers
from utils.helpers import format_message, load_json, write_json


def test_write_json_then_load_json_round_trip(tmp_path):
    path = tmp_path / "targets.json"

    write_json(path, {"BTC": 60.0, "USDC": 40.0})

    assert load_json(path) == {"BTC": 60.0, "USDC": 40.0}
    assert json.loads(path.read_text()) == {"BTC": 60.0, "USDC": 40.0}


def test_write_json_overwrites_existing_content(tmp_path):
    path = tmp_path / "targets.json"
    write_json(path, {"BTC": 100.0})

    write_json(path, {"ETH": 100.0})

    assert load_json(path) == {"ETH": 100.0}


def test_write_json_leaves_the_old_file_when_it_fails_halfway(tmp_path):
    """The bot can't start on a targets file that no longer loads."""
    path = tmp_path / "targets.json"
    write_json(path, {"BTC": 100.0})

    with pytest.raises(TypeError):
        write_json(path, {"ETH": 50.0, "SOL": object()})

    assert load_json(path) == {"BTC": 100.0}


def test_old_logs_are_deleted_and_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setattr(helpers, "LOG_DIR", tmp_path)
    ages = {"2026_09_15.log": 91, "2026_10_02.log": 89, "2026_12_29.log": 0, "heartbeat": 200}
    for name, days in ages.items():
        (tmp_path / name).write_text("x")
        written = time.time() - days * 86_400
        os.utime(tmp_path / name, (written, written))

    helpers.drop_old_logs()

    assert {path.name for path in tmp_path.iterdir()} == ages.keys() - {"2026_09_15.log"}


def test_a_log_that_cannot_be_deleted_does_not_stop_the_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(helpers, "LOG_DIR", tmp_path)
    folder = tmp_path / "2026_09_15.log"  # unlink() refuses a directory
    folder.mkdir()
    os.utime(folder, (0, 0))

    helpers.drop_old_logs()

    assert folder.exists()


def test_format_message_wraps_in_a_code_block():
    assert format_message("hello") == "```\nhello```"
