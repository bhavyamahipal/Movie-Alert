#!/usr/bin/env python3
"""
Ticket-booking watcher.

Polls a URL (a BookMyShow / District showtimes page, or an internal API
request you grabbed from your browser's DevTools) and sends a Telegram
message the moment a given theatre appears with booking open.

State is tracked in state.json so you get alerted on the *transition*
to "available" instead of on every run.

Everything is driven by config.json (and/or environment variables), so
nothing site-specific is hardcoded -- if BookMyShow/District change their
markup you only edit config, not code.
"""

import json
import os
import re
import sys
import time
import urllib.parse
from collections import Counter
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", ROOT / "config.json"))
STATE_PATH = Path(os.environ.get("STATE_PATH", ROOT / "state.json"))
LOCAL_SETTINGS_PATH = Path(os.environ.get("LOCAL_SETTINGS_PATH", ROOT / "local_settings.json"))

# Laptop/cloud hand-off: the laptop writes "<unix time> <0|1>" to the repo
# variable LAPTOP_HEARTBEAT after every successful check. The cloud run skips
# (and spends no ScraperAPI credits) while that heartbeat is fresh.
HEARTBEAT_VAR = "LAPTOP_HEARTBEAT"
# The cloud is woken every minute but only does a real (paid) check once nobody
# - laptop or cloud - has checked for this long. Woken every 1 min + 8 min gap
# means a check always happens within ~9 min of the previous one.
CHECK_GAP_SECONDS = int(os.environ.get("CHECK_GAP_SECONDS", 8 * 60))

# Look like a real Chrome on Windows -- BMS rejects obvious bots.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


def load_json(path, default=None):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def load_config():
    cfg = load_json(CONFIG_PATH, default={}) or {}

    # Laptop-only secrets (Telegram + GitHub heartbeat token). Never commit this file.
    local = load_json(LOCAL_SETTINGS_PATH, default={}) or {}
    cfg.update(local)

    # Environment variables override the file (used by GitHub Actions secrets).
    env_map = {
        "TARGET_URL": "target_url",
        "THEATRE": "theatre",
        "MOVIE": "movie",
        "REQUESTED_DATE": "requested_date",
        "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
        "TELEGRAM_CHAT_ID": "telegram_chat_id",
    }
    for env_key, cfg_key in env_map.items():
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key]

    if os.environ.get("HEADERS_JSON"):
        cfg["headers"] = json.loads(os.environ["HEADERS_JSON"])

    # The BMS date is embedded in the URL, so build the URL from the template
    # and the (possibly overridden) requested_date. Set REQUESTED_DATE=20260717
    # to point everything at the 17th for a live end-to-end test.
    if cfg.get("url_template") and cfg.get("requested_date"):
        cfg["target_url"] = cfg["url_template"].format(date=cfg["requested_date"])

    # Multiple pages (e.g. one per language/format). Open if ANY page shows it.
    if cfg.get("url_templates") and cfg.get("requested_date"):
        cfg["target_urls"] = [
            t.format(date=cfg["requested_date"]) for t in cfg["url_templates"]
        ]
        cfg["target_url"] = cfg["target_urls"][0]
    else:
        cfg["target_urls"] = [cfg["target_url"]] if cfg.get("target_url") else []

    required = ["target_url", "telegram_bot_token", "telegram_chat_id"]
    detector = cfg.get("detector")
    if detector in ("bms_date", "venue_date"):
        required.append("requested_date")
    elif detector != "venue_date":
        required.append("theatre")
    if detector == "venue_date" and not (cfg.get("venue_code") or cfg.get("venue_codes")):
        sys.exit("venue_date detector needs 'venue_code' or 'venue_codes'")
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        sys.exit(f"Missing required config: {', '.join(missing)}")
    return cfg


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    resp = requests.post(
        url,
        json={"chat_id": chat_id, "text": text, "disable_web_page_preview": False},
        timeout=30,
    )
    resp.raise_for_status()


