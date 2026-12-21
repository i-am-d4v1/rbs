"""Watch retrobrick.net for new user profiles with id < MAX_ID_EXCLUSIVE and
post each new one to a Discord webhook as a green embed that pings @everyone.

If the user's avatar render does not exist yet, the embed is posted with a
placeholder thumbnail. The script then re-checks that user every
AVATAR_RECHECK_SECONDS and edits the same Discord message (no second ping) as
soon as the render exists. After that it never looks at that user again.

Environment variables:
  WEBHOOK_URL       Discord webhook URL (required)
  RUN_SECONDS       Stop after this many seconds. 0 or unset = run until every
                    id below the limit is announced and no avatar is pending.
  PUSH_STATE        "1" = commit and push last_id.json after every state
                    change (the GitHub workflow sets this).

Optional tuning:
  AVATAR_RECHECK_SECONDS  How often a pending avatar is re-checked (default 30)
  AVATAR_GIVE_UP_HOURS    Stop waiting for a render after this long (default 48)
  POLL_SECONDS            How often the next user id is checked (default 5)
  PLACEHOLDER_AVATAR_URL  Thumbnail used until the render exists

Optional overrides, in case the site changes (defaults are written against the
page source of existing profile 61 and missing profile 999, 2026-12-20):
  PROFILE_URL       Profile page URL with {id} where the user id goes
  USERNAME_REGEX    One capture group: the username
  AVATAR_REGEX      One capture group: the avatar path or URL
  REGISTERED_REGEX  One capture group: the registration time (ISO 8601 or text)
  AVATAR_BASE_URL   Prefix for a relative avatar path

To test on one profile without posting anything:
  python retrobrick_watch.py --check 61

State lives in last_id.json next to this file:
  {"last_id": N, "pending": [...]}
N is the highest user id that already exists (or was already announced).
"pending" is written by the script; leave it out when you edit the file by hand.
"""
import html
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import requests


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        sys.exit(f"{name} must be a number, got {raw!r}")
    if value <= 0:
        sys.exit(f"{name} must be greater than 0, got {raw!r}")
    return value


MAX_ID_EXCLUSIVE = 261  # only ids < 261, i.e. 1..260
POLL_SECONDS = env_float("POLL_SECONDS", 5)
AVATAR_RECHECK_SECONDS = env_float("AVATAR_RECHECK_SECONDS", 30)
AVATAR_GIVE_UP_HOURS = env_float("AVATAR_GIVE_UP_HOURS", 48)
HTTP_TIMEOUT = 10
PROBE_TIMEOUT = 5
EMBED_GREEN = 0x2ECC71  # Discord embed colors are plain integers
STATE_FILE = Path(__file__).resolve().with_name("last_id.json")

PLACEHOLDER_AVATAR_URL = (
    os.environ.get("PLACEHOLDER_AVATAR_URL", "").strip()
    or "https://www.retrobrick.net/ContentPending.png"
)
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


# ---------------------------------------------------------------- state ----

def load_state() -> dict:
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
    pending = []
    raw = data.get("pending", [])
    for e in raw if isinstance(raw, list) else []:
        if (
            isinstance(e, dict)
            and isinstance(e.get("id"), int)
            and isinstance(e.get("message_id"), str)
            and e["message_id"]
        ):
            since = e.get("since") if isinstance(e.get("since"), (int, float)) else time.time()
            detected = e.get("detected") if isinstance(e.get("detected"), (int, float)) else since
            pending.append(
                {
                    "id": e["id"],
                    "message_id": e["message_id"],
                    "username": e.get("username") if isinstance(e.get("username"), str) else None,
                    "registered": e.get("registered") if isinstance(e.get("registered"), str) else None,
                    "detected": int(detected),
                    "since": int(since),
                }
            )
        else:
            print(f"warning: ignoring malformed pending entry in {STATE_FILE.name}: {e!r}", file=sys.stderr)
    return {"last_id": last, "pending": pending}


