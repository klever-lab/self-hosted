#!/usr/bin/env python3
"""tv — Interactive TUI and CLI talking to the self-hosted TV API on Guaranine."""

from __future__ import annotations

import curses
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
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
        except Exception:
            pass
    return "https://tv.tail3a78b9.ts.net"


API_BASE = resolve_api_base()


def api_call(method: str, path: str, body: dict | None = None, timeout: float = 15.0) -> tuple[bool, dict]:
    url = API_BASE + path
    data = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method in ("POST", "PATCH") else None)
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return bool(payload.get("ok", True)), payload
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
            return False, payload
        except Exception:
            return False, {"ok": False, "error": f"HTTP {e.code}: {raw.strip()}"}
    except Exception as e:
        return False, {"ok": False, "error": str(e)}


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


class TVApp:
    TABS = ["1 Remote", "2 Media & Presets", "3 Alarms", "4 Timers"]

    def __init__(self, stdscr: curses.window) -> None:
        self.stdscr = stdscr
        self.tab = 0
        self.tv: dict = {}
        self.apps: list[dict] = []
        self.presets: list[dict] = []
        self.alarms: list[dict] = []
        self.timers: list[dict] = []
        self.clock = ""
        self.sel = [0, 0, 0, 0]
        self.toast = f"API: {API_BASE}"
        self.toast_err = False
        self.last_refresh = 0.0

    def set_toast(self, msg: str, err: bool = False) -> None:
        self.toast = msg
        self.toast_err = err

    def refresh(self, full: bool = False) -> None:
        ok, data = api_call("GET", "/api/state" + ("" if full else "?fast=1"), timeout=8.0)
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
        ok, data = api_call("POST", "/api/key", {"key": roku_key, "count": 1}, timeout=5.0)
        if ok:
            self.set_toast(label or data.get("message", f"Sent {roku_key}"))
        else:
            self.set_toast(f"Key failed: {data.get('error')}", err=True)

    def prompt_input(self, title: str, default: str = "", hint: str = "") -> str | None:
        h, w = self.stdscr.getmaxyx()
        bw = min(max(50, w - 8), 86)
        bh = 7 if hint else 6
        y0 = max(1, (h - bh) // 2)
        x0 = max(1, (w - bw) // 2)
        win = curses.newwin(bh, bw, y0, x0)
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
                visible = text[offset:offset + field_w]
                win.addnstr(field_y, 2, "> " + visible.ljust(field_w), bw - 4, curses.color_pair(6))
                win.addnstr(bh - 1, 2, " Enter: confirm | Esc: cancel ", bw - 4, curses.color_pair(5))
                win.move(field_y, 4 + (pos - offset))
                win.refresh()
                ch = win.get_wch()
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    return "".join(buf).strip()
                if ch == "\x1b":
                    return None
                if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    if pos > 0:
                        buf.pop(pos - 1)
                        pos -= 1
                elif ch == curses.KEY_DC:
                    if pos < len(buf):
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
        y0 = max(1, (h - bh) // 2)
        x0 = max(1, (w - bw) // 2)
        win = curses.newwin(bh, bw, y0, x0)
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
                prefix = "▸ " if row == idx else "  "
                win.addnstr(2 + i, 2, (prefix + label).ljust(bw - 4), bw - 4, attr)
            win.addnstr(bh - 1, 2, " ↑/↓ move | Enter select | Esc cancel ", bw - 4, curses.color_pair(5))
            win.refresh()
            ch = win.getch()
            if ch in (27, ord("q")):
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
            err = self.tv.get("error", "Connecting...")
            self.stdscr.addnstr(1, 2, f"TV status unavailable: {err}", w - 4, curses.color_pair(7))

        tx = 2
        for i, name in enumerate(self.TABS):
            label = f" {name} "
            attr = (curses.color_pair(6) | curses.A_BOLD) if i == self.tab else curses.color_pair(5)
            self.stdscr.addnstr(4, tx, label, max(0, w - tx - 1), attr)
            tx += len(label) + 1
        self.stdscr.hline(5, 1, curses.ACS_HLINE, w - 2)

        body_top, body_bot = 6, h - 3
        if self.tab == 0:
            self._draw_remote(body_top, body_bot, w)
        elif self.tab == 1:
            self._draw_media(body_top, body_bot, w)
        elif self.tab == 2:
            self._draw_alarms(body_top, body_bot, w)
        elif self.tab == 3:
            self._draw_timers(body_top, body_bot, w)

        self.stdscr.hline(h - 3, 1, curses.ACS_HLINE, w - 2)
        t_attr = curses.color_pair(7) if self.toast_err else curses.color_pair(3)
        self.stdscr.addnstr(h - 2, 2, self.toast, w - 4, t_attr)
        foot = f"Tabs: 1-4 / Tab | r: Refresh | q: Quit | Web: {API_BASE}"
        self.stdscr.addnstr(h - 1, 2, foot, w - 4, curses.color_pair(5))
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
            y = top + idx
            if y >= bot:
                break
            attr = (curses.color_pair(2) | curses.A_BOLD) if heading else curses.color_pair(1)
            self.stdscr.addnstr(y, 2, text, w - 4, attr)

    def _draw_media(self, top: int, bot: int, w: int) -> None:
        self.stdscr.addnstr(top, 2, "SAVED PRESETS  (Enter: Play | s: Play Spotify URL | y: Play YouTube URL | a: Add | d: Delete)", w - 4, curses.color_pair(2) | curses.A_BOLD)
        if not self.presets:
            self.stdscr.addnstr(top + 2, 4, "No presets saved yet. Press 'a' to add one, or 's'/'y' to play a URL now.", w - 6, curses.color_pair(5))
            return
        self.sel[1] = max(0, min(self.sel[1], len(self.presets) - 1))
        for i, p in enumerate(self.presets):
            y = top + 2 + i
            if y >= bot:
                break
            vol = f" vol={p['volume']}" if p.get("volume") is not None else ""
            line = f"{'▸ ' if i == self.sel[1] else '  '}{p['name']:<22}  {p['action']:<8}  {p['target']}{vol}"
            attr = (curses.color_pair(6) | curses.A_BOLD) if i == self.sel[1] else curses.color_pair(1)
            self.stdscr.addnstr(y, 2, line, w - 4, attr)

    def _draw_alarms(self, top: int, bot: int, w: int) -> None:
        self.stdscr.addnstr(top, 2, "NAMED ALARMS  (n: New | e/Space: Toggle | t: Test now | R: Rename | d: Delete)", w - 4, curses.color_pair(2) | curses.A_BOLD)
        if not self.alarms:
            self.stdscr.addnstr(top + 2, 4, "No alarms yet. Press 'n' to create your first named alarm!", w - 6, curses.color_pair(5))
            return
        self.sel[2] = max(0, min(self.sel[2], len(self.alarms) - 1))
        for i, a in enumerate(self.alarms):
            y = top + 2 + i
            if y >= bot:
                break
            state = "ON " if a.get("enabled") else "OFF"
            vol = f" v={a['volume']}" if a.get("volume") is not None else ""
            tgt = f" {a['target']}" if a.get("target") else ""
            nxt = f"  next: {a['next_trigger']}" if a.get("next_trigger") else ""
            line = f"{'▸ ' if i == self.sel[2] else '  '}[{state}] {a['name']:<16} {a['days']:<10} @ {a['time']}  {a['action']}{vol}{tgt}{nxt}"
            attr = (curses.color_pair(6) | curses.A_BOLD) if i == self.sel[2] else (curses.color_pair(3) if a.get("enabled") else curses.color_pair(5))
            self.stdscr.addnstr(y, 2, line, w - 4, attr)

    def _draw_timers(self, top: int, bot: int, w: int) -> None:
        self.stdscr.addnstr(top, 2, "COUNTDOWN TIMERS  (z: Quick Sleep Timer | n: New Timer | d: Cancel)", w - 4, curses.color_pair(2) | curses.A_BOLD)
        if not self.timers:
            self.stdscr.addnstr(top + 2, 4, "No active timers. Press 'z' for a quick sleep timer (turns TV off) or 'n' for a custom timer.", w - 6, curses.color_pair(5))
            return
        self.sel[3] = max(0, min(self.sel[3], len(self.timers) - 1))
        for i, t in enumerate(self.timers):
            y = top + 2 + i
            if y >= bot:
                break
            rem = fmt_rem(t.get("remaining_s", 0))
            at = t.get("fire_at", "")[11:19]
            tgt = f" {t['target']}" if t.get("target") else ""
            line = f"{'▸ ' if i == self.sel[3] else '  '}{t['name']:<18} in {rem:<10} (at {at})  ->  {t['action']}{tgt}"
            attr = (curses.color_pair(6) | curses.A_BOLD) if i == self.sel[3] else curses.color_pair(4)
            self.stdscr.addnstr(y, 2, line, w - 4, attr)

    def wizard_new_alarm(self) -> None:
        name = self.prompt_input("Alarm Name", hint="e.g. Morning, Gym, Bedtime Off")
        if not name:
            return
        t_str = self.prompt_input("Alarm Time", default="07:30", hint="24h HH:MM or 12h like 7:30am (America/New_York)")
        if not t_str:
            return
        days = self.prompt_choice("Repeat Schedule", [
            ("weekdays", "Weekdays (Mon-Fri)"),
            ("daily", "Every day"),
            ("weekends", "Weekends (Sat-Sun)"),
            ("once", "Once (next occurrence)"),
            ("custom", "Custom days (e.g. Mon,Wed,Fri)..."),
        ])
        if not days:
            return
        if days == "custom":
            days = self.prompt_input("Custom Days", default="Mon,Wed,Fri")
            if not days:
                return
        action = self.prompt_choice("Action", [
            ("spotify", "Play Spotify playlist / album / track"),
            ("youtube", "Play YouTube video / playlist"),
            ("app", "Launch TV App / HDMI input"),
            ("on", "Turn TV On"),
            ("off", "Turn TV Off"),
        ])
        if not action:
            return
        target = ""
        if action == "spotify":
            default_sp = self.presets[0]["target"] if self.presets and self.presets[0]["action"] == "spotify" else ""
            target = self.prompt_input("Spotify Playlist / Album / Track URL or URI", default=default_sp)
            if target is None:
                return
        elif action == "youtube":
            target = self.prompt_input("YouTube Video or Playlist URL / ID")
            if target is None:
                return
        elif action == "app":
            opts = [(a["id"], f"{a['name']} ({a['id']})") for a in self.apps] or [("tvinput.hdmi1", "Computer (HDMI 1)")]
            target = self.prompt_choice("Choose App / Input", opts) or ""
            if not target:
                return
        vol_str = ""
        if action != "off":
            vol_str = self.prompt_input("Volume (optional, 0-50)", default="", hint="Leave blank to keep current TV volume") or ""
        payload = {
            "name": name, "time": t_str, "days": days, "action": action,
            "target": target, "volume": int(vol_str) if vol_str.strip() else None,
        }
        ok, data = api_call("POST", "/api/alarms", payload)
        self.set_toast(data.get("message") if ok else str(data.get("error")), err=not ok)
        self.refresh()

    def wizard_new_timer(self, quick_sleep: bool = False) -> None:
        if quick_sleep:
            dur = self.prompt_input("Sleep Timer Duration (turns TV OFF)", default="30m", hint="e.g. 15m, 45m, 1h")
            if not dur:
                return
            payload = {"name": "sleep", "duration": dur, "action": "off"}
        else:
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
            if action == "spotify":
                target = self.prompt_input("Spotify URL / URI") or ""
            elif action == "youtube":
                target = self.prompt_input("YouTube URL / ID") or ""
            elif action == "app":
                opts = [(a["id"], f"{a['name']} ({a['id']})") for a in self.apps]
                target = self.prompt_choice("Choose App", opts) or ""
            payload = {"name": name, "duration": dur, "action": action, "target": target}
        ok, data = api_call("POST", "/api/timers", payload)
        self.set_toast(data.get("message") if ok else str(data.get("error")), err=not ok)
        self.refresh()

    def wizard_new_preset(self) -> None:
        name = self.prompt_input("Preset Name", hint="e.g. Chill Lofi, Morning Jazz")
        if not name:
            return
        action = self.prompt_choice("Preset Type", [
            ("spotify", "Spotify playlist / album / track"),
            ("youtube", "YouTube video / playlist"),
            ("app", "TV App / HDMI Input"),
        ])
        if not action:
            return
        target = self.prompt_input("URL / URI / App ID")
        if not target:
            return
        vol_str = self.prompt_input("Volume (optional, 0-50)", default="") or ""
        payload = {"name": name, "action": action, "target": target, "volume": int(vol_str) if vol_str.strip() else None}
        ok, data = api_call("POST", "/api/presets", payload)
        self.set_toast(data.get("message") if ok else str(data.get("error")), err=not ok)
        self.refresh()

    def run(self) -> None:
        curses.curs_set(0)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, -1, -1)
        curses.init_pair(2, curses.COLOR_CYAN, -1)
        curses.init_pair(3, curses.COLOR_GREEN, -1)
        curses.init_pair(4, curses.COLOR_YELLOW, -1)
        curses.init_pair(5, curses.COLOR_WHITE, -1)
        curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(7, curses.COLOR_RED, -1)

        self.stdscr.timeout(1000)
        self.refresh(full=True)

        while True:
            if time.monotonic() - self.last_refresh > 4.0:
                self.refresh(full=False)
            self.draw()
            ch = self.stdscr.getch()
            if ch == -1:
                continue
            if ch in (ord("q"), ord("Q")):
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
                    ok, d = api_call("POST", "/api/power", {"action": "on"})
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()
                elif ch == ord("O"):
                    ok, d = api_call("POST", "/api/power", {"action": "off"})
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()
                elif ch in (ord("+"), ord("=")):
                    self.quick_key("VolumeUp", "Volume +")
                elif ch == ord("-"):
                    self.quick_key("VolumeDown", "Volume -")
                elif ch == ord("m"):
                    self.quick_key("VolumeMute", "Mute toggled")
                elif ch == ord("v"):
                    lvl = self.prompt_input("Set Normalized Volume (0-50)", default="14")
                    if lvl:
                        self.set_toast(f"Normalizing volume to {lvl}...")
                        self.draw()
                        ok, d = api_call("POST", "/api/volume", {"mode": "set", "value": int(lvl)}, timeout=20.0)
                        self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                elif ch in (curses.KEY_UP, ord("k")):
                    self.quick_key("Up")
                elif ch in (curses.KEY_DOWN, ord("j")):
                    self.quick_key("Down")
                elif ch in (curses.KEY_LEFT, ord("h")):
                    self.quick_key("Left")
                elif ch in (curses.KEY_RIGHT, ord("l")):
                    self.quick_key("Right")
                elif ch in (10, 13, curses.KEY_ENTER):
                    self.quick_key("Select")
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    self.quick_key("Back")
                elif ch == ord("H"):
                    self.quick_key("Home")
                elif ch == ord(" "):
                    self.quick_key("Play", "Play / Pause")
                elif ch == ord("["):
                    self.quick_key("Rev", "Rewind")
                elif ch == ord("]"):
                    self.quick_key("Fwd", "Fast Forward")
                elif ch == ord("i"):
                    self.quick_key("Info", "Info (*)")
                elif ch == ord("/"):
                    txt = self.prompt_input("Type Text on TV")
                    if txt:
                        ok, d = api_call("POST", "/api/type", {"text": txt})
                        self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                elif ch in (ord("c"), ord("s"), ord("y"), ord("f")):
                    target = {ord("c"): "hdmi1", ord("s"): "spotify", ord("y"): "youtube", ord("f"): "jellyfin"}[ch]
                    ok, d = api_call("POST", "/api/app", {"target": target})
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()
                elif ch == ord("a"):
                    if not self.apps:
                        self.refresh(full=True)
                    opts = [(a["id"], f"{a['name']}  ({a['id']})") for a in self.apps]
                    chosen = self.prompt_choice("Launch Installed App", opts)
                    if chosen:
                        ok, d = api_call("POST", "/api/app", {"target": chosen})
                        self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                        self.refresh()

            elif self.tab == 1:
                if ch in (curses.KEY_UP, ord("k")) and self.presets:
                    self.sel[1] = (self.sel[1] - 1) % len(self.presets)
                elif ch in (curses.KEY_DOWN, ord("j")) and self.presets:
                    self.sel[1] = (self.sel[1] + 1) % len(self.presets)
                elif ch in (10, 13, curses.KEY_ENTER) and self.presets:
                    p = self.presets[self.sel[1]]
                    self.set_toast(f"Launching '{p['name']}'...")
                    self.draw()
                    ok, d = api_call("POST", f"/api/presets/{urllib.parse.quote(p['slug'])}/run", {})
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()
                elif ch == ord("s"):
                    url = self.prompt_input("Play Spotify URL or URI")
                    if url:
                        ok, d = api_call("POST", "/api/spotify", {"target": url})
                        self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                        self.refresh()
                elif ch == ord("y"):
                    url = self.prompt_input("Play YouTube Video or Playlist URL / ID")
                    if url:
                        ok, d = api_call("POST", "/api/youtube", {"target": url})
                        self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                        self.refresh()
                elif ch == ord("a"):
                    self.wizard_new_preset()
                elif ch == ord("d") and self.presets:
                    p = self.presets[self.sel[1]]
                    ok, d = api_call("DELETE", f"/api/presets/{urllib.parse.quote(p['slug'])}")
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()

            elif self.tab == 2:
                if ch in (curses.KEY_UP, ord("k")) and self.alarms:
                    self.sel[2] = (self.sel[2] - 1) % len(self.alarms)
                elif ch in (curses.KEY_DOWN, ord("j")) and self.alarms:
                    self.sel[2] = (self.sel[2] + 1) % len(self.alarms)
                elif ch == ord("n"):
                    self.wizard_new_alarm()
                elif ch in (ord("e"), ord(" ")) and self.alarms:
                    a = self.alarms[self.sel[2]]
                    ok, d = api_call("PATCH", f"/api/alarms/{urllib.parse.quote(a['slug'])}", {"enabled": not a.get("enabled")})
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()
                elif ch == ord("R") and self.alarms:
                    a = self.alarms[self.sel[2]]
                    new_name = self.prompt_input(f"Rename Alarm '{a['name']}'", default=a["name"])
                    if new_name and new_name != a["name"]:
                        ok, d = api_call("PATCH", f"/api/alarms/{urllib.parse.quote(a['slug'])}", {"name": new_name})
                        self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                        self.refresh()
                elif ch == ord("t") and self.alarms:
                    a = self.alarms[self.sel[2]]
                    self.set_toast(f"Test-firing '{a['name']}'...")
                    self.draw()
                    ok, d = api_call("POST", f"/api/alarms/{urllib.parse.quote(a['slug'])}/test", {}, timeout=35.0)
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()
                elif ch == ord("d") and self.alarms:
                    a = self.alarms[self.sel[2]]
                    ok, d = api_call("DELETE", f"/api/alarms/{urllib.parse.quote(a['slug'])}")
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()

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
                    t = self.timers[self.sel[3]]
                    ok, d = api_call("DELETE", f"/api/timers/{urllib.parse.quote(t['slug'])}")
                    self.set_toast(d.get("message") if ok else str(d.get("error")), err=not ok)
                    self.refresh()


HELP_TEXT = f"""tv — Control your Hisense Roku TV, alarms, and timers (cluster API: {API_BASE})

Interactive Menu:
  tv                                        Open interactive TUI menu

Quick Controls:
  tv status                                 Show power, active app, playback, alarms & timers
  tv on | tv off                            Turn TV on or off
  tv vol up [N] | down [N] | +N | -N | mute Adjust volume
  tv vol set <0-50>                         Normalize volume to exact level
  tv hdmi1 | tv app <name-or-id> | tv apps  Switch input or launch any Roku app
  tv spotify [url-or-uri] [--volume N]      Wake TV & play Spotify playlist/album/track
  tv youtube [url-or-id] [--volume N]       Wake TV & play YouTube video or playlist
  tv key <KeyName> [--count N]              Send Roku remote key (Home, Back, Play, Up, ...)
  tv type "<text>"                          Type text into TV search/input field

Named Alarms (run 24/7 on Guaranine cluster, shared with Web UI):
  tv alarm list
  tv alarm add <name> --time 07:30 [--days weekdays|daily|weekends|once|Mon,Wed]
               (--spotify <url> | --youtube <url> | --app <name> | --on | --off)
               [--volume 14]
  tv alarm enable|disable|rm|test <name>
  tv alarm rename <old> <new>

Countdown Timers:
  tv timer list
  tv timer sleep <30m|1h>                   Quick sleep timer (turns TV off)
  tv timer add <name> --in <20m|1h30m> --action <off|on|spotify|youtube|app> [--target ...]
  tv timer cancel <name>

Presets:
  tv preset list | run <name> | rm <name>
  tv preset add <name> --action <spotify|youtube|app> --target <url> [--volume N]
"""


def parse_flags(tokens: list[str]) -> tuple[list[str], dict[str, str | bool]]:
    pos: list[str] = []
    flags: dict[str, str | bool] = {}
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.startswith("--"):
            key = t[2:]
            if key in ("on", "off", "disabled", "verify", "json"):
                flags[key] = True
                i += 1
            elif i + 1 < len(tokens):
                flags[key] = tokens[i + 1]
                i += 2
            else:
                raise ValueError(f"Missing value for {t}")
        else:
            pos.append(t)
            i += 1
    return pos, flags


def run_cli(argv: list[str]) -> int:
    if argv[0] in ("-h", "--help", "help"):
        print(HELP_TEXT.rstrip())
        return 0

    pos, flags = parse_flags(argv)
    as_json = bool(flags.get("json"))
    cmd = pos[0].lower()

    def done(ok: bool, data: dict, text: str | None = None) -> int:
        if as_json:
            print(json.dumps(data, indent=2))
        elif ok:
            print(text if text is not None else data.get("message", "OK"))
        else:
            print(f"Error: {data.get('error', data)}", file=sys.stderr)
        return 0 if ok else 1

    if cmd == "status":
        ok, d = api_call("GET", "/api/state")
        if not ok or as_json:
            return done(ok, d)
        tv = d.get("tv", {})
        if not tv.get("reachable"):
            return done(False, {"error": tv.get("error", "TV unreachable")})
        app = tv.get("active_app", {})
        pl = tv.get("player", {})
        lines = [
            f"{tv.get('name', 'Roku TV')} (via {API_BASE})",
            f"Power:  {tv.get('power_mode')}",
            f"App:    {app.get('name') or 'Home'} ({app.get('id', '')})",
            f"Player: {pl.get('state', 'close')} ({pl.get('position_ms', 0) // 1000}s)",
            f"Alarms: {len(d.get('alarms', []))} | Timers: {len(d.get('timers', []))}",
        ]
        return done(True, d, "\n".join(lines))

    if cmd == "apps":
        ok, d = api_call("GET", "/api/apps")
        if not ok or as_json:
            return done(ok, d)
        return done(True, d, "\n".join(f"{a['id']:<16} {a['name']}" for a in d.get("apps", [])))

    if cmd in ("on", "off"):
        return done(*api_call("POST", "/api/power", {"action": cmd}))

    if cmd in ("hdmi1", "computer", "jellyfin", "netflix", "prime", "disney"):
        return done(*api_call("POST", "/api/app", {"target": cmd}))

    if cmd == "app":
        if len(pos) < 2:
            raise ValueError("Usage: tv app <name-or-id>")
        return done(*api_call("POST", "/api/app", {"target": " ".join(pos[1:])}))

    if cmd == "key":
        if len(pos) < 2:
            raise ValueError("Usage: tv key <KeyName> [--count N]")
        return done(*api_call("POST", "/api/key", {"key": pos[1], "count": int(flags.get("count", 1))}))

    if cmd == "type":
        if len(pos) < 2:
            raise ValueError('Usage: tv type "<text>"')
        return done(*api_call("POST", "/api/type", {"text": " ".join(pos[1:])}))

    if cmd == "vol":
        if len(pos) < 2:
            raise ValueError("Usage: tv vol up [N] | down [N] | +N | -N | mute | set <0-50>")
        m = pos[1].lower()
        if m == "mute":
            payload = {"mode": "mute"}
        elif m in ("up", "down"):
            payload = {"mode": m, "value": int(pos[2]) if len(pos) > 2 else 1}
        elif m == "set":
            if len(pos) < 3:
                raise ValueError("Usage: tv vol set <0-50>")
            payload = {"mode": "set", "value": int(pos[2])}
        elif re.fullmatch(r"[+-]\d+", m):
            n = int(m)
            payload = {"mode": "up" if n >= 0 else "down", "value": abs(n)}
        else:
            raise ValueError("Usage: tv vol up [N] | down [N] | +N | -N | mute | set <0-50>")
        return done(*api_call("POST", "/api/volume", payload, timeout=25.0))

    if cmd in ("spotify", "youtube"):
        target = pos[1] if len(pos) > 1 else ""
        vol = int(flags["volume"]) if "volume" in flags else None
        return done(*api_call("POST", f"/api/{cmd}", {"target": target, "volume": vol, "verify": bool(flags.get("verify"))}, timeout=35.0))

    if cmd == "sleep":
        if len(pos) < 2:
            raise ValueError("Usage: tv sleep <30m|1h>")
        return done(*api_call("POST", "/api/timers", {"name": "sleep", "duration": pos[1], "action": "off"}))

    if cmd == "alarm":
        if len(pos) < 2:
            raise ValueError("Usage: tv alarm list|add|enable|disable|rename|rm|test ...")
        op = pos[1].lower()
        if op == "list":
            ok, d = api_call("GET", "/api/alarms")
            if not ok or as_json:
                return done(ok, d)
            alarms = d.get("alarms", [])
            if not alarms:
                return done(True, d, "No alarms configured.")
            lines = []
            for a in alarms:
                st = "ON " if a.get("enabled") else "OFF"
                vol = f" vol={a['volume']}" if a.get("volume") is not None else ""
                tgt = f" {a['target']}" if a.get("target") else ""
                nxt = f" (next: {a['next_trigger']})" if a.get("next_trigger") else ""
                lines.append(f"[{st}] {a['name']} | {a['days']} @ {a['time']} | {a['action']}{tgt}{vol}{nxt}")
            return done(True, d, "\n".join(lines))
        if op == "add":
            if len(pos) < 3:
                raise ValueError("Usage: tv alarm add <name> --time HH:MM [--days ...] (--spotify <url>|...)")
            name = pos[2]
            action = str(flags.get("action", ""))
            target = str(flags.get("target", ""))
            for short in ("spotify", "youtube", "app"):
                if short in flags:
                    action, target = short, str(flags[short])
            for short in ("on", "off"):
                if flags.get(short):
                    action = short
            payload = {
                "name": name,
                "time": str(flags.get("time", "")),
                "days": str(flags.get("days", "daily")),
                "action": action,
                "target": target,
                "volume": int(flags["volume"]) if "volume" in flags else None,
                "enabled": not bool(flags.get("disabled")),
            }
            return done(*api_call("POST", "/api/alarms", payload))
        if op == "rename":
            if len(pos) < 4:
                raise ValueError("Usage: tv alarm rename <old> <new>")
            return done(*api_call("PATCH", f"/api/alarms/{urllib.parse.quote(pos[2])}", {"name": pos[3]}))
        if op in ("enable", "disable"):
            if len(pos) < 3:
                raise ValueError(f"Usage: tv alarm {op} <name>")
            return done(*api_call("PATCH", f"/api/alarms/{urllib.parse.quote(pos[2])}", {"enabled": op == "enable"}))
        if op == "rm":
            if len(pos) < 3:
                raise ValueError("Usage: tv alarm rm <name>")
            return done(*api_call("DELETE", f"/api/alarms/{urllib.parse.quote(pos[2])}"))
        if op == "test":
            if len(pos) < 3:
                raise ValueError("Usage: tv alarm test <name>")
            return done(*api_call("POST", f"/api/alarms/{urllib.parse.quote(pos[2])}/test", {}, timeout=35.0))
        raise ValueError(f"Unknown alarm subcommand: {op}")

    if cmd == "timer":
        if len(pos) < 2:
            raise ValueError("Usage: tv timer list|sleep|add|cancel ...")
        op = pos[1].lower()
        if op == "list":
            ok, d = api_call("GET", "/api/timers")
            if not ok or as_json:
                return done(ok, d)
            timers = d.get("timers", [])
            if not timers:
                return done(True, d, "No active timers.")
            lines = [f"{t['name']} | in {fmt_rem(t['remaining_s'])} (at {t['fire_at'][11:19]}) | {t['action']} {t.get('target','')}".rstrip() for t in timers]
            return done(True, d, "\n".join(lines))
        if op == "sleep":
            if len(pos) < 3:
                raise ValueError("Usage: tv timer sleep <30m|1h>")
            return done(*api_call("POST", "/api/timers", {"name": "sleep", "duration": pos[2], "action": "off"}))
        if op == "add":
            if len(pos) < 3:
                raise ValueError("Usage: tv timer add <name> --in <30m> --action <off|spotify|...> [--target ...]")
            payload = {
                "name": pos[2],
                "duration": str(flags.get("in", "")),
                "action": str(flags.get("action", "off")),
                "target": str(flags.get("target", "")),
                "volume": int(flags["volume"]) if "volume" in flags else None,
            }
            return done(*api_call("POST", "/api/timers", payload))
        if op in ("cancel", "rm"):
            if len(pos) < 3:
                raise ValueError("Usage: tv timer cancel <name>")
            return done(*api_call("DELETE", f"/api/timers/{urllib.parse.quote(pos[2])}"))
        raise ValueError(f"Unknown timer subcommand: {op}")

    if cmd == "preset":
        if len(pos) < 2:
            raise ValueError("Usage: tv preset list|add|run|rm ...")
        op = pos[1].lower()
        if op == "list":
            ok, d = api_call("GET", "/api/presets")
            if not ok or as_json:
                return done(ok, d)
            presets = d.get("presets", [])
            if not presets:
                return done(True, d, "No presets saved.")
            lines = [f"{p['name']} | {p['action']} {p['target']}" + (f" vol={p['volume']}" if p.get("volume") is not None else "") for p in presets]
            return done(True, d, "\n".join(lines))
        if op == "add":
            if len(pos) < 3:
                raise ValueError("Usage: tv preset add <name> --action <spotify|youtube|app> --target <url>")
            payload = {
                "name": pos[2],
                "action": str(flags.get("action", "")),
                "target": str(flags.get("target", "")),
                "volume": int(flags["volume"]) if "volume" in flags else None,
            }
            return done(*api_call("POST", "/api/presets", payload))
        if op == "run":
            if len(pos) < 3:
                raise ValueError("Usage: tv preset run <name>")
            return done(*api_call("POST", f"/api/presets/{urllib.parse.quote(pos[2])}/run", {}))
        if op == "rm":
            if len(pos) < 3:
                raise ValueError("Usage: tv preset rm <name>")
            return done(*api_call("DELETE", f"/api/presets/{urllib.parse.quote(pos[2])}"))
        raise ValueError(f"Unknown preset subcommand: {op}")

    raise ValueError(f"Unknown command: {cmd} (run `tv --help`)")


def main() -> int:
    argv = sys.argv[1:]
    if argv:
        try:
            return run_cli(argv)
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("tv: interactive menu requires a TTY (run `tv --help` for CLI usage)", file=sys.stderr)
        return 1
    curses.wrapper(lambda stdscr: TVApp(stdscr).run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
