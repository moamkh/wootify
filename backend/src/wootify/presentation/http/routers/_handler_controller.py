"""
Module Overview
---------------
Purpose: HTTP route handlers and API endpoint orchestration.
Documentation Standard: module/class/public-method docstrings.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import datetime as dt
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wootify.infrastructure.persistence.session import SessionLocal, get_db
from wootify.infrastructure.persistence.models import ChatwootWebhookDelivery
from wootify.presentation.http.schemas.api_v1 import (
    AutoCreateInboxResponse,
    BalePvContactsResponse,
    BalePvDialogsResponse,
    BalePvRemoveChatwootContactsResponse,
    BalePvSyncContactsResponse,
    BalePvSyncDialogsResponse,
    ConversationListResponse,
    ConversationResponse,
    CreateInboxResponse,
    ChatwootWebhookResponse,
    EnterpriseAutoCreateInboxResponse,
    EnterpriseCatalogResponse,
    EnterpriseDocumentAssetResponse,
    EnterpriseDocumentAssetPatchRequest,
    EnterpriseDocumentListResponse,
    EnterpriseManualGroupCreateRequest,
    EnterpriseManualGroupListResponse,
    EnterpriseManualGroupManualsResponse,
    EnterpriseManualGroupResponse,
    EnterpriseManualGroupUpdateRequest,
    EnterpriseManualGroupsWithManualsResponse,
    EnterpriseManualGroupWithManualsResponse,
    EnterpriseRouteInboxResponse,
    EnterpriseSessionListResponse,
    EnterpriseSessionResponse,
    EnterpriseSmsSyncConfigPatchRequest,
    EnterpriseSmsSyncConfigResponse,
    EnterpriseSmsSyncRunResponse,
    FeatureDefinitionResponse,
    GenericMessageResponse,
    InstanceCreateRequest,
    InstanceListResponse,
    InstancePatchRequest,
    InstanceResponse,
    InstagramPvChallengeCodeRequest,
    InstagramPvChallengeStartResponse,
    InstagramPvCheckResponse,
    MessageMappingListResponse,
    MessageMappingResponse,
    PlatformTypeResponse,
    SimulatePlatformEventRequest,
)
from wootify.application.messaging.bridge import BridgeService
from wootify import runtime_registry
from wootify.infrastructure.persistence.repositories.conversation_repository import ConversationRepository
from wootify.infrastructure.persistence.repositories.message_mapping_repository import MessageMappingRepository
from wootify.application.messaging.chatwoot_bridge import chatwoot_bridge
from wootify.application.messaging.confirmed_outbound_delivery import CONFIRMED_DELIVERY_PLATFORMS
from wootify.application.messaging.conversation_mapping import ConversationMappingService
from wootify.application.enterprise.bale import EnterpriseBaleService
from wootify.application.enterprise.telegram import EnterpriseTelegramService
from wootify.application.enterprise.documents import EnterpriseDocumentService
from wootify.application.enterprise.manual_groups import EnterpriseManualGroupService
from wootify.application.instances.service import InstanceService
from wootify.application.messaging.message_mapping import MessageMappingService
from wootify.application.messaging.chatwoot_webhook import ChatwootWebhookService
from wootify.plugins.bale_pv.connector import bale_pv
from wootify.plugins.eitaa_pv.connector import eitaa_pv
from wootify.connectors.registry import connector_registry
from wootify.instagram import instagram_pv
from wootify.application.instances.platform_catalog import PlatformRegistryService
from wootify.paths import PROJECT_ROOT

router = APIRouter(prefix='/api/v1', tags=['api-v1'])


@dataclass(slots=True)
class HttpApplicationServices:
    """Shared service composition used by all HTTP endpoint handlers.

    The legacy aliases below intentionally remain available for imports and
    monkeypatches, while construction is centralized in one object.
    """

    platform_registry: PlatformRegistryService
    instances: InstanceService
    bridge: BridgeService
    enterprise: EnterpriseBaleService
    enterprise_telegram: EnterpriseTelegramService
    enterprise_documents: EnterpriseDocumentService
    enterprise_manual_groups: EnterpriseManualGroupService
    conversations: ConversationMappingService
    messages: MessageMappingService
    chatwoot_webhooks: ChatwootWebhookService


http_services = HttpApplicationServices(
    platform_registry=PlatformRegistryService(),
    instances=InstanceService(),
    bridge=BridgeService(),
    enterprise=EnterpriseBaleService(),
    enterprise_telegram=EnterpriseTelegramService(),
    enterprise_documents=EnterpriseDocumentService(),
    enterprise_manual_groups=EnterpriseManualGroupService(),
    conversations=ConversationMappingService(),
    messages=MessageMappingService(),
    chatwoot_webhooks=ChatwootWebhookService(),
)
platform_registry = http_services.platform_registry
instances = http_services.instances
bridge = http_services.bridge
enterprise = http_services.enterprise
enterprise_telegram = http_services.enterprise_telegram
enterprise_documents = http_services.enterprise_documents
enterprise_manual_groups = http_services.enterprise_manual_groups
conversations = http_services.conversations
messages = http_services.messages
chatwoot_webhooks = http_services.chatwoot_webhooks
logger = logging.getLogger('app.controllers.api_v1')


def _raise_http_error(
    *,
    status_code: int,
    detail: str,
    endpoint: str,
    exc: Optional[Exception] = None,
    **context: Any,
) -> None:
    """Log endpoint failures and raise an HTTPException."""
    context_text = ' '.join(f'{key}={value}' for key, value in context.items() if value is not None)
    if status_code >= 500:
        if exc is not None:
            logger.exception(
                'endpoint=%s status=%s detail=%s %s',
                endpoint,
                status_code,
                detail,
                context_text,
            )
        else:
            logger.error('endpoint=%s status=%s detail=%s %s', endpoint, status_code, detail, context_text)
    else:
        if exc is not None:
            logger.warning(
                'endpoint=%s status=%s detail=%s error=%s %s',
                endpoint,
                status_code,
                detail,
                str(exc),
                context_text,
            )
        else:
            logger.warning('endpoint=%s status=%s detail=%s %s', endpoint, status_code, detail, context_text)

    raise HTTPException(status_code=status_code, detail=detail)


async def _maybe_auto_create_inbox(
    *,
    db: Session,
    instance_key: str,
    chatwoot_payload: Optional[dict[str, Any]],
) -> Optional[AutoCreateInboxResponse]:
    """Best-effort auto-create inbox step used during instance save flows."""
    cfg = chatwoot_payload if isinstance(chatwoot_payload, dict) else {}
    if not bool(cfg.get('auto_create')):
        return None

    try:
        data = await bridge.create_chatwoot_inbox(db, instance_key)
        return AutoCreateInboxResponse(
            attempted=True,
            created=bool(data.get('created')),
            inbox_id=data.get('inbox_id'),
            detail=(
                'created'
                if data.get('created')
                else 'existing_inbox_webhook_updated'
                if data.get('webhook_updated')
                else 'existing_inbox_reused'
            ),
        )
    except ValueError as exc:
        logger.warning(
            'auto-create inbox skipped instance_key=%s error=%s',
            instance_key,
            str(exc),
        )
        return AutoCreateInboxResponse(
            attempted=True,
            created=False,
            detail=str(exc),
        )
    except Exception:
        logger.exception('auto-create inbox failed instance_key=%s', instance_key)
        return AutoCreateInboxResponse(
            attempted=True,
            created=False,
            detail='auto_create_failed',
        )


async def _maybe_auto_create_enterprise_inboxes(
    *,
    db: Session,
    instance: Optional[InstanceResponse],
) -> Optional[list[EnterpriseAutoCreateInboxResponse]]:
    """Best-effort enterprise route inbox creation during instance save flows."""
    if instance is None:
        return None

    platform_key = instance.platform_type_key
    platform_metadata = instance.platform_metadata if isinstance(instance.platform_metadata, dict) else {}
    results: list[EnterpriseAutoCreateInboxResponse] = []

    if platform_key == 'bale_enterprise':
        for route_key, auto_key in (
            ('customer_service', 'enterprise_customer_service_auto_create'),
            ('sales', 'enterprise_sales_auto_create'),
        ):
            if not bool(platform_metadata.get(auto_key)):
                continue
            try:
                data = await enterprise.create_route_inbox(db, instance.instance_key, route_key)
                results.append(
                    EnterpriseAutoCreateInboxResponse(
                        route_key=route_key,
                        attempted=True,
                        created=bool(data.get('created')),
                        inbox_id=data.get('inbox_id'),
                        detail=(
                            'created'
                            if data.get('created')
                            else 'existing_inbox_webhook_updated'
                            if data.get('webhook_updated')
                            else 'existing_inbox_reused'
                        ),
                    )
                )
            except ValueError as exc:
                logger.warning(
                    'enterprise auto-create inbox skipped instance_key=%s route=%s error=%s',
                    instance.instance_key,
                    route_key,
                    str(exc),
                )
                results.append(
                    EnterpriseAutoCreateInboxResponse(
                        route_key=route_key,
                        attempted=True,
                        created=False,
                        detail=str(exc),
                    )
                )
            except Exception:
                logger.exception(
                    'enterprise auto-create inbox failed instance_key=%s route=%s',
                    instance.instance_key,
                    route_key,
                )
                results.append(
                    EnterpriseAutoCreateInboxResponse(
                        route_key=route_key,
                        attempted=True,
                        created=False,
                        detail='auto_create_failed',
                    )
                )

    if platform_key == 'telegram_enterprise':
        routes = platform_metadata.get('enterprise_routes') or []
        for route in routes:
            if not isinstance(route, dict):
                continue
            route_key = route.get('route_key')
            if not route_key or not bool(route.get('auto_create')):
                continue
            try:
                data = await enterprise_telegram.create_route_inbox(db, instance.instance_key, route_key)
                results.append(
                    EnterpriseAutoCreateInboxResponse(
                        route_key=route_key,
                        attempted=True,
                        created=bool(data.get('created')),
                        inbox_id=data.get('inbox_id'),
                        detail=(
                            'created'
                            if data.get('created')
                            else 'existing_inbox_webhook_updated'
                            if data.get('webhook_updated')
                            else 'existing_inbox_reused'
                        ),
                    )
                )
            except ValueError as exc:
                logger.warning(
                    'enterprise telegram auto-create inbox skipped instance_key=%s route=%s error=%s',
                    instance.instance_key,
                    route_key,
                    str(exc),
                )
                results.append(
                    EnterpriseAutoCreateInboxResponse(
                        route_key=route_key,
                        attempted=True,
                        created=False,
                        detail=str(exc),
                    )
                )
            except Exception:
                logger.exception(
                    'enterprise telegram auto-create inbox failed instance_key=%s route=%s',
                    instance.instance_key,
                    route_key,
                )
                results.append(
                    EnterpriseAutoCreateInboxResponse(
                        route_key=route_key,
                        attempted=True,
                        created=False,
                        detail='auto_create_failed',
                    )
                )

    return results or None


@router.get('/platform-types', response_model=list[PlatformTypeResponse])
def list_platform_types(db: Session = Depends(get_db)):
    """List platform types."""
    try:
        return platform_registry.list_platform_types(db)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_platform_types', exc=exc)


@router.get('/features', response_model=list[FeatureDefinitionResponse])
def list_features(db: Session = Depends(get_db)):
    """List features."""
    try:
        return platform_registry.list_features(db)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_features', exc=exc)


@router.get('/instances', response_model=InstanceListResponse)
def list_instances(db: Session = Depends(get_db)):
    """List instances."""
    try:
        return InstanceListResponse(items=instances.list_instances(db))
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_instances', exc=exc)


@router.post('/instances', response_model=InstanceResponse, status_code=status.HTTP_201_CREATED)
async def create_instance(payload: InstanceCreateRequest, db: Session = Depends(get_db)):
    """Create instance."""
    try:
        response = instances.create_instance(db, payload)
        auto_create_result = await _maybe_auto_create_inbox(
            db=db,
            instance_key=response.instance_key,
            chatwoot_payload=payload.chatwoot,
        )
        enterprise_auto_create_results = await _maybe_auto_create_enterprise_inboxes(
            db=db,
            instance=response,
        )
        if auto_create_result is not None:
            refreshed = instances.get_instance(db, response.instance_key)
            if refreshed is not None:
                response = refreshed
            response = response.model_copy(update={'auto_create_inbox': auto_create_result})
        if enterprise_auto_create_results is not None:
            refreshed = instances.get_instance(db, response.instance_key)
            if refreshed is not None:
                response = refreshed
            response = response.model_copy(update={'enterprise_auto_create_inboxes': enterprise_auto_create_results})
        return response
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='create_instance',
            exc=exc,
            instance_key=payload.instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='create_instance',
            exc=exc,
            instance_key=payload.instance_key,
        )


@router.get('/instances/{instance_key}', response_model=InstanceResponse)
def get_instance(instance_key: str, db: Session = Depends(get_db)):
    """Get instance."""
    try:
        row = instances.get_instance(db, instance_key)
        if not row:
            _raise_http_error(
                status_code=404,
                detail='instance not found',
                endpoint='get_instance',
                instance_key=instance_key,
            )
        return row
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='get_instance',
            exc=exc,
            instance_key=instance_key,
        )


@router.get('/instances/{instance_key}/health')
async def instance_health(instance_key: str, db: Session = Depends(get_db)):
    """Check the platform connection health of an instance.

    Returns HTTP 200 with ``{"status": "ok"}`` when the instance is enabled
    and its connector is connected and receiving heartbeats (live ``getMe``
    probe for bot connectors; authenticated WebSocket with keep-alive
    heartbeat for Bale PV). Returns 503 otherwise.
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if not runtime.instance.is_enabled:
            _raise_http_error(
                status_code=503,
                detail='instance is disabled',
                endpoint='instance_health',
                instance_key=instance_key,
            )
        connector = connector_registry.get(runtime.platform_type.key)
        state = await connector.get_connection_state(instance_key)
        if not state.get('connected'):
            _raise_http_error(
                status_code=503,
                detail=str(state.get('detail') or 'not connected'),
                endpoint='instance_health',
                instance_key=instance_key,
            )
        if runtime.platform_type.key == 'bale_pv_enterprise':
            from datetime import datetime, timezone
            from wootify.infrastructure.persistence.models import InstanceRuntimeState
            sync = db.query(InstanceRuntimeState).filter(InstanceRuntimeState.instance_id == runtime.instance.id).first()
            last_sync = sync.last_sync_at if sync else None
            if last_sync is not None:
                if last_sync.tzinfo is None:
                    last_sync = last_sync.replace(tzinfo=timezone.utc)
                interval = int(runtime.platform_metadata.get('bale_pv_poll_interval') or settings.BALE_POLL_INTERVAL_SECONDS)
                if (datetime.now(timezone.utc) - last_sync).total_seconds() > max(300, interval * 3):
                    raise HTTPException(status_code=503, detail='Bale PV polling is stale despite socket connectivity')
        return {'status': 'ok'}
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='instance_health',
            exc=exc,
            instance_key=instance_key,
        )


