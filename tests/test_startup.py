"""run.py has to start: every other test imports what it needs and never runs it."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Ends the run at the first thing run_polling() does once it has an event loop.
START = """
import runpy
import data.database
from telegram.ext import Application

async def initialize(self):
    print("polling")
    raise KeyboardInterrupt

data.database.init_db = lambda: None
Application.initialize = initialize
runpy.run_path("run.py", run_name="__main__")
"""


def test_run_py_gets_as_far_as_polling():
    """In an interpreter of its own, since other tests leave an event loop behind."""
    env = os.environ | {"BOT_TOKEN": "1:test", "CHAT_ID": "1", "HYPERLIQUID_ACCOUNT_ADDRESS": ""}
    result = subprocess.run(
        [sys.executable, "-c", START], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "polling" in result.stdout
