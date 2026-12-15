#!/usr/bin/env python3
"""Cluster TV controller: REST API, web UI host, and 24/7 alarm/timer scheduler.

Sends Roku ECP commands through grafana-pi's socket-activated proxy
(100.82.17.107:8060 -> 172.16.24.109:8060).
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html as html_lib
import http.client
import json
import math
import os
import random
import re
import secrets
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
META_CACHE_FILE = DATA_DIR / "meta_cache.json"
SPOTIFY_FILE = DATA_DIR / "spotify.json"

SPOTIFY_SCOPES = (
    "user-read-playback-state",
    "user-modify-playback-state",
    "playlist-read-private",
    "playlist-read-collaborative",
)
SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_PKCE_TTL_S = 600
SPOTIFY_DEVICE_POLL_ATTEMPTS = 8
SPOTIFY_DEVICE_POLL_INTERVAL_S = 1.5
SPOTIFY_CMD_RETRY_ATTEMPTS = 3
SPOTIFY_CMD_RETRY_DELAY_S = 0.8
SENSITIVE_DETAIL_KEYS = frozenset({
    "access_token",
    "refresh_token",
    "code_verifier",
    "code_challenge",
    "code",
    "client_secret",
    "authorization",
})

MAX_BODY_BYTES = 32_768
MAX_FEED_BYTES = 512_000
MAX_PAGE_META_BYTES = 512_000
MAX_NAME_LEN = 80
MAX_TEXT_LEN = 200
MAX_ALARMS = 50
MAX_TIMERS = 25
MAX_PRESETS = 50
MAX_SOURCES_PER_ALARM = 12
MAX_EVENTS = 250
VALID_LOG_CATEGORIES = ("remote", "media", "preset", "alarm", "timer", "ecp", "system")

CSP_HEADER = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; "
    "style-src-attr 'unsafe-inline'; "
    "font-src https://fonts.gstatic.com; "
    "connect-src 'self'; "
    "img-src 'self' https://*.scdn.co https://*.spotifycdn.com https://*.ytimg.com https://static.tvmaze.com https://m.media-amazon.com https://*.roku.com; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

ALLOWED_THUMB_SUFFIXES = (".scdn.co", ".spotifycdn.com", ".ytimg.com", "static.tvmaze.com", "m.media-amazon.com", ".roku.com")

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml; charset=utf-8"),
    "/favicon.ico": ("favicon.svg", "image/svg+xml; charset=utf-8"),
}

DEFAULT_PRESETS = {
    "morning-spotify": {
        "name": "Morning Spotify",
        "slug": "morning-spotify",
        "action": "spotify",
        "target": "spotify:playlist:032dDV9gW2AntcpPfOAoaS",
        "shuffle": False,
        "favorite": True,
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
    "tubi": "41468", "crave": "278425", "roku": "151908", "rokuchannel": "151908", "live": "tvinput.dtv",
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

VALID_ALARM_ACTIONS = ("spotify", "youtube", "show", "app", "on", "off")
VALID_PRESET_ACTIONS = ("spotify", "youtube", "show", "app")
VALID_SOURCE_MODES = ("shuffle", "sequence")
VALID_SHOW_MEDIA_TYPES = ("series", "movie", "episode", "live")
ROKU_SHOW_HOSTS = ("therokuchannel.roku.com", "app.roku.com", "www.roku.com", "roku.com")


def _is_roku_show_host(host: str) -> bool:
    h = (host or "").lower()
    return h in ROKU_SHOW_HOSTS or h.endswith(".therokuchannel.roku.com")

SHOW_PROVIDERS = {
    "jellyfin": ("592369", "Jellyfin"),
    "prime": ("13", "Prime Video"),
    "disney": ("291097", "Disney+"),
    "appletv": ("551012", "Apple TV"),
    "apple": ("551012", "Apple TV"),
    "crave": ("278425", "Crave"),
    "paramount": ("229863", "Paramount+"),
    "tubi": ("41468", "Tubi"),
    "netflix": ("12", "Netflix"),
    "roku": ("151908", "The Roku Channel"),
    "rokuchannel": ("151908", "The Roku Channel"),
}

STATE_LOCK = threading.RLock()
SPOTIFY_LOCK = threading.RLock()
ECP_LOCK = threading.Lock()
CACHED_APPS: list[dict] = []
CACHED_APPS_AT: float = 0.0
FAILED_META_CACHE: dict[str, float] = {}
APP_ICON_CACHE: dict[str, tuple[float, str, bytes]] = {}
SPOTIFY_PKCE_STATES: dict[str, dict] = {}
_LAST_TV_REACHABLE: bool | None = None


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


def _infer_category(source: str) -> str:
    s = str(source or "").lower()
    if s.startswith(("alarm", "test:")):
        return "alarm"
    if s.startswith("timer"):
        return "timer"
    if s.startswith("preset"):
        return "preset"
    if s.startswith("ecp"):
        return "ecp"
    if s in ("remote", "power", "key", "type", "volume") or s.startswith("remote:"):
        return "remote"
    if s in ("spotify", "youtube", "show", "app", "on", "off"):
        return "media"
    return "system"


def _sanitize_details(details: dict | None) -> dict | None:
    if not isinstance(details, dict) or not details:
        return None
    out: dict = {}
    for k, v in list(details.items())[:16]:
        ks = str(k).strip()[:40]
        if not ks or ks.lower() in SENSITIVE_DETAIL_KEYS:
            continue
        if isinstance(v, (bool, int, float)):
            out[ks] = v
        elif isinstance(v, str) and v != "":
            out[ks] = v[:240]
    return out or None


def _normalize_event_entry(ev: dict) -> dict:
    ok = bool(ev.get("ok", True))
    src = str(ev.get("source", "") or "system")
    cat = str(ev.get("category") or _infer_category(src))
    lvl = str(ev.get("level") or ("info" if ok else "error"))
    dur = ev.get("duration_ms")
    return {
        "id": str(ev.get("id") or f"{ev.get('time', '')}:{src}"),
        "time": str(ev.get("time", "")),
        "level": lvl,
        "category": cat,
        "source": src,
        "message": str(ev.get("message", "")),
        "ok": ok,
        "method": str(ev.get("method", "")),
        "path": str(ev.get("path", "")),
        "duration_ms": int(dur) if isinstance(dur, (int, float)) else None,
        "details": _sanitize_details(ev.get("details")),
    }


def record_event(
    source: str,
    message: str,
    ok: bool = True,
    *,
    level: str | None = None,
    category: str = "",
    method: str = "",
    path: str = "",
    duration_ms: int | None = None,
    details: dict | None = None,
) -> None:
    cat = category or _infer_category(source)
    lvl = "error" if not ok else (level or "info")
    entry = {
        "id": f"{int(time.time() * 1000):x}-{random.randrange(0xFFFF):04x}",
        "time": now_local().isoformat(timespec="seconds"),
        "level": lvl,
        "category": cat,
        "source": source,
        "message": message,
        "ok": bool(ok),
        "method": method,
        "path": path,
        "duration_ms": duration_ms,
        "details": _sanitize_details(details),
    }
    with STATE_LOCK:
        events = load_json(EVENTS_FILE, [])
        events.insert(0, entry)
        save_json(EVENTS_FILE, events[:MAX_EVENTS])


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
    t0 = time.monotonic()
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
    except (OSError, RuntimeError, http.client.HTTPException) as exc:
        if method == "POST":
            record_event(
                f"ecp:{method}",
                str(exc),
                ok=False,
                category="ecp",
                method=method,
                path=path,
                duration_ms=round((time.monotonic() - t0) * 1000),
                details={"error": str(exc)},
            )
        raise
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
    global _LAST_TV_REACHABLE
    try:
        info = get_device_info()
        active = get_active_app()
        player = get_media_player()
        name = info.get("user-device-name") or info.get("friendly-device-name") or "Roku TV"
        pm = info.get("power-mode", "Unknown")
        if _LAST_TV_REACHABLE is False:
            record_event(
                "ecp:tv",
                f"TV reachable ({pm})",
                ok=True,
                category="ecp",
                details={"name": name, "power_mode": pm},
            )
        _LAST_TV_REACHABLE = True
        return {
            "reachable": True,
            "name": name,
            "model": info.get("model-name", ""),
            "software": info.get("software-version", ""),
            "power_mode": pm,
            "uptime_s": int(info.get("uptime", "0") or 0),
            "active_app": active,
            "player": player,
        }
    except (OSError, RuntimeError, ET.ParseError, ValueError) as exc:
        if _LAST_TV_REACHABLE is True:
            record_event(
                "ecp:tv",
                f"TV unreachable: {exc}",
                ok=False,
                category="ecp",
                details={"error": str(exc)},
            )
        _LAST_TV_REACHABLE = False
        return {"reachable": False, "error": str(exc)}


POST_WAKE_AUDIO_SETTLE_S = 3.0
RUN_VERIFY_TIMEOUT_S = 8.0
RUN_VERIFY_INTERVAL_S = 0.5
VOLUME_DOWN_STEPS = 35
VOLUME_DOWN_DELAY_S = 0.06
VOLUME_PAUSE_S = 0.15
VOLUME_UP_DELAY_S = 0.08
VOLUME_STEP_ATTEMPTS = 3
VOLUME_RETRY_BACKOFF_S = 0.2


def ensure_power_on(wait_s: float = 8.0) -> bool:
    """Ensure the TV is powered on; return True if woken from off/standby."""
    if get_device_info().get("power-mode") == "PowerOn":
        return False
    ecp_post("/keypress/PowerOn")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(0.6)
        try:
            if get_device_info().get("power-mode") == "PowerOn":
                time.sleep(0.8)
                return True
        except (OSError, RuntimeError, ET.ParseError):
            continue
    return True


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


def _ecp_post_with_retry(
    path: str,
    *,
    attempts: int = VOLUME_STEP_ATTEMPTS,
    base_backoff: float = VOLUME_RETRY_BACKOFF_S,
) -> None:
    """Send an ECP POST keypress with bounded retries for transient errors."""
    for attempt in range(attempts):
        try:
            ecp_post(path)
            return
        except (OSError, http.client.HTTPException, RuntimeError):
            if attempt + 1 >= attempts:
                raise
            time.sleep(base_backoff * (attempt + 1))


def set_volume_normalized(level: int) -> None:
    level = parse_volume(level)
    for _ in range(VOLUME_DOWN_STEPS):
        _ecp_post_with_retry("/keypress/VolumeDown")
        time.sleep(VOLUME_DOWN_DELAY_S)
    time.sleep(VOLUME_PAUSE_S)
    for _ in range(level):
        _ecp_post_with_retry("/keypress/VolumeUp")
        time.sleep(VOLUME_UP_DELAY_S)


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


def pick_non_repeating(items: list[str], *, shuffle: bool, last_item: str = "") -> str:
    if not shuffle or len(items) == 1:
        return items[0]
    pool = [x for x in items if x != last_item] or items
    return random.choice(pool)


class SpotifyAuthError(RuntimeError):
    """Raised when Spotify OAuth credentials are missing, expired, or revoked."""


class SpotifyDeviceNotFoundError(RuntimeError):
    """Raised when the Roku TV Spotify Connect device cannot be resolved."""


class SpotifyAPIError(RuntimeError):
    """Raised when the Spotify Web API returns an error response."""

    def __init__(self, status: int, message: str, *, error_code: str = "", reason: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.reason = reason


def _validate_spotify_client_id(raw: str) -> str:
    cid = str(raw or "").strip()
    if not cid or not re.fullmatch(r"[A-Za-z0-9]{1,128}", cid):
        raise ValueError("Spotify Client ID must be a non-empty alphanumeric string")
    return cid


def _derive_spotify_redirect_uri(headers=None) -> str:
    env_uri = os.environ.get("SPOTIFY_REDIRECT_URI", "").strip()
    if env_uri:
        return env_uri
    raw_host = ""
    xf_proto = ""
    if headers is not None:
        raw_host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").split(",")[0].strip()
        xf_proto = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    if not raw_host:
        raw_host = f"127.0.0.1:{LISTEN_PORT}"
    hostname = (urllib.parse.urlsplit(f"//{raw_host}").hostname or "").lower()
    if xf_proto in ("https", "http"):
        scheme = xf_proto
    elif hostname.endswith(".ts.net"):
        scheme = "https"
    else:
        scheme = "http"
    return f"{scheme}://{raw_host}/api/spotify/callback"


def _load_spotify_cfg() -> dict:
    raw = load_json(SPOTIFY_FILE, {})
    return dict(raw) if isinstance(raw, dict) else {}


def _effective_spotify_client_id(cfg: dict) -> str:
    return str(cfg.get("client_id") or os.environ.get("SPOTIFY_CLIENT_ID") or "").strip()


def get_spotify_status(headers=None) -> dict:
    with SPOTIFY_LOCK:
        cfg = _load_spotify_cfg()
    client_id = _effective_spotify_client_id(cfg)
    has_token = bool(str(cfg.get("refresh_token") or "").strip() or str(cfg.get("access_token") or "").strip())
    return {
        "configured": bool(client_id),
        "connected": bool(client_id and has_token),
        "client_id": client_id,
        "redirect_uri": _derive_spotify_redirect_uri(headers),
        "account_name": str(cfg.get("account_name") or ""),
        "product": str(cfg.get("product") or ""),
        "device_id": str(cfg.get("device_id") or ""),
        "device_name": str(cfg.get("device_name") or ""),
        "last_error": str(cfg.get("last_error") or ""),
    }


def _safe_err_text(raw: str, default: str = "Request failed") -> str:
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", str(raw or "")).strip()
    return cleaned[:200] if cleaned else default


def _safe_spotify_err_text(raw: str, default: str = "Spotify request failed") -> str:
    return _safe_err_text(raw, default=default)


def _parse_spotify_http_error(exc: urllib.error.HTTPError) -> tuple[str, str, str]:
    """Return (error_code, reason, safe_message) without echoing tokens or secrets."""
    raw = b""
    try:
        raw = exc.read(16_384)
    except Exception:
        raw = b""
    err_code = ""
    reason = ""
    msg = ""
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if isinstance(payload, dict):
            err_val = payload.get("error")
            if isinstance(err_val, dict):
                reason = str(err_val.get("reason") or "")[:64]
                msg = str(err_val.get("message") or "")
            elif isinstance(err_val, str):
                err_code = err_val[:64]
                msg = str(payload.get("error_description") or err_val)
    except (ValueError, UnicodeDecodeError):
        pass
    if not msg:
        msg = exc.reason or f"HTTP {exc.code}"
    return err_code, reason, _safe_spotify_err_text(msg, f"Spotify HTTP {exc.code}")


def _spotify_token_request(form_data: dict[str, str]) -> dict:
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        SPOTIFY_TOKEN_URL,
        data=encoded,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "self-hosted-tv/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if urllib.parse.urlsplit(resp.geturl()).hostname != "accounts.spotify.com":
                raise SpotifyAPIError(502, "Unexpected redirect during Spotify token exchange")
            data = json.loads(resp.read(MAX_FEED_BYTES).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_code, reason, msg = _parse_spotify_http_error(exc)
        raise SpotifyAPIError(exc.code, msg, error_code=err_code, reason=reason) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SpotifyAPIError(502, _safe_spotify_err_text(str(exc), "Spotify token request failed")) from exc
    if not isinstance(data, dict):
        raise SpotifyAPIError(502, "Invalid Spotify token response")
    return data


def _spotify_http_json(method: str, path: str, access_token: str, body: dict | None = None) -> tuple[int, dict | None]:
    url = path if path.startswith("https://") else f"{SPOTIFY_API_BASE}{path}"
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "api.spotify.com":
        raise ValueError("Invalid Spotify API URL")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "self-hosted-tv/1.0",
    }
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif method in ("POST", "PUT", "PATCH"):
        data = b""
        headers["Content-Length"] = "0"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read(MAX_FEED_BYTES)
            if not raw or not raw.strip():
                return status, None
            return status, json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_code, reason, msg = _parse_spotify_http_error(exc)
        raise SpotifyAPIError(exc.code, msg, error_code=err_code, reason=reason) from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SpotifyAPIError(502, _safe_spotify_err_text(str(exc), "Spotify API request failed")) from exc


def _get_valid_spotify_token(*, force_refresh: bool = False) -> tuple[str, dict]:
    with SPOTIFY_LOCK:
        cfg = _load_spotify_cfg()
        client_id = _effective_spotify_client_id(cfg)
        access_token = str(cfg.get("access_token") or "").strip()
        refresh_token = str(cfg.get("refresh_token") or "").strip()
        expires_at = float(cfg.get("expires_at") or 0.0)
        if not client_id or (not access_token and not refresh_token):
            raise SpotifyAuthError("Spotify is not connected")
        if not force_refresh and access_token and time.time() + 60 < expires_at:
            return access_token, dict(cfg)
        if not refresh_token:
            cfg["access_token"] = ""
            cfg["expires_at"] = 0.0
            cfg["last_error"] = "Spotify session expired; reconnect Spotify"
            save_json(SPOTIFY_FILE, cfg)
            raise SpotifyAuthError(cfg["last_error"])
        try:
            tok = _spotify_token_request({
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            })
        except SpotifyAPIError as exc:
            if exc.error_code == "invalid_grant" or exc.status in (400, 401):
                cfg["access_token"] = ""
                cfg["refresh_token"] = ""
                cfg["expires_at"] = 0.0
                cfg["last_error"] = "Spotify authorization expired or revoked; reconnect Spotify"
                save_json(SPOTIFY_FILE, cfg)
                raise SpotifyAuthError(cfg["last_error"]) from exc
            raise
        new_access = str(tok.get("access_token") or "").strip()
        if not new_access:
            raise SpotifyAuthError("Spotify refresh did not return an access token")
        new_refresh = str(tok.get("refresh_token") or refresh_token).strip()
        expires_in = max(60, int(tok.get("expires_in") or 3600))
        cfg["client_id"] = client_id
        cfg["access_token"] = new_access
        cfg["refresh_token"] = new_refresh
        cfg["expires_at"] = time.time() + expires_in
        if tok.get("scope"):
            cfg["scope"] = str(tok["scope"])
        cfg["last_error"] = ""
        save_json(SPOTIFY_FILE, cfg)
        return new_access, dict(cfg)


def _spotify_api_request(method: str, path: str, body: dict | None = None) -> tuple[int, dict | None]:
    token, _ = _get_valid_spotify_token(force_refresh=False)
    try:
        return _spotify_http_json(method, path, token, body=body)
    except SpotifyAPIError as exc:
        if exc.status == 401:
            token, _ = _get_valid_spotify_token(force_refresh=True)
            return _spotify_http_json(method, path, token, body=body)
        raise


def start_spotify_auth(client_id_raw: str, headers=None) -> tuple[str, str]:
    with SPOTIFY_LOCK:
        cfg = _load_spotify_cfg()
        candidate = str(client_id_raw or "").strip() or _effective_spotify_client_id(cfg)
        client_id = _validate_spotify_client_id(candidate)
        redirect_uri = _derive_spotify_redirect_uri(headers)
        cfg["client_id"] = client_id
        save_json(SPOTIFY_FILE, cfg)

        now = time.time()
        for k in [k for k, v in SPOTIFY_PKCE_STATES.items() if float(v.get("expires_at", 0)) <= now]:
            SPOTIFY_PKCE_STATES.pop(k, None)
        if len(SPOTIFY_PKCE_STATES) >= 20:
            oldest = sorted(SPOTIFY_PKCE_STATES.items(), key=lambda kv: float(kv[1].get("expires_at", 0)))
            for k, _ in oldest[: len(SPOTIFY_PKCE_STATES) - 19]:
                SPOTIFY_PKCE_STATES.pop(k, None)

        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        SPOTIFY_PKCE_STATES[state] = {
            "code_verifier": code_verifier,
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "expires_at": now + SPOTIFY_PKCE_TTL_S,
        }

    params = urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
        "state": state,
        "scope": " ".join(SPOTIFY_SCOPES),
    })
    return f"{SPOTIFY_AUTH_URL}?{params}", redirect_uri


def complete_spotify_callback(qs: dict[str, list[str]]) -> tuple[bool, str]:
    """Validate single-use PKCE state, exchange code for tokens, and fetch profile."""
    state = (qs.get("state", [""])[0] or "").strip()
    err = (qs.get("error", [""])[0] or "").strip()
    code = (qs.get("code", [""])[0] or "").strip()

    now = time.time()
    with SPOTIFY_LOCK:
        for k in [k for k, v in SPOTIFY_PKCE_STATES.items() if float(v.get("expires_at", 0)) <= now]:
            SPOTIFY_PKCE_STATES.pop(k, None)
        pending = SPOTIFY_PKCE_STATES.pop(state, None) if state else None

    if pending is None:
        return False, "Spotify authorization state is invalid or expired"
    if err:
        return False, _safe_spotify_err_text(f"Spotify authorization failed: {err}")
    if not code:
        return False, "Missing Spotify authorization code"

    try:
        tok = _spotify_token_request({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": pending["redirect_uri"],
            "client_id": pending["client_id"],
            "code_verifier": pending["code_verifier"],
        })
        access_token = str(tok.get("access_token") or "").strip()
        refresh_token = str(tok.get("refresh_token") or "").strip()
        if not access_token:
            raise ValueError("Spotify did not return an access token")
        _, me = _spotify_http_json("GET", "/me", access_token)
        me = me if isinstance(me, dict) else {}
        account_name = str(me.get("display_name") or me.get("id") or "").strip()[:120]
        product = str(me.get("product") or "").strip().lower()[:40]
        expires_in = max(60, int(tok.get("expires_in") or 3600))
        with SPOTIFY_LOCK:
            cfg = _load_spotify_cfg()
            cfg["client_id"] = pending["client_id"]
            cfg["access_token"] = access_token
            if refresh_token:
                cfg["refresh_token"] = refresh_token
            cfg["expires_at"] = time.time() + expires_in
            cfg["scope"] = str(tok.get("scope") or " ".join(SPOTIFY_SCOPES))
            cfg["account_name"] = account_name
            cfg["product"] = product
            cfg["last_error"] = ""
            save_json(SPOTIFY_FILE, cfg)
        return True, account_name or "Spotify"
    except Exception as exc:
        msg = _safe_spotify_err_text(str(exc), "Spotify token exchange failed")
        with SPOTIFY_LOCK:
            cfg = _load_spotify_cfg()
            cfg["last_error"] = msg
            save_json(SPOTIFY_FILE, cfg)
        return False, msg


def list_spotify_devices() -> list[dict]:
    _, data = _spotify_api_request("GET", "/me/player/devices")
    raw_devices = (data or {}).get("devices", []) if isinstance(data, dict) else []
    devices: list[dict] = []
    for d in raw_devices:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        devices.append({
            "id": str(d.get("id") or ""),
            "name": str(d.get("name") or ""),
            "type": str(d.get("type") or ""),
            "is_active": bool(d.get("is_active", False)),
            "is_restricted": bool(d.get("is_restricted", False)),
            "volume_percent": d.get("volume_percent"),
        })
    return devices


def update_spotify_config(body: dict, headers=None) -> dict:
    with SPOTIFY_LOCK:
        cfg = _load_spotify_cfg()
        if "client_id" in body:
            raw_cid = str(body.get("client_id") or "").strip()
            cfg["client_id"] = _validate_spotify_client_id(raw_cid) if raw_cid else ""
        if "device_id" in body or "device_name" in body:
            dev_id = str(body.get("device_id") or "").strip()[:128]
            dev_name = str(body.get("device_name") or "").strip()[:128]
            if "device_id" in body and not dev_id:
                cfg["device_id"] = ""
                cfg["device_name"] = ""
            else:
                if "device_id" in body:
                    cfg["device_id"] = dev_id
                if "device_name" in body:
                    cfg["device_name"] = dev_name
        save_json(SPOTIFY_FILE, cfg)
    return get_spotify_status(headers=headers)


def disconnect_spotify(headers=None) -> dict:
    with SPOTIFY_LOCK:
        cfg = _load_spotify_cfg()
        for key in ("access_token", "refresh_token", "expires_at", "scope", "account_name", "product", "last_error"):
            cfg.pop(key, None)
        save_json(SPOTIFY_FILE, cfg)
    return get_spotify_status(headers=headers)


def select_spotify_tv_device(
    devices: list[dict],
    *,
    saved_device_id: str = "",
    saved_device_name: str = "",
    roku_device_name: str = "",
) -> dict | None:
    """Resolve the Roku TV Spotify Connect target device by preference order."""
    available = [d for d in devices if isinstance(d, dict) and d.get("id") and not d.get("is_restricted")]
    if not available:
        available = [d for d in devices if isinstance(d, dict) and d.get("id")]
    if not available:
        return None
    if saved_device_id:
        for d in available:
            if d.get("id") == saved_device_id:
                return d
    for candidate_name in (saved_device_name, roku_device_name):
        target = candidate_name.strip().lower()
        if not target:
            continue
        for d in available:
            if str(d.get("name") or "").strip().lower() == target:
                return d
        partial = [
            d for d in available
            if target in str(d.get("name") or "").strip().lower()
            or str(d.get("name") or "").strip().lower() in target
        ]
        if len(partial) == 1:
            return partial[0]
        tv_partial = [d for d in partial if str(d.get("type") or "").upper() == "TV"]
        if len(tv_partial) == 1:
            return tv_partial[0]
    tv_devices = [d for d in available if str(d.get("type") or "").upper() == "TV"]
    if len(tv_devices) == 1:
        return tv_devices[0]
    return None


def fetch_spotify_embed_track_count(kind: str, item_id: str) -> int | None:
    """Fetch track count from the public Spotify embed page without picking a single track."""
    if kind not in ("playlist", "album") or not re.fullmatch(r"[A-Za-z0-9]{10,40}", item_id):
        return None
    url = f"https://open.spotify.com/embed/{kind}/{urllib.parse.quote(item_id, safe='')}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            if urllib.parse.urlsplit(resp.geturl()).hostname != "open.spotify.com":
                return None
            html = resp.read(MAX_FEED_BYTES).decode("utf-8", errors="replace")
        m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
        if not m:
            return None
        data = json.loads(m.group(1))
        entity = data.get("props", {}).get("pageProps", {}).get("state", {}).get("data", {}).get("entity", {})
        track_list = entity.get("trackList")
        if isinstance(track_list, list) and len(track_list) > 0:
            return len(track_list)
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def _resolve_spotify_track_count(kind: str, item_id: str) -> int | None:
    if kind == "playlist":
        try:
            _, data = _spotify_api_request(
                "GET",
                f"/playlists/{urllib.parse.quote(item_id, safe='')}?fields=items.total,tracks.total",
            )
            if isinstance(data, dict):
                for key in ("items", "tracks"):
                    sub = data.get(key)
                    if isinstance(sub, dict) and isinstance(sub.get("total"), int) and sub["total"] > 0:
                        return sub["total"]
        except SpotifyAPIError as exc:
            if exc.status not in (403, 404):
                raise
        return fetch_spotify_embed_track_count("playlist", item_id)
    if kind == "album":
        try:
            _, data = _spotify_api_request(
                "GET",
                f"/albums/{urllib.parse.quote(item_id, safe='')}?fields=tracks.total,total_tracks",
            )
            if isinstance(data, dict):
                sub = data.get("tracks")
                if isinstance(sub, dict) and isinstance(sub.get("total"), int) and sub["total"] > 0:
                    return sub["total"]
                if isinstance(data.get("total_tracks"), int) and data["total_tracks"] > 0:
                    return data["total_tracks"]
        except SpotifyAPIError as exc:
            if exc.status not in (403, 404):
                raise
        return fetch_spotify_embed_track_count("album", item_id)
    return None


def _pick_spotify_offset(total: int, last_item: str = "") -> int:
    if total <= 1:
        return 0
    m = re.search(r"#pos:(\d+)$", str(last_item or ""))
    last_pos = int(m.group(1)) if m else (int(last_item) if str(last_item or "").isdigit() else None)
    pool = [i for i in range(total) if i != last_pos] or list(range(total))
    return random.choice(pool)


def _spotify_player_command_with_retry(method: str, path: str, body: dict | None = None) -> tuple[int, dict | None]:
    for attempt in range(SPOTIFY_CMD_RETRY_ATTEMPTS):
        try:
            return _spotify_api_request(method, path, body=body)
        except SpotifyAPIError as exc:
            if exc.status in (404, 502, 503) and attempt + 1 < SPOTIFY_CMD_RETRY_ATTEMPTS:
                time.sleep(SPOTIFY_CMD_RETRY_DELAY_S)
                continue
            raise
    raise SpotifyAPIError(502, "Spotify command failed after retries")


def _play_spotify_connect_context(
    uri: str,
    *,
    shuffle: bool,
    last_item: str = "",
) -> tuple[str, str, str]:
    """Start full context playback on the Roku TV via Spotify Connect.

    Returns (status_message, picked_item_id, device_id).
    """
    with SPOTIFY_LOCK:
        cfg = _load_spotify_cfg()
    saved_device_id = str(cfg.get("device_id") or "").strip()
    saved_device_name = str(cfg.get("device_name") or "").strip()
    try:
        roku_name = str(get_tv_status().get("name") or "").strip()
    except Exception:
        roku_name = ""

    device: dict | None = None
    for attempt in range(SPOTIFY_DEVICE_POLL_ATTEMPTS):
        devices = list_spotify_devices()
        device = select_spotify_tv_device(
            devices,
            saved_device_id=saved_device_id,
            saved_device_name=saved_device_name,
            roku_device_name=roku_name,
        )
        if device is not None:
            break
        if attempt + 1 < SPOTIFY_DEVICE_POLL_ATTEMPTS:
            time.sleep(SPOTIFY_DEVICE_POLL_INTERVAL_S)
    if device is None:
        raise SpotifyDeviceNotFoundError("Roku TV Spotify Connect device not found")

    device_id = str(device["id"])
    device_name = str(device.get("name") or "Roku TV")
    _, kind, item_id = uri.split(":", 2)

    offset_pos: int | None = None
    if shuffle and kind in ("playlist", "album"):
        total = _resolve_spotify_track_count(kind, item_id)
        if total and total > 0:
            offset_pos = _pick_spotify_offset(total, last_item=last_item)

    play_body: dict = {"context_uri": uri}
    if offset_pos is not None:
        play_body["offset"] = {"position": offset_pos}

    q_dev = urllib.parse.quote(device_id, safe="")
    _spotify_player_command_with_retry("PUT", f"/me/player/play?device_id={q_dev}", body=play_body)
    _spotify_player_command_with_retry(
        "PUT",
        f"/me/player/shuffle?state={'true' if shuffle else 'false'}&device_id={q_dev}",
    )
    if shuffle and offset_pos is None:
        _spotify_player_command_with_retry("POST", f"/me/player/next?device_id={q_dev}")

    picked = f"{uri}#pos:{offset_pos}" if (shuffle and offset_pos is not None) else uri
    if shuffle:
        pos_note = f" from track {offset_pos + 1}" if offset_pos is not None else ""
        msg = f"Spotify shuffling {uri}{pos_note} on {device_name}"
    else:
        msg = f"Spotify playing {uri} (shuffle off) on {device_name}"
    return msg, picked, device_id


def fetch_youtube_playlist_video(playlist_id: str, *, shuffle: bool = True, last_vid: str = "") -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{10,64}", playlist_id):
        raise ValueError(f"Invalid YouTube playlist ID: {playlist_id!r}")
    feed_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={urllib.parse.quote(playlist_id, safe='')}"
    req = urllib.request.Request(feed_url, headers={"User-Agent": "self-hosted-tv/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        if urllib.parse.urlsplit(resp.geturl()).hostname != "www.youtube.com":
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
    return pick_non_repeating(vids, shuffle=shuffle, last_item=last_vid)


def parse_youtube_target(raw: str, *, shuffle: bool = True, last_vid: str = "") -> str:
    s = raw.strip()
    if not s:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    parsed = urllib.parse.urlparse(s)
    qs = urllib.parse.parse_qs(parsed.query)
    if "v" in qs and qs["v"] and re.fullmatch(r"[A-Za-z0-9_-]{11}", qs["v"][0]):
        if shuffle and "list" in qs and qs["list"]:
            return fetch_youtube_playlist_video(qs["list"][0], shuffle=True, last_vid=last_vid)
        return qs["v"][0]
    if parsed.netloc in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.strip("/").split("/")[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return vid
    m = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})", parsed.path)
    if m:
        return m.group(1)
    if "list" in qs and qs["list"]:
        return fetch_youtube_playlist_video(qs["list"][0], shuffle=shuffle, last_vid=last_vid)
    if s.startswith(("PL", "OL", "RD", "UU")):
        return fetch_youtube_playlist_video(s, shuffle=shuffle, last_vid=last_vid)
    raise ValueError(f"Enter a valid YouTube video or playlist URL (got {raw!r})")


def parse_youtube_descriptor(raw: str) -> tuple[str, str]:
    """Return ('video'|'playlist', id) without making network requests."""
    s = raw.strip()
    if not s:
        return "", ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return "video", s
    parsed = urllib.parse.urlparse(s)
    qs = urllib.parse.parse_qs(parsed.query)
    if "list" in qs and qs["list"] and re.fullmatch(r"[A-Za-z0-9_-]{10,64}", qs["list"][0]):
        if parsed.path.rstrip("/").endswith("/playlist") or "v" not in qs:
            return "playlist", qs["list"][0]
    if "v" in qs and qs["v"] and re.fullmatch(r"[A-Za-z0-9_-]{11}", qs["v"][0]):
        return "video", qs["v"][0]
    if parsed.netloc in ("youtu.be", "www.youtu.be"):
        vid = parsed.path.strip("/").split("/")[0]
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            return "video", vid
    m = re.search(r"/(?:shorts|live|embed)/([A-Za-z0-9_-]{11})", parsed.path)
    if m:
        return "video", m.group(1)
    if "list" in qs and qs["list"] and re.fullmatch(r"[A-Za-z0-9_-]{10,64}", qs["list"][0]):
        return "playlist", qs["list"][0]
    if s.startswith(("PL", "OL", "RD", "UU")) and re.fullmatch(r"[A-Za-z0-9_-]{10,64}", s):
        return "playlist", s
    raise ValueError(f"Enter a valid YouTube video or playlist URL (got {raw!r})")


def _host_matches_suffixes(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == suf or (suf.startswith(".") and host.endswith(suf)) for suf in suffixes)


def sanitize_thumbnail_url(url: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return ""
    if _host_matches_suffixes(host, ALLOWED_THUMB_SUFFIXES):
        return url.strip()
    return ""


def _is_generic_roku_artwork(url: str) -> bool:
    if not url:
        return False
    path = (urllib.parse.urlsplit(url).path or "").lower()
    return path.endswith("roku-logo-purple.png") or "/assets/roku-logo" in path


def _sanitize_show_thumbnail(provider: str, url: str) -> str:
    thumb = sanitize_thumbnail_url(url)
    if thumb and provider in ("roku", "rokuchannel") and _is_generic_roku_artwork(thumb):
        return ""
    return thumb


def parse_show_target(raw: str) -> dict:
    """Parse a TV show/movie deep-link URL or provider:id shorthand without network I/O."""
    s = raw.strip()
    if not s:
        raise ValueError("Enter a show URL or provider:id (e.g. jellyfin:<id>, prime:<asin>)")

    def _finish(provider: str, content_id: str, media_type: str = "series", slug_title: str = "") -> dict:
        cid = content_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{2,128}", cid) or ".." in cid:
            raise ValueError(f"Invalid show content ID: {cid!r}")
        app_id, provider_name = SHOW_PROVIDERS[provider]
        clean_title = re.sub(r"[-_]+", " ", urllib.parse.unquote(slug_title)).strip().title() if slug_title else ""
        return {
            "provider": provider,
            "provider_name": provider_name,
            "app_id": app_id,
            "content_id": cid,
            "media_type": media_type if media_type in VALID_SHOW_MEDIA_TYPES else "series",
            "slug_title": clean_title,
        }

    # Shorthand: provider:[series|movie|episode|live:]id
    m_short = re.fullmatch(r"([a-z]+):(?:(series|movie|episode|live):)?([A-Za-z0-9._-]{2,128})", s, re.I)
    if m_short and m_short.group(1).lower() in SHOW_PROVIDERS:
        return _finish(m_short.group(1).lower(), m_short.group(3), (m_short.group(2) or "series").lower())

    parsed = urllib.parse.urlparse(s)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    # The Roku Channel (before Jellyfin 'details' check so /details/... doesn't collide)
    if _is_roku_show_host(host):
        q_mt = (urllib.parse.parse_qs(parsed.query).get("mediaType") or [""])[0].strip().lower()
        if m := re.search(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?details/([A-Za-z0-9._-]+)(?:/([^/?#]+))?", path, re.I):
            mt = q_mt if q_mt in VALID_SHOW_MEDIA_TYPES else "series"
            return _finish("roku", m.group(1), mt, m.group(2) or "")
        if m := re.search(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?watch/([A-Za-z0-9._-]+)(?:/([^/?#]+))?", path, re.I):
            mt = q_mt if q_mt in VALID_SHOW_MEDIA_TYPES else "episode"
            return _finish("roku", m.group(1), mt, m.group(2) or "")
        if m := re.search(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?live(?:-tv)?/([A-Za-z0-9._-]+)(?:/([^/?#]+))?", path, re.I):
            mt = q_mt if q_mt in VALID_SHOW_MEDIA_TYPES else "live"
            return _finish("roku", m.group(1), mt, m.group(2) or "")

    # Jellyfin URL (#/details?id=<id> or #!/details?id=<id> or ?id=<id>)
    if "details" in path.lower() or "details" in (parsed.fragment or "").lower() or "jellyfin" in host:
        frag_qs = urllib.parse.parse_qs(parsed.fragment.split("?", 1)[1]) if "?" in parsed.fragment else {}
        q_qs = urllib.parse.parse_qs(parsed.query)
        jf_id = (frag_qs.get("id") or q_qs.get("id") or [""])[0]
        if jf_id:
            return _finish("jellyfin", jf_id, "series")

    # Prime Video / Amazon (/detail/<id>, /detail/<slug>/<id>, /region/xx/detail/<id>, /gp/video/detail/<id>)
    if "primevideo.com" in host or host.startswith("amazon.") or ".amazon." in host:
        if m := re.search(r"/(?:detail|gp/video/detail|dp)/([a-z0-9][a-z0-9-]*)/([A-Z0-9]{10,40})(?:/|$)", path):
            if not m.group(1).startswith("ref="):
                return _finish("prime", m.group(2), "series", m.group(1))
        if m := re.search(r"/(?:detail|gp/video/detail|dp)/([A-Za-z0-9]{10,40})(?:/|$)", path):
            return _finish("prime", m.group(1), "series")

    # Disney+
    if "disneyplus.com" in host:
        if m := re.search(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?(series|movies)/([^/]+)/([A-Za-z0-9._-]+)", path):
            return _finish("disney", m.group(3), "movie" if m.group(1) == "movies" else "series", m.group(2))
        if m := re.search(r"/browse/entity-([A-Za-z0-9-]+)", path):
            return _finish("disney", m.group(1), "series")

    # Apple TV
    if "tv.apple.com" in host:
        if m := re.search(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?(show|movie)/([^/]+)/(umc\.cmc\.[A-Za-z0-9]+)", path):
            return _finish("appletv", m.group(3), "movie" if m.group(1) == "movie" else "series", m.group(2))

    # Crave
    if "crave.ca" in host:
        if m := re.search(r"/(tv-shows|movies)/([A-Za-z0-9._-]+)", path):
            return _finish("crave", m.group(2), "movie" if m.group(1) == "movies" else "series", m.group(2))

    # Paramount+
    if "paramountplus.com" in host:
        if m := re.search(r"/(shows|movies)/([^/]+)(?:/([A-Za-z0-9._-]+))?", path):
            cid = m.group(3) or m.group(2)
            return _finish("paramount", cid, "movie" if m.group(1) == "movies" else "series", m.group(2))

    # Tubi
    if "tubitv.com" in host:
        if m := re.search(r"/(series|movies)/([0-9]+)(?:/([a-z0-9-]+))?", path):
            return _finish("tubi", m.group(2), "movie" if m.group(1) == "movies" else "series", m.group(3) or "")

    # Netflix
    if "netflix.com" in host:
        if m := re.search(r"/(?:title|watch)/([0-9]{4,16})", path):
            return _finish("netflix", m.group(1), "series")

    raise ValueError("Enter a supported show URL (The Roku Channel, Jellyfin, Prime Video, Disney+, Apple TV, Crave, Paramount+, Tubi, Netflix) or provider:id")


def detect_media_action(raw: str) -> str:
    """Infer 'spotify', 'youtube', 'show', or 'app' from a URL, URI, shorthand, or app name."""
    s = (raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low.startswith("spotify:"):
        return "spotify"
    parsed = urllib.parse.urlparse(s)
    host = (parsed.hostname or "").lower()
    if host == "spotify.com" or host.endswith(".spotify.com"):
        return "spotify"
    if host in ("youtu.be", "www.youtu.be", "youtube.com") or host.endswith(".youtube.com"):
        return "youtube"
    if re.fullmatch(r"(?:PL|OL|RD|UU)[A-Za-z0-9_-]{8,62}", s):
        return "youtube"
    try:
        parse_show_target(s)
        return "show"
    except ValueError:
        return "app"


def resolve_show_poster(query: str) -> dict | None:
    """Resolve show title and poster via public zero-auth TVMaze singlesearch API."""
    q = query.strip()
    if len(q) < 2:
        return None
    cache_key = f"tvmaze:{q.lower()}"
    with STATE_LOCK:
        cache = load_json(META_CACHE_FILE, {})
        if cached := cache.get(cache_key):
            return dict(cached)
        failed_at = FAILED_META_CACHE.get(cache_key)
        if failed_at and (time.monotonic() - failed_at) < 600:
            return None

    url = "https://api.tvmaze.com/singlesearch/shows?q=" + urllib.parse.quote(q)
    req = urllib.request.Request(url, headers={"User-Agent": "self-hosted-tv/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            if urllib.parse.urlsplit(resp.geturl()).hostname != "api.tvmaze.com":
                FAILED_META_CACHE[cache_key] = time.monotonic()
                return None
            payload = json.loads(resp.read(MAX_FEED_BYTES).decode("utf-8", errors="replace"))
    except (OSError, ValueError, json.JSONDecodeError):
        FAILED_META_CACHE[cache_key] = time.monotonic()
        return None

    img = payload.get("image") or {}
    thumb = sanitize_thumbnail_url(str(img.get("original") or img.get("medium") or ""))
    net = ((payload.get("network") or payload.get("webChannel") or {}).get("name") or "").strip()[:80]
    meta = {
        "title": str(payload.get("name") or q).strip()[:160],
        "network": net,
        "thumbnail": thumb,
    }
    if not meta["title"] and not meta["thumbnail"]:
        return None
    with STATE_LOCK:
        cache = load_json(META_CACHE_FILE, {})
        cache[cache_key] = meta
        if len(cache) > 200:
            for k in list(cache)[:-200]:
                cache.pop(k, None)
        save_json(META_CACHE_FILE, cache)
    return meta


def get_app_icon(app_id: str) -> tuple[str, bytes]:
    """Fetch and cache the Roku channel icon bytes for a known app ID."""
    aid = app_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", aid) or ".." in aid:
        raise ValueError(f"Invalid app ID: {app_id!r}")
    try:
        known_ids = {a["id"] for a in get_apps()} | set(APP_SHORTCUTS.values())
    except (OSError, RuntimeError, ET.ParseError):
        known_ids = {a["id"] for a in CACHED_APPS} | set(APP_SHORTCUTS.values())
    if aid not in known_ids:
        raise ValueError(f"Unknown app ID: {app_id!r}")

    now = time.monotonic()
    with STATE_LOCK:
        if cached := APP_ICON_CACHE.get(aid):
            ts, ctype, data = cached
            if (now - ts) < 3600:
                return ctype, data

    conn = http.client.HTTPConnection(PROXY_HOST, PROXY_PORT, timeout=4.0)
    try:
        conn.request("GET", f"/query/icon/{urllib.parse.quote(aid, safe='.')}", headers={"Host": TV_HOST_HEADER})
        resp = conn.getresponse()
        data = resp.read(MAX_FEED_BYTES)
        if resp.status >= 400 or not data:
            raise RuntimeError(f"Roku icon HTTP {resp.status}")
        raw_ct = (resp.getheader("Content-Type") or "image/png").split(";", 1)[0].strip().lower()
        ctype = raw_ct if raw_ct in ("image/png", "image/webp", "image/jpeg") else "image/png"
    finally:
        conn.close()

    with STATE_LOCK:
        APP_ICON_CACHE[aid] = (now, ctype, data)
        if len(APP_ICON_CACHE) > 64:
            for k in list(APP_ICON_CACHE)[:-64]:
                APP_ICON_CACHE.pop(k, None)
    return ctype, data


def _extract_html_meta_content(doc: str, prop: str) -> str:
    p = re.escape(prop)
    for pat in (
        rf'<meta[^>]+(?:property|name)=["\']{p}["\'][^>]+content=["\']([^"\']+)["\']',
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{p}["\']',
    ):
        if m := re.search(pat, doc, re.I):
            return html_lib.unescape(m.group(1)).strip()
    return ""


def _map_show_media_type(raw_type: str) -> str:
    val = (raw_type or "").strip().lower()
    if val in ("movie", "film", "video.movie"):
        return "movie"
    if val in ("episode", "video.episode", "tvepisode"):
        return "episode"
    if val in ("live", "livefeed", "livestream", "channel"):
        return "live"
    if val in ("series", "tv", "tvseries", "tv show", "show", "season", "video.tv_show"):
        return "series"
    return ""


_ROKU_IMAGE_RANK = {
    ("poster", "16:9"): 0,
    ("poster", "4:3"): 1,
    ("poster", "2:1"): 2,
    ("poster", "3:4"): 3,
    ("background", "16:9"): 4,
    ("background", "4:3"): 5,
}


def _fetch_bounded_page(url: str, allowed_suffixes: tuple[str, ...], *, accept: str = "") -> str | None:
    """Fetch a bounded UTF-8 response from an allowlisted HTTPS endpoint, rejecting /enguard redirects."""
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            final_parsed = urllib.parse.urlsplit(resp.geturl())
            final_host = (final_parsed.hostname or "").lower()
            if (
                final_parsed.scheme != "https"
                or not _host_matches_suffixes(final_host, allowed_suffixes)
                or "/enguard" in (final_parsed.path or "").lower()
            ):
                return None
            return resp.read(MAX_PAGE_META_BYTES).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _fetch_roku_api_json(endpoint: str, cid: str) -> dict | None:
    """Fetch a bounded JSON payload from a www.roku.com public API endpoint."""
    url = f"https://www.roku.com/api/{endpoint}?contentId={urllib.parse.quote(cid, safe='')}"
    raw = _fetch_bounded_page(url, ("www.roku.com",), accept="application/json")
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _extract_roku_vod_play_id(detail_payload: dict) -> str:
    """Extract a non-linear VOD Roku Channel (151908) deeplink playId from collections."""
    collections = detail_payload.get("collections")
    if not isinstance(collections, list):
        return ""
    for col in collections:
        if not isinstance(col, dict):
            continue
        col_meta = col.get("meta") if isinstance(col.get("meta"), dict) else {}
        if col_meta.get("id") != "providers":
            continue
        entries = col.get("view") if isinstance(col.get("view"), list) else col.get("items")
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            e_content = entry.get("content") if isinstance(entry.get("content"), dict) else {}
            if e_content.get("itemId") != "deeplink":
                continue
            e_meta = e_content.get("meta") if isinstance(e_content.get("meta"), dict) else {}
            e_channel_id = str(e_meta.get("id") or "").strip()
            if e_channel_id and e_channel_id != "151908":
                continue
            ch = entry.get("channel") if isinstance(entry.get("channel"), dict) else {}
            ch_content = ch.get("content") if isinstance(ch.get("content"), dict) else {}
            vos = ch_content.get("viewOptions")
            if not isinstance(vos, list):
                vos = ch.get("viewOptions") if isinstance(ch.get("viewOptions"), list) else entry.get("viewOptions")
            if not isinstance(vos, list):
                continue
            for vo in vos:
                if not isinstance(vo, dict):
                    continue
                vo_ch = str(vo.get("channelId") or e_channel_id or "").strip()
                if vo_ch != "151908":
                    continue
                if vo.get("isLinear") or str(vo.get("deeplinkMediaType") or "").strip().lower() == "livefeed":
                    continue
                play_id = str(vo.get("playId") or "").strip()
                if re.fullmatch(r"[A-Za-z0-9._-]{2,128}", play_id) and ".." not in play_id:
                    return play_id
    return ""


def _pick_roku_thumbnail(cid: str, detail_payload: dict) -> str:
    """Select the best primary artwork from content-images, falling back to content-detail layout assets."""
    img_payload = _fetch_roku_api_json("content-images", cid)
    images = img_payload.get("images") if isinstance(img_payload, dict) else None
    best_rank: int | None = None
    best_url = ""
    if isinstance(images, list):
        for item in images:
            if not isinstance(item, dict) or not item.get("isPrimary"):
                continue
            cand = _sanitize_show_thumbnail("roku", str(item.get("path") or ""))
            if not cand:
                continue
            key = (str(item.get("type") or "").strip().lower(), str(item.get("aspectRatio") or "").strip())
            rank = _ROKU_IMAGE_RANK.get(key, 6)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_url = cand
                if rank == 0:
                    break
    if best_url:
        return best_url

    layout = detail_payload.get("layout") if isinstance(detail_payload.get("layout"), dict) else {}
    assets = layout.get("assets") if isinstance(layout.get("assets"), dict) else {}
    for tier in ("original", "fhd", "hd"):
        tier_obj = assets.get(tier)
        if isinstance(tier_obj, dict):
            cand = _sanitize_show_thumbnail("roku", str(tier_obj.get("backgroundImage") or ""))
            if cand:
                return cand
    return ""


def _resolve_roku_api_meta(cid: str) -> dict | None:
    """Resolve Roku Channel metadata via www.roku.com public content-detail and content-images JSON APIs."""
    detail = _fetch_roku_api_json("content-detail", cid)
    if not detail:
        return None
    content = detail.get("content") if isinstance(detail.get("content"), dict) else {}
    raw_title = ""
    for candidate in (detail.get("title"), content.get("title")):
        val = str(candidate or "").strip()
        if val and val.lower() not in ("roku", "the roku channel"):
            raw_title = val[:160]
            break
    content_meta = content.get("meta") if isinstance(content.get("meta"), dict) else {}
    media_type = _map_show_media_type(str(content_meta.get("mediaType") or ""))
    roku_content_id = _extract_roku_vod_play_id(detail)
    thumb = _pick_roku_thumbnail(cid, detail)
    meta = {
        "title": raw_title,
        "thumbnail": thumb,
        "media_type": media_type,
        "roku_content_id": roku_content_id,
    }
    return meta if any(meta.values()) else None


def resolve_show_page_meta(info: dict, raw_url: str = "") -> dict | None:
    """Resolve movie/show title, artwork, mediaType, and deep-link ID from allowlisted provider APIs/pages."""
    provider = info.get("provider", "")
    cid = info.get("content_id", "")
    if provider == "prime":
        fetch_url = f"https://www.primevideo.com/detail/{urllib.parse.quote(cid, safe='')}"
        allowed_suffixes = ("primevideo.com", ".primevideo.com", "amazon.com", ".amazon.com", "amazon.ca", ".amazon.ca")
    elif provider in ("roku", "rokuchannel"):
        parsed_raw = urllib.parse.urlsplit((raw_url or "").strip())
        raw_host = (parsed_raw.hostname or "").lower()
        if parsed_raw.scheme == "https" and _is_roku_show_host(raw_host):
            fetch_url = urllib.parse.urlunsplit(("https", raw_host, parsed_raw.path, "", ""))
        else:
            fetch_url = f"https://therokuchannel.roku.com/details/{urllib.parse.quote(cid, safe='')}"
        allowed_suffixes = ROKU_SHOW_HOSTS + (".therokuchannel.roku.com",)
    else:
        return None

    cache_key = f"page:{provider}:{cid}"
    with STATE_LOCK:
        cache = load_json(META_CACHE_FILE, {})
        if cached := cache.get(cache_key):
            return dict(cached)
        failed_at = FAILED_META_CACHE.get(cache_key)
        if failed_at and (time.monotonic() - failed_at) < 600:
            return None

    meta = _resolve_roku_api_meta(cid) if provider in ("roku", "rokuchannel") else None
    if not meta:
        doc = _fetch_bounded_page(fetch_url, allowed_suffixes)
        if doc is None:
            with STATE_LOCK:
                FAILED_META_CACHE[cache_key] = time.monotonic()
            return None

        raw_title = _extract_html_meta_content(doc, "og:title")
        if not raw_title:
            if m_t := re.search(r"<title[^>]*>(.*?)</title>", doc, re.I | re.S):
                raw_title = html_lib.unescape(re.sub(r"\s+", " ", m_t.group(1))).strip()
        raw_title = re.sub(r"^(?:Prime Video:\s*|Watch\s+)", "", raw_title, flags=re.I).strip()
        raw_title = re.sub(r"\s*[|–-]\s*(?:Prime Video|Amazon(?:\.[a-z.]+)?|The Roku Channel)$", "", raw_title, flags=re.I).strip()
        if raw_title.lower() in ("prime video", "roku", "the roku channel", "amazon"):
            raw_title = ""

        thumb = _sanitize_show_thumbnail(provider, _extract_html_meta_content(doc, "og:image"))

        media_type = ""
        roku_content_id = ""
        if provider == "prime":
            for pat in (
                r"DVWebNode\.subPageType\s*=\s*['\"]([^'\"]+)['\"]",
                r'"titleType"\s*:\s*"([^"]+)"',
                r'"entityType"\s*:\s*"([^"]+)"',
            ):
                if m_mt := re.search(pat, doc, re.I):
                    media_type = _map_show_media_type(m_mt.group(1))
                    if media_type:
                        break
            if m_asin := re.search(r"DVWebNode\.pageTypeId\s*=\s*['\"](B0[A-Z0-9]{8})['\"]", doc):
                roku_content_id = m_asin.group(1)
            elif m_asin := re.search(rf'"asins"\s*:\s*\[\s*"(B0[A-Z0-9]{{8}})"\s*\]\s*,\s*"compactGTI"\s*:\s*"{re.escape(cid)}"', doc):
                roku_content_id = m_asin.group(1)
            elif m_asin := re.search(r"\b(B0[A-Z0-9]{8})\b", doc):
                roku_content_id = m_asin.group(1)
        else:
            for candidate in (
                _extract_html_meta_content(doc, "og:type"),
                (m := re.search(r'"@type"\s*:\s*"([^"]+)"', doc)) and m.group(1) or "",
            ):
                media_type = _map_show_media_type(candidate)
                if media_type:
                    break

        meta = {
            "title": raw_title[:160],
            "thumbnail": thumb,
            "media_type": media_type,
            "roku_content_id": roku_content_id,
        }
        if not any(meta.values()):
            with STATE_LOCK:
                FAILED_META_CACHE[cache_key] = time.monotonic()
            return None

    with STATE_LOCK:
        cache = load_json(META_CACHE_FILE, {})
        cache[cache_key] = meta
        if len(cache) > 200:
            for k in list(cache)[:-200]:
                cache.pop(k, None)
        save_json(META_CACHE_FILE, cache)
    return meta


def resolve_media_preview(action: str, target: str, *, hint_name: str = "") -> dict | None:
    """Resolve title, author, kind, and cover/thumbnail via oEmbed, provider pages, TVMaze, or Roku app icon."""
    act = action.strip().lower()
    tgt = target.strip()
    if not tgt or act not in VALID_PRESET_ACTIONS:
        return None

    if act == "app":
        try:
            app_id, app_name = resolve_app_id(tgt)
        except (ValueError, OSError, RuntimeError, ET.ParseError):
            return None
        return {
            "title": app_name,
            "author": "TV App",
            "thumbnail": f"/api/app-icon/{app_id}",
            "kind": "app",
            "provider": "app",
            "app_id": app_id,
        }

    if act == "show":
        info = parse_show_target(tgt)
        page_meta = resolve_show_page_meta(info, tgt)
        media_type = (page_meta or {}).get("media_type") or info["media_type"]
        page_title = (page_meta or {}).get("title") or ""
        page_thumb = (page_meta or {}).get("thumbnail") or ""
        lookup = hint_name.strip() or page_title or info["slug_title"]
        poster = resolve_show_poster(lookup) if (lookup and media_type != "movie" and (not page_thumb or not page_title)) else None
        return {
            "title": page_title or (poster or {}).get("title") or info["slug_title"] or info["provider_name"],
            "author": info["provider_name"],
            "thumbnail": page_thumb or (poster or {}).get("thumbnail") or f"/api/app-icon/{info['app_id']}",
            "kind": media_type,
            "provider": "show",
            "app_id": info["app_id"],
        }

    if act == "spotify":
        uri = parse_spotify_target(tgt)
        _, kind, item_id = uri.split(":", 2)
        cache_key = uri
        canonical = f"https://open.spotify.com/{kind}/{item_id}"
        oembed_url = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(canonical, safe="")
        expected_host = "open.spotify.com"
    else:
        kind, item_id = parse_youtube_descriptor(tgt)
        if not item_id:
            return None
        cache_key = f"youtube:{kind}:{item_id}"
        canonical = f"https://www.youtube.com/playlist?list={item_id}" if kind == "playlist" else f"https://www.youtube.com/watch?v={item_id}"
        oembed_url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(canonical, safe="")
        expected_host = "www.youtube.com"

    with STATE_LOCK:
        cache = load_json(META_CACHE_FILE, {})
        if cached := cache.get(cache_key):
            return dict(cached)
        failed_at = FAILED_META_CACHE.get(cache_key)
        if failed_at and (time.monotonic() - failed_at) < 600:
            return None

    req = urllib.request.Request(oembed_url, headers={"User-Agent": "self-hosted-tv/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            if urllib.parse.urlsplit(resp.geturl()).hostname != expected_host:
                FAILED_META_CACHE[cache_key] = time.monotonic()
                return None
            payload = json.loads(resp.read(MAX_FEED_BYTES).decode("utf-8", errors="replace"))
    except (OSError, ValueError, json.JSONDecodeError):
        FAILED_META_CACHE[cache_key] = time.monotonic()
        return None

    meta = {
        "title": str(payload.get("title") or "").strip()[:160],
        "author": str(payload.get("author_name") or "").strip()[:100],
        "thumbnail": sanitize_thumbnail_url(str(payload.get("thumbnail_url") or "")),
        "kind": kind,
        "provider": act,
    }
    if not meta["title"] and not meta["thumbnail"]:
        return None
    with STATE_LOCK:
        cache = load_json(META_CACHE_FILE, {})
        cache[cache_key] = meta
        if len(cache) > 200:
            for k in list(cache)[:-200]:
                cache.pop(k, None)
        save_json(META_CACHE_FILE, cache)
    return meta


def attach_meta(item: dict) -> dict:
    """Attach cached (or lazily resolved) preview metadata to a source/preset dict."""
    action = item.get("action", "")
    target = item.get("target", "")
    if action not in VALID_PRESET_ACTIONS or not target:
        return item
    if item.get("title") and item.get("thumbnail"):
        return item
    try:
        meta = resolve_media_preview(action, target, hint_name=str(item.get("name", "")))
    except ValueError:
        meta = None
    if meta:
        item["title"] = meta["title"]
        item["author"] = meta["author"]
        item["thumbnail"] = meta["thumbnail"]
        item["kind"] = meta["kind"]
    return item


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


def _wait_for_post_wake_audio(woke_at: float | None) -> None:
    """Wait for Roku's audio subsystem to settle after a fresh wake-up."""
    if woke_at is None:
        return
    remaining = POST_WAKE_AUDIO_SETTLE_S - (time.monotonic() - woke_at)
    if remaining > 0:
        time.sleep(remaining)