@router.patch('/instances/{instance_key}', response_model=InstanceResponse)
async def patch_instance(instance_key: str, payload: InstancePatchRequest, db: Session = Depends(get_db)):
    """Patch instance."""
    try:
        row = instances.update_instance(db, instance_key, payload)
        auto_create_result = await _maybe_auto_create_inbox(
            db=db,
            instance_key=instance_key,
            chatwoot_payload=payload.chatwoot,
        )
        enterprise_auto_create_results = await _maybe_auto_create_enterprise_inboxes(db=db, instance=row)
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='patch_instance',
            exc=exc,
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='patch_instance',
            exc=exc,
            instance_key=instance_key,
        )

    if not row:
        _raise_http_error(
            status_code=404,
            detail='instance not found',
            endpoint='patch_instance',
            instance_key=instance_key,
        )
    if payload.is_enabled is False:
        # Disconnect the live adapter runtime; re-enable is picked up lazily
        # by the poll manager via runtime_registry.connect_instance.
        await runtime_registry.disconnect_instance(instance_key)
    if auto_create_result is not None:
        refreshed = instances.get_instance(db, instance_key)
        if refreshed is not None:
            row = refreshed
        row = row.model_copy(update={'auto_create_inbox': auto_create_result})
    if enterprise_auto_create_results is not None:
        refreshed = instances.get_instance(db, instance_key)
        if refreshed is not None:
            row = refreshed
        row = row.model_copy(update={'enterprise_auto_create_inboxes': enterprise_auto_create_results})
    return row


@router.delete('/instances/{instance_key}', response_model=GenericMessageResponse)
async def delete_instance(instance_key: str, db: Session = Depends(get_db)):
    """Delete instance."""
    try:
        await runtime_registry.disconnect_instance(instance_key)
        if not instances.delete_instance(db, instance_key):
            _raise_http_error(
                status_code=404,
                detail='instance not found',
                endpoint='delete_instance',
                instance_key=instance_key,
            )
        return GenericMessageResponse(message='deleted', status='ok')
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='delete_instance',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/chatwoot/inbox', response_model=CreateInboxResponse)
async def create_chatwoot_inbox(instance_key: str, db: Session = Depends(get_db)):
    """Create chatwoot inbox."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key in {'bale_enterprise', 'telegram_enterprise'}:
            _raise_http_error(
                status_code=400,
                detail='use the enterprise route inbox endpoint for enterprise instances',
                endpoint='create_chatwoot_inbox',
                instance_key=instance_key,
            )
        data = await bridge.create_chatwoot_inbox(db, instance_key)
        return CreateInboxResponse(
            created=bool(data.get('created')),
            inbox_id=data.get('inbox_id'),
            inbox=data.get('inbox') if isinstance(data.get('inbox'), dict) else None,
        )
    except HTTPException:
        raise
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='create_chatwoot_inbox',
            exc=exc,
            instance_key=instance_key,
        )
    except httpx.HTTPStatusError as exc:
        url = str(exc.request.url) if exc.request else 'unknown'
        status_code = exc.response.status_code if exc.response else 'unknown'
        _raise_http_error(
            status_code=502,
            detail=f'Chatwoot API returned {status_code} for {url}',
            endpoint='create_chatwoot_inbox',
            exc=exc,
            instance_key=instance_key,
        )
    except httpx.RequestError as exc:
        url = str(exc.request.url) if exc.request else 'unknown'
        _raise_http_error(
            status_code=502,
            detail=f'Could not reach Chatwoot at {url}: {type(exc).__name__}',
            endpoint='create_chatwoot_inbox',
            exc=exc,
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='create_chatwoot_inbox',
            exc=exc,
            instance_key=instance_key,
        )


@router.get('/instances/{instance_key}/chatwoot/webhook', response_model=ChatwootWebhookResponse)
async def get_chatwoot_webhook(instance_key: str, db: Session = Depends(get_db)):
    """Return the configuration status of an instance account webhook."""
    try:
        return ChatwootWebhookResponse(**(await chatwoot_webhooks.get_status(db, instance_key)))
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='get_chatwoot_webhook', exc=exc, instance_key=instance_key)
    except httpx.HTTPError as exc:
        _raise_http_error(
            status_code=502,
            detail='Could not inspect the Chatwoot webhook',
            endpoint='get_chatwoot_webhook',
            exc=exc,
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='get_chatwoot_webhook', exc=exc, instance_key=instance_key)


@router.post('/instances/{instance_key}/chatwoot/webhook', response_model=ChatwootWebhookResponse)
async def configure_chatwoot_webhook(instance_key: str, db: Session = Depends(get_db)):
    """Create or update the instance account webhook with all supported events."""
    try:
        return ChatwootWebhookResponse(**(await chatwoot_webhooks.configure(db, instance_key)))
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='configure_chatwoot_webhook', exc=exc, instance_key=instance_key)
    except httpx.HTTPError as exc:
        _raise_http_error(
            status_code=502,
            detail='Could not configure the Chatwoot webhook',
            endpoint='configure_chatwoot_webhook',
            exc=exc,
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='configure_chatwoot_webhook', exc=exc, instance_key=instance_key)


@router.post('/webhooks/chatwoot/{instance_key}/conversation-policy')
async def chatwoot_conversation_policy(
    instance_key: str, payload: dict[str, Any],
    x_wootify_inbox_token: str = Header(default=''), db: Session = Depends(get_db),
):
    """Resolve a managed inbox's verified identity before creating a ticket."""
    try:
        return await chatwoot_bridge.conversation_policy_snapshot(db, instance_key, payload, x_wootify_inbox_token)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        logger.exception('conversation_policy_preflight_failed instance=%s', instance_key)
        raise HTTPException(503, 'conversation_identity_temporarily_unavailable')


@router.post('/webhooks/chatwoot/{instance_key}', response_model=GenericMessageResponse)
async def webhook_chatwoot(
    instance_key: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Webhook chatwoot."""
    return await _handle_chatwoot_webhook(db, instance_key, payload, route_key=None)


@router.post('/webhooks/chatwoot/{instance_key}/enterprise/{route_key}', response_model=GenericMessageResponse)
async def webhook_chatwoot_enterprise_route(
    instance_key: str,
    route_key: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Route-specific Chatwoot webhook for Bale Enterprise inboxes."""
    return await _handle_chatwoot_webhook(db, instance_key, payload, route_key=route_key)


@router.post('/instances/{instance_key}/bale-pv/auth/send-code', response_model=GenericMessageResponse)
async def bale_pv_send_code(instance_key: str, db: Session = Depends(get_db)):
    """Send SMS auth code for a Bale PV instance."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_send_code',
                instance_key=instance_key,
            )
        # Ensure connector is initialized (instance may be disabled)
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        result = await bale_pv.send_auth_code(instance_key)
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('description', 'send_code_failed'),
                endpoint='bale_pv_send_code',
                instance_key=instance_key,
            )
        return GenericMessageResponse(
            message='code_sent',
            detail=result.get('transaction_hash'),
            status='ok',
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_send_code',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/bale-pv/auth/validate-code', response_model=GenericMessageResponse)
async def bale_pv_validate_code(instance_key: str, payload: dict[str, Any], db: Session = Depends(get_db)):
    """Validate SMS auth code for a Bale PV instance."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_validate_code',
                instance_key=instance_key,
            )
        code = str(payload.get('code') or '').strip()
        if not code:
            _raise_http_error(
                status_code=400,
                detail='code is required',
                endpoint='bale_pv_validate_code',
                instance_key=instance_key,
            )
        # Ensure connector is initialized (instance may be disabled)
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        result = await bale_pv.validate_auth_code(instance_key, code)
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('description', 'validation_failed'),
                endpoint='bale_pv_validate_code',
                instance_key=instance_key,
            )
        # Register the adapter runtime so inbound polling and outbound webhooks
        # can use it immediately.
        runtime_warning: Optional[str] = None
        try:
            await runtime_registry.connect_instance(
                instance_key,
                'bale_pv_enterprise',
                runtime.platform_metadata,
            )
        except Exception as exc:
            logger.warning(
                'endpoint=bale_pv_validate_code runtime_connect_failed instance_key=%s error=%s',
                instance_key,
                exc,
            )
            runtime_warning = 'runtime_connect_failed'
        detail = f"jwt_saved={result.get('jwt_saved')}"
        if runtime_warning:
            detail = f'{detail} warning={runtime_warning}'
        return GenericMessageResponse(
            message='authenticated',
            detail=detail,
            status='ok',
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_validate_code',
            exc=exc,
            instance_key=instance_key,
        )


