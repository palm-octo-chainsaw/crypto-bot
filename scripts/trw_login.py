"""Log in to TRW by hand in a normal Chrome window and save the session for the bot.

TRW's login form carries a "Verify you are human" check, so a person has to
complete it, in a browser that nothing is automating. Once that window is closed,
the session is read from its profile and the bot reuses it until TRW expires it.

    python -m scripts.trw_login [output.json]
"""

import asyncio
import os
import shutil
import subprocess
import sys

from playwright.async_api import async_playwright

from constants import TRW_SIGNAL_URL
from data.scraper import BROWSER_CONTEXT, SESSION_DIR, _is_logged_out, _wait_for_channel_or_login

CHROME = os.getenv("CHROME_BIN", "google-chrome-stable")
SESSION_PATH = os.path.abspath(SESSION_DIR)
PROFILE_DIR = os.path.join(SESSION_PATH, "login-profile")
DEFAULT_OUTPUT = os.path.join(SESSION_PATH, "state.json")


def log_in_by_hand(profile: str) -> None:
    """Open Chrome on a profile of its own and wait for the user to close it."""
    os.makedirs(profile, mode=0o700, exist_ok=True)
    print("Log in, wait for the signal channel to load, then close the window.", flush=True)
    subprocess.run(
        [CHROME, f"--user-data-dir={profile}", "--no-first-run",
         # Playwright opens the profile with this store, and must be able to
         # decrypt the cookies Chrome wrote.
         "--password-store=basic", TRW_SIGNAL_URL],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


async def save_session(profile: str, output: str) -> None:
    """Write the profile's session to `output`, once it is seen to open the channel."""
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            profile, executable_path=shutil.which(CHROME), headless=True, **BROWSER_CONTEXT)
        try:
            page = await context.new_page()
            await page.goto(TRW_SIGNAL_URL, wait_until="domcontentloaded", timeout=60000)
            await _wait_for_channel_or_login(page)
            if await _is_logged_out(page):
                raise SystemExit("Not logged in, so no session was saved. Run this again to retry.")

            os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
            # The file grants access to the account, so only its owner may read it.
            os.close(os.open(output, os.O_CREAT | os.O_WRONLY, 0o600))
            os.chmod(output, 0o600)
            await context.storage_state(path=output)
        finally:
            await context.close()
    print(f"Session saved to {output}", flush=True)


def main(output: str = DEFAULT_OUTPUT, profile: str = PROFILE_DIR) -> None:
    log_in_by_hand(profile)
    asyncio.run(save_session(profile, output))
    # Holds the same login as the saved file, and is only needed to produce it.
    shutil.rmtree(profile)


if __name__ == "__main__":
    main(*sys.argv[1:2])
