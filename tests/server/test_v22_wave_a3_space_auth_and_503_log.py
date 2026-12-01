"""AUTH-V22-A-PR6-DRAFT-ONLY: Multi-KB space visibility & redacted 503 logging."""
from __future__ import annotations

import importlib.util
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from knowledge_sdk import Actor, LocalKnowledgeClient
from knowledge_sdk.contracts.identity import IdentityPrincipal
from knowledge_sdk.storage.migration_v6 import upgrade_v6
from knowledge_sdk.storage.migration_v7 import schema_version, upgrade_v7
from knowledge_sdk.storage.schema_v7 import SchemaV7
from knowledge_sdk.storage.sqlite_store import SQLiteStore

HTTP = (
    importlib.util.find_spec('fastapi') is not None
    and importlib.util.find_spec('uvicorn') is not None
)
SECRET = 'WAVE22-A3-TEST-ONLY-PSEUDO-SECRET-DO-NOT-USE'
ISSUER = 'https://gateway.example.invalid'


def _actor_context(user_id, tenant_id='syn_org_a', agent=None, org_roles=None, request_id='wave22-a3-test'):
    ctx = dict(
        request_id=request_id,
        tenant_id=tenant_id,
        actor=dict(
            issuer=ISSUER, subject_id=user_id, actor_type='human',
            roles=[], department_ids=[], ancestor_department_ids=[],
            org_roles=list(org_roles or []),
            clearance_level='internal', clearance_tags=[], policy_generation=1,
            session_id='wave22-a3-session',
        ),
        purpose='read',
    )
    if agent is not None:
        ctx['agent'] = dict(agent_id=agent, profile_generation=1, task_id='')
    return ctx


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class WaveA3SpaceAuthAnd503LogCases(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(__import__('tempfile').TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'wave22-a3.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        admin = Actor('syn_admin', 'syn_org_a', org_roles=('admin',), clearance_level='internal', policy_generation='1')
        for user, roles in (('syn_admin', ('admin',)), ('syn_alice', ()), ('syn_bob', ())):
            self.store.upsert_principal(IdentityPrincipal('syn_org_a', user, org_roles=roles, clearance_level='internal'))
        self.client.register_agent_profile(admin, 'syn_beta_agent', max_clearance_level='internal')
        self.client.register_agent_profile(admin, 'syn_other_agent', max_clearance_level='internal')
        self.client.create_kb(admin, 'primary', 'private', kb_id='primary', space_type='personal', owner_user_id='syn_admin')
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)

        self.engine = SchemaV7(self.store)
        self.engine.seed_standard()
        self.engine.create_space('syn_org_a', 'syn_multi_kb_space', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_multi_kb_space', 'syn_alice')
        self.engine.create_kb('syn_org_a', 'syn_kb_alpha', 'syn_multi_kb_space')
        self.engine.create_kb('syn_org_a', 'syn_kb_beta', 'syn_multi_kb_space')

        self.engine.upsert_agent(
            'syn_org_a', 'syn_beta_agent',
            allowed_space_ids=['syn_multi_kb_space'],
            allowed_kb_ids=['syn_kb_beta'],
            allowed_space_types=['team'],
            deny_personal_spaces=True,
        )
        self.engine.upsert_agent(
            'syn_org_a', 'syn_other_agent',
            allowed_space_ids=['syn_multi_kb_space'],
            allowed_kb_ids=['syn_kb_unrelated'],
            allowed_space_types=['team'],
            deny_personal_spaces=True,
        )
        self.app = create_app(
            self.client, auth_secret=SECRET, enable_ui=False,
            enable_v2=True, v2_issuer=ISSUER, enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))

    def wire(self, method, path, payload=None, *, ctx=None, expected=200):
        from knowledge_sdk.server.v2_auth import signed_v2_headers

        ctx = _actor_context('syn_alice') if ctx is None else ctx
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode() if payload is not None else b''
        signed = signed_v2_headers(ctx, SECRET, method, path, raw)
        signed.update({'Content-Type': 'application/json'})
        data = raw if method in ('POST', 'PUT', 'PATCH') else None
        request = Request(self.base + path, data=data, method=method, headers=signed)
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            status = response.status
            body = response.read()
        parsed = json.loads(body) if body else None
        self.assertEqual(status, expected, (path, status, parsed))
        return parsed

    def test_multi_kb_space_allows_when_any_kb_is_authorized_and_keeps_single_kb_layer4_ceiling(self):
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        space = self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=beta_ctx)
        self.assertEqual(space['kb_id'], 'syn_multi_kb_space')

        members = self.wire('GET', '/v2/spaces/syn_multi_kb_space/members', ctx=beta_ctx)
        self.assertEqual(members['space_id'], 'syn_multi_kb_space')

        kbs = self.wire('GET', '/v2/spaces/syn_multi_kb_space/kbs', ctx=beta_ctx)
        self.assertEqual(kbs['space_id'], 'syn_multi_kb_space')

        alpha_decision = self.engine.authorize(
            'syn_org_a', 'syn_alice', 'syn_kb_alpha',
            action='read', agent_id='syn_beta_agent', require_synthetic=False,
        )
        self.assertFalse(alpha_decision.allowed)
        beta_decision = self.engine.authorize(
            'syn_org_a', 'syn_alice', 'syn_kb_beta',
            action='read', agent_id='syn_beta_agent', require_synthetic=False,
        )
        self.assertTrue(beta_decision.allowed)

        other_ctx = _actor_context('syn_alice', agent='syn_other_agent')
        self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=other_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/members', ctx=other_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/kbs', ctx=other_ctx, expected=403)

    def test_multi_kb_space_preserves_explicit_space_deny(self):
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        self.engine.add_deny('syn_org_a', 'user', 'syn_alice', 'space', 'syn_multi_kb_space', 'read')
        self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=beta_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/members', ctx=beta_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_multi_kb_space/kbs', ctx=beta_ctx, expected=403)

    def test_multi_kb_space_preserves_frozen_and_archived_gates(self):
        beta_ctx = _actor_context('syn_alice', agent='syn_beta_agent')
        human_ctx = _actor_context('syn_alice')
        for status in ('frozen', 'archived'):
            self.engine.sql(
                'UPDATE ks_v7_space SET status=? WHERE tenant_id=? AND space_id=?',
                (status, 'syn_org_a', 'syn_multi_kb_space'),
            )
            self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=beta_ctx, expected=403)
            self.wire('GET', '/v2/spaces/syn_multi_kb_space', ctx=human_ctx, expected=403)

    def test_multi_kb_personal_space_preserves_owner_boundary(self):
        self.engine.create_space('syn_org_a', 'syn_personal_multi', 'personal', 'syn_bob')
        self.engine.grant_all('syn_org_a', 'syn_personal_multi', 'syn_bob')
        self.engine.create_kb('syn_org_a', 'syn_pkb_1', 'syn_personal_multi')
        self.engine.create_kb('syn_org_a', 'syn_pkb_2', 'syn_personal_multi')
        self.engine.grant_all('syn_org_a', 'syn_personal_multi', 'syn_admin')
        admin_ctx = _actor_context('syn_admin', org_roles=['admin'])
        self.wire('GET', '/v2/spaces/syn_personal_multi', ctx=admin_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_personal_multi/members', ctx=admin_ctx, expected=403)
        self.wire('GET', '/v2/spaces/syn_personal_multi/kbs', ctx=admin_ctx, expected=403)

        bob_ctx = _actor_context('syn_bob')
        self.assertEqual(self.wire('GET', '/v2/spaces/syn_personal_multi', ctx=bob_ctx)['kb_id'], 'syn_personal_multi')

    def test_503_logs_redacted_exception_without_changing_json_body(self):
        req_id = 'wave22-a3-503-redact'
        ctx = _actor_context('syn_alice', request_id=req_id)
        secret_msg = 'postgresql://pilot_user:TOP_SECRET_PASS_999@db.internal:5432/pilot password=RAW_PW_888'
        with mock.patch.object(self.store, 'list_kbs', side_effect=RuntimeError(secret_msg)):
            with self.assertLogs('knowledge_sdk.server.v2', level='ERROR') as captured:
                res = self.wire('GET', '/v2/spaces', ctx=ctx, expected=503)

        self.assertEqual(
            res,
            {
                'error': {
                    'code': 'BACKEND_UNAVAILABLE',
                    'message': 'Request unavailable',
                    'retryable': True,
                    'request_id': req_id,
                    'details': {},
                }
            },
        )
        joined = '\n'.join(captured.output)
        self.assertIn(req_id, joined)
        self.assertIn('/v2/spaces', joined)
        self.assertIn('[redacted]', joined)
        self.assertNotIn('TOP_SECRET_PASS_999', joined)
        self.assertNotIn('RAW_PW_888', joined)
