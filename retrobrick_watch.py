"""Watch retrobrick.net for new user profiles with id < MAX_ID_EXCLUSIVE and
post each new one to a Discord webhook.

All configuration comes from environment variables:
  WEBHOOK_URL     Discord webhook URL (required)
  PROFILE_URL     Profile page URL with {id} where the user id goes (required)
  USERNAME_REGEX  Regex with one capture group that extracts the username
                  from the profile page HTML (required)
  RUN_SECONDS     Stop after this many seconds. 0 or unset = run until the
                  id limit is reached.

State lives in last_id.json next to this file: {"last_id": N}, where N is the
highest user id that already exists (or was already announced).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

MAX_ID_EXCLUSIVE = 261  # only ids < 261, i.e. 1..260
POLL_SECONDS = 5
HTTP_TIMEOUT = 10
STATE_FILE = Path(__file__).resolve().with_name("last_id.json")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing environment variable: {name}")
    return value


def load_last() -> int:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"{STATE_FILE.name} not found. Create it as {{\"last_id\": N}}.")
    except json.JSONDecodeError as e:
        sys.exit(f"{STATE_FILE.name} is not valid JSON: {e}")
    last = data.get("last_id") if isinstance(data, dict) else None
    if not isinstance(last, int) or isinstance(last, bool) or last < 0:
        sys.exit(
            f"{STATE_FILE.name}: last_id is unset. Set it to the highest user id "
            "that already exists, e.g. {\"last_id\": 123}."
        )
    return last


def save_last(last: int) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"last_id": last}) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def fetch_profile(session, profile_url, username_re, uid):
    """Return (exists, username_or_None). A 404 means 'not registered yet'."""
    r = session.get(
        profile_url.replace("{id}", str(uid)),
        timeout=HTTP_TIMEOUT,
        allow_redirects=False,
    )
    if r.status_code == 404:
        return False, None
    if r.status_code != 200:
        raise RuntimeError(f"unexpected HTTP status {r.status_code} for id {uid}")
    m = username_re.search(r.text)
    return True, (m.group(1).strip() if m else None)


def post_discord(session, webhook_url, profile_url, uid, name) -> None:
    payload = {
        "embeds": [
            {
                "title": "New user registered",
                "description": f"**{name or 'unknown username'}** (ID {uid})",
                "url": profile_url.replace("{id}", str(uid)),
            }
        ]
    }
    for _ in range(5):
        r = session.post(webhook_url, json=payload, timeout=HTTP_TIMEOUT)
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 1))
            except (ValueError, TypeError):
                wait = 1.0
            time.sleep(min(max(wait, 0.5), 30))
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Discord kept rate-limiting the webhook")


def main() -> None:
    webhook_url = require_env("WEBHOOK_URL")
    profile_url = require_env("PROFILE_URL")
    username_regex = require_env("USERNAME_REGEX")
    if "{id}" not in profile_url:
        sys.exit("PROFILE_URL must contain {id} where the user id goes.")
    try:
        username_re = re.compile(username_regex)
    except re.error as e:
        sys.exit(f"USERNAME_REGEX is not a valid regex: {e}")
    if username_re.groups < 1:
        sys.exit("USERNAME_REGEX needs one capture group around the username.")

    run_seconds = int(os.environ.get("RUN_SECONDS", "0") or "0")
    deadline = time.monotonic() + run_seconds if run_seconds > 0 else None

    session = requests.Session()
    session.headers["User-Agent"] = "retrobrick-watch/1.0"

    last = load_last()
    while last + 1 < MAX_ID_EXCLUSIVE and (deadline is None or time.monotonic() < deadline):
        try:
            exists, name = fetch_profile(session, profile_url, username_re, last + 1)
            if exists:
                post_discord(session, webhook_url, profile_url, last + 1, name)
                last += 1
                save_last(last)
                continue  # check the next id immediately
        except (requests.RequestException, RuntimeError) as e:
            print("error:", e, file=sys.stderr)
        time.sleep(POLL_SECONDS)

    if last + 1 >= MAX_ID_EXCLUSIVE:
        print(f"Reached the id limit (last announced id: {last}). Done.")


if __name__ == "__main__":
    main()
