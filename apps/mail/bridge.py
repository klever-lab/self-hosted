#!/usr/bin/env python3
"""Minimal HMAC-authenticated HTTP-to-SMTP bridge for Cloudflare Email Routing -> Stalwart.

Accepts raw RFC 5322 messages POSTed to /inbound by apps/mail/worker/relay.js
over a Cloudflare Access Service Token protected Tunnel, verifies the
HMAC-SHA256 signature and 5-minute replay window, and delivers into Stalwart's
internal-only SMTP listener (stalwart:25).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import smtplib
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAIL_DOMAIN = os.environ.get("MAIL_DOMAIN", "klever.lol").strip().lower()
STALWART_HOST = os.environ.get("STALWART_SMTP_HOST", "stalwart").strip()
STALWART_PORT = int(os.environ.get("STALWART_SMTP_PORT", "25"))
LISTEN_HOST = os.environ.get("BRIDGE_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("BRIDGE_LISTEN_PORT", "8081"))
SECRET_FILE = Path(os.environ.get("WEBHOOK_SECRET_FILE", "/etc/bridge-secrets/inbound-webhook-secret"))
MAX_BYTES = 26 * 1024 * 1024
REPLAY_WINDOW_SECONDS = 300


def load_secret() -> str:
    env_secret = os.environ.get("INBOUND_WEBHOOK_SECRET", "").strip()
    if env_secret:
        return env_secret
    try:
        return SECRET_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def compute_signature(secret: str, timestamp: str, env_from: str, env_to: str, raw_body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    mac.update(f"v1\n{timestamp}\n{env_from}\n{env_to}\n".encode("utf-8"))
    mac.update(raw_body)
    return "sha256=" + mac.hexdigest()


def verify_signature(
    secret: str,
    timestamp: str,
    signature: str,
    env_from: str,
    env_to: str,
    raw_body: bytes,
    *,
    now: int | None = None,
) -> tuple[bool, str]:
    if not secret:
        return False, "Inbound webhook secret is not configured"
    if not timestamp or not signature:
        return False, "Missing signature headers"
    try:
        ts = int(timestamp)
    except ValueError:
        return False, "Invalid timestamp"
    current = int(time.time() if now is None else now)
    if abs(current - ts) > REPLAY_WINDOW_SECONDS:
        return False, "Timestamp outside replay window"
    expected = compute_signature(secret, timestamp, env_from, env_to, raw_body)
    if not hmac.compare_digest(expected, signature.strip()):
        return False, "Invalid webhook signature"
    return True, "ok"


def deliver_to_stalwart(env_from: str, env_to: str, raw_body: bytes, *, host: str = STALWART_HOST, port: int = STALWART_PORT) -> tuple[int, dict]:
    if not env_to or "@" not in env_to or env_to.rsplit("@", 1)[1].lower() != MAIL_DOMAIN:
        return HTTPStatus.NOT_FOUND, {"action": "reject", "reason": "550 5.1.1 Mailbox unavailable"}
    if any(ch in env_from or ch in env_to for ch in ("\r", "\n", "\x00")):
        return HTTPStatus.UNPROCESSABLE_ENTITY, {"action": "reject", "reason": "550 5.1.3 Invalid address"}
    try:
        with smtplib.SMTP(host, port, timeout=25) as client:
            client.ehlo(f"bridge.{MAIL_DOMAIN}")
            client.sendmail(env_from, [env_to], raw_body)
        return HTTPStatus.OK, {"action": "accept", "recipient": env_to}
    except smtplib.SMTPRecipientsRefused as err:
        code, msg = next(iter(err.recipients.values()), (550, b"Mailbox unavailable"))
        text = msg.decode("utf-8", "replace") if isinstance(msg, (bytes, bytearray)) else str(msg)
        if 400 <= code < 500:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"SMTP {code}: {text[:200]}"}
        return HTTPStatus.NOT_FOUND, {"action": "reject", "reason": f"{code} {text[:200]}"}
    except smtplib.SMTPResponseException as err:
        text = err.smtp_error.decode("utf-8", "replace") if isinstance(err.smtp_error, (bytes, bytearray)) else str(err.smtp_error)
        if 500 <= err.smtp_code < 600:
            return HTTPStatus.UNPROCESSABLE_ENTITY, {"action": "reject", "reason": f"{err.smtp_code} {text[:200]}"}
        return HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"SMTP {err.smtp_code}: {text[:200]}"}
    except (smtplib.SMTPException, OSError) as err:
        return HTTPStatus.SERVICE_UNAVAILABLE, {"error": f"Stalwart delivery failed: {err}"}


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "klever-mail-bridge/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[bridge] {self.address_string()} {fmt % args}\n")

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._reply(HTTPStatus.OK, {"ok": True, "domain": MAIL_DOMAIN})
            return
        self._reply(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        if self.path != "/inbound":
            self._reply(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._reply(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
            return
        if length <= 0 or length > MAX_BYTES:
            self._reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Message empty or exceeds 25 MiB limit"})
            return
        raw_body = self.rfile.read(length)
        env_from = (self.headers.get("X-Mail-Envelope-From") or "").strip()
        env_to = (self.headers.get("X-Mail-Envelope-To") or "").strip()
        ts = (self.headers.get("X-Mail-Timestamp") or "").strip()
        sig = (self.headers.get("X-Mail-Signature") or "").strip()

        ok, reason = verify_signature(load_secret(), ts, sig, env_from, env_to, raw_body)
        if not ok:
            code = HTTPStatus.SERVICE_UNAVAILABLE if "not configured" in reason else HTTPStatus.UNAUTHORIZED
            self._reply(code, {"error": reason})
            return

        status, result = deliver_to_stalwart(env_from, env_to, raw_body)
        self._reply(status, result)


def main() -> None:
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), BridgeHandler)
    sys.stderr.write(f"[bridge] listening on {LISTEN_HOST}:{LISTEN_PORT} -> {STALWART_HOST}:{STALWART_PORT} ({MAIL_DOMAIN})\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
