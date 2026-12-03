"""Native Runtime V2 executor for ``data_collection``."""
from __future__ import annotations
import logging
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5
from app.flow_v2.actions import ScheduleDelayAction, SendChoiceButtonsAction, SendMessageAction
from app.flow_v2.contracts import FlowV2EventType
from app.flow_v2.data_collection import APPOINTMENT_ERROR_MESSAGES, validate_data_collection
from app.flow_v2.executors._legacy import BaseNodeExecutor, NodeExecutionResult
logger = logging.getLogger(__name__)
LEGACY_DATA_COLLECTION_PROMPT = "Por favor, informe o dado solicitado."


def initialize_data_collection_wait(*, session, node_id, data):
    """Create the persisted collection checkpoint without consuming an input.

    A preceding Message node can stop at a DataCollection node.  In that case
    the collection executor is deliberately not entered, so this checkpoint
    must be created before the Message returns ``wait``.
    """
    context = dict(session.context or {})
    if (
        context.get("waiting_for") == "data_collection"
        and context.get("waiting_node_id") == node_id
        and isinstance(context.get("data_collection"), dict)
    ):
        return

    seconds = max(0, int(data.get("timeout_seconds") or 0))
    timeout_at = datetime.now(timezone.utc) + timedelta(seconds=seconds) if seconds else None
    retry_mode = data.get("auto_retry_invalid") is True
    waiting = {
        "variable_name": data.get("variable_name"),
        "data_type": data.get("data_type"),
        "attempts": 0,
        "max_attempts": max(1, int(data.get("max_attempts") or 1)),
        "timeout_at": timeout_at.isoformat() if timeout_at else None,
        "node_id": node_id,
        "processed_message_ids": [],
        "retry_mode": retry_mode,
        "state": "waiting_input",
    }
    context.update({
        "waiting_for": "data_collection", "waiting_node_id": node_id,
        "waiting_variable": data.get("variable_name"), "data_collection": waiting,
        "attempts": 0, "waiting_for_input": True, "waiting_input": True,
        "waiting_retry": False, "current_node": node_id,
        "variable_name": data.get("variable_name"), "retry_mode": retry_mode,
        "state": "waiting_input",
    })
    session.context = context


