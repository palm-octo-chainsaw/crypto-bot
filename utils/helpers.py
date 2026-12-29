import json
import logging
import os
import time
from logging import Logger
from datetime import datetime
from pathlib import Path

LOG_DIR = Path("logs")
LOG_DAYS = 90


def load_json(file_path) -> dict:
    with open(file_path) as file:
        return json.load(file)


def write_json(file_path, data) -> None:
    """Replace the file in one step, so that a crash halfway can't leave one that no longer loads."""
    part = f"{file_path}.part"
    with open(part, "w") as file:
        json.dump(data, file, indent=4)
        file.flush()
        os.fsync(file.fileno())
    os.replace(part, file_path)


def setup_logging(level: str) -> Logger:
    logger = logging.getLogger(__name__)
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        encoding="utf-8",
        handlers=[
            logging.FileHandler(LOG_DIR / f"{datetime.now():%Y_%m_%d}.log"),
            logging.StreamHandler()
        ]
    )
    # httpx logs every request line at INFO, URL included — which puts the bot
    # token in the log on every getUpdates poll.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Two lines for every run of a job. The heartbeat alone was two thirds of the log.
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)
    return logger


def drop_old_logs() -> None:
    """Delete the logs not written to for LOG_DAYS. Every start of the bot begins a new one."""
    for path in LOG_DIR.glob("*.log"):
        try:
            if path.stat().st_mtime < time.time() - LOG_DAYS * 86_400:
                path.unlink()
        except OSError as err:
            logging.getLogger(__name__).warning("Could not delete the old log %s: %s", path, err)


def split_shorts(allocations: dict) -> tuple[dict, dict]:
    """Split signed signal allocations into (longs, shorts), both as positive weights."""
    longs = {symbol: pct for symbol, pct in allocations.items() if pct >= 0}
    shorts = {symbol: -pct for symbol, pct in allocations.items() if pct < 0}
    return longs, shorts


def format_message(message: str) -> str:
    return f"```\n{message}```"
