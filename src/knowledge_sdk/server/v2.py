"""Owner-authorized, isolated nonproduction JSON v2 minimum runtime.

The original eight Wave-2 routes remain, plus official /v2/favorites routes
authorized by AUTH-V21-10A / DEFECT-P1-A02, the Wave-V21-11/12 space bridge,
and Wave-V22-A1 read-only audit/space-kb governance routes (AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH).
Explicit schema upgrade and trusted issuer configuration are required; no startup
migration, jobs endpoint, scheduler or production cutover. /v3 is never mounted here.
"""
from __future__ import annotations
from dataclasses import asdict
import hashlib
import logging
from fastapi import Request
from fastapi.responses import JSONResponse
from ..contracts.models import KnowledgeScope,KnowledgeRef
from ..contracts.uri import parse_uri_v2,build_uri
from ..contracts.v2_json import loads,validate
from ..contracts.policy import PolicyAction
from ..exceptions import ValidationError,PermissionDeniedError,NotFoundError,ConflictError,TamperedExcerptError
from ..storage.migration_v6 import require_v6,version_id
from ..storage.persistent_contracts import PersistentIdempotencyStore
from ..storage import v2_metadata
from .v2_auth import authenticate,current_identity,WireError

logger=logging.getLogger(__name__)

ROUTES=(('POST','/v2/spaces'),('GET','/v2/spaces'),('GET','/v2/spaces/{kb_id}'),
        ('POST','/v2/spaces/{space_id}:freeze'),('POST','/v2/spaces/{space_id}:unfreeze'),
        ('GET','/v2/spaces/{space_id}/members'),('GET','/v2/spaces/{space_id}/kbs'),('POST','/v2/spaces/{space_id}/kbs:bind'),
        ('POST','/v2/assets'),('GET','/v2/assets/{doc_id}'),('POST','/v2/assets/{doc_id}:rollback'),
        ('POST','/v2/retrieval:search'),('POST','/v2/citations:verify'),
        ('GET','/v2/audit/events'),
        ('PUT','/v2/favorites/{asset_id}'),('DELETE','/v2/favorites/{asset_id}'),('GET','/v2/favorites'))

_PHARMA_RD_STAGES=frozenset({'target_discovery','preclinical','cmc','clinical','ind_nda','qa_gxp'})
_PHARMA_CONFIDENTIALITY_TIERS=frozenset({'internal','confidential','restricted_gxp'})
_FREEZE_ADMIN_ROLES=frozenset({'admin','org_admin','enterprise_admin','tenant_admin','platform_admin','compliance_officer','compliance','qa_compliance','owner'})


def _validate_pharma_space_metadata(payload):
    """Sync-V23-1: validate metadata.pharma when metadata.industry_module == 'pharma_rd'."""
    import re
    meta=payload.get('metadata')
    if not isinstance(meta,dict) or meta.get('industry_module')!='pharma_rd':
        return
    pharma=meta.get('pharma')
    if type(pharma) is not dict:
        raise ValidationError('metadata.pharma object is required for pharma_rd')
    pipeline_code=pharma.get('pipeline_code')
    if type(pipeline_code) is not str or not re.fullmatch(r'[A-Z0-9][A-Z0-9_-]{1,63}',pipeline_code):
        raise ValidationError('invalid metadata.pharma.pipeline_code')
    indication=pharma.get('indication')
    if type(indication) is not str or not 1<=len(indication.strip())<=120:
        raise ValidationError('invalid metadata.pharma.indication')
    rd_stage=pharma.get('rd_stage')
    if type(rd_stage) is not str or rd_stage not in _PHARMA_RD_STAGES:
        raise ValidationError('invalid metadata.pharma.rd_stage')
    tier=pharma.get('confidentiality_tier')
    if type(tier) is not str or tier not in _PHARMA_CONFIDENTIALITY_TIERS:
        raise ValidationError('invalid metadata.pharma.confidentiality_tier')
    if 'compliance_freeze' in pharma:
        if pharma['compliance_freeze'] is not False:
            raise ValidationError('compliance_freeze must be false on space creation')
    else:
        pharma['compliance_freeze']=False


def _is_space_compliance_frozen(store,org_id,kb_id):
    try:
        cur=v2_metadata.current(store,org_id,kb_id)
    except NotFoundError:
        return False
    meta=cur.get('metadata') if isinstance(cur,dict) else None
    if not isinstance(meta,dict):
        return False
    pharma=meta.get('pharma')
    if isinstance(pharma,dict) and pharma.get('compliance_freeze') is True:
        return True
    return meta.get('compliance_freeze') is True


def _append_compliance_audit(store,actor,ctx,request_id,*,action,space_id,decision_effect,reason_code,reason='',doc_id=''):
    import uuid
    from datetime import datetime,timezone
    from ..contracts.audit import AuditEvent
    from ..contracts.policy import Purpose
    now_iso=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    agent_id=getattr(ctx.get('agent'),'agent_id','') if isinstance(ctx,dict) else ''
    event=AuditEvent(
        event_id=f'evt-{uuid.uuid4().hex[:16]}',
        org_id=actor.org_id,
        seq_no=0,
        prev_hash='0'*64,
        event_hash='0'*64,
        occurred_at=now_iso,
        actor_id=actor.user_id,
        agent_id=agent_id or '',
        action=action,
        purpose=Purpose.READ,
        resource_uri=f'kb://{actor.org_id}/{space_id}',
        doc_id=doc_id or '',
        decision_effect=decision_effect,
        reason_code=reason_code,
        policy_generation=str(getattr(actor,'policy_generation',0) or 0),
        request_id=request_id or '',
        details={'excerpt_hash':hashlib.sha256((reason or '').encode('utf-8')).hexdigest(),'count':len(reason or '')},
    )
    store.append_audit_event(event)
    return now_iso

# Official seven-key X-V21-* tracing headers (AIExecutionTraceContext.headers()).
V21_HEADER_TO_KEY=(
    ('x-v21-tenant-id','tenant_id'),
    ('x-v21-user-id','user_id'),
    ('x-v21-agent-id','agent_id'),
    ('x-v21-trace-id','trace_id'),
    ('x-v21-run-id','run_id'),
    ('x-v21-plan-id','plan_id'),
    ('x-v21-policy-generation','policy_generation'),
)


def extract_v21_keys(headers):
    keys={}
    for header,key in V21_HEADER_TO_KEY:
        value=headers.get(header)
        if value is None or value=='':
            continue
        keys[key]=value
    return keys


V21_TRACE_DETAIL_KEYS=('tenant_id','user_id','agent_id','trace_id','run_id','plan_id','policy_generation','path','method','request_id','decision','http_status','reason_code','detail')
_V21_LEAK_RE=__import__('re').compile(r'(?i)(password\s*=|passwd\s*=|postgres(?:ql)?://[^/\s]*:|dsn\s*=)')


