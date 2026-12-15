#!/usr/bin/env python3
"""tv — Interactive TUI and CLI talking to the self-hosted TV API on Guaranine."""

from __future__ import annotations

import argparse
import curses
import datetime as dt
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
from pathlib import Path


def resolve_api_base() -> str:
    if env := os.environ.get("TV_API_URL"):
        return env.rstrip("/")
    cfg_path = Path(os.environ.get("SELF_HOSTED_OPERATOR_DIR", str(Path.home() / ".local/state/self-hosted"))) / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            host = cfg.get("hostnames", {}).get("tv", "tv")
            suffix = cfg.get("dns_suffix", "tail3a78b9.ts.net")
            return f"https://{host}.{suffix}"
        except (OSError, json.JSONDecodeError):
            pass
    return "https://tv.tail3a78b9.ts.net"


class APIClient:
    """Keep-alive HTTP/HTTPS client using Python's standard library http.client."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlsplit(self.base_url)
        self.scheme = parsed.scheme or "https"
        self.host = parsed.hostname or "tv.tail3a78b9.ts.net"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.prefix = parsed.path.rstrip("/")
        self._ssl_ctx = ssl.create_default_context() if self.scheme == "https" else None
        self._conn: http.client.HTTPConnection | None = None

    def _connect(self, timeout: float) -> http.client.HTTPConnection:
        if self._conn is not None:
            self._conn.timeout = timeout
            return self._conn
        if self.scheme == "https":
            self._conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=self._ssl_ctx)
        else:
            self._conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> tuple[bool, dict]:
        payload_bytes = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method in ("POST", "PATCH") else None)
        headers = {"Accept": "application/json", "Connection": "keep-alive"}
        if payload_bytes is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(2):
            try:
                conn = self._connect(timeout)
                conn.request(method, self.prefix + path, body=payload_bytes, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    data = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    data = {"ok": False, "error": f"HTTP {resp.status}: {raw.strip()}"}
                if resp.status >= 400 or data.get("ok") is False:
                    return False, data
                return True, data
            except (http.client.HTTPException, OSError) as exc:
                self.close()
                if attempt == 0:
                    continue
                return False, {"ok": False, "error": str(exc)}
        return False, {"ok": False, "error": "Request failed"}


def fmt_mmss(ms: int) -> str:
    sec = max(0, int(ms) // 1000)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_rem(sec: int) -> str:
    sec = max(0, int(sec))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s"


def parse_source_spec(raw: str, *, default_shuffle: bool = False) -> dict:
    s = raw.strip()
    if not s:
        raise ValueError("Source cannot be empty")
    if ":" in s:
        action, rest = s.split(":", 1)
    else:
        action, rest = s, ""
    action = action.strip().lower()
    if action not in ("spotify", "youtube", "show", "app", "on", "off"):
        raise ValueError(f"Invalid source action {action!r}; use spotify, youtube, show, app, on, or off")
    shuffle = default_shuffle if action in ("spotify", "youtube") else False
    target = rest.strip()
    if target.lower().endswith(":shuffle"):
        target = target[:-8].strip()
        shuffle = action in ("spotify", "youtube")
    elif target.lower().endswith(":noshuffle"):
        target = target[:-10].strip()
        shuffle = False
    if action == "spotify" and re.match(r"^(playlist|album|track|artist|episode|show):", target):
        target = f"spotify:{target}"
    return {"action": action, "target": target, "shuffle": shuffle}


def format_source_summary(src: dict) -> str:
    act = src.get("action", "")
    title = (src.get("title") or "").strip()
    target = (src.get("target") or "").strip()
    sh = " [shuffle]" if src.get("shuffle") else ""
    if title:
        return f"{act} \"{title}\"{sh}"
    return (f"{act} {target}" if target else act) + sh


def format_alarm_sources(alarm: dict) -> str:
    sources = alarm.get("sources") or [{"action": alarm.get("action", ""), "target": alarm.get("target", ""), "shuffle": alarm.get("shuffle", False), "title": alarm.get("title", "")}]
    if len(sources) == 1:
        return format_source_summary(sources[0])
    mode = "rotate" if alarm.get("source_mode") == "sequence" else "shuffle"
    joined = ", ".join(format_source_summary(s) for s in sources)
    return f"{mode}({len(sources)}): {joined}"


class TVApp:
    TABS = ["1 Remote", "2 Media & Presets", "3 Alarms", "4 Timers"]

    def __init__(self, stdscr: curses.window, client: APIClient) -> None:
        self.stdscr = stdscr
        self.client = client
        self.tab = 0
        self.tv: dict = {}
        self.apps: list[dict] = []
        self.presets: list[dict] = []
        self.alarms: list[dict] = []
        self.timers: list[dict] = []
        self.clock = ""
        self.sel = [0, 0, 0, 0]
        self.toast = f"API: {client.base_url}"
        self.toast_err = False
        self.last_refresh = 0.0

    def set_toast(self, msg: str, err: bool = False) -> None:
        self.toast = msg
        self.toast_err = err

    def send(self, method: str, path: str, body: dict | None = None, *, timeout: float = 15.0,
             refresh: bool = True, label: str = "") -> bool:
        ok, data = self.client.call(method, path, body, timeout=timeout)
        self.set_toast((label or data.get("message", "OK")) if ok else str(data.get("error", "Request failed")), err=not ok)
        if refresh and ok:
            self.refresh()
        return ok

    def refresh(self, full: bool = False) -> None:
        ok, data = self.client.call("GET", "/api/state" + ("" if full else "?fast=1"), timeout=8.0)
        if ok:
            self.tv = data.get("tv", {})
            if data.get("apps"):
                self.apps = data["apps"]
            self.alarms = data.get("alarms", [])
            self.timers = data.get("timers", [])
            self.presets = data.get("presets", [])
            self.clock = data.get("time", "")
        else:
            self.set_toast(f"API error: {data.get('error', 'unknown')}", err=True)
        self.last_refresh = time.monotonic()

    def quick_key(self, roku_key: str, label: str = "") -> None:
        self.send("POST", "/api/key", {"key": roku_key, "count": 1}, timeout=5.0, refresh=False, label=label)

    def prompt_input(self, title: str, default: str = "", hint: str = "") -> str | None:
        h, w = self.stdscr.getmaxyx()
        bw = min(max(50, w - 8), 86)
        bh = 7 if hint else 6
        win = curses.newwin(bh, bw, max(1, (h - bh) // 2), max(1, (w - bw) // 2))
        win.keypad(True)
        win.bkgd(" ", curses.color_pair(1))
        buf = list(default)
        pos = len(buf)
        curses.curs_set(1)
        try:
            while True:
                win.erase()
                win.box()
                win.addnstr(1, 2, title, bw - 4, curses.A_BOLD | curses.color_pair(2))
                if hint:
                    win.addnstr(2, 2, hint, bw - 4, curses.color_pair(5))
                field_y = 4 if hint else 3
                field_w = bw - 6
                text = "".join(buf)
                offset = max(0, pos - field_w + 1)
                win.addnstr(field_y, 2, "> " + text[offset:offset + field_w].ljust(field_w), bw - 4, curses.color_pair(6))
                win.addnstr(bh - 1, 2, " Enter: confirm | Esc: cancel ", bw - 4, curses.color_pair(5))
                win.move(field_y, 4 + (pos - offset))
                win.refresh()
                try:
                    ch = win.get_wch()
                except KeyboardInterrupt:
                    return None
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    return "".join(buf).strip()
                if ch in ("\x1b", "\x03"):
                    return None
                if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    if pos > 0:
                        buf.pop(pos - 1)
                        pos -= 1
                elif ch == curses.KEY_DC and pos < len(buf):
                    buf.pop(pos)
                elif ch == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif ch == curses.KEY_RIGHT:
                    pos = min(len(buf), pos + 1)
                elif ch == curses.KEY_HOME:
                    pos = 0
                elif ch == curses.KEY_END:
                    pos = len(buf)
                elif ch == "\x15":
                    buf.clear()
                    pos = 0
                elif isinstance(ch, str) and ch.isprintable():
                    buf.insert(pos, ch)
                    pos += 1
        finally:
            curses.curs_set(0)

    def prompt_choice(self, title: str, options: list[tuple[str, str]]) -> str | None:
        h, w = self.stdscr.getmaxyx()
        bw = min(max(44, w - 12), 72)
        bh = min(len(options) + 5, h - 4)
        win = curses.newwin(bh, bw, max(1, (h - bh) // 2), max(1, (w - bw) // 2))
        win.keypad(True)
        win.bkgd(" ", curses.color_pair(1))
        idx = 0
        max_vis = bh - 4
        while True:
            win.erase()
            win.box()
            win.addnstr(1, 2, title, bw - 4, curses.A_BOLD | curses.color_pair(2))
            start = max(0, idx - max_vis + 1)
            for i, (_, label) in enumerate(options[start:start + max_vis]):
                row = start + i
                attr = curses.color_pair(6) | curses.A_BOLD if row == idx else curses.color_pair(1)
                win.addnstr(2 + i, 2, (("▸ " if row == idx else "  ") + label).ljust(bw - 4), bw - 4, attr)
            win.addnstr(bh - 1, 2, " ↑/↓ move | Enter select | Esc cancel ", bw - 4, curses.color_pair(5))
            win.refresh()
            try:
                ch = win.getch()
            except KeyboardInterrupt:
                return None
            if ch in (3, 27, ord("q")):
                return None
            if ch in (curses.KEY_UP, ord("k")):
                idx = (idx - 1) % len(options)
            elif ch in (curses.KEY_DOWN, ord("j")):
                idx = (idx + 1) % len(options)
            elif ch in (10, 13, curses.KEY_ENTER):
                return options[idx][0]

    def draw(self) -> None:
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        if h < 16 or w < 60:
            self.stdscr.addnstr(0, 0, "Terminal too small (need >= 60x16). Press q to quit.", w - 1)
            self.stdscr.refresh()
            return

        title = " TV CONTROL DECK "
        self.stdscr.addnstr(0, 0, " " * (w - 1), w - 1, curses.color_pair(6))
        self.stdscr.addnstr(0, 1, title, w - 2, curses.color_pair(6) | curses.A_BOLD)
        clock = self.clock or dt.datetime.now().strftime("%H:%M:%S")
        if w > len(title) + len(clock) + 4:
            self.stdscr.addnstr(0, w - len(clock) - 2, clock, len(clock), curses.color_pair(6))

        if self.tv.get("reachable"):
            pm = self.tv.get("power_mode", "?")
            pm_col = curses.color_pair(3) if pm == "PowerOn" else curses.color_pair(4)
            app_name = self.tv.get("active_app", {}).get("name") or "Home"
            pl = self.tv.get("player", {})
            p_state = pl.get("state", "close")
            p_pos = f" {fmt_mmss(pl.get('position_ms', 0))}" if p_state in ("play", "pause") else ""
            head = f"TV: {self.tv.get('name', 'Roku TV')}  "
            self.stdscr.addnstr(1, 2, head, w - 4, curses.A_BOLD)
            x = min(w - 2, 2 + len(head))
            self.stdscr.addnstr(1, x, f"[{pm}]", max(0, w - x - 2), pm_col | curses.A_BOLD)
            info2 = f"App: {app_name}   |   Player: {p_state}{p_pos}   |   Alarms: {len(self.alarms)}   |   Timers: {len(self.timers)}"
            self.stdscr.addnstr(2, 2, info2, w - 4, curses.color_pair(5))
        else:
            self.stdscr.addnstr(1, 2, f"TV status unavailable: {self.tv.get('error', 'Connecting...')}", w - 4, curses.color_pair(7))

        tx = 2
        for i, name in enumerate(self.TABS):
            label = f" {name} "
            attr = (curses.color_pair(6) | curses.A_BOLD) if i == self.tab else curses.color_pair(5)
            self.stdscr.addnstr(4, tx, label, max(0, w - tx - 1), attr)
            tx += len(label) + 1
        self.stdscr.hline(5, 1, curses.ACS_HLINE, w - 2)

        body_top, body_bot = 6, h - 3
        [self._draw_remote, self._draw_media, self._draw_alarms, self._draw_timers][self.tab](body_top, body_bot, w)

        self.stdscr.hline(h - 3, 1, curses.ACS_HLINE, w - 2)
        self.stdscr.addnstr(h - 2, 2, self.toast, w - 4, curses.color_pair(7) if self.toast_err else curses.color_pair(3))
        self.stdscr.addnstr(h - 1, 2, f"Tabs: 1-4 / Tab | r: Refresh | q: Quit | Web: {self.client.base_url}", w - 4, curses.color_pair(5))
        self.stdscr.refresh()

    def _draw_remote(self, top: int, bot: int, w: int) -> None:
        lines = [
            ("POWER & VOLUME", True),
            ("  [o] Power ON        [O] Power OFF", False),
            ("  [+] Vol Up          [-] Vol Down        [m] Mute        [v] Set Volume (0-50)", False),
            ("", False),
            ("NAVIGATION & PLAYBACK", True),
            ("  [↑ ↓ ← →] or [h j k l]  D-Pad           [Enter] Select / OK", False),
            ("  [Space]   Play/Pause    [Backspace] Back   [H] Home     [i] Info (*)", False),
            ("  [[]       Rewind        []] Fast Forward   [/] Type text to TV", False),
            ("", False),
            ("QUICK LAUNCH", True),
            ("  [c] Computer (HDMI 1)   [s] Spotify     [y] YouTube     [f] Jellyfin", False),
            ("  [a] Browse All Installed Apps...", False),
        ]
        for idx, (text, heading) in enumerate(lines):
            if top + idx >= bot:
                break
            self.stdscr.addnstr(top + idx, 2, text, w - 4, (curses.color_pair(2) | curses.A_BOLD) if heading else curses.color_pair(1))

    def _draw_media(self, top: int, bot: int, w: int) -> None:
        self.stdscr.addnstr(top, 2, "SAVED PRESETS  (Enter: Play | E: Edit | f: Favorite | s: Spotify | y: YouTube | a: Add | d: Delete)", w - 4, curses.color_pair(2) | curses.A_BOLD)
        if not self.presets:
            self.stdscr.addnstr(top + 2, 4, "No presets saved yet. Press 'a' to add one, or 's'/'y' to play a URL now.", w - 6, curses.color_pair(5))
            return
        self.sel[1] = max(0, min(self.sel[1], len(self.presets) - 1))
        for i, p in enumerate(self.presets):
            if top + 2 + i >= bot:
                break
            fav = "[fav] " if p.get("favorite") else "      "
            vol = f" vol={p['volume']}" if p.get("volume") is not None else ""
            desc = format_source_summary(p)
            line = f"{'▸ ' if i == self.sel[1] else '  '}{fav}{p['name']:<20}  {desc}{vol}"
            self.stdscr.addnstr(top + 2 + i, 2, line, w - 4, (curses.color_pair(6) | curses.A_BOLD) if i == self.sel[1] else curses.color_pair(1))

    def _draw_alarms(self, top: int, bot: int, w: int) -> None:
        self.stdscr.addnstr(top, 2, "NAMED ALARMS  (n: New | E: Edit | e/Space: Toggle | t: Test now | R: Rename | d: Delete)", w - 4, curses.color_pair(2) | curses.A_BOLD)
        if not self.alarms:
            self.stdscr.addnstr(top + 2, 4, "No alarms yet. Press 'n' to create your first named alarm!", w - 6, curses.color_pair(5))
            return
        self.sel[2] = max(0, min(self.sel[2], len(self.alarms) - 1))
        for i, a in enumerate(self.alarms):
            if top + 2 + i >= bot:
                break
            state = "ON " if a.get("enabled") else "OFF"
            vol = f" v={a['volume']}" if a.get("volume") is not None else ""
            desc = format_alarm_sources(a)
            nxt = f"  next: {a['next_trigger']}" if a.get("next_trigger") else ""
            t_disp = a.get("time_12h") or a["time"]
            line = f"{'▸ ' if i == self.sel[2] else '  '}[{state}] {a['name']:<16} {a['days']:<10} @ {t_disp}  {desc}{vol}{nxt}"
            attr = (curses.color_pair(6) | curses.A_BOLD) if i == self.sel[2] else (curses.color_pair(3) if a.get("enabled") else curses.color_pair(5))
            self.stdscr.addnstr(top + 2 + i, 2, line, w - 4, attr)

    def _draw_timers(self, top: int, bot: int, w: int) -> None:
        self.stdscr.addnstr(top, 2, "COUNTDOWN TIMERS  (z: Quick Sleep Timer | n: New Timer | d: Cancel)", w - 4, curses.color_pair(2) | curses.A_BOLD)
        if not self.timers:
            self.stdscr.addnstr(top + 2, 4, "No active timers. Press 'z' for a quick sleep timer (turns TV off) or 'n' for a custom timer.", w - 6, curses.color_pair(5))
            return
        self.sel[3] = max(0, min(self.sel[3], len(self.timers) - 1))
        for i, t in enumerate(self.timers):
            if top + 2 + i >= bot:
                break
            desc = format_source_summary(t)
            line = f"{'▸ ' if i == self.sel[3] else '  '}{t['name']:<18} in {fmt_rem(t.get('remaining_s', 0)):<10} (at {t.get('fire_at', '')[11:19]})  ->  {desc}"
            self.stdscr.addnstr(top + 2 + i, 2, line, w - 4, (curses.color_pair(6) | curses.A_BOLD) if i == self.sel[3] else curses.color_pair(4))

    def _prompt_alarm_sources(self) -> list[dict] | None:
        sources: list[dict] = []
        while len(sources) < 12:
            idx_lbl = f"Source {len(sources) + 1}"
            action = self.prompt_choice(f"{idx_lbl} — Action", [
                ("spotify", "Play Spotify playlist / album / track"),
                ("youtube", "Play YouTube video / playlist"),
                ("show", "Play TV Show / Movie deep link"),
                ("app", "Launch TV App / HDMI input"),
                ("on", "Turn TV On"),
                ("off", "Turn TV Off"),
            ])
            if not action:
                return sources or None
            target = ""
            shuffle = False
            if action == "spotify":
                default_sp = self.presets[0]["target"] if (not sources and self.presets and self.presets[0]["action"] == "spotify") else ""
                target = self.prompt_input(f"{idx_lbl} — Spotify URL or URI", default=default_sp)
                if target is None:
                    return None
                sh = self.prompt_choice(f"{idx_lbl} — Shuffle Spotify playlist?", [("yes", "Yes — shuffle playlist"), ("no", "No — play playlist normally")])
                shuffle = sh == "yes"
            elif action == "youtube":
                target = self.prompt_input(f"{idx_lbl} — YouTube Video or Playlist URL / ID")
                if target is None:
                    return None
                sh = self.prompt_choice(f"{idx_lbl} — Shuffle YouTube playlist?", [("yes", "Yes — pick a random video"), ("no", "No — play first video")])
                shuffle = sh == "yes"
            elif action == "show":
                target = self.prompt_input(f"{idx_lbl} — Show URL or provider:id")
                if target is None:
                    return None
            elif action == "app":
                opts = [(a["id"], f"{a['name']} ({a['id']})") for a in self.apps] or [("tvinput.hdmi1", "Computer (HDMI 1)")]
                target = self.prompt_choice(f"{idx_lbl} — Choose App / Input", opts) or ""
                if not target:
                    return None
            sources.append({"action": action, "target": target, "shuffle": shuffle})
            more = self.prompt_choice(f"Added {len(sources)} source(s) — add another?", [("no", "Done adding sources"), ("yes", "Add another source (shuffle/rotate)")])
            if more != "yes":
                break
        return sources

    def _prompt_repeat_days(self) -> str | None:
        days = self.prompt_choice("Repeat Schedule", [
            ("weekdays", "Weekdays (Mon-Fri)"),
            ("daily", "Every day"),
            ("weekends", "Weekends (Sat-Sun)"),
            ("once", "Once (next occurrence)"),
            ("custom", "Custom days (e.g. Mon,Wed,Fri)..."),
        ])
        if days == "custom":
            return self.prompt_input("Custom Days", default="Mon,Wed,Fri")
        return days

    def wizard_new_alarm(self) -> None:
        name = self.prompt_input("Alarm Name", hint="e.g. Morning, Gym, Bedtime Off")
        if not name:
            return
        t_str = self.prompt_input("Alarm Time", default="07:30", hint="24h HH:MM or 12h like 7:30am (America/New_York)")
        if not t_str:
            return
        days = self._prompt_repeat_days()
        if not days:
            return
        sources = self._prompt_alarm_sources()
        if not sources:
            return

        source_mode = "shuffle"
        if len(sources) > 1:
            source_mode = self.prompt_choice("Multi-Source Selection Order", [
                ("shuffle", "Shuffle — pick a random source each trigger"),
                ("sequence", "Rotate — cycle through sources in order"),
            ]) or "shuffle"

        all_off = all(s["action"] == "off" for s in sources)
        vol_str = (self.prompt_input("Volume (optional, 0-50)", default="", hint="Leave blank to keep current TV volume") or "") if not all_off else ""
        self.send("POST", "/api/alarms", {
            "name": name, "time": t_str, "days": days,
            "source_mode": source_mode, "sources": sources,
            "volume": int(vol_str) if vol_str.strip() else None,
        })

    def wizard_edit_alarm(self, alarm: dict) -> None:
        field = self.prompt_choice(f"Edit '{alarm['name']}'", [
            ("time", f"Time ({alarm['time']})"),
            ("days", f"Repeat days ({alarm['days']})"),
            ("sources", f"Sources ({format_alarm_sources(alarm)})"),
            ("volume", f"Volume ({alarm['volume'] if alarm.get('volume') is not None else 'unchanged'})"),
            ("name", f"Name ({alarm['name']})"),
        ])
        if not field:
            return
        patch_body: dict = {}
        if field == "name":
            val = self.prompt_input("Alarm Name", default=alarm["name"])
            if not val:
                return
            patch_body["name"] = val
        elif field == "time":
            val = self.prompt_input("Alarm Time", default=alarm["time"], hint="24h HH:MM or 12h like 7:30am")
            if not val:
                return
            patch_body["time"] = val
        elif field == "days":
            val = self._prompt_repeat_days()
            if not val:
                return
            patch_body["days"] = val
        elif field == "volume":
            cur = "" if alarm.get("volume") is None else str(alarm["volume"])
            val = self.prompt_input("Volume (0-50, blank to clear)", default=cur)
            if val is None:
                return
            patch_body["volume"] = int(val) if val.strip() else None
        elif field == "sources":
            sources = self._prompt_alarm_sources()
            if not sources:
                return
            patch_body["sources"] = sources
            if len(sources) > 1:
                patch_body["source_mode"] = self.prompt_choice("Multi-Source Selection Order", [
                    ("shuffle", "Shuffle — pick a random source each trigger"),
                    ("sequence", "Rotate — cycle through sources in order"),
                ]) or alarm.get("source_mode", "shuffle")
        self.send("PATCH", f"/api/alarms/{urllib.parse.quote(alarm['slug'])}", patch_body)

    def wizard_new_timer(self, quick_sleep: bool = False) -> None:
        if quick_sleep:
            dur = self.prompt_input("Sleep Timer Duration (turns TV OFF)", default="30m", hint="e.g. 15m, 45m, 1h")
            if dur:
                self.send("POST", "/api/timers", {"name": "sleep", "duration": dur, "action": "off"})
            return
        name = self.prompt_input("Timer Name", default="timer")
        if not name:
            return
        dur = self.prompt_input("Fire In (duration)", default="30m", hint="e.g. 45s, 20m, 1h15m")
        if not dur:
            return
        action = self.prompt_choice("Timer Action", [
            ("off", "Turn TV Off (sleep timer)"),
            ("spotify", "Play Spotify URL / URI"),
            ("youtube", "Play YouTube URL / ID"),
            ("app", "Launch App / HDMI 1"),
            ("on", "Turn TV On"),
        ])
        if not action:
            return
        target = ""
        shuffle = False
        if action in ("spotify", "youtube"):
            target = self.prompt_input(f"{action.title()} URL / ID") or ""
            sh = self.prompt_choice("Shuffle playlist?", [("no", "No"), ("yes", "Yes")])
            shuffle = sh == "yes"
        elif action == "app":
            opts = [(a["id"], f"{a['name']} ({a['id']})") for a in self.apps]
            target = self.prompt_choice("Choose App", opts) or ""
        self.send("POST", "/api/timers", {"name": name, "duration": dur, "action": action, "target": target, "shuffle": shuffle})

    def wizard_new_preset(self) -> None:
        name = self.prompt_input("Preset Name", hint="Optional — leave blank to auto-name from the media title")
        if name is None:
            return
        action = self.prompt_choice("Preset Type", [
            ("spotify", "Spotify playlist / album / track"),
            ("youtube", "YouTube video / playlist"),
            ("show", "TV Show / Movie deep link"),
            ("app", "TV App / HDMI Input"),
        ])
        if not action:
            return
        target = self.prompt_input("URL / URI / App ID")
        if not target:
            return
        shuffle = False
        if action in ("spotify", "youtube"):
            sh = self.prompt_choice("Shuffle playlist?", [("no", "No"), ("yes", "Yes")])
            shuffle = sh == "yes"
        fav_opts = [("yes", "Yes — show in homepage gallery"), ("no", "No")]
        if action != "show":
            fav_opts.reverse()
        fav = self.prompt_choice("Pin to homepage Favorites?", fav_opts)
        vol_str = self.prompt_input("Volume (optional, 0-50)", default="") or ""
        self.send("POST", "/api/presets", {
            "name": name, "action": action, "target": target, "shuffle": shuffle,
            "favorite": fav == "yes",
            "volume": int(vol_str) if vol_str.strip() else None,
        })

    def wizard_edit_preset(self, preset: dict) -> None:
        field = self.prompt_choice(f"Edit Preset '{preset['name']}'", [
            ("name", f"Name ({preset['name']})"),
            ("target", f"Target ({preset['action']}: {preset.get('target', '')})"),
            ("volume", f"Volume ({preset['volume'] if preset.get('volume') is not None else 'unchanged'})"),
            ("shuffle", f"Shuffle playlist ({'On' if preset.get('shuffle') else 'Off'})"),
            ("favorite", f"Pinned to Favorites ({'Yes' if preset.get('favorite') else 'No'})"),
        ])
        if not field:
            return
        patch_body: dict = {}
        if field == "name":
            val = self.prompt_input("Preset Name", default=preset["name"], hint="Leave blank to auto-name from media title")
            if val is None:
                return
            patch_body["name"] = val
        elif field == "target":
            action = self.prompt_choice("Preset Type", [
                ("spotify", "Spotify playlist / album / track"),
                ("youtube", "YouTube video / playlist"),
                ("show", "TV Show / Movie deep link"),
                ("app", "TV App / HDMI Input"),
            ])
            if not action:
                return
            tgt = self.prompt_input("URL / URI / App ID", default=preset.get("target", ""))
            if not tgt:
                return
            patch_body["action"] = action
            patch_body["target"] = tgt
        elif field == "volume":
            cur = "" if preset.get("volume") is None else str(preset["volume"])
            val = self.prompt_input("Volume (0-50, blank to clear)", default=cur)
            if val is None:
                return
            patch_body["volume"] = int(val) if val.strip() else None
        elif field == "shuffle":
            sh = self.prompt_choice("Shuffle playlist?", [("yes", "Yes"), ("no", "No")])
            if not sh:
                return
            patch_body["shuffle"] = sh == "yes"
        elif field == "favorite":
            fv = self.prompt_choice("Pin to Favorites gallery?", [("yes", "Yes"), ("no", "No")])
            if not fv:
                return
            patch_body["favorite"] = fv == "yes"
        self.send("PATCH", f"/api/presets/{urllib.parse.quote(preset['slug'])}", patch_body)

    def run(self) -> None:
        curses.curs_set(0)
        curses.start_color()
        curses.use_default_colors()
        for pair, fg, bg in ((1, -1, -1), (2, curses.COLOR_CYAN, -1), (3, curses.COLOR_GREEN, -1),
                             (4, curses.COLOR_YELLOW, -1), (5, curses.COLOR_WHITE, -1),
                             (6, curses.COLOR_BLACK, curses.COLOR_CYAN), (7, curses.COLOR_RED, -1)):
            curses.init_pair(pair, fg, bg)

        self.stdscr.timeout(1000)
        self.refresh(full=True)

        nav_keys = {
            curses.KEY_UP: "Up", ord("k"): "Up",
            curses.KEY_DOWN: "Down", ord("j"): "Down",
            curses.KEY_LEFT: "Left", ord("h"): "Left",
            curses.KEY_RIGHT: "Right", ord("l"): "Right",
            10: "Select", 13: "Select", curses.KEY_ENTER: "Select",
            curses.KEY_BACKSPACE: "Back", 127: "Back", 8: "Back",
            ord("H"): "Home", ord(" "): "Play", ord("["): "Rev", ord("]"): "Fwd", ord("i"): "Info",
            ord("+"): "VolumeUp", ord("="): "VolumeUp", ord("-"): "VolumeDown", ord("m"): "VolumeMute",
        }
        app_shortcuts = {ord("c"): "hdmi1", ord("s"): "spotify", ord("y"): "youtube", ord("f"): "jellyfin"}

        while True:
            if time.monotonic() - self.last_refresh > 4.0:
                self.refresh(full=False)
            self.draw()
            try:
                ch = self.stdscr.getch()
            except KeyboardInterrupt:
                break
            if ch == -1:
                continue
            if ch in (3, ord("q"), ord("Q")):
                break
            if ch == ord("\t"):
                self.tab = (self.tab + 1) % len(self.TABS)
                continue
            if ch == curses.KEY_BTAB:
                self.tab = (self.tab - 1) % len(self.TABS)
                continue
            if ch in (ord("1"), ord("2"), ord("3"), ord("4")):
                self.tab = ch - ord("1")
                continue
            if ch == ord("r"):
                self.refresh(full=True)
                self.set_toast("Refreshed")
                continue

            if self.tab == 0:
                if ch == ord("o"):
                    self.send("POST", "/api/power", {"action": "on"})
                elif ch == ord("O"):
                    self.send("POST", "/api/power", {"action": "off"})
                elif ch in nav_keys:
                    self.quick_key(nav_keys[ch])
                elif ch == ord("v"):
                    lvl = self.prompt_input("Set Normalized Volume (0-50)", default="14")
                    if lvl and lvl.isdigit():
                        self.set_toast(f"Setting volume to {lvl}...")
                        self.draw()
                        self.send("POST", "/api/volume", {"mode": "set", "value": int(lvl)}, timeout=20.0, refresh=False)
                elif ch == ord("/"):
                    txt = self.prompt_input("Type Text on TV")
                    if txt:
                        self.send("POST", "/api/type", {"text": txt}, refresh=False)
                elif ch in app_shortcuts:
                    self.send("POST", "/api/app", {"target": app_shortcuts[ch]})
                elif ch == ord("a"):
                    if not self.apps:
                        self.refresh(full=True)
                    chosen = self.prompt_choice("Launch Installed App", [(a["id"], f"{a['name']}  ({a['id']})") for a in self.apps])
                    if chosen:
                        self.send("POST", "/api/app", {"target": chosen})

            elif self.tab == 1:
                if ch in (curses.KEY_UP, ord("k")) and self.presets:
                    self.sel[1] = (self.sel[1] - 1) % len(self.presets)
                elif ch in (curses.KEY_DOWN, ord("j")) and self.presets:
                    self.sel[1] = (self.sel[1] + 1) % len(self.presets)
                elif ch in (10, 13, curses.KEY_ENTER) and self.presets:
                    p = self.presets[self.sel[1]]
                    self.set_toast(f"Launching '{p['name']}'...")
                    self.draw()
                    self.send("POST", f"/api/presets/{urllib.parse.quote(p['slug'])}/run", {})
                elif ch in (ord("s"), ord("y")):
                    kind = "spotify" if ch == ord("s") else "youtube"
                    url = self.prompt_input(f"Play {kind.title()} URL / ID")
                    if url:
                        self.send("POST", f"/api/{kind}", {"target": url})
                elif ch == ord("a"):
                    self.wizard_new_preset()
                elif ch == ord("E") and self.presets:
                    self.wizard_edit_preset(self.presets[self.sel[1]])
                elif ch == ord("f") and self.presets:
                    p = self.presets[self.sel[1]]
                    self.send("PATCH", f"/api/presets/{urllib.parse.quote(p['slug'])}", {"favorite": not p.get("favorite")})
                elif ch == ord("d") and self.presets:
                    self.send("DELETE", f"/api/presets/{urllib.parse.quote(self.presets[self.sel[1]]['slug'])}")

            elif self.tab == 2:
                if ch in (curses.KEY_UP, ord("k")) and self.alarms:
                    self.sel[2] = (self.sel[2] - 1) % len(self.alarms)
                elif ch in (curses.KEY_DOWN, ord("j")) and self.alarms:
                    self.sel[2] = (self.sel[2] + 1) % len(self.alarms)
                elif ch == ord("n"):
                    self.wizard_new_alarm()
                elif ch == ord("E") and self.alarms:
                    self.wizard_edit_alarm(self.alarms[self.sel[2]])
                elif ch in (ord("e"), ord(" ")) and self.alarms:
                    a = self.alarms[self.sel[2]]
                    self.send("PATCH", f"/api/alarms/{urllib.parse.quote(a['slug'])}", {"enabled": not a.get("enabled")})
                elif ch == ord("R") and self.alarms:
                    a = self.alarms[self.sel[2]]
                    new_name = self.prompt_input(f"Rename Alarm '{a['name']}'", default=a["name"])
                    if new_name and new_name != a["name"]:
                        self.send("PATCH", f"/api/alarms/{urllib.parse.quote(a['slug'])}", {"name": new_name})
                elif ch == ord("t") and self.alarms:
                    a = self.alarms[self.sel[2]]
                    self.set_toast(f"Test-firing '{a['name']}'...")
                    self.draw()
                    self.send("POST", f"/api/alarms/{urllib.parse.quote(a['slug'])}/test", {}, timeout=35.0)
                elif ch == ord("d") and self.alarms:
                    self.send("DELETE", f"/api/alarms/{urllib.parse.quote(self.alarms[self.sel[2]]['slug'])}")

            elif self.tab == 3:
                if ch in (curses.KEY_UP, ord("k")) and self.timers:
                    self.sel[3] = (self.sel[3] - 1) % len(self.timers)
                elif ch in (curses.KEY_DOWN, ord("j")) and self.timers:
                    self.sel[3] = (self.sel[3] + 1) % len(self.timers)
                elif ch == ord("z"):
                    self.wizard_new_timer(quick_sleep=True)
                elif ch == ord("n"):
                    self.wizard_new_timer(quick_sleep=False)
                elif ch == ord("d") and self.timers:
                    self.send("DELETE", f"/api/timers/{urllib.parse.quote(self.timers[self.sel[3]]['slug'])}")


def build_parser(base_url: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tv",
        description=f"Control your Hisense Roku TV, alarms, and timers (API: {base_url}). Run without args for the interactive TUI.",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print raw JSON response")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("status", help="Show live power, app, playback, alarms, and timers")
    sub.add_parser("apps", help="List installed Roku apps")
    sub.add_parser("on", help="Turn TV on")
    sub.add_parser("off", help="Turn TV off")

    for shortcut in ("hdmi1", "computer", "jellyfin", "netflix", "prime", "disney"):
        sub.add_parser(shortcut, help=f"Launch {shortcut}")

    p_app = sub.add_parser("app", help="Launch an installed app by name or ID")
    p_app.add_argument("target", nargs="+")

    p_key = sub.add_parser("key", help="Send a Roku remote keypress")
    p_key.add_argument("key")
    p_key.add_argument("--count", type=int, default=1)

    p_type = sub.add_parser("type", help="Type text into active TV input")
    p_type.add_argument("text", nargs="+")

    p_vol = sub.add_parser("vol", help="Adjust volume: up [N] | down [N] | +N | -N | mute | set <0-50>")
    p_vol.add_argument("mode")
    p_vol.add_argument("value", nargs="?", type=int)

    for kind in ("spotify", "youtube"):
        p_m = sub.add_parser(kind, help=f"Wake TV and launch {kind.title()}")
        p_m.add_argument("target", nargs="?", default="")
        sh_help = (
            "Shuffle playlist via Spotify Connect"
            if kind == "spotify"
            else "Pick a random video from a YouTube playlist"
        )
        p_m.add_argument("--shuffle", action="store_true", help=sh_help)
        p_m.add_argument("--volume", type=int, default=None)
        p_m.add_argument("--verify", action="store_true")

    p_sleep = sub.add_parser("sleep", help="Quick sleep timer (turns TV off)")
    p_sleep.add_argument("duration")

    p_al = sub.add_parser("alarm", help="Manage named alarms")
    asub = p_al.add_subparsers(dest="acmd", required=True)
    asub.add_parser("list")
    pa_add = asub.add_parser("add")
    pa_add.add_argument("name")
    pa_add.add_argument("--time", required=True)
    pa_add.add_argument("--days", default="daily")
    pa_add.add_argument("--action", choices=["spotify", "youtube", "show", "app", "on", "off"], default="")
    pa_add.add_argument("--target", default="")
    pa_add.add_argument("--spotify", default=None)
    pa_add.add_argument("--youtube", default=None)
    pa_add.add_argument("--app", default=None)
    pa_add.add_argument("--on", action="store_true")
    pa_add.add_argument("--off", action="store_true")
    pa_add.add_argument("--shuffle", action="store_true", help="Shuffle playlist on Spotify/YouTube source(s)")
    pa_add.add_argument("--source", action="append", default=[], help="Repeatable source spec: action:target[:shuffle]")
    pa_add.add_argument("--source-mode", choices=["shuffle", "sequence"], default="shuffle")
    pa_add.add_argument("--volume", type=int, default=None)
    pa_add.add_argument("--disabled", action="store_true")

    pa_ren = asub.add_parser("rename")
    pa_ren.add_argument("old_name")
    pa_ren.add_argument("new_name")

    pa_edit = asub.add_parser("edit")
    pa_edit.add_argument("target_name")
    pa_edit.add_argument("--name", default=None)
    pa_edit.add_argument("--time", default=None)
    pa_edit.add_argument("--days", default=None)
    pa_edit.add_argument("--source", action="append", default=[])
    pa_edit.add_argument("--source-mode", choices=["shuffle", "sequence"], default=None)
    pa_edit.add_argument("--shuffle", action=argparse.BooleanOptionalAction, default=None)
    pa_edit.add_argument("--volume", type=int, default=None)
    pa_edit.add_argument("--clear-volume", action="store_true")
    pa_edit.add_argument("--enable", action="store_true")
    pa_edit.add_argument("--disable", action="store_true")

    for op in ("enable", "disable", "rm", "test"):
        p_op = asub.add_parser(op)
        p_op.add_argument("name")

    p_tm = sub.add_parser("timer", help="Manage countdown timers")
    tsub = p_tm.add_subparsers(dest="tcmd", required=True)
    tsub.add_parser("list")
    pt_sl = tsub.add_parser("sleep")
    pt_sl.add_argument("duration")
    pt_add = tsub.add_parser("add")
    pt_add.add_argument("name")
    pt_add.add_argument("--in", dest="duration", required=True)
    pt_add.add_argument("--action", choices=["off", "on", "spotify", "youtube", "show", "app"], default="off")
    pt_add.add_argument("--target", default="")
    pt_add.add_argument("--shuffle", action="store_true")
    pt_add.add_argument("--volume", type=int, default=None)
    for op in ("cancel", "rm"):
        p_op = tsub.add_parser(op)
        p_op.add_argument("name")

    p_pr = sub.add_parser("preset", help="Manage saved media presets")
    psub = p_pr.add_subparsers(dest="pcmd", required=True)
    psub.add_parser("list")
    pp_add = psub.add_parser("add")
    pp_add.add_argument("name", nargs="?", default="")
    pp_add.add_argument("--action", choices=["spotify", "youtube", "show", "app"], required=True)
    pp_add.add_argument("--target", required=True)
    pp_add.add_argument("--shuffle", action="store_true")
    pp_add.add_argument("--favorite", action="store_true")
    pp_add.add_argument("--volume", type=int, default=None)

    pp_edit = psub.add_parser("edit")
    pp_edit.add_argument("target_name")
    pp_edit.add_argument("--name", default=None)
    pp_edit.add_argument("--action", choices=["spotify", "youtube", "show", "app"], default=None)
    pp_edit.add_argument("--target", default=None)
    pp_edit.add_argument("--shuffle", action=argparse.BooleanOptionalAction, default=None)
    pp_edit.add_argument("--favorite", action=argparse.BooleanOptionalAction, default=None)
    pp_edit.add_argument("--volume", type=int, default=None)
    pp_edit.add_argument("--clear-volume", action="store_true")

    for op in ("run", "rm", "favorite", "unfavorite"):
        p_op = psub.add_parser(op)
        p_op.add_argument("name")

    return parser


def run_cli(args: argparse.Namespace, client: APIClient) -> int:
    def done(ok: bool, data: dict, text: str | None = None) -> int:
        if args.as_json:
            print(json.dumps(data, indent=2))
        elif ok:
            print(text if text is not None else data.get("message", "OK"))
        else:
            print(f"Error: {data.get('error', data)}", file=sys.stderr)
        return 0 if ok else 1

    cmd = args.cmd
    if cmd == "status":
        ok, d = client.call("GET", "/api/state")
        if not ok or args.as_json:
            return done(ok, d)
        tv = d.get("tv", {})
        if not tv.get("reachable"):
            return done(False, {"error": tv.get("error", "TV unreachable")})
        app = tv.get("active_app", {})
        pl = tv.get("player", {})
        lines = [
            f"{tv.get('name', 'Roku TV')} (via {client.base_url})",
            f"Power:  {tv.get('power_mode')}",
            f"App:    {app.get('name') or 'Home'} ({app.get('id', '')})",
            f"Player: {pl.get('state', 'close')} ({pl.get('position_ms', 0) // 1000}s)",
            f"Alarms: {len(d.get('alarms', []))} | Timers: {len(d.get('timers', []))}",
        ]
        return done(True, d, "\n".join(lines))

    if cmd == "apps":
        ok, d = client.call("GET", "/api/apps")
        if not ok or args.as_json:
            return done(ok, d)
        return done(True, d, "\n".join(f"{a['id']:<16} {a['name']}" for a in d.get("apps", [])))

    if cmd in ("on", "off"):
        return done(*client.call("POST", "/api/power", {"action": cmd}))

    if cmd in ("hdmi1", "computer", "jellyfin", "netflix", "prime", "disney"):
        return done(*client.call("POST", "/api/app", {"target": cmd}))

    if cmd == "app":
        return done(*client.call("POST", "/api/app", {"target": " ".join(args.target)}))

    if cmd == "key":
        return done(*client.call("POST", "/api/key", {"key": args.key, "count": args.count}))

    if cmd == "type":
        return done(*client.call("POST", "/api/type", {"text": " ".join(args.text)}))

    if cmd == "vol":
        m = args.mode.lower()
        if m == "mute":
            payload = {"mode": "mute"}
        elif m in ("up", "down"):
            payload = {"mode": m, "value": args.value if args.value is not None else 1}
        elif m == "set":
            if args.value is None:
                return done(False, {"error": "Usage: tv vol set <0-50>"})
            payload = {"mode": "set", "value": args.value}
        elif re.fullmatch(r"[+-]\d+", m):
            n = int(m)
            payload = {"mode": "up" if n >= 0 else "down", "value": abs(n)}
        else:
            return done(False, {"error": "Usage: tv vol up [N] | down [N] | +N | -N | mute | set <0-50>"})
        return done(*client.call("POST", "/api/volume", payload, timeout=25.0))

    if cmd in ("spotify", "youtube"):
        return done(*client.call("POST", f"/api/{cmd}", {
            "target": args.target, "volume": args.volume, "verify": args.verify, "shuffle": args.shuffle,
        }, timeout=35.0))

    if cmd == "sleep":
        return done(*client.call("POST", "/api/timers", {"name": "sleep", "duration": args.duration, "action": "off"}))

    if cmd == "alarm":
        if args.acmd == "list":
            ok, d = client.call("GET", "/api/alarms")
            if not ok or args.as_json:
                return done(ok, d)
            alarms = d.get("alarms", [])
            if not alarms:
                return done(True, d, "No alarms configured.")
            lines = [
                f"[{'ON ' if a.get('enabled') else 'OFF'}] {a['name']} | {a['days']} @ {a.get('time_12h') or a['time']} | {format_alarm_sources(a)}"
                + (f" vol={a['volume']}" if a.get("volume") is not None else "")
                + (f" (next: {a['next_trigger']})" if a.get("next_trigger") else "")
                for a in alarms
            ]
            return done(True, d, "\n".join(lines))
        if args.acmd == "add":
            if args.source:
                try:
                    sources = [parse_source_spec(s, default_shuffle=args.shuffle) for s in args.source]
                except ValueError as exc:
                    return done(False, {"error": str(exc)})
                return done(*client.call("POST", "/api/alarms", {
                    "name": args.name, "time": args.time, "days": args.days,
                    "source_mode": args.source_mode, "sources": sources,
                    "volume": args.volume, "enabled": not args.disabled,
                }))
            action, target = args.action, args.target
            for short in ("spotify", "youtube", "app"):
                if getattr(args, short) is not None:
                    action, target = short, getattr(args, short)
            if args.on:
                action = "on"
            elif args.off:
                action = "off"
            return done(*client.call("POST", "/api/alarms", {
                "name": args.name, "time": args.time, "days": args.days,
                "action": action, "target": target, "shuffle": args.shuffle,
                "volume": args.volume, "enabled": not args.disabled,
            }))
        if args.acmd == "rename":
            return done(*client.call("PATCH", f"/api/alarms/{urllib.parse.quote(args.old_name)}", {"name": args.new_name}))
        if args.acmd == "edit":
            patch_body: dict = {}
            if args.name is not None:
                patch_body["name"] = args.name
            if args.time is not None:
                patch_body["time"] = args.time
            if args.days is not None:
                patch_body["days"] = args.days
            if args.source_mode is not None:
                patch_body["source_mode"] = args.source_mode
            if args.source:
                try:
                    patch_body["sources"] = [parse_source_spec(s, default_shuffle=bool(args.shuffle)) for s in args.source]
                except ValueError as exc:
                    return done(False, {"error": str(exc)})
            elif args.shuffle is not None:
                patch_body["shuffle"] = args.shuffle
            if args.clear_volume:
                patch_body["volume"] = None
            elif args.volume is not None:
                patch_body["volume"] = args.volume
            if args.enable:
                patch_body["enabled"] = True
            elif args.disable:
                patch_body["enabled"] = False
            if not patch_body:
                return done(False, {"error": "Provide at least one field to update (e.g. --time, --days, --source, --volume, --name)"})
            return done(*client.call("PATCH", f"/api/alarms/{urllib.parse.quote(args.target_name)}", patch_body))
        if args.acmd in ("enable", "disable"):
            return done(*client.call("PATCH", f"/api/alarms/{urllib.parse.quote(args.name)}", {"enabled": args.acmd == "enable"}))
        if args.acmd == "rm":
            return done(*client.call("DELETE", f"/api/alarms/{urllib.parse.quote(args.name)}"))
        if args.acmd == "test":
            return done(*client.call("POST", f"/api/alarms/{urllib.parse.quote(args.name)}/test", {}, timeout=35.0))

    if cmd == "timer":
        if args.tcmd == "list":
            ok, d = client.call("GET", "/api/timers")
            if not ok or args.as_json:
                return done(ok, d)
            timers = d.get("timers", [])
            if not timers:
                return done(True, d, "No active timers.")
            lines = [f"{t['name']} | in {fmt_rem(t['remaining_s'])} (at {t['fire_at'][11:19]}) | {format_source_summary(t)}" for t in timers]
            return done(True, d, "\n".join(lines))
        if args.tcmd == "sleep":
            return done(*client.call("POST", "/api/timers", {"name": "sleep", "duration": args.duration, "action": "off"}))
        if args.tcmd == "add":
            return done(*client.call("POST", "/api/timers", {
                "name": args.name, "duration": args.duration, "action": args.action,
                "target": args.target, "shuffle": args.shuffle, "volume": args.volume,
            }))
        if args.tcmd in ("cancel", "rm"):
            return done(*client.call("DELETE", f"/api/timers/{urllib.parse.quote(args.name)}"))

    if cmd == "preset":
        if args.pcmd == "list":
            ok, d = client.call("GET", "/api/presets")
            if not ok or args.as_json:
                return done(ok, d)
            presets = d.get("presets", [])
            if not presets:
                return done(True, d, "No presets saved.")
            lines = [
                ("[fav] " if p.get("favorite") else "")
                + f"{p['name']} | {format_source_summary(p)}"
                + (f" vol={p['volume']}" if p.get("volume") is not None else "")
                for p in presets
            ]
            return done(True, d, "\n".join(lines))
        if args.pcmd == "add":
            return done(*client.call("POST", "/api/presets", {
                "name": args.name, "action": args.action, "target": args.target,
                "shuffle": args.shuffle, "favorite": args.favorite, "volume": args.volume,
            }))
        if args.pcmd == "edit":
            patch_body: dict = {}
            if args.name is not None:
                patch_body["name"] = args.name
            if args.action is not None:
                patch_body["action"] = args.action
            if args.target is not None:
                patch_body["target"] = args.target
            if args.shuffle is not None:
                patch_body["shuffle"] = args.shuffle
            if args.favorite is not None:
                patch_body["favorite"] = args.favorite
            if args.clear_volume:
                patch_body["volume"] = None
            elif args.volume is not None:
                patch_body["volume"] = args.volume
            if not patch_body:
                return done(False, {"error": "Provide at least one field to update (e.g. --name, --action, --target, --volume, --favorite)"})
            return done(*client.call("PATCH", f"/api/presets/{urllib.parse.quote(args.target_name)}", patch_body))
        if args.pcmd in ("favorite", "unfavorite"):
            return done(*client.call("PATCH", f"/api/presets/{urllib.parse.quote(args.name)}", {"favorite": args.pcmd == "favorite"}))
        if args.pcmd == "run":
            return done(*client.call("POST", f"/api/presets/{urllib.parse.quote(args.name)}/run", {}))
        if args.pcmd == "rm":
            return done(*client.call("DELETE", f"/api/presets/{urllib.parse.quote(args.name)}"))

    return 1


def main() -> int:
    base_url = resolve_api_base()
    # Allow `tv vol -3` without argparse treating `-3` as an unknown short option.
    argv = sys.argv[1:]
    if len(argv) >= 2 and argv[0] == "vol" and re.fullmatch(r"-\d+", argv[1]):
        argv = ["vol", "--", *argv[1:]]

    client = APIClient(base_url)
    try:
        if argv:
            args = build_parser(base_url).parse_args(argv)
            if not args.cmd:
                build_parser(base_url).print_help()
                return 0
            return run_cli(args, client)
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            print("tv: interactive menu requires a TTY (run `tv --help` for CLI usage)", file=sys.stderr)
            return 1
        curses.wrapper(lambda stdscr: TVApp(stdscr, client).run())
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
