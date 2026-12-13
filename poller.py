#!/usr/bin/env python3
"""
Movie-Alert: ranked multi-theatre watcher for BookMyShow.

Checks ONE BookMyShow showtimes page (English, all formats) for a date and
looks for specific screens at specific theatres, in a ranked order. When a
theatre gets bookable shows (not sold out, after the earliest allowed time)
it sends ONE Telegram message for that theatre and rings your phone through
a Telegram voice call (CallMeBot, free).

BookMyShow embeds all showtimes as JSON in the page (window.__INITIAL_STATE__):
  venue-card -> showtimesSections[] -> showtimes[] -> additionalData
     showDateCode "20261225", showTimeCode "1930", showTime "07:30 PM",
     availStatus "3" available / "2" filling fast / "1" almost full / "0" sold out
     screenAttr / attributes e.g. "DOLBY CINEMA", "PCX HDR by BARCO", "PXL"

Modes:
  python poller.py                 one check (laptop or GitHub Actions)
  python poller.py --loop          laptop: check every 3 min forever (log file)
  python poller.py --report DATE   print the ranked table for DATE, send nothing
  python poller.py --test-call     send a test Telegram message + test call
"""

import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", ROOT / "config.json"))
STATE_PATH = Path(os.environ.get("STATE_PATH", ROOT / "state.json"))
LOCAL_SETTINGS_PATH = Path(os.environ.get("LOCAL_SETTINGS_PATH", ROOT / "local_settings.json"))

# Laptop/cloud hand-off. The laptop writes "<unix time> <codes it already alerted>"
# (e.g. "1797081670 ALUC,AMBH" or "1797081670 -") to the repo variable
# LAPTOP_HEARTBEAT after every successful check. The cloud is woken every minute
# but only does a real (paid) check once nobody has checked for CHECK_GAP_SECONDS.
HEARTBEAT_VAR = "LAPTOP_HEARTBEAT"
CHECK_GAP_SECONDS = int(os.environ.get("CHECK_GAP_SECONDS", 8 * 60))

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
STATUS_TEXT = {"3": "Available", "2": "Filling fast", "1": "Almost full", "0": "Sold out"}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}


# ---------------------------------------------------------------- config/state

def load_json(path, default=None):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def fetch_repo_config(repo):
    """Laptop: download config.json from the GitHub repo so it's edited in ONE
    place. Saves a local copy; returns None (use the local copy) on any problem."""
    url = f"https://raw.githubusercontent.com/{repo}/main/config.json?t={int(time.time())}"
    try:
        r = requests.get(url, timeout=20, headers={"Cache-Control": "no-cache"})
        r.raise_for_status()
        cfg = json.loads(r.text)
    except (requests.RequestException, ValueError) as exc:
        print(f"Couldn't use config.json from GitHub ({type(exc).__name__}); using local copy.")
        return None
    try:
        save_json(CONFIG_PATH, cfg)  # keep the laptop copy in sync
    except OSError:
        pass
    return cfg


def load_config(date_override=None):
    local = load_json(LOCAL_SETTINGS_PATH, default={}) or {}  # laptop secrets
    cfg = None
    if os.environ.get("GITHUB_ACTIONS") != "true" and local.get("github_repo"):
        cfg = fetch_repo_config(local["github_repo"])
    if cfg is None:
        cfg = load_json(CONFIG_PATH, default={}) or {}
    cfg.update(local)

    for env_key, cfg_key in {
        "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
        "TELEGRAM_CHAT_ID": "telegram_chat_id",
        "CALLMEBOT_USER": "callmebot_user",
        "REQUESTED_DATE": "requested_date",
    }.items():
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key]
    if date_override:
        cfg["requested_date"] = date_override

    cfg["target_urls"] = [t.format(date=cfg["requested_date"]) for t in cfg["url_templates"]]
    missing = [k for k in ("telegram_bot_token", "telegram_chat_id", "requested_date", "theatres")
               if not cfg.get(k)]
    if missing:
        sys.exit(f"Missing required config: {', '.join(missing)}")
    return cfg


def load_state():
    state = load_json(STATE_PATH, default={}) or {}
    state.setdefault("open", {})  # venue_code -> True/False (last seen bookable)
    return state