def write_state_file(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")
    tmp.replace(STATE_FILE)


def git(*args):
    return subprocess.run(
        ["git", *args],
        cwd=STATE_FILE.parent,
        capture_output=True,
        text=True,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
    )


def push_state(reason: str) -> None:
    """Commit and push the state file right away (only when PUSH_STATE=1).

    Pulls with rebase first, so a commit someone else made to the repo in the
    meantime does not make the push fail. Retries; never raises."""
    if os.environ.get("PUSH_STATE") != "1":
        return
    if git("add", STATE_FILE.name).returncode != 0:
        print("error: git add failed; state is only saved locally", file=sys.stderr)
        return
    if git("diff", "--cached", "--quiet").returncode == 0:
        return  # nothing changed
    commit = git("commit", "-q", "-m", f"state: {reason}")
    if commit.returncode != 0:
        print(f"error: git commit failed: {(commit.stderr or commit.stdout).strip()}", file=sys.stderr)
        return
    last_error = ""
    for attempt in range(1, 6):
        pull = git("pull", "--rebase", "--autostash", "-q")
        if pull.returncode == 0:
            push = git("push", "-q")
            if push.returncode == 0:
                return
            last_error = (push.stderr or push.stdout).strip()
        else:
            git("rebase", "--abort")
            last_error = (pull.stderr or pull.stdout).strip()
        time.sleep(2 * attempt)
    print(
        "error: could not push the state after 5 attempts (saved locally; the "
        f"workflow's last step tries again): {last_error}",
        file=sys.stderr,
    )


def persist(state: dict, reason: str) -> None:
    try:
        write_state_file(state)
    except OSError as e:
        print(f"error: could not write {STATE_FILE.name}: {e}", file=sys.stderr)
        return
    push_state(reason)


# ---------------------------------------------------------- site / avatar ----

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

    A key is missing when its regex did not match. A missing 'avatar' is
    normal for a user whose render does not exist yet."""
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


def avatar_candidates(profile_url, cdn_url):
    """Addresses that can show the avatar, best first. The site itself loads
    avatars through its own image endpoint; the raw CDN object is the fallback."""
    p = urlparse(profile_url)
    via_site = f"{p.scheme}://{p.netloc}/_next/image?url={quote(cdn_url, safe='')}&w=384&q=75"
    return [via_site, cdn_url]


def looks_like_image(head: bytes) -> bool:
    return head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or (
        head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    )


def probe_image(session, url):
    """Return (ok, description). ok = HTTP 200 and the body is a real image
    (image/* content type, or image file signature when the type is generic)."""
    try:
        with session.get(url, stream=True, timeout=PROBE_TIMEOUT) as r:
            ctype = r.headers.get("Content-Type", "")
            head = next(r.iter_content(chunk_size=16), b"") if r.status_code == 200 else b""
            ok = r.status_code == 200 and (ctype.lower().startswith("image/") or looks_like_image(head))
            return ok, f"HTTP {r.status_code}, Content-Type: {ctype or '(none)'}"
    except requests.RequestException as e:
        return False, f"request failed: {e}"


def resolve_avatar(session, profile_url, cdn_url):
    """First avatar address that serves a real image, or None while the render
    does not exist yet (no avatar in the page, or the image is not served)."""
    if not cdn_url:
        return None
    for url in avatar_candidates(profile_url, cdn_url):
        ok, _ = probe_image(session, url)
        if ok:
            return url
    return None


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
    if "avatar" not in info:
        print("render ready: NO (the page has no avatar address yet)")
        return
    ready = False
    print("avatar addresses tried, best first:")
    for url in avatar_candidates(profile_url, info["avatar"]):
        ok, desc = probe_image(session, url)
        ready = ready or ok
        print(f"  {'OK ' if ok else 'BAD'} {desc}\n      {url}")
    print(f"render ready: {'YES' if ready else 'NO (no address serves an image yet)'}")


# --------------------------------------------------------------- Discord ----

def format_registered(value: str) -> str:
    """ISO 8601 time -> Discord timestamp (shown in each viewer's time zone);
    anything else is shown as the site wrote it."""
    try:
        ts = int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return value[:1024]
    return f"<t:{ts}:F> (<t:{ts}:R>)"


def build_embed(profile_url, entry, thumbnail_url):
    name = entry.get("username") or "unknown"
    if entry.get("registered"):
        date_field = {"name": "Registered", "value": format_registered(entry["registered"]), "inline": False}
    else:
        # The page time was not captured: show when this script saw the user.
        date_field = {"name": "Detected", "value": f"<t:{entry['detected']}:F>", "inline": False}
    return {
        "title": "New user registered",
        "url": profile_url.replace("{id}", str(entry["id"])),
        "color": EMBED_GREEN,
        "fields": [
            {"name": "ID", "value": str(entry["id"]), "inline": True},
            {"name": "Username", "value": name[:1024], "inline": True},
            date_field,
        ],
        "thumbnail": {"url": thumbnail_url},
    }


def webhook_endpoint(webhook_url, suffix="", **params):
    """Webhook URL + path suffix + extra query parameters (keeps existing ones,
    e.g. thread_id)."""
    parts = urlsplit(webhook_url)
    query = dict(parse_qsl(parts.query))
    query.update(params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + suffix, urlencode(query), ""))


def discord_call(session, method, url, payload):
    for _ in range(5):
        r = session.request(method, url, json=payload, timeout=HTTP_TIMEOUT)
        if r.status_code != 429:
            return r
        try:
            wait = float(r.json().get("retry_after", 1))
        except (ValueError, TypeError, AttributeError):
            wait = 1.0
        time.sleep(min(max(wait, 0.5), 30))
    raise RuntimeError("Discord kept rate-limiting the webhook")


def post_message(session, webhook_url, embed):
    """Post the announcement (with the @everyone ping). Returns the message id."""
    payload = {"content": "@everyone", "allowed_mentions": {"parse": ["everyone"]}, "embeds": [embed]}
    r = discord_call(session, "POST", webhook_endpoint(webhook_url, wait="true"), payload)
    r.raise_for_status()
    try:
        return str(r.json()["id"])
    except (ValueError, KeyError, TypeError):
        return None


def edit_message(session, webhook_url, message_id, embed):
    """Replace the embed of an earlier message. An edit never pings again.
    Returns False when the message no longer exists."""
    payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    r = discord_call(session, "PATCH", webhook_endpoint(webhook_url, f"/messages/{message_id}"), payload)
    if r.status_code == 404:
        return False
    r.raise_for_status()
    return True


# ------------------------------------------------------------ main logic ----

def announce(session, webhook_url, profile_url, uid, info, state) -> None:
    if uid <= state["last_id"]:
        return  # already announced; never post an id twice
    avatar = resolve_avatar(session, profile_url, info.get("avatar"))
    now = int(time.time())
    entry = {
        "id": uid,
        "username": info.get("username"),
        "registered": info.get("registered"),
        "detected": now,
        "since": now,
    }
    message_id = post_message(session, webhook_url, build_embed(profile_url, entry, avatar or PLACEHOLDER_AVATAR_URL))
    state["last_id"] = uid  # in memory first: this id can no longer be posted again in this run
    if avatar is None:
        if message_id:
            entry["message_id"] = message_id
            state["pending"].append(entry)
            print(f"id {uid}: no render yet, posted with the placeholder; re-checking every {AVATAR_RECHECK_SECONDS:g} s")
        else:
            print(f"warning: Discord returned no message id for id {uid}, cannot update its thumbnail later", file=sys.stderr)
    persist(state, f"announced {uid}")


def check_pending(session, webhook_url, profile_url, regexes, avatar_base, state) -> None:
    changed = False
    give_up = AVATAR_GIVE_UP_HOURS * 3600
    for entry in list(state["pending"]):
        uid = entry["id"]
        try:
            if time.time() - entry["since"] > give_up:
                print(f"id {uid}: still no render after {AVATAR_GIVE_UP_HOURS:g} h, giving up; the placeholder stays")
            else:
                exists, info = fetch_profile(session, profile_url, regexes, avatar_base, uid)
                if not exists:
                    print(f"id {uid}: profile no longer exists, stopped checking")
                else:
                    avatar = resolve_avatar(session, profile_url, info.get("avatar"))
                    if avatar is None:
                        continue  # still no render; try again later
                    if edit_message(session, webhook_url, entry["message_id"], build_embed(profile_url, entry, avatar)):
                        print(f"id {uid}: render ready, message updated, stopped checking")
                    else:
                        print(f"id {uid}: the Discord message is gone, stopped checking")
            state["pending"].remove(entry)
            changed = True
        except (requests.RequestException, RuntimeError) as e:
            print(f"error (avatar check for id {uid}):", e, file=sys.stderr)
    if changed:
        persist(state, "avatar update")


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

    state = load_state()
    next_pending_check = 0.0
    while deadline is None or time.monotonic() < deadline:
        if state["last_id"] + 1 < MAX_ID_EXCLUSIVE:
            uid = state["last_id"] + 1
            try:
                exists, info = fetch_profile(session, profile_url, regexes, avatar_base, uid)
                if exists:
                    announce(session, webhook_url, profile_url, uid, info, state)
                    continue  # check the next id immediately
            except (requests.RequestException, RuntimeError) as e:
                print("error:", e, file=sys.stderr)
        if state["pending"] and time.monotonic() >= next_pending_check:
            check_pending(session, webhook_url, profile_url, regexes, avatar_base, state)
            next_pending_check = time.monotonic() + AVATAR_RECHECK_SECONDS
        if state["last_id"] + 1 >= MAX_ID_EXCLUSIVE and not state["pending"]:
            print(f"Reached the id limit (last announced id: {state['last_id']}) and no avatar is pending. Done.")
            break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