def v21_trace_enabled(path):
    return (path.startswith('/v2/spaces') or path.startswith('/v2/favorites')
            or path.startswith('/v2/assets') or path in ('/v2/retrieval:search','/v2/citations:verify'))


def redact_v21_trace_payload(payload):
    """Keep official 7 keys plus audit fields; never store DSN/password material."""
    redacted={}
    for key in V21_TRACE_DETAIL_KEYS:
        if key not in payload:
            continue
        value=payload[key]
        if key=='http_status':
            if value in (200,403,409) and type(value) is int:
                redacted[key]=value
            continue
        if type(value) is not str:
            continue
        if key=='detail' and _V21_LEAK_RE.search(value):
            redacted[key]='[redacted]'
        else:
            redacted[key]=value[:200] if key=='detail' else value
    return redacted


def _insert_v21_trace_row(store,tenant,at,detail):
    if hasattr(store,'_pg'):
        previous=getattr(store,'_tenant',None)
        if previous!=tenant:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(tenant,))
        store._execute('INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(%s,%s,%s,%s)',
                       (tenant,at,'v21_trace',detail))
        if previous!=tenant:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(previous or '',))
    else:
        store._execute('INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(?,?,?,?)',
                       (tenant,at,'v21_trace',detail))


def _insert_v21_trace_independent(store,tenant,at,detail):
    """Commit one v21_trace row on a connection that is not the business transaction."""
    if hasattr(store,'_pg'):
        params=None
        try:
            info=getattr(store.db,'info',None)
            getter=getattr(info,'get_parameters',None) if info is not None else None
            if getter is not None:
                params=dict(getter())
        except Exception:
            params=None
        if not params:
            _insert_v21_trace_row(store,tenant,at,detail)
            return
        conn=None
        try:
            conn=store._pg.connect(**params,autocommit=True,connect_timeout=10)
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.current_org_id',%s,true)",(tenant,))
                    cur.execute('INSERT INTO ks_v7_security_event(tenant_id, at, kind, detail) VALUES(%s,%s,%s,%s)',
                                (tenant,at,'v21_trace',detail))
        finally:
            if conn is not None:
                conn.close()
        return
    # SQLite allows only one IMMEDIATE writer. The official deny path runs
    # after runtime_transaction() has rolled back, so a new autocommit
    # insert on the same store is an independent transaction. A second
    # connection would block on the still-open business write lock.
    _insert_v21_trace_row(store,tenant,at,detail)


def persist_v21_trace(store,actor,headers,path,method,request_id,*,decision=None,http_status=None,reason_code=None,detail=None,independent=False):
    """Persist the official 7 keys into ks_v7_security_event when complete.

    No-ops on schema v6 (table does not exist) or when any of the 7 headers
    is missing. Raw X-V21-* values are never treated as authorization.
    When independent=True, the insert is committed on a separate connection
    or a new transaction so a later business rollback cannot swallow it.
    """
    keys=extract_v21_keys(headers)
    if len(keys)!=7 or actor is None:
        return
    from ..storage.migration_v6 import schema_version
    if schema_version(store)!=7:
        return
    import json,time
    payload=dict(keys,path=path,method=method,request_id=request_id or '')
    if decision is not None:
        payload['decision']=decision
    if http_status is not None:
        payload['http_status']=http_status
    if reason_code is not None:
        payload['reason_code']=reason_code
    if detail is not None:
        payload['detail']=detail if type(detail) is str else '[redacted]'
    encoded=json.dumps(redact_v21_trace_payload(payload),sort_keys=True,separators=(',',':'))
    tenant=actor.org_id
    at=int(time.time())
    if independent:
        _insert_v21_trace_independent(store,tenant,at,encoded)
    else:
        _insert_v21_trace_row(store,tenant,at,encoded)


def _parse_audit_time(value):
    if type(value) is not str or not value or len(value)>64:
        raise ValidationError()
    if value.isdigit() and len(value)<=12:
        return int(value)
    from datetime import datetime
    text=value[:-1]+'+00:00' if value.endswith('Z') else value
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except ValueError:
        raise ValidationError() from None


def parse_audit_event_query(request):
    raw=request.query_params
    names=list(raw.keys())
    if len(names)!=len(set(names)):
        raise ValidationError()
    allowed={'user_id','agent_id','decision','trace_id','since','until','limit','offset','path_prefix','method','http_status'}
    if set(names)-allowed:
        raise ValidationError()
    def token(name,maximum=128):
        if name not in raw:
            return None
        value=raw[name]
        if type(value) is not str or not value or len(value)>maximum or any(ord(c)<32 for c in value):
            raise ValidationError()
        return value
    user_id=token('user_id')
    agent_id=token('agent_id')
    decision=token('decision',16)
    if decision is not None and decision not in ('allow','deny'):
        raise ValidationError()
    trace_id=token('trace_id')
    since=until=None
    if 'since' in raw:
        since=_parse_audit_time(raw['since'])
    if 'until' in raw:
        until=_parse_audit_time(raw['until'])
    if since is not None and until is not None and until<since:
        raise ValidationError()
    limit=50
    if 'limit' in raw:
        if not raw['limit'].isdigit() or len(raw['limit'])>3:
            raise ValidationError()
        limit=int(raw['limit'])
        if limit<1 or limit>200:
            raise ValidationError()
    offset=0
    if 'offset' in raw:
        if not raw['offset'].isdigit() or len(raw['offset'])>7:
            raise ValidationError()
        offset=int(raw['offset'])
    path_prefix=token('path_prefix')
    if path_prefix is not None and (not path_prefix.startswith('/') or len(path_prefix)>128):
        raise ValidationError()
    method=token('method',16)
    if method is not None and method not in ('GET','POST','PUT','DELETE'):
        raise ValidationError()
    http_status=None
    if 'http_status' in raw:
        if raw['http_status'] not in ('200','403'):
            raise ValidationError()
        http_status=int(raw['http_status'])
    return dict(user_id=user_id,agent_id=agent_id,decision=decision,trace_id=trace_id,since=since,until=until,limit=limit,offset=offset,path_prefix=path_prefix,method=method,http_status=http_status)