def _apply_post_launch_volume(action: str, volume: int | None, woke_at: float | None) -> str:
    """Apply volume after launching an app, isolating persistent ECP failures."""
    if volume is None:
        return ""
    _wait_for_post_wake_audio(woke_at)
    try:
        set_volume_normalized(volume)
        return ""
    except (OSError, http.client.HTTPException, RuntimeError, ValueError) as exc:
        record_event(
            "remote:volume",
            f"Volume {volume} failed after {action}: {exc}",
            ok=False,
            category="remote",
            details={"action": action, "volume": volume, "error": str(exc)},
        )
        return f"volume {volume} failed: {exc}"


def _with_volume_note(msg: str, vol_err: str) -> str:
    return f"{msg}; {vol_err}" if vol_err else msg


def _resolve_expected_app_id(action: str, target: str = "", picked: str = "") -> str:
    """Resolve the expected Roku app ID for a TV action."""
    act = action.strip().lower()
    if act == "spotify":
        return "22297"
    if act == "youtube":
        return "837"
    if act == "show":
        return parse_show_target(target)["app_id"]
    if act == "app":
        if picked:
            return picked
        app_id, _ = resolve_app_id(target)
        return app_id
    return ""


def _player_has_error(player: dict | None) -> bool:
    if not isinstance(player, dict):
        return False
    err = player.get("error")
    if isinstance(err, bool):
        return err
    return str(err or "").strip().lower() == "true"