@router.get('/instances/{instance_key}/bale-pv/auth/status', response_model=GenericMessageResponse)
async def bale_pv_auth_status(instance_key: str, db: Session = Depends(get_db)):
    """Get auth status for a Bale PV instance."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_auth_status',
                instance_key=instance_key,
            )
        # Ensure connector is initialized (instance may be disabled)
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        result = bale_pv.get_auth_state(instance_key)
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('description', 'unknown'),
                endpoint='bale_pv_auth_status',
                instance_key=instance_key,
            )
        return GenericMessageResponse(
            message=result.get('state', 'unknown'),
            detail=f"phone={result.get('phone_number')} session={result.get('has_session_file')}",
            status='ok',
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_auth_status',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/instagram-pv/check', response_model=InstagramPvCheckResponse)
async def instagram_pv_check(instance_key: str, db: Session = Depends(get_db)):
    """Live connectivity probe for an Instagram PV instance.

    Ensures the session is initialized, then calls ``account_info`` against
    Instagram to confirm the login session is still valid. Used by the admin
    panel "Check connectivity" button.
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'instagram_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not an instagram_pv_enterprise instance',
                endpoint='instagram_pv_check',
                instance_key=instance_key,
            )
        result = await instagram_pv.check_connectivity(
            instance_key, runtime.platform_metadata, runtime.proxy
        )
        return InstagramPvCheckResponse(**result)
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='instagram_pv_check',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/instagram-pv/reconnect', response_model=InstagramPvCheckResponse)
async def instagram_pv_reconnect(
    instance_key: str,
    fresh: bool = False,
    db: Session = Depends(get_db),
):
    """Force a fresh Instagram login for an Instagram PV instance.

    Drops the in-memory session and re-authenticates with the configured
    username/password through the instance proxy. ``?fresh=true`` also
    deletes the persisted session file (new device fingerprint).
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'instagram_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not an instagram_pv_enterprise instance',
                endpoint='instagram_pv_reconnect',
                instance_key=instance_key,
            )
        result = await instagram_pv.reconnect(
            instance_key, runtime.platform_metadata, runtime.proxy, fresh=fresh
        )
        return InstagramPvCheckResponse(**result)
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='instagram_pv_reconnect',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/instagram-pv/challenge/start', response_model=InstagramPvChallengeStartResponse)
async def instagram_pv_challenge_start(instance_key: str, db: Session = Depends(get_db)):
    """Start the Instagram checkpoint challenge flow for an instance.

    Attempts a login; on a native checkpoint, drives the contact-form flow so
    Instagram emails (or SMSes) a security code. Submit it via the
    validate-code endpoint. Mirrors the Bale PV send-code UX.
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'instagram_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not an instagram_pv_enterprise instance',
                endpoint='instagram_pv_challenge_start',
                instance_key=instance_key,
            )
        result = await instagram_pv.start_challenge(
            instance_key, runtime.platform_metadata, runtime.proxy
        )
        return InstagramPvChallengeStartResponse(**result)
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='instagram_pv_challenge_start',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/instagram-pv/challenge/validate-code', response_model=InstagramPvCheckResponse)
async def instagram_pv_challenge_validate_code(
    instance_key: str,
    payload: InstagramPvChallengeCodeRequest,
    db: Session = Depends(get_db),
):
    """Submit the emailed/SMSed checkpoint security code and finish login."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'instagram_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not an instagram_pv_enterprise instance',
                endpoint='instagram_pv_challenge_validate_code',
                instance_key=instance_key,
            )
        result = await instagram_pv.submit_challenge_code(instance_key, payload.code)
        return InstagramPvCheckResponse(**result)
    except HTTPException:
        raise
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='instagram_pv_challenge_validate_code',
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='instagram_pv_challenge_validate_code',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/instagram-pv/challenge/resume', response_model=InstagramPvCheckResponse)
async def instagram_pv_challenge_resume(instance_key: str, db: Session = Depends(get_db)):
    """Resume a frozen checkpoint after the user approved it in the official app."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'instagram_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not an instagram_pv_enterprise instance',
                endpoint='instagram_pv_challenge_resume',
                instance_key=instance_key,
            )
        result = await instagram_pv.resume_challenge(instance_key)
        return InstagramPvCheckResponse(**result)
    except HTTPException:
        raise
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='instagram_pv_challenge_resume',
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='instagram_pv_challenge_resume',
            exc=exc,
            instance_key=instance_key,
        )


@router.get('/instances/{instance_key}/bale-pv/contacts', response_model=BalePvContactsResponse)
async def bale_pv_contacts(instance_key: str, db: Session = Depends(get_db)):
    """Fetch contacts for a Bale PV instance."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_contacts',
                instance_key=instance_key,
            )
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        result = await bale_pv.get_contacts(instance_key)
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('description', 'fetch_failed'),
                endpoint='bale_pv_contacts',
                instance_key=instance_key,
            )
        contacts = result.get('contacts', [])
        return BalePvContactsResponse(
            contacts=[
                {
                    'id': c.get('id'),
                    'name': c.get('name', ''),
                    'nick': c.get('nick', ''),
                }
                for c in contacts
            ]
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_contacts',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/bale-pv/sync-contacts', response_model=BalePvSyncContactsResponse)
async def bale_pv_sync_contacts(instance_key: str, db: Session = Depends(get_db)):
    """Sync Bale PV contacts to Chatwoot."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_sync_contacts',
                instance_key=instance_key,
            )
        bridge = BridgeService()
        result = await bridge.sync_bale_pv_contacts(db, instance_key, runtime)
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('detail', 'sync_failed'),
                endpoint='bale_pv_sync_contacts',
                instance_key=instance_key,
            )
        return BalePvSyncContactsResponse(
            message='contacts_synced',
            detail=f"total={result.get('total', 0)}",
            created=result.get('created', 0),
            updated=result.get('updated', 0),
            failed=result.get('failed', 0),
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_sync_contacts',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/bale-pv/sync-dialogs', response_model=BalePvSyncDialogsResponse)
async def bale_pv_sync_dialogs(
    instance_key: str,
    load_history: bool = True,
    history_limit: int = 50,
    db: Session = Depends(get_db),
):
    """Sync Bale PV dialogs (with optional history) to Chatwoot."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_sync_dialogs',
                instance_key=instance_key,
            )
        bridge = BridgeService()
        result = await bridge.sync_bale_dialogs_to_chatwoot(
            db,
            instance_key,
            runtime,
            load_history=load_history,
            history_limit=history_limit,
        )
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('detail', 'sync_failed'),
                endpoint='bale_pv_sync_dialogs',
                instance_key=instance_key,
            )
        return BalePvSyncDialogsResponse(
            message='dialogs_synced',
            detail=f"dialogs={result.get('dialogs', 0)}",
            created=result.get('created', 0),
            updated=result.get('updated', 0),
            failed=result.get('failed', 0),
            dialogs=result.get('dialogs', 0),
            messages_imported=result.get('messages_imported', 0),
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_sync_dialogs',
            exc=exc,
            instance_key=instance_key,
        )


@router.post(
    '/instances/{instance_key}/bale-pv/remove-chatwoot-contacts',
    response_model=BalePvRemoveChatwootContactsResponse,
)
async def bale_pv_remove_chatwoot_contacts(
    instance_key: str,
    dry_run: bool = False,
    db: Session = Depends(get_db),
):
    """Remove Chatwoot contacts that still exist in the Bale PV contact list.

    This is useful for cleaning up contacts that were synced from Bale PV to
    Chatwoot but are no longer desired. Set ``dry_run=true`` to preview deletions.
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_remove_chatwoot_contacts',
                instance_key=instance_key,
            )
        bridge = BridgeService()
        result = await bridge.remove_bale_pv_contacts_from_chatwoot(
            db,
            instance_key,
            runtime,
            dry_run=dry_run,
        )
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('detail', 'remove_failed'),
                endpoint='bale_pv_remove_chatwoot_contacts',
                instance_key=instance_key,
            )
        return BalePvRemoveChatwootContactsResponse(
            message='contacts_removed' if not dry_run else 'dry_run',
            detail=f"deleted={result.get('deleted', 0)}",
            deleted=result.get('deleted', 0),
            failed=result.get('failed', 0),
            skipped=result.get('skipped', 0),
            total_bale=result.get('total_bale', 0),
            total_chatwoot=result.get('total_chatwoot', 0),
            dry_run=dry_run,
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_remove_chatwoot_contacts',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/bale-pv/resolve-phone')
async def bale_pv_resolve_phone(
    instance_key: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Resolve a raw phone number to a Bale user_id + access_hash.

    The result is persisted in ``bale_pv_phone_resolved_users`` so subsequent
    outbound messages do not need to re-import the contact.
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_resolve_phone',
                instance_key=instance_key,
            )
        phone_number = str(payload.get('phone_number') or '').strip()
        if not phone_number:
            _raise_http_error(
                status_code=400,
                detail='phone_number is required',
                endpoint='bale_pv_resolve_phone',
                instance_key=instance_key,
            )
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        user = await bale_pv.resolve_phone_to_user(instance_key, phone_number)
        return {
            'bale_user_id': user.get('id'),
            'access_hash': user.get('access_hash'),
            'name': user.get('name'),
            'local_name': user.get('local_name'),
            'nick': user.get('nick'),
        }
    except HTTPException:
        raise
    except RuntimeError as exc:
        _raise_http_error(
            status_code=404,
            detail=str(exc),
            endpoint='bale_pv_resolve_phone',
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_resolve_phone',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/bale-pv/send-by-phone', response_model=GenericMessageResponse)
async def bale_pv_send_by_phone(
    instance_key: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Send a text message to a raw phone number via Bale PV.

    The phone is resolved to a Bale user (if not already cached), the Chatwoot
    contact is updated with the resolved identifier/name, and the message is sent.
    """
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_send_by_phone',
                instance_key=instance_key,
            )
        phone_number = str(payload.get('phone_number') or '').strip()
        text = str(payload.get('text') or '').strip()
        if not phone_number or not text:
            _raise_http_error(
                status_code=400,
                detail='phone_number and text are required',
                endpoint='bale_pv_send_by_phone',
                instance_key=instance_key,
            )
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        result = await bale_pv.send_text_by_phone(
            instance_key,
            phone_number=phone_number,
            text=text,
        )
        return GenericMessageResponse(
            message='sent',
            detail=str(result.get('result')),
            status='ok',
        )
    except HTTPException:
        raise
    except RuntimeError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='bale_pv_send_by_phone',
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_send_by_phone',
            exc=exc,
            instance_key=instance_key,
        )


@router.post('/instances/{instance_key}/bale-pv/debug-load-users')
async def bale_pv_debug_load_users(
    instance_key: str,
    payload: dict[str, Any],
    db: Session = Depends(get_db),
):
    """Debug endpoint: load user details for a list of Bale UIDs."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_debug_load_users',
                instance_key=instance_key,
            )
        uids = payload.get('uids') or []
        if not uids:
            _raise_http_error(
                status_code=400,
                detail='uids is required',
                endpoint='bale_pv_debug_load_users',
                instance_key=instance_key,
            )
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        rt = bale_pv._get_runtime(instance_key)
        from bale_pv_connector.dialog_parser import parse_load_users_response
        user_peers = [{"uid": int(uid), "access_hash": 0} for uid in uids]
        raw = await rt.client.load_users(user_peers)
        parsed = parse_load_users_response(raw)
        return {
            'ok': True,
            'requested': uids,
            'users': parsed.get('users', []),
        }
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_debug_load_users',
            exc=exc,
            instance_key=instance_key,
        )


