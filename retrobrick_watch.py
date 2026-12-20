"""Watch retrobrick.net for new user profiles with id < MAX_ID_EXCLUSIVE and
post each new one to a Discord webhook as a green embed that pings @everyone.

Environment variables:
  WEBHOOK_URL       Discord webhook URL (required)
  RUN_SECONDS       Stop after this many seconds. 0 or unset = run until the
                    id limit is reached.

Optional overrides, in case the site changes (defaults are written against the
page source of existing profile 61 and missing profile 999, 2026-12-20):
  PROFILE_URL       Profile page URL with {id} where the user id goes
  USERNAME_REGEX    One capture group: the username
  AVATAR_REGEX      One capture group: the avatar path or URL
  REGISTERED_REGEX  One capture group: the registration time (ISO 8601 or text)
  AVATAR_BASE_URL   Prefix for a relative avatar path

To test on one profile without posting anything:
  python retrobrick_watch.py --check 61

State lives in last_id.json next to this file: {"last_id": N}, where N is the
highest user id that already exists (or was already announced).
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

MAX_ID_EXCLUSIVE = 261  # only ids < 261, i.e. 1..260
POLL_SECONDS = 5
HTTP_TIMEOUT = 10
EMBED_GREEN = 0x2ECC71  # Discord embed colors are plain integers
STATE_FILE = Path(__file__).resolve().with_name("last_id.json")

DEFAULT_PROFILE_URL = "https://www.retrobrick.net/users/{id}/profile"
DEFAULT_AVATAR_BASE_URL = "https://cdn.retrobrick.net/"
# The page is a Next.js app. The title is plain HTML; the avatar path and the
# registration time sit in the page's embedded data, where quotes are escaped
# as \" , which is why these patterns contain \\" .
DEFAULT_USERNAME_REGEX = r"<title>(.+?)\s*(?:'|&#x27;|&#39;|\u2019)s Profile - Retrobrick</title>"
DEFAULT_AVATAR_REGEX = (
    r'\\"userId\\":\d+,\\"username\\":\\"[^\\"]*\\",\\"avatarUrl\\":\\"([^\\"]+)\\"'
)
DEFAULT_REGISTERED_REGEX = (
    r'\\"user\\":\{\\"id\\":\d+,\\"username\\":\\"[^\\"]*\\",.{0,4000}?\\"createdAt\\":\\"([^\\"]+)\\"'
)
# Next.js puts this in the page when the profile does not exist. The site can
# answer such a page with HTTP 200, so the status code alone is not enough.
NOT_FOUND_MARKER = "NEXT_HTTP_ERROR_FALLBACK;404"


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing environment variable: {name}")
    return value


def compile_regex(env_name: str, default: str):
    raw = os.environ.get(env_name, "").strip() or default
    try:
        rx = re.compile(raw)
    except re.error as e:
        sys.exit(f"{env_name} is not a valid regex: {e}")
    if rx.groups < 1:
        sys.exit(f"{env_name} needs one capture group around the value to extract.")
    return rx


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


def classify(status: int, text: str, uid: int) -> str:
    """'missing', 'exists' or 'unexpected' for a profile page response."""
    if status == 404 or NOT_FOUND_MARKER in text:
        return "missing"
    # A real profile carries the user object for exactly this id.
    if status == 200 and ('\\"user\\":{\\"id\\":%d,' % uid) in text:
        return "exists"
    return "unexpected"


def extract_info(page_url, text, regexes, avatar_base):
    """Pull 'username', 'avatar' and 'registered' out of a profile page.

    A key is missing when its regex did not match.
    """
    info = {}
    for key, rx in regexes.items():
        m = rx.search(text)
        if m:
            value = html.unescape(m.group(1)).strip()
            if value:
                info[key] = value
    if "avatar" in info:
        avatar = urljoin(avatar_base, info["avatar"])  # path or full URL
        if urlparse(avatar).scheme in ("http", "https"):
            info["avatar"] = avatar
        else:
            del info["avatar"]
    return info


def fetch_profile(session, profile_url, regexes, avatar_base, uid):
    """Return (exists, info). Raises RuntimeError on an unexpected response."""
    page_url = profile_url.replace("{id}", str(uid))
    r = session.get(page_url, timeout=HTTP_TIMEOUT, allow_redirects=False)
    kind = classify(r.status_code, r.text, uid)
    if kind == "missing":
        return False, {}
    if kind == "unexpected":
        raise RuntimeError(
            f"unexpected response for id {uid} (HTTP {r.status_code}, "
            "no user data in the page: blocked, redirected or layout changed?)"
        )
    return True, extract_info(page_url, r.text, regexes, avatar_base)


def check_profile(session, profile_url, regexes, avatar_base, uid) -> None:
    """Debug helper (python retrobrick_watch.py --check 61): shows what the
    site returns and what each regex captures, saves the HTML, posts nothing."""
    page_url = profile_url.replace("{id}", str(uid))
    r = session.get(page_url, timeout=HTTP_TIMEOUT, allow_redirects=False)
    print(f"GET {page_url}")
    print(f"status: {r.status_code}")
    if "Location" in r.headers:
        print(f"redirects to: {r.headers['Location']}")
    print(f"page kind: {classify(r.status_code, r.text, uid)}")
    out = Path(f"profile_{uid}.html")
    out.write_text(r.text, encoding="utf-8")
    print(f"raw HTML saved to {out} ({len(r.text)} characters)")
    info = extract_info(page_url, r.text, regexes, avatar_base)
    for key in ("username", "avatar", "registered"):
        print(f"{key}: {info.get(key, '(no match)')}")


def format_registered(value: str) -> str:
    """ISO 8601 time -> Discord timestamp (shown in each viewer's time zone);
    anything else is shown as the site wrote it."""
    try:
        ts = int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return value[:1024]
    return f"<t:{ts}:F> (<t:{ts}:R>)"


def build_payload(profile_url, uid, info, detected_unix):
    name = info.get("username") or "unknown"
    if "registered" in info:
        date_field = {"name": "Registered", "value": format_registered(info["registered"]), "inline": False}
    else:
        # The page time was not captured: show when this script saw the user.
        date_field = {"name": "Detected", "value": f"<t:{detected_unix}:F>", "inline": False}
    embed = {
        "title": "New user registered",
        "url": profile_url.replace("{id}", str(uid)),
        "color": EMBED_GREEN,
        "fields": [
            {"name": "ID", "value": str(uid), "inline": True},
            {"name": "Username", "value": name[:1024], "inline": True},
            date_field,
        ],
    }
    if "avatar" in info:
        embed["thumbnail"] = {"url": info["avatar"]}
    return {
        "content": "@everyone",
        "allowed_mentions": {"parse": ["everyone"]},
        "embeds": [embed],
    }


def post_discord(session, webhook_url, profile_url, uid, info) -> None:
    payload = build_payload(profile_url, uid, info, int(time.time()))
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
    check_uid = None
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        if not sys.argv[2].isdigit():
            sys.exit("usage: python retrobrick_watch.py --check <user id>")
        check_uid = int(sys.argv[2])
    webhook_url = "" if check_uid is not None else require_env("WEBHOOK_URL")
    profile_url = os.environ.get("PROFILE_URL", "").strip() or DEFAULT_PROFILE_URL
    if "{id}" not in profile_url:
        sys.exit("PROFILE_URL must contain {id} where the user id goes.")
    avatar_base = os.environ.get("AVATAR_BASE_URL", "").strip() or DEFAULT_AVATAR_BASE_URL
    regexes = {
        "username": compile_regex("USERNAME_REGEX", DEFAULT_USERNAME_REGEX),
        "avatar": compile_regex("AVATAR_REGEX", DEFAULT_AVATAR_REGEX),
        "registered": compile_regex("REGISTERED_REGEX", DEFAULT_REGISTERED_REGEX),
    }

    run_seconds = int(os.environ.get("RUN_SECONDS", "0") or "0")
    deadline = time.monotonic() + run_seconds if run_seconds > 0 else None

    session = requests.Session()
    session.headers["User-Agent"] = "retrobrick-watch/1.0"

    if check_uid is not None:
        check_profile(session, profile_url, regexes, avatar_base, check_uid)
        return

    last = load_last()
    while last + 1 < MAX_ID_EXCLUSIVE and (deadline is None or time.monotonic() < deadline):
        try:
            exists, info = fetch_profile(session, profile_url, regexes, avatar_base, last + 1)
            if exists:
                post_discord(session, webhook_url, profile_url, last + 1, info)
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
