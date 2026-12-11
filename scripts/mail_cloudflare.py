"""Provision Cloudflare Email Routing, Relay Worker, Tunnel, Access Service Token, and DNS for klever.lol Mail."""

from __future__ import annotations

import json
import re
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from friends_vpn_cloudflare import Cloudflare, CloudflareError, account_path, one

ZONE = 'klever.lol'
INBOUND_HOST = 'mail-inbound.klever.lol'
INBOUND_URL = 'https://' + INBOUND_HOST + '/inbound'
INBOUND_PATH_REGEX = '^/inbound$'
ORIGIN = 'http://mail-inbound-bridge:8081'
TUNNEL_NAME = 'klever-mail-inbound'
APP_NAME = 'Klever Mail Inbound Relay'
POLICY_NAME = 'Klever Mail Inbound Service Token'
SERVICE_TOKEN_NAME = 'klever-mail-inbound-worker'
WORKER_NAME = 'klever-mail-relay'
WORKER_MAIN_MODULE = 'relay.js'
WORKER_COMPAT_DATE = '2026-05-20'

PROTECTED_HOSTNAMES = frozenset({
    'www.' + ZONE,
    'vpn.' + ZONE,
    INBOUND_HOST,
})


def _encode_multipart(parts):
    boundary = '----klevermail' + secrets.token_hex(12)
    chunks = []
    for name, filename, content_type, body in parts:
        raw = body.encode('utf-8') if isinstance(body, str) else bytes(body)
        chunks.append(f'--{boundary}\r\n'.encode('ascii'))
        disp = f'Content-Disposition: form-data; name="{name}"'
        if filename:
            disp += f'; filename="{filename}"'
        chunks.append(f'{disp}\r\nContent-Type: {content_type}\r\n\r\n'.encode('ascii'))
        chunks.append(raw)
        chunks.append(b'\r\n')
    chunks.append(f'--{boundary}--\r\n'.encode('ascii'))
    return boundary, b''.join(chunks)


def upload_worker(api, account_id, worker_source, *, bindings, script_name=WORKER_NAME):
    """Upload an ES-module Cloudflare Worker script with plain_text and secret_text bindings."""
    metadata = {
        'main_module': WORKER_MAIN_MODULE,
        'compatibility_date': WORKER_COMPAT_DATE,
        'bindings': bindings,
    }
    boundary, payload = _encode_multipart([
        ('metadata', 'metadata.json', 'application/json', json.dumps(metadata)),
        (WORKER_MAIN_MODULE, WORKER_MAIN_MODULE, 'application/javascript+module', worker_source),
    ])
    path = f'/accounts/{account_id}/workers/scripts/{script_name}'
    req = Request(
        'https://api.cloudflare.com/client/v4' + path,
        method='PUT',
        data=payload,
        headers={
            'Authorization': 'Bearer ' + api.token,
            'Content-Type': f'multipart/form-data; boundary={boundary}',
        },
    )
    status = 200
    try:
        with urlopen(req, timeout=30) as response:
            envelope = json.load(response)
            status = response.status
    except HTTPError as error:
        status = error.code
        with error:
            try:
                envelope = json.load(error)
            except ValueError:
                envelope = {}
    except URLError as error:
        raise RuntimeError(f'Cloudflare Worker upload failed for {path}: {error.reason}') from None
    if status >= 400 or not envelope.get('success'):
        codes = [str(err['code']) for err in envelope.get('errors', []) if isinstance(err.get('code'), int)]
        raise CloudflareError(path, status, codes)
    return envelope.get('result')


def get_zone(api, zone_name=ZONE):
    zone = one(api.list('/zones', name=zone_name), zone_name)
    if not zone or zone.get('status') != 'active':
        raise ValueError(f'An active Cloudflare DNS zone is required for {zone_name}')
    return zone


def _ensure_email_routing(api, zone_id):
    routing_path = f'/zones/{zone_id}/email/routing'
    current = api.call('GET', routing_path) or {}
    if not current.get('enabled'):
        try:
            api.call('POST', routing_path + '/dns')
        except CloudflareError as error:
            # 409 / already configured DNS records is safe when re-running setup.
            if error.status != 409:
                raise
        api.call('POST', routing_path + '/enable')