@router.get('/instances/{instance_key}/bale-pv/dialogs', response_model=BalePvDialogsResponse)
async def bale_pv_dialogs(instance_key: str, db: Session = Depends(get_db)):
    """Fetch dialogs for a Bale PV instance."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key != 'bale_pv_enterprise':
            _raise_http_error(
                status_code=400,
                detail='not a bale_pv_enterprise instance',
                endpoint='bale_pv_dialogs',
                instance_key=instance_key,
            )
        await bale_pv.connect(instance_key, runtime.platform_metadata)
        result = await bale_pv.get_dialogs(instance_key)
        if not result.get('ok'):
            _raise_http_error(
                status_code=400,
                detail=result.get('description', 'fetch_failed'),
                endpoint='bale_pv_dialogs',
                instance_key=instance_key,
            )
        dialogs = result.get('dialogs', [])
        return BalePvDialogsResponse(
            dialogs=[
                {
                    'peer_id': d.get('peer_id'),
                    'peer_type': d.get('peer_type', 1),
                    'unread_count': d.get('unread_count', 0),
                    'text': d.get('text', ''),
                    'date': d.get('date'),
                }
                for d in dialogs
            ]
        )
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='bale_pv_dialogs',
            exc=exc,
            instance_key=instance_key,
        )


# Strong references to in-flight background webhook deliveries (prevents GC of tasks).
_webhook_delivery_tasks: set = set()
_webhook_delivery_active_ids: set[str] = set()
_webhook_delivery_recovery_task: Optional[asyncio.Task] = None
_webhook_delivery_recovery_stop: Optional[asyncio.Event] = None

# Bounded fan-out for background deliveries so a burst of webhooks (or a slow
# platform) cannot accumulate unlimited concurrent transfers.
_webhook_delivery_semaphore = asyncio.Semaphore(20)

# Hard cap on a single background delivery so hung transfers cannot live forever.
_WEBHOOK_DELIVERY_TIMEOUT_SECONDS = 300
_WEBHOOK_DELIVERY_RECOVERY_INTERVAL_SECONDS = 10
_WEBHOOK_DELIVERY_RETRY_MAX_SECONDS = 300
_WEBHOOK_DELIVERY_MAX_ATTEMPTS = 10

# Per-(instance, conversation) delivery locks: serialize redeliveries/retries of
# the same conversation so concurrent background tasks cannot both pass the
# downstream dedup SELECT before either commits (TOCTOU double-send), and so
# ordering within a conversation (delete before create, reply before parent) is
# preserved. Bounded dict with FIFO eviction.
_webhook_delivery_locks: dict[str, asyncio.Lock] = {}
_WEBHOOK_DELIVERY_LOCKS_MAX = 1000


def _chatwoot_delivery_lock_key(instance_key: str, payload: dict[str, Any]) -> str:
    """Derive a serialization key for a Chatwoot webhook delivery.

    Prefers the conversation id so all events of one conversation are ordered;
    falls back to message id, then to the instance key.
    """
    conversation = payload.get('conversation') if isinstance(payload, dict) else None
    conversation_id = None
    if isinstance(conversation, dict):
        conversation_id = conversation.get('id')
    if conversation_id is None:
        conversation_id = payload.get('conversation_id')
    if conversation_id is not None:
        return f'{instance_key}:conversation:{conversation_id}'
    message_id = payload.get('id')
    if message_id is not None:
        return f'{instance_key}:message:{message_id}'
    return f'{instance_key}:instance'


def _get_webhook_delivery_lock(lock_key: str) -> asyncio.Lock:
    """Return (creating if needed) the delivery lock for a key, with FIFO eviction."""
    lock = _webhook_delivery_locks.get(lock_key)
    if lock is None:
        if len(_webhook_delivery_locks) >= _WEBHOOK_DELIVERY_LOCKS_MAX:
            evicted_key = next(iter(_webhook_delivery_locks))
            _webhook_delivery_locks.pop(evicted_key, None)
        lock = asyncio.Lock()
        _webhook_delivery_locks[lock_key] = lock
    return lock


def _release_webhook_delivery_lock(lock_key: str, lock: asyncio.Lock) -> None:
    """Drop a lock entry once it is unlocked and has no waiters (simple cleanup)."""
    if not lock.locked() and _webhook_delivery_locks.get(lock_key) is lock:
        _webhook_delivery_locks.pop(lock_key, None)


def _log_delivery_result(resolved_instance_key: str, route_key: Optional[str], result: Any) -> None:
    """Log a warning when a background delivery result dict indicates not-ok.

    Services often return failure dicts instead of raising; without this those
    failures would be silently lost after the ack-first change. Successes stay
    quiet; 'duplicate' logs at DEBUG.
    """
    if not isinstance(result, dict):
        return
    status_value = result.get('status')
    if status_value == 'duplicate':
        logger.debug(
            'endpoint=webhook_chatwoot background_delivery_duplicate instance_key=%s route_key=%s detail=%s',
            resolved_instance_key,
            route_key,
            result.get('detail') or result.get('message'),
        )
        return
    not_ok = (
        result.get('ok') is False
        or status_value in ('failed', 'error')
        or result.get('message') == 'delivery_failed'
    )
    if not_ok:
        logger.warning(
            'endpoint=webhook_chatwoot background_delivery_failed instance_key=%s route_key=%s status=%s detail=%s',
            resolved_instance_key,
            route_key,
            status_value,
            result.get('detail') or result.get('message'),
        )


def _chatwoot_delivery_key(instance_key: str, route_key: Optional[str], payload: dict[str, Any]) -> str:
    """Return a stable idempotency key for one exact Chatwoot callback."""
    if payload.get('event') == 'message_created':
        message_id = payload.get('id') or (payload.get('message') or {}).get('id')
        conversation_id = (payload.get('conversation') or {}).get('id') or payload.get('conversation_id')
        if message_id and conversation_id:
            return hashlib.sha256(f'{instance_key}:{route_key or ""}:send:{conversation_id}:{message_id}'.encode()).hexdigest()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    return hashlib.sha256(f"{instance_key}:{route_key or ''}:{digest}".encode("utf-8")).hexdigest()


def _persist_chatwoot_delivery(
    db: Session,
    *,
    instance_key: str,
    platform_key: str,
    route_key: Optional[str],
    payload: dict[str, Any],
) -> str:
    """Durably queue a webhook before returning HTTP 200 to Chatwoot."""
    delivery_key = _chatwoot_delivery_key(instance_key, route_key, payload)
    if platform_key in CONFIRMED_DELIVERY_PLATFORMS and payload.get('event') == 'message_created' and (payload.get('id') or (payload.get('message') or {}).get('id')):
        message_id = str(payload.get('id') or (payload.get('message') or {}).get('id') or '')
        conversation_id = str((payload.get('conversation') or {}).get('id') or payload.get('conversation_id') or '')
        # Compatibility with already stored full-payload keys; never replay old
        # failed jobs just because the upgraded worker now has safer retries.
        existing = next((candidate for candidate in db.query(ChatwootWebhookDelivery).filter_by(instance_key=instance_key, platform_key=platform_key, route_key=route_key).all()
                         if candidate.payload_json.get('event') == 'message_created'
                         and str(candidate.payload_json.get('id') or (candidate.payload_json.get('message') or {}).get('id') or '') == message_id
                         and str((candidate.payload_json.get('conversation') or {}).get('id') or candidate.payload_json.get('conversation_id') or '') == conversation_id), None)
        if existing is not None:
            if (existing.payload_json or {}).get('_wootify_cancelled'):
                return str(existing.id)
            request_id = str(payload.get('retry_request_id') or '')
            consumed = set((existing.payload_json or {}).get('_wootify_consumed_retry_ids') or [])
            if existing.status == 'failed' and payload.get('wootify_retry') is True and request_id and request_id not in consumed:
                metadata = {key: value for key, value in (existing.payload_json or {}).items() if key.startswith('_wootify_failure_note')}
                if request_id:
                    consumed.add(request_id)
                metadata['_wootify_consumed_retry_ids'] = sorted(consumed)
                existing.payload_json = {**payload, **metadata}
                existing.status = 'pending'
                existing.attempts = 0
                existing.next_attempt_at = dt.datetime.utcnow()
                existing.last_error = None
                db.commit()
            elif request_id and request_id not in consumed and payload.get('wootify_retry') is True:
                # Consume clicks received while a job is already pending too;
                # delayed redelivery of that webhook cannot refill its budget.
                existing.payload_json = {**(existing.payload_json or {}), '_wootify_consumed_retry_ids': sorted(consumed | {request_id})}
                db.commit()
            return str(existing.id)
    if platform_key in CONFIRMED_DELIVERY_PLATFORMS and payload.get('wootify_retry') is True and payload.get('retry_request_id'):
        payload = {**payload, '_wootify_consumed_retry_ids': [str(payload['retry_request_id'])]}
    row = ChatwootWebhookDelivery(
        delivery_key=delivery_key,
        instance_key=instance_key,
        platform_key=platform_key,
        route_key=route_key,
        payload_json=payload,
        status="pending",
        attempts=0,
        next_attempt_at=dt.datetime.utcnow(),
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return str(row.id)
    except IntegrityError:
        db.rollback()
        existing = (
            db.query(ChatwootWebhookDelivery)
            .filter(ChatwootWebhookDelivery.delivery_key == delivery_key)
            .one()
        )
        if (existing.payload_json or {}).get('_wootify_cancelled'):
            return str(existing.id)
        # A deliberate Chatwoot retry should re-arm a terminal failure.
        request_id = str(payload.get('retry_request_id') or '')
        consumed = set((existing.payload_json or {}).get('_wootify_consumed_retry_ids') or [])
        if existing.status == "failed" and (platform_key not in CONFIRMED_DELIVERY_PLATFORMS or (payload.get('wootify_retry') is True and request_id and request_id not in consumed)):
            if platform_key in CONFIRMED_DELIVERY_PLATFORMS:
                if request_id:
                    consumed.add(request_id)
                metadata = {key: value for key, value in (existing.payload_json or {}).items() if key.startswith('_wootify_failure_note')}
                existing.payload_json = {**payload, **metadata, '_wootify_consumed_retry_ids': sorted(consumed)}
            existing.status = "pending"
            existing.next_attempt_at = dt.datetime.utcnow()
            existing.last_error = None
            existing.attempts = 0
            db.commit()
        return str(existing.id)


def _complete_chatwoot_delivery(delivery_id: str) -> None:
    with SessionLocal() as db:
        row = db.get(ChatwootWebhookDelivery, str(delivery_id))
        if row is not None:
            db.delete(row)
            db.commit()


def _fail_chatwoot_delivery(delivery_id: str, error: str, *, terminal: bool = False, retry_after_seconds: Optional[int] = None) -> None:
    with SessionLocal() as db:
        row = db.get(ChatwootWebhookDelivery, str(delivery_id))
        if row is None:
            return
        row.attempts = int(row.attempts or 0) + 1
        row.last_error = str(error)[:1000]
        if terminal or row.attempts >= _WEBHOOK_DELIVERY_MAX_ATTEMPTS:
            row.status = "failed"
            row.next_attempt_at = None
        else:
            delay = min(2 ** min(row.attempts, 8), _WEBHOOK_DELIVERY_RETRY_MAX_SECONDS)
            if isinstance(retry_after_seconds, int) and retry_after_seconds > 0:
                delay = max(delay, retry_after_seconds)
            row.status = "pending"
            row.next_attempt_at = dt.datetime.utcnow() + dt.timedelta(seconds=delay)
        db.commit()


def _delivery_result_failed(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    return bool(
        result.get("ok") is False
        or result.get("status") in ("failed", "error")
        or result.get("message") == "delivery_failed"
    )


async def _deliver_chatwoot_webhook_background(
    platform_key: str,
    resolved_instance_key: str,
    payload: dict[str, Any],
    *,
    route_key: Optional[str],
    delivery_id: str,
) -> None:
    """Deliver one durably queued Chatwoot webhook to its platform."""
    db = SessionLocal()
    try:
        queued = db.get(ChatwootWebhookDelivery, str(delivery_id))
        if queued is None or queued.status != 'pending':
            return
        payload = {**dict(queued.payload_json or {}), '_wootify_delivery_id': delivery_id}
        db.commit()
        if platform_key == 'bale_enterprise':
            result = await enterprise.receive_chatwoot_webhook(db, resolved_instance_key, payload)
        elif platform_key == 'telegram_enterprise':
            result = await enterprise_telegram.receive_chatwoot_webhook(db, resolved_instance_key, payload)
        elif platform_key in ('bale_pv_enterprise', 'eitaa_pv_enterprise', 'instagram_pv_enterprise'):
            result = await chatwoot_bridge.handle_chatwoot_webhook(db, resolved_instance_key, payload)
        else:
            result = await bridge.receive_chatwoot_webhook(db, resolved_instance_key, payload)
        logger.info(
            'endpoint=webhook_chatwoot background_delivery_result instance_key=%s route_key=%s event=%s message_id=%s conversation_id=%s message_type=%s ok=%s ignored=%s reason=%s',
            resolved_instance_key,
            route_key,
            payload.get('event'),
            payload.get('id') or (payload.get('message') or {}).get('id'),
            (payload.get('conversation') or {}).get('id') or payload.get('conversation_id'),
            payload.get('message_type') or (payload.get('message') or {}).get('message_type'),
            result.get('ok') if isinstance(result, dict) else None,
            result.get('ignored') if isinstance(result, dict) else None,
            result.get('reason') if isinstance(result, dict) else None,
        )
        _log_delivery_result(resolved_instance_key, route_key, result)
        if _delivery_result_failed(result):
            await asyncio.to_thread(
                _fail_chatwoot_delivery,
                delivery_id,
                str(result.get('detail') or result.get('message') or 'delivery_failed'),
                terminal=result.get('retryable') is not True,
                retry_after_seconds=result.get('retry_after_seconds'),
            )
        else:
            await asyncio.to_thread(_complete_chatwoot_delivery, delivery_id)
    except asyncio.CancelledError:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.exception(
            'endpoint=webhook_chatwoot background_delivery_failed instance_key=%s route_key=%s error=%s',
            resolved_instance_key,
            route_key,
            str(exc),
        )
        await asyncio.to_thread(_fail_chatwoot_delivery, delivery_id, f'{type(exc).__name__}: {exc}')
    finally:
        try:
            if db.in_transaction():
                db.rollback()
        finally:
            db.close()


async def _deliver_chatwoot_webhook_guarded(
    platform_key: str,
    resolved_instance_key: str,
    payload: dict[str, Any],
    *,
    route_key: Optional[str],
    delivery_id: str,
) -> None:
    """Wrap background delivery with the semaphore, timeout, and per-conversation lock."""
    lock_key = _chatwoot_delivery_lock_key(resolved_instance_key, payload)
    async with _webhook_delivery_semaphore:
        lock = _get_webhook_delivery_lock(lock_key)
        async with lock:
            try:
                await asyncio.wait_for(
                    _deliver_chatwoot_webhook_background(
                        platform_key,
                        resolved_instance_key,
                        payload,
                        route_key=route_key,
                        delivery_id=delivery_id,
                    ),
                    timeout=_WEBHOOK_DELIVERY_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                # Hung transfer hit the delivery timeout; log as a delivery
                # failure (wait_for already cancelled the inner task).
                logger.warning(
                    'endpoint=webhook_chatwoot background_delivery_failed instance_key=%s route_key=%s error=delivery_timeout',
                    resolved_instance_key,
                    route_key,
                )
                confirmed = False
                retryable = platform_key not in CONFIRMED_DELIVERY_PLATFORMS
                if platform_key in ('eitaa_pv_enterprise', 'bale_pv_enterprise'):
                    try:
                        with SessionLocal() as notification_db:
                            instance, cfg, client = chatwoot_bridge._chatwoot_client_for_instance(notification_db, resolved_instance_key)
                            queued = notification_db.get(ChatwootWebhookDelivery, str(delivery_id))
                            notification_payload = {**dict(queued.payload_json if queued else payload), '_wootify_instance_key': resolved_instance_key}

                            async def report_timeout() -> None:
                                nonlocal retryable
                                if platform_key in CONFIRMED_DELIVERY_PLATFORMS:
                                    receipt = chatwoot_bridge._bale_outbound.mapping(notification_db, instance, notification_payload)
                                    retryable = receipt is None or not chatwoot_bridge._bale_outbound.state(receipt).get('inflight')
                                await chatwoot_bridge._notify_delivery_failure(
                                    client, int(cfg['account_id']), notification_payload, None,
                                    RuntimeError('delivery_timeout: platform send confirmation was not completed'),
                                    platform_type=platform_key, db=notification_db, retryable=retryable)

                            if platform_key in CONFIRMED_DELIVERY_PLATFORMS:
                                confirmed = await chatwoot_bridge._bale_outbound.report_failure_or_confirm(
                                    notification_db, instance, client, cfg, notification_payload, report_timeout)
                            else:
                                await report_timeout()
                    except Exception:
                        # Durable terminal metadata prevents an ambiguous send
                        # being repeated; retry only its failed reporting.
                        retryable = True
                        logger.exception('platform_delivery_timeout_notification_failed instance=%s', resolved_instance_key)
                if confirmed:
                    await asyncio.to_thread(_complete_chatwoot_delivery, delivery_id)
                else:
                    await asyncio.to_thread(_fail_chatwoot_delivery, delivery_id, 'delivery_timeout', terminal=not retryable)
            finally:
                _release_webhook_delivery_lock(lock_key, lock)


def _schedule_chatwoot_delivery(
    *,
    delivery_id: str,
    platform_key: str,
    instance_key: str,
    payload: dict[str, Any],
    route_key: Optional[str],
) -> None:
    """Schedule a queued delivery once per process."""
    if delivery_id in _webhook_delivery_active_ids:
        return
    _webhook_delivery_active_ids.add(delivery_id)
    task = asyncio.create_task(
        _deliver_chatwoot_webhook_guarded(
            platform_key,
            instance_key,
            payload,
            route_key=route_key,
            delivery_id=delivery_id,
        )
    )
    _webhook_delivery_tasks.add(task)

    def completed(done: asyncio.Task) -> None:
        _webhook_delivery_tasks.discard(done)
        _webhook_delivery_active_ids.discard(delivery_id)

    task.add_done_callback(completed)


def _load_due_chatwoot_deliveries() -> list[dict[str, Any]]:
    now = dt.datetime.utcnow()
    with SessionLocal() as db:
        rows = (
            db.query(ChatwootWebhookDelivery)
            .filter(
                ChatwootWebhookDelivery.status == 'pending',
                (ChatwootWebhookDelivery.next_attempt_at.is_(None))
                | (ChatwootWebhookDelivery.next_attempt_at <= now),
            )
            .order_by(ChatwootWebhookDelivery.created_at.asc())
            .limit(100)
            .all()
        )
        return [
            {
                'id': str(row.id),
                'platform_key': str(row.platform_key),
                'instance_key': str(row.instance_key),
                'payload': dict(row.payload_json or {}),
                'route_key': row.route_key,
            }
            for row in rows
        ]


async def _run_chatwoot_delivery_recovery() -> None:
    assert _webhook_delivery_recovery_stop is not None
    while not _webhook_delivery_recovery_stop.is_set():
        try:
            rows = await asyncio.to_thread(_load_due_chatwoot_deliveries)
            for row in rows:
                _schedule_chatwoot_delivery(
                    delivery_id=row['id'],
                    platform_key=row['platform_key'],
                    instance_key=row['instance_key'],
                    payload=row['payload'],
                    route_key=row['route_key'],
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('chatwoot webhook delivery recovery scan failed')
        try:
            await asyncio.wait_for(
                _webhook_delivery_recovery_stop.wait(),
                timeout=_WEBHOOK_DELIVERY_RECOVERY_INTERVAL_SECONDS,
            )
        except asyncio.TimeoutError:
            pass


async def start_chatwoot_delivery_recovery() -> None:
    global _webhook_delivery_recovery_stop, _webhook_delivery_recovery_task
    if _webhook_delivery_recovery_task and not _webhook_delivery_recovery_task.done():
        return
    _webhook_delivery_recovery_stop = asyncio.Event()
    _webhook_delivery_recovery_task = asyncio.create_task(_run_chatwoot_delivery_recovery())


async def stop_chatwoot_delivery_recovery() -> None:
    global _webhook_delivery_recovery_task
    if _webhook_delivery_recovery_stop is not None:
        _webhook_delivery_recovery_stop.set()
    if _webhook_delivery_recovery_task is not None:
        await _webhook_delivery_recovery_task
    _webhook_delivery_recovery_task = None


async def _handle_chatwoot_webhook(
    db: Session,
    instance_key: str,
    payload: dict[str, Any],
    *,
    route_key: Optional[str],
) -> GenericMessageResponse:
    """Shared Chatwoot webhook handler.

    Resolves the target instance synchronously (fast, local), then acknowledges
    Chatwoot immediately and performs the actual platform delivery in a
    background task so slow Bale/media transfers cannot trip Chatwoot's
    webhook timeout or cause webhook retries/duplicates.
    """
    try:
        runtime = _resolve_chatwoot_webhook_runtime(db, instance_key, payload)
        inbox_id, inbox_name = _extract_chatwoot_webhook_inbox(payload)
        logger.info(
            'endpoint=webhook_chatwoot received instance_key=%s event=%s message_id=%s conversation_id=%s message_type=%s inbox_id=%s',
            instance_key,
            payload.get('event'),
            payload.get('id') or (payload.get('message') or {}).get('id'),
            (payload.get('conversation') or {}).get('id') or payload.get('conversation_id'),
            payload.get('message_type') or (payload.get('message') or {}).get('message_type'),
            inbox_id,
        )
        # Chatwoot account webhooks are account-wide.  Every configured
        # Wootify callback therefore receives every event for that account;
        # the callback URL alone is not proof that the event belongs to its
        # instance.  Do not let a message from one inbox be sent/deleted by
        # the authenticated account of another instance.
        if (
            (inbox_id or inbox_name)
            and not _instance_matches_chatwoot_inbox(
                runtime,
                inbox_id=inbox_id,
                inbox_name=inbox_name,
            )
        ):
            logger.info(
                'chatwoot webhook ignored for non-owning inbox instance_key=%s inbox_id=%s inbox_name=%s',
                instance_key,
                inbox_id,
                inbox_name,
            )
            return GenericMessageResponse(
                message='ignored',
                detail='webhook inbox is not assigned to this instance',
                status='ignored',
            )
        resolved_instance_key = runtime.instance.instance_key
        # Commit a durable queue row before acknowledging Chatwoot.  If the
        # worker exits after the HTTP 200 but before delivery, startup recovery
        # schedules this exact payload again.
        delivery_id = _persist_chatwoot_delivery(
            db,
            instance_key=resolved_instance_key,
            platform_key=runtime.platform_type.key,
            route_key=route_key,
            payload=payload,
        )
        _schedule_chatwoot_delivery(
            delivery_id=delivery_id,
            platform_key=runtime.platform_type.key,
            instance_key=resolved_instance_key,
            payload=payload,
            route_key=route_key,
        )
        return GenericMessageResponse(
            message='accepted',
            detail='delivery scheduled in background',
            status='queued',
        )
    except HTTPException:
        raise
    except ValueError as exc:
        detail = str(exc)
        # Only return 404 for genuine "instance not found" errors;
        # everything else is a validation / configuration problem → 400
        if 'instance not found' in detail.lower():
            status_code = 404
        else:
            status_code = 400
        _raise_http_error(
            status_code=status_code,
            detail=detail,
            endpoint='webhook_chatwoot',
            exc=exc,
            instance_key=instance_key,
        )
    except RuntimeError as exc:
        # Delivery runs in a background task now, so delivery failures can no
        # longer propagate here; this branch only covers RuntimeErrors raised
        # during instance/payload resolution (before the task is scheduled).
        logger.warning(
            'endpoint=webhook_chatwoot status=200 detail=delivery_failed instance_key=%s route_key=%s error=%s',
            instance_key,
            route_key,
            str(exc),
        )
        return GenericMessageResponse(
            message='delivery_failed',
            detail=str(exc),
            status='failed',
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='webhook_chatwoot',
            exc=exc,
            instance_key=instance_key,
            route_key=route_key,
        )

@router.post('/simulate/platform/{instance_key}', response_model=GenericMessageResponse)
async def simulate_platform_event(instance_key: str, payload: SimulatePlatformEventRequest, db: Session = Depends(get_db)):
    """Simulate platform event."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        event = {
            'chat_id': payload.chat_id,
            'from_name': payload.from_name,
            'text': payload.text,
            'platform_message_id': payload.platform_message_id,
            'parent_platform_message_id': payload.parent_platform_message_id,
            'attachments': [],
        }

        for item in payload.attachments:
            raw = base64.b64decode(item.content_base64.encode())
            event['attachments'].append(
                {
                    'filename': item.filename,
                    'content': raw,
                    'content_type': item.content_type,
                }
            )

        if runtime.platform_type.key in ('bale_pv_enterprise', 'eitaa_pv_enterprise', 'instagram_pv_enterprise'):
            result = await chatwoot_bridge.ingest_platform_event(db, instance_key, event)
        else:
            result = await bridge.ingest_platform_event(db, instance_key, event)
        return GenericMessageResponse(
            message=str(result.get('message') or 'ok'),
            detail=result.get('detail'),
            status=result.get('status'),
        )
    except binascii.Error as exc:
        _raise_http_error(
            status_code=400,
            detail='invalid simulated attachment payload',
            endpoint='simulate_platform_event',
            exc=exc,
            instance_key=instance_key,
        )
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='simulate_platform_event',
            exc=exc,
            instance_key=instance_key,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='simulate_platform_event',
            exc=exc,
            instance_key=instance_key,
        )