def list_v21_audit_events(store,tenant_id,filters):
    """Return redacted 7-key v21_trace rows for the current tenant only."""
    from ..storage.migration_v6 import schema_version
    if schema_version(store)!=7:
        return [],0
    sql="SELECT at, detail FROM ks_v7_security_event WHERE tenant_id=? AND kind='v21_trace'"
    args=[tenant_id]
    if filters['since'] is not None:
        sql+=' AND at>=?';args.append(filters['since'])
    if filters['until'] is not None:
        sql+=' AND at<=?';args.append(filters['until'])
    sql+=' ORDER BY seq'
    if hasattr(store,'_pg'):
        previous=getattr(store,'_tenant',None)
        if previous!=tenant_id:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(tenant_id,))
        rows=store._execute(sql.replace('?','%s'),tuple(args))
        if previous!=tenant_id:
            store._execute("SELECT set_config('app.current_org_id',%s,true)",(previous or '',))
    else:
        rows=store._execute(sql,tuple(args))
    import json
    items=[]
    for at,raw in rows:
        try:
            payload=json.loads(raw)
        except (TypeError,ValueError):
            continue
        if type(payload) is not dict:
            continue
        event=redact_v21_trace_payload(payload)
        event['at']=at
        if filters['user_id'] is not None and event.get('user_id')!=filters['user_id']:
            continue
        if filters['agent_id'] is not None and event.get('agent_id')!=filters['agent_id']:
            continue
        if filters['trace_id'] is not None and event.get('trace_id')!=filters['trace_id']:
            continue
        if filters['decision'] is not None:
            decision=event.get('decision')
            if decision is None and event.get('http_status')==200:
                decision='allow'
            if decision!=filters['decision']:
                continue
        if filters.get('path_prefix') is not None and not str(event.get('path') or '').startswith(filters['path_prefix']):
            continue
        if filters.get('method') is not None and event.get('method')!=filters['method']:
            continue
        if filters.get('http_status') is not None and event.get('http_status')!=filters['http_status']:
            continue
        items.append(event)
    total=len(items)
    start=filters['offset']
    return items[start:start+filters['limit']],total



V7_TO_V2_SPACE = {
    'enterprise': ('enterprise_public', 'enterprise'),
    'team': ('department', 'team'),
    'personal': ('personal', 'private'),
}
V2_TO_V7_SPACE = {
    'enterprise_public': 'enterprise',
    'department': 'team',
    'personal': 'personal',
}


def knowledge_base_from_v7_space(tenant_id, space_id, space_type, owner_id, status, name=None):
    """Project a ks_v7_space row onto the frozen KnowledgeBase contract."""
    mapping = V7_TO_V2_SPACE.get(space_type)
    if mapping is None:
        raise ValidationError('VALIDATION_ERROR')
    v2_type, visibility = mapping
    item = dict(
        kb_id=space_id,
        tenant_id=tenant_id,
        name=space_id if name is None else name,
        description='',
        space_type=v2_type,
        visibility=visibility,
        governance_tier='l1_agile',
        owner_user_id=owner_id,
        owner_department_id='',
        tags=[],
        status='active' if status == 'active' else 'archived',
        metadata={'schema_v7_space': True, 'v7_space_type': space_type, 'v7_status': status},
        created_at='',
        updated_at='',
    )
    return validate('KnowledgeBase', item)


def enforce_v7_zero_kb_agent_ceiling(engine, tenant_id, space_id, space_type, agent_id):
    """Layer 4 User ∩ Agent on a v7 space that has no ks_v7_kb row yet."""
    if not agent_id:
        return
    import json
    rows = engine.sql(
        'SELECT allowed_space_ids, deny_personal_spaces, active FROM ks_v7_agent_profile WHERE tenant_id=? AND agent_id=?',
        (tenant_id, agent_id),
    )
    if not rows:
        raise PermissionDeniedError('PERMISSION_DENIED')
    allowed_raw, deny_personal, active = rows[0]
    if not active:
        raise PermissionDeniedError('PERMISSION_DENIED')
    if isinstance(allowed_raw, (list, tuple)):
        allowed = list(allowed_raw)
    else:
        allowed = json.loads(allowed_raw) if allowed_raw else []
    if space_id not in allowed:
        raise PermissionDeniedError('PERMISSION_DENIED')
    if deny_personal and space_type == 'personal':
        raise PermissionDeniedError('PERMISSION_DENIED')


def ensure_v7_tenant_and_principal(engine, tenant_id, user_id):
    """Idempotently backfill ks_v7_tenant / ks_v7_principal for official (including non-syn_) ids."""
    if not engine.sql('SELECT tenant_id FROM ks_v7_tenant WHERE tenant_id=?', (tenant_id,)):
        engine.sql('INSERT INTO ks_v7_tenant(tenant_id, tenant_kind) VALUES(?,?)', (tenant_id, 'enterprise'))
    if not engine.sql('SELECT user_id FROM ks_v7_principal WHERE tenant_id=? AND user_id=?', (tenant_id, user_id)):
        engine.sql(
            'INSERT INTO ks_v7_principal(tenant_id, user_id, issuer, subject_id, status, policy_generation) VALUES(?,?,?,?,?,1)',
            (tenant_id, user_id, 'v2:' + tenant_id, user_id, 'active'),
        )


def mirror_created_v2_space_into_v7(engine, tenant_id, payload, owner_user_id, actor_user_id=None):
    """Mirror spaces.create into ks_v7_space + owner member + eight grants + ks_v7_kb."""
    from ..storage.schema_v7 import OFFICIAL_ACTIONS
    space_id = payload['kb_id']
    v7_type = V2_TO_V7_SPACE.get(payload['space_type'])
    if v7_type is None:
        raise ValidationError('VALIDATION_ERROR')
    v7_status = 'active' if payload.get('status') == 'active' else 'archived'
    ensure_v7_tenant_and_principal(engine, tenant_id, owner_user_id)
    if actor_user_id and actor_user_id != owner_user_id:
        ensure_v7_tenant_and_principal(engine, tenant_id, actor_user_id)
    if not engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?', (tenant_id, space_id)):
        engine.sql(
            'INSERT INTO ks_v7_space(tenant_id, space_id, space_type, owner_id, status, policy_generation) VALUES(?,?,?,?,?,1)',
            (tenant_id, space_id, v7_type, owner_user_id, v7_status),
        )
    if not engine.sql(
        'SELECT user_id FROM ks_v7_space_member WHERE tenant_id=? AND space_id=? AND user_id=?',
        (tenant_id, space_id, owner_user_id),
    ):
        engine.sql(
            'INSERT INTO ks_v7_space_member(tenant_id, space_id, user_id, role) VALUES(?,?,?,?)',
            (tenant_id, space_id, owner_user_id, 'owner'),
        )
    for action in OFFICIAL_ACTIONS:
        engine.sql(
            'INSERT OR REPLACE INTO ks_v7_grant(tenant_id, space_id, subject_id, action, allowed) VALUES(?,?,?,?,?)',
            (tenant_id, space_id, owner_user_id, action, 1),
        )
    if not engine.sql('SELECT kb_id FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?', (tenant_id, space_id)):
        engine.sql(
            'INSERT INTO ks_v7_kb(tenant_id, kb_id, space_id, home_space_id, archived) VALUES(?,?,?,?,0)',
            (tenant_id, space_id, space_id, space_id),
        )


