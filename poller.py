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
  python poller.py --loop          laptop: check every 1 min forever (log file)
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
LOCAL_OVERRIDES_PATH = Path(os.environ.get("LOCAL_OVERRIDES_PATH", ROOT / "local_overrides.json"))
BOOKABLE = ("1", "2", "3")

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

def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_json(path, default=None):
    """Read JSON. If the file is damaged (e.g. laptop lost power while saving),
    use the .bak copy, else `default` - never crash the bot over a bad file."""
    bak = path.with_name(path.name + ".bak")
    if path.exists():
        try:
            return _read_json(path)
        except (ValueError, UnicodeDecodeError, OSError) as exc:
            print(f"WARNING: {path.name} is damaged ({type(exc).__name__}); trying backup")
    if bak.exists():
        try:
            data = _read_json(bak)
            print(f"Using backup {bak.name}")
            return data
        except (ValueError, UnicodeDecodeError, OSError):
            print(f"WARNING: {bak.name} is damaged too; starting fresh")
    return default


def save_json(path, data):
    """Save safely: write a temp file, flush it to disk, then swap it in. A power
    cut can no longer leave a half-written file. Also keeps a .bak copy."""
    text = json.dumps(data, indent=2)
    for target in (path, path.with_name(path.name + ".bak")):
        tmp = target.with_name(target.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)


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
    # Laptop-only overrides (beat the GitHub config.json), e.g. {"earliest_show": "1000"}.
    cfg.update(load_json(LOCAL_OVERRIDES_PATH, default={}) or {})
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
        # India IP first. The free plan may refuse geotargeting (403); then try
        # ScraperAPI's normal pool once, in case BookMyShow lets it through.
        last_exc = None
        for params in ({"api_key": scraper_key, "country_code": "in", "url": url},
                       {"api_key": scraper_key, "url": url}):
            try:
                resp = requests.get("https://api.scraperapi.com/?" + urllib.parse.urlencode(params),
                                    timeout=90)
                resp.raise_for_status()
                if "country_code" not in params:
                    print("ScraperAPI worked WITHOUT India geotargeting")
                return resp.text
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else "?"
                body = (exc.response.text[:200] if exc.response is not None else "").strip()
                print(f"ScraperAPI {'(India IP)' if 'country_code' in params else '(any IP)'} "
                      f"refused: HTTP {code} {body}")
                last_exc = exc
        raise last_exc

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
                sec_ad = sec.get("additionalData") or {}
                out.setdefault(code, []).append({
                    "time": a.get("showTime", ""),
                    "time_code": time_code(a),
                    "date_code": str(a.get("showDateCode", "")),
                    "screen": (st.get("screenAttr") or a.get("attributes") or "").strip(),
                    "format": fmt,
                    "status": str(a.get("availStatus", "")),
                    # Needed for the direct seat-page link.
                    "session_id": str(a.get("sessionId") or st.get("sessionId")
                                      or a.get("sessionCode") or ""),
                    "event_code": str(a.get("eventCode") or st.get("eventCode")
                                      or sec_ad.get("eventCode")
                                      or (sec.get("analytics") or {}).get("eventCode") or ""),
                    "raw_keys": sorted(a.keys()),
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
        if cfg.get("only_2d") and re.search(r"3\s*d\b", label, re.I):
            continue  # 3D (incl. 4DX 3D) excluded when only_2d is on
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


def event_code_for(cfg, s):
    """BMS event code (ET...) for this show; 3D/other formats can have their own."""
    if s.get("event_code", "").startswith("ET"):
        return s["event_code"]
    if cfg.get("event_code"):
        return cfg["event_code"]
    m = re.search(r"(ET\d{6,})", " ".join(cfg.get("url_templates", [])))
    return m.group(1) if m else ""


def cinema_link(t, date):
    return (f"https://in.bookmyshow.com/cinemas/hyderabad/{t['venue_slug']}"
            f"/buytickets/{t['venue_code']}/{date}")


def seat_link(cfg, t, s):
    """Direct link to the seat page of this exact show (day, theatre, time,
    format all fixed). Falls back to the theatre page if BMS gave no session id."""
    date = s.get("date_code") or cfg["requested_date"]
    ev = event_code_for(cfg, s)
    if s.get("session_id") and ev:
        return (f"https://in.bookmyshow.com/movies/hyderabad/seat-layout/"
                f"{ev}/{t['venue_code']}/{s['session_id']}/{date}")
    return cinema_link(t, date)


def show_label(s):
    three_d = " 3D" if "3d" in s["format"].lower() and "3d" not in s["screen"].lower() else ""
    return f"{s['time']}  {s['screen']}{three_d}  - {STATUS_TEXT.get(s['status'], '?')}"


def seat_lines(t):
    """Seat rules, laid out to read at one glance."""
    best, ok = t.get("best"), t.get("ok")
    if not (best and ok):
        return [f"Check these seats: {t.get('seats', '')}"]
    return [
        "SEATS:",
        f"1st choice  -> Rows {best['rows']}  |  Seats {best['seats']}",
        f"If not free -> Rows {ok['rows']}  |  Seats {ok['seats']}",
        "Nothing free in these? DON'T BOOK.",
    ]


def theatre_message(cfg, rows, idx, new=()):
    """new = [(show, reason), ...]; reason is 'NEW SHOW' or 'SEATS BACK'."""
    t, shows, bookable = rows[idx]
    n = len(rows)
    date = cfg["requested_date"]
    new_keys = {show_key(t, s) for s, _ in new}
    lines = []
    if tickets_text(cfg):
        # Set apart with blank lines so the count is visible at a glance.
        lines += [f"BOOK {tickets_text(cfg)}", "", "", ""]
    reasons = sorted({r for _, r in new}) or ["OPEN"]
    lines += [
        f"{' + '.join(reasons)}: #{t['rank']} of {n} - {t['name']}",
        f"Movie: {cfg.get('movie', '')} (English)",
        f"Date: {pretty_date(date)}",
        "",
    ]
    if new:
        lines.append("Book these shows:")
        for s, reason in new:
            lines += [f"- {show_label(s)}  [{reason}]", f"  Book: {seat_link(cfg, t, s)}", ""]
    others = [s for s in shows if show_key(t, s) not in new_keys]
    if others:
        lines.append("Other shows here (told before):")
        for s in others:
            lines.append(f"- {show_label(s)}")
        lines.append("")
    lines += seat_lines(t) + [""]
    higher = rows[:idx]
    if higher:
        lines.append("Higher-ranked theatres:")
        for ht, hs, hb in higher:
            lines.append(f"- #{ht['rank']} {ht['name']}: {short_status(hs, hb)}")
        if any(hb for _, _, hb in higher):
            lines.append("A higher-ranked theatre is open: book that one first!")
    else:
        lines.append("This is your #1 choice.")
    lines += ["", f"Spotted: {dt.datetime.now(IST).strftime('%I:%M %p IST, %d %b')}"]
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


def send_ntfy(cfg, title, text, topic_key="ntfy_topic", priority="5", click=None):
    """Phone alert via the free ntfy app. Priority 5 = max (rings until dismissed
    if 'Keep alerting for highest priority' is on in the app). Never raises."""
    topic = (cfg.get(topic_key) or "").strip()
    if not topic:
        return False
    for attempt in range(1, 4):
        try:
            headers = {"Title": title.encode("utf-8"), "Priority": priority,
                       "Tags": "rotating_light,movie_camera"}
            if click:
                headers["Click"] = click  # tapping the alert opens this link
            r = requests.post(f"https://ntfy.sh/{topic}", data=text.encode("utf-8"), timeout=20,
                              headers=headers)
            r.raise_for_status()
            print(f"ntfy sent ({topic_key})")
            return True
        except requests.RequestException as exc:
            print(f"ntfy send failed ({topic_key}, try {attempt}/3): {type(exc).__name__}")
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
        # "Result: ..." = the call was made, rejected, missed or queued. Done: ONE call
        # per alert. (Every reply contains "Checking if line is busy", so don't match "busy".)
        if re.search(r"Result:", body) and not re.search(r"Error:", body):
            return
        if not re.search(r"Error:|flood|too many|request failed", body, re.I):
            return  # no clear failure: assume it went through
        if attempt < CALL_ATTEMPTS:
            print(f"CallMeBot failed; retrying the call in {CALL_RETRY_SECONDS // 60} min.")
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

def show_key(t, s):
    """One id per show, e.g. 'PRHN-1130-PCXHDRbyBARCO'. No spaces/commas/colons."""
    scr = re.sub(r"[^A-Za-z0-9]", "", s["screen"])[:24]
    return f"{t['venue_code']}-{s['time_code']}-{scr}"


def check_once(cfg, known=None):
    """Fetch, alert on NEW shows (and sold-out shows whose seats came back).
    `known` = {show_key: status} from the laptop heartbeat (cloud only).
    Returns the state dict, or None if BookMyShow couldn't be read."""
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
    seen = dict(state.get("shows") or {})  # show_key -> last status
    if known:
        seen.update(known)
    rows = ranked_status(cfg, venue_shows)
    now_seen = {}
    alerts = []  # (row index, [(show, reason), ...])
    for i, (t, shows, bookable) in enumerate(rows):
        print(f"#{t['rank']} {t['name']}: {short_status(shows, bookable)}")
        new = []
        for s in shows:
            k = show_key(t, s)
            print(f"   {s['time']} [{s['date_code']}] {s['screen']} | {s['format']} | "
                  f"{STATUS_TEXT.get(s['status'], '?')} | session={s['session_id'] or '?'} "
                  f"event={s['event_code'] or '?'}")
            old = seen.get(k)
            if old is None:
                new.append((s, "NEW SHOW"))  # sold out too: user wants every new show
            elif old == "0" and s["status"] in BOOKABLE:
                new.append((s, "SEATS BACK"))
            now_seen[k] = s["status"]
        if new:
            alerts.append((i, new))
    # Shows that vanished are forgotten, so they alert again if they come back.
    state["shows"] = now_seen
    state["open"] = {t["venue_code"]: bool(b) for t, _, b in rows}

    sent = []
    for i, new in alerts:
        t = rows[i][0]
        msg = theatre_message(cfg, rows, i, new)
        if send_telegram(cfg, msg):
            print(f"Telegram sent for #{t['rank']} {t['name']} ({len(new)} show(s))")
        else:
            print(f"Telegram FAILED for #{t['rank']} {t['name']}; will retry next check")
        # ntfy gets its own try either way (it's the reliable alarm).
        first = new[0][0]
        count = f" {tickets_text(cfg)}" if tickets_text(cfg) else ""
        what = " + ".join(sorted({r for _, r in new}))
        title = f"BOOK{count} NOW: {what} #{t['rank']} {t['name']}"
        link = seat_link(cfg, t, first)
        times = ", ".join(s["time"] for s, _ in new)
        ok1 = send_ntfy(cfg, title,
                        f"{cfg.get('movie', '')} {pretty_date(cfg['requested_date'])}: {times}.\n"
                        f"Tap to open the seat page.\n{link}", click=link)
        ok2 = send_ntfy(cfg, title, msg, topic_key="ntfy_topic_2", click=link)
        if not (ok1 or ok2):
            # Nothing reached anyone: forget these shows so the next check alerts again.
            for s, _ in new:
                k = show_key(t, s)
                if seen.get(k) is None:
                    now_seen.pop(k, None)
                else:
                    now_seen[k] = seen[k]
        else:
            sent.append((t, new))
    if sent:
        t, new = sent[0]
        phone_call(cfg, f"Movie alert! Number {t['rank']}, {t['call_name']}, "
                        + ("has seats again" if new[0][1] == "SEATS BACK" else "has a new show")
                        + f" on December {int(cfg['requested_date'][6:])} at {new[0][0]['time']}. "
                        + (f"Book {tickets_text(cfg).lower()}. " if tickets_text(cfg) else "")
                        + "Check Telegram now.")

    state["checked_at"] = int(time.time())
    save_json(STATE_PATH, state)
    return state


# ---------------------------------------------------------------- laptop <-> cloud

def parse_heartbeat():
    """Returns (laptop unix time, {show_key: status} the laptop has already seen)."""
    raw = (os.environ.get(HEARTBEAT_VAR) or "").strip()
    try:
        parts = raw.split()
        ts = int(parts[0])
    except (ValueError, IndexError):
        return 0, {}
    known = {}
    if len(parts) >= 2 and parts[1] != "-":
        for tok in parts[1].split(","):
            if ":" in tok:
                k, st = tok.rsplit(":", 1)
                known[k] = st
    return ts, known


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


_single_instance_lock = None
LAPTOP_DOWN_AFTER_SECONDS = int(os.environ.get("LAPTOP_DOWN_AFTER_SECONDS", 90))
LAPTOP_REMIND_EVERY_SECONDS = int(os.environ.get("LAPTOP_REMIND_EVERY_SECONDS", 50))  # runs come ~1 min apart
LAPTOP_BACK_WITHIN_SECONDS = LAPTOP_DOWN_AFTER_SECONDS


def laptop_watch(laptop_ts):
    """Cloud only, runs every minute: ntfy the SECOND phone (only) when the
    laptop missed its 1-min check (quiet 90 s), remind every 1 min while it stays quiet,
    and say when it's working again."""
    if not laptop_ts:
        return  # laptop never checked in yet; nothing to compare against
    state = load_json(STATE_PATH, default={}) or {}
    now = int(time.time())
    age = now - laptop_ts
    warned_at = int(state.get("laptop_warned_at", 0) or 0)
    if age < LAPTOP_BACK_WITHIN_SECONDS:
        if warned_at:  # it was down and has recovered
            cfg = load_config()
            if send_ntfy(cfg, "Movie bot is working again",
                         "The laptop is checking BookMyShow again. Nothing else to do.",
                         topic_key="ntfy_topic_2", priority="3"):
                state.pop("laptop_warned_at", None)
                state.pop("laptop_warn_count", None)
                save_json(STATE_PATH, state)
                print("Laptop back: all-clear sent to second phone")
        return
    if age < LAPTOP_DOWN_AFTER_SECONDS:
        return
    if warned_at and now - warned_at < LAPTOP_REMIND_EVERY_SECONDS:
        return
    cfg = load_config()
    if not (cfg.get("ntfy_topic_2") or "").strip():
        return
    n = int(state.get("laptop_warn_count", 0) or 0) + 1
    title = "Movie bot: laptop is OFF" if n == 1 else f"STILL OFF (reminder {n - 1}): movie bot laptop"
    if send_ntfy(cfg, title,
                 f"The laptop hasn't checked BookMyShow for {age // 60} min.\n"
                 "1) Check the laptop's Wi-Fi / internet is ON (most common cause).\n"
                 "2) Check the laptop is on, awake and plugged in.\n"
                 "3) If both are fine: double-click C:\\movie-alert\\start_bot.bat (once).\n"
                 "4) If NONE of these work: open Claude, go to the chat "
                 "\"Movie Alert Bot Fixes\" and type: Fix the bot\n"
                 "Reminders come every 1 min until it works; you'll get 'working again' when fixed.",
                 topic_key="ntfy_topic_2", priority="4"):
        state["laptop_warned_at"] = now
        state["laptop_warn_count"] = n
        save_json(STATE_PATH, state)
        print(f"Laptop-off alert #{n} sent to second phone")


def send_heartbeat(cfg, state):
    token, repo = cfg.get("github_token"), cfg.get("github_repo")
    if not token or not repo:
        print("Heartbeat skipped: github_token / github_repo not set")
        return
    shows = sorted(f"{k}:{v}" for k, v in (state.get("shows") or {}).items())
    value = f"{int(time.time())} {','.join(shows) or '-'}"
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
    """Print every matching show for DATE (ANY time) with its direct seat link.
    Use a date that is open now (e.g. today) to test that the links work."""
    cfg = load_config(date_override=date)
    cfg["earliest_show"] = "0000"
    html = fetch(cfg, cfg["target_urls"][0])
    st = extract_state(html)
    if st is None:
        sys.exit(f"No showtimes data in page ({len(html)} bytes).")
    rows = ranked_status(cfg, shows_by_venue(st, date))
    print(f"Ranked report for {pretty_date(date)} (English, all times):")
    for t, shows, bookable in rows:
        print(f"\n#{t['rank']} {t['name']}: {short_status(shows, bookable)}")
        for s in shows:
            print(f"   {show_label(s)}  [{s['format']}]")
            print(f"      session={s['session_id'] or '?'} event={s['event_code'] or '?'}")
            print(f"      seat page: {seat_link(cfg, t, s)}")
            print(f"      BMS fields: {', '.join(s['raw_keys'])}")


def test_links(days=7):
    """Look at today and the next days. Stop at the first day that has shows
    WITH FREE SEATS at your theatres (any time, 2D or 3D) and print their seat
    links. Sold-out shows are listed too, marked, so you can compare."""
    cfg = load_config()
    today = dt.datetime.now(IST).date()
    for n in range(days):
        date = (today + dt.timedelta(days=n)).strftime("%Y%m%d")
        cfg["requested_date"] = date
        cfg["earliest_show"] = "0000"
        url = cfg["url_templates"][0].format(date=date)
        try:
            html = fetch(cfg, url)
        except requests.RequestException as exc:
            print(f"{pretty_date(date)}: could not load page ({type(exc).__name__})")
            continue
        st = extract_state(html)
        if st is None:
            print(f"{pretty_date(date)}: no showtimes data on page")
            continue
        rows = ranked_status(cfg, shows_by_venue(st, date))
        free = sum(len(b) for _, _, b in rows)
        if not free:
            print(f"{pretty_date(date)}: no shows with free seats at your theatres - next day")
            continue
        print(f"\n{pretty_date(date)}: {free} show(s) with FREE SEATS. Click a link:\n")
        for t, shows, bookable in rows:
            if not shows:
                continue
            print(f"#{t['rank']} {t['name']}")
            for s in shows:
                tag = "FREE SEATS" if s["status"] in BOOKABLE else "sold out - skip"
                print(f"   {show_label(s)}  [{s['format']}]  ({tag})")
                if s["status"] in BOOKABLE:
                    print(f"      seat page: {seat_link(cfg, t, s)}")
                    if not s["session_id"]:
                        print("      (no session id from BMS - link is only the theatre page)")
            print()
        print("Good link = opens the seat map for that exact show (it may ask how many seats).")
        return
    print(f"\nNo show with free seats in the next {days} days at your 5 theatres.")


def test_call():
    cfg = load_config()
    if send_telegram(cfg, "Movie-Alert test message. If you got this, Telegram alerts work."):
        print("Test Telegram message sent.")
    else:
        print("Test Telegram message FAILED - check the laptop's internet. Trying the call anyway.")
    if cfg.get("ntfy_topic"):
        send_ntfy(cfg, "Movie-Alert TEST", "If your phone is ringing, the alarm works. Tap to stop.")
    if cfg.get("ntfy_topic_2"):
        send_ntfy(cfg, "Movie-Alert TEST (second phone)",
                  "If you see this, this phone will get ticket alerts and laptop-off alerts.",
                  topic_key="ntfy_topic_2")
    phone_call(cfg, "This is a test call from your movie alert bot. Calls are working.", wait=True)


def main():
    if "--report" in sys.argv:
        report(sys.argv[sys.argv.index("--report") + 1])
        return 0
    if "--test-links" in sys.argv:
        test_links()
        return 0
    if "--test-call" in sys.argv:
        test_call()
        return 0

    if os.environ.get("GITHUB_ACTIONS") == "true":
        laptop_ts, laptop_known = parse_heartbeat()
        try:
            laptop_watch(laptop_ts)  # every minute, independent of the paid check
        except Exception as exc:
            print(f"laptop watch error: {exc!r}")
        if cloud_should_skip(laptop_ts):
            return 0
        cfg = load_config()
        state = check_once(cfg, known=laptop_known)
        if state is not None:
            state["cloud_checked_at"] = int(time.time())
            save_json(STATE_PATH, state)
        return 0

    loop = "--loop" in sys.argv
    interval = int(os.environ.get("CHECK_EVERY_SECONDS", 60))
    if loop:
        # Only one copy may run: a second double-click on start_bot.bat just exits.
        import socket
        global _single_instance_lock
        _single_instance_lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            _single_instance_lock.bind(("127.0.0.1", 47291))
            _single_instance_lock.listen(1)
        except OSError:
            with open(ROOT / "local_log.txt", "a", encoding="utf-8") as fh:
                fh.write(time.strftime("--- %d %b %H:%M:%S --- ") +
                         "Bot is already running; this extra copy exited.\n")
            return 0

        log = open(ROOT / "local_log.txt", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
    while True:
        started = time.time()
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
        # 1 min from START of one check to start of the next (check time included).
        time.sleep(max(5, interval - (time.time() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