def _ensure_service_token(api, account, existing_state):
    tokens_path = account + '/access/service_tokens'
    existing_remote = one((t for t in api.list(tokens_path) if t.get('name') == SERVICE_TOKEN_NAME), SERVICE_TOKEN_NAME)
    saved = existing_state or {}
    if (
        existing_remote
        and saved.get('service_token_id') == existing_remote.get('id')
        and saved.get('service_token_client_id') == existing_remote.get('client_id')
        and saved.get('service_token_client_secret')
    ):
        return {
            'id': existing_remote['id'],
            'client_id': existing_remote['client_id'],
            'client_secret': saved['service_token_client_secret'],
        }
    if existing_remote:
        rotated = api.call('POST', f"{tokens_path}/{existing_remote['id']}/rotate")
        return {
            'id': rotated['id'],
            'client_id': rotated['client_id'],
            'client_secret': rotated['client_secret'],
        }
    created = api.call('POST', tokens_path, {'name': SERVICE_TOKEN_NAME, 'duration': '8760h'})
    return {
        'id': created['id'],
        'client_id': created['client_id'],
        'client_secret': created['client_secret'],
    }


def setup_inbound(api, *, webhook_secret, worker_source, existing_state=None):
    """Provision Cloudflare Email Routing, Access Service Token, Tunnel, Relay Worker, and catch-all rule."""
    if not webhook_secret or len(webhook_secret.strip()) < 32:
        raise ValueError('INBOUND_WEBHOOK_SECRET must be at least 32 characters')

    zone = get_zone(api, ZONE)
    zone_id = zone['id']
    account_id = zone['account']['id']
    account = account_path({'account_id': account_id})

    org = api.call('GET', account + '/access/organizations') or {}
    auth_domain = org.get('auth_domain', '')
    if not re.fullmatch(r'[a-z0-9-]+\.cloudflareaccess\.com', auth_domain):
        raise ValueError('Set up the Cloudflare Zero Trust team for this account first')

    _ensure_email_routing(api, zone_id)

    service_token = _ensure_service_token(api, account, existing_state)

    policies_path = account + '/access/policies'
    expected_include = [{'service_token': {'token_id': service_token['id']}}]
    policy = one((p for p in api.list(policies_path) if p.get('name') == POLICY_NAME), POLICY_NAME)
    policy_body = {'name': POLICY_NAME, 'decision': 'non_identity', 'include': expected_include}
    if not policy:
        policy = api.call('POST', policies_path, policy_body)
    elif policy.get('decision') != 'non_identity' or policy.get('include') != expected_include:
        policy = api.call('PUT', policies_path + '/' + policy['id'], policy_body)

    apps_path = account + '/access/apps'
    app_settings = {
        'name': APP_NAME,
        'domain': INBOUND_HOST,
        'type': 'self_hosted',
        'auto_redirect_to_identity': False,
        'app_launcher_visible': False,
        'policies': [{'id': policy['id']}],
    }
    app = one((a for a in api.list(apps_path) if a.get('domain') == INBOUND_HOST), INBOUND_HOST)
    if not app:
        if policy.get('app_count', 0):
            raise ValueError('An existing Mail inbound Access policy is already attached to another application')
        app = api.call('POST', apps_path, app_settings)
    else:
        app = api.call('GET', apps_path + '/' + app['id'])
        if app.get('name') != APP_NAME:
            raise ValueError(f'An existing Cloudflare Access application for {INBOUND_HOST} needs review')
        attached = {p['id'] for p in app.get('policies', [])}
        if attached != {policy['id']}:
            app = api.call('PUT', apps_path + '/' + app['id'], app_settings)
    if not re.fullmatch(r'[a-f0-9]{64}', app.get('aud', '')):
        raise ValueError(f'Cloudflare Access application for {INBOUND_HOST} returned an invalid audience tag')

    tunnels_path = account + '/cfd_tunnel'
    tunnel = one(api.list(tunnels_path, name=TUNNEL_NAME, is_deleted='false'), TUNNEL_NAME)
    if not tunnel:
        tunnel = api.call('POST', tunnels_path, {'name': TUNNEL_NAME, 'config_src': 'cloudflare'})
    if tunnel.get('config_src') != 'cloudflare' and not tunnel.get('remote_config'):
        raise ValueError('A remotely managed Cloudflare Tunnel is required for Mail inbound')
    tunnel_path = tunnels_path + '/' + tunnel['id']
    expected_ingress = [
        {
            'hostname': INBOUND_HOST,
            'path': INBOUND_PATH_REGEX,
            'service': ORIGIN,
            'originRequest': {
                'access': {
                    'required': True,
                    'teamName': auth_domain.split('.')[0],
                    'audTag': [app['aud']],
                },
            },
        },
        {'service': 'http_status:404'},
    ]
    try:
        saved_cfg = api.call('GET', tunnel_path + '/configurations') or {}
        current_ingress = (saved_cfg.get('config') or {}).get('ingress') or []
    except CloudflareError as error:
        if error.status != 404:
            raise
        current_ingress = []
    if any(
        rule.get('hostname') not in (None, INBOUND_HOST) or rule.get('service') not in (ORIGIN, 'http_status:404')
        for rule in current_ingress
    ):
        raise ValueError('The existing Mail inbound Cloudflare Tunnel contains an unexpected route')
    if current_ingress != expected_ingress:
        api.call('PUT', tunnel_path + '/configurations', {'config': {'ingress': expected_ingress}})
    tunnel_token = api.call('GET', tunnel_path + '/token')

    records_path = f'/zones/{zone_id}/dns_records'
    dns = one(api.list(records_path, name=INBOUND_HOST), INBOUND_HOST)
    target = tunnel['id'] + '.cfargotunnel.com'
    if not dns:
        api.call('POST', records_path, {'name': INBOUND_HOST, 'type': 'CNAME', 'content': target, 'proxied': True, 'ttl': 1})
    elif dns.get('content') != target or dns.get('type') != 'CNAME' or not dns.get('proxied'):
        raise ValueError(f'The existing DNS record for {INBOUND_HOST} points to a different service')

    upload_worker(
        api,
        account_id,
        worker_source,
        script_name=WORKER_NAME,
        bindings=[
            {'type': 'plain_text', 'name': 'INBOUND_URL', 'text': INBOUND_URL},
            {'type': 'secret_text', 'name': 'INBOUND_WEBHOOK_SECRET', 'text': webhook_secret.strip()},
            {'type': 'secret_text', 'name': 'CF_ACCESS_CLIENT_ID', 'text': service_token['client_id']},
            {'type': 'secret_text', 'name': 'CF_ACCESS_CLIENT_SECRET', 'text': service_token['client_secret']},
        ],
    )

    api.call(
        'PUT',
        f'/zones/{zone_id}/email/routing/rules/catch_all',
        {
            'name': 'Route klever.lol to Stalwart on Guaranine',
            'enabled': True,
            'matchers': [{'type': 'all'}],
            'actions': [{'type': 'worker', 'value': [WORKER_NAME]}],
        },
    )

    state = {
        'account_id': account_id,
        'zone_id': zone_id,
        'application_id': app['id'],
        'policy_id': policy['id'],
        'issuer': 'https://' + auth_domain,
        'audience': app['aud'],
        'tunnel_id': tunnel['id'],
        'worker_name': WORKER_NAME,
        'inbound_url': INBOUND_URL,
        'service_token_id': service_token['id'],
        'service_token_client_id': service_token['client_id'],
        'service_token_client_secret': service_token['client_secret'],
    }
    return state, tunnel_token