def mount_v2(app,client,secret,fallback_secrets,replay_store,issuer):
    require_v6(client.store)
    if type(issuer) is not str or not issuer.strip():raise ValidationError('Explicit trusted v2 issuer required')

    def space(kb):
        fields=v2_metadata.current(client.store,kb.org_id,kb.kb_id)
        return dict(kb_id=kb.kb_id,tenant_id=kb.org_id,name=kb.name,space_type=kb.space_type or {'private':'personal','team':'department','enterprise':'enterprise_public'}[kb.visibility],
                    visibility=kb.visibility,governance_tier=kb.governance_tier,owner_user_id=kb.owner_user_id or kb.owner_id,
                    owner_department_id=kb.owner_department_id,description=fields.get('description',''),tags=fields.get('tags',[]),
                    status=fields.get('status','active'),metadata=fields.get('metadata',{}),created_at=fields.get('created_at',''),updated_at=fields.get('updated_at',''))

    def draft_receipt_authority(actor,doc_id,created_version,ctx):
        d=client.store.get_document(doc_id);kb=client.store.get_kb(d.kb_id)
        version=client.store.get_version(doc_id,created_version)
        if kb.governance_tier!='l2_controlled' or version.lifecycle_state!='draft' or version.author_id!=actor.user_id:
            raise PermissionDeniedError()
        # This is a receipt for this user's submitted bytes (or an already
        # read-authorized rollback source), NOT an unpublished content read API.
        # Re-authorize WRITE including per-document ACL/rights/explicit Deny.
        decision=client.evaluate_policy(actor,doc_id,action=PolicyAction.WRITE_DOCUMENT,**ctx)
        if not decision.allowed or decision.redaction_profile:raise PermissionDeniedError()
        return version

    def write(actor,v,rollback_from=None,ctx=None):
        if not v.raw_hash:
            v=draft_receipt_authority(actor,v.doc_id,v.version,ctx)

        d=client.store.get_document(v.doc_id)
        return dict(doc_id=v.doc_id,version=v.version,version_id=version_id(client.store,actor.org_id,v.doc_id,v.version),version_label=str(v.version),
                    filename=v.filename,raw_hash=v.raw_hash,semantic_hash=v.semantic_hash,lifecycle_state=v.lifecycle_state,
                    author_id=v.author_id,reviewer_id=v.reviewer_id,publisher_id=v.publisher_id,source_issue_id=v.source_issue_id,
                    rollback_from_version=rollback_from,created_at=v.created_at,published_at=v.published_at,hash_algorithm='sha256',
                    created_version=v.version,current_version=d.current_version,activated=v.version==d.current_version and v.lifecycle_state=='published',
                    rollback_scope='content_and_filename_only')

    async def route(request:Request):
        request_id=''
        actor=None
        path=request.scope['route'].path
        try:
            body=await request.body()
            context=authenticate(request,body,secret,fallback_secrets,replay_store,issuer)
            request_id=context['request_id']
            with client._lock,client.store.runtime_transaction():
                require_v6(client.store)
                def identity():
                    actor,ctx,types,task_scope=current_identity(client,context)
                    request.state.actor=actor;request.state.agent=ctx['agent'];request.state.purpose=ctx['purpose']
                    return actor,ctx,types,task_scope
                actor,ctx,types,task_scope=identity()
                path=request.scope['route'].path
                def check_space(kb_id,*,write_access=False,manage=False):
                    kb=client._kb(actor,kb_id,write=write_access,admin=manage,**ctx)
                    if types and kb.space_type not in types:raise PermissionDeniedError('PERMISSION_DENIED')
                    if task_scope is not None:
                        if task_scope.mode=='none':raise PermissionDeniedError()
                        if task_scope.mode=='spaces' and ((task_scope.kb_ids and kb_id not in task_scope.kb_ids) or (task_scope.space_types and kb.space_type not in task_scope.space_types)):raise PermissionDeniedError()
                        if task_scope.mode=='documents' and not any(d.kb_id==kb_id and d.org_id==actor.org_id and d.doc_id in task_scope.doc_ids for d in client.store.list_documents(actor.org_id)):raise PermissionDeniedError()
                    return kb
                def check_doc(doc_id):
                    d=client.store.get_document(doc_id)
                    if d.org_id!=actor.org_id:raise PermissionDeniedError('PERMISSION_DENIED')
                    kb=check_space(d.kb_id)
                    if task_scope is not None and not task_scope.contains(d,kb):raise PermissionDeniedError()
                    return d
                def v7_engine():
                    from ..storage.migration_v6 import schema_version
                    if schema_version(client.store)!=7:
                        return None
                    from ..storage.schema_v7 import SchemaV7
                    return SchemaV7(client.store)
                def sync_v7_asset_for_doc(tenant_id,doc_id,kb_id):
                    engine=v7_engine()
                    if engine is None:
                        return False
                    if not engine.sql('SELECT 1 FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',(tenant_id,kb_id)):
                        return False
                    if not engine.sql('SELECT 1 FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?',(tenant_id,doc_id)):
                        engine.sql(
                            'INSERT INTO ks_v7_asset(tenant_id, asset_id, kb_id, resource_kind, folder_id, ref_id) VALUES(?,?,?,?,?,?)',
                            (tenant_id,doc_id,kb_id,'knowledge_file',None,None),
                        )
                    return True
                def authorize_official_space(space_id,*,manage=False):
                    """Authorize a v7 space_id or a legacy v6 kb-as-space. Missing and cross-tenant are 403."""
                    engine=v7_engine()
                    action='manage_permissions' if manage else 'read'
                    if engine is not None:
                        spaces=engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,space_id))
                        if spaces:
                            kwargs=dict(require_synthetic=False)
                            agent=ctx.get('agent')
                            if agent is not None:kwargs['agent_id']=agent.agent_id
                            kbs=engine.sql('SELECT kb_id FROM ks_v7_kb WHERE tenant_id=? AND space_id=? ORDER BY kb_id',(actor.org_id,space_id))
                            if kbs:
                                if not any(engine.authorize(actor.org_id,actor.user_id,kb_id,action=action,**kwargs).allowed for (kb_id,) in kbs):
                                    raise PermissionDeniedError('PERMISSION_DENIED')
                            else:
                                meta=engine.sql('SELECT space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,space_id))
                                space_type,owner_id,status=meta[0]
                                if space_type=='personal' and actor.user_id!=owner_id:raise PermissionDeniedError('PERMISSION_DENIED')
                                if status in ('archived','pending_purge'):raise PermissionDeniedError('PERMISSION_DENIED')
                                if manage and status=='frozen':raise PermissionDeniedError('PERMISSION_DENIED')
                                if actor.user_id!=owner_id:
                                    grant=engine.sql('SELECT allowed FROM ks_v7_grant WHERE tenant_id=? AND space_id=? AND subject_id=? AND action=?',(actor.org_id,space_id,actor.user_id,action))
                                    if grant!=[(1,)]:raise PermissionDeniedError('PERMISSION_DENIED')
                                agent=ctx.get('agent')
                                if agent is not None:
                                    enforce_v7_zero_kb_agent_ceiling(engine,actor.org_id,space_id,space_type,agent.agent_id)
                            return 'v7',engine
                    try:
                        return 'v6',check_space(space_id,manage=manage)
                    except NotFoundError:
                        raise PermissionDeniedError('PERMISSION_DENIED') from None
                if request.url.query and request.scope['route'].path not in ('/v2/favorites','/v2/audit/events'):raise ValidationError()
                payload=loads(body) if body else None
                path=request.scope['route'].path
                method=request.method
                result=None;schema=None
                if path=='/v2/spaces' and method=='POST':
                    validate('KnowledgeBase',payload)
                    _validate_pharma_space_metadata(payload)
                    if task_scope is not None and task_scope.mode!='all_authorized':raise PermissionDeniedError()
                    if payload['tenant_id']!=actor.org_id:raise PermissionDeniedError('PERMISSION_DENIED')
                    if types and payload['space_type'] not in types:raise PermissionDeniedError('PERMISSION_DENIED')
                    if payload['status']!='active':raise WireError(409,'LIFECYCLE_CONFLICT')
                    # Replaying an exact response never bypasses current space rights.
                    def authorize():
                        identity()
                        from ..contracts.models import KnowledgeBase
                        proposed=KnowledgeBase(payload['kb_id'],actor.org_id,payload['name'],actor.user_id,payload['visibility'],payload['space_type'],payload['owner_department_id'],payload['owner_user_id'],governance_tier=payload['governance_tier'])
                        decision=client.policy_engine.evaluate(actor,ctx['agent'],proposed,action=PolicyAction.MANAGE_SPACE,purpose=ctx['purpose'],context=ctx['policy_context'])
                        if not decision.allowed:raise PermissionDeniedError('PERMISSION_DENIED')
                        try:existing=client.store.get_kb(payload['kb_id'])
                        except NotFoundError:return
                        if existing.org_id!=actor.org_id:raise PermissionDeniedError('PERMISSION_DENIED')
                        check_space(existing.kb_id,manage=True)
                    def mutate():
                        kb=client.create_kb(actor,payload['name'],payload['visibility'],payload['kb_id'],space_type=payload['space_type'],owner_department_id=payload['owner_department_id'],owner_user_id=payload['owner_user_id'],governance_tier=payload['governance_tier'],**ctx)
                        v2_metadata.set_current(client.store,actor.org_id,kb.kb_id,{k:payload[k] for k in ('description','tags','status','metadata','created_at','updated_at')})
                        engine=v7_engine()
                        if engine is not None:
                            mirror_created_v2_space_into_v7(engine,actor.org_id,payload,payload['owner_user_id'],actor.user_id)
                        return validate('KnowledgeBase',space(kb))
                    key=request.headers.get('idempotency-key')
                    if key is not None:
                        if not 1<=len(key)<=256:raise ValidationError()
                        result=PersistentIdempotencyStore(client.store,actor.org_id).execute(method,path,key,dict(actor=actor.user_id,agent=context.get('agent',{}).get('agent_id'),purpose=context['purpose'],payload=payload),authorize=authorize,mutate=mutate)
                    else:authorize();result=mutate()
                    schema='KnowledgeBase'
                elif path=='/v2/spaces':
                    if body or request.url.query:raise ValidationError()
                    result=[]
                    seen=set()
                    engine=v7_engine()
                    for kb in client.list_kbs(actor,**ctx):
                        try:
                            check_space(kb.kb_id)
                            if engine is not None and engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,kb.kb_id)):authorize_official_space(kb.kb_id,manage=False)
                        except PermissionDeniedError:continue
                        result.append(space(kb));seen.add(kb.kb_id)
                    if engine is not None:
                        for row in engine.sql('SELECT space_id, space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=?',(actor.org_id,)):
                            space_id,space_type,owner_id,status=row
                            if space_id in seen:continue
                            try:authorize_official_space(space_id,manage=False)
                            except PermissionDeniedError:continue
                            result.append(knowledge_base_from_v7_space(actor.org_id,space_id,space_type,owner_id,status))
                            seen.add(space_id)
                    for item in result:validate('KnowledgeBase',item)
                elif path=='/v2/spaces/{kb_id}':
                    if body or request.url.query:raise ValidationError()
                    kb_id=request.path_params['kb_id']
                    try:
                        kb=check_space(kb_id);engine=v7_engine()
                        if engine is not None and engine.sql('SELECT space_id FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,kb_id)):authorize_official_space(kb_id,manage=False)
                        result=space(kb);schema='KnowledgeBase'
                    except NotFoundError:
                        engine=v7_engine()
                        if engine is None:raise
                        rows=engine.sql('SELECT space_id, space_type, owner_id, status FROM ks_v7_space WHERE tenant_id=? AND space_id=?',(actor.org_id,kb_id))
                        if not rows:raise
                        authorize_official_space(kb_id,manage=False)
                        space_id,space_type,owner_id,status=rows[0]
                        result=knowledge_base_from_v7_space(actor.org_id,space_id,space_type,owner_id,status);schema='KnowledgeBase'
                elif path in ('/v2/spaces/{space_id}:freeze','/v2/spaces/{space_id}:unfreeze') and method=='POST':
                    from ..contracts.policy import DecisionEffect
                    if request.url.query:raise ValidationError()
                    if payload is None or type(payload) is not dict:raise ValidationError()
                    reason=payload.get('reason')
                    if type(reason) is not str or not 4<=len(reason.strip())<=500:raise ValidationError('reason must be 4-500 chars')
                    space_id=request.path_params['space_id']
                    authorize_official_space(space_id,manage=True)
                    actor_roles=set(getattr(actor,'roles',()) or ())|set(getattr(actor,'org_roles',()) or ())
                    if not (actor_roles&_FREEZE_ADMIN_ROLES):
                        raise PermissionDeniedError('PERMISSION_DENIED')
                    freezing=path.endswith(':freeze')
                    cur=dict(v2_metadata.current(client.store,actor.org_id,space_id))
                    meta=dict(cur.get('metadata') or {})
                    pharma=dict(meta.get('pharma') or {})
                    action='space.compliance_freeze' if freezing else 'space.compliance_unfreeze'
                    now_iso=_append_compliance_audit(
                        client.store,actor,ctx,request_id,
                        action=action,space_id=space_id,
                        decision_effect=DecisionEffect.ALLOW,
                        reason_code='SPACE_COMPLIANCE_FROZEN' if freezing else 'SPACE_COMPLIANCE_UNFROZEN',
                        reason=reason.strip(),
                    )
                    pharma['compliance_freeze']=freezing
                    pharma['freeze_reason']=reason.strip()
                    pharma['freeze_updated_by']=actor.user_id
                    pharma['freeze_updated_at']=now_iso
                    meta['pharma']=pharma
                    cur['metadata']=meta
                    v2_metadata.set_current(client.store,actor.org_id,space_id,cur)
                    result=dict(
                        ok=True,
                        space_id=space_id,
                        compliance_freeze=freezing,
                        reason=reason.strip(),
                        updated_by=actor.user_id,
                        updated_at=now_iso,
                    )
                elif path=='/v2/spaces/{space_id}/members' and method=='GET':
                    # AUTH-V21-10A2 / spaces.members.list
                    if body or request.url.query:raise ValidationError()
                    space_id=request.path_params['space_id']
                    kind,handle=authorize_official_space(space_id,manage=False)
                    if kind=='v7':
                        rows=handle.sql('SELECT user_id, role FROM ks_v7_space_member WHERE tenant_id=? AND space_id=? ORDER BY user_id',(actor.org_id,space_id))
                        items=[{'user_id':row[0],'role':row[1]} for row in rows]
                    else:
                        items=list(client.store.list_kb_members(actor.org_id,space_id))
                    result=dict(space_id=space_id,items=items)
                elif path=='/v2/spaces/{space_id}/kbs:bind' and method=='POST':
                    # AUTH-V21-10A2 / spaces.kbs.bind
                    # Official path uses a literal ":bind" suffix, same mount style as
                    # /v2/assets/{doc_id}:rollback (Starlette/FastAPI add_api_route).
                    from ..storage.schema_v7 import SchemaV7Error
                    if request.url.query:raise ValidationError()
                    if payload is None or type(payload) is not dict or set(payload)!={'kb_id'} or not isinstance(payload.get('kb_id'),str) or not payload['kb_id']:
                        raise ValidationError()
                    space_id=request.path_params['space_id']
                    kb_id=payload['kb_id']
                    kind,handle=authorize_official_space(space_id,manage=True)
                    if kind!='v7':
                        raise PermissionDeniedError('PERMISSION_DENIED')
                    owned=handle.sql('SELECT home_space_id FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',(actor.org_id,kb_id))
                    if not owned:
                        raise PermissionDeniedError('PERMISSION_DENIED')
                    home_space_id=owned[0][0]
                    if home_space_id!=space_id:
                        authorize_official_space(home_space_id,manage=True)
                    try:
                        handle.attach_kb(actor.org_id,kb_id,space_id,require_synthetic=False)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(ok=True,space_id=space_id,kb_id=kb_id)
                elif path=='/v2/spaces/{space_id}/kbs' and method=='GET':
                    # AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH / spaces.kbs.list
                    # authorize_official_space first: missing and cross-tenant stay 403.
                    if body or request.url.query:raise ValidationError()
                    space_id=request.path_params['space_id']
                    kind,handle=authorize_official_space(space_id,manage=False)
                    if kind=='v7':
                        rows=handle.sql('SELECT kb_id, home_space_id, archived FROM ks_v7_kb WHERE tenant_id=? AND space_id=? ORDER BY kb_id',(actor.org_id,space_id))
                        items=[{'kb_id':row[0],'home_space_id':row[1],'archived':bool(row[2])} for row in rows]
                    else:
                        items=[{'kb_id':space_id,'home_space_id':space_id,'archived':False}]
                    result=dict(space_id=space_id,items=items)
                elif path=='/v2/audit/events' and method=='GET':
                    # AUTH-V22-PHARMA-UAT-STAGE1-LAUNCH / audit.events.list
                    # HMAC already ran; rows are strictly filtered to actor.org_id.
                    if body:raise ValidationError()
                    filters=parse_audit_event_query(request)
                    items,total=list_v21_audit_events(client.store,actor.org_id,filters)
                    result=dict(items=items,limit=filters['limit'],offset=filters['offset'],count=total)
                elif path=='/v2/assets':
                    validate('AssetIngestRequest',payload)
                    # This frozen request always creates a NEW document. A task
                    # bound to existing document IDs cannot authorize its creation.
                    if task_scope is not None and task_scope.mode in ('none','documents'):raise PermissionDeniedError()
                    if request.url.query:raise ValidationError()
                    check_space(payload['kb_id'],write_access=True)
                    if _is_space_compliance_frozen(client.store,actor.org_id,payload['kb_id']):
                        request.state.frozen_audit=('asset.ingest',payload['kb_id'],'')
                        raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                    key=request.headers.get('idempotency-key')
                    if key is not None and (not 1<=len(key)<=256 or payload['idempotency_key'] not in ('',key)):raise ValidationError()
                    # Legacy body key is not inferred as a header/retry authorization.
                    def authorize():
                        identity();check_space(payload['kb_id'],write_access=True)
                    def mutate():
                        v=client.ingest(actor,payload['kb_id'],payload['content'],payload['filename'],metadata={'asset_type':payload['asset_type']},**ctx)
                        sync_v7_asset_for_doc(actor.org_id,v.doc_id,payload['kb_id'])
                        return validate('DocumentWriteResponse',write(actor,v,ctx=ctx))
                    result=(PersistentIdempotencyStore(client.store,actor.org_id).execute(method,path,key,dict(actor=actor.user_id,agent=context.get('agent',{}).get('agent_id'),purpose=context['purpose'],payload=payload),authorize=authorize,mutate=mutate) if key is not None else mutate())
                    check_doc(result['doc_id'])
                    # Exact replay still passes fresh document-specific Deny/redaction.
                    if result['lifecycle_state']=='draft':
                        fresh=draft_receipt_authority(actor,result['doc_id'],result['created_version'],ctx)
                    else:
                        _,fresh,_,_,_=client._delivered_source(actor,result['doc_id'],result['created_version'],**ctx)
                    if fresh.filename!=result['filename']:raise PermissionDeniedError()
                    schema='DocumentWriteResponse'
                elif path=='/v2/assets/{doc_id}':
                    if body or request.url.query:raise ValidationError()
                    d=check_doc(request.path_params['doc_id'])
                    d=client.get_document(actor,d.doc_id,**ctx)
                    result=dict(doc_id=d.doc_id,tenant_id=d.org_id,kb_id=d.kb_id,owner_id=d.owner_id,title=d.title,
                                asset_type=d.metadata.get('asset_type','document'),source_kind=d.metadata.get('source_kind','upload'),source_ref=d.metadata.get('source_ref',''),
                                visibility=d.visibility,current_version=d.current_version,current_version_id=version_id(client.store,actor.org_id,d.doc_id,d.current_version),
                                lifecycle_state=d.lifecycle_state,archived=d.archived,archived_at=None,tags=d.metadata.get('tags',[]),metadata=d.metadata,
                                domain_metadata=d.metadata.get('domain_metadata',{'schema_ref':None,'payload':{}}),valid_from=d.valid_from,valid_to=d.valid_to)
                    schema='KnowledgeAsset'
                elif path=='/v2/assets/{doc_id}:rollback':
                    validate('RollbackRequest',payload);d=check_doc(request.path_params['doc_id'])
                    if _is_space_compliance_frozen(client.store,actor.org_id,d.kb_id):
                        request.state.frozen_audit=('asset.rollback',d.kb_id,d.doc_id)
                        raise WireError(409,'SPACE_COMPLIANCE_FROZEN')
                    v=client.rollback_document(actor,d.doc_id,payload['target_version'],**ctx)
                    result=write(actor,v,payload['target_version'],ctx=ctx);schema='DocumentWriteResponse'
                elif path=='/v2/retrieval:search':
                    validate('SearchRequest',payload)
                    raw_scope=payload['scope'];scope=KnowledgeScope('all_authorized' if raw_scope['mode']=='all' else raw_scope['mode'],raw_scope.get('kb_ids',()),raw_scope.get('space_types',()),raw_scope.get('doc_ids',()))
                    filters=payload['filters'];selected=[]
                    if types or task_scope is not None or filters['asset_types'] or filters['lifecycle_states']:
                        for d in client.store.list_documents(actor.org_id):
                            kb=client.store.get_kb(d.kb_id)
                            if scope.contains(d,kb) and (task_scope is None or task_scope.contains(d,kb)) and (not types or kb.space_type in types) and (not filters['asset_types'] or d.metadata.get('asset_type','document') in filters['asset_types']) and (not filters['lifecycle_states'] or d.lifecycle_state in filters['lifecycle_states']):selected.append(d.doc_id)
                        scope=KnowledgeScope('documents',doc_ids=tuple(selected)) if selected else KnowledgeScope('none')
                    from ..retrieval.strategies import resolve
                    from ..retrieval.hybrid import search
                    rr=payload['rerank'];cal=payload['calibration']
                    reranker,calibrator=resolve(rerank=rr['enabled'],reranker_id=rr['reranker_id'] if rr['enabled'] else None,min_calibrated_score=cal['min_calibrated_score'] if cal['enabled'] else None,rerank_top_k=rr['top_k'],reranker_registry=client.reranker_registry,calibrator_registry=client.calibrator_registry)
                    trace={}
                    response=search(client.store,actor,payload['query'],payload['mode'],payload['limit'],{'tags':filters['tags']},client.vector_index,client.embedder,client.excerpt_policy,scope=scope,
                                    policy_engine=client.policy_engine,redaction_registry=client.redaction_registry,reranker=reranker,calibrator=calibrator,min_calibrated_score=cal['min_calibrated_score'] if cal['enabled'] else None,rerank_top_k=rr['top_k'],trace=trace,**ctx)
                    hits=[]
                    for h in response.hits:
                        d=check_doc(h.doc_id);ranks=trace.get((h.doc_id,h.version,h.chunk_id),{})
                        hits.append(dict(doc_id=h.doc_id,kb_id=d.kb_id,version=h.version,version_id=version_id(client.store,actor.org_id,h.doc_id,h.version),chunk_id=h.chunk_id,title=h.title,
                                         score=h.score,raw_score=h.raw_score if h.raw_score is not None else h.score,rerank_score=h.rerank_score if h.rerank_score is not None else 0.0,
                                         calibrated_score=h.calibrated_score if h.calibrated_score is not None else 0.0,excerpt=h.excerpt,excerpt_hash=h.excerpt_hash,source_uri=h.source_uri,
                                         truncated=h.truncated,masking_summary=h.masking_summary,score_breakdown=dict(keyword_rank=ranks.get('keyword_rank',0),vector_rank=ranks.get('vector_rank',0),fusion_method='rrf'),hash_algorithm='sha256'))
                    result=dict(mode=response.mode,reranker_id=response.reranker_id,calibrator_id=response.calibrator_id,calibration_applied=response.calibration_applied,candidate_budget_exhausted=response.candidate_budget_exhausted,filtered_below_threshold=response.filtered_below_threshold,hits=hits)
                    schema='SearchResponse'
                elif path=='/v2/citations:verify':
                    validate('EvidenceRecord',payload)
                    if payload['tenant_id']!=actor.org_id:raise PermissionDeniedError()
                    d=check_doc(payload['doc_id']);uri=parse_uri_v2(payload['canonical_uri'])
                    if (uri.org_id,uri.doc_id,uri.version)!=(actor.org_id,d.doc_id,payload['version']) or d.kb_id!=payload['kb_id'] or (uri.anchor_id!=payload['anchor_id'] if uri.anchor_id is not None else uri.chunk_id!=payload['chunk_id'] or bool(payload['anchor_id'])):raise ValidationError()
                    if version_id(client.store,actor.org_id,d.doc_id,payload['version'])!=payload['version_id']:raise WireError(404,'ANCHOR_UNRESOLVABLE')
                    ref=KnowledgeRef(actor.org_id,d.doc_id,payload['version'],payload['canonical_uri'],[] if uri.anchor_id else [payload['chunk_id']],payload['excerpt'],payload['excerpt_hash'],payload['anchor_id'])
                    receipt=client.verify_ref(actor,ref,**ctx)
                    if receipt.status not in ('consumed','partial'):raise WireError(403,'PERMISSION_DENIED')
                    delivered,_,safe_chunks,_,summary=client._delivered_source(actor,d.doc_id,payload['version'],**ctx)
                    chunks={c.chunk_id:c for c in safe_chunks}
                    if payload['chunk_id'] not in chunks:raise WireError(404,'ANCHOR_UNRESOLVABLE')
                    chunk=chunks[payload['chunk_id']]
                    section=list(chunk.section_path)
                    locator=dict(page=0,char_start=chunk.start_offset,char_end=chunk.end_offset,table_cell=None)
                    if uri.anchor_id:
                        anchor=client.get_anchor(actor,d.doc_id,uri.anchor_id,payload['version'],**ctx)
                        if anchor.quote.exact not in chunk.text:raise WireError(404,'ANCHOR_UNRESOLVABLE')
                        if anchor.section_quote:
                            section=list(anchor.section_quote.section_path)
                            locator.update(char_start=anchor.section_quote.start_offset,char_end=anchor.section_quote.end_offset)
                        else:
                            # Geometry-only selectors have no asserted text offset.
                            locator.update(char_start=0,char_end=0,page=anchor.pdf_bbox.page_no if anchor.pdf_bbox else 0,table_cell=anchor.table_cell.cell_ref if anchor.table_cell else None)
                    if section!=payload['section_path'] or locator!=payload['locator'] or delivered.title!=payload['title']:raise ValidationError()
                    result=dict(payload,masking_summary=summary,verification_status='verified');schema='EvidenceRecord'
                elif path=='/v2/favorites/{asset_id}' and method=='PUT':
                    from ..storage.schema_v7 import SchemaV7,SchemaV7Error
                    asset_id=request.path_params['asset_id']
                    if request.url.query:raise ValidationError()
                    if payload is not None:
                        if type(payload) is not dict:raise ValidationError()
                        forbidden=set(payload)-{'version_id'}
                        if forbidden:raise ValidationError()
                        # version_id is accepted for contract compatibility but is
                        # not persisted: ks_v7_favorite has no version column and
                        # schema DDL is frozen.
                    engine=SchemaV7(client.store)
                    agent=ctx.get('agent')
                    kwargs=dict(require_synthetic=False)
                    if agent is not None:kwargs['agent_id']=agent.agent_id
                    # Resolve the asset to a KB, then live-authorize read access.
                    rows=engine.sql('SELECT kb_id FROM ks_v7_asset WHERE tenant_id=? AND asset_id=?',(actor.org_id,asset_id))
                    doc_kb_id=None
                    doc_in_v7_kb=False
                    if not rows:
                        try:
                            doc=client.store.get_document(asset_id)
                        except NotFoundError:
                            doc=None
                        if doc is not None and doc.org_id==actor.org_id:
                            if engine.sql('SELECT 1 FROM ks_v7_kb WHERE tenant_id=? AND kb_id=?',(actor.org_id,doc.kb_id)):
                                doc_kb_id=doc.kb_id
                                doc_in_v7_kb=True
                    kb_id=rows[0][0] if rows else (doc_kb_id if doc_kb_id is not None else asset_id)
                    decision=engine.authorize(actor.org_id,actor.user_id,kb_id,action='read',asset_id=asset_id if rows else None,**kwargs)
                    if not decision.allowed:raise PermissionDeniedError('PERMISSION_DENIED')
                    if not rows and doc_in_v7_kb:
                        sync_v7_asset_for_doc(actor.org_id,asset_id,kb_id)
                    try:
                        engine.add_favorite(actor.org_id,actor.user_id,'asset',asset_id,require_synthetic=False)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(tenant_id=actor.org_id,user_id=actor.user_id,target_type='asset',target_id=asset_id,state='available')
                elif path=='/v2/favorites/{asset_id}' and method=='DELETE':
                    from ..storage.schema_v7 import SchemaV7,SchemaV7Error
                    asset_id=request.path_params['asset_id']
                    if body or request.url.query:raise ValidationError()
                    engine=SchemaV7(client.store)
                    try:
                        engine.remove_favorite(actor.org_id,actor.user_id,'asset',asset_id,require_synthetic=False)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(ok=True,target_type='asset',target_id=asset_id)
                elif path=='/v2/favorites' and method=='GET':
                    from urllib.parse import parse_qs
                    from ..storage.schema_v7 import SchemaV7,SchemaV7Error
                    if body:raise ValidationError()
                    raw_query=request.url.query
                    space_id=None;space_type=None;include_unavailable=False
                    if raw_query:
                        parsed=parse_qs(raw_query,keep_blank_values=True)
                        allowed={'space_id','space_type','include_unavailable'}
                        if set(parsed)-allowed or any(len(v)!=1 for v in parsed.values()):
                            raise ValidationError()
                        space_id=parsed.get('space_id',[None])[0] or None
                        space_type=parsed.get('space_type',[None])[0] or None
                        flag=parsed.get('include_unavailable',['false'])[0]
                        if flag not in ('true','false','1','0'):raise ValidationError()
                        include_unavailable=flag in ('true','1')
                    engine=SchemaV7(client.store)
                    agent=ctx.get('agent')
                    kwargs=dict(require_synthetic=False,include_unavailable=include_unavailable,space_id=space_id,space_type=space_type)
                    if agent is not None:kwargs['agent_id']=agent.agent_id
                    try:
                        items=engine.list_favorites(actor.org_id,actor.user_id,**kwargs)
                    except SchemaV7Error as exc:
                        raise ValidationError(str(exc)) from exc
                    result=dict(items=items)
                else:raise WireError(404,'RESOURCE_NOT_FOUND')
                if schema:validate(schema,result)
                if v21_trace_enabled(path):
                    persist_v21_trace(client.store,actor,request.headers,path,request.method,request_id,decision='allow',http_status=200)
                return JSONResponse(result)
        except WireError as exc:status,code=exc.status,exc.code
        except TamperedExcerptError:status,code=400,'TAMPERED_EXCERPT'
        except (ValidationError,ValueError,TypeError,KeyError,UnicodeError):status,code=400,'VALIDATION_ERROR'
        except PermissionDeniedError:status,code=403,'PERMISSION_DENIED'
        except NotFoundError:status,code=404,'RESOURCE_NOT_FOUND'
        except ConflictError as exc:status,code=409,'IDEMPOTENCY_CONFLICT' if str(exc)=='IDEMPOTENCY_CONFLICT' else 'CONFLICT'
        except Exception as exc:
            status,code=503,'BACKEND_UNAVAILABLE'
            raw_msg=str(exc)
            if _V21_LEAK_RE.search(raw_msg):
                logger.exception('v2 unhandled error request_id=%s path=%s detail=[redacted]',request_id,path,exc_info=(type(exc),RuntimeError('[redacted]'),exc.__traceback__))
            else:
                logger.exception('v2 unhandled error request_id=%s path=%s detail=%s',request_id,path,raw_msg[:200])
        if status==409 and code=='SPACE_COMPLIANCE_FROZEN' and actor is not None:
            frozen_info=getattr(request.state,'frozen_audit',None)
            if frozen_info:
                try:
                    from ..contracts.policy import DecisionEffect
                    _append_compliance_audit(
                        client.store,actor,ctx,request_id,
                        action=frozen_info[0],space_id=frozen_info[1],
                        decision_effect=DecisionEffect.DENY,
                        reason_code='SPACE_COMPLIANCE_FROZEN',
                        reason='Blocked write on compliance-frozen space',
                        doc_id=frozen_info[2],
                    )
                except Exception:
                    pass
        if v21_trace_enabled(path) and ((status==403 and code=='PERMISSION_DENIED') or (status==409 and code=='SPACE_COMPLIANCE_FROZEN')):
            try:
                persist_v21_trace(client.store,actor,request.headers,path,request.method,request_id,decision='deny',http_status=status,reason_code=code,detail=code,independent=True)
            except Exception:
                pass
        request.state.operation_error=code
        return JSONResponse({'error':{'code':code,'message':'Request unavailable','retryable':status==503,'request_id':request_id,'details':{}}},status_code=status)

    for method,path in ROUTES:
        app.add_api_route(path,route,methods=[method],name='v2_'+method+'_'+path,include_in_schema=True)
