/**
 * Cloudflare Email Routing relay Worker for klever.lol -> Guaranine Stalwart.
 *
 * Signs incoming raw RFC 5322 messages with HMAC-SHA256 + timestamp and
 * Cloudflare Access Service Token headers, posting to the path-locked Tunnel
 * endpoint (/inbound) handled by apps/mail/bridge.py.
 *
 *   - 2xx: accepted by Stalwart (SMTP 250).
 *   - 404 / 410 / 422: Stalwart rejected recipient (unminted/disabled) -> SMTP 550.
 *   - 5xx / network error: throw -> Cloudflare issues temporary SMTP 4xx deferral.
 */

const MAX_EMAIL_BYTES = 25 * 1024 * 1024;

function toHex(buffer) {
  return Array.from(new Uint8Array(buffer), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function signV1(secret, timestamp, envFrom, envTo, raw) {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const prefix = encoder.encode(`v1\n${timestamp}\n${envFrom}\n${envTo}\n`);
  const data = new Uint8Array(prefix.byteLength + raw.byteLength);
  data.set(prefix, 0);
  data.set(new Uint8Array(raw), prefix.byteLength);
  return `sha256=${toHex(await crypto.subtle.sign("HMAC", key, data))}`;
}

export default {
  async email(message, env) {
    if (!env.INBOUND_URL || !env.INBOUND_WEBHOOK_SECRET) {
      throw new Error("Worker is missing INBOUND_URL or INBOUND_WEBHOOK_SECRET bindings");
    }
    if (message.rawSize > MAX_EMAIL_BYTES) {
      message.setReject("552 5.3.4 Message exceeds 25 MiB limit");
      return;
    }

    const raw = await new Response(message.raw).arrayBuffer();
    const envFrom = String(message.from || "").trim();
    const envTo = String(message.to || "").trim();
    const timestamp = String(Math.floor(Date.now() / 1000));
    const signature = await signV1(env.INBOUND_WEBHOOK_SECRET, timestamp, envFrom, envTo, raw);

    const headers = {
      "Content-Type": "message/rfc822",
      "X-Mail-Envelope-From": envFrom,
      "X-Mail-Envelope-To": envTo,
      "X-Mail-Timestamp": timestamp,
      "X-Mail-Signature": signature,
    };
    if (env.CF_ACCESS_CLIENT_ID && env.CF_ACCESS_CLIENT_SECRET) {
      headers["CF-Access-Client-Id"] = env.CF_ACCESS_CLIENT_ID;
      headers["CF-Access-Client-Secret"] = env.CF_ACCESS_CLIENT_SECRET;
    }

    const response = await fetch(env.INBOUND_URL, {
      method: "POST",
      headers,
      body: raw,
      redirect: "manual",
    });

    if (response.ok) {
      return;
    }
    if (response.status === 404 || response.status === 410 || response.status === 422) {
      let reason = "550 5.1.1 Mailbox unavailable";
      try {
        const body = await response.json();
        if (body && typeof body.reason === "string" && body.reason.trim()) {
          reason = body.reason.trim();
        }
      } catch {
        // Fallback to standard 550 text.
      }
      message.setReject(reason);
      return;
    }
    throw new Error(`Guaranine mail inbound bridge returned HTTP ${response.status}`);
  },
};
