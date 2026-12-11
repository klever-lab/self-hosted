"""Manage klever.lol Mail (Stalwart Mail Server + Roundcube + Cloudflare Relay + Resend)."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
import secrets
import shutil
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
from mail_resend import (  # noqa: E402
    DEFAULT_DMARC_RECORD,
    RESEND_SMTP_HOST,
    RESEND_SMTP_PORT,
    build_resend_smtp_url,
    ensure_resend_domain,
    resend_records_to_terraform,
    setup_resend,
    verify_resend_domain,
)

MAIL_STATE = manage.STATE / 'mail'
TERRAFORM_DIR = ROOT / 'apps/mail/terraform'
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
        print('Inbound tunnel not configured yet; run ./mail tf-apply (or ./mail setup-cloudflare) when ready.')
    print(f'Roundcube webmail: {roundcube_url(cfg)}')
    print(f'Stalwart admin UI: {stalwart_admin_url(cfg)}/admin')


def restart_stalwart():
    manage.kube('-n', 'mail', 'rollout', 'restart', 'deployment/stalwart')
    manage.kube('-n', 'mail', 'rollout', 'status', 'deployment/stalwart', '--timeout=180s')


def _get_singleton(client, obj_type):
    res = client.jmap([[f'{obj_type}/get', {'ids': ['singleton']}, 'g1']])
    for name, body, _ in res.get('methodResponses', []):
        if name == f'{obj_type}/get':
            items = body.get('list', [])
            return items[0] if items else None
        if name == 'error':
            raise RuntimeError(f'Stalwart JMAP error on {obj_type}/get: {body}')
    return None


def configure_stalwart_internal(client):
    """Idempotently configure internal listeners, auth, and edge-delegated SPF/DMARC checks."""
    changed = False
    listeners = client.list_objects('x:NetworkListener')
    by_name = {str(item.get('name', '')).lower(): item for item in listeners}

    for name, bind_addr, proto in (
        ('imap', '[::]:143', 'imap'),
        ('submission', '[::]:587', 'smtp'),
    ):
        existing = by_name.get(name)
        if not existing:
            client.set_objects(
                'x:NetworkListener',
                create={
                    f'lst-{name}': {
                        'name': name,
                        'bind': {bind_addr: True},
                        'protocol': proto,
                        'useTls': False,
                        'implicitTls': False,
                    }
                },
            )
            changed = True
        elif existing.get('useTls') or existing.get('implicitTls'):
            client.set_objects('x:NetworkListener', update={existing['id']: {'useTls': False, 'implicitTls': False}})
            changed = True

    for name in ('smtp', 'sieve'):
        existing = by_name.get(name)
        if existing and (existing.get('useTls') or existing.get('implicitTls')):
            client.set_objects('x:NetworkListener', update={existing['id']: {'useTls': False, 'implicitTls': False}})
            changed = True

    imap_cfg = _get_singleton(client, 'x:Imap') or {}
    if not imap_cfg.get('allowPlainTextAuth'):
        client.set_objects('x:Imap', update={'singleton': {'allowPlainTextAuth': True}})
        changed = True

    auth_cfg = _get_singleton(client, 'x:MtaStageAuth') or {}
    sasl_match = ((auth_cfg.get('saslMechanisms') or {}).get('match')) or {}
    has_sub_rule = any(
        isinstance(rule, dict) and rule.get('if') == 'local_port == 587'
        for rule in sasl_match.values()
    )
    if not has_sub_rule:
        next_key = _next_map_key(sasl_match)
        client.set_objects(
            'x:MtaStageAuth',
            update={
                'singleton': {
                    f'saslMechanisms/match/{next_key}': {
                        'if': 'local_port == 587',
                        'then': '[plain, login]',
                    }
                }
            },
        )
        changed = True

    # Cloudflare Email Routing validates real sender IPs at the edge; Stalwart sees only the bridge pod IP.
    sender_auth = _get_singleton(client, 'x:SenderAuth') or {}
    desired_sender_auth = {
        'dkimVerify': 'relaxed',
        'arcVerify': 'relaxed',
        'spfEhloVerify': 'disable',
        'spfFromVerify': 'disable',
        'dmarcVerify': 'disable',
        'reverseIpVerify': 'disable',
    }
    sa_patch = {}
    for field, target in desired_sender_auth.items():
        if (sender_auth.get(field) or {}).get('else') != target:
            sa_patch[f'{field}/else'] = target
    if sa_patch:
        client.set_objects('x:SenderAuth', update={'singleton': sa_patch})
        changed = True

    return changed


def configure_resend_relay(client, resend_api_key):
    """Idempotently wire Resend (smtp.resend.com:465) as Stalwart's external outbound MTA route."""
    key = str(resend_api_key or '').strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError('Invalid Resend API key')

    relay_fields = {
        'description': 'Resend SMTP relay',
        'host': RESEND_SMTP_HOST,
        'port': RESEND_SMTP_PORT,
        'protocol': 'smtp',
        'implicitTls': True,
        'allowInvalidCerts': False,
        'tlsSettings': {'@type': 'Default'},
        'auth': {
            '@type': 'Basic',
            'username': 'resend',
            'secret': {'@type': 'Value', 'secret': key},
        },
    }

    routes = client.list_objects('x:MtaRoute')
    existing = next((r for r in routes if str(r.get('name', '')).lower() == 'resend'), None)
    if not existing:
        client.set_objects(
            'x:MtaRoute',
            create={'resend-1': {'@type': 'Relay', 'name': 'resend', **relay_fields}},
        )
        route_action = 'created'
    else:
        if existing.get('@type') != 'Relay':
            raise ValueError(f"Existing Stalwart route 'resend' has unexpected type {existing.get('@type')!r}")
        client.set_objects('x:MtaRoute', update={existing['id']: relay_fields})
        route_action = 'updated'

    strategy = _get_singleton(client, 'x:MtaOutboundStrategy') or {}
    current_else = (strategy.get('route') or {}).get('else')
    strategy_updated = False
    if current_else != "'resend'":
        client.set_objects('x:MtaOutboundStrategy', update={'singleton': {'route/else': "'resend'"}})
        strategy_updated = True

    return {'route_action': route_action, 'strategy_updated': strategy_updated}


