"""run.py has to start: every other test imports what it needs and never runs it."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Ends the run at the first thing run_polling() does once it has an event loop.
START = """
import runpy
import sys
import data.database
import utils.helpers
from telegram.ext import Application

async def initialize(self):
    print("polling, with jobs", sorted(job.name for job in self.job_queue.jobs()))
    raise KeyboardInterrupt

data.database.init_db = lambda: None
utils.helpers.drop_old_logs = lambda: None  # these are the developer's
data.database.get_setting = {"puller": sys.argv[1]}.get
Application.initialize = initialize
runpy.run_path("run.py", run_name="__main__")
"""


@pytest.mark.parametrize("puller, jobs", [
    ("running", ["heartbeat", "key_check", "signal_poll", "snapshot"]),
    ("stopped", ["heartbeat", "key_check", "snapshot"])])
def test_run_py_gets_as_far_as_polling(puller, jobs):
    """In an interpreter of its own, since other tests leave an event loop behind."""
    env = os.environ | {"BOT_TOKEN": "1:test", "CHAT_ID": "1", "HYPERLIQUID_ACCOUNT_ADDRESS": ""}
    result = subprocess.run(
        [sys.executable, "-c", START, puller], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert f"polling, with jobs {jobs}" in result.stdout
