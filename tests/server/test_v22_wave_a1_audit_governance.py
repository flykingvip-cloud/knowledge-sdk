"""AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH / Wave-V22-A1: ENH-V21-AUDIT-01 and read-only governance APIs."""
from __future__ import annotations

import importlib.util
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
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
SECRET = 'WAVE22-TEST-ONLY-PSEUDO-SECRET-DO-NOT-USE-REAL'
ISSUER = 'https://gateway.example.invalid'
V21_HEADERS = {
    'X-V21-Tenant-Id': 'syn_org_a',
    'X-V21-User-Id': 'syn_alice',
    'X-V21-Agent-Id': 'syn_agent',
    'X-V21-Trace-Id': 'syn_trace_v22',
    'X-V21-Run-Id': 'syn_run_v22',
    'X-V21-Plan-Id': 'syn_plan_v22',
    'X-V21-Policy-Generation': '1',
}
SEVEN_KEYS = {
    'tenant_id': 'syn_org_a', 'user_id': 'syn_alice', 'agent_id': 'syn_agent',
    'trace_id': 'syn_trace_v22', 'run_id': 'syn_run_v22', 'plan_id': 'syn_plan_v22',
    'policy_generation': '1',
}


def _actor_context(user_id, tenant_id='syn_org_a', agent=None, org_roles=None):
    ctx = dict(
        request_id='wave22-test',
        tenant_id=tenant_id,
        actor=dict(
            issuer=ISSUER, subject_id=user_id, actor_type='human',
            roles=[], department_ids=[], ancestor_department_ids=[],
            org_roles=list(org_roles or []),
            clearance_level='internal', clearance_tags=[], policy_generation=1,
            session_id='wave22-session',
        ),
        purpose='read',
    )
    if agent is not None:
        ctx['agent'] = dict(agent_id=agent, profile_generation=1, task_id='')
    return ctx


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class IndependentPersistCases(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.v2 import persist_v21_trace, redact_v21_trace_payload
        self.persist_v21_trace = persist_v21_trace
        self.redact_v21_trace_payload = redact_v21_trace_payload
        self.temp = __import__('tempfile').TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SQLiteStore(Path(self.temp.name) / 'wave22-audit.sqlite')
        self.addCleanup(self.store.close)
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)
        self.actor = Actor('syn_alice', 'syn_org_a', clearance_level='internal', policy_generation='1')

    def _headers(self):
        # extract_v21_keys looks up lowercase names; Starlette headers are
        # case-insensitive, but a bare dict is not.
        return {key.lower(): value for key, value in V21_HEADERS.items()}

    def _rows(self):
        return self.store._execute(
            "SELECT kind, detail FROM ks_v7_security_event WHERE kind='v21_trace' ORDER BY seq"
        )

    def test_independent_deny_survives_business_rollback(self):
        try:
            with self.store.runtime_transaction():
                self.store._execute(
                    "INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(?,?,?,?)",
                    ('syn_org_a', 1, 'dummy_rollback', 'should-not-commit'),
                )
                raise RuntimeError('force business rollback')
        except RuntimeError:
            self.persist_v21_trace(
                self.store, self.actor, self._headers(),
                '/v2/spaces/{kb_id}', 'GET', 'wave22-deny',
                decision='deny', http_status=403, reason_code='PERMISSION_DENIED',
                detail='PERMISSION_DENIED', independent=True,
            )
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        payload = json.loads(rows[0][1])
        self.assertEqual(payload['decision'], 'deny')
        self.assertEqual(payload['http_status'], 403)
        self.assertEqual(payload['reason_code'], 'PERMISSION_DENIED')
        self.assertEqual(payload['detail'], 'PERMISSION_DENIED')
        for key, value in SEVEN_KEYS.items():
            self.assertEqual(payload[key], value)
        leftover = self.store._execute(
            "SELECT kind FROM ks_v7_security_event WHERE kind='dummy_rollback'"
        )
        self.assertEqual(leftover, [])

    def test_allow_persist_commits_with_business_transaction(self):
        with self.store.runtime_transaction():
            self.persist_v21_trace(
                self.store, self.actor, self._headers(),
                '/v2/favorites', 'GET', 'wave22-allow',
                decision='allow', http_status=200,
            )
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        payload = json.loads(rows[0][1])
        self.assertEqual(payload['decision'], 'allow')
        self.assertEqual(payload['http_status'], 200)
        self.assertNotIn('password', json.dumps(payload).lower())
        self.assertNotIn('dsn=', json.dumps(payload).lower())

    def test_in_transaction_allow_is_rolled_back_without_independent(self):
        try:
            with self.store.runtime_transaction():
                self.persist_v21_trace(
                    self.store, self.actor, self._headers(),
                    '/v2/favorites', 'GET', 'wave22-swallowed',
                    decision='allow', http_status=200,
                )
                raise RuntimeError('force business rollback')
        except RuntimeError:
            pass
        self.assertEqual(self._rows(), [])

    def test_redact_drops_connection_material_and_unknown_keys(self):
        payload = self.redact_v21_trace_payload(dict(
            SEVEN_KEYS,
            path='/v2/spaces', method='GET', request_id='r1',
            decision='deny', http_status=403, reason_code='PERMISSION_DENIED',
            detail='postgres://user:secret@localhost:5432/db password=hunter2',
            dsn='postgresql://user:secret@localhost/db',
            password='hunter2',
        ))
        self.assertEqual(payload['detail'], '[redacted]')
        self.assertNotIn('dsn', payload)
        self.assertNotIn('password', payload)
        blob = json.dumps(payload)
        self.assertNotIn('hunter2', blob)
        self.assertNotIn('postgres://', blob)


