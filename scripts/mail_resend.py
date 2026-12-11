"""Configure klever.lol outbound sending via Resend and publish its DNS records to Cloudflare."""

from __future__ import annotations

import json
import time
import urllib.parse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from mail_cloudflare import ZONE, get_zone, upsert_dns_records

RESEND_API_BASE = 'https://api.resend.com'
RESEND_SMTP_HOST = 'smtp.resend.com'
RESEND_SMTP_PORT = 465
DEFAULT_DMARC_RECORD = 'v=DMARC1; p=quarantine; adkim=r; aspf=r; pct=100'


class ResendError(RuntimeError):
    def __init__(self, endpoint, status, message=''):
        super().__init__(f'Resend {endpoint}: HTTP {status}' + (f' ({message})' if message else ''))
        self.status = status


class ResendClient:
    def __init__(self, api_key):
        self.api_key = api_key.strip()
        if not self.api_key or any(ch.isspace() for ch in self.api_key):
            raise ValueError('Invalid Resend API key')

    def call(self, method, path, body=None):
        req = Request(
            RESEND_API_BASE + path,
            method=method,
            data=None if body is None else json.dumps(body).encode('utf-8'),
            headers={
                'Authorization': 'Bearer ' + self.api_key,
                'Content-Type': 'application/json',
                'User-Agent': 'klever-mail-cli/1.0',
            },
        )
        try:
            with urlopen(req, timeout=25) as response:
                return json.loads(response.read().decode('utf-8') or '{}')
        except HTTPError as error:
            raw = error.read().decode('utf-8', 'replace')
            try:
                msg = json.loads(raw).get('message') or raw
            except ValueError:
                msg = raw
            raise ResendError(path, error.code, msg[:240]) from None
        except URLError as error:
            raise RuntimeError(f'Resend request failed for {path}: {error.reason}') from None

    def list_domains(self):
        return (self.call('GET', '/domains') or {}).get('data') or []

    def get_domain(self, domain_id):
        return self.call('GET', '/domains/' + domain_id)

    def create_domain(self, name, *, region='us-east-1'):
        return self.call('POST', '/domains', {'name': name, 'region': region})

    def verify_domain(self, domain_id):
        return self.call('POST', f'/domains/{domain_id}/verify')


def _qualify_name(name, zone):
    cleaned = str(name or '').strip().rstrip('.').lower()
    if not cleaned or cleaned == '@':
        return zone
    if cleaned == zone or cleaned.endswith('.' + zone):
        return cleaned
    return f'{cleaned}.{zone}'


def resend_records_to_cloudflare(domain_obj, *, zone=ZONE, include_dmarc=True):
    """Translate Resend domain DNS requirements into Cloudflare DNS-only upsert specs."""
    specs = []
    for rec in domain_obj.get('records') or []:
        rtype = str(rec.get('type', '')).upper().strip()
        fqdn = _qualify_name(rec.get('name', ''), zone)
        value = str(rec.get('value', '')).strip()
        if not rtype or not value:
            continue
        # Never touch apex MX records — Cloudflare Email Routing owns inbound MX on klever.lol.
        if fqdn == zone and rtype == 'MX':
            continue
        entry = {'type': rtype, 'name': fqdn, 'content': value}
        if rtype == 'MX' and rec.get('priority') is not None:
            entry['priority'] = int(rec['priority'])
        specs.append(entry)
    if include_dmarc:
        specs.append({
            'type': 'TXT',
            'name': '_dmarc.' + zone,
            'content': DEFAULT_DMARC_RECORD,
            'create_only': True,
        })
    return specs


def format_txt_content(value):
    """Format a TXT record value as RFC 1035 quoted <=255-byte character strings for Cloudflare v5."""
    cleaned = str(value or '').strip()
    if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
        return cleaned
    chunks = []
    cur = []
    cur_len = 0
    for ch in cleaned:
        esc = '\\\\' if ch == '\\' else ('\\"' if ch == '"' else ch)
        if cur and cur_len + len(esc) > 255:
            chunks.append(''.join(cur))
            cur = []
            cur_len = 0
        cur.append(esc)
        cur_len += len(esc)
    chunks.append(''.join(cur))
    return ' '.join(f'"{chunk}"' for chunk in chunks)


