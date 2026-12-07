"""Optional, separately authenticated delivery-lab text transport."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import os
from dataclasses import dataclass
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from wootify import runtime_registry
from wootify.application.instances.service import InstanceService
from wootify.application.messaging.bridge import BridgeService
from wootify.application.messaging.chatwoot_webhook import ChatwootWebhookService
from wootify.application.messaging.lab_peer import PeerMessage, add_bale_reaction, ensure_eitaa_peer, read_peer
from wootify.config import settings
from wootify.infrastructure.chatwoot import lab_fault
from wootify.infrastructure.persistence.repositories.conversation_repository import ConversationRepository
from wootify.infrastructure.persistence.session import get_db
from wootify.infrastructure.security.crypto import encryptor

router = APIRouter(prefix="/lab/delivery", tags=["lab-delivery"])
instances = InstanceService()
bridge = BridgeService()
chatwoot_webhooks = ChatwootWebhookService()
PLATFORMS = {"bale_pv_enterprise", "eitaa_pv_enterprise"}
CHANNELS = {"bale_pv_enterprise": "bale", "eitaa_pv_enterprise": "eitaa"}
_role_mutation_lock = asyncio.Lock()


class LabTextRequest(BaseModel):
    sender_key: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    target_key: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    text: str = Field(pattern=r"^\[delivery [a-f0-9-]{36}\]$", min_length=47, max_length=47)


class LabRoleRequest(BaseModel):
    role: Literal["customer", "primary"]
    channel: Literal["bale", "eitaa"]


class LabRoleConflict(ValueError):
    pass


def _blocked() -> None:
    raise HTTPException(status_code=409, detail="lab_delivery_blocked")


def _require_lab_auth(authorization: str) -> None:
    configured = os.getenv("WOOTIFY_LAB_BRIDGE_TOKEN", "")
    supplied = authorization[7:] if authorization.startswith("Bearer ") else ""
    if not configured:
        raise HTTPException(status_code=404, detail="not found")
    if not hmac.compare_digest(supplied, configured):
        raise HTTPException(status_code=401, detail="lab authentication required")


@router.post("/send-text")
async def send_lab_text(
    payload: LabTextRequest,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    _require_lab_auth(authorization)
    if payload.sender_key == payload.target_key:
        _blocked()
    sender = instances.get_runtime_instance(db, payload.sender_key)
    target = instances.get_runtime_instance(db, payload.target_key)
    if not sender or not target or not sender.instance.is_enabled or not target.instance.is_enabled:
        _blocked()
    if sender.platform_type.key not in PLATFORMS or target.platform_type.key != sender.platform_type.key:
        _blocked()
    if sender.chatwoot.get("inbox_id") or not target.chatwoot.get("inbox_id"):
        _blocked()
    try:
        sender_runtime = runtime_registry.registry.get(payload.sender_key) or await runtime_registry.connect_instance(
            payload.sender_key, sender.platform_type.key, sender.platform_metadata,
        )
        target_runtime = runtime_registry.registry.get(payload.target_key) or await runtime_registry.connect_instance(
            payload.target_key, target.platform_type.key, target.platform_metadata,
        )
        peer_id = target_runtime.adapter.get_self_id()
        sender_id = sender_runtime.adapter.get_self_id()
        if not peer_id or not sender_id or str(peer_id) == str(sender_id):
            _blocked()
        await sender_runtime.adapter.send_text(str(peer_id), payload.text, mirror_echo=False)
    except HTTPException:
        raise
    except Exception:
        _blocked()
    return {"status": "accepted", "sender_id": str(sender_id)}


def _save_chatwoot(db: Session, runtime, config: dict) -> None:
    runtime.instance.chatwoot_config_encrypted = encryptor.encrypt_json(config)
    db.add(runtime.instance)
    db.commit()


def _configure_local_chatwoot(config, *, require_existing_server: bool = True) -> None:
    expected_account = int(os.getenv("WOOTIFY_LAB_CHATVAND_ACCOUNT", "0"))
    expected_token = os.getenv("WOOTIFY_LAB_CHATVAND_TOKEN", "")
    expected_url = settings.CHATWOOT_BASE_URL.rstrip("/")
    base_url = str(config.get("base_url") or "").rstrip("/")
    if require_existing_server and (
        (base_url and base_url != expected_url) or config.get("account_id") not in (None, expected_account)
    ):
        raise LabRoleConflict("instance is not bound to the exact local Chatvand server")
    if expected_account < 1 or not expected_token:
        raise ValueError("local Chatvand API access is not configured")
    config.update(base_url=expected_url, account_id=expected_account, api_access_token=expected_token)


def _require_unowned_inbox(db: Session, instance_key: str, inbox_id: int | None) -> None:
    if inbox_id is None:
        return
    for other in instances.list_instances(db):
        if other.instance_key == instance_key:
            continue
        configured = other.chatwoot or {}
        if inbox_id in (configured.get("inbox_id"), configured.get("lab_detached_inbox_id")):
            raise LabRoleConflict("Chatwoot inbox is already retained by another instance")


@router.post("/accounts/{instance_key}/role")
async def set_lab_account_role(
    instance_key: str,
    payload: LabRoleRequest,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
) -> dict[str, str | int | None]:
    _require_lab_auth(authorization)
    async with _role_mutation_lock:
        runtime = instances.get_runtime_instance(db, instance_key)
        if not runtime or runtime.platform_type.key not in PLATFORMS:
            raise HTTPException(status_code=404, detail="personal Bale PV or Eitaa PV instance not found")
        channel = CHANNELS[runtime.platform_type.key]
        if channel != payload.channel:
            raise HTTPException(status_code=404, detail="instance does not belong to this platform")
        config = dict(runtime.chatwoot)
        active_id = config.get("inbox_id")
        retained_id = config.get("lab_detached_inbox_id")
        try:
            if active_id and retained_id and int(active_id) != int(retained_id):
                raise LabRoleConflict("active and retained Chatwoot inboxes disagree")
            if payload.role == "customer":
                if active_id:
                    _configure_local_chatwoot(dict(config))
                if active_id:
                    config["lab_detached_inbox_id"] = int(active_id)
                    config["inbox_id"] = None
                if active_id or config.get("auto_create"):
                    config["auto_create"] = False
                    _save_chatwoot(db, runtime, config)
                return {"status": "ok", "instance_key": instance_key, "channel": channel, "role": "customer", "inbox_id": None}

            if not runtime.instance.is_enabled:
                raise LabRoleConflict("enable and pair the account before connecting an inbox")
            target_id = int(active_id or retained_id) if active_id or retained_id else None
            _configure_local_chatwoot(config, require_existing_server=target_id is not None)
            _require_unowned_inbox(db, instance_key, target_id)
            if not str(config.get("inbox_name") or "").strip() or config.get("inbox_name") == "wootify-inbox":
                config["inbox_name"] = f"Wootify lab: {instance_key}"
            config["inbox_id"] = target_id
            config["auto_create"] = False
            callback_url = f"http://wootify:8000/api/v1/webhooks/chatwoot/{instance_key}"
            provisioned = await bridge.create_chatwoot_inbox(
                db,
                instance_key,
                chatwoot_override=config,
                allow_name_lookup=False,
                require_configured_inbox=target_id is not None,
                persist=False,
                callback_url=callback_url,
            )
            inbox_id = provisioned.get("inbox_id")
            if not inbox_id:
                raise ValueError("Chatwoot inbox provisioning returned no inbox ID")
            inbox_id = int(inbox_id)
            _require_unowned_inbox(db, instance_key, inbox_id)
            config["inbox_id"] = active_id
            config["lab_detached_inbox_id"] = inbox_id if not active_id else None
            _save_chatwoot(db, runtime, config)
            await chatwoot_webhooks.configure(db, instance_key, callback_url=callback_url)
            config["inbox_id"] = inbox_id
            config["lab_detached_inbox_id"] = None
            _save_chatwoot(db, runtime, config)
            return {"status": "ok", "instance_key": instance_key, "channel": channel, "role": "primary", "inbox_id": inbox_id}
        except LabRoleConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail="local Chatvand provisioning failed") from exc


MARKER_PATTERN = r'^\[delivery [a-f0-9-]{36}\]$'
FIXTURE_NAMES = {"lab-audio.ogg", "lab-image.jpg", "lab-video.mp4", "lab-file.pdf",
                 "lab-file.txt", "lab-file.zip", "lab-animation.gif"}


class LabPairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: Literal["bale", "eitaa"]
    sender_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    target_key: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")
    inbox_id: int = Field(gt=0)


class LabObservationRequest(LabPairRequest):
    marker: str = Field(pattern=MARKER_PATTERN)
    direction: Literal["agent", "customer"]


class LabObservation(BaseModel):
    id: str
    media: str | None = None
    reply_to: str | None = None


class LabHistoryResponse(BaseModel):
    matches: list[LabObservation]


class LabActionRequest(LabPairRequest):
    marker: str = Field(pattern=MARKER_PATTERN)
    action: Literal["send", "edit", "delete", "reaction"] = "send"
    reference: str | None = Field(default=None, pattern=MARKER_PATTERN)
    direction: Literal["agent", "customer"] = "customer"
    filename: str | None = Field(default=None, max_length=32)
    media: str | None = Field(default=None, max_length=280_000)


class LabActionResponse(BaseModel):
    status: Literal["accepted"]
    sender_id: str
    message_id: str | None = None


@dataclass(frozen=True)
class LabPair:
    sender_id: str
    target_id: str
    sender_adapter: object
    target_phone: str | None
    target_instance_id: str


async def _inspect_pair(db: Session, payload: LabPairRequest) -> LabPair:
    if payload.sender_key == payload.target_key:
        _blocked()
    sender = instances.get_runtime_instance(db, payload.sender_key)
    target = instances.get_runtime_instance(db, payload.target_key)
    if not sender or not target or not sender.instance.is_enabled or not target.instance.is_enabled:
        _blocked()
    if CHANNELS.get(target.platform_type.key) != payload.channel or sender.platform_type.key != target.platform_type.key:
        _blocked()
    if sender.chatwoot.get("inbox_id") or target.chatwoot.get("inbox_id") != payload.inbox_id:
        _blocked()
    _configure_local_chatwoot(dict(target.chatwoot))
    sender_runtime = runtime_registry.registry.get(payload.sender_key) or await runtime_registry.connect_instance(
        payload.sender_key, sender.platform_type.key, sender.platform_metadata,
    )
    target_runtime = runtime_registry.registry.get(payload.target_key) or await runtime_registry.connect_instance(
        payload.target_key, target.platform_type.key, target.platform_metadata,
    )
    sender_id = str(sender_runtime.adapter.get_self_id() or "")
    target_id = str(target_runtime.adapter.get_self_id() or "")
    if not all(value.isascii() and value.isdigit() and int(value) > 0 for value in (sender_id, target_id)) or sender_id == target_id:
        _blocked()
    return LabPair(
        sender_id, target_id, sender_runtime.adapter, target.platform_metadata.get("eitaa_pv_phone_number"),
        target.instance.id,
    )


async def _peer_matches(payload: LabPairRequest, pair: LabPair, marker: str, direction: str) -> list[PeerMessage]:
    history = await read_peer(payload.channel, payload.sender_key, pair.target_id, pair.sender_id)
    return [message for message in history if message.direction == direction and message.text == marker]


class LabConversationBinding(BaseModel):
    conversation_id: int | None


@router.post("/conversation-binding", response_model=LabConversationBinding)
async def read_lab_conversation_binding(
    payload: LabPairRequest, authorization: str = Header(default=""), db: Session = Depends(get_db),
) -> LabConversationBinding:
    _require_lab_auth(authorization)
    pair = await _inspect_pair(db, payload)
    conversation = ConversationRepository(db).get_by_platform_id(pair.target_instance_id, pair.sender_id)
    if conversation is None:
        return LabConversationBinding(conversation_id=None)
    if str(conversation.chatwoot_inbox_id) != str(payload.inbox_id):
        _blocked()
    value = str(conversation.chatwoot_conversation_id or "")
    return LabConversationBinding(conversation_id=int(value) if value.isascii() and value.isdigit() and int(value) > 0 else None)


@router.post("/peer-inspect", response_model=LabHistoryResponse)
async def inspect_lab_peer(
    payload: LabObservationRequest, authorization: str = Header(default=""), db: Session = Depends(get_db),
) -> LabHistoryResponse:
    _require_lab_auth(authorization)
    try:
        pair = await _inspect_pair(db, payload)
        matches = await _peer_matches(payload, pair, payload.marker, payload.direction)
        return LabHistoryResponse(matches=[
            LabObservation(id=entry.id, media=entry.media, reply_to=entry.reply_to) for entry in matches
        ])
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail="paired customer history unavailable") from exc


@router.post("/message-action", response_model=LabActionResponse)
async def lab_message_action(
    payload: LabActionRequest, authorization: str = Header(default=""), db: Session = Depends(get_db),
) -> LabActionResponse:
    _require_lab_auth(authorization)
    media = None
    if payload.filename is not None or payload.media is not None:
        if payload.action != "send" or payload.filename not in FIXTURE_NAMES or not payload.media:
            raise HTTPException(status_code=400, detail="invalid lab fixture")
        try:
            media = base64.b64decode(payload.media, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(status_code=400, detail="invalid lab fixture") from exc
        if not media or len(media) > 210_000:
            raise HTTPException(status_code=400, detail="invalid lab fixture size")
    try:
        pair = await _inspect_pair(db, payload)
        reference = None
        if payload.reference:
            direction = payload.direction if payload.action == "send" else "agent" if payload.action == "reaction" else "customer"
            matches = await _peer_matches(payload, pair, payload.reference, direction)
            if len(matches) != 1:
                _blocked()
            reference = matches[0]
        if payload.action != "send" and reference is None:
            _blocked()
        if payload.channel == "eitaa":
            await ensure_eitaa_peer(payload.sender_key, pair.target_id, pair.target_phone)
        adapter = pair.sender_adapter
        if payload.action == "edit":
            await adapter.edit_message(pair.target_id, reference.id, payload.marker)
        elif payload.action == "delete":
            await adapter.delete_message(pair.target_id, reference.id)
        elif payload.action == "reaction":
            if payload.channel != "bale":
                raise HTTPException(status_code=422, detail="this Eitaa adapter has no reaction API")
            await add_bale_reaction(payload.sender_key, pair.target_id, reference)
        else:
            kwargs = {"reply_to": reference.id if reference else None, "mirror_echo": False,
                      "idempotency_key": payload.marker}
            if media is not None:
                result = await adapter.send_media(pair.target_id, media, filename=payload.filename, caption=payload.marker, **kwargs)
            else:
                result = await adapter.send_text(pair.target_id, payload.marker, **kwargs)
            if result.get("confirmed") is not True:
                _blocked()
            response = result.get("result") or {}
            message = response.get("result") or response
            value = message.get("message_id") or message.get("rid")
            return LabActionResponse(status="accepted", sender_id=pair.sender_id, message_id=str(value) if value else None)
        return LabActionResponse(status="accepted", sender_id=pair.sender_id, message_id=reference.id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail="paired customer operation failed") from exc


class LabFaultRequest(LabPairRequest):
    operation: Literal["arm", "inspect", "restore"]
    marker: str = Field(pattern=MARKER_PATTERN)
    conversation_id: int = Field(gt=0)
    duration: int = Field(default=30, ge=8, le=600)


class LabFaultResponse(BaseModel):
    active: bool
    attempts: int
    remaining: float


@router.post("/connection-fault", response_model=LabFaultResponse)
async def control_lab_fault(
    payload: LabFaultRequest, authorization: str = Header(default=""), db: Session = Depends(get_db),
) -> LabFaultResponse:
    _require_lab_auth(authorization)
    account = int(os.getenv("WOOTIFY_LAB_CHATVAND_ACCOUNT", "0"))
    if account <= 0:
        _blocked()
    if payload.operation == "arm":
        await _inspect_pair(db, payload)
        lab_fault.arm(account, payload.conversation_id, payload.marker, payload.duration)
    return LabFaultResponse(**lab_fault.state(
        account, payload.conversation_id, payload.marker, restore=payload.operation == "restore",
    ))