def fetch(cfg, url=None):
    """
    Fetch the target URL from an India egress when configured.

    BookMyShow blocks non-India / datacenter IPs (e.g. GitHub's US runners),
    so a plain request from CI gets a 403. Two ways to route through India:

    * SCRAPERAPI_KEY  -- routes via ScraperAPI with country_code=in and solves
                         anti-bot. Easiest for CI. Set it as a repo secret.
    * PROXY_URL       -- a standard http(s) proxy string, e.g.
                         "http://user:pass@in-proxy-host:port".

    With neither set, it makes a direct request with browser headers plus a
    cookie warm-up -- enough only when running from an India IP.
    """
    headers = dict(DEFAULT_HEADERS)
    headers.update(cfg.get("headers", {}))

    scraper_key = os.environ.get("SCRAPERAPI_KEY")
    if scraper_key:
        api_url = "https://api.scraperapi.com/?" + urllib.parse.urlencode(
            {"api_key": scraper_key, "country_code": "in", "url": url or cfg["target_url"]}
        )
        resp = requests.get(api_url, timeout=90)
        resp.raise_for_status()
        return resp.text

    proxy = os.environ.get("PROXY_URL")
    proxies = {"http": proxy, "https": proxy} if proxy else None

    session = requests.Session()
    session.headers.update(headers)

    # Warm-up: hit the homepage first to pick up cookies (helps soft bot checks).
    try:
        session.get("https://in.bookmyshow.com/", timeout=30, proxies=proxies)
    except requests.RequestException:
        pass

    resp = session.get(
        url or cfg["target_url"],
        timeout=30,
        proxies=proxies,
        headers={"Referer": "https://in.bookmyshow.com/explore/movies-chennai"},
    )
    resp.raise_for_status()
    return resp.text


def is_available_bms_date(page_text, cfg):
    """
    BookMyShow-specific detector for "a given date has opened for booking".

    BMS only renders showtimes for the date currently being displayed, and it
    silently falls back to the nearest available date when you request a date
    that hasn't opened yet. So the requested date (e.g. 20260720) sits at a
    low ~3 count (just the date-strip navigation) until it opens, at which
    point its showtimes render and it becomes the *dominant* date token.

    Rule: open when the requested date is the most-referenced date token on
    the page and it clears a small floor (well above strip-only noise).
    """
    requested = cfg["requested_date"]  # e.g. "20260720"
    floor = cfg.get("min_references", 10)

    tokens = re.findall(r"20\d{6}", page_text)
    if not tokens:
        return False

    counts = Counter(tokens)
    top_date, _ = counts.most_common(1)[0]
    requested_count = counts.get(requested, 0)

    return top_date == requested and requested_count >= floor


def is_available_venue_date(page_text, cfg):
    """
    Theatre-specific detector: is a given venue bookable on a given date?

    BMS renders a per-venue booking link like
        /cinemas/chennai/<slug>/buytickets/<venueCode>/<date>
    only when that venue has live shows for that exact date. Because the date
    is baked into the link, it can't be confused with the silent fallback
    (a fallback page carries /<code>/<fallbackDate>, not /<code>/<ourDate>).

    Set venue_code (one) or venue_codes (list). With a list, it's open when
    ANY of them is bookable for the date.
    """
    date = cfg["requested_date"]
    codes = cfg.get("venue_codes") or [cfg["venue_code"]]
    return any("/{}/{}".format(code, date) in page_text for code in codes)


def is_available(page_text, cfg):
    detector = cfg.get("detector")
    if detector == "venue_date":
        return is_available_venue_date(page_text, cfg)
    if detector == "bms_date":
        return is_available_bms_date(page_text, cfg)
    return is_available_generic(page_text, cfg)


