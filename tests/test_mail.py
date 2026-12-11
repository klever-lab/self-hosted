"""Unit, security, bridge, and manifest tests for klever.lol Mail (Stalwart + Roundcube)."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import smtplib
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import mail as mail_cli  # noqa: E402
import mail_cloudflare  # noqa: E402
import mail_resend  # noqa: E402


def _load_bridge():
    spec = importlib.util.spec_from_file_location('mail_bridge', ROOT / 'apps/mail/bridge.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bridge = _load_bridge()


class MailManifestSecurityTests(unittest.TestCase):
    def _load_docs(self, rel_path: str):
        return [d for d in yaml.safe_load_all((ROOT / rel_path).read_text(encoding='utf-8')) if d is not None]

    def test_stack_uses_official_digest_pinned_images_and_restricted_security(self):
        docs = self._load_docs('apps/mail/stack.yaml')
        ns = next(d for d in docs if d['kind'] == 'Namespace')
        self.assertEqual(ns['metadata']['name'], 'mail')
        self.assertEqual(ns['metadata']['labels']['pod-security.kubernetes.io/enforce'], 'restricted')

        deps = {d['metadata']['name']: d for d in docs if d['kind'] == 'Deployment'}
        self.assertEqual(set(deps), {'stalwart', 'roundcube', 'mail-inbound-bridge'})

        # Stalwart
        st_pod = deps['stalwart']['spec']['template']['spec']
        self.assertFalse(st_pod['automountServiceAccountToken'])
        self.assertTrue(st_pod['securityContext']['runAsNonRoot'])
        self.assertEqual(st_pod['securityContext']['runAsUser'], 2000)
        st_c = st_pod['containers'][0]
        self.assertRegex(st_c['image'], r'^docker\.io/stalwartlabs/stalwart:v[^@]+@sha256:[a-f0-9]{64}$')
        self.assertFalse(st_c['securityContext']['allowPrivilegeEscalation'])
        self.assertTrue(st_c['securityContext']['readOnlyRootFilesystem'])
        self.assertEqual(st_c['securityContext']['capabilities']['drop'], ['ALL'])
        self.assertEqual(st_c['securityContext']['capabilities']['add'], ['NET_BIND_SERVICE'])

        # Roundcube
        rc_pod = deps['roundcube']['spec']['template']['spec']
        self.assertFalse(rc_pod['automountServiceAccountToken'])
        self.assertTrue(rc_pod['securityContext']['runAsNonRoot'])
        self.assertEqual(rc_pod['securityContext']['runAsUser'], 33)
        rc_c = rc_pod['containers'][0]
        self.assertRegex(rc_c['image'], r'^docker\.io/roundcube/roundcubemail:[^@]+-nonroot@sha256:[a-f0-9]{64}$')
        self.assertFalse(rc_c['securityContext']['allowPrivilegeEscalation'])
        self.assertTrue(rc_c['securityContext']['readOnlyRootFilesystem'])
        self.assertEqual(rc_c['securityContext']['capabilities']['drop'], ['ALL'])

        # Bridge
        br_pod = deps['mail-inbound-bridge']['spec']['template']['spec']
        self.assertFalse(br_pod['automountServiceAccountToken'])
        br_c = br_pod['containers'][0]
        self.assertRegex(br_c['image'], r'^docker\.io/library/python:3\.13-slim@sha256:[a-f0-9]{64}$')
        self.assertTrue(br_c['securityContext']['readOnlyRootFilesystem'])
        self.assertEqual(br_c['securityContext']['capabilities']['drop'], ['ALL'])

        # NetworkPolicies: Stalwart blocks direct port 25 egress and scopes port 25 ingress solely to bridge.
        netpols = {d['metadata']['name']: d for d in docs if d['kind'] == 'NetworkPolicy'}
        st_np = netpols['stalwart']['spec']
        smtp_rules = [r for r in st_np['ingress'] if any(p['port'] == 25 for p in r['ports'])]
        self.assertEqual(len(smtp_rules), 1)
        self.assertEqual(smtp_rules[0]['from'], [{'podSelector': {'matchLabels': {'app': 'mail-inbound-bridge'}}}])
        public_egress = st_np['egress'][1]
        self.assertNotIn({'protocol': 'TCP', 'port': 25}, public_egress['ports'])
        blocked = set(public_egress['to'][0]['ipBlock']['except'])
        self.assertTrue({'10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '100.64.0.0/10', '169.254.0.0/16'}.issubset(blocked))

        # Roundcube has zero public internet egress (only kube-dns + stalwart).
        self.assertEqual(len(netpols['roundcube']['spec']['egress']), 2)

    def test_inbound_tunnel_reaches_only_bridge_not_stalwart_or_roundcube(self):
        docs = self._load_docs('apps/mail/inbound-tunnel.yaml')
        dep = next(d for d in docs if d['kind'] == 'Deployment')
        c = dep['spec']['template']['spec']['containers'][0]
        self.assertRegex(c['image'], r'^docker\.io/cloudflare/cloudflared:[^@]+@sha256:[a-f0-9]{64}$')
        self.assertTrue(c['securityContext']['readOnlyRootFilesystem'])
        netpol = next(d for d in docs if d['kind'] == 'NetworkPolicy')
        targets = netpol['spec']['egress']
        self.assertIn(
            {'to': [{'podSelector': {'matchLabels': {'app': 'mail-inbound-bridge'}}}], 'ports': [{'protocol': 'TCP', 'port': 8081}]},
            targets,
        )
        self.assertNotIn('stalwart', str(targets))
        self.assertNotIn('roundcube', str(targets))

    def test_relay_worker_syntax_and_headers(self):
        src = (ROOT / 'apps/mail/worker/relay.js').read_text(encoding='utf-8')
        self.assertIn('CF-Access-Client-Id', src)
        self.assertIn('CF-Access-Client-Secret', src)
        self.assertIn('X-Mail-Signature', src)
        self.assertIn('X-Mail-Timestamp', src)
        self.assertIn('redirect: "manual"', src)
        self.assertIn('message.setReject', src)
        if shutil.which('node'):
            res = subprocess.run(['node', '--check', str(ROOT / 'apps/mail/worker/relay.js')], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)


class InboundBridgeUnitTests(unittest.TestCase):
    def test_hmac_signature_verification_and_replay_protection(self):
        secret = 'a' * 64
        raw = b'From: alice@example.com\r\nTo: kian@klever.lol\r\nSubject: Hi\r\n\r\nHello\r\n'
        now = 1_800_000_000
        ts = str(now)
        sig = bridge.compute_signature(secret, ts, 'alice@example.com', 'kian@klever.lol', raw)

        ok, _ = bridge.verify_signature(secret, ts, sig, 'alice@example.com', 'kian@klever.lol', raw, now=now + 60)
        self.assertTrue(ok)
        # Tampered body fails
        ok_bad, _ = bridge.verify_signature(secret, ts, sig, 'alice@example.com', 'kian@klever.lol', raw + b'x', now=now)
        self.assertFalse(ok_bad)
        # Expired timestamp fails
        ok_old, _ = bridge.verify_signature(secret, ts, sig, 'alice@example.com', 'kian@klever.lol', raw, now=now + 600)
        self.assertFalse(ok_old)

    def test_deliver_to_stalwart_maps_smtp_550_to_404_and_transient_to_503(self):
        raw = b'Subject: test\r\n\r\nhi\r\n'
        # Wrong domain rejected immediately
        status, payload = bridge.deliver_to_stalwart('a@example.com', 'nobody@other.com', raw)
        self.assertEqual(status, 404)
        self.assertEqual(payload['action'], 'reject')

        # 550 unknown mailbox -> 404 (triggers permanent SMTP 550 at Cloudflare edge)
        mock_smtp = MagicMock()
        mock_smtp.__enter__.return_value.sendmail.side_effect = smtplib.SMTPRecipientsRefused({'x@klever.lol': (550, b'User unknown')})
        with patch.object(bridge.smtplib, 'SMTP', return_value=mock_smtp):
            status, payload = bridge.deliver_to_stalwart('a@example.com', 'x@klever.lol', raw)
        self.assertEqual(status, 404)
        self.assertIn('550', payload['reason'])

        # Connection failure -> 503 (triggers temporary SMTP 4xx deferral at Cloudflare edge)
        with patch.object(bridge.smtplib, 'SMTP', side_effect=OSError('connection refused')):
            status, _ = bridge.deliver_to_stalwart('a@example.com', 'kian@klever.lol', raw)
        self.assertEqual(status, 503)

        # Success -> 200
        ok_smtp = MagicMock()
        with patch.object(bridge.smtplib, 'SMTP', return_value=ok_smtp):
            status, payload = bridge.deliver_to_stalwart('a@example.com', 'kian@klever.lol', raw)
        self.assertEqual(status, 200)
        self.assertEqual(payload['action'], 'accept')


class FakeCloudflareAPI:
    def __init__(self):
        self.token = 'test-cf-token'
        self.routing_enabled = False
        self.zone_id = 'z' * 32
        self.account_id = 'a' * 32
        self.aud = 'b' * 64
        self.records = []
        self.service_tokens = []
        self.policies = []
        self.apps = []
        self.tunnels = []
        self.tunnel_config = None
        self.catch_all = None

    def list(self, path, **filters):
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
            return [
                r for r in self.records
                if (not filters.get('name') or r['name'] == filters['name'])
                and (not filters.get('type') or r['type'] == filters['type'])
            ]
        return []

    def call(self, method, path, body=None):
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
        if path.endswith('/email/routing/rules/catch_all') and method == 'PUT':
            self.catch_all = body
            return body
        raise AssertionError(f'Unexpected call: {method} {path}')


class MailCloudflareAndResendTests(unittest.TestCase):
    def test_setup_inbound_provisions_path_locked_tunnel_to_bridge(self):
        api = FakeCloudflareAPI()
        uploaded = {}

        def fake_upload(_api, account_id, worker_source, *, bindings, script_name):
            uploaded.update({'account_id': account_id, 'bindings': bindings, 'script_name': script_name})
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
        self.assertEqual(api.tunnel_config[0]['hostname'], 'mail-inbound.klever.lol')
        self.assertEqual(api.tunnel_config[0]['path'], '^/inbound$')
        self.assertEqual(api.tunnel_config[0]['service'], 'http://mail-inbound-bridge:8081')
        self.assertTrue(api.tunnel_config[0]['originRequest']['access']['required'])
        self.assertEqual(api.tunnel_config[1], {'service': 'http_status:404'})
        binding_map = {b['name']: b for b in uploaded['bindings']}
        self.assertEqual(binding_map['INBOUND_URL']['text'], 'https://mail-inbound.klever.lol/inbound')
        self.assertEqual(binding_map['CF_ACCESS_CLIENT_ID']['text'], 'cid-123.access')
        self.assertEqual(state['service_token_client_id'], 'cid-123.access')

    def test_upsert_dns_guards_refuse_protected_and_apex_mx_records(self):
        api = FakeCloudflareAPI()
        with self.assertRaises(ValueError):
            mail_cloudflare.upsert_dns_records(api, api.zone_id, [{'type': 'MX', 'name': 'klever.lol', 'content': 'bad.example'}])
        with self.assertRaises(ValueError):
            mail_cloudflare.upsert_dns_records(api, api.zone_id, [{'type': 'CNAME', 'name': 'vpn.klever.lol', 'content': 'bad.example'}])
        with self.assertRaises(ValueError):
            mail_cloudflare.upsert_dns_records(api, api.zone_id, [{'type': 'TXT', 'name': 'evil.other.com', 'content': 'x'}])

    def test_resend_setup_preserves_apex_mx_and_adds_dmarc(self):
        api = FakeCloudflareAPI()
        fake_domain = {
            'id': 'dom-123',
            'name': 'klever.lol',
            'status': 'not_started',
            'records': [
                {'record': 'SPF', 'name': 'send', 'type': 'MX', 'value': 'feedback-smtp.us-east-1.amazonses.com', 'priority': 10},
                {'record': 'SPF', 'name': 'send', 'type': 'TXT', 'value': 'v=spf1 include:amazonses.com ~all'},
                {'record': 'DKIM', 'name': 'resend._domainkey', 'type': 'TXT', 'value': 'p=MIGfMA0GCSqGSIb3DQEBAQUAA4'},
                {'record': 'MX', 'name': '@', 'type': 'MX', 'value': 'inbound-smtp.us-east-1.amazonaws.com', 'priority': 10},
            ],
        }
        with patch.object(mail_resend.ResendClient, 'list_domains', return_value=[]), \
             patch.object(mail_resend.ResendClient, 'create_domain', return_value=fake_domain), \
             patch.object(mail_resend.ResendClient, 'verify_domain', return_value={'id': 'dom-123'}), \
             patch.object(mail_resend.ResendClient, 'get_domain', return_value={**fake_domain, 'status': 'verified'}):
            outbound, changes = mail_resend.setup_resend('re_test+1/2', api, wait_seconds=5, poll_interval=0.01)

        self.assertEqual(outbound['resend_domain_status'], 'verified')
        self.assertEqual(outbound['smtp_url'], 'smtps://resend:re_test%2B1%2F2@smtp.resend.com:465')
        names_types = {(r['type'], r['name']) for r in api.records}
        self.assertIn(('MX', 'send.klever.lol'), names_types)
        self.assertIn(('TXT', 'resend._domainkey.klever.lol'), names_types)
        self.assertIn(('TXT', '_dmarc.klever.lol'), names_types)
        self.assertNotIn(('MX', 'klever.lol'), names_types)
        self.assertEqual(len(changes), 4)


class MailOperatorCLITests(unittest.TestCase):
    def test_secrets_des_key_length_and_local_part_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'state'
            mail_dir = state_dir / 'mail'
            with patch.object(mail_cli.manage, 'STATE', state_dir), patch.object(mail_cli, 'MAIL_STATE', mail_dir):
                sec = mail_cli.init_secrets()
                self.assertEqual(len(sec['inbound_webhook_secret']), 64)
                self.assertEqual(len(sec['roundcube_des_key']), 24)
                self.assertEqual(stat.S_IMODE((mail_dir / 'secrets.json').stat().st_mode), 0o600)
                k8s_data = mail_cli.build_mail_secret_data()
                self.assertEqual(k8s_data['roundcube-des-key'], sec['roundcube_des_key'])

                bad = mail_dir / 'world-readable'
                bad.write_text('secret', encoding='utf-8')
                os.chmod(bad, 0o644)
                with self.assertRaises(ValueError):
                    mail_cli.read_private_text(bad)

        self.assertEqual(mail_cli.validate_local_part('Shopping@Klever.LOL'), 'shopping')
        self.assertRegex(mail_cli.random_local_part(), r'^[a-z]+-[a-z]+-\d{2}$')
        with self.assertRaises(ValueError):
            mail_cli.validate_local_part('a..b')
        with self.assertRaises(ValueError):
            mail_cli.validate_local_part('user@other.com')

    def test_gateway_dual_port_serve_config(self):
        cfg = {'dns_suffix': 'tail3a78b9.ts.net', 'hostnames': {'mail': 'mail'}}
        cm = mail_cli.manage.gateway(cfg, 'mail')
        serve = json.loads(cm['data']['serve.json'])
        self.assertEqual(serve['Web']['${TS_CERT_DOMAIN}:443']['Handlers']['/']['Proxy'], 'http://roundcube:8000')
        self.assertEqual(serve['Web']['${TS_CERT_DOMAIN}:8443']['Handlers']['/']['Proxy'], 'http://stalwart:8080')
        self.assertFalse(serve['AllowFunnel']['${TS_CERT_DOMAIN}:443'])
        self.assertFalse(serve['AllowFunnel']['${TS_CERT_DOMAIN}:8443'])

    def test_extract_bootstrap_admin_from_stalwart_v1_logs_and_mint(self):
        sample_log = (
            "🔑 Stalwart bootstrap mode - temporary administrator account\n\n"
            "   username: admin\n"
            "   password: ExamplePassword123\n"
        )
        self.assertEqual(mail_cli.extract_bootstrap_admin_from_logs(sample_log), ('admin', 'ExamplePassword123'))

        fake_client = MagicMock()
        fake_client.list_objects.side_effect = [
            [],  # x:Domain/get
            [],  # x:Account/get
            [{'id': 'dom-1', 'name': 'klever.lol'}],  # x:Domain/get for alias
            [{'id': 'acc-1', 'name': 'kian', 'domainId': 'dom-1', 'emailAddress': 'kian@klever.lol', 'aliases': {}}],  # x:Account/get for alias
        ]
        fake_client.set_objects.side_effect = [
            {'created': {'dom-1': {'id': 'dom-1'}}},
            {'created': {'acc-1': {'id': 'acc-1'}}},
            {'updated': {'acc-1': None}},
        ]
        cfg = {'dns_suffix': 'tail3a78b9.ts.net', 'hostnames': {'mail': 'mail'}}
        args_new = MagicMock(random=False, local_part='kian', alias_of='', name='Kian', password='pw1')
        args_alias = MagicMock(random=False, local_part='github', alias_of='kian', name='GitHub', password='')
        with patch.object(mail_cli, 'load_stalwart_client', return_value=fake_client):
            mail_cli.cmd_mint(cfg, args_new)
            mail_cli.cmd_mint(cfg, args_alias)

        self.assertEqual(fake_client.set_objects.call_args_list[0].args, ('x:Domain',))
        self.assertEqual(fake_client.set_objects.call_args_list[1].args, ('x:Account',))
        created_acc = fake_client.set_objects.call_args_list[1].kwargs['create']['acc-1']
        self.assertEqual(created_acc['@type'], 'User')
        self.assertEqual(created_acc['domainId'], 'dom-1')
        self.assertEqual(created_acc['credentials'], {'0': {'@type': 'Password', 'secret': 'pw1'}})
        self.assertEqual(created_acc['roles'], {'@type': 'User'})
        updated_alias = fake_client.set_objects.call_args_list[2].kwargs['update']['acc-1']['aliases/0']
        self.assertEqual(updated_alias['name'], 'github')
        self.assertEqual(updated_alias['domainId'], 'dom-1')

    def test_configure_stalwart_internal_creates_listeners_and_is_idempotent(self):
        fake = MagicMock()
        fake.list_objects.return_value = [
            {'id': 'l-smtp', 'name': 'smtp', 'useTls': True, 'implicitTls': False},
            {'id': 'l-sieve', 'name': 'sieve', 'useTls': True, 'implicitTls': False},
        ]
        fake.jmap.side_effect = [
            {'methodResponses': [['x:Imap/get', {'list': [{'id': 'singleton', 'allowPlainTextAuth': False}]}, 'g1']]},
            {'methodResponses': [['x:MtaStageAuth/get', {'list': [{'id': 'singleton', 'saslMechanisms': {'match': {'0': {'if': 'local_port != 25 && is_tls', 'then': '[plain]'}}}}]}, 'g1']]},
            {'methodResponses': [['x:SenderAuth/get', {'list': [{'id': 'singleton', 'dkimVerify': {'else': 'relaxed'}, 'arcVerify': {'else': 'relaxed'}, 'spfEhloVerify': {'else': 'relaxed'}, 'spfFromVerify': {'else': 'relaxed'}, 'dmarcVerify': {'else': 'relaxed'}, 'reverseIpVerify': {'else': 'relaxed'}}]}, 'g1']]},
        ]

        changed = mail_cli.configure_stalwart_internal(fake)
        self.assertTrue(changed)
        set_types = [c.args[0] for c in fake.set_objects.call_args_list]
        self.assertIn('x:NetworkListener', set_types)
        self.assertIn('x:Imap', set_types)
        self.assertIn('x:MtaStageAuth', set_types)
        self.assertIn('x:SenderAuth', set_types)

        auth_call = next(c for c in fake.set_objects.call_args_list if c.args[0] == 'x:MtaStageAuth')
        self.assertEqual(
            auth_call.kwargs['update']['singleton']['saslMechanisms/match/1'],
            {'if': 'local_port == 587', 'then': '[plain, login]'},
        )
        sa_call = next(c for c in fake.set_objects.call_args_list if c.args[0] == 'x:SenderAuth')
        self.assertEqual(
            sa_call.kwargs['update']['singleton'],
            {
                'spfEhloVerify/else': 'disable',
                'spfFromVerify/else': 'disable',
                'dmarcVerify/else': 'disable',
                'reverseIpVerify/else': 'disable',
            },
        )

        # Already-configured Stalwart performs zero mutations.
        fake2 = MagicMock()
        fake2.list_objects.return_value = [
            {'id': 'l1', 'name': 'imap', 'useTls': False, 'implicitTls': False},
            {'id': 'l2', 'name': 'submission', 'useTls': False, 'implicitTls': False},
            {'id': 'l3', 'name': 'smtp', 'useTls': False, 'implicitTls': False},
            {'id': 'l4', 'name': 'sieve', 'useTls': False, 'implicitTls': False},
        ]
        fake2.jmap.side_effect = [
            {'methodResponses': [['x:Imap/get', {'list': [{'id': 'singleton', 'allowPlainTextAuth': True}]}, 'g1']]},
            {'methodResponses': [['x:MtaStageAuth/get', {'list': [{'id': 'singleton', 'saslMechanisms': {'match': {'1': {'if': 'local_port == 587', 'then': '[plain, login]'}}}}]}, 'g1']]},
            {'methodResponses': [['x:SenderAuth/get', {'list': [{'id': 'singleton', 'dkimVerify': {'else': 'relaxed'}, 'arcVerify': {'else': 'relaxed'}, 'spfEhloVerify': {'else': 'disable'}, 'spfFromVerify': {'else': 'disable'}, 'dmarcVerify': {'else': 'disable'}, 'reverseIpVerify': {'else': 'disable'}}]}, 'g1']]},
        ]
        self.assertFalse(mail_cli.configure_stalwart_internal(fake2))
        fake2.set_objects.assert_not_called()

    def test_configure_resend_relay_creates_and_updates_without_mutating_name(self):
        fake = MagicMock()
        fake.list_objects.return_value = [
            {'id': 'r-mx', 'name': 'mx', '@type': 'Mx'},
            {'id': 'r-local', 'name': 'local', '@type': 'Local'},
        ]
        fake.jmap.return_value = {
            'methodResponses': [['x:MtaOutboundStrategy/get', {'list': [{'id': 'singleton', 'route': {'else': "'mx'"}}]}, 'g1']]
        }
        res = mail_cli.configure_resend_relay(fake, 're_example_key_123')
        self.assertEqual(res, {'route_action': 'created', 'strategy_updated': True})
        created = fake.set_objects.call_args_list[0].kwargs['create']['resend-1']
        self.assertEqual(created['@type'], 'Relay')
        self.assertEqual(created['name'], 'resend')
        self.assertEqual(created['host'], 'smtp.resend.com')
        self.assertEqual(created['port'], 465)
        self.assertTrue(created['implicitTls'])
        self.assertFalse(created['allowInvalidCerts'])
        self.assertEqual(
            created['auth'],
            {'@type': 'Basic', 'username': 'resend', 'secret': {'@type': 'Value', 'secret': 're_example_key_123'}},
        )
        self.assertEqual(
            fake.set_objects.call_args_list[1].kwargs['update'],
            {'singleton': {'route/else': "'resend'"}},
        )

        # Updating an existing relay must not send immutable "name" and skips strategy update when already set.
        fake2 = MagicMock()
        fake2.list_objects.return_value = [{'id': 'r-res', 'name': 'resend', '@type': 'Relay'}]
        fake2.jmap.return_value = {
            'methodResponses': [['x:MtaOutboundStrategy/get', {'list': [{'id': 'singleton', 'route': {'else': "'resend'"}}]}, 'g1']]
        }
        res2 = mail_cli.configure_resend_relay(fake2, 're_rotated_key_456')
        self.assertEqual(res2, {'route_action': 'updated', 'strategy_updated': False})
        self.assertEqual(len(fake2.set_objects.call_args_list), 1)
        patch_body = fake2.set_objects.call_args_list[0].kwargs['update']['r-res']
        self.assertNotIn('name', patch_body)
        self.assertEqual(patch_body['auth']['secret']['secret'], 're_rotated_key_456')

        with self.assertRaises(ValueError):
            mail_cli.configure_resend_relay(fake2, 'bad key with spaces')


class MailTerraformTests(unittest.TestCase):
    def test_terraform_files_enforce_pinned_provider_and_security_guards(self):
        tf_dir = ROOT / 'apps/mail/terraform'
        versions = (tf_dir / 'versions.tf').read_text(encoding='utf-8')
        main_tf = (tf_dir / 'main.tf').read_text(encoding='utf-8')
        vars_tf = (tf_dir / 'variables.tf').read_text(encoding='utf-8')
        gitignore = (ROOT / '.gitignore').read_text(encoding='utf-8')

        self.assertIn('version = "= 5.30.0"', versions)
        self.assertTrue((tf_dir / '.terraform.lock.hcl').is_file())
        self.assertIn('decision   = "non_identity"', main_tf)
        self.assertIn('path     = "^/inbound$"', main_tf)
        self.assertIn('service  = "http://mail-inbound-bridge:8081"', main_tf)
        self.assertIn('required  = true', main_tf)
        self.assertIn('service = "http_status:404"', main_tf)
        self.assertIn('cloudflare_email_routing_catch_all', main_tf)
        self.assertIn('cloudflare_workers_script.relay.script_name', main_tf)
        self.assertIn('!(lower(r.name) == lower(var.zone_name) && upper(r.type) == "MX")', vars_tf)
        self.assertIn('*.tfstate', gitignore)
        self.assertIn('*.tfvars.json', gitignore)

        if shutil.which('terraform'):
            fmt = subprocess.run(
                ['terraform', f'-chdir={tf_dir}', 'fmt', '-check', '-diff'],
                capture_output=True,
                text=True,
            )
            self.assertEqual(fmt.returncode, 0, fmt.stdout + fmt.stderr)

    def test_resend_records_to_terraform_splits_long_txt_and_excludes_apex_mx_and_dmarc(self):
        long_dkim = 'p=' + ('A' * 300)
        domain_obj = {
            'id': 'dom-1',
            'name': 'klever.lol',
            'records': [
                {'name': 'send', 'type': 'MX', 'value': 'feedback-smtp.us-east-1.amazonses.com', 'priority': 10},
                {'name': 'send', 'type': 'TXT', 'value': 'v=spf1 include:amazonses.com ~all'},
                {'name': 'resend._domainkey', 'type': 'TXT', 'value': long_dkim},
                {'name': '_dmarc', 'type': 'TXT', 'value': 'v=DMARC1; p=none'},
                {'name': '@', 'type': 'MX', 'value': 'inbound-smtp.us-east-1.amazonaws.com', 'priority': 10},
            ],
        }
        tf_records = mail_resend.resend_records_to_terraform(domain_obj)
        keys = [r['key'] for r in tf_records]
        self.assertEqual(keys, ['mx-send.klever.lol', 'txt-send.klever.lol', 'txt-resend._domainkey.klever.lol'])
        spf = tf_records[1]
        self.assertEqual(spf['content'], '"v=spf1 include:amazonses.com ~all"')
        dkim = tf_records[2]
        self.assertIn('" "', dkim['content'])
        for part in dkim['content'].split(' '):
            self.assertTrue(part.startswith('"') and part.endswith('"'))
            self.assertLessEqual(len(part) - 2, 255)
        self.assertEqual(''.join(p[1:-1] for p in dkim['content'].split(' ')), long_dkim)

    def test_build_terraform_vars_and_extract_outputs(self):
        tfvars = mail_cli.build_terraform_vars({'inbound_webhook_secret': 'x' * 64}, [{'key': 'k', 'name': 'send.klever.lol', 'type': 'MX', 'content': 'mx.example', 'priority': 10}])
        self.assertEqual(tfvars['zone_name'], 'klever.lol')
        self.assertEqual(tfvars['inbound_subdomain'], 'mail-inbound')
        self.assertEqual(tfvars['inbound_webhook_secret'], 'x' * 64)
        self.assertNotIn('cloudflare_api_token', tfvars)

        raw = {
            k: {'value': f'val-{k}'}
            for k in (
                'account_id', 'zone_id', 'application_id', 'policy_id', 'issuer',
                'audience', 'tunnel_id', 'worker_name', 'inbound_url',
                'service_token_id', 'service_token_client_id', 'service_token_client_secret',
                'tunnel_token',
            )
        }
        state, tunnel_token = mail_cli.extract_terraform_outputs(raw)
        self.assertEqual(tunnel_token, 'val-tunnel_token')
        self.assertEqual(state['service_token_client_id'], 'val-service_token_client_id')
        self.assertNotIn('tunnel_token', state)

        del raw['tunnel_token']
        with self.assertRaises(RuntimeError):
            mail_cli.extract_terraform_outputs(raw)


if __name__ == '__main__':
    unittest.main()