def _require_instance_runtime(db: Session, instance_key: str):
    """Require instance runtime."""
    runtime = instances.get_runtime_instance(db, instance_key)
    if not runtime:
        _raise_http_error(
            status_code=404,
            detail='instance not found',
            endpoint='_require_instance_runtime',
            instance_key=instance_key,
        )
    return runtime


def _resolve_chatwoot_webhook_runtime(db: Session, instance_key: str, payload: dict[str, Any]):
    """Resolve a Chatwoot webhook runtime, including stale callback-url fallbacks."""
    runtime = instances.get_runtime_instance(db, instance_key)
    if runtime:
        return runtime

    inbox_id, inbox_name = _extract_chatwoot_webhook_inbox(payload)
    matches: list[str] = []
    for row in instances.list_instances(db):
        if _instance_matches_chatwoot_inbox(row, inbox_id=inbox_id, inbox_name=inbox_name):
            matches.append(row.instance_key)

    unique_matches = list(dict.fromkeys(matches))
    if len(unique_matches) == 1:
        resolved_key = unique_matches[0]
        runtime = instances.get_runtime_instance(db, resolved_key)
        if runtime is not None:
            logger.warning(
                'chatwoot webhook resolved by inbox mapping requested_instance_key=%s resolved_instance_key=%s inbox_id=%s inbox_name=%s',
                instance_key,
                resolved_key,
                inbox_id,
                inbox_name,
            )
            return runtime

    if len(unique_matches) > 1:
        logger.warning(
            'chatwoot webhook runtime ambiguous requested_instance_key=%s inbox_id=%s inbox_name=%s matches=%s',
            instance_key,
            inbox_id,
            inbox_name,
            ','.join(unique_matches),
        )

    _raise_http_error(
        status_code=404,
        detail='instance not found',
        endpoint='_resolve_chatwoot_webhook_runtime',
        instance_key=instance_key,
        inbox_id=inbox_id,
        inbox_name=inbox_name,
    )