@unittest.skipUnless(HTTP, 'HTTP extras unavailable')
class V22AuditGovernanceHttpCases(unittest.TestCase):
    def setUp(self):
        from knowledge_sdk.server.app import create_app
        from tests.foundation.helpers import live
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(__import__('tempfile').TemporaryDirectory())
        self.store = SQLiteStore(Path(temp) / 'wave22.sqlite')
        self.stack.callback(self.store.close)
        self.client = LocalKnowledgeClient(self.store)
        admin = Actor('syn_admin', 'syn_org_a', org_roles=('admin',), clearance_level='internal', policy_generation='1')
        for org in ('syn_org_a', 'syn_org_b'):
            for user, roles in (('syn_admin', ('admin',)), ('syn_alice', ()), ('syn_employee', ()), ('syn_bob', ())):
                self.store.upsert_principal(IdentityPrincipal(org, user, org_roles=roles, clearance_level='internal'))
        self.client.register_agent_profile(admin, 'syn_agent', allowed_kb_ids=('primary',), max_clearance_level='internal')
        self.client.register_agent_profile(admin, 'syn_ceiling_agent', max_clearance_level='internal')
        self.client.create_kb(admin, 'primary', 'private', kb_id='primary', space_type='personal', owner_user_id='syn_admin')
        upgrade_v6(self.store, owned_nonproduction=True)
        upgrade_v7(self.store, owned_nonproduction=True)
        self.assertEqual(schema_version(self.store), 7)
        self.engine = SchemaV7(self.store)
        self.engine.seed_standard()
        self.engine.create_space('syn_org_a', 'syn_unique_a', 'team', 'syn_alice')
        self.engine.grant_all('syn_org_a', 'syn_unique_a', 'syn_alice')
        self.engine.create_kb('syn_org_a', 'syn_unique_a_kb', 'syn_unique_a')
        self.engine.upsert_agent(
            'syn_org_a', 'syn_ceiling_agent',
            allowed_space_ids=[], allowed_kb_ids=[],
            allowed_space_types=['personal', 'team'],
            deny_personal_spaces=False,
        )
        self.app = create_app(
            self.client, auth_secret=SECRET, enable_ui=False,
            enable_v2=True, v2_issuer=ISSUER, enable_mcp=False,
        )
        self.base = self.stack.enter_context(live(self.app))
        self.admin = admin

    def wire(self, method, path, payload=None, *, ctx=None, headers=None, expected=200, force_body=False, signed=True):
        from knowledge_sdk.server.v2_auth import signed_v2_headers
        ctx = _actor_context('syn_alice') if ctx is None else ctx
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode() if payload is not None else b''
        if signed:
            signed_headers = signed_v2_headers(ctx, SECRET, method, path, raw)
        else:
            signed_headers = {}
        signed_headers.update({'Content-Type': 'application/json'})
        signed_headers.update(headers or {})
        data = raw if method in ('POST', 'PUT', 'PATCH') or force_body else None
        request = Request(self.base + path, data=data, method=method, headers=signed_headers)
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

    def _events(self):
        return self.store._execute(
            "SELECT kind, detail FROM ks_v7_security_event WHERE kind='v21_trace' ORDER BY seq"
        )

    def test_http_200_and_403_both_persist_complete_seven_key_trace(self):
        before = len(self._events())
        self.wire('GET', '/v2/spaces', headers=V21_HEADERS)
        denied = self.wire(
            'GET', '/v2/spaces/syn_private/members',
            headers=V21_HEADERS, expected=403,
        )
        self.assertEqual(denied['error']['code'], 'PERMISSION_DENIED')
        rows = self._events()
        self.assertEqual(len(rows) - before, 2)
        details = [json.loads(detail) for kind, detail in rows[before:]]
        by_path = {item['path']: item for item in details}
        allow = by_path['/v2/spaces']
        deny = by_path['/v2/spaces/{space_id}/members']
        self.assertEqual(allow['decision'], 'allow')
        self.assertEqual(allow['http_status'], 200)
        self.assertEqual(deny['decision'], 'deny')
        self.assertEqual(deny['http_status'], 403)
        self.assertEqual(deny['reason_code'], 'PERMISSION_DENIED')
        self.assertEqual(deny['detail'], 'PERMISSION_DENIED')
        for item in details:
            for key, value in SEVEN_KEYS.items():
                self.assertEqual(item[key], value)
            blob = json.dumps(item).lower()
            self.assertNotIn('password=', blob)
            self.assertNotIn('dsn=', blob)
            self.assertNotIn(SECRET.lower(), blob)

    def test_dual_written_restricted_agent_403_is_persisted(self):
        owner = _actor_context('syn_admin', org_roles=['admin'])
        space_id = 'syn_dual_denied_wave22'
        payload = dict(
            kb_id=space_id, tenant_id='syn_org_a', name='wave22 denied slot',
            description='dual-written space outside agent profile', space_type='personal',
            visibility='private', governance_tier='l1_agile', owner_user_id='syn_admin',
            owner_department_id='', tags=['wave22'], status='active',
            metadata={'origin': 'test'}, created_at='2026-11-30T00:00:00Z',
            updated_at='2026-11-30T00:00:00Z',
        )
        created = self.wire('POST', '/v2/spaces', payload, ctx=owner, headers=V21_HEADERS)
        self.assertEqual(created['kb_id'], space_id)
        restricted = _actor_context('syn_admin', org_roles=['admin'], agent='syn_ceiling_agent')
        headers = dict(V21_HEADERS)
        headers['X-V21-Agent-Id'] = 'syn_ceiling_agent'
        headers['X-V21-User-Id'] = 'syn_admin'
        headers['X-V21-Trace-Id'] = 'syn_trace_ceiling'
        denied = self.wire('GET', '/v2/spaces/' + space_id, ctx=restricted, headers=headers, expected=403)
        self.assertEqual(denied['error']['code'], 'PERMISSION_DENIED')
        details = [json.loads(detail) for kind, detail in self._events()]
        deny_rows = [
            item for item in details
            if item.get('decision') == 'deny' and item.get('trace_id') == 'syn_trace_ceiling'
        ]
        self.assertEqual(len(deny_rows), 1)
        self.assertEqual(deny_rows[0]['http_status'], 403)
        self.assertEqual(deny_rows[0]['path'], '/v2/spaces/{kb_id}')

    def test_audit_events_requires_hmac_and_isolates_tenants(self):
        self.wire('GET', '/v2/spaces', headers=V21_HEADERS)
        self.wire('GET', '/v2/spaces/syn_private/members', headers=V21_HEADERS, expected=403)
        self.wire('GET', '/v2/audit/events', signed=False, expected=401)
        listed = self.wire('GET', '/v2/audit/events?limit=50&offset=0')
        self.assertGreaterEqual(listed['count'], 2)
        self.assertEqual(listed['limit'], 50)
        self.assertEqual(listed['offset'], 0)
        self.assertEqual(len(listed['items']), listed['count'])
        decisions = {item['decision'] for item in listed['items']}
        self.assertEqual(decisions, {'allow', 'deny'})
        denied = self.wire('GET', '/v2/audit/events?decision=deny')
        self.assertTrue(denied['items'])
        self.assertTrue(all(item['decision'] == 'deny' for item in denied['items']))
        traced = self.wire('GET', '/v2/audit/events?trace_id=syn_trace_v22')
        self.assertTrue(traced['items'])
        self.assertTrue(all(item['trace_id'] == 'syn_trace_v22' for item in traced['items']))
        by_user = self.wire('GET', '/v2/audit/events?user_id=syn_alice&agent_id=syn_agent')
        self.assertTrue(by_user['items'])
        # Tenant B must not see tenant A events, even with the same 7-key headers.
        other = self.wire('GET', '/v2/audit/events', ctx=_actor_context('syn_alice', 'syn_org_b'))
        self.assertEqual(other['count'], 0)
        self.assertEqual(other['items'], [])
        self.wire('GET', '/v2/audit/events?decision=maybe', expected=400)
        self.wire('GET', '/v2/audit/events?foo=1', expected=400)
        self.wire('GET', '/v2/audit/events', payload={'extra': 1}, force_body=True, expected=400)

    def test_list_space_kbs_authorizes_before_listing(self):
        # Missing / cross-tenant / unauthorized must be 403, not 404, before any listing.
        missing = self.wire('GET', '/v2/spaces/syn_missing_space/kbs', expected=403)
        self.assertEqual(missing['error']['code'], 'PERMISSION_DENIED')
        cross = self.wire(
            'GET', '/v2/spaces/syn_unique_a/kbs',
            ctx=_actor_context('syn_alice', 'syn_org_b'), expected=403,
        )
        self.assertEqual(cross['error']['code'], 'PERMISSION_DENIED')
        personal = self.wire('GET', '/v2/spaces/syn_private/kbs', expected=403)
        self.assertEqual(personal['error']['code'], 'PERMISSION_DENIED')
        bob = self.wire('GET', '/v2/spaces/syn_group_a/kbs', ctx=_actor_context('syn_bob'), expected=403)
        self.assertEqual(bob['error']['code'], 'PERMISSION_DENIED')

    def test_list_space_kbs_happy_path_returns_bound_kbs(self):
        listed = self.wire('GET', '/v2/spaces/syn_group_a/kbs')
        self.assertEqual(listed['space_id'], 'syn_group_a')
        ids = {item['kb_id'] for item in listed['items']}
        self.assertIn('syn_group_a_kb', ids)
        self.engine.detach_kb('syn_org_a', 'syn_group_a_kb')
        empty = self.wire('GET', '/v2/spaces/syn_group_a/kbs')
        self.assertEqual(empty['items'], [])
        self.wire('POST', '/v2/spaces/syn_group_a/kbs:bind', {'kb_id': 'syn_group_a_kb'})
        rebound = self.wire('GET', '/v2/spaces/syn_group_a/kbs')
        by_id = {item['kb_id']: item for item in rebound['items']}
        self.assertEqual(by_id['syn_group_a_kb']['home_space_id'], 'syn_group_a')
        self.assertFalse(by_id['syn_group_a_kb']['archived'])
        self.wire('GET', '/v2/spaces/syn_group_a/kbs?foo=1', expected=400)

    def test_new_routes_are_mounted_and_v3_is_not(self):
        paths = {getattr(route, 'path', '') for route in self.app.routes}
        self.assertIn('/v2/audit/events', paths)
        self.assertIn('/v2/spaces/{space_id}/kbs', paths)
        self.assertIn('/v2/spaces/{space_id}/kbs:bind', paths)
        self.assertFalse(any(path.startswith('/v3/') for path in paths))


if __name__ == '__main__':
    unittest.main()
