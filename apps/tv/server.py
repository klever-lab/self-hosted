#!/usr/bin/env python3
"""Cluster TV controller: REST API, web UI host, and 24/7 alarm/timer scheduler.

Sends Roku ECP commands through grafana-pi's socket-activated proxy
(100.82.17.107:8060 -> 172.16.24.109:8060).
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import random
import re
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

PROXY_HOST = os.environ.get("TV_PROXY_HOST", "100.82.17.107")
PROXY_PORT = int(os.environ.get("TV_PROXY_PORT", "8060"))
TV_HOST_HEADER = os.environ.get("TV_HOST_HEADER", "172.16.24.109:8060")
LISTEN_HOST = os.environ.get("TV_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("TV_LISTEN_PORT", "8080"))
DATA_DIR = Path(os.environ.get("TV_DATA_DIR", "/data"))
APP_DIR = Path(os.environ.get("TV_APP_DIR", str(Path(__file__).resolve().parent)))
TZ = ZoneInfo(os.environ.get("TZ", "America/New_York"))

ALARMS_FILE = DATA_DIR / "alarms.json"
TIMERS_FILE = DATA_DIR / "timers.json"
PRESETS_FILE = DATA_DIR / "presets.json"
EVENTS_FILE = DATA_DIR / "events.json"

MAX_BODY_BYTES = 32_768
MAX_FEED_BYTES = 512_000
MAX_NAME_LEN = 80
MAX_TEXT_LEN = 200
MAX_ALARMS = 50
MAX_TIMERS = 25
MAX_PRESETS = 50

CSP_HEADER = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; "
    "style-src-attr 'unsafe-inline'; "
    "font-src https://fonts.gstatic.com; "
    "connect-src 'self'; "
    "img-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

DEFAULT_PRESETS = {
    "morning-spotify": {
        "name": "Morning Spotify",
        "slug": "morning-spotify",
        "action": "spotify",
        "target": "spotify:playlist:032dDV9gW2AntcpPfOAoaS",
        "volume": None,
    }
}

KEY_ALIASES = {
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "select": "Select", "ok": "Select", "enter": "Select",
    "back": "Back", "home": "Home",
    "play": "Play", "pause": "Play", "playpause": "Play",
    "rev": "Rev", "rewind": "Rev", "fwd": "Fwd", "forward": "Fwd",
    "replay": "InstantReplay", "info": "Info", "star": "Info",
    "search": "Search", "backspace": "Backspace",
    "mute": "VolumeMute", "volmute": "VolumeMute",
    "volup": "VolumeUp", "voldown": "VolumeDown",
    "power": "Power", "poweron": "PowerOn", "on": "PowerOn",
    "poweroff": "PowerOff", "off": "PowerOff",
    "hdmi1": "InputHDMI1", "hdmi2": "InputHDMI2", "hdmi3": "InputHDMI3",
    "tuner": "InputTuner",
}

APP_SHORTCUTS = {
    "hdmi1": "tvinput.hdmi1", "computer": "tvinput.hdmi1", "pc": "tvinput.hdmi1", "laptop": "tvinput.hdmi1",
    "youtube": "837", "yt": "837", "spotify": "22297", "jellyfin": "592369",
    "netflix": "12", "prime": "13", "disney": "291097", "apple": "551012",
    "tubi": "41468", "crave": "278425", "live": "tvinput.dtv",
}

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAY_MAP = {
    "mon": "Mon", "monday": "Mon",
    "tue": "Tue", "tues": "Tue", "tuesday": "Tue",
    "wed": "Wed", "wednesday": "Wed",
    "thu": "Thu", "thur": "Thu", "thurs": "Thu", "thursday": "Thu",
    "fri": "Fri", "friday": "Fri",
    "sat": "Sat", "saturday": "Sat",
    "sun": "Sun", "sunday": "Sun",
}

VALID_ALARM_ACTIONS = ("spotify", "youtube", "app", "on", "off")
VALID_PRESET_ACTIONS = ("spotify", "youtube", "app")

STATE_LOCK = threading.RLock()
ECP_LOCK = threading.Lock()
CACHED_APPS: list[dict] = []
CACHED_APPS_AT: float = 0.0


def now_local() -> dt.datetime:
    return dt.datetime.now(TZ)


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not PRESETS_FILE.exists():
        save_json(PRESETS_FILE, DEFAULT_PRESETS)


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Failed reading {path}: {exc}", file=sys.stderr, flush=True)
        return default


def save_json(path: Path, data) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    encoded = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp.replace(path)


def record_event(source: str, message: str, ok: bool = True) -> None:
    with STATE_LOCK:
        events = load_json(EVENTS_FILE, [])
        events.insert(0, {
            "time": now_local().isoformat(timespec="seconds"),
            "source": source,
            "message": message,
            "ok": ok,
        })
        save_json(EVENTS_FILE, events[:30])


def clean_name(raw: str, *, default: str = "") -> str:
    name = raw.strip() or default
    if not name:
        raise ValueError("Name is required")
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"Name must be at most {MAX_NAME_LEN} characters")
    if any(ord(ch) < 32 for ch in name):
        raise ValueError("Name cannot contain control characters")
    return name


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    if not slug:
        raise ValueError("Name must contain at least one letter or digit")
    return slug[:40]


def ecp_request(method: str, path: str, timeout: float = 5.0) -> bytes:
    conn = http.client.HTTPConnection(PROXY_HOST, PROXY_PORT, timeout=timeout)
    try:
        headers = {"Host": TV_HOST_HEADER}
        if method == "POST":
            headers["Content-Length"] = "0"
        conn.request(method, path, body=b"" if method == "POST" else None, headers=headers)
        resp = conn.getresponse()
        body = resp.read(MAX_FEED_BYTES)
        if resp.status >= 400:
            raise RuntimeError(f"Roku ECP {method} {path} returned HTTP {resp.status}")
        return body
    finally:
        conn.close()


def ecp_get_xml(path: str, timeout: float = 4.0) -> ET.Element:
    return ET.fromstring(ecp_request("GET", path, timeout=timeout))


def ecp_post(path: str, timeout: float = 4.0) -> None:
    ecp_request("POST", path, timeout=timeout)


def get_device_info() -> dict:
    root = ecp_get_xml("/query/device-info")
    return {child.tag: (child.text or "").strip() for child in root}


def get_active_app() -> dict:
    root = ecp_get_xml("/query/active-app")
    app = root.find("app")
    if app is None:
        return {"id": "", "name": "Home"}
    return {"id": app.attrib.get("id", ""), "name": (app.text or "").strip()}


def get_media_player() -> dict:
    root = ecp_get_xml("/query/media-player")
    pos_el = root.find("position")
    dur_el = root.find("duration")
    pos_ms = int(m.group(1)) if (pos_el is not None and pos_el.text and (m := re.search(r"(\d+)", pos_el.text))) else 0
    dur_ms = int(m.group(1)) if (dur_el is not None and dur_el.text and (m := re.search(r"(\d+)", dur_el.text))) else 0
    return {
        "state": root.attrib.get("state", "close"),
        "error": root.attrib.get("error", "false") == "true",
        "position_ms": pos_ms,
        "duration_ms": dur_ms,
    }


def get_apps(force: bool = False) -> list[dict]:
    global CACHED_APPS, CACHED_APPS_AT
    if not force and CACHED_APPS and (time.monotonic() - CACHED_APPS_AT) < 120:
        return CACHED_APPS
    root = ecp_get_xml("/query/apps")
    apps = [
        {"id": el.attrib.get("id", ""), "type": el.attrib.get("type", ""), "name": (el.text or "").strip()}
        for el in root.findall("app")
    ]
    CACHED_APPS = apps
    CACHED_APPS_AT = time.monotonic()
    return apps


def get_tv_status() -> dict:
    try:
        info = get_device_info()
        active = get_active_app()
        player = get_media_player()
        return {
            "reachable": True,
            "name": info.get("user-device-name") or info.get("friendly-device-name") or "Roku TV",
            "model": info.get("model-name", ""),
            "software": info.get("software-version", ""),
            "power_mode": info.get("power-mode", "Unknown"),
            "uptime_s": int(info.get("uptime", "0") or 0),
            "active_app": active,
            "player": player,
        }
    except (OSError, RuntimeError, ET.ParseError, ValueError) as exc:
        return {"reachable": False, "error": str(exc)}


def ensure_power_on(wait_s: float = 8.0) -> None:
    if get_device_info().get("power-mode") == "PowerOn":
        return
    ecp_post("/keypress/PowerOn")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(0.6)
        try:
            if get_device_info().get("power-mode") == "PowerOn":
                time.sleep(0.8)
                return
        except (OSError, RuntimeError, ET.ParseError):
            continue


def send_key(key: str, count: int = 1, delay: float = 0.08) -> str:
    roku_key = KEY_ALIASES.get(key.strip().lower(), key.strip())
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", roku_key) or ".." in roku_key:
        raise ValueError(f"Invalid Roku key: {key!r}")
    steps = max(1, min(int(count), 50))
    for i in range(steps):
        ecp_post(f"/keypress/{urllib.parse.quote(roku_key, safe='')}")
        if i + 1 < steps:
            time.sleep(delay)
    return roku_key


def send_text(text: str) -> None:
    if len(text) > MAX_TEXT_LEN:
        raise ValueError(f"Text must be at most {MAX_TEXT_LEN} characters")
    if any(ord(ch) < 32 for ch in text):
        raise ValueError("Text cannot contain control characters")
    for ch in text:
        ecp_post(f"/keypress/Lit_{urllib.parse.quote(ch, safe='')}")
        time.sleep(0.05)


def set_volume_normalized(level: int) -> None:
    level = parse_volume(level)
    for _ in range(35):
        ecp_post("/keypress/VolumeDown")
        time.sleep(0.04)
    time.sleep(0.15)
    for _ in range(level):
        ecp_post("/keypress/VolumeUp")
        time.sleep(0.06)


def parse_spotify_target(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if re.fullmatch(r"spotify:(playlist|album|track|artist|episode|show):[A-Za-z0-9]{10,40}", s):
        return s
    m = re.search(
        r"open\.spotify\.com/(?:intl-[^/]+/)?(?:user/[^/]+/)?(playlist|album|track|artist|episode|show)/([A-Za-z0-9]{10,40})",
        s,
    )
    if m:
        return f"spotify:{m.group(1)}:{m.group(2)}"
    if re.fullmatch(r"[A-Za-z0-9]{22}", s):
        return f"spotify:playlist:{s}"
    raise ValueError(f"Enter a valid Spotify URL or URI (got {raw!r})")


def fetch_youtube_playlist_video(playlist_id: str, shuffle: bool = True) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,64}", playlist_id):
        raise ValueError(f"Invalid YouTube playlist ID: {playlist_id!r}")
    feed_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={urllib.parse.quote(playlist_id, safe='')}"
    req = urllib.request.Request(feed_url, headers={"User-Agent": "self-hosted-tv/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        final_host = urllib.parse.urlsplit(resp.geturl()).hostname
        if final_host != "www.youtube.com":
            raise ValueError("Unexpected redirect while loading YouTube playlist feed")
        xml_data = resp.read(MAX_FEED_BYTES)
    root = ET.fromstring(xml_data)
    ns = {"yt": "http://www.youtube.com/xml/schemas/2015"}
    vids = [
        el.text.strip()
        for el in root.findall(".//yt:videoId", ns)
        if el.text and re.fullmatch(r"[A-Za-z0-9_-]{11}", el.text.strip())
    ]
    if not vids:
        raise ValueError(f"No public videos found in YouTube playlist {playlist_id}")
    return random.choice(vids) if shuffle else vids[0]


def parse_youtube_target(raw: str, shuffle: bool = True) -> str:
    s = raw.strip()
    if not s:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    parsed = urllib.parse.urlparse(s)
    qs = urllib.parse.parse_qs(parsed.query)
    if "v" in qs and qs["v"] and re.fullmatch(r"[A-Za-z0-9_-]{11}", qs["v"][0]):
        return qs["v"][0]
    if parsed.netloc in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.strip("/").split("/")[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return vid
    m = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})", parsed.path)
    if m:
        return m.group(1)
    if "list" in qs and qs["list"]:
        return fetch_youtube_playlist_video(qs["list"][0], shuffle=shuffle)
    if s.startswith(("PL", "OL", "RD", "UU")):
        return fetch_youtube_playlist_video(s, shuffle=shuffle)
    raise ValueError(f"Enter a valid YouTube video or playlist URL (got {raw!r})")


def resolve_app_id(query: str) -> tuple[str, str]:
    q = query.strip().lower()
    apps = get_apps()
    by_id = {a["id"].lower(): a for a in apps}
    if q in APP_SHORTCUTS and APP_SHORTCUTS[q].lower() in by_id:
        a = by_id[APP_SHORTCUTS[q].lower()]
        return a["id"], a["name"]
    if q in by_id:
        a = by_id[q]
        return a["id"], a["name"]
    for a in apps:
        if q == a["name"].lower():
            return a["id"], a["name"]
    for a in apps:
        if q in a["name"].lower():
            return a["id"], a["name"]
    raise ValueError(f"No installed Roku app matching {query!r}")


def execute_action(action: str, target: str = "", volume: int | None = None, verify: bool = False) -> str:
    act = action.strip().lower()
    with ECP_LOCK:
        if act == "off":
            ecp_post("/keypress/PowerOff")
            return "Sent PowerOff"
        if act == "on":
            ensure_power_on()
            if volume is not None:
                set_volume_normalized(volume)
            return "TV powered on" + (f" (volume {volume})" if volume is not None else "")
        if act == "spotify":
            ensure_power_on()
            if volume is not None:
                set_volume_normalized(volume)
            uri = parse_spotify_target(target) if target else ""
            path = f"/launch/22297?contentId={urllib.parse.quote(uri, safe='')}&mediaType=music" if uri else "/launch/22297"
            ecp_post(path)
            if verify and uri:
                for attempt in range(2):
                    for _ in range(15):
                        time.sleep(1.0)
                        try:
                            if get_media_player().get("state") == "play":
                                return f"Spotify playing {uri}"
                        except (OSError, RuntimeError, ET.ParseError):
                            continue
                    if attempt == 0:
                        ecp_post(path)
                return f"Launched Spotify ({uri}; playback state unconfirmed)"
            return f"Launched Spotify ({uri})" if uri else "Launched Spotify"
        if act == "youtube":
            ensure_power_on()
            if volume is not None:
                set_volume_normalized(volume)
            vid = parse_youtube_target(target) if target else ""
            path = f"/launch/837?contentId={urllib.parse.quote(vid, safe='')}" if vid else "/launch/837"
            ecp_post(path)
            return f"Launched YouTube ({vid})" if vid else "Launched YouTube"
        if act == "app":
            ensure_power_on()
            if volume is not None:
                set_volume_normalized(volume)
            app_id, app_name = resolve_app_id(target)
            ecp_post(f"/launch/{urllib.parse.quote(app_id, safe='.')}")
            return f"Launched {app_name} ({app_id})"
        raise ValueError(f"Unknown action: {action}")


def parse_time_hhmm(raw: str) -> tuple[int, int]:
    s = raw.strip().lower()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?:\s*(am|pm))?", s)
    if not m:
        raise ValueError("Enter a time in HH:MM or H:MMam/pm format")
    hh, mm, ampm = int(m.group(1)), int(m.group(2)), m.group(3)
    if ampm:
        if not (1 <= hh <= 12):
            raise ValueError(f"Invalid 12-hour value: {hh}")
        hh = (0 if hh == 12 else hh) if ampm == "am" else (12 if hh == 12 else hh + 12)
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Invalid time: {raw}")
    return hh, mm


def normalize_days(days_str: str) -> tuple[str, list[str]]:
    d = days_str.strip().lower()
    if d in ("daily", "everyday", "all", "*"):
        return "daily", list(WEEKDAYS)
    if d in ("weekdays", "weekday", "workdays", "mon-fri", "mon..fri"):
        return "weekdays", ["Mon", "Tue", "Wed", "Thu", "Fri"]
    if d in ("weekends", "weekend", "sat-sun", "sat,sun"):
        return "weekends", ["Sat", "Sun"]
    if d == "once":
        return "once", []
    parts = []
    for tok in re.split(r"[,\s]+", d):
        if not tok:
            continue
        if tok not in DAY_MAP:
            raise ValueError(f"Invalid day {tok!r}; use daily, weekdays, weekends, once, or Mon,Wed,Fri")
        day = DAY_MAP[tok]
        if day not in parts:
            parts.append(day)
    if not parts:
        raise ValueError("Days cannot be empty")
    return ",".join(parts), parts


def next_alarm_datetime(alarm: dict, ref: dt.datetime | None = None) -> dt.datetime | None:
    if not alarm.get("enabled", True):
        return None
    now = ref or now_local()
    hh, mm = parse_time_hhmm(alarm["time"])
    norm_days, day_list = normalize_days(alarm["days"])
    if norm_days == "once":
        cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            cand += dt.timedelta(days=1)
        return cand
    for offset in range(8):
        cand = (now + dt.timedelta(days=offset)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand > now and WEEKDAYS[cand.weekday()] in day_list:
            return cand
    return None


def parse_duration_seconds(raw: str) -> int:
    s = raw.strip().lower()
    if re.fullmatch(r"\d+", s):
        val = int(s) * 60
        if val <= 0 or val > 86_400:
            raise ValueError("Duration must be between 1s and 24h")
        return val
    total = 0
    pos = 0
    for m in re.finditer(r"(\d+)\s*([hms])", s):
        if m.start() != pos and s[pos:m.start()].strip():
            raise ValueError(f"Invalid duration: {raw}")
        val = int(m.group(1))
        unit = m.group(2)
        total += val * (3600 if unit == "h" else 60 if unit == "m" else 1)
        pos = m.end()
    if total <= 0 or total > 86_400 or s[pos:].strip():
        raise ValueError("Enter a duration between 1s and 24h (e.g. 30m, 1h15m, 45s)")
    return total


def parse_volume(raw) -> int:
    if isinstance(raw, bool):
        raise ValueError("Volume must be an integer between 0 and 50")
    v = int(raw)
    if not (0 <= v <= 50):
        raise ValueError("Volume must be between 0 and 50")
    return v


def parse_optional_volume(raw) -> int | None:
    if raw is None or raw == "":
        return None
    return parse_volume(raw)


def list_alarms() -> list[dict]:
    with STATE_LOCK:
        alarms = load_json(ALARMS_FILE, {})
        now = now_local()
        out = []
        for slug in sorted(alarms):
            a = dict(alarms[slug])
            nxt = next_alarm_datetime(a, now)
            a["next_trigger"] = nxt.strftime("%a %Y-%m-%d %H:%M %Z") if nxt else ""
            a["next_in_s"] = int((nxt - now).total_seconds()) if nxt else None
            out.append(a)
        return out


def list_timers() -> list[dict]:
    with STATE_LOCK:
        timers = load_json(TIMERS_FILE, {})
        now = now_local()
        out = []
        for slug in sorted(timers):
            t = dict(timers[slug])
            fire_dt = dt.datetime.fromisoformat(t["fire_at"])
            t["remaining_s"] = max(0, int((fire_dt - now).total_seconds()))
            out.append(t)
        return out


def list_presets() -> list[dict]:
    with STATE_LOCK:
        presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
        return [presets[k] for k in sorted(presets)]


def run_background(source: str, action: str, target: str, volume: int | None, verify: bool = True) -> None:
    def _worker():
        try:
            msg = execute_action(action, target, volume=volume, verify=verify)
            record_event(source, msg, ok=True)
        except Exception as exc:
            record_event(source, f"Failed: {exc}", ok=False)
    threading.Thread(target=_worker, daemon=True).start()


def scheduler_loop() -> None:
    while True:
        try:
            now = now_local()
            minute_key = now.strftime("%Y-%m-%d %H:%M")
            weekday_name = WEEKDAYS[now.weekday()]
            hhmm = now.strftime("%H:%M")

            due_alarms: list[dict] = []
            due_timers: list[dict] = []

            with STATE_LOCK:
                alarms = load_json(ALARMS_FILE, {})
                alarms_changed = False
                for a in alarms.values():
                    if not a.get("enabled", True) or a.get("last_fired_minute") == minute_key or a.get("time") != hhmm:
                        continue
                    norm_days, day_list = normalize_days(a["days"])
                    if norm_days == "once" or weekday_name in day_list:
                        a["last_fired_minute"] = minute_key
                        if norm_days == "once":
                            a["enabled"] = False
                        alarms_changed = True
                        due_alarms.append(dict(a))
                if alarms_changed:
                    save_json(ALARMS_FILE, alarms)

                timers = load_json(TIMERS_FILE, {})
                timers_changed = False
                for slug in list(timers):
                    fire_dt = dt.datetime.fromisoformat(timers[slug]["fire_at"])
                    if now >= fire_dt:
                        due_timers.append(timers.pop(slug))
                        timers_changed = True
                if timers_changed:
                    save_json(TIMERS_FILE, timers)

            for a in due_alarms:
                run_background(f"alarm:{a['name']}", a["action"], a.get("target", ""), a.get("volume"), verify=True)
            for t in due_timers:
                run_background(f"timer:{t['name']}", t["action"], t.get("target", ""), t.get("volume"), verify=True)
        except Exception as exc:
            print(f"Scheduler error: {exc}", file=sys.stderr, flush=True)
        time.sleep(1.0)


def check_csrf_headers(headers) -> None:
    sec_fetch = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch == "cross-site":
        raise PermissionError("Cross-site requests are not permitted")
    origin = (headers.get("Origin") or "").strip()
    host = (headers.get("Host") or "").strip().lower()
    if origin and host:
        origin_host = (urllib.parse.urlsplit(origin).netloc or "").lower()
        if origin_host != host:
            raise PermissionError("Origin header does not match Host")
    ctype = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
    length = int(headers.get("Content-Length", "0") or 0)
    if length > 0 and ctype != "application/json":
        raise PermissionError("Content-Type must be application/json")


class TVHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send_bytes(self, status: int, content_type: str, body: bytes, *, head_only: bool = False) -> None:
        if status >= 400:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _send_json(self, status: int, payload, *, head_only: bool = False) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"), head_only=head_only)

    def _read_json(self) -> dict:
        check_csrf_headers(self.headers)
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("Request body too large")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _serve_get(self, *, head_only: bool = False) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/favicon.ico":
                self._send_bytes(HTTPStatus.NO_CONTENT, "image/x-icon", b"", head_only=True)
                return
            if path in STATIC_FILES:
                filename, ctype = STATIC_FILES[path]
                self._send_bytes(HTTPStatus.OK, ctype, (APP_DIR / filename).read_bytes(), head_only=head_only)
                return
            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "time": now_local().isoformat(timespec="seconds")}, head_only=head_only)
                return
            if path == "/api/state":
                fast = qs.get("fast", ["0"])[0] == "1"
                tv = get_tv_status()
                apps = CACHED_APPS
                if tv.get("reachable"):
                    try:
                        apps = get_apps(force=not fast)
                    except (OSError, RuntimeError, ET.ParseError):
                        apps = CACHED_APPS
                with STATE_LOCK:
                    events = load_json(EVENTS_FILE, [])[:15]
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "time": now_local().strftime("%Y-%m-%d %H:%M:%S %Z"),
                    "iso_time": now_local().isoformat(timespec="seconds"),
                    "tv": tv,
                    "apps": apps,
                    "alarms": list_alarms(),
                    "timers": list_timers(),
                    "presets": list_presets(),
                    "events": events,
                }, head_only=head_only)
                return
            if path == "/api/apps":
                self._send_json(HTTPStatus.OK, {"ok": True, "apps": get_apps(force=True)}, head_only=head_only)
                return
            if path == "/api/alarms":
                self._send_json(HTTPStatus.OK, {"ok": True, "alarms": list_alarms()}, head_only=head_only)
                return
            if path == "/api/timers":
                self._send_json(HTTPStatus.OK, {"ok": True, "timers": list_timers()}, head_only=head_only)
                return
            if path == "/api/presets":
                self._send_json(HTTPStatus.OK, {"ok": True, "presets": list_presets()}, head_only=head_only)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"}, head_only=head_only)
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}, head_only=head_only)

    def do_GET(self) -> None:
        self._serve_get(head_only=False)

    def do_HEAD(self) -> None:
        self._serve_get(head_only=True)

    def _post_power(self, body: dict) -> dict:
        act = str(body.get("action", "")).strip().lower()
        if act not in ("on", "off"):
            raise ValueError("action must be 'on' or 'off'")
        msg = execute_action(act)
        record_event("remote", msg)
        return {"ok": True, "message": msg}

    def _post_key(self, body: dict) -> dict:
        key = str(body.get("key", ""))
        count = int(body.get("count", 1))
        with ECP_LOCK:
            sent = send_key(key, count=count)
        return {"ok": True, "key": sent, "count": count, "message": f"Sent {sent}" + (f" x{count}" if count > 1 else "")}

    def _post_type(self, body: dict) -> dict:
        text = str(body.get("text", ""))
        if not text:
            raise ValueError("Enter text to send to the TV")
        with ECP_LOCK:
            send_text(text)
        return {"ok": True, "message": f"Typed: {text}"}

    def _post_volume(self, body: dict) -> dict:
        mode = str(body.get("mode", "")).strip().lower()
        val = body.get("value")
        with ECP_LOCK:
            if mode == "mute":
                send_key("VolumeMute")
                return {"ok": True, "message": "Toggled mute"}
            if mode in ("up", "down"):
                steps = max(1, min(int(val) if val is not None else 1, 50))
                send_key("VolumeUp" if mode == "up" else "VolumeDown", count=steps)
                return {"ok": True, "message": f"Volume {mode} x{steps}"}
            if mode == "set":
                if val is None or val == "":
                    raise ValueError("Volume level is required")
                lvl = parse_volume(val)
                set_volume_normalized(lvl)
                return {"ok": True, "message": f"Volume set to {lvl}"}
        raise ValueError("mode must be up, down, mute, or set")

    def _post_media(self, action: str, body: dict) -> dict:
        target = str(body.get("target", "")).strip()
        if action == "app" and not target:
            raise ValueError("Select an app or input to launch")
        msg = execute_action(action, target, volume=parse_optional_volume(body.get("volume")), verify=bool(body.get("verify")))
        record_event(action, msg)
        return {"ok": True, "message": msg}

    def _post_alarm(self, body: dict) -> dict:
        name = clean_name(str(body.get("name", "")))
        slug = slugify(name)
        hh, mm = parse_time_hhmm(str(body.get("time", "")))
        norm_time = f"{hh:02d}:{mm:02d}"
        norm_days, _ = normalize_days(str(body.get("days", "daily")))
        action = str(body.get("action", "")).strip().lower()
        if action not in VALID_ALARM_ACTIONS:
            raise ValueError("Select a valid alarm action")
        target = str(body.get("target", "")).strip()
        if action == "spotify" and target:
            target = parse_spotify_target(target)
        volume = parse_optional_volume(body.get("volume"))
        alarm = {
            "name": name,
            "slug": slug,
            "time": norm_time,
            "days": norm_days,
            "action": action,
            "target": target,
            "volume": volume,
            "enabled": bool(body.get("enabled", True)),
            "last_fired_minute": "",
            "created_at": now_local().isoformat(timespec="seconds"),
        }
        with STATE_LOCK:
            alarms = load_json(ALARMS_FILE, {})
            if slug not in alarms and len(alarms) >= MAX_ALARMS:
                raise ValueError(f"Maximum of {MAX_ALARMS} alarms reached")
            alarms[slug] = alarm
            save_json(ALARMS_FILE, alarms)
        nxt = next_alarm_datetime(alarm)
        alarm["next_trigger"] = nxt.strftime("%a %Y-%m-%d %H:%M %Z") if nxt else ""
        record_event("alarm", f"Saved '{name}' ({norm_days} @ {norm_time})")
        return {"ok": True, "alarm": alarm, "message": f"Saved alarm '{name}' ({norm_days} @ {norm_time})"}

    def _post_timer(self, body: dict) -> dict:
        name = clean_name(str(body.get("name", "")), default="timer")
        slug = slugify(name)
        secs = parse_duration_seconds(str(body.get("duration", "")))
        action = str(body.get("action", "off")).strip().lower()
        if action not in VALID_ALARM_ACTIONS:
            raise ValueError("Select a valid timer action")
        target = str(body.get("target", "")).strip()
        if action == "spotify" and target:
            target = parse_spotify_target(target)
        volume = parse_optional_volume(body.get("volume"))
        fire_dt = now_local() + dt.timedelta(seconds=secs)
        timer = {
            "name": name,
            "slug": slug,
            "fire_at": fire_dt.isoformat(timespec="seconds"),
            "action": action,
            "target": target,
            "volume": volume,
            "created_at": now_local().isoformat(timespec="seconds"),
        }
        with STATE_LOCK:
            timers = load_json(TIMERS_FILE, {})
            if slug not in timers and len(timers) >= MAX_TIMERS:
                raise ValueError(f"Maximum of {MAX_TIMERS} timers reached")
            timers[slug] = timer
            save_json(TIMERS_FILE, timers)
        record_event("timer", f"Set '{name}' -> {action} at {fire_dt.strftime('%H:%M:%S')}")
        return {"ok": True, "timer": timer, "message": f"Timer '{name}' set for {fire_dt.strftime('%H:%M:%S')} ({action})"}

    def _post_preset(self, body: dict) -> dict:
        name = clean_name(str(body.get("name", "")))
        slug = slugify(name)
        action = str(body.get("action", "")).strip().lower()
        if action not in VALID_PRESET_ACTIONS:
            raise ValueError("Preset type must be spotify, youtube, or app")
        target = str(body.get("target", "")).strip()
        if not target:
            raise ValueError("Enter a URL, URI, or app ID")
        if action == "spotify":
            target = parse_spotify_target(target)
        preset = {
            "name": name,
            "slug": slug,
            "action": action,
            "target": target,
            "volume": parse_optional_volume(body.get("volume")),
        }
        with STATE_LOCK:
            presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
            if slug not in presets and len(presets) >= MAX_PRESETS:
                raise ValueError(f"Maximum of {MAX_PRESETS} presets reached")
            presets[slug] = preset
            save_json(PRESETS_FILE, presets)
        return {"ok": True, "preset": preset, "message": f"Saved preset '{name}'"}

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            body = self._read_json()
            handlers = {
                "/api/power": self._post_power,
                "/api/key": self._post_key,
                "/api/type": self._post_type,
                "/api/volume": self._post_volume,
                "/api/app": lambda b: self._post_media("app", b),
                "/api/spotify": lambda b: self._post_media("spotify", b),
                "/api/youtube": lambda b: self._post_media("youtube", b),
                "/api/alarms": self._post_alarm,
                "/api/timers": self._post_timer,
                "/api/presets": self._post_preset,
            }
            if path in handlers:
                self._send_json(HTTPStatus.OK, handlers[path](body))
                return

            if m_test := re.fullmatch(r"/api/alarms/([^/]+)/test", path):
                slug = slugify(urllib.parse.unquote(m_test.group(1)))
                with STATE_LOCK:
                    a = load_json(ALARMS_FILE, {}).get(slug)
                if not a:
                    raise ValueError(f"Alarm not found: {slug}")
                msg = execute_action(a["action"], a.get("target", ""), volume=a.get("volume"), verify=True)
                record_event(f"test:{a['name']}", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if m_prun := re.fullmatch(r"/api/presets/([^/]+)/run", path):
                slug = slugify(urllib.parse.unquote(m_prun.group(1)))
                with STATE_LOCK:
                    p = load_json(PRESETS_FILE, DEFAULT_PRESETS).get(slug)
                if not p:
                    raise ValueError(f"Preset not found: {slug}")
                msg = execute_action(p["action"], p["target"], volume=p.get("volume"), verify=False)
                record_event(f"preset:{p['name']}", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_PATCH(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            body = self._read_json()
            m_al = re.fullmatch(r"/api/alarms/([^/]+)", path)
            if not m_al:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                return
            old_slug = slugify(urllib.parse.unquote(m_al.group(1)))
            with STATE_LOCK:
                alarms = load_json(ALARMS_FILE, {})
                if old_slug not in alarms:
                    raise ValueError(f"Alarm not found: {old_slug}")
                a = alarms[old_slug]
                if "enabled" in body:
                    a["enabled"] = bool(body["enabled"])
                if "time" in body:
                    hh, mm = parse_time_hhmm(str(body["time"]))
                    a["time"] = f"{hh:02d}:{mm:02d}"
                    a["last_fired_minute"] = ""
                if "days" in body:
                    a["days"], _ = normalize_days(str(body["days"]))
                if "action" in body:
                    act = str(body["action"]).strip().lower()
                    if act not in VALID_ALARM_ACTIONS:
                        raise ValueError("Invalid action")
                    a["action"] = act
                if "target" in body:
                    tgt = str(body["target"]).strip()
                    if a["action"] == "spotify" and tgt:
                        tgt = parse_spotify_target(tgt)
                    a["target"] = tgt
                if "volume" in body:
                    a["volume"] = parse_optional_volume(body["volume"])
                if "name" in body and str(body["name"]).strip():
                    new_name = clean_name(str(body["name"]))
                    new_slug = slugify(new_name)
                    if new_slug != old_slug:
                        if new_slug in alarms:
                            raise ValueError(f"Alarm already exists: {new_name}")
                        alarms.pop(old_slug)
                        a["slug"] = new_slug
                        alarms[new_slug] = a
                    a["name"] = new_name
                save_json(ALARMS_FILE, alarms)
            self._send_json(HTTPStatus.OK, {"ok": True, "alarm": a, "message": f"Updated alarm '{a['name']}'"})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_DELETE(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            check_csrf_headers(self.headers)
            collections = (
                (r"/api/alarms/([^/]+)", ALARMS_FILE, {}, "Alarm", "Removed alarm"),
                (r"/api/timers/([^/]+)", TIMERS_FILE, {}, "Timer", "Cancelled timer"),
                (r"/api/presets/([^/]+)", PRESETS_FILE, DEFAULT_PRESETS, "Preset", "Removed preset"),
            )
            for pattern, store, default, label, verb in collections:
                if match := re.fullmatch(pattern, path):
                    slug = slugify(urllib.parse.unquote(match.group(1)))
                    with STATE_LOCK:
                        items = load_json(store, default)
                        if slug not in items:
                            raise ValueError(f"{label} not found: {slug}")
                        name = items.pop(slug)["name"]
                        save_json(store, items)
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"{verb} '{name}'"})
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})


def main() -> None:
    ensure_data_dir()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), TVHandler)
    def handle_term(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, handle_term)
    signal.signal(signal.SIGINT, handle_term)
    print(f"TV server listening on {LISTEN_HOST}:{LISTEN_PORT} -> proxy {PROXY_HOST}:{PROXY_PORT}", flush=True)
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