def _is_media_playing(player: dict | None) -> bool:
    return isinstance(player, dict) and player.get("state") == "play" and not _player_has_error(player)


def _expected_state_label(act: str, expected_app_id: str, expect_playback: bool) -> str:
    if act == "off":
        return "power-mode!=PowerOn"
    if act == "on":
        return "power-mode=PowerOn"
    if act == "spotify" and expect_playback:
        return f"power-mode=PowerOn, app={expected_app_id}, player=play, error=false"
    if act in ("youtube", "show"):
        return f"power-mode=PowerOn, app={expected_app_id}, error=false"
    return f"power-mode=PowerOn, app={expected_app_id}"


def _check_tv_run_once(act: str, expected_app_id: str, expect_playback: bool) -> tuple[bool, str, str]:
    """Query Roku ECP once (outside ECP_LOCK) and return (ok, reason, observed)."""
    info = get_device_info()
    power_mode = str(info.get("power-mode", "") or "")
    if act == "off":
        observed = f"power-mode={power_mode or 'unknown'}"
        if power_mode != "PowerOn":
            return True, "", observed
        return False, "TV remained PowerOn after PowerOff", observed
    if act == "on":
        observed = f"power-mode={power_mode or 'unknown'}"
        if power_mode == "PowerOn":
            return True, "", observed
        return False, f"TV power-mode is '{power_mode or 'unknown'}' instead of 'PowerOn'", observed
    if power_mode != "PowerOn":
        return (
            False,
            f"TV power-mode is '{power_mode or 'unknown'}' instead of 'PowerOn'",
            f"power-mode={power_mode or 'unknown'}",
        )
    active = get_active_app()
    active_id = str(active.get("id", "") or "")
    active_name = str(active.get("name", "") or "")
    if not expected_app_id:
        return False, "Missing expected Roku app ID", f"power-mode={power_mode}, app={active_id or 'none'}"
    if active_id != expected_app_id:
        app_desc = f"{active_id or 'none'} ({active_name})" if active_name else (active_id or "none")
        return (
            False,
            f"Active app is {app_desc}, expected {expected_app_id}",
            f"power-mode={power_mode}, app={active_id or 'none'}",
        )
    if act == "app" or (act == "spotify" and not expect_playback):
        return True, "", f"power-mode={power_mode}, app={active_id}"
    player = get_media_player()
    player_state = str(player.get("state", "close") or "close")
    has_err = _player_has_error(player)
    observed = f"power-mode={power_mode}, app={active_id}, player={player_state}, error={str(has_err).lower()}"
    if has_err:
        return False, f"Media player reported error in app {expected_app_id}", observed
    if act == "spotify" and player_state != "play":
        return (
            False,
            f"Spotify playback unconfirmed (player state '{player_state}', expected 'play')",
            observed,
        )
    return True, "", observed


