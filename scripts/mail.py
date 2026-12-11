"""Manage klever.lol Mail (Stalwart Mail Server + Roundcube + Cloudflare Relay + Resend)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import re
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
LOCAL_PART_RE = re.compile(r'^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$')

RANDOM_ADJECTIVES = (
    'amber', 'birch', 'cedar', 'cinder', 'cobalt', 'copper', 'crisp', 'ember',
    'fern', 'flint', 'frost', 'harbor', 'hazel', 'ivory', 'jade', 'juniper',
    'larch', 'lunar', 'maple', 'meadow', 'mist', 'moss', 'ochre', 'opal',
    'pebble', 'pine', 'quartz', 'reed', 'river', 'rowan', 'sable', 'sage',
    'shore', 'silver', 'slate', 'spruce', 'stone', 'swift', 'timber', 'willow',
)
RANDOM_NOUNS = (
    'alder', 'aspen', 'badger', 'beacon', 'brook', 'cairn', 'canyon', 'cliff',
    'clover', 'comet', 'cove', 'crane', 'crest', 'delta', 'dune', 'falcon',
    'finch', 'fjord', 'forge', 'fox', 'glade', 'grove', 'gull', 'haven',
    'hawk', 'heron', 'isle', 'kestrel', 'lantern', 'lark', 'linden', 'lynx',
    'marsh', 'mesa', 'otter', 'owl', 'peak', 'plover', 'ridge', 'robin',
    'sparrow', 'spire', 'starling', 'thistle', 'trail', 'wren',
)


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


def validate_local_part(raw):
    value = str(raw or '').strip().lower()
    if '@' in value:
        lp, dom = value.split('@', 1)
        if dom != ZONE:
            raise ValueError(f'Address must belong to @{ZONE}')
        value = lp
    if not value or '..' in value or not LOCAL_PART_RE.fullmatch(value):
        raise ValueError('Local part must be 1-64 lowercase letters, digits, dots, hyphens, or underscores')
    return value


def random_local_part():
    return f'{secrets.choice(RANDOM_ADJECTIVES)}-{secrets.choice(RANDOM_NOUNS)}-{secrets.randbelow(90) + 10}'


def init_secrets():
    ensure_state_dir()
    path = MAIL_STATE / 'secrets.json'
    if path.exists():
        data = read_private_json(path)
    else:
        data = {}
    updated = False
    if not data.get('inbound_webhook_secret'):
        data['inbound_webhook_secret'] = secrets.token_hex(32)
        updated = True
    if not data.get('roundcube_des_key') or len(data['roundcube_des_key']) != 24:
        # Roundcube requires an exact 24-character DES key.
        data['roundcube_des_key'] = secrets.token_hex(12)
        updated = True
    if updated or not path.exists():
        manage.private_file(path, json.dumps(data, indent=2) + '\n')
        print(f'Saved protected mail secrets in {path}')
    return data


def build_mail_secret_data():
    sec = init_secrets()
    return {
        'inbound-webhook-secret': sec['inbound_webhook_secret'],
        'roundcube-des-key': sec['roundcube_des_key'],
    }


def tunnel_objects():
    return [obj for obj in yaml.safe_load_all(TUNNEL_MANIFEST.read_text(encoding='utf-8')) if obj is not None]


def stalwart_admin_url(cfg):
    cfg['hostnames'].setdefault('mail', 'mail')
    return f"https://{cfg['hostnames']['mail']}.{cfg['dns_suffix']}:8443"


def roundcube_url(cfg):
    cfg['hostnames'].setdefault('mail', 'mail')
    return f"https://{cfg['hostnames']['mail']}.{cfg['dns_suffix']}"


class StalwartClient:
    """Minimal JMAP/HTTP management client for Stalwart v1.x over private Tailscale HTTPS."""

    def __init__(self, base_url, username, password):
        self.base_url = base_url.rstrip('/')
        self.username = username
        self.password = password
        creds = base64.b64encode(f'{username}:{password}'.encode('utf-8')).decode('ascii')
        self._auth = 'Basic ' + creds

    def jmap(self, method_calls, *, using=('urn:ietf:params:jmap:core', 'urn:stalwart:jmap')):
        req = urllib.request.Request(
            self.base_url + '/jmap',
            method='POST',
            data=json.dumps({'using': list(using), 'methodCalls': method_calls}).encode('utf-8'),
            headers={
                'Authorization': self._auth,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            detail = err.read().decode('utf-8', 'replace')[:300]
            raise RuntimeError(f'Stalwart JMAP HTTP {err.code}: {detail}') from None
        except urllib.error.URLError as err:
            raise RuntimeError(f'Cannot reach Stalwart at {self.base_url}: {err.reason}') from None

    def get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={'Authorization': self._auth, 'Accept': 'application/json'},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read()
                if raw[:2] == b'\x1f\x8b':
                    import gzip
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode('utf-8'))
        except urllib.error.HTTPError as err:
            detail = err.read().decode('utf-8', 'replace')[:300]
            raise RuntimeError(f'Stalwart {path} HTTP {err.code}: {detail}') from None

    def list_objects(self, obj_type):
        res = self.jmap([[f'{obj_type}/get', {'ids': None}, 'g1']])
        for name, body, _ in res.get('methodResponses', []):
            if name == f'{obj_type}/get':
                return body.get('list', [])
            if name == 'error':
                raise RuntimeError(f'Stalwart JMAP error on {obj_type}/get: {body}')
        return []

    def set_objects(self, obj_type, *, create=None, update=None, destroy=None):
        args = {}
        if create:
            args['create'] = create
        if update:
            args['update'] = update
        if destroy:
            args['destroy'] = destroy
        res = self.jmap([[f'{obj_type}/set', args, 's1']])
        for name, body, _ in res.get('methodResponses', []):
            if name == f'{obj_type}/set':
                for err_key in ('notCreated', 'notUpdated', 'notDestroyed'):
                    if body.get(err_key):
                        raise RuntimeError(f'Stalwart {obj_type}/set failed ({err_key}): {body[err_key]}')
                return body
            if name == 'error':
                raise RuntimeError(f'Stalwart JMAP error on {obj_type}/set: {body}')
        raise RuntimeError(f'Unexpected Stalwart response: {res}')


def load_stalwart_client(cfg):
    admin_path = MAIL_STATE / 'stalwart-admin.json'
    if not admin_path.exists():
        raise ValueError(
            f'Missing {admin_path}. Run ./mail capture-admin first to save your Stalwart admin credentials.'
        )
    creds = read_private_json(admin_path)
    return StalwartClient(stalwart_admin_url(cfg), creds['username'], creds['password'])


def extract_bootstrap_admin_from_logs(log_text):
    """Extract Stalwart v1.x auto-generated fallback admin username and password from first-boot logs."""
    m = re.search(r"username:\s*([a-zA-Z0-9._-]+)\s+password:\s*(\S+)", log_text, re.IGNORECASE)
    if m:
        return m.group(1), m.group(2)
    m2 = re.search(r"username\s+['\"]?([a-zA-Z0-9._-]+)['\"]?.*?password\s+['\"]([^'\"]+)['\"]", log_text, re.IGNORECASE | re.DOTALL)
    if m2:
        return m2.group(1), m2.group(2)
    return None, None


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
        print(f'mail-inbound-tunnel: {INBOUND_URL} (locked behind Cloudflare Access Service Token)')
    else:
        print('Inbound tunnel not configured yet; run ./mail setup-cloudflare then ./mail deploy when ready.')
    print(f'Roundcube webmail: {roundcube_url(cfg)}')
    print(f'Stalwart admin UI: {stalwart_admin_url(cfg)}/admin')


def cmd_capture_admin(cfg, args):
    ensure_state_dir()
    username = args.username
    password = args.password
    if not password:
        logs = manage.kube('-n', 'mail', 'logs', 'deployment/stalwart', '--tail=200').stdout.decode('utf-8', 'replace')
        found_user, found_pass = extract_bootstrap_admin_from_logs(logs)
        if not found_pass:
            raise ValueError(
                'Could not find Stalwart bootstrap password in pod logs. '
                'Pass --username admin --password YOUR_PASSWORD instead.'
            )
        username = username or found_user or 'admin'
        password = found_pass
    username = username or 'admin'
    client = StalwartClient(stalwart_admin_url(cfg), username, password)
    # Verify credentials against Stalwart's live schema/account endpoint.
    client.get_json('/api/account')
    path = MAIL_STATE / 'stalwart-admin.json'
    manage.private_file(path, json.dumps({'username': username, 'password': password}, indent=2) + '\n')
    print(f'Verified and saved Stalwart admin credentials in {path}')


def _ensure_domain(client, domain_name=ZONE):
    domains = client.list_objects('x:Domain')
    existing = next((d for d in domains if str(d.get('name', '')).lower() == domain_name), None)
    if existing:
        return existing['id']
    res = client.set_objects(
        'x:Domain',
        create={
            'dom-1': {
                'name': domain_name,
                'enable': True,
                'subAddressing': True,
                'description': 'klever.lol mail domain',
            }
        },
    )
    created = (res.get('created') or {}).get('dom-1') or {}
    print(f'Created domain {domain_name} in Stalwart')
    return created['id']


def _account_emails(acc, domain_name=ZONE):
    emails = []
    primary = str(acc.get('emailAddress') or '').strip().lower()
    if primary:
        emails.append(primary)
    elif acc.get('name') and acc.get('domainId'):
        emails.append(f"{str(acc['name']).strip().lower()}@{domain_name}")
    for alias in acc.get('aliases') or []:
        if isinstance(alias, dict) and alias.get('name'):
            emails.append(f"{str(alias['name']).strip().lower()}@{domain_name}")
    return list(dict.fromkeys(emails))


def cmd_mint(cfg, args):
    client = load_stalwart_client(cfg)
    domain_id = _ensure_domain(client, ZONE)
    lp = random_local_part() if args.random else validate_local_part(args.local_part)
    addr = f'{lp}@{ZONE}'
    accounts = client.list_objects('x:Account')

    if args.alias_of:
        target_lp = validate_local_part(args.alias_of)
        target_email = f'{target_lp}@{ZONE}'
        target = next(
            (a for a in accounts if target_email in _account_emails(a, ZONE) or str(a.get('name', '')).lower() == target_lp),
            None,
        )
        if not target:
            raise ValueError(f'Account {target_email} not found in Stalwart')
        if addr in _account_emails(target, ZONE):
            print(f'Alias {addr} already exists on {target_email}')
            return
        aliases = list(target.get('aliases') or [])
        aliases.append({'name': lp, 'domainId': domain_id, 'enable': True, 'description': (args.name or lp).strip()})
        client.set_objects('x:Account', update={target['id']: {'aliases': aliases}})
        print(f'Added alias {addr} to mailbox {target_email}')
        print(f'Add {addr} under Roundcube Settings -> Identities to send from it.')
        return

    if any(addr in _account_emails(a, ZONE) for a in accounts):
        raise ValueError(f'Address {addr} already exists in Stalwart')

    password = args.password or secrets.token_urlsafe(20)
    display = (args.name or lp).strip()
    client.set_objects(
        'x:Account',
        create={
            'acc-1': {
                '@type': 'User',
                'name': lp,
                'domainId': domain_id,
                'description': display,
                'credentials': [{'@type': 'Password', 'secret': password}],
                'roles': ['user'],
            }
        },
    )
    print(f'Minted new mailbox: {addr}')
    print(f'  Roundcube webmail: {roundcube_url(cfg)}')
    print(f'  Username:          {addr}')
    print(f'  Password:          {password}')
    print('  In-cluster SMTP:   stalwart.mail.svc.cluster.local:587 (label client pod mail.klever.lol/client=true)')


def cmd_addresses(cfg, _args):
    client = load_stalwart_client(cfg)
    accounts = client.list_objects('x:Account')
    found = False
    for acc in accounts:
        emails = [e for e in _account_emails(acc, ZONE) if e.endswith('@' + ZONE)]
        if not emails:
            continue
        found = True
        primary = emails[0]
        aliases = emails[1:]
        alias_str = f'  aliases: {", ".join(aliases)}' if aliases else ''
        print(f'{primary}  (user={acc.get("name", "")}){alias_str}')
    if not found:
        print(f'No @{ZONE} mailboxes minted yet. Run ./mail mint kian to create your first mailbox.')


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
    print('Configure the Resend SMTP relay (smtp.resend.com:465, implicit TLS, user "resend") in Stalwart Admin -> MTA -> Outbound.')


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
        f'HMAC-signed inbound verification from ./mail test-inbound.\r\n'
    ).encode('utf-8')
    ts = str(int(time.time()))
    mac = hmac.new(sec['inbound_webhook_secret'].encode('utf-8'), digestmod=hashlib.sha256)
    mac.update(f'v1\n{ts}\n{from_addr}\n{to_addr}\n'.encode('utf-8'))
    mac.update(raw)
    req = urllib.request.Request(
        cf['inbound_url'],
        method='POST',
        data=raw,
        headers={
            'Content-Type': 'message/rfc822',
            'CF-Access-Client-Id': cf['service_token_client_id'],
            'CF-Access-Client-Secret': cf['service_token_client_secret'],
            'X-Mail-Envelope-From': from_addr,
            'X-Mail-Envelope-To': to_addr,
            'X-Mail-Timestamp': ts,
            'X-Mail-Signature': 'sha256=' + mac.hexdigest(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            print(f'HTTP {resp.status}: {resp.read().decode("utf-8", "replace")}')
    except urllib.error.HTTPError as err:
        raise RuntimeError(f'Inbound endpoint returned HTTP {err.code}: {err.read().decode("utf-8", "replace")[:300]}') from None


def cmd_status(cfg):
    cfg['hostnames'].setdefault('mail', 'mail')
    print(f'Roundcube webmail (Tailscale): {roundcube_url(cfg)}')
    print(f'Stalwart admin / JMAP:         {stalwart_admin_url(cfg)}/admin')
    print(f"Inbound tunnel:                {'configured (' + INBOUND_URL + ')' if (MAIL_STATE / 'cloudflare-tunnel-token').exists() else 'not configured'}")
    if (MAIL_STATE / 'outbound.json').exists():
        ob = read_private_json(MAIL_STATE / 'outbound.json')
        print(f"Outbound relay:                {ob.get('provider')} ({ob.get('resend_domain_status', 'configured')})")
    else:
        print('Outbound relay:                not configured')
    print()
    print(manage.kube('-n', 'mail', 'get', 'deploy,pod,pvc,svc', '-o', 'wide', check=False).stdout.decode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init', help='Generate local operator secrets')
    ca = sub.add_parser('capture-admin', help='Capture and verify Stalwart bootstrap admin credentials')
    ca.add_argument('--username', default='admin')
    ca.add_argument('--password', default='')
    mint_p = sub.add_parser('mint', help='Mint a new @klever.lol mailbox or alias in Stalwart')
    mint_p.add_argument('local_part', nargs='?', default='', help='Local part before @klever.lol')
    mint_p.add_argument('--random', action='store_true', help='Generate a random memorable handle')
    mint_p.add_argument('--alias-of', default='', help='Add as an alias on an existing mailbox instead of creating a separate login')
    mint_p.add_argument('--name', default='', help='Display name / description')
    mint_p.add_argument('--password', default='', help='Explicit password (default: generated)')
    sub.add_parser('addresses', help='List minted @klever.lol mailboxes and aliases')
    cf_p = sub.add_parser('setup-cloudflare', help='Provision Cloudflare Email Routing, Relay Worker, Access Service Token, and Tunnel')
    cf_p.add_argument('--token-file', help='Path to mode-0600 Cloudflare API token file')
    rs_p = sub.add_parser('setup-resend', help='Register klever.lol in Resend and sync DNS records to Cloudflare')
    rs_p.add_argument('--key-file', help='Path to mode-0600 Resend API key file')
    rs_p.add_argument('--cf-token-file', help='Path to mode-0600 Cloudflare API token file')
    rs_p.add_argument('--region', default='us-east-1', choices=('us-east-1', 'eu-west-1', 'sa-east-1', 'ap-northeast-1'))
    rs_p.add_argument('--skip-dns', action='store_true', help='Skip Resend domain/DNS API setup (for sending-only keys)')
    rs_p.add_argument('--wait', type=int, default=30, help='Seconds to poll Resend domain verification')
    sub.add_parser('render', help='Render Mail Kubernetes manifests')
    sub.add_parser('deploy', help='Deploy Stalwart, Roundcube, inbound bridge, Tailscale edge, and tunnel')
    sub.add_parser('status', help='Show Mail deployment and configuration status')
    sub.add_parser('dns-status', help='Query live klever.lol email DNS records')
    ti_p = sub.add_parser('test-inbound', help='Send an HMAC-signed test email through the Cloudflare Tunnel bridge')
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
    elif args.command == 'capture-admin':
        cmd_capture_admin(cfg, args)
    elif args.command == 'mint':
        if not args.random and not args.local_part:
            raise ValueError('Provide a local part (e.g. ./mail mint shopping) or pass --random')
        cmd_mint(cfg, args)
    elif args.command == 'addresses':
        cmd_addresses(cfg, args)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