class RuntimeV2DataCollectionExecutor(BaseNodeExecutor):
    """Persist a wait checkpoint, consume one inbound value, and select a canonical handle."""
    def _next(self, db, snapshot, session, node_id, handle):
        return self.transition_resolver.resolve(db, snapshot=snapshot, session=session, source_node_id=node_id, source_handle=handle).target_node_id

    def execute(self, db, *, snapshot, session, node, runtime_input):
        node_id, data = str(node['id']), self._node_data(node)
        context = dict(session.context or {})
        waiting = context.get('data_collection') if context.get('waiting_for') == 'data_collection' and context.get('waiting_node_id') == node_id else None
        now = datetime.now(timezone.utc)
        if not isinstance(waiting, dict):
            initialize_data_collection_wait(session=session, node_id=node_id, data=data)
            context = dict(session.context or {})
            waiting = context['data_collection']
            seconds = max(0, int(data.get('timeout_seconds') or 0))
            timeout_at = datetime.fromisoformat(waiting['timeout_at']) if waiting.get('timeout_at') else None
            actions = []
            prompt_template = data.get('prompt') or LEGACY_DATA_COLLECTION_PROMPT
            prompt = str(self._render(prompt_template, db, snapshot=snapshot, session=session, runtime_input=runtime_input, node_id=node_id) or '').strip() or LEGACY_DATA_COLLECTION_PROMPT
            options = [o for o in data.get('options', []) if isinstance(o, dict) and o.get('id') and o.get('label')]
            if data.get('data_type') == 'choice' and options and data.get('display_mode', 'buttons') != 'text':
                mode = 'buttons' if data.get('display_mode', 'buttons') == 'buttons' and len(options) <= 3 else 'list'
                buttons = tuple({'type': 'reply', 'reply': {'id': str(o['id']), 'title': str(o['label'])[:20]}} for o in options[:3])
                sections = ({'title': 'Opções', 'rows': [{'id': str(o['id']), 'title': str(o['label'])[:24]} for o in options[:10]]},)
                menu_metadata = {**runtime_input.metadata, "node_type": "data_collection", "node_id": node_id}
                if menu_metadata.get("phone_number_id") or menu_metadata.get("source") in {"webhook", "message_worker", "message_router"}:
                    shown = self.event_store.append(db, session=session, event_type=FlowV2EventType.CHOICE_SHOWN,
                        node_id=node_id, payload={"option_ids": [str(item["id"]) for item in options],
                                                 "phone_number_id": menu_metadata.get("phone_number_id")})
                    menu_metadata["menu_event_index"] = shown.event_index
                actions.append(SendChoiceButtonsAction(tenant_id=session.tenant_id, session_id=session.id, external_user_id=runtime_input.external_user_id, conversation_id=runtime_input.conversation_id, contact_id=runtime_input.contact_id, text=prompt, node_id=node_id, options=tuple({'id': str(o['id']), 'label': str(o['label'])} for o in options), buttons=buttons, sections=sections, display_mode=mode, metadata=menu_metadata))
            else:
                actions.append(SendMessageAction(tenant_id=session.tenant_id, session_id=session.id, external_user_id=runtime_input.external_user_id, conversation_id=runtime_input.conversation_id, contact_id=runtime_input.contact_id, text=prompt, metadata={'node_type': 'data_collection', 'node_id': node_id, 'purpose': 'initial_prompt'}))
            if timeout_at:
                key = f'data_collection_timeout:{session.id}:{node_id}'
                actions.append(ScheduleDelayAction(tenant_id=session.tenant_id, session_id=session.id, external_user_id=runtime_input.external_user_id, conversation_id=runtime_input.conversation_id, contact_id=runtime_input.contact_id, job_id=uuid5(NAMESPACE_URL, key), resume_node_id=node_id, run_at=timeout_at, seconds=seconds, metadata={'event_type': 'data_collection_timeout', 'idempotency_key': key, 'node_id': node_id}))
            logger.info('event=data_collection_wait_started tenant_id=%s flow_version_id=%s session_id=%s node_id=%s variable_name=%s data_type=%s result=wait', session.tenant_id, session.flow_version_id, session.id, node_id, data.get('variable_name'), data.get('data_type'))
            logger.info(
                'event=RUNTIME_V2_DATA_COLLECTION_RESULT session_id=%s node_id=%s status=wait next_node_id=%s source_handle=%s waiting_variable_before=%s waiting_variable_after=%s current_node_id=%s',
                session.id, node_id, node_id, None, None, data.get('variable_name'), getattr(session, 'current_node_id', None),
            )
            return NodeExecutionResult(actions=tuple(actions), status='wait', next_node_id=node_id)
        if runtime_input.metadata.get('event_type') == 'data_collection_timeout':
            return self._finish(db, snapshot, session, context, node_id, data, 'timeout', 'data_collection_timeout', runtime_input)
        key = str(runtime_input.input_message_id or runtime_input.message_id or runtime_input.event_id or runtime_input.webhook_id or '')
        processed = list(waiting.get('processed_message_ids') or [])
        if key and key in processed: return NodeExecutionResult(status='wait', next_node_id=node_id)
        if key: processed.append(key)
        waiting['processed_message_ids'] = processed[-50:]
        raw = runtime_input.message_text
        logger.info(
            'event=RUNTIME_V2_DATA_COLLECTION_RECEIVED session_id=%s node_id=%s waiting_variable=%s message_len=%s current_node_id=%s',
            session.id, node_id, context.get('waiting_variable'), len(str(raw or '')), getattr(session, 'current_node_id', None),
        )
        logger.info('event=data_collection_input_received session_id=%s node_id=%s variable_name=%s data_type=%s attempt=%s', session.id, node_id, data.get('variable_name'), data.get('data_type'), waiting.get('attempts', 0))
        cancel = {str(w).strip().casefold() for w in data.get('cancel_keywords', []) if str(w).strip()}
        if str(raw or '').strip().casefold() in cancel:
            return self._finish(db, snapshot, session, context, node_id, data, 'cancel', 'data_collection_cancelled', runtime_input)
        metadata = dict(runtime_input.metadata or {})
        if data.get("data_type") in {"appointment_period", "appointment_lookup_period"}:
            from app.services.appointment_policy_service import policy_for_tenant
            metadata["appointment_policy"] = policy_for_tenant(db, session.tenant_id)
        result = validate_data_collection(data, raw, metadata)
        if not result.valid:
            waiting['attempts'] = int(waiting.get('attempts') or 0) + 1
            auto_retry = waiting.get('retry_mode') is True
            waiting['state'] = 'waiting_retry' if auto_retry else 'invalid'
            context.update({'data_collection': waiting, 'attempts': waiting['attempts'], 'waiting_for_input': auto_retry, 'waiting_input': False, 'waiting_retry': auto_retry, 'waiting_variable': data.get('variable_name'), 'current_node': node_id, 'variable_name': data.get('variable_name'), 'retry_mode': auto_retry, 'state': waiting['state']}); session.context = context
            logger.info(
                'event=data_collection_validation_failed session_id=%s node_id=%s data_type=%s reason=%s attempt=%s result=invalid',
                session.id, node_id, data.get('data_type'), result.error, waiting['attempts'],
            )
            message = data.get('invalid_message') or APPOINTMENT_ERROR_MESSAGES.get(result.error) or 'Valor inválido.\nTente novamente.'
            action = SendMessageAction(tenant_id=session.tenant_id, session_id=session.id, external_user_id=runtime_input.external_user_id, conversation_id=runtime_input.conversation_id, contact_id=runtime_input.contact_id, text=str(message), metadata={'node_type': 'data_collection', 'attempt': waiting['attempts'], 'retry': auto_retry, 'reason': result.error})
            if auto_retry and waiting['attempts'] < int(waiting['max_attempts']): return NodeExecutionResult(actions=(action,), status='wait', next_node_id=node_id)
            if auto_retry and data.get('attempts_exceeded_behavior') == 'end':
                self._clear_wait(context, session)
                return NodeExecutionResult(actions=(action,), status='complete', next_source_handle='invalid')
            finished = self._finish(db, snapshot, session, context, node_id, data, 'invalid', 'data_collection_completed', runtime_input)
            return NodeExecutionResult(actions=(action, *finished.actions), status=finished.status, next_node_id=finished.next_node_id, next_source_handle='invalid')
        if data.get('data_type') == 'appointment_period' and isinstance(result.normalized_value, dict):
            period = result.normalized_value
            logger.info(
                'event=appointment_period_normalized mode=%s has_window_start=%s has_window_end=%s has_timezone=%s',
                period.get('mode'), bool(period.get('window_start')),
                bool(period.get('window_end')), bool(period.get('timezone')),
            )
        name = str(data.get('variable_name') or ''); variables = dict(session.variables or {}); variables[name] = result.normalized_value; session.variables = variables
        logger.info(
            'event=RUNTIME_V2_DATA_COLLECTION_SAVE session_id=%s node_id=%s variable_names=%s variable_count=%s render_success=true',
            session.id, node_id, sorted(str(key) for key in variables), len(variables),
        )
        metadata = dict(context.get('variable_metadata') or {}); metadata[name] = {'raw_value': result.raw_value, 'normalized_value': result.normalized_value, 'data_type': data.get('data_type'), 'collected_at': now.isoformat(), 'node_id': node_id}; context['variable_metadata'] = metadata
        if data.get('save_to_contact') and runtime_input.contact_id:
            from app.models.contact import Contact
            contact = db.get(Contact, runtime_input.contact_id)
            if contact and contact.tenant_id == session.tenant_id:
                fields = dict(contact.custom_fields_json or {}); fields[name] = result.normalized_value; contact.custom_fields_json = fields
        if data.get('save_to_lead'):
            fields = dict(context.get('lead_custom_fields') or {}); fields[name] = result.normalized_value; context['lead_custom_fields'] = fields
        logger.info('event=data_collection_value_saved session_id=%s node_id=%s variable_name=%s data_type=%s result=saved', session.id, node_id, name, data.get('data_type'))
        return self._finish(db, snapshot, session, context, node_id, data, 'success', 'data_collection_completed', runtime_input)

    def _finish(self, db, snapshot, session, context, node_id, data, handle, event, runtime_input):
        waiting_variable = context.get('waiting_variable')
        self._clear_wait(context, session)
        if handle != 'success' and not self._has_edge(snapshot, node_id, handle):
            return self.executeDefaultBehavior(handle, session=session, data=data, runtime_input=runtime_input)
        target = self._next(db, snapshot, session, node_id, handle)
        transition = self._transition(snapshot, node_id, handle, target)
        transition_id = (transition or {}).get('id') or (transition or {}).get('edge_id')
        logger.info(
            'event=RUNTIME_V2_DATA_COLLECTION_RESULT session_id=%s node_id=%s status=continue next_node_id=%s source_handle=%s waiting_variable_before=%s waiting_variable_after=%s current_node_id=%s',
            session.id, node_id, target, handle, waiting_variable, (session.context or {}).get('waiting_variable'), getattr(session, 'current_node_id', None),
        )
        logger.info(
            'event=RUNTIME_V2_DATA_COLLECTION_TRANSITION session_id=%s node_id=%s transition_id=%s source_handle=%s next_node_id=%s',
            session.id, node_id, transition_id, handle, target,
        )
        logger.info('event=%s tenant_id=%s flow_version_id=%s session_id=%s node_id=%s variable_name=%s data_type=%s result=%s next_node_id=%s', event, session.tenant_id, session.flow_version_id, session.id, node_id, data.get('variable_name'), data.get('data_type'), handle, target)
        return NodeExecutionResult(next_node_id=target, next_source_handle=handle)

    def _transition(self, snapshot, node_id, handle, target):
        snapshot_transitions = getattr(self.transition_resolver, '_snapshot_transitions', None)
        transition_matches = getattr(self.transition_resolver, '_matches', None)
        if not snapshot_transitions or not transition_matches:
            return None
        matches = transition_matches(
            transitions=snapshot_transitions(snapshot), source_node_id=node_id, source_handle=handle,
        )
        return next((item for item in matches if str(item.get('target_node_id') or item.get('target') or item.get('to')) == str(target)), None)

    def _has_edge(self, snapshot, node_id, handle):
        """Check optional output presence without asking the resolver to emit an error."""
        snapshot_transitions = getattr(self.transition_resolver, '_snapshot_transitions', None)
        transition_matches = getattr(self.transition_resolver, '_matches', None)
        if not snapshot_transitions or not transition_matches:
            # Test/custom resolvers traditionally own the complete routing contract.
            return True
        transitions = snapshot_transitions(snapshot)
        return bool(transition_matches(transitions=transitions, source_node_id=node_id, source_handle=handle))

    def executeDefaultBehavior(self, event, *, session, data, runtime_input):
        """Execute the workspace/node fallback for an unconnected optional output."""
        canonical_event = event
        context = dict(session.context or {})
        workspace_policies = context.get('data_collection_default_behaviors') or {}
        node_policies = data.get('default_behaviors') or {}
        policy = node_policies.get(canonical_event) or workspace_policies.get(canonical_event) or {}
        message = policy.get('message') if isinstance(policy, dict) else None
        if canonical_event == 'timeout' and not message:
            message = 'O tempo para responder terminou. Este atendimento será encerrado.'
        actions = ()
        if message:
            actions = (SendMessageAction(
                tenant_id=session.tenant_id, session_id=session.id,
                external_user_id=runtime_input.external_user_id,
                conversation_id=runtime_input.conversation_id,
                contact_id=runtime_input.contact_id, text=str(message),
                metadata={'node_type': 'data_collection', 'default_behavior': canonical_event},
            ),)
        context['data_collection_default_behavior'] = canonical_event
        session.context = context
        logger.info('event=data_collection_default_behavior session_id=%s result=%s', session.id, canonical_event)
        return NodeExecutionResult(actions=actions, status='complete', next_source_handle=event)

    @staticmethod
    def _clear_wait(context, session):
        for key in ('waiting_for', 'waiting_node_id', 'waiting_variable', 'data_collection', 'attempts', 'waiting_for_input', 'waiting_input', 'waiting_retry', 'current_node', 'variable_name', 'retry_mode', 'state'):
            context.pop(key, None)
        session.context = context