def _extract_chatwoot_webhook_inbox(payload: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Extract inbox id/name candidates from a Chatwoot webhook payload."""
    conversation = payload.get('conversation') if isinstance(payload.get('conversation'), dict) else {}
    inbox = payload.get('inbox') if isinstance(payload.get('inbox'), dict) else {}
    conversation_meta = conversation.get('meta') if isinstance(conversation.get('meta'), dict) else {}
    meta_inbox = conversation_meta.get('inbox') if isinstance(conversation_meta.get('inbox'), dict) else {}

    inbox_id = _normalize_optional_string(
        conversation.get('inbox_id')
        or payload.get('inbox_id')
        or inbox.get('id')
        or meta_inbox.get('id')
    )
    inbox_name = _normalize_optional_string(
        conversation.get('inbox_name')
        or inbox.get('name')
        or meta_inbox.get('name')
    )
    return inbox_id, inbox_name


def _instance_matches_chatwoot_inbox(
    row: Any,
    *,
    inbox_id: Optional[str],
    inbox_name: Optional[str],
) -> bool:
    """Check whether an instance references a Chatwoot inbox id or name."""
    chatwoot_value = getattr(row, 'chatwoot', None)
    platform_metadata_value = getattr(row, 'platform_metadata', None)
    chatwoot = chatwoot_value if isinstance(chatwoot_value, dict) else {}
    if chatwoot.get('lab_detached_inbox_id') and not chatwoot.get('inbox_id'):
        return False
    platform_metadata = (
        platform_metadata_value if isinstance(platform_metadata_value, dict) else {}
    )
    configured_pairs = [
        (
            _normalize_optional_string(chatwoot.get('inbox_id')),
            _normalize_optional_string(chatwoot.get('inbox_name')),
        ),
        (
            _normalize_optional_string(platform_metadata.get('enterprise_customer_service_inbox_id')),
            _normalize_optional_string(platform_metadata.get('enterprise_customer_service_inbox_name')),
        ),
        (
            _normalize_optional_string(platform_metadata.get('enterprise_sales_inbox_id')),
            _normalize_optional_string(platform_metadata.get('enterprise_sales_inbox_name')),
        ),
    ]

    # Add dynamic telegram_enterprise routes
    routes = platform_metadata.get('enterprise_routes') or []
    if isinstance(routes, list):
        for route in routes:
            if isinstance(route, dict):
                configured_pairs.append((
                    _normalize_optional_string(route.get('inbox_id')),
                    _normalize_optional_string(route.get('inbox_name')),
                ))

    normalized_inbox_name = str(inbox_name or '').strip().casefold() or None
    for configured_id, configured_name in configured_pairs:
        if inbox_id and configured_id and configured_id == inbox_id:
            return True
        if normalized_inbox_name and configured_name and configured_name.casefold() == normalized_inbox_name:
            return True
    return False


def _normalize_optional_string(value: Any) -> Optional[str]:
    """Normalize optional scalar values into trimmed strings."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _conv_to_response(row) -> ConversationResponse:
    """Conv to response."""
    return ConversationResponse(
        id=row.id,
        instance_id=row.instance_id,
        platform_conversation_id=row.platform_conversation_id,
        chatwoot_conversation_id=row.chatwoot_conversation_id,
        chatwoot_contact_id=row.chatwoot_contact_id,
        chatwoot_inbox_id=row.chatwoot_inbox_id,
        is_active=bool(getattr(row, 'is_active', True)),
        last_activity_at=row.last_activity_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _msg_to_response(row) -> MessageMappingResponse:
    """Msg to response."""
    return MessageMappingResponse(
        id=row.id,
        conversation_id=row.conversation_id,
        direction=row.direction.value,
        chatwoot_message_id=row.chatwoot_message_id,
        platform_message_id=row.platform_message_id,
        chatwoot_parent_message_id=row.chatwoot_parent_message_id,
        platform_parent_message_id=row.platform_parent_message_id,
        message_kind=row.message_kind.value,
        status=row.status.value,
        error_code=row.error_code,
        error_detail=row.error_detail,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _enterprise_asset_to_response(row) -> EnterpriseDocumentAssetResponse:
    """Convert an enterprise asset row to its response schema."""
    return EnterpriseDocumentAssetResponse(
        id=row.id,
        asset_type=row.asset_type.value,
        display_name=row.display_name,
        link_url=str(row.link_url or ''),
        original_filename=row.original_filename,
        content_type=row.content_type,
        size_bytes=int(row.size_bytes or 0),
        sort_order=int(row.sort_order or 0),
        is_active=bool(row.is_active),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _enterprise_session_to_response(row) -> EnterpriseSessionResponse:
    """Convert an enterprise session row to its response schema."""
    user = row.user
    gre_status = getattr(user, 'gre_status', None)
    current_state = getattr(user, 'current_state', None)
    return EnterpriseSessionResponse(
        id=row.id,
        route_key=row.route_key,
        platform_chat_id=user.platform_chat_id,
        display_name=user.display_name,
        phone_number=getattr(user, 'phone_number', None),
        gre_status=gre_status.value if gre_status is not None else None,
        current_state=current_state.value if hasattr(current_state, 'value') else str(current_state or 'root'),
        chatwoot_conversation_id=row.chatwoot_conversation_id,
        chatwoot_contact_id=row.chatwoot_contact_id,
        chatwoot_inbox_id=row.chatwoot_inbox_id,
        status=row.status.value,
        user_present=bool(row.user_present),
        accepted_notice_sent=bool(row.accepted_notice_sent),
        unread_notice_sent=bool(row.unread_notice_sent),
        unread_count=int(row.unread_count or 0),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _enterprise_manual_group_to_response(row) -> EnterpriseManualGroupResponse:
    """Convert an enterprise manual group row to its response schema."""
    return EnterpriseManualGroupResponse(
        id=row.id,
        name=row.name,
        sort_order=int(row.sort_order or 0),
        is_active=bool(row.is_active),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get('/instances/{instance_key}/conversations', response_model=ConversationListResponse)
def list_instance_conversations(
    instance_key: str,
    q: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    include: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """List instance conversations."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        include_messages = include is not None and 'messages' in {
            part.strip().lower() for part in include.split(',')
        }
        rows = ConversationRepository(db).list_by_instance(
            runtime.instance.id,
            limit=limit,
            offset=offset,
            include_messages=include_messages,
        )
        if q:
            needle = q.strip().lower()
            rows = [
                row
                for row in rows
                if needle in row.platform_conversation_id.lower() or needle in row.chatwoot_conversation_id.lower()
            ]
        return ConversationListResponse(items=[_conv_to_response(item) for item in rows])
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='list_instance_conversations',
            exc=exc,
            instance_key=instance_key,
        )


@router.get('/instances/{instance_key}/enterprise/manuals', response_model=EnterpriseDocumentListResponse)
def list_enterprise_manuals(instance_key: str, db: Session = Depends(get_db)):
    """List enterprise manual assets for an instance."""
    try:
        rows = enterprise_documents.list_manuals(db, instance_key)
        return EnterpriseDocumentListResponse(items=[_enterprise_asset_to_response(item) for item in rows])
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='list_enterprise_manuals', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_enterprise_manuals', exc=exc, instance_key=instance_key)


@router.post('/instances/{instance_key}/enterprise/manuals', response_model=EnterpriseDocumentAssetResponse, status_code=status.HTTP_201_CREATED)
async def upload_enterprise_manual(
    instance_key: str,
    display_name: str = Form(...),
    link_url: Optional[str] = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Upload an enterprise manual asset."""
    try:
        row = await enterprise_documents.upload_manual(
            db,
            instance_key,
            display_name=display_name,
            link_url=link_url,
            upload=file,
        )
        return _enterprise_asset_to_response(row)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='upload_enterprise_manual', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='upload_enterprise_manual', exc=exc, instance_key=instance_key)


@router.delete('/instances/{instance_key}/enterprise/manuals/{asset_id}', response_model=GenericMessageResponse)
def delete_enterprise_manual(instance_key: str, asset_id: str, db: Session = Depends(get_db)):
    """Delete an enterprise manual asset."""
    try:
        deleted = enterprise_documents.delete_asset(db, instance_key, asset_id)
        if not deleted:
            _raise_http_error(status_code=404, detail='asset not found', endpoint='delete_enterprise_manual', instance_key=instance_key, asset_id=asset_id)
        return GenericMessageResponse(message='deleted', status='ok')
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='delete_enterprise_manual', exc=exc, instance_key=instance_key, asset_id=asset_id)


@router.patch('/instances/{instance_key}/enterprise/manuals/{asset_id}', response_model=EnterpriseDocumentAssetResponse)
def patch_enterprise_manual(
    instance_key: str,
    asset_id: str,
    request: EnterpriseDocumentAssetPatchRequest,
    db: Session = Depends(get_db),
):
    """Patch enterprise manual metadata (display name and/or link URL)."""
    try:
        row = enterprise_documents.update_manual_metadata(
            db,
            instance_key,
            asset_id,
            display_name=request.display_name,
            link_url=request.link_url,
        )
        if not row:
            _raise_http_error(
                status_code=404,
                detail='asset not found',
                endpoint='patch_enterprise_manual',
                instance_key=instance_key,
                asset_id=asset_id,
            )
        return _enterprise_asset_to_response(row)
    except HTTPException:
        raise
    except ValueError as exc:
        _raise_http_error(
            status_code=400,
            detail=str(exc),
            endpoint='patch_enterprise_manual',
            exc=exc,
            instance_key=instance_key,
            asset_id=asset_id,
        )
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='patch_enterprise_manual',
            exc=exc,
            instance_key=instance_key,
            asset_id=asset_id,
        )


@router.get('/instances/{instance_key}/enterprise/catalog', response_model=EnterpriseCatalogResponse)
def get_enterprise_catalog(instance_key: str, db: Session = Depends(get_db)):
    """Get the active enterprise catalog asset."""
    try:
        row = enterprise_documents.get_catalog(db, instance_key)
        return EnterpriseCatalogResponse(item=_enterprise_asset_to_response(row) if row else None)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='get_enterprise_catalog', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='get_enterprise_catalog', exc=exc, instance_key=instance_key)


@router.put('/instances/{instance_key}/enterprise/catalog', response_model=EnterpriseDocumentAssetResponse)
async def replace_enterprise_catalog(
    instance_key: str,
    display_name: Optional[str] = Form(None),
    link_url: str = Form(...),
    file: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
):
    """Replace the enterprise catalog asset."""
    try:
        row = await enterprise_documents.replace_catalog(
            db,
            instance_key,
            display_name=display_name,
            link_url=link_url,
            upload=file,
        )
        return _enterprise_asset_to_response(row)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='replace_enterprise_catalog', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='replace_enterprise_catalog', exc=exc, instance_key=instance_key)


@router.patch('/instances/{instance_key}/enterprise/catalog', response_model=EnterpriseDocumentAssetResponse)
def patch_enterprise_catalog(
    instance_key: str,
    body: EnterpriseDocumentAssetPatchRequest,
    db: Session = Depends(get_db),
):
    """Update catalog display name and/or link URL without changing file content."""
    try:
        row = enterprise_documents.update_catalog_metadata(
            db,
            instance_key,
            display_name=body.display_name,
            link_url=body.link_url,
        )
        if not row:
            _raise_http_error(status_code=404, detail='catalog not found', endpoint='patch_enterprise_catalog', instance_key=instance_key)
        return _enterprise_asset_to_response(row)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='patch_enterprise_catalog', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='patch_enterprise_catalog', exc=exc, instance_key=instance_key)


@router.delete('/instances/{instance_key}/enterprise/catalog', response_model=GenericMessageResponse)
def delete_enterprise_catalog(instance_key: str, db: Session = Depends(get_db)):
    """Delete the active enterprise catalog asset."""
    try:
        row = enterprise_documents.get_catalog(db, instance_key)
        if not row:
            _raise_http_error(status_code=404, detail='asset not found', endpoint='delete_enterprise_catalog', instance_key=instance_key)
        enterprise_documents.delete_asset(db, instance_key, row.id)
        return GenericMessageResponse(message='deleted', status='ok')
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='delete_enterprise_catalog', exc=exc, instance_key=instance_key)


