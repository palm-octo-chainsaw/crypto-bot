import json
import logging
import os
from logging import Logger
from datetime import datetime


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
            logging.FileHandler(
                f"logs/{datetime.now().strftime('%Y_%m_%d')}.log"
            ),
            logging.StreamHandler()
        ]
    )
    # httpx logs every request line at INFO, URL included — which puts the bot
    # token in the log on every getUpdates poll.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return logger


def split_shorts(allocations: dict) -> tuple[dict, dict]:
    """Split signed signal allocations into (longs, shorts), both as positive weights."""
    longs = {symbol: pct for symbol, pct in allocations.items() if pct >= 0}
    shorts = {symbol: -pct for symbol, pct in allocations.items() if pct < 0}
    return longs, shorts


def format_message(message: str) -> str:
    return f"```\n{message}```"