# ---------------------------------------------------------------- fetching

def fetch(cfg, url):
    """Laptop: direct request (India IP). Cloud: via ScraperAPI / PROXY_URL."""
    scraper_key = os.environ.get("SCRAPERAPI_KEY")
    if scraper_key:
        api_url = "https://api.scraperapi.com/?" + urllib.parse.urlencode(
            {"api_key": scraper_key, "country_code": "in", "url": url}
        )
        resp = requests.get(api_url, timeout=90)
        resp.raise_for_status()
        return resp.text

    proxy = os.environ.get("PROXY_URL")
    proxies = {"http": proxy, "https": proxy} if proxy else None
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    try:
        session.get("https://in.bookmyshow.com/", timeout=30, proxies=proxies)
    except requests.RequestException:
        pass
    resp = session.get(url, timeout=30, proxies=proxies,
                       headers={"Referer": "https://in.bookmyshow.com/explore/movies-hyderabad"})
    resp.raise_for_status()
    return resp.text


# ---------------------------------------------------------------- parsing

def extract_state(html):
    """Return the parsed window.__INITIAL_STATE__ object, or None."""
    i = html.find("__INITIAL_STATE__")
    if i < 0:
        return None
    start = html.find("{", i)
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html, start)
        return obj
    except ValueError:
        return None


def iter_venue_cards(obj):
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            ad = o.get("additionalData")
            if o.get("type") == "venue-card" and isinstance(ad, dict) and ad.get("venueCode"):
                yield o
                continue
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)


def time_code(a):
    """'1930' from additionalData (showTimeCode, else parse '07:30 PM')."""
    code = str(a.get("showTimeCode") or "")
    if re.fullmatch(r"\d{4}", code):
        return code
    m = re.match(r"(\d{1,2}):(\d{2})\s*([AP]M)", a.get("showTime", ""), re.I)
    if not m:
        return ""
    h, mnt, ampm = int(m.group(1)), m.group(2), m.group(3).upper()
    h = h % 12 + (12 if ampm == "PM" else 0)
    return f"{h:02d}{mnt}"


def shows_by_venue(state_obj, date):
    """{venue_code: [show dict, ...]} for shows on `date`."""
    out = {}
    for card in iter_venue_cards(state_obj):
        code = card["additionalData"]["venueCode"]
        for sec in card.get("showtimesSections") or []:
            fmt = ((sec.get("analytics") or {}).get("format") or "").strip()
            for st in sec.get("showtimes") or []:
                a = st.get("additionalData") or {}
                if str(a.get("showDateCode")) != date:
                    continue  # BMS falls back to another date when ours isn't open
                out.setdefault(code, []).append({
                    "time": a.get("showTime", ""),
                    "time_code": time_code(a),
                    "screen": (st.get("screenAttr") or a.get("attributes") or "").strip(),
                    "format": fmt,
                    "status": str(a.get("availStatus", "")),
                })
    return out


def matching_shows(theatre, venue_shows, cfg):
    """Shows at this theatre's wanted screen, in English, after earliest_show."""
    pats = [p.lower() for p in theatre["screen_match"]]
    avoid = [p.lower() for p in theatre.get("screen_avoid", [])]
    earliest = cfg.get("earliest_show", "0000")
    res = []
    for s in venue_shows.get(theatre["venue_code"], []):
        label = f"{s['screen']} {s['format']}".lower()
        if not any(p in label for p in pats) or any(p in label for p in avoid):
            continue
        if not s["format"].lower().startswith("english"):
            continue
        if s["time_code"] and s["time_code"] < earliest:
            continue
        res.append(s)
    res.sort(key=lambda s: s["time_code"])
    return res


def ranked_status(cfg, venue_shows):
    """List of (theatre, shows, bookable_shows) in rank order."""
    rows = []
    for t in sorted(cfg["theatres"], key=lambda t: t["rank"]):
        shows = matching_shows(t, venue_shows, cfg)
        bookable = [s for s in shows if s["status"] in ("1", "2", "3")]
        rows.append((t, shows, bookable))
    return rows


def short_status(shows, bookable):
    if bookable:
        return f"OPEN ({len(bookable)} show{'s' if len(bookable) > 1 else ''} with seats)"
    if shows:
        return "sold out"
    return "not open yet"