@router.get('/instances/{instance_key}/enterprise/manual-groups', response_model=EnterpriseManualGroupListResponse)
def list_enterprise_manual_groups(instance_key: str, db: Session = Depends(get_db)):
    """List manual groups for an instance."""
    try:
        rows = enterprise_manual_groups.list_groups(db, instance_key)
        return EnterpriseManualGroupListResponse(items=[_enterprise_manual_group_to_response(item) for item in rows])
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='list_enterprise_manual_groups', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_enterprise_manual_groups', exc=exc, instance_key=instance_key)


@router.post('/instances/{instance_key}/enterprise/manual-groups', response_model=EnterpriseManualGroupResponse, status_code=status.HTTP_201_CREATED)
def create_enterprise_manual_group(
    instance_key: str,
    request: EnterpriseManualGroupCreateRequest,
    db: Session = Depends(get_db),
):
    """Create a new manual group for an instance."""
    try:
        row = enterprise_manual_groups.create_group(db, instance_key, request.name)
        return _enterprise_manual_group_to_response(row)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='create_enterprise_manual_group', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='create_enterprise_manual_group', exc=exc, instance_key=instance_key)


@router.put('/instances/{instance_key}/enterprise/manual-groups/{group_id}', response_model=EnterpriseManualGroupResponse)
def update_enterprise_manual_group(
    instance_key: str,
    group_id: str,
    request: EnterpriseManualGroupUpdateRequest,
    db: Session = Depends(get_db),
):
    """Update a manual group (rename)."""
    try:
        row = enterprise_manual_groups.rename_group(db, instance_key, group_id, request.name)
        return _enterprise_manual_group_to_response(row)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='update_enterprise_manual_group', exc=exc, instance_key=instance_key, group_id=group_id)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='update_enterprise_manual_group', exc=exc, instance_key=instance_key, group_id=group_id)


@router.delete('/instances/{instance_key}/enterprise/manual-groups/{group_id}', response_model=GenericMessageResponse)
def delete_enterprise_manual_group(instance_key: str, group_id: str, db: Session = Depends(get_db)):
    """Delete a manual group."""
    try:
        deleted = enterprise_manual_groups.delete_group(db, instance_key, group_id)
        if not deleted:
            _raise_http_error(status_code=404, detail='group not found', endpoint='delete_enterprise_manual_group', instance_key=instance_key, group_id=group_id)
        return GenericMessageResponse(message='deleted', status='ok')
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='delete_enterprise_manual_group', exc=exc, instance_key=instance_key, group_id=group_id)


@router.get('/instances/{instance_key}/enterprise/manual-groups/{group_id}/manuals', response_model=EnterpriseManualGroupManualsResponse)
def list_enterprise_manual_group_manuals(instance_key: str, group_id: str, db: Session = Depends(get_db)):
    """List manuals assigned to a group."""
    try:
        rows = enterprise_manual_groups.list_group_manuals(db, instance_key, group_id)
        return EnterpriseManualGroupManualsResponse(items=[_enterprise_asset_to_response(item) for item in rows])
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='list_enterprise_manual_group_manuals', exc=exc, instance_key=instance_key, group_id=group_id)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_enterprise_manual_group_manuals', exc=exc, instance_key=instance_key, group_id=group_id)