def is_available_generic(page_text, cfg):
    """
    Booking is considered OPEN for the target theatre when the theatre name
    is present AND at least one 'booking is live' signal is present.

    Matching is case-insensitive and ignores extra whitespace so small
    formatting differences don't cause misses.
    """
    haystack = re.sub(r"\s+", " ", page_text).lower()

    theatre = re.sub(r"\s+", " ", cfg["theatre"]).lower().strip()
    if theatre not in haystack:
        return False

    # If the movie name is configured, require it too (avoids false hits when
    # the theatre is listed for other movies).
    movie = cfg.get("movie")
    if movie:
        if re.sub(r"\s+", " ", movie).lower().strip() not in haystack:
            return False

    # Signals that booking is actually live rather than "coming soon".
    open_signals = cfg.get(
        "open_signals",
        ["book tickets", "book now", '"showtimes"', "showtime", "select seats"],
    )
    # Signals that it's NOT yet open -- if present near-exclusively, treat as closed.
    closed_signals = cfg.get("closed_signals", ["notify me", "coming soon"])

    has_open = any(s.lower() in haystack for s in open_signals)
    only_closed = any(s.lower() in haystack for s in closed_signals) and not has_open

    return has_open and not only_closed


def build_open_message(cfg, page_text):
    """Telegram text for a date/venue opening, with the date, time and links."""
    import datetime as dt

    rd = cfg["requested_date"]
    day = dt.date(int(rd[0:4]), int(rd[4:6]), int(rd[6:8]))
    pretty = day.strftime("%a, %d %b %Y")  # e.g. Fri, 25 Dec 2026

    ist = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))
    seen = ist.strftime("%I:%M %p IST, %d %b")

    venue = cfg.get("venue_label") or cfg.get("venue_code") or ""

    # Direct link to the theatre's own page for that date, if the page has one.
    venue_link = ""
    codes = cfg.get("venue_codes") or ([cfg["venue_code"]] if cfg.get("venue_code") else [])
    for code in codes:
        m = re.search(r'/cinemas/[^"\'\s<>]*?/{}/{}'.format(re.escape(code), rd), page_text or "")
        if m:
            venue_link = "https://in.bookmyshow.com" + m.group(0)
            break

    lines = [
        "Booking OPEN",
        f"Movie: {cfg.get('movie', 'Movie')}",
    ]
    if venue:
        lines.append(f"Theatre: {venue}")
    lines.append(f"Date: {pretty}")
    lines.append(f"Spotted: {seen}")
    if cfg.get("note"):
        lines += ["", cfg["note"]]
    lines.append("")
    if venue_link:
        lines.append(f"Theatre page: {venue_link}")
    lines.append(f"All shows: {cfg['target_url']}")
    return "\n".join(lines)


def check_once(cfg):
    """One check. Returns True/False for availability, or None if every fetch failed."""
    state = load_json(STATE_PATH, default={"available": False}) or {"available": False}

    target_desc = cfg.get("theatre") or cfg.get("requested_date", "target")
    label = f"{cfg.get('movie', 'movie')} @ {target_desc}"

    available = False
    fetched_any = False
    page = ""
    for url in cfg["target_urls"]:
        try:
            page = fetch(cfg, url)
        except requests.RequestException as exc:
            # Transient network/blocking errors shouldn't crash the run.
            print(f"[{label}] fetch failed for {url}: {exc}")
            continue
        fetched_any = True
        hit = is_available(page, cfg)
        print(f"[{label}] {url} -> {hit} ({len(page)} bytes)")
        if hit:
            available = True
            cfg["target_url"] = url  # link the alert to the page that matched
            break  # stop early to save ScraperAPI credits

    if not fetched_any:
        print(f"[{label}] every fetch failed; leaving state unchanged")
        return None

    print(f"[{label}] available={available} (was {state.get('available')})")

    if available and not state.get("available"):
        if cfg.get("detector") in ("bms_date", "venue_date"):
            msg = build_open_message(cfg, page)
        else:
            msg = (
                f"Booking is OPEN\n\n"
                f"{cfg.get('movie', 'Movie')}\n"
                f"Theatre: {cfg['theatre']}\n\n"
                f"Book here: {cfg['target_url']}"
            )
        send_telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"], msg)
        print(f"[{label}] notification sent")

    # Persist current state so we don't re-alert every run.
    if available != state.get("available"):
        state["available"] = available
        state["checked_at"] = int(time.time())
        save_json(STATE_PATH, state)

    return available