def cmd_bootstrap(cfg, args):
    ensure_state_dir()
    admin_path = MAIL_STATE / 'stalwart-admin.json'
    if not admin_path.exists():
        cmd_capture_admin(cfg, argparse.Namespace(username='admin', password=''))
    client = load_stalwart_client(cfg)

    boot = _get_singleton(client, 'x:Bootstrap')
    if boot is not None:
        res = client.set_objects(
            'x:Bootstrap',
            update={
                'singleton': {
                    'defaultDomain': ZONE,
                    'defaultHostname': 'mail.' + ZONE,
                    'dataStore': {'@type': 'RocksDb', 'path': '/var/lib/stalwart/'},
                    'blobStore': {'@type': 'Default'},
                    'searchStore': {'@type': 'Default'},
                    'inMemoryStore': {'@type': 'Default'},
                    'directory': {'@type': 'Internal'},
                    'dnsServer': {'@type': 'Manual'},
                    'requestTlsCertificate': False,
                    'generateDkimKeys': False,
                    'publishMx': False,
                    'tracer': {'@type': 'Stdout', 'enable': True, 'level': 'info', 'ansi': False},
                }
            },
        )
        updated = (res.get('updated') or {}).get('singleton') or {}
        new_user = updated.get('username')
        new_pass = updated.get('secret')
        if new_user and new_pass:
            manage.private_file(admin_path, json.dumps({'username': new_user, 'password': new_pass}, indent=2) + '\n')
            print(f'Bootstrapped Stalwart for {ZONE} and saved permanent admin {new_user} in {admin_path}')
        if not args.no_restart:
            restart_stalwart()
        client = load_stalwart_client(cfg)
    else:
        print('Stalwart is already bootstrapped; verifying internal configuration.')

    _ensure_domain(client, ZONE)
    changed = configure_stalwart_internal(client)
    if changed and not args.no_restart:
        restart_stalwart()
    print('Stalwart internal IMAP/submission listeners, auth, and edge sender-auth settings are ready.')