# ---------------------------------------------------------------- messages

def pretty_date(d):
    return dt.date(int(d[:4]), int(d[4:6]), int(d[6:])).strftime("%a, %d %b %Y")


def tickets_text(cfg):
    """'4 TICKETS' from config 'tickets_to_book', or '' if not set."""
    try:
        n = int(cfg.get("tickets_to_book") or 0)
    except (TypeError, ValueError):
        return ""
    return f"{n} TICKET{'S' if n != 1 else ''}" if n > 0 else ""


def theatre_message(cfg, rows, idx):
    t, shows, bookable = rows[idx]
    n = len(rows)
    date = cfg["requested_date"]
    lines = [f"OPEN: #{t['rank']} of {n} - {t['name']}"]
    if tickets_text(cfg):
        lines.append(f"BOOK {tickets_text(cfg)} (paid only)")
    lines += [
        f"Movie: {cfg.get('movie', '')} (English)",
        f"Date: {pretty_date(date)}",
    ]
    if str(cfg.get("note", "")).strip():
        lines.append(f"Note: {cfg['note']}")
    lines += ["", "Shows:"]
    for s in shows:
        three_d = " 3D" if "3d" in s["format"].lower() else ""
        lines.append(f"- {s['time']}  {s['screen']}{three_d}  - {STATUS_TEXT.get(s['status'], '?')}")
    lines += ["", f"Check these seats: {t['seats']}", ""]
    higher = rows[:idx]
    if higher:
        lines.append("Higher-ranked theatres:")
        for ht, hs, hb in higher:
            lines.append(f"- #{ht['rank']} {ht['name']}: {short_status(hs, hb)}")
        if any(hb for _, _, hb in higher):
            lines.append("A higher-ranked theatre is open: book that one first!")
    else:
        lines.append("This is your #1 choice.")
    lines += [
        "",
        f"Spotted: {dt.datetime.now(IST).strftime('%I:%M %p IST, %d %b')}",
        f"Book: https://in.bookmyshow.com/cinemas/hyderabad/{t['venue_slug']}/buytickets/{t['venue_code']}/{date}",
    ]
    return "\n".join(lines)


def send_telegram(cfg, text, attempts=3):
    """Send a Telegram message, retrying short network blips. Returns True/False."""
    url = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage"
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.post(url, json={"chat_id": cfg["telegram_chat_id"], "text": text,
                                            "disable_web_page_preview": True}, timeout=20)
            resp.raise_for_status()
            return True
        except requests.RequestException as exc:
            # Never print the URL: it contains the bot token.
            print(f"Telegram send failed (try {attempt}/{attempts}): {type(exc).__name__}")
            if attempt < attempts:
                time.sleep(10)
    return False


def send_ntfy(cfg, title, text):
    """Phone alarm via the free ntfy app: max priority (rings until dismissed if
    'Keep alerting for highest priority' is on in the app). Never raises."""
    topic = (cfg.get("ntfy_topic") or "").strip()
    if not topic:
        return False
    for attempt in range(1, 4):
        try:
            r = requests.post(f"https://ntfy.sh/{topic}", data=text.encode("utf-8"), timeout=20,
                              headers={"Title": title.encode("utf-8"), "Priority": "5",
                                       "Tags": "rotating_light,movie_camera"})
            r.raise_for_status()
            print("ntfy alarm sent")
            return True
        except requests.RequestException as exc:
            print(f"ntfy send failed (try {attempt}/3): {type(exc).__name__}")
            if attempt < 3:
                time.sleep(10)
    return False


CALL_ATTEMPTS = 5
CALL_RETRY_SECONDS = 120