@router.get('/instances/{instance_key}/enterprise/manual-groups-with-manuals', response_model=EnterpriseManualGroupsWithManualsResponse)
def list_enterprise_manual_groups_with_manuals(instance_key: str, db: Session = Depends(get_db)):
    """List all manual groups for an instance with their manuals in a single batch."""
    try:
        payload = enterprise_manual_groups.list_groups_with_manuals(db, instance_key)
        groups = []
        for group in payload['groups']:
            groups.append(EnterpriseManualGroupWithManualsResponse(
                id=group['id'],
                name=group['name'],
                sort_order=group['sort_order'],
                is_active=group['is_active'],
                created_at=group['created_at'],
                updated_at=group['updated_at'],
                manuals=[_enterprise_asset_to_response(m) for m in group['manuals']],
            ))
        return EnterpriseManualGroupsWithManualsResponse(
            groups=groups,
            manual_group_map=payload['manual_group_map'],
        )
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='list_enterprise_manual_groups_with_manuals', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_enterprise_manual_groups_with_manuals', exc=exc, instance_key=instance_key)


@router.post('/instances/{instance_key}/enterprise/manual-groups/{group_id}/manuals/{asset_id}', response_model=GenericMessageResponse, status_code=status.HTTP_201_CREATED)
def add_manual_to_enterprise_group(
    instance_key: str,
    group_id: str,
    asset_id: str,
    db: Session = Depends(get_db),
):
    """Add a manual to a group."""
    try:
        enterprise_manual_groups.add_manual_to_group(db, instance_key, group_id, asset_id)
        return GenericMessageResponse(message='added', status='ok')
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='add_manual_to_enterprise_group', exc=exc, instance_key=instance_key, group_id=group_id, asset_id=asset_id)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='add_manual_to_enterprise_group', exc=exc, instance_key=instance_key, group_id=group_id, asset_id=asset_id)


@router.delete('/instances/{instance_key}/enterprise/manual-groups/{group_id}/manuals/{asset_id}', response_model=GenericMessageResponse)
def remove_manual_from_enterprise_group(
    instance_key: str,
    group_id: str,
    asset_id: str,
    db: Session = Depends(get_db),
):
    """Remove a manual from a group."""
    try:
        deleted = enterprise_manual_groups.remove_manual_from_group(db, instance_key, group_id, asset_id)
        if not deleted:
            _raise_http_error(status_code=404, detail='assignment not found', endpoint='remove_manual_from_enterprise_group', instance_key=instance_key, group_id=group_id, asset_id=asset_id)
        return GenericMessageResponse(message='removed', status='ok')
    except HTTPException:
        raise
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='remove_manual_from_enterprise_group', exc=exc, instance_key=instance_key, group_id=group_id, asset_id=asset_id)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='remove_manual_from_enterprise_group', exc=exc, instance_key=instance_key, group_id=group_id, asset_id=asset_id)


@router.post('/instances/{instance_key}/enterprise/chatwoot/inboxes/{route_key}', response_model=EnterpriseRouteInboxResponse)
async def create_enterprise_route_inbox(instance_key: str, route_key: str, db: Session = Depends(get_db)):
    """Create or link a route-specific enterprise Chatwoot inbox."""
    try:
        data = await enterprise.create_route_inbox(db, instance_key, route_key)
        return EnterpriseRouteInboxResponse(
            route_key=route_key,
            created=bool(data.get('created')),
            webhook_url=data.get('webhook_url'),
            inbox_id=data.get('inbox_id'),
            inbox=data.get('inbox') if isinstance(data.get('inbox'), dict) else None,
        )
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='create_enterprise_route_inbox', exc=exc, instance_key=instance_key, route_key=route_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='create_enterprise_route_inbox', exc=exc, instance_key=instance_key, route_key=route_key)


@router.get('/instances/{instance_key}/enterprise/sessions', response_model=EnterpriseSessionListResponse)
def list_enterprise_sessions(instance_key: str, db: Session = Depends(get_db)):
    """List enterprise live-chat sessions for an instance."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        if runtime.platform_type.key == 'telegram_enterprise':
            rows = enterprise_telegram.list_sessions(db, instance_key)
        else:
            rows = enterprise.list_sessions(db, instance_key)
        return EnterpriseSessionListResponse(items=[_enterprise_session_to_response(item) for item in rows])
    except HTTPException:
        raise
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='list_enterprise_sessions', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='list_enterprise_sessions', exc=exc, instance_key=instance_key)


@router.get('/instances/{instance_key}/enterprise/sms-sync', response_model=EnterpriseSmsSyncConfigResponse)
def get_enterprise_sms_sync_config(instance_key: str, db: Session = Depends(get_db)):
    """Get dedicated enterprise SMS sync configuration for an instance."""
    try:
        data = enterprise.get_sms_sync_config(db, instance_key)
        return EnterpriseSmsSyncConfigResponse(**data)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='get_enterprise_sms_sync_config', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='get_enterprise_sms_sync_config', exc=exc, instance_key=instance_key)


@router.patch('/instances/{instance_key}/enterprise/sms-sync', response_model=EnterpriseSmsSyncConfigResponse)
def patch_enterprise_sms_sync_config(
    instance_key: str,
    payload: EnterpriseSmsSyncConfigPatchRequest,
    db: Session = Depends(get_db),
):
    """Patch dedicated enterprise SMS sync configuration for an instance."""
    try:
        data = enterprise.update_sms_sync_config(db, instance_key, payload.model_dump(exclude_unset=True))
        return EnterpriseSmsSyncConfigResponse(**data)
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='patch_enterprise_sms_sync_config', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='patch_enterprise_sms_sync_config', exc=exc, instance_key=instance_key)


@router.post('/instances/{instance_key}/enterprise/sms-sync/run', response_model=EnterpriseSmsSyncRunResponse)
async def run_enterprise_sms_sync(instance_key: str, db: Session = Depends(get_db)):
    """Run enterprise SMS sync immediately for an instance."""
    try:
        result = await enterprise.sync_external_sms_messages(db, instance_key)
        return EnterpriseSmsSyncRunResponse(
            message=str(result.get('message') or 'ok'),
            fetched=int(result.get('fetched') or 0),
            delivered=int(result.get('delivered') or 0),
            dropped=int(result.get('dropped') or 0),
            failed=int(result.get('failed') or 0),
            last_id=int(result.get('last_id')) if result.get('last_id') is not None else None,
            detail=result.get('detail'),
        )
    except ValueError as exc:
        _raise_http_error(status_code=400, detail=str(exc), endpoint='run_enterprise_sms_sync', exc=exc, instance_key=instance_key)
    except Exception as exc:
        _raise_http_error(status_code=500, detail='internal server error', endpoint='run_enterprise_sms_sync', exc=exc, instance_key=instance_key)


@router.get('/instances/{instance_key}/conversations/{conversation_id}', response_model=ConversationResponse)
def get_instance_conversation(instance_key: str, conversation_id: str, db: Session = Depends(get_db)):
    """Get instance conversation."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        row = conversations.get_for_instance(db, runtime.instance.id, conversation_id)
        if not row:
            _raise_http_error(
                status_code=404,
                detail='conversation not found',
                endpoint='get_instance_conversation',
                instance_key=instance_key,
                conversation_id=conversation_id,
            )
        return _conv_to_response(row)
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='get_instance_conversation',
            exc=exc,
            instance_key=instance_key,
            conversation_id=conversation_id,
        )


@router.get('/instances/{instance_key}/conversations/{conversation_id}/messages', response_model=MessageMappingListResponse)
def list_conversation_messages(
    instance_key: str,
    conversation_id: str,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    """List conversation messages."""
    try:
        runtime = _require_instance_runtime(db, instance_key)
        row = conversations.get_for_instance(db, runtime.instance.id, conversation_id)
        if not row:
            _raise_http_error(
                status_code=404,
                detail='conversation not found',
                endpoint='list_conversation_messages',
                instance_key=instance_key,
                conversation_id=conversation_id,
            )

        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        mapped = MessageMappingRepository(db).list_by_conversation(row.id, limit=limit, offset=offset)
        return MessageMappingListResponse(items=[_msg_to_response(item) for item in mapped])
    except HTTPException:
        raise
    except Exception as exc:
        _raise_http_error(
            status_code=500,
            detail='internal server error',
            endpoint='list_conversation_messages',
            exc=exc,
            instance_key=instance_key,
            conversation_id=conversation_id,
        )


@router.get('/version')
async def get_version() -> dict[str, str]:
    """Return the current application version from the VERSION file."""
    version_file = PROJECT_ROOT / 'VERSION'
    version = version_file.read_text(encoding='utf-8').strip() if version_file.exists() else 'unknown'
    return {'version': version}


@router.post('/instances/{instance_key}/eitaa-pv/auth/send-code', response_model=GenericMessageResponse)
async def eitaa_pv_send_code(instance_key: str, db: Session = Depends(get_db)):
    """Request an Eitaa Web authentication code for a personal instance."""
    runtime = _require_instance_runtime(db, instance_key)
    if runtime.platform_type.key != 'eitaa_pv_enterprise':
        raise HTTPException(status_code=400, detail='not an eitaa_pv_enterprise instance')
    await eitaa_pv.connect(instance_key, runtime.platform_metadata)
    result = await eitaa_pv.send_auth_code(instance_key)
    return GenericMessageResponse(message='code_sent', detail=f"delivery={result.get('delivery')} timeout={result.get('timeout_seconds')}", status='ok')


@router.post('/instances/{instance_key}/eitaa-pv/auth/validate-code', response_model=GenericMessageResponse)
async def eitaa_pv_validate_code(instance_key: str, payload: dict[str, Any], db: Session = Depends(get_db)):
    """Validate an Eitaa code and start the Wootify platform runtime."""
    runtime = _require_instance_runtime(db, instance_key)
    if runtime.platform_type.key != 'eitaa_pv_enterprise':
        raise HTTPException(status_code=400, detail='not an eitaa_pv_enterprise instance')
    code = str(payload.get('code') or '').strip()
    if not code:
        raise HTTPException(status_code=400, detail='code is required')
    await eitaa_pv.connect(instance_key, runtime.platform_metadata)
    await eitaa_pv.validate_auth_code(instance_key, code)
    await runtime_registry.connect_instance(instance_key, 'eitaa_pv_enterprise', runtime.platform_metadata)
    return GenericMessageResponse(message='authenticated', detail='Eitaa session saved', status='ok')


@router.get('/instances/{instance_key}/eitaa-pv/auth/status', response_model=GenericMessageResponse)
async def eitaa_pv_auth_status(instance_key: str, db: Session = Depends(get_db)):
    """Return the current Eitaa personal-session state."""
    runtime = _require_instance_runtime(db, instance_key)
    if runtime.platform_type.key != 'eitaa_pv_enterprise':
        raise HTTPException(status_code=400, detail='not an eitaa_pv_enterprise instance')
    await eitaa_pv.connect(instance_key, runtime.platform_metadata)
    result = await eitaa_pv.get_connection_state(instance_key)
    return GenericMessageResponse(message=result['detail'], detail=f"phone={result.get('phone_number')}", status='ok')