def resend_records_to_terraform(domain_obj, *, zone=ZONE):
    """Translate Resend DNS records into Terraform outbound_dns_records entries (excluding apex MX & _dmarc)."""
    specs = resend_records_to_cloudflare(domain_obj, zone=zone, include_dmarc=False)
    seen = {}
    records = []
    for spec in specs:
        rtype = spec['type']
        name = spec['name']
        if name == '_dmarc.' + zone and rtype == 'TXT':
            continue
        base_key = f"{rtype.lower()}-{name}"
        count = seen.get(base_key, 0) + 1
        seen[base_key] = count
        key = base_key if count == 1 else f'{base_key}-{count}'
        content = format_txt_content(spec['content']) if rtype == 'TXT' else spec['content']
        entry = {'key': key, 'name': name, 'type': rtype, 'content': content}
        if 'priority' in spec:
            entry['priority'] = spec['priority']
        records.append(entry)
    return records


def ensure_resend_domain(resend_api_key, *, zone=ZONE, region='us-east-1'):
    """Ensure zone exists in Resend and return (ResendClient, domain_dict)."""
    client = ResendClient(resend_api_key)
    existing = next((d for d in client.list_domains() if str(d.get('name', '')).lower() == zone), None)
    if existing:
        domain = client.get_domain(existing['id'])
    else:
        domain = client.create_domain(zone, region=region)
    return client, domain


def verify_resend_domain(client, domain_id, *, current_status='not_started', wait_seconds=30, poll_interval=3.0):
    """Trigger Resend domain verification and poll until verified or timeout."""
    domain_status = str(current_status or 'not_started')
    if domain_status == 'verified':
        return domain_status
    client.verify_domain(domain_id)
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        current = client.get_domain(domain_id)
        domain_status = str(current.get('status', 'pending'))
        if domain_status == 'verified' or time.monotonic() >= deadline:
            break
        time.sleep(poll_interval)
    return domain_status


def build_resend_smtp_url(api_key):
    encoded = urllib.parse.quote(api_key.strip(), safe='')
    return f'smtps://resend:{encoded}@{RESEND_SMTP_HOST}:{RESEND_SMTP_PORT}'


def setup_resend(
    resend_api_key,
    cf_api=None,
    *,
    zone=ZONE,
    region='us-east-1',
    skip_dns=False,
    wait_seconds=30,
    poll_interval=3.0,
):
    """Register klever.lol in Resend, sync DNS records in Cloudflare, and trigger verification."""
    dns_changes = []
    domain_id = ''
    domain_status = 'unverified'

    if not skip_dns:
        client, domain = ensure_resend_domain(resend_api_key, zone=zone, region=region)
        domain_id = domain['id']
        domain_status = str(domain.get('status', 'not_started'))

        if cf_api is None:
            raise ValueError('A Cloudflare API client is required to publish Resend DNS records (or pass --skip-dns)')
        cf_zone = get_zone(cf_api, zone)
        specs = resend_records_to_cloudflare(domain, zone=zone, include_dmarc=True)
        dns_changes = upsert_dns_records(cf_api, cf_zone['id'], specs, zone_name=zone)
        domain_status = verify_resend_domain(
            client,
            domain_id,
            current_status=domain_status,
            wait_seconds=wait_seconds,
            poll_interval=poll_interval,
        )
    else:
        ResendClient(resend_api_key)

    outbound = {
        'provider': 'resend',
        'domain': zone,
        'resend_api_key': resend_api_key.strip(),
        'smtp_url': build_resend_smtp_url(resend_api_key),
        'resend_domain_id': domain_id,
        'resend_domain_status': domain_status,
    }
    return outbound, dns_changes