def _call_worker(user, text):
    # CallMeBot needs the user's "+" / "@" sent as-is (it rejects "%2B").
    url = ("http://api.callmebot.com/start.php?source=auth&user="
           + urllib.parse.quote(user.replace(" ", ""), safe="+@")
           + "&" + urllib.parse.urlencode({"text": text[:250], "lang": "en-IN-Standard-A",
                                           "rpt": "3", "cc": "missed"}))
    for attempt in range(1, CALL_ATTEMPTS + 1):
        try:
            r = requests.get(url, timeout=90)
            # CallMeBot answers with an HTML page; keep only its readable text.
            body = re.sub(r"(?is)<(script|style|head).*?</\1>", " ", r.text)
            body = re.sub(r"<[^>]+>", " ", body)
            body = re.sub(r"\s+", " ", body).strip()
        except requests.RequestException as exc:
            body = f"request failed: {exc}"
        print(f"Call attempt {attempt}/{CALL_ATTEMPTS}: CallMeBot says: {body[:400]}")
        sys.stdout.flush()
        if re.search(r"not authori[sz]ed|wrong format", body, re.I):
            return  # retrying won't help; fix config/authorization
        if not re.search(r"flood|too many|busy|request failed|skip", body, re.I):
            return  # call went through
        if attempt < CALL_ATTEMPTS:
            print(f"CallMeBot is busy; retrying the call in {CALL_RETRY_SECONDS // 60} min.")
            sys.stdout.flush()
            time.sleep(CALL_RETRY_SECONDS)
    print("Gave up calling after several tries - rely on the Telegram message.")


def phone_call(cfg, text, wait=False):
    """Ring the phone via a Telegram voice call (CallMeBot), retrying in the
    background so checking continues meanwhile. Never raises."""
    user = (cfg.get("callmebot_user") or "").strip()
    if not user or "PASTE" in user:
        print("Call skipped: callmebot_user not set")
        return
    import threading
    t = threading.Thread(target=_call_worker, args=(user, text), daemon=False)
    t.start()
    if wait:
        t.join()


# ---------------------------------------------------------------- one check

def check_once(cfg, skip_codes=()):
    """Fetch, alert on newly-open theatres. Returns the state dict, or None if
    BookMyShow couldn't be read."""
    venue_shows = None
    for url in cfg["target_urls"]:
        try:
            html = fetch(cfg, url)
        except requests.RequestException as exc:
            print(f"fetch failed for {url}: {exc}")
            continue
        st = extract_state(html)
        if st is None:
            print(f"page had no showtimes data ({len(html)} bytes) - blocked or changed?")
            continue
        venue_shows = shows_by_venue(st, cfg["requested_date"])
        break
    if venue_shows is None:
        return None

    state = load_state()
    rows = ranked_status(cfg, venue_shows)
    newly_open = []
    for i, (t, shows, bookable) in enumerate(rows):
        code = t["venue_code"]
        is_open = bool(bookable)
        print(f"#{t['rank']} {t['name']}: {short_status(shows, bookable)}")
        was_open = state["open"].get(code, False) or code in skip_codes
        if is_open and not was_open:
            newly_open.append(i)
        state["open"][code] = is_open

    for i in newly_open:
        t = rows[i][0]
        if send_telegram(cfg, theatre_message(cfg, rows, i)):
            print(f"Telegram sent for #{t['rank']} {t['name']}")
        else:
            # Not delivered: forget it so the next check alerts again.
            state["open"][t["venue_code"]] = False
            print(f"Telegram FAILED for #{t['rank']} {t['name']}; will retry next check")
    if newly_open:
        best = rows[newly_open[0]][0]
        count = f" {tickets_text(cfg)}" if tickets_text(cfg) else ""
        send_ntfy(cfg, f"BOOK{count} NOW: #{best['rank']} {best['name']}",
                  f"{cfg.get('movie', '')} is open for {pretty_date(cfg['requested_date'])}. "
                  f"Check Telegram for shows and seats.")
        phone_call(cfg, f"Movie alert! Number {best['rank']}, {best['call_name']}, is open for "
                        f"December {int(cfg['requested_date'][6:])}. "
                        + (f"Book {tickets_text(cfg).lower()}. " if tickets_text(cfg) else "")
                        + "Check Telegram now.")

    state["checked_at"] = int(time.time())
    save_json(STATE_PATH, state)
    return state


# ---------------------------------------------------------------- laptop <-> cloud

def parse_heartbeat():
    raw = (os.environ.get(HEARTBEAT_VAR) or "").strip()
    try:
        parts = raw.split()
        ts = int(parts[0])
        codes = set() if len(parts) < 2 or parts[1] == "-" else set(parts[1].split(","))
        return ts, codes
    except (ValueError, IndexError):
        return 0, set()


