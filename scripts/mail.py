"""Manage klever.lol Mail (Mailflare on Guaranine + Cloudflare Email Routing + Resend)."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import manage  # noqa: E402
from friends_vpn_cloudflare import Cloudflare  # noqa: E402
from mail_cloudflare import INBOUND_HOST, INBOUND_URL, ZONE, setup_inbound  # noqa: E402
from mail_resend import setup_resend  # noqa: E402

MAIL_STATE = manage.STATE / 'mail'
WORKER_PATH = ROOT / 'apps/mail/worker/relay.js'
TUNNEL_MANIFEST = ROOT / 'apps/mail/inbound-tunnel.yaml'


def ensure_state_dir():
    if MAIL_STATE.is_relative_to(ROOT):
        raise ValueError('Operator mail storage must be outside the repository')
    manage.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    manage.STATE.chmod(0o700)
    MAIL_STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    MAIL_STATE.chmod(0o700)


def read_private_text(path):
    path = Path(path).expanduser().resolve()
    if path.is_relative_to(ROOT):
        raise ValueError(f'Keep private credentials outside the repository: {path}')
    if not path.is_file():
        raise ValueError(f'Missing credential file: {path}')
    if path.stat().st_mode & 0o077:
        raise ValueError(f'{path} must have mode 0600')
    text = path.read_text(encoding='utf-8').strip()
    if not text:
        raise ValueError(f'{path} is empty')
    return text


def read_private_json(path):
    return json.loads(read_private_text(path))


def init_secrets():
    ensure_state_dir()
    path = MAIL_STATE / 'secrets.json'
    if path.exists():
        data = read_private_json(path)
        updated = False
        for key in ('inbound_webhook_secret', 'mcp_encryption_key', 'backup_recovery_secret'):
            if not data.get(key):
                data[key] = secrets.token_hex(32)
                updated = True
        if updated:
            manage.private_file(path, json.dumps(data, indent=2) + '\n')
        return data
    data = {
        'inbound_webhook_secret': secrets.token_hex(32),
        'mcp_encryption_key': secrets.token_hex(32),
        'backup_recovery_secret': secrets.token_hex(32),
    }
    manage.private_file(path, json.dumps(data, indent=2) + '\n')
    print(f'Generated protected Mailflare secrets in {path}')
    return data


def build_mail_secret_env(cfg):
    sec = init_secrets()
    hostname = cfg['hostnames'].get('mail', 'mail')
    app_url = f"https://{hostname}.{cfg['dns_suffix']}"
    values = {
        'APP_URL': app_url,
        'INBOUND_WEBHOOK_SECRET': sec['inbound_webhook_secret'],
        'MCP_ENCRYPTION_KEY': sec['mcp_encryption_key'],
        'BACKUP_RECOVERY_SECRET': sec['backup_recovery_secret'],
    }
    outbound_path = MAIL_STATE / 'outbound.json'
    if outbound_path.exists():
        outbound = read_private_json(outbound_path)
        if outbound.get('resend_api_key'):
            values['RESEND_API_KEY'] = outbound['resend_api_key']
        if outbound.get('smtp_url'):
            values['SMTP_URL'] = outbound['smtp_url']
        if outbound.get('cf_account_id') and outbound.get('cf_token'):
            values['CF_ACCOUNT_ID'] = outbound['cf_account_id']
            values['CF_TOKEN'] = outbound['cf_token']
    return values


def tunnel_objects():
    return [obj for obj in yaml.safe_load_all(TUNNEL_MANIFEST.read_text(encoding='utf-8')) if obj is not None]


def deploy_mail(cfg):
    cfg['hostnames'].setdefault('mail', 'mail')
    manage.deploy(cfg, ('mail',))
    tunnel_token_path = MAIL_STATE / 'cloudflare-tunnel-token'
    if tunnel_token_path.exists():
        token = read_private_text(tunnel_token_path)
        manage.apply([manage.secret('mail', 'mail-tunnel', {'token': token})])
        objs = tunnel_objects()
        fp = hashlib.sha256(token.encode('utf-8') + TUNNEL_MANIFEST.read_bytes()).hexdigest()
        for obj in objs:
            if obj['kind'] == 'Deployment':
                obj['spec']['template'].setdefault('metadata', {}).setdefault('annotations', {})['self-hosted/config-sha256'] = fp
        manage.check_admission(objs)
        manage.apply(objs)
        print(f'mail-inbound-tunnel: {INBOUND_URL}/api/inbound (locked behind Cloudflare Access Service Token)')
    else:
        print('Inbound tunnel not configured yet; run ./mail setup-cloudflare then ./mail deploy when ready.')


def cmd_setup_cloudflare(args):
    sec = init_secrets()
    token_path = Path(args.token_file) if args.token_file else (MAIL_STATE / 'cloudflare-api-token')
    api = Cloudflare(read_private_text(token_path))
    cf_state_path = MAIL_STATE / 'cloudflare.json'
    existing = read_private_json(cf_state_path) if cf_state_path.exists() else None
    worker_source = WORKER_PATH.read_text(encoding='utf-8')
    state, tunnel_token = setup_inbound(
        api,
        webhook_secret=sec['inbound_webhook_secret'],
        worker_source=worker_source,
        existing_state=existing,
    )
    manage.private_file(cf_state_path, json.dumps(state, indent=2) + '\n')
    manage.private_file(MAIL_STATE / 'cloudflare-tunnel-token', tunnel_token.strip() + '\n')
    print(f'Configured Cloudflare Email Routing, Relay Worker ({state["worker_name"]}), Access Service Token, and Tunnel for {ZONE}.')
    print('Next: run ./mail deploy to start the cloudflared inbound tunnel pod.')


def cmd_setup_resend(args):
    ensure_state_dir()
    key_path = Path(args.key_file) if args.key_file else (MAIL_STATE / 'resend-api-key')
    resend_key = read_private_text(key_path)
    cf_api = None
    if not args.skip_dns:
        cf_token_path = Path(args.cf_token_file) if args.cf_token_file else (MAIL_STATE / 'cloudflare-api-token')
        cf_api = Cloudflare(read_private_text(cf_token_path))
    outbound, dns_changes = setup_resend(
        resend_key,
        cf_api,
        zone=ZONE,
        region=args.region,
        skip_dns=args.skip_dns,
        wait_seconds=args.wait,
    )
    manage.private_file(MAIL_STATE / 'outbound.json', json.dumps(outbound, indent=2) + '\n')
    for change in dns_changes:
        print(f"  DNS {change['action']}: {change['type']} {change['name']}")
    print(f"Saved Resend outbound config (domain status: {outbound['resend_domain_status']}).")
    print('Next: run ./mail deploy to update the mail-secrets Kubernetes Secret.')


def cmd_setup_smtp(args):
    ensure_state_dir()
    parsed = urllib.parse.urlparse(args.url.strip())
    if parsed.scheme not in ('smtp', 'smtps') or not parsed.hostname:
        raise ValueError('SMTP URL must use smtps:// or smtp:// with a valid hostname')
    outbound = {'provider': 'smtp', 'domain': ZONE, 'smtp_url': args.url.strip()}
    manage.private_file(MAIL_STATE / 'outbound.json', json.dumps(outbound, indent=2) + '\n')
    print(f'Saved generic SMTP relay config ({parsed.scheme}://{parsed.hostname}:{parsed.port or 465}).')
    print('Next: run ./mail deploy to apply it to Mailflare.')


def cmd_dns_status(_args):
    checks = [
        ('MX', ZONE, 'Cloudflare Email Routing inbound'),
        ('TXT', ZONE, 'Root SPF'),
        ('MX', 'send.' + ZONE, 'Resend bounce return-path'),
        ('TXT', 'send.' + ZONE, 'Resend SPF'),
        ('TXT', 'resend._domainkey.' + ZONE, 'Resend DKIM'),
        ('TXT', '_dmarc.' + ZONE, 'DMARC policy'),
        ('CNAME', INBOUND_HOST, 'Inbound Cloudflare Tunnel'),
    ]
    for rtype, name, label in checks:
        res = subprocess.run(['dig', '+short', rtype, name], capture_output=True, text=True)
        val = ' | '.join(line.strip() for line in res.stdout.splitlines() if line.strip()) or '(not set)'
        print(f'{rtype:<5} {name:<32} [{label}]\n      {val}')


def cmd_test_inbound(args):
    sec = init_secrets()
    cf = read_private_json(MAIL_STATE / 'cloudflare.json')
    to_addr = args.to.strip().lower()
    if not to_addr.endswith('@' + ZONE):
        raise ValueError(f'--to must be an @{ZONE} address')
    from_addr = args.sender.strip().lower()
    raw = (
        f'From: Mail Test <{from_addr}>\r\n'
        f'To: <{to_addr}>\r\n'
        f'Subject: {args.subject}\r\n'
        f'Message-ID: <test-{secrets.token_hex(8)}@test.invalid>\r\n'
        f'Date: {time.strftime("%a, %d %b %Y %H:%M:%S +0000", time.gmtime())}\r\n'
        f'Content-Type: text/plain; charset=utf-8\r\n'
        f'\r\n'
        f'Synthetic HMAC-signed inbound verification from ./mail test-inbound.\r\n'
    ).encode('utf-8')
    header_json = json.dumps({'from': from_addr, 'to': to_addr, 'subject': args.subject}, ensure_ascii=True)
    ts = str(int(time.time()))
    mac = hmac.new(sec['inbound_webhook_secret'].encode('utf-8'), digestmod=hashlib.sha256)
    mac.update(f'v2\n{ts}\n{from_addr}\n{to_addr}\n{header_json}\n'.encode('utf-8'))
    mac.update(raw)
    req = urllib.request.Request(
        cf['inbound_url'].rstrip('/') + '/api/inbound',
        method='POST',
        data=raw,
        headers={
            'Content-Type': 'message/rfc822',
            'CF-Access-Client-Id': cf['service_token_client_id'],
            'CF-Access-Client-Secret': cf['service_token_client_secret'],
            'X-Mailflare-From': from_addr,
            'X-Mailflare-To': to_addr,
            'X-Mailflare-Headers': header_json,
            'X-Mailflare-Timestamp': ts,
            'X-Mailflare-Signature': mac.hexdigest(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            print(f'HTTP {resp.status}: {resp.read().decode("utf-8", "replace")}')
    except urllib.error.HTTPError as err:
        raise RuntimeError(f'Inbound endpoint returned HTTP {err.code}: {err.read().decode("utf-8", "replace")[:300]}') from None


def cmd_status(cfg):
    cfg['hostnames'].setdefault('mail', 'mail')
    print(f"Webmail (Tailscale only): https://{cfg['hostnames']['mail']}.{cfg['dns_suffix']}")
    print(f"Inbound webhook:          {'configured (' + INBOUND_URL + '/api/inbound)' if (MAIL_STATE / 'cloudflare-tunnel-token').exists() else 'not configured'}")
    if (MAIL_STATE / 'outbound.json').exists():
        ob = read_private_json(MAIL_STATE / 'outbound.json')
        print(f"Outbound provider:        {ob.get('provider')} ({ob.get('resend_domain_status', 'configured')})")
    else:
        print('Outbound provider:        not configured')
    print()
    print(manage.kube('-n', 'mail', 'get', 'deploy,pod,pvc,svc', '-o', 'wide', check=False).stdout.decode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init', help='Generate local operator secrets for Mailflare')
    cf_p = sub.add_parser('setup-cloudflare', help='Provision Cloudflare Email Routing, Relay Worker, Access Service Token, and Tunnel')
    cf_p.add_argument('--token-file', help='Path to mode-0600 Cloudflare API token file')
    rs_p = sub.add_parser('setup-resend', help='Register klever.lol in Resend, sync DNS to Cloudflare, and save outbound credentials')
    rs_p.add_argument('--key-file', help='Path to mode-0600 Resend API key file')
    rs_p.add_argument('--cf-token-file', help='Path to mode-0600 Cloudflare API token file')
    rs_p.add_argument('--region', default='us-east-1', choices=('us-east-1', 'eu-west-1', 'sa-east-1', 'ap-northeast-1'))
    rs_p.add_argument('--skip-dns', action='store_true', help='Skip Resend domain/DNS API setup (for sending-only keys)')
    rs_p.add_argument('--wait', type=int, default=30, help='Seconds to poll Resend domain verification')
    smtp_p = sub.add_parser('setup-smtp', help='Configure a generic TLS SMTP relay instead of Resend')
    smtp_p.add_argument('--url', required=True, help='smtps://user:pass@host:465 or smtp://user:pass@host:587')
    sub.add_parser('render', help='Render Mail Kubernetes manifests')
    sub.add_parser('deploy', help='Deploy Mailflare, Tailscale edge, and inbound tunnel (when configured)')
    sub.add_parser('status', help='Show Mail deployment and configuration status')
    sub.add_parser('dns-status', help='Query live klever.lol email DNS records')
    ti_p = sub.add_parser('test-inbound', help='Send a signed test email through the Cloudflare Tunnel inbound webhook')
    ti_p.add_argument('--to', required=True, help='Target @klever.lol mailbox address')
    ti_p.add_argument('--sender', default='probe@example.com')
    ti_p.add_argument('--subject', default='Guaranine Mail inbound check')

    args = parser.parse_args()
    if args.command == 'init':
        init_secrets()
        return
    if args.command == 'setup-cloudflare':
        cmd_setup_cloudflare(args)
        return
    if args.command == 'setup-resend':
        cmd_setup_resend(args)
        return
    if args.command == 'setup-smtp':
        cmd_setup_smtp(args)
        return
    if args.command == 'dns-status':
        cmd_dns_status(args)
        return
    if args.command == 'test-inbound':
        cmd_test_inbound(args)
        return

    cfg = manage.load('config.json')
    cfg['hostnames'].setdefault('mail', 'mail')
    if args.command == 'render':
        items = manage.objects(('mail',), cfg)
        if (MAIL_STATE / 'cloudflare-tunnel-token').exists():
            items.extend(tunnel_objects())
        print(yaml.safe_dump_all(items, sort_keys=False))
    elif args.command == 'deploy':
        deploy_mail(cfg)
    elif args.command == 'status':
        cmd_status(cfg)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