def verify_tv_run(
    action: str,
    *,
    expected_app_id: str = "",
    expect_playback: bool = False,
    timeout_s: float | None = None,
    interval_s: float | None = None,
) -> dict:
    """Poll Roku ECP outside ECP_LOCK to verify post-run TV state within bounded timeout."""
    act = action.strip().lower()
    if act not in ("off", "on", "spotify", "youtube", "show", "app"):
        raise ValueError(f"Unknown action: {action}")
    if not expected_app_id:
        if act == "spotify":
            expected_app_id = "22297"
        elif act == "youtube":
            expected_app_id = "837"
    expected_desc = _expected_state_label(act, expected_app_id, expect_playback)
    timeout = max(0.0, float(RUN_VERIFY_TIMEOUT_S if timeout_s is None else timeout_s))
    interval = max(0.0, float(RUN_VERIFY_INTERVAL_S if interval_s is None else interval_s))
    deadline = time.monotonic() + timeout
    max_polls = 1 if timeout <= 0 else (int(math.ceil(timeout / interval)) + 1 if interval > 0 else 16)
    last_reason = "Verification timed out"
    last_observed = "unknown"

    for attempt in range(max_polls):
        try:
            ok, reason, observed = _check_tv_run_once(act, expected_app_id, expect_playback)
            if ok:
                return {
                    "ok": True,
                    "reason": "",
                    "expected": expected_desc,
                    "observed": observed,
                }
            last_reason = reason
            last_observed = observed
        except (OSError, RuntimeError, http.client.HTTPException, ET.ParseError) as exc:
            err_msg = _safe_err_text(str(exc), "Roku ECP query failed")
            last_reason = f"ECP error: {err_msg}"
            last_observed = f"ecp_error={err_msg}"
        if attempt + 1 >= max_polls:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if interval > 0:
            time.sleep(min(interval, remaining))

    return {
        "ok": False,
        "reason": last_reason,
        "expected": expected_desc,
        "observed": last_observed,
    }