def cmd_configure_resend_relay(cfg, args):
    key_path = Path(args.key_file) if args.key_file else (MAIL_STATE / 'resend-api-key')
    resend_key = read_private_text(key_path)
    client = load_stalwart_client(cfg)
    result = configure_resend_relay(client, resend_key)
    if not args.no_restart:
        restart_stalwart()
    print(
        f"Stalwart Resend relay {result['route_action']} "
        f"(outbound strategy {'updated' if result['strategy_updated'] else 'already set'} to 'resend')."
    )


def build_terraform_vars(sec, outbound_records=()):
    return {
        'zone_name': ZONE,
        'inbound_subdomain': INBOUND_HOST.removesuffix('.' + ZONE),
        'inbound_webhook_secret': sec['inbound_webhook_secret'],
        'dmarc_record': DEFAULT_DMARC_RECORD,
        'outbound_dns_records': list(outbound_records),
    }


def extract_terraform_outputs(raw_outputs):
    def _val(key):
        entry = raw_outputs.get(key)
        if not isinstance(entry, dict) or 'value' not in entry or not entry['value']:
            raise RuntimeError(f'Missing Terraform output {key!r}')
        return entry['value']

    state = {
        'account_id': _val('account_id'),
        'zone_id': _val('zone_id'),
        'application_id': _val('application_id'),
        'policy_id': _val('policy_id'),
        'issuer': _val('issuer'),
        'audience': _val('audience'),
        'tunnel_id': _val('tunnel_id'),
        'worker_name': _val('worker_name'),
        'inbound_url': _val('inbound_url'),
        'service_token_id': _val('service_token_id'),
        'service_token_client_id': _val('service_token_client_id'),
        'service_token_client_secret': _val('service_token_client_secret'),
    }
    return state, str(_val('tunnel_token')).strip()


def _chmod_private_if_exists(path):
    path = Path(path)
    if path.exists():
        path.chmod(0o600)


def _run_terraform(tf_args, *, cf_token, capture=False):
    if not shutil.which('terraform'):
        raise RuntimeError('terraform is not installed on PATH')
    env = {**os.environ, 'CLOUDFLARE_API_TOKEN': cf_token, 'TF_IN_AUTOMATION': '1'}
    cmd = ['terraform', f'-chdir={TERRAFORM_DIR}', *tf_args]
    res = subprocess.run(cmd, env=env, capture_output=capture, text=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or '').strip()[:400] if capture else ''
        raise RuntimeError(f"terraform {tf_args[0]} failed (exit {res.returncode})" + (f': {detail}' if detail else ''))
    return res


def _prepare_terraform_inputs(args):
    sec = init_secrets()
    token_path = Path(args.token_file) if args.token_file else (MAIL_STATE / 'cloudflare-api-token')
    cf_token = read_private_text(token_path)

    outbound_records = []
    resend_info = None
    resend_key_path = Path(args.resend_key_file) if args.resend_key_file else (MAIL_STATE / 'resend-api-key')
    if not args.skip_resend and (args.resend_key_file or resend_key_path.exists()):
        resend_key = read_private_text(resend_key_path)
        resend_client, resend_domain = ensure_resend_domain(resend_key, zone=ZONE, region=args.region)
        outbound_records = resend_records_to_terraform(resend_domain, zone=ZONE)
        resend_info = (resend_key, resend_client, resend_domain)
        print(f'Loaded {len(outbound_records)} Resend DNS records for {ZONE} into Terraform variables.')
    elif not args.skip_resend:
        print(f'No {resend_key_path} found; planning Cloudflare inbound + DMARC without Resend outbound DNS records.')

    tfvars = build_terraform_vars(sec, outbound_records)
    tfvars_path = MAIL_STATE / 'terraform.tfvars.json'
    state_path = MAIL_STATE / 'terraform.tfstate'
    manage.private_file(tfvars_path, json.dumps(tfvars, indent=2) + '\n')
    return cf_token, tfvars_path, state_path, resend_info


def cmd_tf_plan(args):
    cf_token, tfvars_path, state_path, _ = _prepare_terraform_inputs(args)
    _run_terraform(['init', '-input=false', '-upgrade=false'], cf_token=cf_token)
    _run_terraform(
        ['plan', '-input=false', f'-state={state_path}', f'-var-file={tfvars_path}'],
        cf_token=cf_token,
    )