def upsert_dns_records(api, zone_id, records, *, zone_name=ZONE):
    """Safely create or update DNS-only outbound mail records (SPF/DKIM/DMARC/return-path)."""
    records_path = f'/zones/{zone_id}/dns_records'
    results = []
    for rec in records:
        rtype = str(rec['type']).upper().strip()
        name = str(rec['name']).strip().rstrip('.').lower()
        content = str(rec['content']).strip()
        if not name.endswith(zone_name):
            raise ValueError(f'Refusing to modify DNS record outside {zone_name}: {name}')
        if name in PROTECTED_HOSTNAMES:
            raise ValueError(f'Refusing to overwrite protected record {name}')
        if name == zone_name and rtype == 'MX':
            raise ValueError(f'Refusing to overwrite apex {zone_name} MX records owned by Cloudflare Email Routing')

        body = {'type': rtype, 'name': name, 'content': content, 'ttl': 1}
        if rtype in ('A', 'AAAA', 'CNAME'):
            body['proxied'] = False
        if rtype == 'MX':
            body['priority'] = int(rec.get('priority', 10))

        existing = list(api.list(records_path, type=rtype, name=name))
        if rec.get('create_only') and existing:
            results.append({'action': 'kept', 'type': rtype, 'name': name})
            continue

        # Match exact existing record first, else update singleton (DKIM / send SPF / send MX).
        exact = next((e for e in existing if e.get('content', '').strip('"') == content.strip('"')), None)
        if exact:
            results.append({'action': 'unchanged', 'type': rtype, 'name': name})
            continue
        if len(existing) == 1 and rtype in ('TXT', 'CNAME', 'MX'):
            api.call('PUT', f"{records_path}/{existing[0]['id']}", body)
            results.append({'action': 'updated', 'type': rtype, 'name': name})
        else:
            api.call('POST', records_path, body)
            results.append({'action': 'created', 'type': rtype, 'name': name})
    return results