def _verify_action_run(action: str, target: str = "", picked: str = "") -> dict:
    act = action.strip().lower()
    expected_app_id = _resolve_expected_app_id(act, target, picked)
    expect_playback = act == "spotify" and bool(target.strip())
    return verify_tv_run(
        act,
        expected_app_id=expected_app_id,
        expect_playback=expect_playback,
    )


def _run_verify_outcome(base_msg: str, ver: dict, details: dict) -> tuple[bool, str, dict, dict]:
    verified = bool(ver.get("ok"))
    merged_details = dict(details)
    merged_details["verified"] = verified
    if ver.get("expected"):
        merged_details["expected"] = str(ver["expected"])
    if ver.get("observed"):
        merged_details["observed"] = str(ver["observed"])
    if verified:
        return True, base_msg, merged_details, {"verified": True}
    reason = str(ver.get("reason") or "Post-run verification failed")
    merged_details["verify_reason"] = reason
    exp = str(ver.get("expected") or "")
    obs = str(ver.get("observed") or "")
    verify_error = f"{reason} (expected {exp}, observed {obs})" if (exp or obs) else reason
    return (
        False,
        f"{base_msg} — Verification failed: {verify_error}",
        merged_details,
        {"verified": False, "verify_error": verify_error},
    )


def execute_action(
    action: str,
    target: str = "",
    volume: int | None = None,
    verify: bool = False,
    shuffle: bool = False,
    last_item: str = "",
) -> tuple[str, str]:
    """Execute a TV action and return (message, picked_item_id)."""
    act = action.strip().lower()
    if act not in ("off", "on", "spotify", "youtube", "show", "app"):
        raise ValueError(f"Unknown action: {action}")
    if act != "off" and volume is not None:
        volume = parse_volume(volume)
    with ECP_LOCK:
        if act == "off":
            ecp_post("/keypress/PowerOff")
            return "Sent PowerOff", ""
        woke_up = bool(ensure_power_on())
        woke_at = time.monotonic() if woke_up else None
        if act == "on":
            if volume is not None:
                _wait_for_post_wake_audio(woke_at)
                set_volume_normalized(volume)
            return "TV powered on" + (f" (volume {volume})" if volume is not None else ""), ""
        if act == "spotify":
            uri = parse_spotify_target(target) if target else ""
            is_context = uri.startswith((
                "spotify:playlist:",
                "spotify:album:",
                "spotify:artist:",
                "spotify:show:",
            ))
            fallback_path = (
                f"/launch/22297?contentId={urllib.parse.quote(uri, safe='')}&mediaType=music"
                if uri
                else "/launch/22297"
            )
            if is_context:
                status = get_spotify_status()
                can_connect = status["connected"] and status["product"] in ("", "premium")
                if can_connect:
                    ecp_post("/launch/22297")
                    vol_err = _apply_post_launch_volume("spotify", volume, woke_at)
                    try:
                        msg, picked, _dev_id = _play_spotify_connect_context(
                            uri,
                            shuffle=shuffle,
                            last_item=last_item,
                        )
                        if verify:
                            for attempt in range(2):
                                for _ in range(15):
                                    time.sleep(1.0)
                                    try:
                                        if _is_media_playing(get_media_player()):
                                            return _with_volume_note(msg, vol_err), picked
                                    except (OSError, RuntimeError, http.client.HTTPException, ET.ParseError):
                                        continue
                                if attempt == 0:
                                    msg, picked, _dev_id = _play_spotify_connect_context(
                                        uri,
                                        shuffle=shuffle,
                                        last_item=last_item,
                                    )
                            return _with_volume_note(f"{msg} (playback unconfirmed)", vol_err), picked
                        return _with_volume_note(msg, vol_err), picked
                    except (
                        SpotifyAuthError,
                        SpotifyAPIError,
                        SpotifyDeviceNotFoundError,
                        OSError,
                        ValueError,
                        json.JSONDecodeError,
                    ) as exc:
                        if isinstance(exc, SpotifyAPIError) and exc.reason == "PREMIUM_REQUIRED":
                            with SPOTIFY_LOCK:
                                cfg = _load_spotify_cfg()
                                cfg["product"] = "free"
                                cfg["last_error"] = "Spotify Premium is required for Spotify Connect playback"
                                save_json(SPOTIFY_FILE, cfg)
                        record_event(
                            "spotify:connect",
                            f"Spotify Connect fallback for {uri}: {_safe_spotify_err_text(str(exc))}",
                            ok=True,
                            level="warn",
                            category="media",
                            details={"uri": uri, "shuffle": shuffle, "reason": _safe_spotify_err_text(str(exc))},
                        )
                        ecp_post(fallback_path)
                        if verify:
                            for attempt in range(2):
                                for _ in range(15):
                                    time.sleep(1.0)
                                    try:
                                        if _is_media_playing(get_media_player()):
                                            return _with_volume_note(f"Spotify playing {uri} (Connect fallback)", vol_err), uri
                                    except (OSError, RuntimeError, http.client.HTTPException, ET.ParseError):
                                        continue
                                if attempt == 0:
                                    ecp_post(fallback_path)
                            return _with_volume_note(
                                f"Launched Spotify ({uri}; Connect fallback, playback unconfirmed)",
                                vol_err,
                            ), uri
                        return _with_volume_note(f"Launched Spotify ({uri}; Connect fallback)", vol_err), uri

                if not status["connected"]:
                    reason = status["last_error"] or "Spotify Connect not linked"
                else:
                    reason = f"Spotify account product '{status['product']}' is not Premium"
                record_event(
                    "spotify:connect",
                    f"Spotify Connect unavailable ({reason}); launching full URI {uri}",
                    ok=True,
                    level="warn",
                    category="media",
                    details={"uri": uri, "shuffle": shuffle, "reason": reason},
                )

            ecp_post(fallback_path)
            vol_err = _apply_post_launch_volume("spotify", volume, woke_at)
            if verify and uri:
                for attempt in range(2):
                    for _ in range(15):
                        time.sleep(1.0)
                        try:
                            if _is_media_playing(get_media_player()):
                                return _with_volume_note(f"Spotify playing {uri}", vol_err), uri
                        except (OSError, RuntimeError, http.client.HTTPException, ET.ParseError):
                            continue
                    if attempt == 0:
                        ecp_post(fallback_path)
                return _with_volume_note(f"Launched Spotify ({uri}; playback unconfirmed)", vol_err), uri
            base = f"Launched Spotify ({uri})" if uri else "Launched Spotify"
            return _with_volume_note(base, vol_err), uri
        if act == "youtube":
            vid = parse_youtube_target(target, shuffle=shuffle, last_vid=last_item) if target else ""
            path = f"/launch/837?contentId={urllib.parse.quote(vid, safe='')}" if vid else "/launch/837"
            ecp_post(path)
            vol_err = _apply_post_launch_volume("youtube", volume, woke_at)
            base = f"Launched YouTube ({vid})" if vid else "Launched YouTube"
            return _with_volume_note(base, vol_err), vid
        if act == "show":
            info = parse_show_target(target)
            page_meta = resolve_show_page_meta(info, target)
            media_type = (page_meta or {}).get("media_type") or info["media_type"]
            content_id = (
                (page_meta or {}).get("roku_content_id")
                if info["provider"] in ("prime", "roku", "rokuchannel")
                else ""
            ) or info["content_id"]
            path = (
                f"/launch/{urllib.parse.quote(info['app_id'], safe='.')}"
                f"?contentId={urllib.parse.quote(content_id, safe='')}"
                f"&mediaType={urllib.parse.quote(media_type, safe='')}"
            )
            ecp_post(path)
            vol_err = _apply_post_launch_volume("show", volume, woke_at)
            return _with_volume_note(f"Launched {info['provider_name']} ({content_id})", vol_err), content_id
        app_id, app_name = resolve_app_id(target)
        ecp_post(f"/launch/{urllib.parse.quote(app_id, safe='.')}")
        vol_err = _apply_post_launch_volume("app", volume, woke_at)
        return _with_volume_note(f"Launched {app_name} ({app_id})", vol_err), app_id


