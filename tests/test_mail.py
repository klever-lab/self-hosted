"""Unit, security, and manifest tests for klever.lol Mail (Mailflare + Cloudflare + Resend)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import mail as mail_cli  # noqa: E402
import mail_cloudflare  # noqa: E402
import mail_resend  # noqa: E402


class MailManifestSecurityTests(unittest.TestCase):
    def _load_docs(self, rel_path: str):
        return [d for d in yaml.safe_load_all((ROOT / rel_path).read_text(encoding='utf-8')) if d is not None]

    def test_stack_manifests_enforce_restricted_pod_security_and_digest_pinning(self):
        docs = self._load_docs('apps/mail/stack.yaml')
        ns = next(d for d in docs if d['kind'] == 'Namespace')
        self.assertEqual(ns['metadata']['name'], 'mail')
        self.assertEqual(ns['metadata']['labels']['pod-security.kubernetes.io/enforce'], 'restricted')

        dep = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'] == 'mail')
        pod_spec = dep['spec']['template']['spec']
        self.assertFalse(pod_spec['automountServiceAccountToken'])
        self.assertTrue(pod_spec['securityContext']['runAsNonRoot'])
        self.assertEqual(pod_spec['securityContext']['seccompProfile']['type'], 'RuntimeDefault')

        container = pod_spec['containers'][0]
        self.assertRegex(container['image'], r'^ghcr\.io/hieunc229/mailflare:[^@]+@sha256:[a-f0-9]{64}$')
        sc = container['securityContext']
        self.assertFalse(sc['allowPrivilegeEscalation'])
        self.assertTrue(sc['readOnlyRootFilesystem'])
        self.assertEqual(sc['capabilities']['drop'], ['ALL'])

        env = {e['name']: e['value'] for e in container['env']}
        self.assertEqual(env['SMTP_INBOUND_PORT'], '0')
        self.assertEqual(env['INBOUND_REQUIRE_SIGNED_HEADERS'], '1')
        self.assertEqual(env['DATA_DIR'], '/data')
        self.assertEqual(env['PORT'], '3000')

        # NetworkPolicy restricts ingress to edge, inbound tunnel, and explicitly labeled clients.
        netpol = next(d for d in docs if d['kind'] == 'NetworkPolicy' and d['metadata']['name'] == 'mail')
        ingress_from = netpol['spec']['ingress'][0]['from']
        self.assertIn({'podSelector': {'matchLabels': {'app': 'edge'}}}, ingress_from)
        self.assertIn({'podSelector': {'matchLabels': {'app': 'mail-inbound-tunnel'}}}, ingress_from)
        self.assertIn(
            {'namespaceSelector': {}, 'podSelector': {'matchLabels': {'mail.klever.lol/client': 'true'}}},
            ingress_from,
        )
        # Egress blocks private/Tailscale/link-local CIDRs.
        public_egress = netpol['spec']['egress'][1]
        blocked = set(public_egress['to'][0]['ipBlock']['except'])
        self.assertTrue({'10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', '169.254.0.0/16'}.issubset(blocked))

    def test_inbound_tunnel_manifest_is_hardened_and_scoped(self):
        docs = self._load_docs('apps/mail/inbound-tunnel.yaml')
        dep = next(d for d in docs if d['kind'] == 'Deployment')
        self.assertEqual(dep['metadata']['name'], 'mail-inbound-tunnel')
        self.assertEqual(dep['metadata']['namespace'], 'mail')
        c = dep['spec']['template']['spec']['containers'][0]
        self.assertRegex(c['image'], r'^docker\.io/cloudflare/cloudflared:[^@]+@sha256:[a-f0-9]{64}$')
        self.assertTrue(c['securityContext']['readOnlyRootFilesystem'])
        self.assertFalse(c['securityContext']['allowPrivilegeEscalation'])
        self.assertEqual(c['securityContext']['capabilities']['drop'], ['ALL'])

        netpol = next(d for d in docs if d['kind'] == 'NetworkPolicy')
        self.assertEqual(netpol['spec']['policyTypes'], ['Egress'])
        # Tunnel egress only reaches kube-dns, mail:3000, and Cloudflare IPv4 ranges.
        targets = netpol['spec']['egress']
        self.assertIn({'to': [{'podSelector': {'matchLabels': {'app': 'mail'}}}], 'ports': [{'protocol': 'TCP', 'port': 3000}]}, targets)

    def test_relay_worker_contains_v2_hmac_and_access_headers(self):
        src = (ROOT / 'apps/mail/worker/relay.js').read_text(encoding='utf-8')
        self.assertIn('CF-Access-Client-Id', src)
        self.assertIn('CF-Access-Client-Secret', src)
        self.assertIn('X-Mailflare-Signature', src)
        self.assertIn('X-Mailflare-Timestamp', src)
        self.assertIn('v2\\n${timestamp}\\n${from}\\n${to}\\n${headers}\\n', src)
        self.assertIn('message.setReject', src)
        self.assertIn('throw error;', src)
        if shutil.which('node'):
            res = subprocess.run(['node', '--check', str(ROOT / 'apps/mail/worker/relay.js')], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)


class FakeCloudflareAPI:
    def __init__(self, *, routing_enabled=False, existing_records=None, existing_service_tokens=None):
        self.token = 'test-cf-token'
        self.calls = []
        self.routing_enabled = routing_enabled
        self.zone_id = 'z' * 32
        self.account_id = 'a' * 32
        self.aud = 'b' * 64
        self.records = list(existing_records or [])
        self.service_tokens = list(existing_service_tokens or [])
        self.policies = []
        self.apps = []
        self.tunnels = []
        self.tunnel_config = None
        self.catch_all = None

    def list(self, path, **filters):
        self.calls.append(('LIST', path, filters))
        if path == '/zones':
            return [{'id': self.zone_id, 'name': mail_cloudflare.ZONE, 'status': 'active', 'account': {'id': self.account_id}}]
        if path.endswith('/access/service_tokens'):
            return list(self.service_tokens)
        if path.endswith('/access/policies'):
            return list(self.policies)
        if path.endswith('/access/apps'):
            return list(self.apps)
        if path.endswith('/cfd_tunnel'):
            return [t for t in self.tunnels if t['name'] == filters.get('name')]
        if path.endswith('/dns_records'):
            out = []
            for r in self.records:
                if filters.get('name') and r['name'] != filters['name']:
                    continue
                if filters.get('type') and r['type'] != filters['type']:
                    continue
                out.append(r)
            return out
        return []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith('/access/organizations'):
            return {'auth_domain': 'bahasadri.cloudflareaccess.com'}
        if path == f'/zones/{self.zone_id}/email/routing' and method == 'GET':
            return {'enabled': self.routing_enabled}
        if path.endswith('/email/routing/dns'):
            return {'ok': True}
        if path.endswith('/email/routing/enable'):
            self.routing_enabled = True
            return {'enabled': True}
        if path.endswith('/access/service_tokens') and method == 'POST':
            tok = {'id': 'st-1', 'name': body['name'], 'client_id': 'cid-123.access', 'client_secret': 'csec-456'}
            self.service_tokens.append(tok)
            return tok
        if '/access/service_tokens/' in path and path.endswith('/rotate'):
            return {'id': 'st-1', 'name': mail_cloudflare.SERVICE_TOKEN_NAME, 'client_id': 'cid-123.access', 'client_secret': 'csec-rotated'}
        if path.endswith('/access/policies') and method == 'POST':
            pol = {'id': 'pol-1', 'app_count': 0, **body}
            self.policies.append(pol)
            return pol
        if path.endswith('/access/apps') and method == 'POST':
            app = {'id': 'app-1', 'aud': self.aud, **body}
            self.apps.append(app)
            return app
        if path.endswith('/cfd_tunnel') and method == 'POST':
            tun = {'id': 'tun-1', 'name': body['name'], 'config_src': 'cloudflare'}
            self.tunnels.append(tun)
            return tun
        if path.endswith('/configurations') and method == 'GET':
            return {'config': {'ingress': self.tunnel_config or []}}
        if path.endswith('/configurations') and method == 'PUT':
            self.tunnel_config = body['config']['ingress']
            return {'config': body['config']}
        if path.endswith('/token') and method == 'GET':
            return 'eyJ0dW5uZWwiOiJ0b2tlbiJ9'
        if path.endswith('/dns_records') and method == 'POST':
            rec = {'id': f'rec-{len(self.records) + 1}', **body}
            self.records.append(rec)
            return rec
        if '/dns_records/' in path and method == 'PUT':
            rid = path.rsplit('/', 1)[-1]
            for idx, r in enumerate(self.records):
                if r['id'] == rid:
                    self.records[idx] = {'id': rid, **body}
                    return self.records[idx]
            raise AssertionError(f'Missing record {rid}')
        if path.endswith('/email/routing/rules/catch_all') and method == 'PUT':
            self.catch_all = body
            return body
        raise AssertionError(f'Unexpected call: {method} {path}')


class MailCloudflareTests(unittest.TestCase):
    def test_setup_inbound_provisions_restricted_path_tunnel_access_and_worker(self):
        api = FakeCloudflareAPI()
        uploaded = {}

        def fake_upload(_api, account_id, worker_source, *, bindings, script_name):
            uploaded.update({'account_id': account_id, 'source': worker_source, 'bindings': bindings, 'script_name': script_name})
            return {'id': script_name}

        with patch.object(mail_cloudflare, 'upload_worker', side_effect=fake_upload):
            state, tunnel_token = mail_cloudflare.setup_inbound(
                api,
                webhook_secret='s' * 64,
                worker_source='export default { async email() {} };',
            )

        self.assertEqual(tunnel_token, 'eyJ0dW5uZWwiOiJ0b2tlbiJ9')
        self.assertTrue(api.routing_enabled)
        self.assertEqual(api.policies[0]['decision'], 'non_identity')
        self.assertEqual(api.policies[0]['include'], [{'service_token': {'token_id': 'st-1'}}])
        # Tunnel restricts ingress strictly to ^/api/inbound$ with Access required.
        self.assertEqual(len(api.tunnel_config), 2)
        self.assertEqual(api.tunnel_config[0]['hostname'], 'mail-inbound.klever.lol')
        self.assertEqual(api.tunnel_config[0]['path'], '^/api/inbound$')
        self.assertEqual(api.tunnel_config[0]['service'], 'http://mail:3000')
        self.assertTrue(api.tunnel_config[0]['originRequest']['access']['required'])
        self.assertEqual(api.tunnel_config[1], {'service': 'http_status:404'})
        # Proxied CNAME points to tunnel.
        cname = next(r for r in api.records if r['name'] == 'mail-inbound.klever.lol')
        self.assertEqual(cname['type'], 'CNAME')
        self.assertEqual(cname['content'], 'tun-1.cfargotunnel.com')
        self.assertTrue(cname['proxied'])
        # Worker bindings carry URL, HMAC secret, and CF Access Service Token.
        binding_map = {b['name']: b for b in uploaded['bindings']}
        self.assertEqual(binding_map['MAILFLARE_URL']['text'], 'https://mail-inbound.klever.lol')
        self.assertEqual(binding_map['INBOUND_WEBHOOK_SECRET']['type'], 'secret_text')
        self.assertEqual(binding_map['CF_ACCESS_CLIENT_ID']['text'], 'cid-123.access')
        self.assertEqual(binding_map['CF_ACCESS_CLIENT_SECRET']['text'], 'csec-456')
        # Catch-all rule points to Worker.
        self.assertEqual(api.catch_all['actions'], [{'type': 'worker', 'value': ['klever-mail-relay']}])
        self.assertEqual(state['service_token_client_id'], 'cid-123.access')

    def test_upsert_dns_guards_refuse_protected_and_apex_mx_records(self):
        api = FakeCloudflareAPI()
        with self.assertRaises(ValueError):
            mail_cloudflare.upsert_dns_records(api, api.zone_id, [{'type': 'MX', 'name': 'klever.lol', 'content': 'bad.example'}])
        with self.assertRaises(ValueError):
            mail_cloudflare.upsert_dns_records(api, api.zone_id, [{'type': 'CNAME', 'name': 'vpn.klever.lol', 'content': 'bad.example'}])
        with self.assertRaises(ValueError):
            mail_cloudflare.upsert_dns_records(api, api.zone_id, [{'type': 'TXT', 'name': 'evil.other.com', 'content': 'x'}])


class MailResendTests(unittest.TestCase):
    def test_resend_record_translation_and_setup(self):
        api = FakeCloudflareAPI()
        fake_domain = {
            'id': 'dom-123',
            'name': 'klever.lol',
            'status': 'not_started',
            'records': [
                {'record': 'SPF', 'name': 'send', 'type': 'MX', 'value': 'feedback-smtp.us-east-1.amazonses.com', 'priority': 10},
                {'record': 'SPF', 'name': 'send', 'type': 'TXT', 'value': 'v=spf1 include:amazonses.com ~all'},
                {'record': 'DKIM', 'name': 'resend._domainkey', 'type': 'TXT', 'value': 'p=MIGfMA0GCSqGSIb3DQEBAQUAA4'},
                # Apex MX (if Resend ever suggested one) must be ignored to preserve Cloudflare Email Routing.
                {'record': 'MX', 'name': '@', 'type': 'MX', 'value': 'inbound-smtp.us-east-1.amazonaws.com', 'priority': 10},
            ],
        }
        verified_domain = {**fake_domain, 'status': 'verified'}

        with patch.object(mail_resend.ResendClient, 'list_domains', return_value=[]), \
             patch.object(mail_resend.ResendClient, 'create_domain', return_value=fake_domain), \
             patch.object(mail_resend.ResendClient, 'verify_domain', return_value={'id': 'dom-123'}), \
             patch.object(mail_resend.ResendClient, 'get_domain', return_value=verified_domain):
            outbound, changes = mail_resend.setup_resend('re_test_key+1/2', api, wait_seconds=5, poll_interval=0.01)

        self.assertEqual(outbound['provider'], 'resend')
        self.assertEqual(outbound['resend_domain_status'], 'verified')
        self.assertEqual(outbound['smtp_url'], 'smtps://resend:re_test_key%2B1%2F2@smtp.resend.com:465')
        names_types = {(r['type'], r['name']) for r in api.records}
        self.assertIn(('MX', 'send.klever.lol'), names_types)
        self.assertIn(('TXT', 'send.klever.lol'), names_types)
        self.assertIn(('TXT', 'resend._domainkey.klever.lol'), names_types)
        self.assertIn(('TXT', '_dmarc.klever.lol'), names_types)
        self.assertNotIn(('MX', 'klever.lol'), names_types)
        self.assertEqual(len(changes), 4)


class MailOperatorCLITests(unittest.TestCase):
    def test_init_secrets_and_build_env_and_permission_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'state'
            mail_dir = state_dir / 'mail'
            with patch.object(mail_cli.manage, 'STATE', state_dir), patch.object(mail_cli, 'MAIL_STATE', mail_dir):
                sec1 = mail_cli.init_secrets()
                sec2 = mail_cli.init_secrets()
                self.assertEqual(sec1, sec2)
                self.assertEqual(stat.S_IMODE((mail_dir / 'secrets.json').stat().st_mode), 0o600)

                cfg = {'dns_suffix': 'tail3a78b9.ts.net', 'hostnames': {'mail': 'mail'}}
                env = mail_cli.build_mail_secret_env(cfg)
                self.assertEqual(env['APP_URL'], 'https://mail.tail3a78b9.ts.net')
                self.assertEqual(env['INBOUND_WEBHOOK_SECRET'], sec1['inbound_webhook_secret'])
                self.assertNotIn('RESEND_API_KEY', env)

                # Adding outbound.json populates RESEND_API_KEY and SMTP_URL.
                ob_path = mail_dir / 'outbound.json'
                mail_cli.manage.private_file(
                    ob_path,
                    json.dumps({'provider': 'resend', 'resend_api_key': 're_abc', 'smtp_url': 'smtps://resend:re_abc@smtp.resend.com:465'}),
                )
                env2 = mail_cli.build_mail_secret_env(cfg)
                self.assertEqual(env2['RESEND_API_KEY'], 're_abc')
                self.assertEqual(env2['SMTP_URL'], 'smtps://resend:re_abc@smtp.resend.com:465')

                # Group/world readable credential file must be rejected.
                bad_file = mail_dir / 'bad-token'
                bad_file.write_text('secret', encoding='utf-8')
                os.chmod(bad_file, 0o644)
                with self.assertRaises(ValueError):
                    mail_cli.read_private_text(bad_file)


if __name__ == '__main__':
    unittest.main()