def cloud_should_skip(laptop_ts):
    state = load_json(STATE_PATH, default={}) or {}
    cloud_ts = int(state.get("cloud_checked_at", 0) or 0)
    last = max(laptop_ts, cloud_ts)
    who = "laptop" if laptop_ts >= cloud_ts else "cloud"
    age = int(time.time()) - last
    if last and age < CHECK_GAP_SECONDS:
        print(f"Last check by {who} {age}s ago (< {CHECK_GAP_SECONDS}s); skipping, 0 credits used.")
        return True
    print(f"Last check by {who} {age}s ago; laptop looks off, cloud checks now.")
    return False


def send_heartbeat(cfg, state):
    token, repo = cfg.get("github_token"), cfg.get("github_repo")
    if not token or not repo:
        print("Heartbeat skipped: github_token / github_repo not set")
        return
    open_codes = sorted(c for c, v in state["open"].items() if v)
    value = f"{int(time.time())} {','.join(open_codes) or '-'}"
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
               "X-GitHub-Api-Version": "2022-11-28"}
    base = f"https://api.github.com/repos/{repo}/actions/variables"
    body = {"name": HEARTBEAT_VAR, "value": value}
    try:
        r = requests.patch(f"{base}/{HEARTBEAT_VAR}", headers=headers, json=body, timeout=30)
        if r.status_code == 404:
            r = requests.post(base, headers=headers, json=body, timeout=30)
        print(f"Heartbeat {'sent' if r.status_code < 300 else 'failed: HTTP %s' % r.status_code}: {value}")
    except requests.RequestException as exc:
        print(f"Heartbeat failed: {exc}")


# ---------------------------------------------------------------- entry points

def report(date):
    cfg = load_config(date_override=date)
    html = fetch(cfg, cfg["target_urls"][0])
    st = extract_state(html)
    if st is None:
        sys.exit(f"No showtimes data in page ({len(html)} bytes).")
    rows = ranked_status(cfg, shows_by_venue(st, date))
    print(f"Ranked report for {pretty_date(date)} (English, from {cfg.get('earliest_show')}):")
    for t, shows, bookable in rows:
        print(f"\n#{t['rank']} {t['name']}: {short_status(shows, bookable)}")
        for s in shows:
            print(f"   {s['time']}  {s['screen']}  [{s['format']}]  {STATUS_TEXT.get(s['status'], '?')}")


def test_call():
    cfg = load_config()
    if send_telegram(cfg, "Movie-Alert test message. If you got this, Telegram alerts work."):
        print("Test Telegram message sent.")
    else:
        print("Test Telegram message FAILED - check the laptop's internet. Trying the call anyway.")
    if cfg.get("ntfy_topic"):
        send_ntfy(cfg, "Movie-Alert TEST", "If your phone is ringing, the alarm works. Tap to stop.")
    phone_call(cfg, "This is a test call from your movie alert bot. Calls are working.", wait=True)


def main():
    if "--report" in sys.argv:
        report(sys.argv[sys.argv.index("--report") + 1])
        return 0
    if "--test-call" in sys.argv:
        test_call()
        return 0

    if os.environ.get("GITHUB_ACTIONS") == "true":
        laptop_ts, laptop_codes = parse_heartbeat()
        if cloud_should_skip(laptop_ts):
            return 0
        state = check_once(load_config(), skip_codes=laptop_codes)
        if state is not None:
            state["cloud_checked_at"] = int(time.time())
            save_json(STATE_PATH, state)
        return 0

    loop = "--loop" in sys.argv
    interval = int(os.environ.get("CHECK_EVERY_SECONDS", 180))
    if loop:
        log = open(ROOT / "local_log.txt", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    while True:
        print(time.strftime("--- %d %b %H:%M:%S ---"))
        try:
            cfg = load_config()
            state = check_once(cfg)
            if state is not None:  # only report "alive" if BookMyShow answered
                send_heartbeat(cfg, state)
        except SystemExit:
            raise
        except Exception as exc:
            print(f"Run error: {exc!r}")
        sys.stdout.flush()
        if not loop:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
