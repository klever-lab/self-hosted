#!/usr/bin/env python3
"""Cluster TV controller: REST API, web UI host, and 24/7 alarm/timer scheduler.

Sends Roku ECP commands through grafana-pi's socket-activated proxy (100.82.17.107:8060 -> 172.16.24.109:8060).
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import random
import re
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
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def record_event(source: str, message: str, ok: bool = True) -> None:
    with STATE_LOCK:
        events = load_json(EVENTS_FILE, [])
        events.insert(0, {
            "time": now_local().strftime("%Y-%m-%d %H:%M:%S %Z"),
            "source": source,
            "message": message,
            "ok": ok,
        })
        save_json(EVENTS_FILE, events[:30])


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
        body = resp.read()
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
    except Exception as e:
        return {"reachable": False, "error": str(e)}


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
        except Exception:
            pass


def send_key(key: str, count: int = 1, delay: float = 0.08) -> str:
    roku_key = KEY_ALIASES.get(key.strip().lower(), key.strip())
    if not roku_key:
        raise ValueError("Empty key")
    count = max(1, min(int(count), 50))
    for i in range(count):
        ecp_post(f"/keypress/{urllib.parse.quote(roku_key, safe='')}")
        if i + 1 < count:
            time.sleep(delay)
    return roku_key


def send_text(text: str) -> None:
    for ch in text:
        ecp_post(f"/keypress/Lit_{urllib.parse.quote(ch, safe='')}")
        time.sleep(0.05)


def set_volume_normalized(level: int) -> None:
    level = max(0, min(int(level), 50))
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
    if s.startswith("spotify:"):
        return s
    m = re.search(
        r"open\.spotify\.com/(?:intl-[^/]+/)?(?:user/[^/]+/)?(playlist|album|track|artist|episode|show)/([A-Za-z0-9]+)",
        s,
    )
    if m:
        return f"spotify:{m.group(1)}:{m.group(2)}"
    if re.fullmatch(r"[A-Za-z0-9]{22}", s):
        return f"spotify:playlist:{s}"
    raise ValueError(f"Could not parse Spotify URL/URI: {raw}")


def fetch_youtube_playlist_video(playlist_id: str, shuffle: bool = True) -> str:
    feed_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={urllib.parse.quote(playlist_id)}"
    req = urllib.request.Request(feed_url, headers={"User-Agent": "self-hosted-tv/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        xml_data = resp.read()
    root = ET.fromstring(xml_data)
    ns = {"yt": "http://www.youtube.com/xml/schemas/2015"}
    vids = [el.text.strip() for el in root.findall(".//yt:videoId", ns) if el.text and el.text.strip()]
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
    if "v" in qs and qs["v"]:
        return qs["v"][0]
    if parsed.netloc in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.strip("/").split("/")[0]
        if vid:
            return vid
    m = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})", parsed.path)
    if m:
        return m.group(1)
    if "list" in qs and qs["list"]:
        return fetch_youtube_playlist_video(qs["list"][0], shuffle=shuffle)
    if s.startswith(("PL", "OL", "RD", "UU")):
        return fetch_youtube_playlist_video(s, shuffle=shuffle)
    raise ValueError(f"Could not parse YouTube URL/ID: {raw}")


def resolve_app_id(query: str) -> tuple[str, str]:
    q = query.strip().lower()
    shortcuts = {
        "hdmi1": "tvinput.hdmi1", "computer": "tvinput.hdmi1", "pc": "tvinput.hdmi1", "laptop": "tvinput.hdmi1",
        "youtube": "837", "yt": "837", "spotify": "22297", "jellyfin": "592369",
        "netflix": "12", "prime": "13", "disney": "291097", "apple": "551012",
        "tubi": "41468", "crave": "278425", "live": "tvinput.dtv",
    }
    apps = get_apps()
    by_id = {a["id"].lower(): a for a in apps}
    if q in shortcuts and shortcuts[q].lower() in by_id:
        a = by_id[shortcuts[q].lower()]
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
            return "TV powered on" + (f" (vol={volume})" if volume is not None else "")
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
                        except Exception:
                            pass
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
        raise ValueError(f"Invalid time {raw!r}; use HH:MM (24h) or H:MMam/pm")
    hh, mm, ampm = int(m.group(1)), int(m.group(2)), m.group(3)
    if ampm:
        if not (1 <= hh <= 12):
            raise ValueError(f"Invalid 12h hour: {hh}")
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
        if cand <= now:
            continue
        if WEEKDAYS[cand.weekday()] in day_list:
            return cand
    return None


def parse_duration_seconds(raw: str) -> int:
    s = raw.strip().lower()
    if re.fullmatch(r"\d+", s):
        return int(s) * 60
    total = 0
    pos = 0
    for m in re.finditer(r"(\d+)\s*([hms])", s):
        if m.start() != pos and s[pos:m.start()].strip():
            raise ValueError(f"Invalid duration: {raw}")
        val = int(m.group(1))
        unit = m.group(2)
        total += val * (3600 if unit == "h" else 60 if unit == "m" else 1)
        pos = m.end()
    if total <= 0 or s[pos:].strip():
        raise ValueError(f"Invalid duration {raw!r}; examples: 30m, 1h15m, 45s")
    return total


def parse_optional_volume(raw) -> int | None:
    if raw is None or raw == "":
        return None
    v = int(raw)
    if not (0 <= v <= 50):
        raise ValueError("Volume must be between 0 and 50")
    return v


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
                for slug, a in alarms.items():
                    if not a.get("enabled", True):
                        continue
                    if a.get("last_fired_minute") == minute_key:
                        continue
                    if a.get("time") != hhmm:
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
                    t = timers[slug]
                    fire_dt = dt.datetime.fromisoformat(t["fire_at"])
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
            print(f"Scheduler error: {exc}", file=os.sys.stderr, flush=True)
        time.sleep(1.0)


class TVHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return  # quiet access log except errors

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > 65536:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/" or path == "/index.html":
                html = (APP_DIR / "index.html").read_bytes()
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html)
                return
            if path == "/api/health":
                self._send_json(HTTPStatus.OK, {"ok": True, "time": now_local().isoformat(timespec="seconds")})
                return
            if path == "/api/state":
                fast = qs.get("fast", ["0"])[0] == "1"
                tv = get_tv_status()
                apps = []
                if tv.get("reachable"):
                    try:
                        apps = get_apps(force=not fast)
                    except Exception:
                        apps = CACHED_APPS
                with STATE_LOCK:
                    events = load_json(EVENTS_FILE, [])[:15]
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "time": now_local().strftime("%Y-%m-%d %H:%M:%S %Z"),
                    "tv": tv,
                    "apps": apps,
                    "alarms": list_alarms(),
                    "timers": list_timers(),
                    "presets": list_presets(),
                    "events": events,
                })
                return
            if path == "/api/apps":
                self._send_json(HTTPStatus.OK, {"ok": True, "apps": get_apps(force=True)})
                return
            if path == "/api/alarms":
                self._send_json(HTTPStatus.OK, {"ok": True, "alarms": list_alarms()})
                return
            if path == "/api/timers":
                self._send_json(HTTPStatus.OK, {"ok": True, "timers": list_timers()})
                return
            if path == "/api/presets":
                self._send_json(HTTPStatus.OK, {"ok": True, "presets": list_presets()})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_POST(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            body = self._read_json()

            if path == "/api/power":
                act = str(body.get("action", "")).strip().lower()
                if act not in ("on", "off"):
                    raise ValueError("action must be 'on' or 'off'")
                msg = execute_action(act)
                record_event("api", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if path == "/api/key":
                key = str(body.get("key", ""))
                count = int(body.get("count", 1))
                with ECP_LOCK:
                    sent = send_key(key, count=count)
                self._send_json(HTTPStatus.OK, {"ok": True, "key": sent, "count": count, "message": f"Sent {sent}" + (f" x{count}" if count > 1 else "")})
                return

            if path == "/api/type":
                text = str(body.get("text", ""))
                if not text:
                    raise ValueError("text is required")
                with ECP_LOCK:
                    send_text(text)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Typed: {text}"})
                return

            if path == "/api/volume":
                mode = str(body.get("mode", "")).strip().lower()
                val = body.get("value")
                with ECP_LOCK:
                    if mode == "mute":
                        send_key("VolumeMute")
                        msg = "Toggled mute"
                    elif mode == "up":
                        n = int(val) if val is not None else 1
                        send_key("VolumeUp", count=n)
                        msg = f"Volume up x{n}"
                    elif mode == "down":
                        n = int(val) if val is not None else 1
                        send_key("VolumeDown", count=n)
                        msg = f"Volume down x{n}"
                    elif mode == "set":
                        if val is None:
                            raise ValueError("value required for mode=set")
                        lvl = parse_optional_volume(val)
                        assert lvl is not None
                        set_volume_normalized(lvl)
                        msg = f"Volume normalized to {lvl}"
                    else:
                        raise ValueError("mode must be up, down, mute, or set")
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if path == "/api/app":
                target = str(body.get("target", "")).strip()
                if not target:
                    raise ValueError("target app is required")
                msg = execute_action("app", target, volume=parse_optional_volume(body.get("volume")))
                record_event("api", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if path == "/api/spotify":
                target = str(body.get("target", "")).strip()
                msg = execute_action("spotify", target, volume=parse_optional_volume(body.get("volume")), verify=bool(body.get("verify")))
                record_event("api", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if path == "/api/youtube":
                target = str(body.get("target", "")).strip()
                msg = execute_action("youtube", target, volume=parse_optional_volume(body.get("volume")))
                record_event("api", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if path == "/api/alarms":
                name = str(body.get("name", "")).strip()
                slug = slugify(name)
                hh, mm = parse_time_hhmm(str(body.get("time", "")))
                norm_time = f"{hh:02d}:{mm:02d}"
                norm_days, _ = normalize_days(str(body.get("days", "daily")))
                action = str(body.get("action", "")).strip().lower()
                if action not in ("spotify", "youtube", "app", "on", "off"):
                    raise ValueError("action must be spotify, youtube, app, on, or off")
                target = str(body.get("target", "")).strip()
                if action == "spotify" and target:
                    target = parse_spotify_target(target)
                volume = parse_optional_volume(body.get("volume"))
                enabled = bool(body.get("enabled", True))
                alarm = {
                    "name": name,
                    "slug": slug,
                    "time": norm_time,
                    "days": norm_days,
                    "action": action,
                    "target": target,
                    "volume": volume,
                    "enabled": enabled,
                    "last_fired_minute": "",
                    "created_at": now_local().isoformat(timespec="seconds"),
                }
                with STATE_LOCK:
                    alarms = load_json(ALARMS_FILE, {})
                    alarms[slug] = alarm
                    save_json(ALARMS_FILE, alarms)
                nxt = next_alarm_datetime(alarm)
                alarm["next_trigger"] = nxt.strftime("%a %Y-%m-%d %H:%M %Z") if nxt else ""
                record_event("alarm", f"Saved '{name}' ({norm_days} @ {norm_time})")
                self._send_json(HTTPStatus.OK, {"ok": True, "alarm": alarm, "message": f"Saved alarm '{name}' ({norm_days} @ {norm_time})"})
                return

            m_test = re.fullmatch(r"/api/alarms/([^/]+)/test", path)
            if m_test:
                slug = slugify(urllib.parse.unquote(m_test.group(1)))
                with STATE_LOCK:
                    a = load_json(ALARMS_FILE, {}).get(slug)
                if not a:
                    raise ValueError(f"Alarm not found: {slug}")
                msg = execute_action(a["action"], a.get("target", ""), volume=a.get("volume"), verify=True)
                record_event(f"test:{a['name']}", msg)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})
                return

            if path == "/api/timers":
                name = str(body.get("name", "timer")).strip() or "timer"
                slug = slugify(name)
                secs = parse_duration_seconds(str(body.get("duration", "")))
                action = str(body.get("action", "off")).strip().lower()
                if action not in ("off", "on", "spotify", "youtube", "app"):
                    raise ValueError("action must be off, on, spotify, youtube, or app")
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
                    timers[slug] = timer
                    save_json(TIMERS_FILE, timers)
                record_event("timer", f"Set '{name}' -> {action} at {fire_dt.strftime('%H:%M:%S')}")
                self._send_json(HTTPStatus.OK, {"ok": True, "timer": timer, "message": f"Timer '{name}' set for {fire_dt.strftime('%H:%M:%S')} ({action})"})
                return

            if path == "/api/presets":
                name = str(body.get("name", "")).strip()
                slug = slugify(name)
                action = str(body.get("action", "")).strip().lower()
                if action not in ("spotify", "youtube", "app"):
                    raise ValueError("preset action must be spotify, youtube, or app")
                target = str(body.get("target", "")).strip()
                if not target:
                    raise ValueError("target is required")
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
                    presets[slug] = preset
                    save_json(PRESETS_FILE, presets)
                self._send_json(HTTPStatus.OK, {"ok": True, "preset": preset, "message": f"Saved preset '{name}'"})
                return

            m_prun = re.fullmatch(r"/api/presets/([^/]+)/run", path)
            if m_prun:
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
                    if act not in ("spotify", "youtube", "app", "on", "off"):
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
                    new_name = str(body["name"]).strip()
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
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_DELETE(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            m_al = re.fullmatch(r"/api/alarms/([^/]+)", path)
            if m_al:
                slug = slugify(urllib.parse.unquote(m_al.group(1)))
                with STATE_LOCK:
                    alarms = load_json(ALARMS_FILE, {})
                    if slug not in alarms:
                        raise ValueError(f"Alarm not found: {slug}")
                    name = alarms.pop(slug)["name"]
                    save_json(ALARMS_FILE, alarms)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Removed alarm '{name}'"})
                return

            m_tm = re.fullmatch(r"/api/timers/([^/]+)", path)
            if m_tm:
                slug = slugify(urllib.parse.unquote(m_tm.group(1)))
                with STATE_LOCK:
                    timers = load_json(TIMERS_FILE, {})
                    if slug not in timers:
                        raise ValueError(f"Timer not found: {slug}")
                    name = timers.pop(slug)["name"]
                    save_json(TIMERS_FILE, timers)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Cancelled timer '{name}'"})
                return

            m_pr = re.fullmatch(r"/api/presets/([^/]+)", path)
            if m_pr:
                slug = slugify(urllib.parse.unquote(m_pr.group(1)))
                with STATE_LOCK:
                    presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
                    if slug not in presets:
                        raise ValueError(f"Preset not found: {slug}")
                    name = presets.pop(slug)["name"]
                    save_json(PRESETS_FILE, presets)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Removed preset '{name}'"})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})


def main() -> None:
    ensure_data_dir()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), TVHandler)
    print(f"TV server listening on {LISTEN_HOST}:{LISTEN_PORT} -> proxy {PROXY_HOST}:{PROXY_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
