"""Witness for completed V2 text-only turns on captured canonical ingress."""
import json
from sqlalchemy import text
from app.flow_v2.actions import SendMessageAction
from app.models.flow import FlowVersion

def bind(db, rid, op, payload):
    row=db.execute(text("""
        INSERT INTO whatsapp_ingress.receipt(tenant,line,kind,external_id,state,data)
        SELECT r.tenant,r.line,'v2-text-operation',:op,'done', jsonb_build_object(
            'receipt',r.id,'session',CAST(:session AS text),'revision',CAST(:version AS text))
        FROM whatsapp_ingress.receipt r JOIN whatsapp_dispatch_origin o
          ON o.tenant_id=r.tenant AND o.line=r.line AND o.provider_id::text=r.data->>'provider'
        WHERE r.id=:rid AND r.kind='message' AND r.state='unknown' AND o.operation_id=CAST(:op AS uuid)
          AND r.tenant=CAST(:tenant AS uuid) AND o.conversation_id=CAST(:conv AS uuid) AND o.actor_id IS NULL
        RETURNING id
    """),dict(rid=rid,op=str(op),session=payload['session_id'],version=payload['flow_version_id'],
              tenant=payload['tenant_id'],conv=payload['conversation_id'])).first()
    if not row:raise RuntimeError('receipt_operation_scope_unverified')

def seal(db,rid,mid,inbound,flow,result):
    sealed=_seal(db,rid,mid,inbound,flow,result)
    if result.worker_result and any(d.get('status')=='staged' for d in result.worker_result.deliveries) and not sealed:
        raise RuntimeError('unable_to_commit_staged_turn')

def _seal(db,rid,mid,inbound,flow,result):
    worker=result.worker_result
    if not worker:return
    output=worker.runtime_output
    if output.status!='completed' or not output.emitted_event_count:return
    version=db.get(FlowVersion, flow.published_version_id)
    nodes=(version.snapshot or {}).get('nodes') if version else None
    if not nodes or not all(n.get('type')=='message' for n in nodes):return
    if len(worker.actions)!=len(worker.deliveries):return
    ops=[]
    for action,delivery in zip(worker.actions,worker.deliveries):
        if (type(action) is not SendMessageAction or action.media_url or action.session_id!=output.session_id
                or action.conversation_id!=inbound.conversation_id or action.tenant_id!=inbound.tenant_id
                or delivery.get('status') not in ('queued','staged') or not delivery.get('job_id')):return
        ops.append(delivery['job_id'])
    if len(set(ops))!=len(ops):return
    params=dict(rid=rid,mid=mid,tenant=inbound.tenant_id,conv=inbound.conversation_id,
                version=version.id,session=output.session_id)
    events=db.execute(text("""
        SELECT e.id::text,t.id::text FROM flow_v2_events e JOIN flow_v2_sessions s ON s.id=e.session_id
        JOIN flow_v2_events t ON t.session_id=s.id AND t.event_index=s.last_event_index
        WHERE e.input_message_id=:mid AND e.event_type='input.received' AND e.tenant_id=:tenant
          AND s.tenant_id=e.tenant_id AND e.flow_version_id=:version AND s.flow_version_id=:version
          AND s.id=:session AND s.conversation_id=:conv AND s.status='completed'
          AND t.event_type='session.completed' AND t.event_index>e.event_index
    """),params).one_or_none()
    if not events:return
    proof=dict(input=events[0],terminal=events[1],ops=ops,message=str(inbound.id),
               session=str(output.session_id),version=str(version.id),conversation=str(inbound.conversation_id))
    updated=db.execute(text("""
        UPDATE whatsapp_ingress.receipt SET data=data||jsonb_build_object('v2_turn',CAST(:proof AS jsonb))
        WHERE id=:rid AND tenant=:tenant AND external_id=:mid AND kind='message' AND state='unknown'
    """),{**params,'proof':json.dumps(proof)})
    return updated.rowcount==1

def reconcile(db,rid):
    # A previous crash may have left only a reservation. Never replay it here.
    return db.scalar(text("""
        UPDATE whatsapp_ingress.receipt r SET state='done'
        WHERE r.id=:rid AND r.state='unknown' AND r.kind='message' AND r.data ? 'v2_turn'
        AND NOT EXISTS (
          SELECT FROM jsonb_array_elements_text(r.data->'v2_turn'->'ops') AS op(id)
          WHERE NOT EXISTS (
            SELECT FROM whatsapp_ingress.receipt link
            JOIN whatsapp_outbound_attempt a ON a.tenant_id=link.tenant AND a.line=link.line AND a.operation_id::text=op.id
            JOIN messages m ON m.id::text=link.data->>'history' AND m.tenant_id=r.tenant AND m.from_me
            WHERE link.tenant=r.tenant AND link.line=r.line AND link.kind='v2-text-operation' AND link.external_id=op.id
              AND link.data->>'receipt'=r.id::text AND link.data->>'session'=r.data->'v2_turn'->>'session'
              AND link.data->>'revision'=r.data->'v2_turn'->>'version'
              AND m.conversation_id::text=r.data->'v2_turn'->>'conversation'
              AND a.provider_id::text=r.data->>'provider' AND a.state='accepted' AND a.provider_message_id IS NOT NULL
              AND a.delivery_state IS DISTINCT FROM 'failed'
          )
        ) AND NOT EXISTS (
          SELECT FROM whatsapp_ingress.receipt l WHERE l.tenant=r.tenant AND l.line=r.line AND l.kind='v2-text-operation'
            AND l.data->>'receipt'=r.id::text AND NOT ((r.data->'v2_turn'->'ops') ? l.external_id)
        ) RETURNING id
    """),{'rid':rid}) is not None

def linked_origin(operation,tenant,line,conv,provider):
    from app.core.database import SessionLocal
    with SessionLocal() as db:
        return db.scalar(text("""
            SELECT 1 FROM whatsapp_ingress.receipt l JOIN whatsapp_dispatch_origin o ON o.operation_id::text=l.external_id
              AND o.tenant_id=l.tenant AND o.line=l.line
            WHERE l.tenant=:tenant AND l.line=:line AND l.external_id=:op AND l.kind='v2-text-operation'
              AND o.provider_id=:provider AND o.conversation_id=:conv AND o.actor_id IS NULL
        """),dict(op=str(operation),tenant=tenant,line=line,conv=conv,provider=provider))==1