def normalize_source(raw: dict, presets: dict | None = None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Each source must be an object")
    raw_pslug = str(raw.get("preset_slug", "") or "").strip()
    preset_slug = slugify(raw_pslug) if raw_pslug else ""
    preset_name = str(raw.get("preset_name", "") or "").strip()
    action = str(raw.get("action", "")).strip().lower()
    target = str(raw.get("target", "")).strip()
    if preset_slug:
        preset = (presets or {}).get(preset_slug)
        if preset is None and (not action or (action not in ("on", "off") and not target)):
            raise ValueError(f"Preset not found: {preset_slug}")
        if preset is not None:
            if not action:
                action = str(preset.get("action", "")).strip().lower()
            if not target:
                target = str(preset.get("target", "")).strip()
            if not preset_name:
                preset_name = str(preset.get("name", "")).strip()
    if action not in VALID_ALARM_ACTIONS:
        raise ValueError(f"Invalid source action: {action!r}")
    if action == "spotify" and target:
        target = parse_spotify_target(target)
    elif action == "youtube" and target:
        parse_youtube_descriptor(target)
    elif action == "show":
        parse_show_target(target)
    elif action == "app" and not target:
        raise ValueError("App source requires a target app ID or name")
    shuffle = bool(raw.get("shuffle", False)) if action in ("spotify", "youtube") else False
    src: dict = {"action": action, "target": target, "shuffle": shuffle}
    if preset_slug:
        src["preset_slug"] = preset_slug
    if preset_name:
        src["preset_name"] = clean_name(preset_name[:MAX_NAME_LEN])
    return attach_meta(src)


def normalize_alarm_sources(body: dict, presets: dict | None = None) -> list[dict]:
    if "sources" in body and body["sources"] is not None:
        raw_list = body["sources"]
        if not isinstance(raw_list, list) or not raw_list:
            raise ValueError("Provide at least one alarm source")
        if len(raw_list) > MAX_SOURCES_PER_ALARM:
            raise ValueError(f"At most {MAX_SOURCES_PER_ALARM} sources per alarm")
        return [normalize_source(item, presets=presets) for item in raw_list]
    return [normalize_source({
        "action": body.get("action", ""),
        "target": body.get("target", ""),
        "shuffle": body.get("shuffle", False),
        "preset_slug": body.get("preset_slug", ""),
        "preset_name": body.get("preset_name", ""),
    }, presets=presets)]


def hydrate_alarm(alarm: dict) -> dict:
    """Ensure legacy single-source alarms expose a normalized sources list."""
    a = dict(alarm)
    if not a.get("sources"):
        a["sources"] = [{
            "action": a.get("action", "on"),
            "target": a.get("target", ""),
            "shuffle": bool(a.get("shuffle", False)),
        }]
    a.setdefault("source_mode", "shuffle")
    first = a["sources"][0]
    a["action"] = first["action"]
    a["target"] = first.get("target", "")
    a["shuffle"] = bool(first.get("shuffle", False))
    return a


def pick_alarm_source(alarm: dict) -> tuple[int, dict]:
    sources = hydrate_alarm(alarm)["sources"]
    if len(sources) == 1:
        return 0, sources[0]
    last_idx = alarm.get("last_source_index")
    mode = alarm.get("source_mode", "shuffle")
    if mode == "sequence":
        idx = 0 if not isinstance(last_idx, int) else (last_idx + 1) % len(sources)
        return idx, sources[idx]
    candidates = [i for i in range(len(sources)) if i != last_idx] or list(range(len(sources)))
    idx = random.choice(candidates)
    return idx, sources[idx]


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


def format_time_12h(hhmm: str) -> str:
    hh, mm = parse_time_hhmm(hhmm)
    return f"{hh % 12 or 12}:{mm:02d} {'AM' if hh < 12 else 'PM'}"


def format_next_trigger(nxt: dt.datetime | None, ref: dt.datetime) -> str:
    if nxt is None:
        return ""
    day_diff = (nxt.date() - ref.date()).days
    t_str = format_time_12h(nxt.strftime("%H:%M"))
    if day_diff == 0:
        return f"Today {t_str}"
    if day_diff == 1:
        return f"Tomorrow {t_str}"
    return f"{nxt.strftime('%a')} {t_str}"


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
        changed = False
        for slug in sorted(alarms):
            a = hydrate_alarm(alarms[slug])
            for src in a["sources"]:
                had_meta = bool(src.get("title") and src.get("thumbnail"))
                attach_meta(src)
                if not had_meta and src.get("title"):
                    changed = True
            a["title"] = a["sources"][0].get("title", "")
            a["thumbnail"] = a["sources"][0].get("thumbnail", "")
            nxt = next_alarm_datetime(a, now)
            a["time_12h"] = format_time_12h(a["time"])
            a["next_trigger"] = format_next_trigger(nxt, now)
            a["next_in_s"] = int((nxt - now).total_seconds()) if nxt else None
            out.append(a)
        if changed:
            for a in out:
                if a["slug"] in alarms:
                    alarms[a["slug"]]["sources"] = a["sources"]
            save_json(ALARMS_FILE, alarms)
        return out


def list_timers() -> list[dict]:
    with STATE_LOCK:
        timers = load_json(TIMERS_FILE, {})
        now = now_local()
        out = []
        for slug in sorted(timers):
            t = attach_meta(dict(timers[slug]))
            fire_dt = dt.datetime.fromisoformat(t["fire_at"])
            t["remaining_s"] = max(0, int((fire_dt - now).total_seconds()))
            out.append(t)
        return out


def list_presets() -> list[dict]:
    with STATE_LOCK:
        presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
        has_any_fav = any("favorite" in p for p in presets.values())
        out = []
        changed = False
        for k in sorted(presets):
            p = dict(presets[k])
            if "favorite" not in p:
                p["favorite"] = (k == "morning-spotify" and not has_any_fav)
                if p["favorite"]:
                    presets[k] = p
                    changed = True
            had_meta = bool(p.get("title") and p.get("thumbnail"))
            attach_meta(p)
            if not had_meta and p.get("title"):
                presets[k] = p
                changed = True
            out.append(p)
        if changed:
            save_json(PRESETS_FILE, presets)
        return out


def _fire_alarm_record(slug: str, source_label: str, *, verify: bool = True) -> tuple[str, dict]:
    t0 = time.monotonic()
    with STATE_LOCK:
        alarms = load_json(ALARMS_FILE, {})
        raw = alarms.get(slug)
        if not raw:
            raise ValueError(f"Alarm not found: {slug}")
        idx, chosen = pick_alarm_source(raw)
        last_items = dict(raw.get("last_items") or {})
        last_item = str(last_items.get(str(idx), ""))
        volume = raw.get("volume")
        total_sources = len(hydrate_alarm(raw)["sources"])
        mode = raw.get("source_mode", "shuffle")

    try:
        msg, picked = execute_action(
            chosen["action"],
            chosen.get("target", ""),
            volume=volume,
            verify=verify,
            shuffle=bool(chosen.get("shuffle", False)),
            last_item=last_item,
        )
    except Exception as exc:
        record_event(
            source_label,
            f"Failed: {exc}",
            ok=False,
            category="alarm",
            duration_ms=round((time.monotonic() - t0) * 1000),
            details={
                "alarm": slug,
                "source_index": idx + 1,
                "total_sources": total_sources,
                "preset": chosen.get("preset_name") or chosen.get("preset_slug") or "",
                "action": chosen.get("action", ""),
                "target": chosen.get("target", ""),
                "error": str(exc),
            },
        )
        raise

    prefix = f"[source {idx + 1}/{total_sources}] " if total_sources > 1 else ""
    full_msg = prefix + msg

    with STATE_LOCK:
        alarms = load_json(ALARMS_FILE, {})
        if slug in alarms:
            alarms[slug]["last_source_index"] = idx
            if picked:
                items = dict(alarms[slug].get("last_items") or {})
                items[str(idx)] = picked
                alarms[slug]["last_items"] = items
            save_json(ALARMS_FILE, alarms)

    ver = _verify_action_run(chosen["action"], chosen.get("target", ""), picked)
    ev_ok, ev_msg, details, resp_extra = _run_verify_outcome(
        full_msg,
        ver,
        {
            "alarm": slug,
            "source": f"{idx + 1}/{total_sources} ({mode})",
            "preset": chosen.get("preset_name") or chosen.get("preset_slug") or "",
            "action": chosen.get("action", ""),
            "target": chosen.get("target", ""),
            "picked_id": picked,
            "volume": volume,
        },
    )
    record_event(
        source_label,
        ev_msg,
        ok=ev_ok,
        category="alarm",
        duration_ms=round((time.monotonic() - t0) * 1000),
        details=details,
    )
    return full_msg, resp_extra


def fire_alarm_record(slug: str, source_label: str, *, verify: bool = True) -> str:
    msg, _ = _fire_alarm_record(slug, source_label, verify=verify)
    return msg


def run_background_alarm(slug: str, name: str) -> threading.Thread:
    def _worker():
        try:
            fire_alarm_record(slug, f"alarm:{name}", verify=True)
        except Exception:
            pass
    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    return th


def run_background_timer(timer: dict) -> threading.Thread:
    def _worker():
        t0 = time.monotonic()
        try:
            msg, picked = execute_action(
                timer["action"],
                timer.get("target", ""),
                volume=timer.get("volume"),
                verify=True,
                shuffle=bool(timer.get("shuffle", False)),
            )
            ver = _verify_action_run(timer["action"], timer.get("target", ""), picked)
            ev_ok, ev_msg, details, _ = _run_verify_outcome(
                msg,
                ver,
                {
                    "timer": timer.get("slug", ""),
                    "action": timer.get("action", ""),
                    "target": timer.get("target", ""),
                    "picked_id": picked,
                    "volume": timer.get("volume"),
                },
            )
            record_event(
                f"timer:{timer['name']}",
                ev_msg,
                ok=ev_ok,
                category="timer",
                duration_ms=round((time.monotonic() - t0) * 1000),
                details=details,
            )
        except Exception as exc:
            record_event(
                f"timer:{timer['name']}",
                f"Failed: {exc}",
                ok=False,
                category="timer",
                duration_ms=round((time.monotonic() - t0) * 1000),
                details={
                    "timer": timer.get("slug", ""),
                    "action": timer.get("action", ""),
                    "target": timer.get("target", ""),
                    "error": str(exc),
                },
            )
    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    return th


def scheduler_loop() -> None:
    while True:
        try:
            now = now_local()
            minute_key = now.strftime("%Y-%m-%d %H:%M")
            weekday_name = WEEKDAYS[now.weekday()]
            hhmm = now.strftime("%H:%M")

            due_alarms: list[tuple[str, str]] = []
            due_timers: list[dict] = []

            with STATE_LOCK:
                alarms = load_json(ALARMS_FILE, {})
                alarms_changed = False
                for slug, a in alarms.items():
                    if not a.get("enabled", True) or a.get("last_fired_minute") == minute_key or a.get("time") != hhmm:
                        continue
                    norm_days, day_list = normalize_days(a["days"])
                    if norm_days == "once" or weekday_name in day_list:
                        a["last_fired_minute"] = minute_key
                        if norm_days == "once":
                            a["enabled"] = False
                        alarms_changed = True
                        due_alarms.append((slug, a["name"]))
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

            for slug, name in due_alarms:
                run_background_alarm(slug, name)
            for t in due_timers:
                run_background_timer(t)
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

    def _send_redirect(self, location: str, status: int = HTTPStatus.SEE_OTHER) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.end_headers()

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
                    raw_events = load_json(EVENTS_FILE, [])
                events = [_normalize_event_entry(ev) for ev in raw_events[:50]]
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "time": now_local().strftime("%Y-%m-%d %H:%M:%S %Z"),
                    "iso_time": now_local().isoformat(timespec="seconds"),
                    "tv": tv,
                    "apps": apps,
                    "alarms": list_alarms(),
                    "timers": list_timers(),
                    "presets": list_presets(),
                    "spotify": get_spotify_status(headers=self.headers),
                    "events": events,
                    "log_count": len(raw_events),
                }, head_only=head_only)
                return
            if path == "/api/spotify/status":
                status = get_spotify_status(headers=self.headers)
                self._send_json(HTTPStatus.OK, {"ok": True, **status}, head_only=head_only)
                return
            if path == "/api/spotify/devices":
                devices = list_spotify_devices()
                self._send_json(HTTPStatus.OK, {"ok": True, "devices": devices}, head_only=head_only)
                return
            if path == "/api/spotify/callback":
                if head_only:
                    self._send_redirect("/#media")
                    return
                ok_auth, info = complete_spotify_callback(qs)
                if ok_auth:
                    record_event(
                        "spotify:auth",
                        f"Connected Spotify ({info})",
                        ok=True,
                        category="system",
                        method="GET",
                        path="/api/spotify/callback",
                        details={"account_name": info},
                    )
                    self._send_redirect("/?spotify=connected#media")
                else:
                    record_event(
                        "spotify:auth",
                        info,
                        ok=False,
                        category="system",
                        method="GET",
                        path="/api/spotify/callback",
                        details={"error": info},
                    )
                    self._send_redirect(f"/?spotify_error={urllib.parse.quote(info, safe='')}#media")
                return
            if path == "/api/spotify":
                status = disconnect_spotify(headers=self.headers)
                record_event(
                    "spotify:auth",
                    "Disconnected Spotify",
                    category="system",
                    method="DELETE",
                    path=path,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "spotify": status, "message": "Disconnected Spotify"})
                return
            if path == "/api/logs":
                with STATE_LOCK:
                    all_logs = [_normalize_event_entry(ev) for ev in load_json(EVENTS_FILE, [])]
                counts = {"all": len(all_logs), "error": sum(1 for ev in all_logs if not ev["ok"])}
                for cat in VALID_LOG_CATEGORIES:
                    counts[cat] = sum(1 for ev in all_logs if ev["category"] == cat)
                cat_f = (qs.get("category", [""])[0] or "").strip().lower()
                lvl_f = (qs.get("level", [""])[0] or "").strip().lower()
                q_f = (qs.get("q", [""])[0] or "").strip().lower()
                try:
                    limit = max(1, min(MAX_EVENTS, int(qs.get("limit", [str(MAX_EVENTS)])[0])))
                except ValueError:
                    limit = MAX_EVENTS
                filtered = all_logs
                if cat_f and cat_f != "all":
                    filtered = [ev for ev in filtered if ev["category"] == cat_f]
                if lvl_f == "error":
                    filtered = [ev for ev in filtered if not ev["ok"] or ev["level"] == "error"]
                elif lvl_f and lvl_f != "all":
                    filtered = [ev for ev in filtered if ev["level"] == lvl_f]
                if q_f:
                    filtered = [
                        ev for ev in filtered
                        if q_f in ev["source"].lower()
                        or q_f in ev["message"].lower()
                        or q_f in ev["path"].lower()
                        or q_f in json.dumps(ev["details"] or {}).lower()
                    ]
                self._send_json(HTTPStatus.OK, {
                    "ok": True,
                    "logs": filtered[:limit],
                    "total": len(all_logs),
                    "counts": counts,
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
            if path == "/api/preview":
                tgt = qs.get("target", [""])[0]
                act = (qs.get("action", [""])[0] or "").strip().lower()
                if not act or act == "auto":
                    act = detect_media_action(tgt)
                hint_name = qs.get("name", [""])[0]
                meta = resolve_media_preview(act, tgt, hint_name=hint_name)
                if not meta:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Preview unavailable"}, head_only=head_only)
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "preview": meta, "detected_action": act}, head_only=head_only)
                return
            if m_icon := re.fullmatch(r"/api/app-icon/([^/]+)", path):
                try:
                    ctype, raw_icon = get_app_icon(urllib.parse.unquote(m_icon.group(1)))
                except (ValueError, RuntimeError, OSError):
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "App icon unavailable"}, head_only=head_only)
                    return
                self._send_bytes(HTTPStatus.OK, ctype, raw_icon, head_only=head_only)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"}, head_only=head_only)
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}, head_only=head_only)

    def do_GET(self) -> None:
        self._serve_get(head_only=False)

    def do_HEAD(self) -> None:
        self._serve_get(head_only=True)

    def _post_power(self, body: dict) -> dict:
        t0 = time.monotonic()
        act = str(body.get("action", "")).strip().lower()
        if act not in ("on", "off"):
            raise ValueError("action must be 'on' or 'off'")
        msg, _ = execute_action(act)
        ver = _verify_action_run(act)
        ev_ok, ev_msg, details, resp_extra = _run_verify_outcome(msg, ver, {"action": act})
        record_event(
            "remote:power",
            ev_msg,
            ok=ev_ok,
            category="remote",
            method="POST",
            path="/api/power",
            duration_ms=round((time.monotonic() - t0) * 1000),
            details=details,
        )
        return {"ok": True, "message": msg, **resp_extra}

    def _post_key(self, body: dict) -> dict:
        t0 = time.monotonic()
        key = str(body.get("key", ""))
        count = int(body.get("count", 1))
        with ECP_LOCK:
            sent = send_key(key, count=count)
        msg = f"Sent {sent}" + (f" x{count}" if count > 1 else "")
        record_event("remote:key", msg, category="remote", method="POST", path="/api/key", duration_ms=round((time.monotonic() - t0) * 1000), details={"key": sent, "count": count})
        return {"ok": True, "key": sent, "count": count, "message": msg}

    def _post_type(self, body: dict) -> dict:
        t0 = time.monotonic()
        text = str(body.get("text", ""))
        if not text:
            raise ValueError("Enter text to send to the TV")
        with ECP_LOCK:
            send_text(text)
        msg = f"Typed: {text}"
        record_event("remote:type", msg, category="remote", method="POST", path="/api/type", duration_ms=round((time.monotonic() - t0) * 1000), details={"length": len(text), "preview": text[:60]})
        return {"ok": True, "message": msg}

    def _post_search(self, body: dict) -> dict:
        t0 = time.monotonic()
        kw = str(body.get("keyword", "")).strip()
        if not kw:
            raise ValueError("Enter a search query")
        if len(kw) > MAX_TEXT_LEN:
            raise ValueError(f"Search query must be at most {MAX_TEXT_LEN} characters")
        if any(ord(ch) < 32 for ch in kw):
            raise ValueError("Search query cannot contain control characters")
        with ECP_LOCK:
            ensure_power_on()
            ecp_post(f"/search/browse?keyword={urllib.parse.quote(kw, safe='')}&launch=true")
        msg = f"Searching TV for '{kw}'"
        record_event("remote:search", msg, category="remote", method="POST", path="/api/search", duration_ms=round((time.monotonic() - t0) * 1000), details={"keyword": kw})
        return {"ok": True, "message": msg}

    def _post_volume(self, body: dict) -> dict:
        t0 = time.monotonic()
        mode = str(body.get("mode", "")).strip().lower()
        val = body.get("value")
        with ECP_LOCK:
            if mode == "mute":
                send_key("VolumeMute")
                msg = "Toggled mute"
            elif mode in ("up", "down"):
                steps = max(1, min(int(val) if val is not None else 1, 50))
                send_key("VolumeUp" if mode == "up" else "VolumeDown", count=steps)
                msg = f"Volume {mode} x{steps}"
            elif mode == "set":
                if val is None or val == "":
                    raise ValueError("Volume level is required")
                lvl = parse_volume(val)
                set_volume_normalized(lvl)
                msg = f"Volume set to {lvl}"
            else:
                raise ValueError("mode must be up, down, mute, or set")
        record_event("remote:volume", msg, category="remote", method="POST", path="/api/volume", duration_ms=round((time.monotonic() - t0) * 1000), details={"mode": mode, "value": val if isinstance(val, (int, float, str)) else None})
        return {"ok": True, "message": msg}

    def _post_play(self, body: dict) -> dict:
        target = str(body.get("target", "")).strip()
        if not target:
            raise ValueError("Enter a URL, URI, or app name to play")
        action = str(body.get("action", "")).strip().lower()
        if not action or action == "auto":
            action = detect_media_action(target)
        if action not in VALID_PRESET_ACTIONS:
            raise ValueError("Media type must be spotify, youtube, show, or app")
        return self._post_media(action, body)

    def _post_media(self, action: str, body: dict) -> dict:
        t0 = time.monotonic()
        target = str(body.get("target", "")).strip()
        if action == "app" and not target:
            raise ValueError("Select an app or input to launch")
        vol = parse_optional_volume(body.get("volume"))
        shuffle = bool(body.get("shuffle", False))
        msg, picked = execute_action(
            action,
            target,
            volume=vol,
            verify=bool(body.get("verify")),
            shuffle=shuffle,
        )
        ver = _verify_action_run(action, target, picked)
        ev_ok, ev_msg, details, resp_extra = _run_verify_outcome(
            msg,
            ver,
            {"action": action, "target": target, "picked_id": picked, "volume": vol, "shuffle": shuffle},
        )
        record_event(
            action,
            ev_msg,
            ok=ev_ok,
            category="media",
            method="POST",
            path=f"/api/{action}",
            duration_ms=round((time.monotonic() - t0) * 1000),
            details=details,
        )
        return {"ok": True, "message": msg, **resp_extra}

    def _post_alarm(self, body: dict) -> dict:
        t0 = time.monotonic()
        name = clean_name(str(body.get("name", "")))
        slug = slugify(name)
        hh, mm = parse_time_hhmm(str(body.get("time", "")))
        norm_time = f"{hh:02d}:{mm:02d}"
        norm_days, _ = normalize_days(str(body.get("days", "daily")))
        with STATE_LOCK:
            presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
        sources = normalize_alarm_sources(body, presets=presets)
        source_mode = str(body.get("source_mode", "shuffle")).strip().lower()
        if source_mode not in VALID_SOURCE_MODES:
            raise ValueError("source_mode must be 'shuffle' or 'sequence'")
        volume = parse_optional_volume(body.get("volume"))
        first = sources[0]
        alarm = {
            "name": name,
            "slug": slug,
            "time": norm_time,
            "days": norm_days,
            "action": first["action"],
            "target": first["target"],
            "shuffle": first["shuffle"],
            "sources": sources,
            "source_mode": source_mode,
            "volume": volume,
            "enabled": bool(body.get("enabled", True)),
            "last_fired_minute": "",
            "last_source_index": None,
            "last_items": {},
            "created_at": now_local().isoformat(timespec="seconds"),
        }
        with STATE_LOCK:
            alarms = load_json(ALARMS_FILE, {})
            if slug not in alarms and len(alarms) >= MAX_ALARMS:
                raise ValueError(f"Maximum of {MAX_ALARMS} alarms reached")
            alarms[slug] = alarm
            save_json(ALARMS_FILE, alarms)
        nxt = next_alarm_datetime(alarm)
        now = now_local()
        alarm["time_12h"] = format_time_12h(norm_time)
        alarm["next_trigger"] = format_next_trigger(nxt, now)
        src_note = f", {len(sources)} sources ({source_mode})" if len(sources) > 1 else ""
        friendly_t = alarm["time_12h"]
        record_event(
            "alarm",
            f"Saved '{name}' ({norm_days} @ {friendly_t}{src_note})",
            category="alarm",
            method="POST",
            path="/api/alarms",
            duration_ms=round((time.monotonic() - t0) * 1000),
            details={"slug": slug, "days": norm_days, "time": friendly_t, "sources": len(sources), "source_mode": source_mode, "volume": volume},
        )
        return {"ok": True, "alarm": alarm, "message": f"Saved alarm '{name}' ({norm_days} @ {friendly_t}{src_note})"}

    def _post_timer(self, body: dict) -> dict:
        t0 = time.monotonic()
        name = clean_name(str(body.get("name", "")), default="timer")
        slug = slugify(name)
        secs = parse_duration_seconds(str(body.get("duration", "")))
        action = str(body.get("action", "off")).strip().lower()
        if action not in VALID_ALARM_ACTIONS:
            raise ValueError("Select a valid timer action")
        target = str(body.get("target", "")).strip()
        if action == "spotify" and target:
            target = parse_spotify_target(target)
        elif action == "youtube" and target:
            parse_youtube_descriptor(target)
        elif action == "show":
            parse_show_target(target)
        volume = parse_optional_volume(body.get("volume"))
        fire_dt = now_local() + dt.timedelta(seconds=secs)
        timer = attach_meta({
            "name": name,
            "slug": slug,
            "fire_at": fire_dt.isoformat(timespec="seconds"),
            "action": action,
            "target": target,
            "shuffle": bool(body.get("shuffle", False)) if action in ("spotify", "youtube") else False,
            "volume": volume,
            "created_at": now_local().isoformat(timespec="seconds"),
        })
        with STATE_LOCK:
            timers = load_json(TIMERS_FILE, {})
            if slug not in timers and len(timers) >= MAX_TIMERS:
                raise ValueError(f"Maximum of {MAX_TIMERS} timers reached")
            timers[slug] = timer
            save_json(TIMERS_FILE, timers)
        record_event(
            "timer",
            f"Set '{name}' -> {action} at {fire_dt.strftime('%H:%M:%S')}",
            category="timer",
            method="POST",
            path="/api/timers",
            duration_ms=round((time.monotonic() - t0) * 1000),
            details={"slug": slug, "action": action, "target": target, "duration_s": secs, "volume": volume},
        )
        return {"ok": True, "timer": timer, "message": f"Timer '{name}' set for {fire_dt.strftime('%H:%M:%S')} ({action})"}

    @staticmethod
    def _derive_preset_name(raw_name: str, action: str, target: str, meta: dict | None, show_info: dict | None = None) -> str:
        derived = raw_name.strip()
        if not derived:
            derived = ((meta or {}).get("title") or "").strip()
            if not derived and show_info:
                derived = show_info["slug_title"] or show_info["provider_name"]
            if not derived and action == "app":
                try:
                    _, derived = resolve_app_id(target)
                except (ValueError, OSError, RuntimeError, ET.ParseError):
                    derived = target
            if not derived:
                derived = f"{action.title()} {target[-12:]}"
        return clean_name(derived[:MAX_NAME_LEN])

    def _post_preset(self, body: dict) -> dict:
        t0 = time.monotonic()
        target = str(body.get("target", "")).strip()
        if not target:
            raise ValueError("Enter a URL, URI, or app ID")
        action = str(body.get("action", "")).strip().lower()
        if not action or action == "auto":
            action = detect_media_action(target)
        if action not in VALID_PRESET_ACTIONS:
            raise ValueError("Preset type must be spotify, youtube, show, or app")
        show_info = None
        if action == "spotify":
            target = parse_spotify_target(target)
        elif action == "youtube":
            parse_youtube_descriptor(target)
        elif action == "show":
            show_info = parse_show_target(target)

        raw_name = str(body.get("name", "")).strip()
        try:
            meta = resolve_media_preview(action, target, hint_name=raw_name)
        except ValueError:
            meta = None

        name = self._derive_preset_name(raw_name, action, target, meta, show_info)
        slug = slugify(name)
        preset = {
            "name": name,
            "slug": slug,
            "action": action,
            "target": target,
            "shuffle": bool(body.get("shuffle", False)) if action in ("spotify", "youtube") else False,
            "favorite": bool(body.get("favorite", False)),
            "volume": parse_optional_volume(body.get("volume")),
        }
        if meta:
            preset["title"] = meta["title"]
            preset["author"] = meta["author"]
            preset["thumbnail"] = meta["thumbnail"]
            preset["kind"] = meta["kind"]
        with STATE_LOCK:
            presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
            if slug not in presets and len(presets) >= MAX_PRESETS:
                raise ValueError(f"Maximum of {MAX_PRESETS} presets reached")
            presets[slug] = preset
            save_json(PRESETS_FILE, presets)
        record_event(
            f"preset:{name}",
            f"Saved preset '{name}'",
            category="preset",
            method="POST",
            path="/api/presets",
            duration_ms=round((time.monotonic() - t0) * 1000),
            details={"slug": slug, "action": action, "target": target, "favorite": preset["favorite"], "shuffle": preset["shuffle"], "volume": preset["volume"]},
        )
        return {"ok": True, "preset": preset, "message": f"Saved preset '{name}'"}

    def _post_spotify_auth_start(self, body: dict) -> dict:
        t0 = time.monotonic()
        raw_cid = body.get("client_id")
        if raw_cid is not None and not str(raw_cid).strip():
            raise ValueError("Spotify Client ID must be a non-empty alphanumeric string")
        auth_url, redirect_uri = start_spotify_auth(str(raw_cid or ""), headers=self.headers)
        record_event(
            "spotify:auth",
            "Started Spotify authorization",
            category="system",
            method="POST",
            path="/api/spotify/auth/start",
            duration_ms=round((time.monotonic() - t0) * 1000),
        )
        return {"ok": True, "authorize_url": auth_url, "redirect_uri": redirect_uri}

    def _post_spotify_disconnect(self, _body: dict) -> dict:
        t0 = time.monotonic()
        status = disconnect_spotify(headers=self.headers)
        record_event(
            "spotify:auth",
            "Disconnected Spotify",
            category="system",
            method="POST",
            path="/api/spotify/disconnect",
            duration_ms=round((time.monotonic() - t0) * 1000),
        )
        return {"ok": True, "spotify": status, "message": "Disconnected Spotify"}

    def do_POST(self) -> None:
        t0 = time.monotonic()
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            body = self._read_json()
            handlers = {
                "/api/power": self._post_power,
                "/api/key": self._post_key,
                "/api/type": self._post_type,
                "/api/search": self._post_search,
                "/api/volume": self._post_volume,
                "/api/play": self._post_play,
                "/api/app": lambda b: self._post_media("app", b),
                "/api/show": lambda b: self._post_media("show", b),
                "/api/spotify": lambda b: self._post_media("spotify", b),
                "/api/youtube": lambda b: self._post_media("youtube", b),
                "/api/alarms": self._post_alarm,
                "/api/timers": self._post_timer,
                "/api/presets": self._post_preset,
                "/api/spotify/auth/start": self._post_spotify_auth_start,
                "/api/spotify/disconnect": self._post_spotify_disconnect,
            }
            if path in handlers:
                self._send_json(HTTPStatus.OK, handlers[path](body))
                return

            if m_test := re.fullmatch(r"/api/alarms/([^/]+)/test", path):
                slug = slugify(urllib.parse.unquote(m_test.group(1)))
                msg, resp_extra = _fire_alarm_record(slug, f"test:{slug}", verify=True)
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg, **resp_extra})
                return

            if m_prun := re.fullmatch(r"/api/presets/([^/]+)/run", path):
                slug = slugify(urllib.parse.unquote(m_prun.group(1)))
                with STATE_LOCK:
                    p = load_json(PRESETS_FILE, DEFAULT_PRESETS).get(slug)
                if not p:
                    raise ValueError(f"Preset not found: {slug}")
                msg, picked = execute_action(
                    p["action"], p["target"], volume=p.get("volume"),
                    verify=False, shuffle=bool(p.get("shuffle", False)),
                )
                ver = _verify_action_run(p["action"], p["target"], picked)
                ev_ok, ev_msg, details, resp_extra = _run_verify_outcome(
                    msg,
                    ver,
                    {"slug": slug, "action": p["action"], "target": p["target"], "picked_id": picked, "shuffle": bool(p.get("shuffle", False)), "volume": p.get("volume")},
                )
                record_event(
                    f"preset:{p['name']}",
                    ev_msg,
                    ok=ev_ok,
                    category="preset",
                    method="POST",
                    path=path,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                    details=details,
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "message": msg, **resp_extra})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        except PermissionError as exc:
            record_event("http:POST", str(exc), ok=False, category="system", method="POST", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"error": str(exc)})
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
        except Exception as exc:
            record_event("http:POST", str(exc), ok=False, category="system", method="POST", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"error": str(exc)})
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def _patch_preset(self, old_slug: str, body: dict) -> dict:
        with STATE_LOCK:
            presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
            if old_slug not in presets:
                raise ValueError(f"Preset not found: {old_slug}")
            p = dict(presets[old_slug])
            refresh_meta = False
            if "action" in body:
                act = str(body["action"]).strip().lower()
                if act not in VALID_PRESET_ACTIONS:
                    raise ValueError("Preset type must be spotify, youtube, show, or app")
                if p.get("action") != act:
                    p["action"] = act
                    refresh_meta = True
            if "target" in body:
                tgt = str(body["target"]).strip()
                if not tgt:
                    raise ValueError("Enter a URL, URI, or app ID")
                if p["action"] == "spotify":
                    tgt = parse_spotify_target(tgt)
                elif p["action"] == "youtube":
                    parse_youtube_descriptor(tgt)
                elif p["action"] == "show":
                    parse_show_target(tgt)
                if p.get("target") != tgt:
                    p["target"] = tgt
                    refresh_meta = True
            if "favorite" in body:
                p["favorite"] = bool(body["favorite"])
            else:
                p.setdefault("favorite", False)
            if "shuffle" in body:
                p["shuffle"] = bool(body["shuffle"]) if p["action"] in ("spotify", "youtube") else False
            if "volume" in body:
                p["volume"] = parse_optional_volume(body["volume"])
            if "name" in body:
                raw_name = str(body["name"]).strip()
                if raw_name:
                    new_name = clean_name(raw_name[:MAX_NAME_LEN])
                else:
                    show_info = parse_show_target(p["target"]) if p["action"] == "show" else None
                    try:
                        meta = resolve_media_preview(p["action"], p["target"], hint_name="")
                    except ValueError:
                        meta = None
                    new_name = self._derive_preset_name("", p["action"], p["target"], meta, show_info)
                new_slug = slugify(new_name)
                if new_slug != old_slug:
                    if new_slug in presets:
                        raise ValueError(f"Preset already exists: {new_name}")
                    presets.pop(old_slug)
                    p["slug"] = new_slug
                    presets[new_slug] = p
                else:
                    presets[old_slug] = p
                if p.get("name") != new_name:
                    p["name"] = new_name
                    if p["action"] == "show":
                        refresh_meta = True
            else:
                presets[old_slug] = p
            if refresh_meta:
                for k in ("title", "author", "thumbnail", "kind"):
                    p.pop(k, None)
                attach_meta(p)
            save_json(PRESETS_FILE, presets)
        verb = ("Pinned" if p["favorite"] else "Unpinned") if set(body) == {"favorite"} else "Updated"
        msg = f"{verb} preset '{p['name']}'"
        record_event(
            f"preset:{p['name']}",
            msg,
            category="preset",
            method="PATCH",
            path=f"/api/presets/{p['slug']}",
            details={"slug": p["slug"], "action": p["action"], "target": p["target"], "favorite": p["favorite"], "shuffle": bool(p.get("shuffle", False)), "volume": p.get("volume")},
        )
        return {"ok": True, "preset": p, "message": msg}

    def do_PATCH(self) -> None:
        t0 = time.monotonic()
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            body = self._read_json()
            if path == "/api/spotify/config":
                status = update_spotify_config(body, headers=self.headers)
                msg = (
                    f"Spotify device set to {status['device_name'] or status['device_id']}"
                    if status["device_id"]
                    else "Updated Spotify configuration"
                )
                record_event(
                    "spotify:config",
                    msg,
                    category="system",
                    method="PATCH",
                    path=path,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                    details={"device_id": status["device_id"], "device_name": status["device_name"]},
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "spotify": status, "message": msg})
                return
            if m_pr := re.fullmatch(r"/api/presets/([^/]+)", path):
                slug = slugify(urllib.parse.unquote(m_pr.group(1)))
                self._send_json(HTTPStatus.OK, self._patch_preset(slug, body))
                return
            m_al = re.fullmatch(r"/api/alarms/([^/]+)", path)
            if not m_al:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                return
            old_slug = slugify(urllib.parse.unquote(m_al.group(1)))
            with STATE_LOCK:
                alarms = load_json(ALARMS_FILE, {})
                presets = load_json(PRESETS_FILE, DEFAULT_PRESETS)
                if old_slug not in alarms:
                    raise ValueError(f"Alarm not found: {old_slug}")
                a = hydrate_alarm(alarms[old_slug])
                if "enabled" in body:
                    a["enabled"] = bool(body["enabled"])
                if "time" in body:
                    hh, mm = parse_time_hhmm(str(body["time"]))
                    a["time"] = f"{hh:02d}:{mm:02d}"
                    a["last_fired_minute"] = ""
                if "days" in body:
                    a["days"], _ = normalize_days(str(body["days"]))
                    a["last_fired_minute"] = ""
                if "source_mode" in body:
                    mode = str(body["source_mode"]).strip().lower()
                    if mode not in VALID_SOURCE_MODES:
                        raise ValueError("source_mode must be 'shuffle' or 'sequence'")
                    a["source_mode"] = mode
                if "sources" in body:
                    a["sources"] = normalize_alarm_sources(body, presets=presets)
                    a["action"] = a["sources"][0]["action"]
                    a["target"] = a["sources"][0]["target"]
                    a["shuffle"] = a["sources"][0]["shuffle"]
                    a["last_source_index"] = None
                    a["last_items"] = {}
                else:
                    if "action" in body:
                        act = str(body["action"]).strip().lower()
                        if act not in VALID_ALARM_ACTIONS:
                            raise ValueError("Invalid action")
                        a["action"] = act
                        a["sources"][0]["action"] = act
                    if "target" in body:
                        tgt = str(body["target"]).strip()
                        if a["action"] == "spotify" and tgt:
                            tgt = parse_spotify_target(tgt)
                        elif a["action"] == "youtube" and tgt:
                            parse_youtube_descriptor(tgt)
                        elif a["action"] == "show":
                            parse_show_target(tgt)
                        a["target"] = tgt
                        a["sources"][0]["target"] = tgt
                        for k in ("title", "author", "thumbnail", "kind"):
                            a["sources"][0].pop(k, None)
                        attach_meta(a["sources"][0])
                    if "shuffle" in body:
                        sh = bool(body["shuffle"]) if a["action"] in ("spotify", "youtube") else False
                        a["shuffle"] = sh
                        a["sources"][0]["shuffle"] = sh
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
                    else:
                        alarms[old_slug] = a
                    a["name"] = new_name
                else:
                    alarms[old_slug] = a
                save_json(ALARMS_FILE, alarms)
            now = now_local()
            a["time_12h"] = format_time_12h(a["time"])
            a["next_trigger"] = format_next_trigger(next_alarm_datetime(a, now), now)
            record_event(
                "alarm",
                f"Updated alarm '{a['name']}'",
                category="alarm",
                method="PATCH",
                path=path,
                duration_ms=round((time.monotonic() - t0) * 1000),
                details={"slug": a["slug"], "enabled": bool(a.get("enabled", True)), "days": a["days"], "time": a["time_12h"], "sources": len(a["sources"])},
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "alarm": a, "message": f"Updated alarm '{a['name']}'"})
        except PermissionError as exc:
            record_event("http:PATCH", str(exc), ok=False, category="system", method="PATCH", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"error": str(exc)})
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
        except Exception as exc:
            record_event("http:PATCH", str(exc), ok=False, category="system", method="PATCH", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"error": str(exc)})
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    def do_DELETE(self) -> None:
        t0 = time.monotonic()
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        try:
            check_csrf_headers(self.headers)
            if path == "/api/spotify":
                status = disconnect_spotify(headers=self.headers)
                record_event(
                    "spotify:auth",
                    "Disconnected Spotify",
                    category="system",
                    method="DELETE",
                    path=path,
                    duration_ms=round((time.monotonic() - t0) * 1000),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "spotify": status, "message": "Disconnected Spotify"})
                return
            if path == "/api/logs":
                with STATE_LOCK:
                    save_json(EVENTS_FILE, [])
                record_event("system", "Cleared logs", category="system", method="DELETE", path=path, duration_ms=round((time.monotonic() - t0) * 1000))
                self._send_json(HTTPStatus.OK, {"ok": True, "message": "Cleared logs"})
                return
            collections = (
                (r"/api/alarms/([^/]+)", ALARMS_FILE, {}, "Alarm", "Removed alarm", "alarm"),
                (r"/api/timers/([^/]+)", TIMERS_FILE, {}, "Timer", "Cancelled timer", "timer"),
                (r"/api/presets/([^/]+)", PRESETS_FILE, DEFAULT_PRESETS, "Preset", "Removed preset", "preset"),
            )
            for pattern, store, default, label, verb, cat in collections:
                if match := re.fullmatch(pattern, path):
                    slug = slugify(urllib.parse.unquote(match.group(1)))
                    with STATE_LOCK:
                        items = load_json(store, default)
                        if slug not in items:
                            raise ValueError(f"{label} not found: {slug}")
                        name = items.pop(slug)["name"]
                        save_json(store, items)
                    record_event(cat, f"{verb} '{name}'", category=cat, method="DELETE", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"slug": slug, "name": name})
                    self._send_json(HTTPStatus.OK, {"ok": True, "message": f"{verb} '{name}'"})
                    return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
        except PermissionError as exc:
            record_event("http:DELETE", str(exc), ok=False, category="system", method="DELETE", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"error": str(exc)})
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": str(exc)})
        except Exception as exc:
            record_event("http:DELETE", str(exc), ok=False, category="system", method="DELETE", path=path, duration_ms=round((time.monotonic() - t0) * 1000), details={"error": str(exc)})
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})


def main() -> None:
    ensure_data_dir()
    record_event("system", "TV controller started", category="system", details={"proxy": f"{PROXY_HOST}:{PROXY_PORT}", "port": LISTEN_PORT})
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