def cloud_should_skip():
    """
    In GitHub Actions: skip unless nobody has checked for CHECK_GAP_SECONDS.
    "Last check" = the newer of the laptop's heartbeat and the cloud's own last check.
    """
    now = int(time.time())
    laptop_ts, laptop_found_open = 0, False
    raw = (os.environ.get(HEARTBEAT_VAR) or "").strip()
    if raw:
        try:
            parts = raw.split()
            laptop_ts = int(parts[0])
            laptop_found_open = len(parts) > 1 and parts[1] == "1"
        except (ValueError, IndexError):
            print(f"Unreadable heartbeat {raw!r}; ignoring it.")

    if laptop_found_open:
        print("Laptop already found booking open and alerted; cloud skips.")
        return True

    state = load_json(STATE_PATH, default={}) or {}
    cloud_ts = int(state.get("cloud_checked_at", 0) or 0)

    last = max(laptop_ts, cloud_ts)
    age = now - last
    who = "laptop" if laptop_ts >= cloud_ts else "cloud"
    if last and age < CHECK_GAP_SECONDS:
        print(f"Last check by {who} {age}s ago (< {CHECK_GAP_SECONDS}s); skipping, 0 credits used.")
        return True
    print(f"Last check by {who} {age}s ago; laptop looks off, cloud checks now.")
    return False


def send_heartbeat(cfg, available):
    """Laptop only: write '<unix time> <0|1>' to the repo variable LAPTOP_HEARTBEAT."""
    token = cfg.get("github_token")
    repo = cfg.get("github_repo")  # "username/repo"
    if not token or not repo:
        print("Heartbeat skipped: github_token / github_repo not set in local_settings.json")
        return
    value = f"{int(time.time())} {1 if available else 0}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base = f"https://api.github.com/repos/{repo}/actions/variables"
    body = {"name": HEARTBEAT_VAR, "value": value}
    try:
        r = requests.patch(f"{base}/{HEARTBEAT_VAR}", headers=headers, json=body, timeout=30)
        if r.status_code == 404:  # first run: variable doesn't exist yet
            r = requests.post(base, headers=headers, json=body, timeout=30)
        if r.status_code >= 300:
            print(f"Heartbeat failed: HTTP {r.status_code} {r.text[:200]}")
        else:
            print(f"Heartbeat sent: {value}")
    except requests.RequestException as exc:
        print(f"Heartbeat failed: {exc}")


def main():
    in_cloud = os.environ.get("GITHUB_ACTIONS") == "true"

    if in_cloud:
        if cloud_should_skip():
            return 0
        result = check_once(load_config())
        if result is not None:  # record successful cloud checks for the gap timer
            state = load_json(STATE_PATH, default={"available": False}) or {"available": False}
            state["cloud_checked_at"] = int(time.time())
            save_json(STATE_PATH, state)
        return 0

    # Laptop mode. "--loop" keeps checking every N seconds (default 180).
    loop = "--loop" in sys.argv
    interval = int(os.environ.get("CHECK_EVERY_SECONDS", 180))
    if loop:
        # Started hidden at login (pythonw), so write output to a log file instead.
        log = open(ROOT / "local_log.txt", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    while True:
        print(time.strftime("--- %d %b %H:%M:%S ---"))
        try:
            cfg = load_config()  # re-read each time so config edits apply live
            result = check_once(cfg)
            if result is not None:  # only report "alive" if BookMyShow answered
                send_heartbeat(cfg, result)
        except SystemExit:
            raise
        except Exception as exc:  # never let one bad run kill the loop
            print(f"Run error: {exc!r}")
        sys.stdout.flush()
        if not loop:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
