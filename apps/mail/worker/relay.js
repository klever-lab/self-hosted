/**
 * Cloudflare Email Routing relay Worker for Mailflare on Guaranine.
 *
 * Adapted directly from upstream Mailflare's deploy/cloudflare-email-relay/src/index.ts
 * (AGPL-3.0, hieunc229/mailflare v0.6.0) as a dependency-free ES module, with
 * Cloudflare Access Service Token headers (CF-Access-Client-Id / CF-Access-Client-Secret)
 * so the inbound Tunnel endpoint is gated at Cloudflare's edge before reaching Guaranine.
 *
 * Signature protocol: Mailflare intake-signature v2
 *   HMAC-SHA256(INBOUND_WEBHOOK_SECRET, "v2\n<timestamp>\n<from>\n<to>\n<asciiHeaders>\n" + raw)
 */

const MAX_EMAIL_BYTES = 25 * 1024 * 1024;

function toHex(buffer) {
  return Array.from(new Uint8Array(buffer), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function signV2(secret, raw, from, to, headers, timestamp) {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const prefix = encoder.encode(`v2\n${timestamp}\n${from}\n${to}\n${headers}\n`);
  const data = new Uint8Array(prefix.byteLength + raw.byteLength);
  data.set(prefix, 0);
  data.set(new Uint8Array(raw), prefix.byteLength);
  return toHex(await crypto.subtle.sign("HMAC", key, data));
}

function asciiJson(value) {
  return JSON.stringify(value).replace(/[^\x00-\x7e]/g, (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, "0")}`);
}

export default {
  async email(message, env) {
    if (!env.MAILFLARE_URL || !env.INBOUND_WEBHOOK_SECRET) {
      throw new Error("Worker is missing MAILFLARE_URL or INBOUND_WEBHOOK_SECRET bindings");
    }
    if (message.rawSize > MAX_EMAIL_BYTES) {
      message.setReject("Message rejected: raw email exceeds the 25 MiB receiving limit.");
      return;
    }

    const raw = await new Response(message.raw).arrayBuffer();
    const headerJson = asciiJson(Object.fromEntries(message.headers));
    const base = env.MAILFLARE_URL.replace(/\/$/, "");

    const accessHeaders = {};
    if (env.CF_ACCESS_CLIENT_ID && env.CF_ACCESS_CLIENT_SECRET) {
      accessHeaders["CF-Access-Client-Id"] = env.CF_ACCESS_CLIENT_ID;
      accessHeaders["CF-Access-Client-Secret"] = env.CF_ACCESS_CLIENT_SECRET;
    }

    const post = async (headerMap) => {
      const timestamp = String(Math.floor(Date.now() / 1000));
      const signature = await signV2(env.INBOUND_WEBHOOK_SECRET, raw, message.from, message.to, headerMap, timestamp);
      return fetch(`${base}/api/inbound`, {
        method: "POST",
        headers: {
          ...accessHeaders,
          "Content-Type": "message/rfc822",
          "X-Mailflare-From": message.from,
          "X-Mailflare-To": message.to,
          "X-Mailflare-Headers": headerMap,
          "X-Mailflare-Timestamp": timestamp,
          "X-Mailflare-Signature": signature,
        },
        body: raw,
      });
    };

    let decision;
    try {
      let response = await post(headerJson);
      if (response.status === 431 || response.status === 494) {
        response = await post("{}");
      }
      if (response.status === 413) {
        message.setReject("Message rejected: receiving server says the email is too large.");
        return;
      }
      if (!response.ok) {
        throw new Error(`Mailflare answered HTTP ${response.status}`);
      }
      decision = await response.json();
    } catch (error) {
      console.error("Relay to Mailflare failed", error);
      // Rethrowing returns a temporary 4xx SMTP failure so the sending MTA retries.
      throw error;
    }

    if (decision && decision.action === "reject") {
      message.setReject(decision.reason || "550 5.1.1 Mailbox unavailable");
      return;
    }

    const destinations =
      (decision && Array.isArray(decision.forwardToAll) ? decision.forwardToAll : null) ||
      (decision && decision.forwardTo ? [decision.forwardTo] : []);
    for (const destination of destinations) {
      try {
        await message.forward(destination, new Headers((decision && decision.forwardHeaders) || {}));
      } catch (error) {
        console.error(`Forward to ${destination} failed`, error);
      }
    }
  },
};