def cmd_tf_apply(cfg, args):
    cf_token, tfvars_path, state_path, resend_info = _prepare_terraform_inputs(args)
    _run_terraform(['init', '-input=false', '-upgrade=false'], cf_token=cf_token)
    apply_args = ['apply', f'-state={state_path}', f'-var-file={tfvars_path}']
    if args.auto_approve:
        apply_args.extend(['-input=false', '-auto-approve'])
    try:
        _run_terraform(apply_args, cf_token=cf_token)
    finally:
        _chmod_private_if_exists(state_path)
        _chmod_private_if_exists(str(state_path) + '.backup')

    out_res = _run_terraform(['output', '-json', f'-state={state_path}'], cf_token=cf_token, capture=True)
    cf_state, tunnel_token = extract_terraform_outputs(json.loads(out_res.stdout))
    manage.private_file(MAIL_STATE / 'cloudflare.json', json.dumps(cf_state, indent=2) + '\n')
    manage.private_file(MAIL_STATE / 'cloudflare-tunnel-token', tunnel_token + '\n')
    print(f"Saved Terraform Cloudflare outputs in {MAIL_STATE / 'cloudflare.json'} and tunnel token.")

    if not args.skip_deploy:
        deploy_mail(cfg)

    if resend_info is not None:
        resend_key, resend_client, resend_domain = resend_info
        status = verify_resend_domain(
            resend_client,
            resend_domain['id'],
            current_status=resend_domain.get('status'),
            wait_seconds=args.wait,
        )
        outbound = {
            'provider': 'resend',
            'domain': ZONE,
            'resend_api_key': resend_key,
            'smtp_url': build_resend_smtp_url(resend_key),
            'resend_domain_id': resend_domain['id'],
            'resend_domain_status': status,
        }
        manage.private_file(MAIL_STATE / 'outbound.json', json.dumps(outbound, indent=2) + '\n')
        print(f'Resend domain {ZONE} verification status: {status}')
        if not args.skip_relay and (MAIL_STATE / 'stalwart-admin.json').exists():
            relay_res = configure_resend_relay(load_stalwart_client(cfg), resend_key)
            restart_stalwart()
            print(
                f"Configured Stalwart Resend relay ({relay_res['route_action']}; "
                f"outbound route set to 'resend')."
            )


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
    aliases = acc.get('aliases') or {}
    alias_items = aliases.values() if isinstance(aliases, dict) else aliases
    for alias in alias_items:
        if isinstance(alias, dict) and alias.get('name'):
            emails.append(f"{str(alias['name']).strip().lower()}@{domain_name}")
    return list(dict.fromkeys(emails))


def _next_map_key(mapping):
    if not isinstance(mapping, dict) or not mapping:
        return '0'
    nums = [int(k) for k in mapping if str(k).isdigit()]
    return str((max(nums) + 1) if nums else len(mapping))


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
        existing_aliases = target.get('aliases') if isinstance(target.get('aliases'), dict) else {}
        next_key = _next_map_key(existing_aliases)
        client.set_objects(
            'x:Account',
            update={
                target['id']: {
                    f'aliases/{next_key}': {
                        'name': lp,
                        'domainId': domain_id,
                        'enable': True,
                        'description': (args.name or lp).strip(),
                    }
                }
            },
        )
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
                'credentials': {'0': {'@type': 'Password', 'secret': password}},
                'roles': {'@type': 'User'},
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
    print('Next: run ./mail configure-resend-relay to wire smtp.resend.com:465 in Stalwart.')


def cmd_dns_status(_args):
    checks = [
        ('MX', ZONE, 'Cloudflare Email Routing inbound'),
        ('TXT', ZONE, 'Root SPF'),
        ('MX', 'send.' + ZONE, 'Resend bounce return-path'),
        ('TXT', 'send.' + ZONE, 'Resend SPF'),
        ('TXT', 'resend._domainkey.' + ZONE, 'Resend DKIM'),
        ('TXT', '_dmarc.' + ZONE, 'DMARC policy'),
        ('A', INBOUND_HOST, 'Inbound Cloudflare Tunnel (proxied)'),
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
            'User-Agent': 'klever-mail-cli/1.0',
            'Content-Type': 'message/rfc822',
            'CF-Access-Client-Id': cf['service_token_client_id'],
            'CF-Access-Client-Secret': cf['service_token_client_secret'],
            'X-Mail-Envelope-From': from_addr,
            'X-Mail-Envelope-To': to_addr,
            'X-Mail-Timestamp': ts,
            'X-Mail-Signature': 'sha256=' + mac.hexdigest(),
        },
    )
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=25) as resp:
            print(f'HTTP {resp.status}: {resp.read().decode("utf-8", "replace")}')
    except urllib.error.HTTPError as err:
        location = err.headers.get('Location') if err.headers else None
        extra = f' -> {location}' if location else ''
        raise RuntimeError(
            f'Inbound endpoint returned HTTP {err.code}{extra}: {err.read().decode("utf-8", "replace")[:300]}'
        ) from None


def cmd_status(cfg):
    cfg['hostnames'].setdefault('mail', 'mail')
    print(f'Roundcube webmail (Tailscale): {roundcube_url(cfg)}')
    print(f'Stalwart admin / JMAP:         {stalwart_admin_url(cfg)}/admin')
    print(f"Inbound tunnel:                {'configured (' + INBOUND_URL + ')' if (MAIL_STATE / 'cloudflare-tunnel-token').exists() else 'not configured'}")
    print(f"Terraform state:               {'present' if (MAIL_STATE / 'terraform.tfstate').exists() else 'not applied yet'}")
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
    bs = sub.add_parser('bootstrap', help='Bootstrap Stalwart for klever.lol and configure internal IMAP/SMTP/auth')
    bs.add_argument('--no-restart', action='store_true', help='Skip restarting Stalwart after updating settings')
    cr = sub.add_parser('configure-resend-relay', help='Configure Resend (smtp.resend.com:465) as Stalwart outbound relay')
    cr.add_argument('--key-file', help='Path to mode-0600 Resend API key file')
    cr.add_argument('--no-restart', action='store_true', help='Skip restarting Stalwart after updating relay')
    tfp = sub.add_parser('tf-plan', help='Plan Cloudflare Email Routing, Tunnel, Access, Worker, and Resend DNS via Terraform')
    tfp.add_argument('--token-file', help='Path to mode-0600 Cloudflare API token file')
    tfp.add_argument('--resend-key-file', help='Path to mode-0600 Resend API key file')
    tfp.add_argument('--region', default='us-east-1', choices=('us-east-1', 'eu-west-1', 'sa-east-1', 'ap-northeast-1'))
    tfp.add_argument('--skip-resend', action='store_true', help='Skip fetching Resend outbound DNS records')
    tfa = sub.add_parser('tf-apply', help='Apply Cloudflare + Resend Terraform, deploy tunnel, verify Resend, and wire Stalwart relay')
    tfa.add_argument('--token-file', help='Path to mode-0600 Cloudflare API token file')
    tfa.add_argument('--resend-key-file', help='Path to mode-0600 Resend API key file')
    tfa.add_argument('--region', default='us-east-1', choices=('us-east-1', 'eu-west-1', 'sa-east-1', 'ap-northeast-1'))
    tfa.add_argument('--wait', type=int, default=30, help='Seconds to poll Resend domain verification')
    tfa.add_argument('--auto-approve', action='store_true', help='Pass -auto-approve to terraform apply')
    tfa.add_argument('--skip-resend', action='store_true', help='Skip Resend domain registration, DNS, and relay wiring')
    tfa.add_argument('--skip-deploy', action='store_true', help='Skip deploying cloudflared tunnel pod after apply')
    tfa.add_argument('--skip-relay', action='store_true', help='Skip configuring Resend SMTP relay in Stalwart')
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
    if args.command == 'tf-plan':
        cmd_tf_plan(args)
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
    elif args.command == 'bootstrap':
        cmd_bootstrap(cfg, args)
    elif args.command == 'configure-resend-relay':
        cmd_configure_resend_relay(cfg, args)
    elif args.command == 'tf-apply':
        cmd_tf_apply(cfg, args)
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
