"""Chatwoot bridge service for adapter-normalized events.

This service replaces the Bale-PV-specific parts of ``BridgeService`` with the
cleaner pattern from evolution-api/messenger_chatwoot_connector:
- one contact/conversation per chat (group id for groups, user id for PV)
- inbound events posted as Chatwoot messages
- Chatwoot webhooks forwarded to the platform adapter
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import hmac
import logging
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_
from sqlalchemy.orm import Session

from wootify.application.messaging.media_normalizer import MediaNormalizer
from wootify.application.messaging.contact_identity import contact_identity, contact_scope
from wootify.application.messaging.destination_resolver import DestinationResolver
from wootify.application.messaging.payload_parser import (
    ChatwootPayloadParser,
    MessagePayloadParser,
)
from wootify.infrastructure.chatwoot.client import ChatwootClient
from wootify.connectors.registry import connector_registry
from wootify.infrastructure.persistence.models import (
    BalePvPhoneResolvedUser,
    ChatwootWebhookDelivery,
    ContactAlias,
    Conversation,
    Instance,
    MessageDirection,
    MessageKind,
    MessageMapping,
    MessageStatus,
)
from wootify.infrastructure.persistence.repositories.conversation_repository import (
    ConversationRepository,
)
from wootify.infrastructure.persistence.repositories.contact_mapping_repository import ContactMappingConflict, ContactMappingRepository
from wootify.infrastructure.persistence.repositories.message_mapping_repository import (
    MessageMappingRepository,
)
from wootify.runtime_registry import get_runtime
from wootify.application.messaging.conversation_mapping import ConversationMappingService
from wootify.application.messaging.conversation_policy import reopen_enabled, select_conversation
from wootify.application.messaging.confirmed_outbound_delivery import (
    ConfirmedOutboundDelivery, CONFIRMED_DELIVERY_PLATFORMS, DeliveryStatusSyncError,
    FailureNoteScanPending, definitely_not_accepted, delivery_retry_after, safe_delivery_retry,
)
from wootify.application.shared.cache import TTLCache
from wootify.infrastructure.security.crypto import encryptor
from wootify.infrastructure.persistence.session import SessionLocal

logger = logging.getLogger("app.services.chatwoot_bridge_service")


class ChatwootBridgeService:
    """Bridge normalized platform events to/from Chatwoot."""

    def __init__(self) -> None:
        """Initialize the instance."""
        self._clients: TTLCache[ChatwootClient] = TTLCache(maxsize=50, ttl=3600)
        self._contact_name_checks: TTLCache[bool] = TTLCache(maxsize=5000, ttl=300)
        self._contact_peer_metadata_checks: TTLCache[bool] = TTLCache(maxsize=5000, ttl=300)
        # Chatwoot can emit duplicate account-webhook callbacks for one
        # outgoing message. Successful sends are covered by their persisted
        # mapping; failures need this guard to avoid duplicate private notes.
        self._delivery_failure_notes: TTLCache[bool] = TTLCache(maxsize=5000, ttl=3600)
        self._confirmed_outbound = ConfirmedOutboundDelivery(self)
        self._bale_outbound = self._confirmed_outbound  # compatibility for existing callers/tests

    async def ingest_platform_event(
        self,
        db: Session,
        instance_key: str,
        event: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Create or update Chatwoot contact/conversation and post an incoming message."""
        logger.info(
            "chatwoot_bridge.ingest_event instance=%s message_id=%s chat_id=%s has_attachments=%s",
            instance_key,
            event.get("message_id"),
            event.get("chat_id"),
            bool(event.get("attachments")),
        )
        instance, chatwoot_cfg, client = self._chatwoot_client_for_instance(db, instance_key)
        if chatwoot_cfg.get('lab_detached_inbox_id') and not chatwoot_cfg.get('inbox_id'):
            return {"ok": True, "ignored": True, "reason": "chatwoot_detached", "detail": "chatwoot_detached"}
        if not chatwoot_cfg or chatwoot_cfg.get("enabled") is False:
            return {"ok": False, "detail": "chatwoot_not_enabled"}

        account_id = int(chatwoot_cfg["account_id"])
        inbox_id = int(chatwoot_cfg.get("inbox_id") or 0)
        if not inbox_id:
            return {"ok": False, "detail": "chatwoot_inbox_id_missing"}

        if event.get('delivery_confirmation') and str(getattr(instance.platform_type, 'key', '')) == 'eitaa_pv_enterprise':
            return await self._confirmed_outbound.reconcile_eitaa_confirmation(db, instance, client, chatwoot_cfg, event)
        chat_id = str(event["chat_id"])
        chat_type = str(event.get("chat_type") or "private").lower()
        from_name = str(event.get("from_name") or "").strip() or chat_id
        # Derive the platform from the instance instead of assuming Bale PV so
        # adapter-backed platforms (Bale PV, Instagram PV) share this flow.
        platform_key = str(
            getattr(getattr(instance, "platform_type", None), "key", "") or ""
        ).strip().lower() or "bale_pv_enterprise"

        # Eitaa and Bale mirror messages sent in their native apps too;
        # existing outbound mappings deduplicate Chatwoot-originated echoes.
        if platform_key == "instagram_pv_enterprise" and bool(event.get("outgoing")):
            return {"ok": True, "ignored": True, "reason": "platform_outgoing_echo"}

        # A first-party Bale security notice is not a customer message.  Drop it
        # before contact lookup: Chatwoot contact search is fuzzy, so allowing a
        # short system peer ID through could attach the notice to a real customer
        # and fire that inbox's automations.
        if platform_key == "bale_pv_enterprise" and bool(event.get("system_notice")):
            logger.info(
                "chatwoot_bridge.system_notice_ignored instance=%s message_id=%s chat_id=%s",
                instance_key,
                event.get("message_id"),
                event.get("chat_id"),
            )
            return {"ok": True, "ignored": True, "reason": "bale_system_notice"}

        # Bale represents a deletion as an ordinary message update whose
        # content is the empty deletedMessage marker. Handle it before contact
        # or conversation creation: the original message mapping already tells
        # us exactly which Chatwoot row to soft-delete.
        if bool(event.get("deleted") or event.get("_deleted")):
            return await self._handle_platform_message_deleted(
                db=db,
                instance=instance,
                instance_key=instance_key,
                client=client,
                account_id=account_id,
                event=event,
            )

        if platform_key == 'bale_pv_enterprise' and event.get('outgoing'):
            reconciled = await self._bale_outbound.reconcile_echo(db, instance, client, chatwoot_cfg, event)
            if reconciled is not None:
                return reconciled

        # Retries/edits belong to the original ticket even after it was resolved.
        # Check historical mappings before choosing or reopening a conversation.
        platform_message_id = str(event.get("platform_message_id") or event.get("message_id") or "")
        if platform_message_id and not event.get("service_notice"):
            original = (db.query(MessageMapping).join(Conversation)
                        .filter(Conversation.instance_id == instance.id,
                                Conversation.platform_conversation_id == chat_id,
                                or_(Conversation.chatwoot_inbox_id == str(inbox_id), Conversation.chatwoot_inbox_id.is_(None)),
                                MessageMapping.platform_message_id == platform_message_id,
                                MessageMapping.status == MessageStatus.sent).first())
            if original:
                original_conversation = db.get(Conversation, original.conversation_id)
                original_id = int(original_conversation.chatwoot_conversation_id)
                if str((original.platform_payload_json or {}).get("text") or "") != str(event.get("text") or "").strip():
                    return await self._handle_platform_message_edit_as_reply(
                        db=db, instance=instance, instance_key=instance_key, client=client,
                        account_id=account_id, conversation_id=original_id,
                        existing_mapping=original, new_text=str(event.get("text") or "").strip(),
                        event=event, source_id=connector_registry.prefixed_source_id(platform_key, platform_message_id),
                    )
                return {"ok": True, "duplicate": True, "chatwoot_conversation_id": original_id,
                        "chatwoot_message_id": original.chatwoot_message_id}

        # Proactively resolve group/channel titles if the name still looks generic.
        # This handles cases where the connector's title cache missed and the
        # on-demand resolution in get_updates also failed or was skipped.
        if (
            chat_type in ("group", "channel")
            and chat_id.isdigit()
            and (from_name.startswith("Group ") or from_name.startswith("Channel "))
        ):
            try:
                from wootify.plugins.bale_pv.connector import bale_pv
                peer_type = 3 if chat_type == "channel" else 2
                resolved_title = await bale_pv.resolve_group_title(
                    instance_key, int(chat_id), peer_type
                )
                if resolved_title:
                    from_name = resolved_title
                    logger.info(
                        "chatwoot_bridge.resolved_group_title instance=%s chat_id=%s title=%s",
                        instance_key,
                        chat_id,
                        resolved_title,
                    )
            except Exception as exc:
                logger.debug(
                    "chatwoot_bridge.resolve_group_title_failed instance=%s chat_id=%s error=%s",
                    instance_key,
                    chat_id,
                    exc,
                )
        source_id = connector_registry.prefixed_source_id(
            platform_key,
            str(event.get("platform_message_id") or event.get("message_id") or ""),
        )

        # 1. Get or create contact
        contact_id, contact_created = await self._get_or_create_contact(
            client,
            account_id=account_id,
            inbox_id=inbox_id,
            chat_id=chat_id,
            from_name=from_name,
            phone_number=(event.get("contact") or {}).get("phone_number"),
            chat_type=chat_type,
            platform_key=platform_key,
            db=db,
            instance=instance,
        )
        if platform_key == "bale_pv_enterprise":
            await self._sync_bale_contact_peer_metadata(
                client,
                account_id=account_id,
                contact_id=contact_id,
                chat_id=chat_id,
                peer_type=chat_type,
                sendability=None,
            )

        # Repair generic group/channel titles and Bale private-contact names.
        # Never replace an existing meaningful name customized by an agent.
        if (
            not contact_created
            and (chat_type in ("group", "channel") or (platform_key == "bale_pv_enterprise" and chat_type == "private"))
            and not self._is_generic_contact_name(from_name)
            and not self._contact_name_checks.get(f"{instance_key}:{contact_id}:{from_name}")
        ):
            try:
                current = await client.get_contact(account_id, contact_id)
                current_name = ""
                if isinstance(current, dict):
                    payload = current.get("payload") or current
                    current_name = str(payload.get("name") or "").strip()
                if self._is_generic_contact_name(current_name):
                    await client.update_contact(
                        account_id, contact_id, {"name": from_name}
                    )
                    logger.info(
                        "chatwoot_bridge.renamed_generic_group_contact instance=%s chat_id=%s contact_id=%s new_name=%s",
                        instance_key,
                        chat_id,
                        contact_id,
                        from_name,
                    )
                self._contact_name_checks.set(f"{instance_key}:{contact_id}:{from_name}", True)
            except Exception as exc:
                logger.debug(
                    "chatwoot_bridge.rename_group_contact_failed instance=%s chat_id=%s error=%s",
                    instance_key,
                    chat_id,
                    exc,
                )

        # Keep meaningful shared-contact/agent names. Only replace a generated
        # placeholder with the customer name supplied by Eitaa.
        if (
            not contact_created
            and platform_key == "eitaa_pv_enterprise"
            and chat_type == "private"
            and from_name
        ):
            try:
                current = await client.get_contact(account_id, contact_id)
                contact_payload = MessagePayloadParser.extract_contact_payload(current)
                current_name = str(contact_payload.get("name") or "").strip()
                if self._is_generic_contact_name(current_name) and current_name != from_name:
                    await client.update_contact(account_id, contact_id, {"name": from_name})
                    logger.info(
                        "chatwoot_bridge.renamed_eitaa_private_contact instance=%s chat_id=%s contact_id=%s old_name=%s new_name=%s",
                        instance_key, chat_id, contact_id, current_name, from_name,
                    )
            except Exception as exc:
                logger.debug(
                    "chatwoot_bridge.rename_eitaa_private_contact_failed instance=%s chat_id=%s error=%s",
                    instance_key, chat_id, exc,
                )

        # Service notices (e.g. Bale's "<name> joined Bale" contact-registered
        # message) carry no displayable content. The contact above is still
        # created/resolved so the sender is known to agents, but no conversation
        # or message is created: an otherwise empty conversation would trigger
        # inbox automations (greeting/auto-message) toward a user who never
        # actually wrote to us. Outgoing echoes keep the existing behavior.
        if event.get("service_notice") and not event.get("outgoing"):
            # Contact-only notices have no message mapping to commit later.
            # Persist the new local contact identity before returning.
            db.commit()
            logger.info(
                "chatwoot_bridge.service_notice_contact_only instance=%s chat_id=%s contact_id=%s",
                instance_key,
                chat_id,
                contact_id,
            )
            return {
                "ok": True,
                "contact_only": True,
                "chatwoot_contact_id": contact_id,
                "chatwoot_conversation_id": None,
                "chatwoot_message_id": None,
            }

        # 1b. For group/channel messages, also create/update a contact for the
        # actual sender so agents can start private conversations with members.
        sender_contact = event.get("sender_contact")
        if sender_contact and chat_type in ("group", "channel"):
            sender_chat_id = str(sender_contact.get("identifier") or "").split(":")[-1]
            if sender_chat_id:
                try:
                    sender_avatar_bytes: Optional[bytes] = None
                    sender_avatar_filename = "avatar.jpg"
                    runtime = get_runtime(instance_key)
                    sender_avatar_ct: Optional[str] = None
                    if runtime and str(runtime.platform_type) == platform_key and sender_chat_id.isdigit():
                        if platform_key == "bale_pv_enterprise":
                            from wootify.plugins.bale_pv.connector import bale_pv
                            sender_avatar_bytes, sender_avatar_ct = await bale_pv.get_user_avatar_bytes(
                                instance_key, int(sender_chat_id)
                            )
                        elif platform_key == "instagram_pv_enterprise":
                            from wootify.plugins.instagram.connector import instagram_pv
                            sender_avatar_bytes, sender_avatar_ct = await instagram_pv.get_user_avatar_bytes(
                                instance_key, int(sender_chat_id)
                            )
                        if sender_avatar_ct and "/" in sender_avatar_ct:
                            ext = sender_avatar_ct.split("/")[-1].split("+")[0]
                            if ext in ("jpeg", "jpg", "png", "gif", "webp"):
                                sender_avatar_filename = f"avatar.{ext}"

                    # _get_or_create_contact only uploads the avatar on the
                    # create path, so passing the bytes here attaches the avatar
                    # solely for newly created sender contacts.
                    sender_created = False
                    sender_contact_id, sender_created = await self._get_or_create_contact(
                        client,
                        account_id=account_id,
                        inbox_id=inbox_id,
                        chat_id=sender_chat_id,
                        from_name=str(sender_contact.get("name") or "").strip() or f"User {sender_chat_id}",
                        phone_number=sender_contact.get("phone_number"),
                        chat_type="private",
                        platform_key=platform_key,
                        avatar_bytes=sender_avatar_bytes,
                        avatar_filename=sender_avatar_filename,
                        db=db,
                        instance=instance,
                    )
                    logger.info(
                        "chatwoot_bridge.sender_contact_ready instance=%s sender_id=%s chatwoot_contact_id=%s created=%s",
                        instance_key,
                        sender_chat_id,
                        sender_contact_id,
                        sender_created,
                    )
                except Exception as exc:
                    logger.warning(
                        "chatwoot_bridge.sender_contact_failed instance=%s sender_id=%s error=%s",
                        instance_key,
                        sender_chat_id,
                        exc,
                    )

        # 2. Get or create conversation
        conversation = await self._get_or_create_conversation(
            db,
            client,
            instance=instance,
            account_id=account_id,
            inbox_id=inbox_id,
            contact_id=contact_id,
            chat_id=chat_id,
            chatwoot_config=chatwoot_cfg,
        )
        try:
            conversation_id = int(conversation.chatwoot_conversation_id) if conversation.chatwoot_conversation_id else 0
        except (TypeError, ValueError):
            # Corrupt local mapping: fall back to 0 so the post below 404s and
            # the recreate path rebuilds the conversation mapping.
            logger.warning(
                "chatwoot_bridge.invalid_conversation_id instance=%s value=%s; recreating",
                instance_key,
                conversation.chatwoot_conversation_id,
            )
            conversation_id = 0

        # 3. Detect duplicate inbound messages before posting to Chatwoot.
        # Re-processed platform updates (especially media) must not create a
        # second Chatwoot message just because the first mapping insert failed
        # or the poller retried.
        platform_message_id = str(event.get("platform_message_id") or event.get("message_id") or "")
        if platform_message_id:
            existing = (
                db.query(MessageMapping)
                .filter(
                    MessageMapping.conversation_id == str(conversation.id),
                    MessageMapping.platform_message_id == platform_message_id,
                )
                .first()
            )
            if existing and existing.status == MessageStatus.sent:
                old_text = (existing.platform_payload_json or {}).get("text") or ""
                new_text = str(event.get("text") or "").strip()
                if old_text != new_text:
                    return await self._handle_platform_message_edit_as_reply(
                        db=db,
                        instance=instance,
                        instance_key=instance_key,
                        client=client,
                        account_id=account_id,
                        conversation_id=conversation_id,
                        existing_mapping=existing,
                        new_text=new_text,
                        event=event,
                        source_id=source_id,
                    )
                logger.info(
                    "chatwoot_bridge.duplicate_platform_message_skip instance=%s conversation_id=%s platform_message_id=%s chatwoot_message_id=%s",
                    instance_key,
                    conversation.id,
                    platform_message_id,
                    existing.chatwoot_message_id,
                )
                return {
                    "ok": True,
                    "duplicate": True,
                    "chatwoot_conversation_id": conversation_id,
                    "chatwoot_message_id": existing.chatwoot_message_id,
                }

        # 4. Post message
        text = str(event.get("text") or "").strip()
        attachments = event.get("attachments") or []
        is_outgoing = bool(event.get("outgoing"))
        chatwoot_message_type = "outgoing" if is_outgoing else "incoming"

        post_data = {
            "content": text,
            "message_type": chatwoot_message_type,
            "private": False,
            "source_id": source_id,
        }
        raw_message = (event.get('raw') or {}).get('message') or {}
        try:
            source_time = float(event.get('date') or raw_message.get('date') or 0)
            if source_time > 1e12:
                source_time /= 1000
            if 946684800 <= source_time <= dt.datetime.now(dt.timezone.utc).timestamp() + 300:
                post_data['external_created_at'] = source_time
        except (TypeError, ValueError):
            pass
        reply_reference = event.get("reply_to")
        platform_parent_id = (
            str(reply_reference.get("message_id") or reply_reference.get("id") or "").strip()
            if isinstance(reply_reference, dict)
            else ""
        )
        chatwoot_parent_id: Optional[str] = None
        if platform_parent_id:
            parent_mapping = db.query(MessageMapping).join(Conversation).filter(
                Conversation.instance_id == instance.id,
                Conversation.chatwoot_conversation_id == str(conversation_id),
                Conversation.platform_conversation_id == str(chat_id),
                MessageMapping.platform_message_id == platform_parent_id,
            ).order_by(MessageMapping.created_at.desc()).first()
            if (
                parent_mapping
                and not parent_mapping.chatwoot_message_id
                and platform_key == "eitaa_pv_enterprise"
                and parent_mapping.direction == MessageDirection.chatwoot_to_platform
            ):
                # Files and a separate caption share one Chatwoot message. The
                # caption owns its direct mapping for edits; media receipts
                # retain batch_message_id so replies to any file can quote it.
                batch_id = str((parent_mapping.platform_payload_json or {}).get("batch_message_id") or "")
                if batch_id.isdigit():
                    parent_mapping = db.query(MessageMapping).filter(
                        MessageMapping.conversation_id == parent_mapping.conversation_id,
                        MessageMapping.direction == MessageDirection.chatwoot_to_platform,
                        MessageMapping.chatwoot_message_id == batch_id,
                    ).first()
            if parent_mapping and str(parent_mapping.chatwoot_message_id or "").isdigit():
                chatwoot_parent_id = str(parent_mapping.chatwoot_message_id)
                post_data["content_attributes"] = {"in_reply_to": int(chatwoot_parent_id)}
            else:
                logger.info(
                    "chatwoot_bridge.reply_parent_not_mapped instance=%s conversation_id=%s platform_parent_id=%s",
                    instance_key, conversation.id, platform_parent_id,
                )

        try:
            result = await self._post_message_to_chatwoot(
                client, account_id, conversation_id, post_data, attachments
            )
        except httpx.HTTPStatusError as exc:
            if self._is_missing_chatwoot_conversation(exc.response):
                logger.warning(
                    "chatwoot_bridge.conversation_missing instance=%s conversation_id=%s; creating new one",
                    instance_key,
                    conversation_id,
                )
                conversation = await self._recreate_chatwoot_conversation(
                    db,
                    client,
                    instance=instance,
                    account_id=account_id,
                    inbox_id=inbox_id,
                    contact_id=contact_id,
                    chat_id=chat_id,
                    old_conversation=conversation,
                    from_name=from_name,
                    phone_number=(event.get("contact") or {}).get("phone_number"),
                    chat_type=chat_type,
                    platform_key=platform_key,
                )
                try:
                    conversation_id = int(conversation.chatwoot_conversation_id) if conversation.chatwoot_conversation_id else 0
                except (TypeError, ValueError):
                    logger.warning(
                        "chatwoot_bridge.invalid_recreated_conversation_id instance=%s value=%s",
                        instance_key,
                        conversation.chatwoot_conversation_id,
                    )
                    conversation_id = 0
                # A parent from the deleted Chatwoot conversation cannot be
                # referenced in the replacement conversation.
                post_data.pop("content_attributes", None)
                chatwoot_parent_id = None
                result = await self._post_message_to_chatwoot(
                    client, account_id, conversation_id, post_data, attachments
                )
            else:
                raise

        chatwoot_message_id = self._extract_id(result)

        self._persist_mapping(
            db,
            instance=instance,
            conversation_id=str(conversation.id),
            direction=MessageDirection.platform_to_chatwoot,
            message_kind=MessageKind.text if not attachments else MessageKind.media,
            chatwoot_message_id=str(chatwoot_message_id) if chatwoot_message_id else None,
            platform_message_id=platform_message_id,
            chatwoot_parent_message_id=chatwoot_parent_id,
            platform_parent_message_id=platform_parent_id or None,
            platform_payload_json={"text": text},
        )

        return {
            "ok": True,
            "chatwoot_contact_id": contact_id,
            "chatwoot_conversation_id": conversation_id,
            "chatwoot_message_id": chatwoot_message_id,
        }

    @staticmethod
    def _redirect_consolidated_conversation(db, instance, config, payload):
        """Normalize delayed callbacks after an audited same-peer history repair."""
        if str(payload.get('event') or 'message_created').lower() not in {'message_created', 'message_updated'}:
            return payload  # Resolving the archived shell must never resolve its target.
        old_id = str(MessagePayloadParser.extract_conversation_id(payload) or '')
        redirects = config.get('verified_conversation_redirects') or {}
        entry = redirects.get(old_id)
        if not entry:
            return payload
        old = db.query(Conversation).filter_by(instance_id=instance.id, chatwoot_conversation_id=old_id).one_or_none()
        target_id, peer_id, inbox_id = str(entry['conversation_id']), str(entry['peer_id']), str(entry['inbox_id'])
        target = db.query(Conversation).filter_by(instance_id=instance.id, chatwoot_conversation_id=target_id).one_or_none()
        if (not old or not target or old.platform_conversation_id != peer_id or target.platform_conversation_id != peer_id
                or str(old.chatwoot_inbox_id) != inbox_id or str(target.chatwoot_inbox_id) != inbox_id):
            raise ContactMappingConflict('invalid_verified_conversation_redirect')
        supplied_inbox = str((payload.get('conversation') or {}).get('inbox_id') or payload.get('inbox_id') or inbox_id)
        if supplied_inbox != inbox_id:
            raise ContactMappingConflict('conversation_redirect_inbox_mismatch')
        result = copy.deepcopy(payload)
        result['conversation_id'] = int(target_id)
        result['conversation'] = {**(result.get('conversation') or {}), 'id': int(target_id)}
        if isinstance(result.get('message'), dict):
            result['message']['conversation_id'] = int(target_id)
        return result

    async def handle_chatwoot_webhook(
        self,
        db: Session,
        instance_key: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Forward an outgoing Chatwoot message to the platform adapter."""
        try:
            instance, chatwoot_cfg, client = self._chatwoot_client_for_instance(
                db, instance_key
            )
        except RuntimeError:
            return {"ok": False, "detail": "instance_not_found"}

        if chatwoot_cfg.get('lab_detached_inbox_id') and not chatwoot_cfg.get('inbox_id'):
            return {"ok": True, "ignored": True, "reason": "chatwoot_detached", "detail": "chatwoot_detached"}
        account_id = int(chatwoot_cfg["account_id"])
        payload = self._redirect_consolidated_conversation(db, instance, chatwoot_cfg, payload)

        event = str(payload.get("event") or "").strip().lower()
        # Cleanup broadcasts for private failure notes are not platform edits.
        if payload.get('private') is True:
            return {'ok': True, 'ignored': True, 'reason': 'private_message', 'detail': 'private_message'}
        if str(getattr(instance.platform_type, 'key', '') or '') in CONFIRMED_DELIVERY_PLATFORMS:
            payload = {**payload, '_wootify_instance_key': instance_key}
            receipt = self._bale_outbound.mapping(db, instance, payload)
            if event == 'message_created' and receipt and self._bale_outbound.state(receipt).get('cancelled'):
                return {'ok': True, 'ignored': True, 'reason': 'outgoing_delivery_cancelled'}
            # A failed status/note HTTP request is bookkeeping, not permission
            # to repeat a permanent or potentially dispatched platform send.
            failure = payload.get('_wootify_terminal_failure')
            if event == 'message_created' and isinstance(failure, dict):
                async def report_terminal_failure() -> None:
                    await self._notify_delivery_failure(client, account_id, payload, failure.get('peer_id'),
                        RuntimeError(str(failure.get('error') or 'Platform delivery failed')),
                        platform_type=instance.platform_type, db=db)
                if await self._bale_outbound.report_failure_or_confirm(db, instance, client, chatwoot_cfg, payload, report_terminal_failure):
                    return {'ok': True, 'confirmation_reconciled': True}
                return {'ok': False, 'detail': failure.get('error'), 'retryable': False}
        # Guard all outbound operations, including after reporting is disabled.
        from wootify.application.messaging.connector_status import STATUS_PEER
        status_conversation_id = MessagePayloadParser.extract_conversation_id(payload)
        status_route = db.query(Conversation).filter(
            Conversation.instance_id == instance.id,
            Conversation.platform_conversation_id == STATUS_PEER,
            Conversation.chatwoot_conversation_id == str(status_conversation_id),
        ).first()
        attrs = (payload.get("conversation") or {}).get("additional_attributes") or {}
        if status_route or attrs.get("wootify_connector_status") == instance_key:
            return {"ok": True, "ignored": True, "reason": "connector_status_read_only"}

        # Mark local conversations inactive when Chatwoot resolves/closes them,
        # so the next inbound message creates a new conversation instead of
        # posting to a stale one.
        if event in ("conversation_status_changed", "status_changed"):
            return self._handle_conversation_status_change(db, instance, payload)

        # Propagate agent message edits from Chatwoot back to Bale PV.
        if event == "message_updated":
            return await self._handle_chatwoot_message_updated(db, instance, payload)

        if event and event != "message_created":
            return {"ok": True, "ignored": True, "reason": f"ignored_event:{event}", "detail": f"ignored_event:{event}"}

        content = str(payload.get("content") or "").strip()
        if payload.get("private") is True:
            return {"ok": True, "ignored": True, "reason": "private_message", "detail": "private_message"}

        # Forward agent/outgoing replies, automation/template messages, and
        # messages sent by a Chatwoot bot/automation. Bot/template messages are
        # pushed to the customer as if sent by the authenticated platform user.
        message_type = self._normalize_chatwoot_message_type(
            payload.get("message_type")
        )
        message_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        nested_type = self._normalize_chatwoot_message_type(
            message_obj.get("message_type")
        )
        is_bot_sender = self._is_chatwoot_bot_sender(payload)

        if not (
            message_type == "outgoing"
            or nested_type == "outgoing"
            or message_type == "template"
            or nested_type == "template"
            or is_bot_sender
        ):
            return {"ok": True, "ignored": True, "reason": "not_outgoing_message", "detail": "not_outgoing_message"}

        if is_bot_sender or message_type == "template" or nested_type == "template":
            logger.info(
                "chatwoot_bridge.forwarding_bot_or_template_message instance=%s message_type=%s is_bot_sender=%s",
                instance_key,
                message_type or nested_type,
                is_bot_sender,
            )

        source_id = self._extract_source_id(payload)
        if source_id:
            sid = str(source_id).upper()
            for prefix in connector_registry.all_prefixes():
                if sid.startswith(f"{prefix}:"):
                    return {
                        "ok": True,
                        "ignored": True,
                        "reason": "platform_echo",
                        "detail": f"platform_echo:{source_id}",
                    }
            # Edit replies posted by the bridge itself carry a :edit suffix.
            # They must never be forwarded back to the platform as outgoing
            # messages, even if Chatwoot reports them as outgoing.
            if sid.endswith(":EDIT"):
                return {
                    "ok": True,
                    "ignored": True,
                    "reason": "edit_reply_echo",
                    "detail": f"edit_reply_echo:{source_id}",
                }

        attachments = self._unique_chatwoot_attachments(
            self._extract_chatwoot_attachments(payload)
        )
        if str(getattr(instance.platform_type, 'key', '') or '') == 'eitaa_pv_enterprise':
            self._confirmed_outbound.import_eitaa_legacy(db, instance, payload, content, attachments)
        if not content and not attachments:
            error = RuntimeError(
                "empty_outgoing_message: Chatwoot supplied neither text nor attachments"
            )
            logger.warning(
                "chatwoot_bridge.empty_outgoing_message instance=%s message_id=%s conversation_id=%s",
                instance_key,
                self._extract_id(payload) or self._extract_id(message_obj),
                MessagePayloadParser.extract_conversation_id(payload),
            )
            await self._notify_delivery_failure(
                client,
                account_id,
                payload,
                None,
                error,
                platform_type=getattr(instance, "platform_type", None),
                db=db,
            )
            return {"ok": False, "detail": "empty_outgoing_message"}

        if str(getattr(instance.platform_type, 'key', '') or '') in CONFIRMED_DELIVERY_PLATFORMS:
            receipt = self._bale_outbound.mapping(db, instance, payload)
            if receipt and self._bale_outbound.state(receipt).get('complete') is True:
                # Status/note synchronization does not need a live Bale socket.
                await self._bale_outbound.finalize(db, instance, client, chatwoot_cfg, payload, receipt)
                return {'ok': True, 'ignored': True, 'reason': 'duplicate_delivery', 'detail': 'chatwoot_message_already_delivered'}

        runtime = get_runtime(instance_key)
        if not runtime or runtime.status != "open":
            await self._notify_delivery_failure(
                client,
                account_id,
                payload,
                None,
                RuntimeError("instance_not_connected"),
                platform_type=getattr(instance, "platform_type", None),
                db=db,
                retryable=True,
            )
            return {"ok": False, "detail": "instance_not_connected", "retryable":
                    str(getattr(instance.platform_type, 'key', '') or '') in CONFIRMED_DELIVERY_PLATFORMS}

        sender = self._extract_chatwoot_sender(payload)
        identifier = sender.get("identifier")
        phone_number = sender.get("phone_number")
        chatwoot_contact_id = sender.get("id")

        peer_id: Optional[str] = None
        peer_type: Optional[str] = None
        is_phone_destination = False
        conv_obj = payload.get("conversation") if isinstance(payload.get("conversation"), dict) else {}
        chatwoot_conversation_id = self._extract_id(conv_obj) or payload.get("conversation_id")

        # The instance-owned conversation mapping is authoritative. Chatwoot
        # contacts are account-global and may retain an identifier created by
        # a sibling connector/inbox, whereas a conversation mapping is scoped
        # to the exact Wootify instance handling this webhook.
        mapped_conversation = None
        if chatwoot_conversation_id:
            mapped_conversation = (
                db.query(Conversation)
                .filter(
                    Conversation.instance_id == instance.id,
                    Conversation.chatwoot_conversation_id == str(chatwoot_conversation_id),
                    Conversation.is_active.is_(True),
                )
                .order_by(Conversation.id.desc())
                .first()
            )
        if mapped_conversation and mapped_conversation.platform_conversation_id:
            peer_id = str(mapped_conversation.platform_conversation_id)

        try:
            if not peer_id and chatwoot_contact_id:
                peer_id = ContactMappingRepository(db).unique_platform_id_for_chatwoot(
                    instance.id, str(chatwoot_contact_id), chatwoot_scope=contact_scope(client, account_id),
                )
            # One-time compatibility import for contacts created by older Wootify
            # versions. The identifier is read only here and never used without
            # first recording an instance-owned mapping.
            if not peer_id and identifier and chatwoot_contact_id:
                legacy_peer_id, legacy_peer_type, legacy_prefix = (
                    DestinationResolver.compatible_platform_destination(
                        str(identifier),
                        expected_prefix=connector_registry.prefix(runtime.platform_type),
                        known_prefixes=connector_registry.all_prefixes(),
                    )
                )
                if legacy_prefix and legacy_peer_id:
                    if ContactMappingRepository(db).get(instance.id, legacy_peer_id) is None:
                        ContactMappingRepository(db).save(
                            instance.id, legacy_peer_id, str(chatwoot_contact_id),
                            platform_contact_type=legacy_peer_type,
                            chatwoot_scope=contact_scope(client, account_id),
                        )
                    peer_id = legacy_peer_id
            if not peer_id and runtime.platform_type == "eitaa_pv_enterprise" and phone_number:
                user = await runtime.adapter.resolve_phone_to_user(str(phone_number))
                peer_id = str(user["id"])
                if chatwoot_contact_id and not ContactMappingRepository(db).get(instance.id, peer_id):
                    ContactMappingRepository(db).save(
                        instance.id, peer_id, str(chatwoot_contact_id),
                        platform_contact_type="user", chatwoot_scope=contact_scope(client, account_id),
                    )
            if peer_id:
                mapped_peer = ContactMappingRepository(db).get(instance.id, peer_id)
                if mapped_peer and mapped_peer.chatwoot_scope and mapped_peer.chatwoot_scope != contact_scope(client, account_id):
                    raise RuntimeError("chatwoot_account_changed_for_contact_mapping")
                if mapped_peer and chatwoot_contact_id and str(mapped_peer.chatwoot_contact_id) != str(chatwoot_contact_id):
                    await self._ensure_verified_contact_alias(
                        db, client, instance, runtime, account_id=account_id,
                        peer_id=peer_id, contact_id=str(chatwoot_contact_id),
                        phone_number=phone_number, identifier=identifier,
                    )
                peer_type = mapped_peer.platform_contact_type if mapped_peer else None
                if not peer_type and identifier:
                    legacy_id, legacy_type, _ = DestinationResolver.compatible_platform_destination(
                        str(identifier), expected_prefix=connector_registry.prefix(runtime.platform_type),
                        known_prefixes=connector_registry.all_prefixes(),
                    )
                    if legacy_id == peer_id:
                        peer_type = legacy_type
                if mapped_conversation and chatwoot_contact_id and not mapped_peer:
                    ContactMappingRepository(db).save(
                        instance.id, peer_id, str(chatwoot_contact_id), platform_contact_type=peer_type,
                    )
            elif (
                runtime.platform_type == "bale_pv_enterprise"
                and identifier
                and self._is_phone_number_destination(str(identifier))
            ):
                peer_id = self._normalize_bale_pv_phone(str(identifier))
                is_phone_destination = True
            elif (
                runtime.platform_type == "bale_pv_enterprise"
                and phone_number
                and not str(identifier or "").lower().endswith("@g.us")
            ):
                peer_id = self._normalize_bale_pv_phone(str(phone_number))
                is_phone_destination = True
            db.commit()
        except Exception as exc:
            db.rollback()
            await self._notify_delivery_failure(client, account_id, payload, peer_id, exc, platform_type=runtime.platform_type, db=db)
            return {"ok": False, "detail": "contact_mapping_conflict"}

        if not peer_id:
            await self._notify_delivery_failure(
                client,
                account_id,
                payload,
                None,
                RuntimeError("recipient_not_resolvable: no instance-owned mapping or verified platform phone number"),
                platform_type=runtime.platform_type,
                db=db,
            )
            return {"ok": False, "detail": "peer_id_not_found"}

        try:
            # For Bale PV, a phone-number destination must be resolved to its Bale
            # user id before we can send. The local contact map owns that identity.
            if (
                runtime.platform_type == "bale_pv_enterprise"
                and is_phone_destination
            ):
                original_peer_id = peer_id
                resolved_user = await self._resolve_bale_pv_phone(
                    db, instance, runtime, peer_id, chatwoot_contact_id
                )
                resolved_peer_id = str(resolved_user["id"])
                if chatwoot_contact_id:
                    existing_peer = ContactMappingRepository(db).get(instance.id, resolved_peer_id)
                    if existing_peer and str(existing_peer.chatwoot_contact_id) != str(chatwoot_contact_id):
                        await self._ensure_verified_contact_alias(
                            db, client, instance, runtime, account_id=account_id,
                            peer_id=resolved_peer_id, contact_id=str(chatwoot_contact_id),
                            phone_number=phone_number, identifier=identifier,
                        )
                    elif not existing_peer:
                        ContactMappingRepository(db).save(
                            instance.id, resolved_peer_id, str(chatwoot_contact_id),
                            platform_contact_type="user", chatwoot_scope=contact_scope(client, account_id),
                        )
                        db.commit()
                await self._update_chatwoot_contact_for_bale_pv_phone(
                    client,
                    account_id,
                    chatwoot_contact_id,
                    resolved_user,
                    peer_id,
                    current_identifier=identifier,
                )
                peer_id = resolved_peer_id
                # Keep the local conversation mapping in sync with the resolved id.
                await self._sync_conversation_platform_id(
                    db, instance, original_peer_id, peer_id
                )

            # Persist the conversation mapping so an inbound Bale reply is
            # routed back into THIS Chatwoot conversation. Conversations
            # opened agent-side (e.g. the Chatvand panel direct-message
            # "pin", which creates the conversation via the Chatwoot API)
            # never pass through the inbound ingest path that normally
            # creates this mapping, so without this the user's reply would
            # open a duplicate conversation. The upsert is idempotent under
            # webhook retries and deactivates stale mappings for the peer.
            if chatwoot_conversation_id:
                try:
                    await self._persist_outbound_conversation_mapping(
                        db=db,
                        instance_id=instance.id,
                        platform_conversation_id=str(peer_id),
                        chatwoot_conversation_id=str(chatwoot_conversation_id),
                        chatwoot_contact_id=str(chatwoot_contact_id) if chatwoot_contact_id else None,
                        chatwoot_inbox_id=str(conv_obj.get("inbox_id") or payload.get("inbox_id") or "") or None,
                    )
                except Exception as exc:
                    # Never carry a failed/locked transaction into network
                    # awaits or the delivery-failure notification path.
                    db.rollback()
                    logger.warning(
                        "chatwoot_bridge.outbound_mapping_persist_failed instance=%s chatwoot_conversation_id=%s peer_id=%s error=%s",
                        instance_key,
                        chatwoot_conversation_id,
                        peer_id,
                        exc,
                    )

                    raise

            # Idempotent delivery: skip if this exact Chatwoot message was
            # already forwarded (webhook redelivery), and suppress duplicate
            # template/automation bursts — TotalMessenger/Chatvand can create
            # an inbox greeting twice milliseconds apart (activity-message
            # hook racing the incoming-message hook across processes), and
            # each row fires its own webhook. Deliveries are already
            # serialized per conversation by the controller lock.
            dup_reason = self._is_duplicate_outbound_delivery(
                db,
                instance=instance,
                peer_id=str(peer_id),
                payload=payload,
                content=content,
                is_template_or_bot=bool(
                    is_bot_sender
                    or message_type == "template"
                    or nested_type == "template"
                ),
            )
            if dup_reason:
                logger.info(
                    "chatwoot_bridge.duplicate_outbound_skipped instance=%s reason=%s",
                    instance_key,
                    dup_reason,
                )
                if runtime.platform_type in CONFIRMED_DELIVERY_PLATFORMS:
                    receipt = self._bale_outbound.mapping(db, instance, payload)
                    if receipt and self._bale_outbound.state(receipt).get('complete') is True:
                        await self._bale_outbound.finalize(db, instance, client, chatwoot_cfg, payload, receipt)
                    elif payload.get('wootify_retry') is True:
                        raise RuntimeError('legacy_send_confirmation_missing: verify the existing platform message before resending')
                return {
                    "ok": True,
                    "ignored": True,
                    "reason": "duplicate_delivery",
                    "detail": dup_reason,
                }

            reply_to = None
            parent_id = MessagePayloadParser.extract_parent_message_id(payload)
            if parent_id and chatwoot_conversation_id:
                mapping = (
                    db.query(MessageMapping)
                    .join(Conversation, MessageMapping.conversation_id == Conversation.id)
                    .filter(
                        MessageMapping.chatwoot_message_id == str(parent_id),
                        Conversation.instance_id == instance.id,
                        Conversation.chatwoot_conversation_id == str(chatwoot_conversation_id),
                    )
                    .first()
                )
                if mapping and mapping.platform_message_id:
                    reply_to = mapping.platform_message_id
                    logger.info(
                        "chatwoot_bridge.reply_parent_mapped instance=%s conversation_id=%s parent_message_id=%s platform_parent_id=%s",
                        instance_key,
                        chatwoot_conversation_id,
                        parent_id,
                        reply_to,
                    )
                else:
                    logger.info(
                        "chatwoot_bridge.reply_parent_not_mapped instance=%s conversation_id=%s parent_message_id=%s",
                        instance_key,
                        chatwoot_conversation_id,
                        parent_id,
                    )

            cache_peer_metadata = getattr(runtime.adapter, "cache_peer_metadata", None)
            has_peer_metadata_api = callable(
                getattr(type(runtime.adapter), "cache_peer_metadata", None)
            )
            if cache_peer_metadata is not None and has_peer_metadata_api and peer_type:
                cache_peer_metadata(str(peer_id), peer_type=peer_type)
            elif runtime.platform_type == "bale_pv_enterprise":
                get_peer_type = getattr(runtime.adapter, "get_peer_type", None)
                if callable(getattr(type(runtime.adapter), "get_peer_type", None)):
                    peer_type = get_peer_type(str(peer_id)) or peer_type

            sent: List[Dict[str, Any]] = []
            if runtime.platform_type in CONFIRMED_DELIVERY_PLATFORMS:
                sent = await self._bale_outbound.deliver(db, instance, runtime, client, chatwoot_cfg, peer_id, payload,
                    content=content, attachments=attachments, reply_to=reply_to)
            elif attachments and isinstance(attachments, list):
                for att in attachments:
                    data_url = att.get("data_url") if isinstance(att, dict) else None
                    if not data_url:
                        continue
                    if isinstance(data_url, str) and data_url.startswith("/"):
                        base_url = str(chatwoot_cfg.get("base_url") or "").rstrip("/")
                        data_url = f"{base_url}{data_url}"
                    filename = self._attachment_filename(att, data_url)
                    await self._prepare_adapter_outbound(runtime.adapter, peer_id)
                    try:
                        # Chatwoot can include stale composer text alongside an
                        # attachment-only event.  Eitaa renders it as a caption
                        # before the media (for example, "and there is a ").
                        # Do not synthesize a caption for Eitaa attachments.
                        attachment_caption = (
                            None
                            if runtime.platform_type == "eitaa_pv_enterprise"
                            else content or None
                        )
                        result = await runtime.adapter.send_media(
                            peer_id,
                            data_url,
                            filename=filename,
                            caption=attachment_caption,
                            reply_to=reply_to,
                            # The Chatwoot message already exists (the agent sent
                            # it); a synthesized echo would only risk a duplicate.
                            mirror_echo=False,
                        )
                    finally:
                        await self._finish_adapter_outbound(runtime.adapter, peer_id)
                    sent.append(result)
            else:
                await self._prepare_adapter_outbound(runtime.adapter, peer_id)
                try:
                    result = await runtime.adapter.send_text(
                        peer_id,
                        content,
                        reply_to=reply_to,
                        mirror_echo=False,
                        **({"idempotency_key": f"{instance_key}:{peer_id}:{MessagePayloadParser.extract_message_id(payload)}:text"}
                           if runtime.platform_type == "eitaa_pv_enterprise" else {}),
                    )
                finally:
                    await self._finish_adapter_outbound(runtime.adapter, peer_id)
                sent.append(result)

            if (
                runtime.platform_type == "bale_pv_enterprise"
                and peer_type in ("group", "channel")
                and chatwoot_contact_id
            ):
                await self._sync_bale_contact_peer_metadata(
                    client,
                    account_id=account_id,
                    contact_id=int(chatwoot_contact_id),
                    chat_id=str(peer_id),
                    peer_type=peer_type,
                    sendability="allowed",
                )

            # Persist the platform rid assigned to each sent message so a
            # later outgoing echo of the same Bale message (server-pushed or
            # synthesized) is deduped via duplicate_platform_message_skip
            # instead of posting a second copy — and so reply-threading can
            # resolve agent messages to Bale rids.
            try:
                outbound_message_id = self._extract_id(payload) or self._extract_id(message_obj)
                if runtime.platform_type not in CONFIRMED_DELIVERY_PLATFORMS:
                    self._persist_outbound_mappings(
                        db,
                        instance=instance,
                        peer_id=peer_id,
                        chatwoot_message_id=outbound_message_id,
                        chatwoot_conversation_id=str(chatwoot_conversation_id) if chatwoot_conversation_id else None,
                        sent=sent,
                        text=content,
                        message_kind=MessageKind.media if attachments else MessageKind.text,
                    )
            except Exception as exc:
                logger.warning(
                    "chatwoot_bridge.outbound_message_mapping_failed instance=%s peer_id=%s error=%s",
                    instance_key,
                    peer_id,
                    exc,
                )
                if runtime.platform_type == "eitaa_pv_enterprise":
                    raise
        except Exception as exc:
            # A failed flush/lock wait leaves the SQLAlchemy session unusable
            # until rollback.  Release every lock before awaiting Chatwoot.
            try:
                db.rollback()
            except Exception:
                logger.exception(
                    "chatwoot_bridge.outbound_delivery_rollback_failed instance=%s",
                    instance_key,
                )
            retryable = safe_delivery_retry(exc)
            # Delivery runs in a background task (the webhook was already
            # acked), so surface the failure to agents as a private note on
            # the conversation instead of failing silently.
            if (
                runtime.platform_type == "bale_pv_enterprise"
                and "permissiondenied" in str(exc).replace("_", "").replace(" ", "").lower()
                and chatwoot_contact_id
            ):
                await self._sync_bale_contact_peer_metadata(
                    client,
                    account_id=account_id,
                    contact_id=int(chatwoot_contact_id),
                    chat_id=str(peer_id or ""),
                    peer_type=peer_type or "unknown",
                    sendability="denied",
                    restriction_reason="PermissionDenied",
                )
            async def report_failure() -> None:
                if runtime.platform_type in CONFIRMED_DELIVERY_PLATFORMS and definitely_not_accepted(exc):
                    receipt = self._bale_outbound.mapping(db, instance, payload)
                    if receipt is not None:
                        checkpoint = self._bale_outbound.state(receipt)
                        checkpoint['inflight'] = {}
                        self._bale_outbound.save(db, receipt, checkpoint)
                await self._notify_delivery_failure(client, account_id, payload, peer_id, exc,
                    platform_type=runtime.platform_type, db=db, retryable=retryable)

            if runtime.platform_type in CONFIRMED_DELIVERY_PLATFORMS:
                if await self._bale_outbound.report_failure_or_confirm(db, instance, client, chatwoot_cfg, payload, report_failure):
                    return {'ok': True, 'peer_id': peer_id, 'confirmation_reconciled': True}
            else:
                await report_failure()
            return {
                "ok": False,
                "message": "delivery_failed",
                "detail": f"{type(exc).__name__}: {exc}"[:300],
                "retryable": retryable,
                'retry_after_seconds': delivery_retry_after(exc) if retryable else None,
            }

        return {"ok": True, "peer_id": peer_id, "sent": sent}

    @staticmethod
    async def _persist_outbound_conversation_mapping(
        *,
        db: Session,
        instance_id: str,
        platform_conversation_id: str,
        chatwoot_conversation_id: str,
        chatwoot_contact_id: Optional[str],
        chatwoot_inbox_id: Optional[str],
    ) -> None:
        """Commit mapping changes before any platform/network await.

        PostgreSQL mapping writes run in a short worker-thread transaction so
        a contended row lock cannot block the asyncio event loop.  SQLite tests
        keep using their existing session because the StaticPool connection is
        intentionally shared and is not safe to use concurrently in a thread.
        """

        def persist_with_session(mapping_db: Session) -> None:
            try:
                ConversationMappingService().upsert(
                    mapping_db,
                    instance_id=str(instance_id),
                    platform_conversation_id=str(platform_conversation_id),
                    chatwoot_conversation_id=str(chatwoot_conversation_id),
                    chatwoot_contact_id=chatwoot_contact_id,
                    chatwoot_inbox_id=chatwoot_inbox_id,
                    promote=False,
                )
                mapping_db.commit()
            except Exception:
                mapping_db.rollback()
                raise

        dialect_obj = getattr(getattr(db, "bind", None), "dialect", None)
        dialect = str(getattr(dialect_obj, "name", "") or "")
        if dialect == "postgresql":
            def persist_postgresql() -> None:
                with SessionLocal() as mapping_db:
                    persist_with_session(mapping_db)

            await asyncio.to_thread(persist_postgresql)
            # The request/background session may have cached the old mapping.
            db.expire_all()
            return

        persist_with_session(db)

    async def _handle_platform_message_deleted(
        self,
        *,
        db: Session,
        instance: Instance,
        instance_key: str,
        client: ChatwootClient,
        account_id: int,
        event: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Apply a Bale deletion to the already-mapped Chatwoot message."""
        platform_message_id = str(
            event.get("platform_message_id") or event.get("message_id") or ""
        ).strip()
        if not platform_message_id:
            return {"ok": True, "ignored": True, "reason": "delete_without_message_id"}

        query = (
            db.query(MessageMapping, Conversation)
            .join(Conversation, MessageMapping.conversation_id == Conversation.id)
            .filter(
                Conversation.instance_id == instance.id,
                MessageMapping.platform_message_id == platform_message_id,
            )
        )
        chat_id = str(event.get("chat_id") or "").strip()
        if chat_id:
            query = query.filter(Conversation.platform_conversation_id == chat_id)
        row = query.order_by(MessageMapping.created_at.desc()).first()
        if not row:
            logger.info(
                "chatwoot_bridge.platform_delete_no_mapping instance=%s chat_id=%s platform_message_id=%s",
                instance_key,
                chat_id,
                platform_message_id,
            )
            return {"ok": True, "ignored": True, "reason": "delete_mapping_not_found"}

        mapping, conversation = row
        state = dict(mapping.platform_payload_json or {})
        if state.get("deleted") is True:
            return {"ok": True, "ignored": True, "reason": "already_deleted"}

        batch_id = str(state.get('batch_message_id') or '').strip()
        chatwoot_message_id = str(mapping.chatwoot_message_id or batch_id or "").strip()
        chatwoot_conversation_id = str(
            conversation.chatwoot_conversation_id or ""
        ).strip()
        if not chatwoot_message_id.isdigit() or not chatwoot_conversation_id.isdigit():
            logger.warning(
                "chatwoot_bridge.platform_delete_invalid_mapping instance=%s platform_message_id=%s chatwoot_message_id=%s conversation_id=%s",
                instance_key,
                platform_message_id,
                chatwoot_message_id,
                chatwoot_conversation_id,
            )
            return {"ok": True, "ignored": True, "reason": "delete_mapping_invalid"}

        members = [member for member in db.query(MessageMapping).filter(
            MessageMapping.conversation_id == conversation.id,
            MessageMapping.direction == MessageDirection.chatwoot_to_platform,
        ).all() if str((member.platform_payload_json or {}).get('batch_message_id') or '') == batch_id] if batch_id else []
        primary = next((member for member in members if member.chatwoot_message_id), None)
        ledger = self._bale_outbound.state(primary) if primary else {}
        multipart = len(members) > 1 or len(ledger.get('plan') or []) > 1
        try:
            if multipart:
                part = str(state.get('batch_part') or '')
                if part != 'text' and not re.fullmatch(r'media:[1-9]\d*', part):
                    raise RuntimeError('delete_attachment_mapping_unavailable')
                await client.delete_message_part(account_id, int(chatwoot_conversation_id), int(chatwoot_message_id),
                    part=part, remove_content=part == 'text' or (part == ledger.get('primary_part') and 'text' not in ledger.get('plan', [])))
            else:
                await client.delete_message(
                account_id=account_id,
                conversation_id=int(chatwoot_conversation_id),
                message_id=int(chatwoot_message_id),
                )
        except httpx.HTTPStatusError as exc:
            # A 404 means Chatwoot already deleted the row. Treat it as an
            # idempotent success and remember that state locally.
            if multipart or exc.response.status_code != 404:
                raise

        state["deleted"] = True
        mapping.platform_payload_json = state
        db.commit()
        logger.info(
            "chatwoot_bridge.platform_delete_synced instance=%s chatwoot_message_id=%s platform_message_id=%s",
            instance_key,
            chatwoot_message_id,
            platform_message_id,
        )
        return {
            "ok": True,
            "status": "delete_propagated",
            "chatwoot_message_id": chatwoot_message_id,
            "platform_message_id": platform_message_id,
        }

    async def _sync_bale_contact_peer_metadata(
        self,
        client: ChatwootClient,
        *,
        account_id: int,
        contact_id: int,
        chat_id: str,
        peer_type: str,
        sendability: Optional[str],
        restriction_reason: Optional[str] = None,
    ) -> None:
        """Expose stable peer type and mutable sendability in Chatwoot."""
        normalized_type = str(peer_type or "").strip().lower()
        if normalized_type == "private":
            normalized_type = "user"
        cache_key = f"{account_id}:{contact_id}:{chat_id}:{normalized_type}:{sendability}:{restriction_reason}"
        if self._contact_peer_metadata_checks.get(cache_key):
            return
        self._contact_peer_metadata_checks.set(cache_key, True)
        try:
            current = await client.get_contact(account_id, contact_id)
            current_payload = current.get("payload") if isinstance(current, dict) else None
            if not isinstance(current_payload, dict):
                current_payload = current if isinstance(current, dict) else {}
            current_identifier = str(current_payload.get("identifier") or "").strip()
            # A Chatwoot contact can be shared across inboxes. Never overwrite
            # an Enterprise/Eitaa/Telegram identifier owned by another flow.
            if current_identifier and not current_identifier.upper().startswith("BALE_PV:"):
                return

            attributes = current_payload.get("custom_attributes")
            attributes = dict(attributes) if isinstance(attributes, dict) else {}
            if normalized_type in ("user", "group", "channel"):
                attributes["bale_peer_type"] = normalized_type
            if sendability:
                attributes["bale_sendability"] = sendability
            else:
                attributes.setdefault("bale_sendability", "unknown")
            if restriction_reason:
                attributes["bale_send_restriction_reason"] = restriction_reason
            elif sendability == "allowed":
                attributes.pop("bale_send_restriction_reason", None)

            await client.update_contact(account_id, contact_id, {"custom_attributes": attributes})
        except Exception as exc:
            self._contact_peer_metadata_checks.pop(cache_key)
            logger.warning(
                "chatwoot_bridge.bale_contact_peer_metadata_failed contact_id=%s error=%s",
                contact_id,
                exc,
            )

    # ------------------------------------------------------------------
    # Chatwoot helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _prepare_adapter_outbound(adapter: Any, peer_id: str) -> None:
        """Run a platform's optional read-receipt/typing pre-send policy."""
        prepare = getattr(adapter, "prepare_outbound", None)
        if prepare is None:
            return
        try:
            await prepare(str(peer_id))
        except Exception as exc:
            # A cosmetic/read-state failure must not prevent an agent reply.
            logger.warning("adapter_pre_send_policy_failed peer_id=%s error=%s", peer_id, exc)

    @staticmethod
    async def _finish_adapter_outbound(adapter: Any, peer_id: str) -> None:
        """Run a platform's optional post-send cleanup without masking delivery."""
        finish = getattr(adapter, "finish_outbound", None)
        if finish is None:
            return
        try:
            await finish(str(peer_id))
        except Exception as exc:
            logger.debug("adapter_post_send_policy_failed peer_id=%s error=%s", peer_id, exc)

    def _chatwoot_client_for_instance(
        self,
        db: Session,
        instance_key: str,
    ) -> tuple[Instance, Dict[str, Any], ChatwootClient]:
        instance = db.query(Instance).filter(Instance.instance_key == instance_key).first()
        if not instance:
            raise RuntimeError(f"Instance '{instance_key}' not found")
        chatwoot_cfg = encryptor.decrypt_json(instance.chatwoot_config_encrypted)
        return instance, chatwoot_cfg, self._get_chatwoot_client(chatwoot_cfg)

    def _get_chatwoot_client(self, chatwoot_cfg: Dict[str, Any]) -> ChatwootClient:
        """Return a cached Chatwoot client per base_url/token.

        Mirrors the TTLCache pattern in BridgeService so the same instance
        reuses one httpx.AsyncClient (keep-alive) instead of building a new,
        never-closed client per message.
        """
        base_url = str(chatwoot_cfg.get("base_url") or "").rstrip("/")
        token = str(chatwoot_cfg.get("api_access_token") or chatwoot_cfg.get("token") or "")
        key = f"{base_url}::{token}"
        client = self._clients.get(key)
        if client is None:
            client = ChatwootClient(base_url=base_url, token=token, timeout=30)
            self._clients.set(key, client)
        return client

    async def _get_or_create_contact(
        self,
        client: ChatwootClient,
        *,
        account_id: int,
        inbox_id: int,
        chat_id: str,
        from_name: str,
        phone_number: Optional[str] = None,
        chat_type: str = "private",
        platform_key: str = "bale_pv_enterprise",
        avatar_bytes: Optional[bytes] = None,
        avatar_filename: str = "avatar.jpg",
        db: Optional[Session] = None,
        instance: Optional[Instance] = None,
    ) -> tuple[int, bool]:
        """Resolve a durable local identity, then optionally upload a new avatar."""
        if db is None or instance is None:
            raise ValueError("contact_resolution_requires_instance_database")
        legacy = connector_registry.prefixed_source_id(platform_key, chat_id)
        identifiers = (legacy,)
        if platform_key == "bale_pv_enterprise":
            token = {"private": "USER", "user": "USER", "group": "GROUP", "channel": "CHANNEL"}.get(chat_type)
            if token:
                identifiers = (connector_registry.prefixed_source_id(platform_key, f"{token}:{chat_id}"), legacy)
        payload: Dict[str, Any] = {"name": from_name}
        if phone_number:
            payload["phone_number"] = phone_number
        if platform_key == "bale_pv_enterprise":
            payload["custom_attributes"] = {
                "bale_peer_type": chat_type, "bale_sendability": "unknown",
            }
        cid, created = await contact_identity.resolve(
            db, client, instance_id=str(instance.id), account_id=account_id,
            inbox_id=inbox_id, peer_id=chat_id, payload=payload,
            legacy_identifiers=identifiers, peer_type=chat_type,
        )
        if created and avatar_bytes:
            try:
                await client.update_contact_avatar(account_id, cid, avatar_bytes, filename=avatar_filename)
            except Exception as exc:
                logger.warning("chatwoot_bridge.avatar_upload_failed contact_id=%s error=%s", cid, exc)
        return cid, created

    async def _get_or_create_conversation(
        self,
        db: Session,
        client: ChatwootClient,
        *,
        instance: Instance,
        account_id: int,
        inbox_id: int,
        contact_id: int,
        chat_id: str,
        chatwoot_config: Optional[Dict[str, Any]] = None,
    ) -> Conversation:
        """Apply the latest inbox policy and preserve historical message mappings."""
        config = chatwoot_config if chatwoot_config is not None else encryptor.decrypt_json(instance.chatwoot_config_encrypted)
        reopen = reopen_enabled(config, inbox_id)
        existing = (
            db.query(Conversation)
            .filter(
                Conversation.instance_id == instance.id,
                Conversation.platform_conversation_id == chat_id,
                Conversation.is_active.is_(True),
                or_(Conversation.chatwoot_inbox_id == str(inbox_id), Conversation.chatwoot_inbox_id.is_(None)),
            )
            .order_by(Conversation.updated_at.desc())
            .first()
        )

        # Read remote status too: a missed resolution webhook must not silently
        # reopen a ticket when the operator selected "new conversation".
        try:
            contact_ids = self._verified_peer_contacts(db, client, instance.id, account_id, chat_id, contact_id)
            rows = []
            for candidate_id in contact_ids:
                remote_convs = await client.list_contact_conversations(account_id, int(candidate_id))
                rows.extend({**item, '_wootify_contact_id': candidate_id}
                            for item in self._extract_conversation_list(remote_convs))
        except httpx.HTTPStatusError as exc:
            if existing and exc.response is not None and exc.response.status_code == 404:
                return existing  # Posting invokes the existing deleted-contact recovery.
            raise
        mapped = None
        if existing:
            mapped = next((row for row in rows if str(row.get("inbox_id")) == str(inbox_id)
                           and str(row.get("id")) == str(existing.chatwoot_conversation_id)), None)
        # Retain the previous 404-on-post recovery when a remote listing cannot
        # identify the active mapping; it will recreate a truly deleted ticket.
        if existing and not mapped:
            return existing
        selected = mapped
        if not mapped or str(mapped.get("status")).strip().lower() in {"resolved", "closed", "1"}:
            selected = select_conversation(rows, inbox_id, reopen)
        if selected:
            conv_id = self._extract_id(selected)
            if conv_id:
                if str(selected.get("status")).strip().lower() in {"resolved", "closed", "1"}:
                    # Explicitly set open (not an implicit flip). On failure the
                    # inbound delivery queue retries without posting the message.
                    await client.toggle_conversation_status(account_id, int(conv_id), "open")
                return self._ensure_local_conversation(db, instance, chat_id, conv_id,
                                                       selected.get('_wootify_contact_id', contact_id), inbox_id)

        created = await client.create_conversation(
            account_id,
            {"contact_id": str(contact_id), "inbox_id": str(inbox_id)},
        )
        conv_id = self._extract_id(created) or self._extract_id((created or {}).get("payload"))
        if not conv_id:
            raise RuntimeError("Failed to create Chatwoot conversation")
        return self._ensure_local_conversation(db, instance, chat_id, conv_id, contact_id, inbox_id)

    @staticmethod
    def _verified_peer_contacts(db, client, instance_id, account_id, peer_id, fallback_contact_id):
        """Only canonical/verified aliases may participate in conversation reuse."""
        mapping = ContactMappingRepository(db).get(instance_id, str(peer_id))
        ids = {str(fallback_contact_id)}
        if mapping:
            scope = contact_scope(client, account_id)
            if mapping.chatwoot_scope and mapping.chatwoot_scope != scope:
                raise ContactMappingConflict('chatwoot_account_changed_for_contact_mapping')
            ids.add(str(mapping.chatwoot_contact_id))
            ids.update(str(row.chatwoot_contact_id) for row in db.query(ContactAlias).filter_by(
                instance_id=str(instance_id), platform_contact_id=str(peer_id), chatwoot_scope=scope,
            ).filter(ContactAlias.verification_method != 'retired_contact').all())
        return sorted(ids, key=int)

    async def conversation_policy_snapshot(self, db, instance_key, payload, token):
        """Authenticate Chatvand and resolve a recipient before it creates a ticket.

        This returns identity/policy only; it never creates a conversation or
        sends a platform message. Authentication uses the existing inbox HMAC
        secret fetched from the configured Chatwoot account, not caller URLs.
        """
        from fastapi import HTTPException
        instance, config, client = self._chatwoot_client_for_instance(db, instance_key)
        account_id, inbox_id = int(payload['account_id']), int(payload['inbox_id'])
        if account_id != int(config['account_id']) or inbox_id != int(config.get('inbox_id') or 0):
            raise HTTPException(403, 'conversation_policy_scope_mismatch')
        inbox = await client.get_inbox(account_id, inbox_id)
        expected = str(inbox.get('hmac_token') or '')
        if not expected or not token or not hmac.compare_digest(expected, token):
            raise HTTPException(403, 'conversation_policy_authentication_failed')
        platform = str(instance.platform_type.key)
        if platform not in {'bale_pv_enterprise', 'eitaa_pv_enterprise'}:
            return {'managed': False}
        contact_id = int(payload['contact_id'])
        contact = contact_identity._contact(await client.get_contact(account_id, contact_id))
        if int(contact['id']) != contact_id:
            raise ContactMappingConflict('chatwoot_contact_response_id_mismatch')
        mappings, scope = ContactMappingRepository(db), contact_scope(client, account_id)
        peer_id = mappings.unique_platform_id_for_chatwoot(instance.id, str(contact_id), chatwoot_scope=scope)
        if not peer_id:
            phone = self._normalize_bale_pv_phone(str(contact.get('phone_number') or ''))
            runtime = get_runtime(instance_key)
            if not phone or not runtime or runtime.status != 'open':
                raise HTTPException(409, 'recipient_identity_needs_verified_platform_phone')
            user = await runtime.adapter.resolve_phone_to_user(phone)
            if not user or not user.get('id'):
                raise HTTPException(409, 'recipient_phone_not_found_on_platform')
            peer_id = str(user['id'])
            canonical = mappings.get(instance.id, peer_id)
            if canonical and str(canonical.chatwoot_contact_id) != str(contact_id):
                mappings.save_verified_alias(instance.id, peer_id, str(contact_id), chatwoot_scope=scope,
                    verification_method='bale_phone' if platform == 'bale_pv_enterprise' else 'eitaa_phone')
            elif not canonical:
                mappings.save(instance.id, peer_id, str(contact_id), chatwoot_scope=scope, platform_contact_type='user')
            db.commit()
        canonical = mappings.get(instance.id, peer_id)
        if not canonical or (canonical.chatwoot_scope and canonical.chatwoot_scope != scope):
            raise ContactMappingConflict('conversation_policy_missing_scoped_identity')
        ids = self._verified_peer_contacts(db, client, instance.id, account_id, peer_id, contact_id)
        preferred = db.query(Conversation).filter(
            Conversation.instance_id == instance.id, Conversation.platform_conversation_id == peer_id,
            Conversation.is_active.is_(True), Conversation.chatwoot_contact_id.in_(ids),
            or_(Conversation.chatwoot_inbox_id == str(inbox_id), Conversation.chatwoot_inbox_id.is_(None)),
        ).order_by(Conversation.updated_at.desc()).first()
        return {'managed': True, 'account_id': account_id, 'inbox_id': inbox_id,
                'peer_key': f'{instance.id}:{peer_id}', 'contact_id': int(canonical.chatwoot_contact_id),
                'contact_ids': [int(value) for value in ids], 'reopen': reopen_enabled(config, inbox_id),
                'preferred_conversation_id': int(preferred.chatwoot_conversation_id) if preferred else None}

    async def _get_remote_conversation_status(
        self,
        client: ChatwootClient,
        account_id: int,
        contact_id: int,
        chatwoot_conversation_id: str,
        inbox_id: int,
    ) -> Optional[str]:
        """Return the remote status of a Chatwoot conversation, or None on error."""
        try:
            remote_convs = await client.list_contact_conversations(account_id, contact_id)
            target = str(chatwoot_conversation_id).strip()
            for item in self._extract_conversation_list(remote_convs):
                if (
                    str(item.get("inbox_id")) == str(inbox_id)
                    and str(self._extract_id(item) or "") == target
                ):
                    return str(item.get("status") or "").strip().lower() or None
        except Exception as exc:
            logger.debug(
                "chatwoot_bridge.get_remote_conversation_status_failed account_id=%s conv_id=%s error=%s",
                account_id,
                chatwoot_conversation_id,
                exc,
            )
        return None

    def _ensure_local_conversation(
        self,
        db: Session,
        instance: Instance,
        chat_id: str,
        chatwoot_conversation_id: Any,
        chatwoot_contact_id: Any,
        chatwoot_inbox_id: Any,
    ) -> Conversation:
        existing = ConversationMappingService().upsert(
            db, instance_id=instance.id, platform_conversation_id=chat_id,
            chatwoot_conversation_id=str(chatwoot_conversation_id),
            chatwoot_contact_id=str(chatwoot_contact_id), chatwoot_inbox_id=str(chatwoot_inbox_id),
        )
        db.commit()
        db.refresh(existing)
        return existing

    @staticmethod
    def _extract_conversation_list(resp: Any) -> List[Dict[str, Any]]:
        """Normalize the contact-conversations response to a list.

        Chatwoot returns ``{"payload": [...]}`` for
        ``GET /contacts/:id/conversations``; older code iterated the raw
        response only when it was a bare list, so the reuse-existing
        conversation fallback never matched and duplicate conversations
        were created.
        """
        if isinstance(resp, dict):
            resp = resp.get("payload")
        if not isinstance(resp, list):
            return []
        return [item for item in resp if isinstance(item, dict)]

    @staticmethod
    def _attachment_filename(att: Dict[str, Any], data_url: str) -> str:
        """Return a filename with a proper extension for a Chatwoot attachment.

        Chatwoot webhooks sometimes omit the extension or only provide a generic
        name. This helper falls back to the URL path or the attachment's
        content-type so Bale can render the file correctly.
        """
        return MediaNormalizer.attachment_filename(att, data_url)

    @staticmethod
    def _extract_chatwoot_attachments(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Return attachment dicts from a Chatwoot webhook payload.

        Chatwoot places attachments either directly on the payload or under
        ``payload["message"]["attachments"]``. The legacy
        ``conversation.messages[0].attachments`` path is also checked for
        backwards compatibility.
        """
        return ChatwootPayloadParser.extract_attachments(payload)

    @staticmethod
    def _unique_chatwoot_attachments(attachments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Keep one copy of each static attachment in a webhook payload."""
        unique: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for attachment in attachments:
            if not isinstance(attachment, dict):
                continue
            identity = attachment.get("id") or attachment.get("data_url") or attachment.get("file_url")
            if identity is not None:
                key = str(identity).strip()
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
            unique.append(attachment)
        return unique

    def _persist_mapping(
        self,
        db: Session,
        *,
        instance: Instance,
        conversation_id: str,
        direction: MessageDirection,
        message_kind: MessageKind,
        chatwoot_message_id: Optional[str],
        platform_message_id: Optional[str],
        chatwoot_parent_message_id: Optional[str] = None,
        platform_parent_message_id: Optional[str] = None,
        platform_payload_json: Optional[Dict[str, Any]] = None,
        chatwoot_payload_json: Optional[Dict[str, Any]] = None,
        status: MessageStatus = MessageStatus.sent,
    ) -> Optional[MessageMapping]:
        """Persist a message mapping, upserting on unique-key conflicts.

        The ``message_mappings`` table has unique constraints on
        ``(conversation_id, platform_message_id)`` and
        ``(conversation_id, chatwoot_message_id)``. Re-processing the same
        platform update (e.g. due to a failed offset commit or a retried poll)
        must not crash with an integrity error; instead we update the existing
        row or skip it if it is already marked as sent.
        """
        existing: Optional[MessageMapping] = None
        if platform_message_id:
            existing = (
                db.query(MessageMapping)
                .filter(
                    MessageMapping.conversation_id == str(conversation_id),
                    MessageMapping.platform_message_id == str(platform_message_id),
                )
                .first()
            )
        if not existing and chatwoot_message_id:
            existing = (
                db.query(MessageMapping)
                .filter(
                    MessageMapping.conversation_id == str(conversation_id),
                    MessageMapping.chatwoot_message_id == str(chatwoot_message_id),
                )
                .first()
            )

        if existing:
            if existing.status == MessageStatus.sent:
                logger.debug(
                    "chatwoot_bridge.mapping_duplicate_skip conversation_id=%s platform_message_id=%s chatwoot_message_id=%s",
                    conversation_id,
                    platform_message_id,
                    chatwoot_message_id,
                )
                return existing
            existing.direction = direction
            existing.message_kind = message_kind
            existing.chatwoot_message_id = chatwoot_message_id
            existing.platform_message_id = platform_message_id
            existing.chatwoot_parent_message_id = chatwoot_parent_message_id
            existing.platform_parent_message_id = platform_parent_message_id
            if platform_payload_json is not None:
                existing.platform_payload_json = platform_payload_json
            if chatwoot_payload_json is not None:
                existing.chatwoot_payload_json = chatwoot_payload_json
            existing.status = status
            db.add(existing)
            db.commit()
            db.refresh(existing)
            return existing

        mapping = MessageMapping(
            conversation_id=conversation_id,
            direction=direction,
            message_kind=message_kind,
            chatwoot_message_id=chatwoot_message_id,
            platform_message_id=platform_message_id,
            chatwoot_parent_message_id=chatwoot_parent_message_id,
            platform_parent_message_id=platform_parent_message_id,
            platform_payload_json=platform_payload_json,
            chatwoot_payload_json=chatwoot_payload_json,
            status=status,
        )
        db.add(mapping)
        db.commit()
        db.refresh(mapping)
        return mapping

    def _is_duplicate_outbound_delivery(
        self,
        db: Session,
        *,
        instance: Instance,
        peer_id: str,
        payload: Dict[str, Any],
        content: str,
        is_template_or_bot: bool,
    ) -> Optional[str]:
        """Return a reason string if this outbound delivery is a duplicate.

        Two checks, both backed by the outbound MessageMappings written after
        each successful send (and both race-free thanks to the
        per-conversation delivery lock in the controller):

        1. Same Chatwoot message id already delivered (webhook redelivery).
        2. Template/automation double-fire: TotalMessenger/Chatvand can
           create an inbox greeting twice milliseconds apart (the two rows
           get different message ids, so check 1 cannot catch it) — skip an
           identical template/bot text delivered for this conversation in the
           last 60 seconds.
        """
        conversation = (
            db.query(Conversation)
            .filter(
                Conversation.instance_id == instance.id,
                Conversation.platform_conversation_id == peer_id,
                Conversation.is_active.is_(True),
            )
            .filter(Conversation.chatwoot_conversation_id == str(MessagePayloadParser.extract_conversation_id(payload)))
            .order_by(Conversation.id.desc())
            .first()
        )
        if conversation is None:
            return None

        outbound = db.query(MessageMapping).filter(
            MessageMapping.conversation_id == str(conversation.id),
            MessageMapping.direction == MessageDirection.chatwoot_to_platform,
        )

        message_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        chatwoot_message_id = self._extract_id(payload) or self._extract_id(message_obj)
        already_sent = outbound.filter(
            MessageMapping.chatwoot_message_id == str(chatwoot_message_id)
        ).first() if chatwoot_message_id else None
        if already_sent and (already_sent.platform_payload_json or {}).get("delivery_complete", True):
            return "chatwoot_message_already_delivered"

        if not is_template_or_bot or not content.strip():
            return None
        if self._extract_source_id(payload):
            return None
        window_start = dt.datetime.utcnow() - dt.timedelta(seconds=60)
        recent = (
            outbound.filter(MessageMapping.created_at >= window_start)
            .order_by(MessageMapping.created_at.desc())
            .limit(20)
            .all()
        )
        for row in recent:
            if (row.platform_payload_json or {}).get("delivery_complete") is False:
                continue
            if str((row.platform_payload_json or {}).get("text") or "").strip() == content.strip():
                return "template_content_recently_delivered"
        return None

    @staticmethod
    def _extract_platform_rid(send_result: Any) -> Optional[str]:
        """Extract the Bale message rid from a nested adapter/connector result.

        Adapter methods return ``{"ok": True, "result": <connector result>}``
        and connector sends return ``{"ok": True, "result": {"rid": ...}}``,
        so the rid lives two levels down.
        """
        if not isinstance(send_result, dict):
            return None
        result = send_result.get("result")
        if isinstance(result, dict):
            rid = result.get("rid") or result.get("message_id")
            if rid is None and isinstance(result.get("result"), dict):
                rid = result["result"].get("rid") or result["result"].get("message_id")
            if rid is not None:
                return str(rid)
        return None

    def _persist_outbound_mappings(
        self,
        db: Session,
        *,
        instance: Instance,
        peer_id: str,
        chatwoot_message_id: Optional[int],
        sent: List[Dict[str, Any]],
        text: str,
        message_kind: MessageKind,
        chatwoot_conversation_id: Optional[str] = None,
    ) -> None:
        """Persist MessageMapping rows for Chatwoot-originated outbound sends.

        Links the Chatwoot message id (from the webhook payload) to the
        platform rid returned by the send ack so that:

        * a later outgoing echo of the same Bale message hits the
          ``duplicate_platform_message_skip`` path instead of posting a
          second copy (the stored ``platform_payload_json`` text matches the
          echo text, so it is not misread as an edit), and
        * agent replies to this message can be threaded back to the Bale rid.
        """
        if not chatwoot_message_id:
            return
        query = db.query(Conversation)
        if chatwoot_conversation_id:
            query = query.filter(Conversation.chatwoot_conversation_id == str(chatwoot_conversation_id))
        conversation = (
            query
            .filter(
                Conversation.instance_id == instance.id,
                Conversation.platform_conversation_id == str(peer_id),
                Conversation.is_active.is_(True),
            )
            .order_by(Conversation.id.desc())
            .first()
        )
        if conversation is None:
            return
        primary_mapped = False
        for item in sent:
            result = item.get("result") if isinstance(item, dict) else None
            rid = self._extract_platform_rid(item)
            if not rid:
                continue
            connector_result = result.get("result") if isinstance(result, dict) else None
            additional_message_ids = (
                [str(mid) for mid in connector_result.get("additional_message_ids", [])]
                if isinstance(connector_result, dict)
                else []
            )
            # Instagram sends a media caption as a preceding text DM. Keep the
            # media echo's text empty, otherwise the poller sees it as an edit
            # of the caption and creates an unnecessary Chatwoot edit-reply.
            primary_text = "" if message_kind == MessageKind.media and additional_message_ids else text or ""
            mapping = self._persist_mapping(
                db,
                instance=instance,
                conversation_id=str(conversation.id),
                direction=MessageDirection.chatwoot_to_platform,
                message_kind=message_kind,
                chatwoot_message_id=str(chatwoot_message_id) if not primary_mapped else None,
                platform_message_id=rid,
                platform_payload_json={"text": primary_text, "additional_message_ids": additional_message_ids},
            )
            primary_mapped = primary_mapped or mapping is not None
            if mapping:
                logger.debug(
                    "chatwoot_bridge.outbound_mapping_persisted instance=%s conversation_id=%s chatwoot_message_id=%s platform_message_id=%s",
                    instance.instance_key,
                    conversation.id,
                    chatwoot_message_id,
                    rid,
                )
            # These IDs belong to the caption text, not the attachment. They
            # need their own platform-only mappings so their Instagram echoes
            # are deduplicated without violating the one-Chatwoot-message
            # unique constraint above.
            for additional_id in additional_message_ids:
                self._persist_mapping(
                    db,
                    instance=instance,
                    conversation_id=str(conversation.id),
                    direction=MessageDirection.chatwoot_to_platform,
                    message_kind=MessageKind.text,
                    chatwoot_message_id=None,
                    platform_message_id=additional_id,
                    platform_parent_message_id=rid,
                    platform_payload_json={"text": text or ""},
                )

    async def _handle_platform_message_edit_as_reply(
        self,
        *,
        db: Session,
        instance: Instance,
        instance_key: str,
        client: ChatwootClient,
        account_id: int,
        conversation_id: int,
        existing_mapping: MessageMapping,
        new_text: str,
        event: Dict[str, Any],
        source_id: str,
    ) -> Dict[str, Any]:
        """Post an edited message as a reply to the original Chatwoot message.

        Chatwoot has no public API to update existing message content. When an
        inbound Bale message is edited we create a new incoming message that is
        threaded as a reply to the original Chatwoot message.
        """
        original_chatwoot_message_id = existing_mapping.chatwoot_message_id
        if not original_chatwoot_message_id:
            logger.warning(
                "chatwoot_bridge.edit_no_chatwoot_id instance=%s platform_message_id=%s",
                instance_key,
                existing_mapping.platform_message_id,
            )
            return {
                "ok": False,
                "detail": "no_original_chatwoot_message_id",
                "chatwoot_conversation_id": conversation_id,
            }

        try:
            original_chatwoot_message_id_int = int(original_chatwoot_message_id)
        except (ValueError, TypeError):
            return {
                "ok": False,
                "detail": "invalid_original_chatwoot_message_id",
                "chatwoot_conversation_id": conversation_id,
            }

        attachments = event.get("attachments") or []
        reply_data: Dict[str, Any] = {
            "content": f"edited : {new_text}",
            "message_type": "incoming",
            "private": False,
            "source_id": f"{source_id}:edit",
            "content_attributes": {
                "in_reply_to": original_chatwoot_message_id_int,
            },
        }

        try:
            result = await self._post_message_to_chatwoot(
                client, account_id, conversation_id, reply_data, attachments
            )
        except httpx.HTTPStatusError as exc:
            logger.exception(
                "chatwoot_bridge.edit_reply_post_failed instance=%s conversation_id=%s error=%s",
                instance_key,
                conversation_id,
                exc,
            )
            return {
                "ok": False,
                "detail": f"post_failed: {exc}",
                "chatwoot_conversation_id": conversation_id,
            }

        edited_chatwoot_message_id = self._extract_id(result)

        # Store a mapping for the edit-reply so it is tracked too.
        self._persist_mapping(
            db,
            instance=instance,
            conversation_id=str(existing_mapping.conversation_id),
            direction=MessageDirection.platform_to_chatwoot,
            message_kind=MessageKind.text if not attachments else MessageKind.media,
            chatwoot_message_id=str(edited_chatwoot_message_id) if edited_chatwoot_message_id else None,
            platform_message_id=f"{existing_mapping.platform_message_id}:edit:{event.get('date', '')}",
            platform_payload_json={"text": new_text, "edit_reply": True},
        )

        # Refresh the original mapping snapshot so later comparisons use the
        # latest text and we do not create duplicate edit-replies on retries.
        existing_mapping.platform_payload_json = {**(existing_mapping.platform_payload_json or {}), "text": new_text}
        db.commit()

        logger.info(
            "chatwoot_bridge.edit_replied instance=%s original_chatwoot_message_id=%s edited_chatwoot_message_id=%s platform_message_id=%s",
            instance_key,
            original_chatwoot_message_id,
            edited_chatwoot_message_id,
            existing_mapping.platform_message_id,
        )
        return {
            "ok": True,
            "status": "edit_replied",
            "original_chatwoot_message_id": str(original_chatwoot_message_id),
            "edited_chatwoot_message_id": edited_chatwoot_message_id,
            "chatwoot_conversation_id": conversation_id,
        }

    @staticmethod
    def _extract_peer_id(payload: Dict[str, Any]) -> Optional[str]:
        return ChatwootPayloadParser.extract_peer_id(payload, connector_registry.all_prefixes())

    @staticmethod
    def _strip_source_prefix(value: str) -> str:
        return ChatwootPayloadParser.strip_source_prefix(value, connector_registry.all_prefixes())

    @staticmethod
    def _extract_source_id(payload: Any) -> Optional[str]:
        """Return the Chatwoot source_id from a webhook payload if present."""
        return ChatwootPayloadParser.extract_source_id(payload)

    @staticmethod
    def _extract_id(response: Any) -> Optional[int]:
        return ChatwootPayloadParser.extract_id(response)

    @staticmethod
    def _extract_chatwoot_sender(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Return the sender meta dict from a Chatwoot webhook payload."""
        return ChatwootPayloadParser.extract_sender(payload)

    @staticmethod
    def _normalize_chatwoot_message_type(value: Any) -> str:
        """Normalize Chatwoot message_type values across enum/string shapes."""
        return ChatwootPayloadParser.normalize_message_type(value)

    @staticmethod
    def _is_chatwoot_bot_sender(payload: Dict[str, Any]) -> bool:
        """Detect Chatwoot automation/bot senders in webhook payloads.

        Chatwoot exposes bot/automation authors either in the top-level sender
        object or under ``message.sender``. Accepted type values include
        ``agent_bot``, ``bot``, and ``automation``.
        """
        return ChatwootPayloadParser.is_bot_sender(payload)

    @staticmethod
    def _is_generic_contact_name(value: Optional[str]) -> bool:
        """Return True if the Chatwoot contact name is a generated placeholder."""
        return ChatwootPayloadParser.is_generic_contact_name(value)

    def _delivery_rows(self, db: Session, instance_key: str, payload: Dict[str, Any]) -> list[ChatwootWebhookDelivery]:
        message_id = str(MessagePayloadParser.extract_message_id(payload) or '')
        conversation_id = str(MessagePayloadParser.extract_conversation_id(payload) or '')
        return [row for row in db.query(ChatwootWebhookDelivery).filter_by(instance_key=instance_key).all()
                if str(MessagePayloadParser.extract_message_id(row.payload_json or {})) == message_id
                and str(MessagePayloadParser.extract_conversation_id(row.payload_json or {})) == conversation_id]

    def _remember_failure_note(self, db: Session, instance_key: str, payload: Dict[str, Any], note_id: int) -> None:
        for row in self._delivery_rows(db, instance_key, payload):
            stored = dict(row.payload_json or {})
            ids = set(stored.get('_wootify_failure_note_ids') or [])
            ids.add(int(note_id))
            stored['_wootify_failure_note_ids'] = sorted(ids)
            row.payload_json = stored
        instance = db.query(Instance).filter_by(instance_key=instance_key).one_or_none()
        receipt = self._bale_outbound.mapping(db, instance, payload) if instance is not None else None
        ledger = self._bale_outbound.state(receipt) if receipt is not None else {}
        if ledger:
            ledger['failure_note_ids'] = sorted(set(ledger.get('failure_note_ids') or []) | {int(note_id)})
            self._bale_outbound.save(db, receipt, ledger)
        else:
            db.commit()

    async def _find_tagged_failure_notes(self, client: ChatwootClient, account_id: int, conversation_id: int,
                                          instance_key: str, message_id: str, *, before: Optional[int] = None) -> list[int]:
        found: set[int] = set()
        # Stored IDs are primary; bounded metadata scanning recovers an accepted
        # note whose HTTP response was lost, without matching arbitrary note text.
        for _ in range(5):
            response = await client.list_conversation_messages(account_id, conversation_id, **({'before': before} if before else {}))
            rows = response.get('payload') if isinstance(response, dict) else response
            if not isinstance(rows, list) or not rows:
                break
            valid_ids = []
            for note in rows:
                if not isinstance(note, dict) or not str(note.get('id') or '').isdigit():
                    continue
                valid_ids.append(int(note['id']))
                attributes = note.get('content_attributes') or {}
                marker = attributes.get('wootify_delivery_failure') if isinstance(attributes, dict) else {}
                if (note.get('private') is True and isinstance(marker, dict)
                        and marker.get('instance_key') == instance_key and str(marker.get('message_id')) == message_id):
                    found.add(int(note['id']))
            if not valid_ids or min(valid_ids) == before or (message_id.isdigit() and min(valid_ids) <= int(message_id)):
                break
            before = min(valid_ids)
        else:
            raise FailureNoteScanPending(sorted(found), before)
        return sorted(found)

    async def _remove_delivery_failure_notes(self, db: Session, instance: Instance, client: ChatwootClient,
                                              config: Dict[str, Any], payload: Dict[str, Any]) -> None:
        message_id = str(MessagePayloadParser.extract_message_id(payload) or '')
        conversation_id = int(MessagePayloadParser.extract_conversation_id(payload))
        rows = self._delivery_rows(db, instance.instance_key, payload)
        receipt = self._bale_outbound.mapping(db, instance, payload)
        ledger = self._bale_outbound.state(receipt) if receipt is not None else {}
        note_ids = {int(note_id) for row in rows for note_id in (row.payload_json or {}).get('_wootify_failure_note_ids', [])}
        note_ids.update(int(note_id) for note_id in ledger.get('failure_note_ids', []))
        # Ordinary confirmed successes do not scan Chatwoot. Native Retry starts
        # one legacy recovery scan; the durable ledger resumes it even when the
        # original queue rows and their note metadata are no longer available.
        scan_rows = [row for row in rows if (row.payload_json or {}).get('_wootify_failure_note_scan_before')
                     or ((row.payload_json or {}).get('_wootify_failure_note_attempted') and not (row.payload_json or {}).get('_wootify_failure_note_ids'))]
        durable_scan = ledger.get('failure_note_scan_before') or (
            ledger.get('failure_note_attempted') and not ledger.get('failure_note_ids'))
        retry_scan = (self._bale_outbound.platform_key(instance) == 'bale_pv_enterprise'
                      and payload.get('wootify_retry') is True and ledger.get('complete') is True
                      and ledger.get('failure_note_scan_complete') is not True)
        should_scan = bool(scan_rows or durable_scan or retry_scan)
        if should_scan:
            cursors = [int(row.payload_json['_wootify_failure_note_scan_before']) for row in scan_rows
                       if row.payload_json.get('_wootify_failure_note_scan_before')]
            if ledger.get('failure_note_scan_before'):
                cursors.append(int(ledger['failure_note_scan_before']))
            cursor = min(cursors or [0]) or None
            try:
                note_ids.update(await self._find_tagged_failure_notes(client, int(config['account_id']), conversation_id,
                    instance.instance_key, message_id, before=cursor))
            except FailureNoteScanPending as pending:
                note_ids.update(pending.note_ids)
                for row in rows:
                    row.payload_json = {**(row.payload_json or {}), '_wootify_failure_note_ids': sorted(note_ids),
                                        '_wootify_failure_note_scan_before': pending.before}
                if ledger:
                    ledger['failure_note_ids'] = sorted(note_ids)
                    ledger['failure_note_scan_before'] = pending.before
                    self._bale_outbound.save(db, receipt, ledger)
                else:
                    db.commit()
                raise
        if note_ids or should_scan:
            # Checkpoint discovered IDs before the first DELETE. A transient
            # cleanup failure is then resumable by any repeated confirmation.
            for row in rows:
                row.payload_json = {**(row.payload_json or {}), '_wootify_failure_note_ids': sorted(note_ids),
                                    '_wootify_failure_note_attempted': True}
                row.payload_json.pop('_wootify_failure_note_scan_before', None)
            if ledger:
                ledger['failure_note_ids'] = sorted(note_ids)
                ledger['failure_note_attempted'] = True
                ledger.pop('failure_note_scan_before', None)
                self._bale_outbound.save(db, receipt, ledger)
            else:
                db.commit()
        for note_id in sorted(note_ids):
            await client.delete_delivery_failure_note(int(config['account_id']), conversation_id, note_id)
        for row in rows:
            stored = dict(row.payload_json or {})
            stored['_wootify_failure_note_ids'] = []
            stored.pop('_wootify_failure_note_attempted', None)
            stored.pop('_wootify_failure_note_scan_before', None)
            row.payload_json = stored
        if ledger:
            ledger['failure_note_ids'] = []
            ledger.pop('failure_note_attempted', None)
            ledger.pop('failure_note_scan_before', None)
            if should_scan:
                ledger['failure_note_scan_complete'] = True
            self._bale_outbound.save(db, receipt, ledger)
        else:
            db.commit()

    async def _notify_delivery_failure(
        self,
        client: ChatwootClient,
        account_id: int,
        payload: Dict[str, Any],
        peer_id: Optional[str],
        exc: Exception,
        *,
        platform_type: Any = None,
        db: Optional[Session] = None,
        retryable: bool = False,
    ) -> None:
        """Post a private note to the Chatwoot conversation when delivery fails.

        Webhook deliveries are acknowledged before the platform send runs
        (background task), so without this note an agent would never see that
        their message was not delivered.  Private notes do not retrigger the
        webhook loop (private messages are skipped by handle_chatwoot_webhook).
        Bale/Eitaa persist reporting failures for bookkeeping-only queue retries.
        Other platforms retain their existing best-effort notification policy.
        """
        try:
            conversation = payload.get("conversation") if isinstance(payload, dict) else None
            conversation_id = None
            if isinstance(conversation, dict):
                conversation_id = conversation.get("id")
            if conversation_id is None:
                conversation_id = payload.get("conversation_id")
            if not conversation_id:
                return
            recipient = peer_id or "unknown recipient"
            platform_key = str(getattr(platform_type, "key", platform_type) or "").strip().lower()
            platform_name = {
                "instagram_pv_enterprise": "Instagram",
                "bale_pv_enterprise": "Bale PV",
                "eitaa_pv_enterprise": "Eitaa PV",
            }.get(platform_key, "platform")
            message_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            source_message_id = self._extract_id(payload) or self._extract_id(message_obj) or "unknown"
            instance_key = str(payload.get('_wootify_instance_key') or '')
            status_error = None
            managed_bale = db is not None and platform_key in CONFIRMED_DELIVERY_PLATFORMS and bool(instance_key)
            delivery_row = None
            delivery_state = {}
            if managed_bale:
                instance = db.query(Instance).filter_by(instance_key=instance_key).one_or_none()
                delivery_row = self._bale_outbound.mapping(db, instance, payload) if instance is not None else None
                delivery_state = self._bale_outbound.state(delivery_row) if delivery_row is not None else {}
            if managed_bale and not retryable:
                for row in self._delivery_rows(db, instance_key, payload):
                    row.payload_json = {**(row.payload_json or {}), '_wootify_terminal_failure': {
                        'error': str(exc)[:1000], 'peer_id': peer_id}}
                db.commit()

            # Use Chatwoot's native external-delivery failure state in
            # addition to the human-visible private note. This makes the
            # original bubble red and enables Chatwoot's Retry action, which
            # re-emits the same API-inbox message through our webhook.
            status_updater = getattr(client, "update_message_status", None)
            if status_updater is not None and source_message_id != "unknown":
                try:
                    raw_error = re.sub(r"https?://\S+", "[redacted URL]", str(exc))
                    external_error = (
                        f"{platform_name}: {type(exc).__name__}: {raw_error}"
                    )[:500]
                    await status_updater(
                        account_id,
                        int(conversation_id),
                        int(source_message_id),
                        status="failed",
                        external_error=external_error,
                    )
                    logger.info(
                        "chatwoot_bridge.delivery_status_failed account_id=%s conversation_id=%s message_id=%s",
                        account_id,
                        conversation_id,
                        source_message_id,
                    )
                except Exception as status_exc:
                    status_error = status_exc
                    logger.warning(
                        "chatwoot_bridge.delivery_status_update_failed account_id=%s conversation_id=%s message_id=%s error=%s",
                        account_id,
                        conversation_id,
                        source_message_id,
                        status_exc,
                    )
            note_key = "|".join(
                (
                    str(account_id),
                    str(conversation_id),
                    str(source_message_id),
                    platform_key or "platform",
                    type(exc).__name__,
                    str(exc)[:160],
                )
            )
            if managed_bale:
                known = [note_id for row in self._delivery_rows(db, instance_key, payload)
                         for note_id in (row.payload_json or {}).get('_wootify_failure_note_ids', [])]
                known.extend(delivery_state.get('failure_note_ids') or [])
                if known:
                    if status_error and managed_bale:
                        raise DeliveryStatusSyncError('Cannot mark the failed platform message red in Chatwoot') from status_error
                    return
                cursors = [int(row.payload_json['_wootify_failure_note_scan_before']) for row in self._delivery_rows(db, instance_key, payload)
                           if row.payload_json.get('_wootify_failure_note_scan_before')]
                if delivery_state.get('failure_note_scan_before'):
                    cursors.append(int(delivery_state['failure_note_scan_before']))
                cursor = min(cursors or [0]) or None
                try:
                    found = await self._find_tagged_failure_notes(client, account_id, int(conversation_id), instance_key, str(source_message_id), before=cursor)
                except FailureNoteScanPending as pending:
                    for row in self._delivery_rows(db, instance_key, payload):
                        row.payload_json = {**(row.payload_json or {}), '_wootify_failure_note_ids': pending.note_ids,
                                            '_wootify_failure_note_scan_before': pending.before}
                    if delivery_state:
                        delivery_state['failure_note_ids'] = pending.note_ids
                        delivery_state['failure_note_scan_before'] = pending.before
                        self._bale_outbound.save(db, delivery_row, delivery_state)
                    else:
                        db.commit()
                    raise
                if found:
                    for note_id in found:
                        self._remember_failure_note(db, instance_key, payload, note_id)
                    if status_error and managed_bale:
                        raise DeliveryStatusSyncError('Cannot mark the failed platform message red in Chatwoot') from status_error
                    return
            if self._delivery_failure_notes.get(note_key):
                logger.info(
                    "chatwoot_bridge.delivery_failure_note_duplicate_skipped account_id=%s conversation_id=%s message_id=%s",
                    account_id,
                    conversation_id,
                    source_message_id,
                )
                if status_error and managed_bale:
                    raise DeliveryStatusSyncError('Cannot mark the failed platform message red in Chatwoot') from status_error
                return
            self._delivery_failure_notes.set(note_key, True)
            note = (
                f"\u26a0\ufe0f Delivery to {platform_name} failed for {recipient}: "
                f"{type(exc).__name__}: {exc}"
            )[:900]
            try:
                note_payload = {"content": note, "private": True, "message_type": "outgoing"}
                if platform_key in CONFIRMED_DELIVERY_PLATFORMS and instance_key:
                    note_payload['content_attributes'] = {'wootify_delivery_failure': {
                        'instance_key': instance_key, 'message_id': str(source_message_id)}}
                    if db is not None:
                        for row in self._delivery_rows(db, instance_key, payload):
                            row.payload_json = {**(row.payload_json or {}), '_wootify_failure_note_attempted': True}
                        if delivery_state:
                            delivery_state['failure_note_attempted'] = True
                            self._bale_outbound.save(db, delivery_row, delivery_state)
                        else:
                            db.commit()
                result = await client.post_message(
                    account_id,
                    int(conversation_id),
                    note_payload,
                )
                note_id = self._extract_id(result)
                if db is not None and instance_key and str(note_id or '').isdigit():
                    self._remember_failure_note(db, instance_key, payload, int(note_id))
            except Exception:
                # If Chatwoot rejects the note, allow a later retry to notify
                # the agent instead of permanently suppressing the failure.
                self._delivery_failure_notes.pop(note_key)
                raise
            logger.info(
                "chatwoot_bridge.delivery_failure_note_posted account_id=%s conversation_id=%s recipient=%s",
                account_id,
                conversation_id,
                recipient,
            )
            if status_error and managed_bale:
                raise DeliveryStatusSyncError('Cannot mark the failed platform message red in Chatwoot') from status_error
        except DeliveryStatusSyncError:
            raise
        except Exception as notification_error:
            logger.warning(
                "chatwoot_bridge.delivery_failure_note_failed",
                exc_info=True,
            )
            if db is not None and str(getattr(platform_type, 'key', platform_type) or '') in CONFIRMED_DELIVERY_PLATFORMS and payload.get('_wootify_instance_key'):
                raise DeliveryStatusSyncError('Cannot report the platform delivery failure in Chatwoot; retry bookkeeping only') from notification_error

    @staticmethod
    def _is_phone_number_destination(value: Optional[str]) -> bool:
        """Return True if the destination looks like a raw phone number."""
        return ChatwootPayloadParser.is_phone_number_destination(value)

    @classmethod
    def _is_foreign_contact_identifier(cls, value: Optional[Any]) -> bool:
        """Return True if the identifier belongs to a non-wootify platform.

        Wootify-managed identifiers are empty, bare phone numbers, or carry a
        known platform prefix (``BALE_PV:``, ``BALE_ENTERPRISE:``, ...).
        Anything else — WhatsApp JIDs (``989136421196@s.whatsapp.net``,
        ``...@g.us``, ``...@lid``) or any other string scheme — is foreign and
        must never be rewritten: another backend owns that identifier and
        depends on it to find/update its contact.
        """
        return ChatwootPayloadParser.is_foreign_contact_identifier(
            value, connector_registry.all_prefixes()
        )

    @staticmethod
    def _normalize_bale_pv_phone(phone: str) -> str:
        """Normalize phone number to 98XXXXXXXXXX digits."""
        return ChatwootPayloadParser.normalize_bale_pv_phone(phone)

    async def _ensure_verified_contact_alias(
        self, db: Session, client: ChatwootClient, instance: Instance,
        runtime: Any, *, account_id: int, peer_id: str, contact_id: str,
        phone_number: Optional[str], identifier: Optional[str],
    ) -> None:
        """Accept a second Chatwoot contact after independently verifying its peer."""
        mappings = ContactMappingRepository(db)
        scope = contact_scope(client, account_id)
        alias = mappings.get_verified_alias(instance.id, contact_id, scope)
        if alias:
            if str(alias.platform_contact_id) != str(peer_id):
                raise ContactMappingConflict("contact_alias_owned_by_other_platform_peer")
            return

        legacy_id, _, legacy_prefix = DestinationResolver.compatible_platform_destination(
            str(identifier or ""), expected_prefix=connector_registry.prefix(runtime.platform_type),
            known_prefixes=connector_registry.all_prefixes(),
        )
        parsed_identifier = DestinationResolver.parse_platform_identifier(
            str(identifier or ""), known_prefixes=connector_registry.all_prefixes(),
        )
        if legacy_prefix and legacy_id == str(peer_id) and parsed_identifier.get("instance_key") in (None, instance.instance_key):
            method = "legacy_identifier"
        elif runtime.platform_type in {"bale_pv_enterprise", "eitaa_pv_enterprise"} and phone_number:
            normalized = self._normalize_bale_pv_phone(str(phone_number))
            if not normalized:
                raise ContactMappingConflict("contact_alias_requires_identity_verification")
            # A persisted phone cache may be stale. Verify the alias against
            # Bale again before permitting a different Chatwoot contact ID.
            user = await runtime.adapter.resolve_phone_to_user(normalized)
            if not user or str(user.get("id")) != str(peer_id):
                raise ContactMappingConflict("contact_alias_phone_resolved_to_other_peer")
            access_hash = user.get("access_hash")
            if runtime.platform_type == "bale_pv_enterprise":
                runtime.adapter.cache_access_hash(
                    str(peer_id), int(access_hash) if access_hash is not None and str(access_hash).lstrip("-").isdigit() else None,
                )
            method = "eitaa_phone" if runtime.platform_type == "eitaa_pv_enterprise" else "bale_phone"
        else:
            raise ContactMappingConflict("contact_alias_requires_identity_verification")

        try:
            mappings.save_verified_alias(
                instance.id, peer_id, contact_id,
                chatwoot_scope=scope, verification_method=method,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        logger.info(
            "chatwoot_bridge.verified_contact_alias instance=%s peer_id=%s contact_id=%s method=%s",
            instance.instance_key, peer_id, contact_id, method,
        )

    async def _resolve_bale_pv_phone(
        self,
        db: Session,
        instance: Instance,
        runtime: Any,
        phone_number: str,
        chatwoot_contact_id: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Resolve a phone number to a Bale user, caching the result locally."""
        normalized = self._normalize_bale_pv_phone(phone_number)
        cached = (
            db.query(BalePvPhoneResolvedUser)
            .filter_by(instance_id=instance.id, phone_number=normalized)
            .first()
        )
        if cached:
            access_hash = cached.access_hash
            access_hash_int = int(access_hash) if access_hash and str(access_hash).lstrip("-").isdigit() else None
            runtime.adapter.cache_access_hash(str(cached.bale_user_id), access_hash_int)
            return {
                "id": cached.bale_user_id,
                "access_hash": cached.access_hash,
                "name": cached.name,
                "nick": cached.nick,
            }

        user = await runtime.adapter.resolve_phone_to_user(normalized)
        if not user or not user.get("id"):
            raise RuntimeError(f"Could not resolve Bale user for phone {normalized}")

        access_hash = user.get("access_hash")
        access_hash_str = str(access_hash) if access_hash is not None else None
        cached = BalePvPhoneResolvedUser(
            instance_id=instance.id,
            phone_number=normalized,
            bale_user_id=int(user["id"]),
            access_hash=access_hash_str,
            name=user.get("name"),
            nick=user.get("nick"),
        )
        db.add(cached)
        try:
            db.commit()
        except IntegrityError:
            # A concurrent request inserted the same phone row first
            # (uq_bale_pv_resolved_phone); reuse that row instead of failing.
            db.rollback()
            cached = (
                db.query(BalePvPhoneResolvedUser)
                .filter_by(instance_id=instance.id, phone_number=normalized)
                .first()
            )
            if not cached:
                raise
            access_hash = cached.access_hash
            access_hash_int = int(access_hash) if access_hash and str(access_hash).lstrip("-").isdigit() else None
            runtime.adapter.cache_access_hash(str(cached.bale_user_id), access_hash_int)
            return {
                "id": cached.bale_user_id,
                "access_hash": cached.access_hash,
                "name": cached.name,
                "nick": cached.nick,
            }
        return {
            "id": int(user["id"]),
            "access_hash": access_hash_str,
            "name": user.get("name"),
            "nick": user.get("nick"),
        }

    async def _update_chatwoot_contact_for_bale_pv_phone(
        self,
        client: ChatwootClient,
        account_id: int,
        chatwoot_contact_id: Optional[Any],
        resolved_user: Dict[str, Any],
        phone_number: str,
        current_identifier: Optional[Any] = None,
    ) -> None:
        """Refresh name/phone without changing Chatwoot's contact identifier.

        Contacts owned by another platform are left untouched. Their Bale
        identity is stored only in Wootify's instance-scoped contact map.
        """
        if not chatwoot_contact_id:
            return
        if self._is_foreign_contact_identifier(current_identifier):
            logger.info(
                "chatwoot_bridge.skip_foreign_contact_update contact_id=%s identifier=%s",
                chatwoot_contact_id,
                current_identifier,
            )
            return
        name = (
            resolved_user.get("name")
            or resolved_user.get("nick")
            or f"User {resolved_user['id']}"
        )
        normalized_phone = self._normalize_bale_pv_phone(phone_number)
        # Chatwoot validates phone numbers in E.164 format (leading '+').
        e164_phone = f"+{normalized_phone}" if normalized_phone else None
        try:
            await client.update_contact(
                account_id,
                int(chatwoot_contact_id),
                {
                    "name": name,
                    "phone_number": e164_phone,
                },
            )
            return
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status != 422:
                logger.warning(
                    "chatwoot_bridge.update_bale_pv_contact_failed "
                    "contact_id=%s error=%s",
                    chatwoot_contact_id,
                    exc,
                )
                return
            # 422: the phone number typically already belongs to another
            # contact (Chatwoot enforces phone uniqueness) — retry without it
            # so the Bale display name is still written back.
            logger.info(
                "chatwoot_bridge.update_bale_pv_contact_phone_conflict "
                "contact_id=%s retry=without_phone",
                chatwoot_contact_id,
            )
        try:
            await client.update_contact(
                account_id,
                int(chatwoot_contact_id),
                {"name": name},
            )
        except Exception as exc:
            logger.warning(
                "chatwoot_bridge.update_bale_pv_contact_failed "
                "contact_id=%s error=%s",
                chatwoot_contact_id,
                exc,
            )

    @staticmethod
    async def _sync_conversation_platform_id(
        db: Session,
        instance: Instance,
        original_platform_id: str,
        resolved_platform_id: str,
    ) -> None:
        """Update local conversation mapping when a phone resolves to a user id."""
        if original_platform_id == resolved_platform_id:
            return
        try:
            conversation = (
                db.query(Conversation)
                .filter(
                    Conversation.instance_id == instance.id,
                    Conversation.platform_conversation_id == original_platform_id,
                )
                .first()
            )
            if conversation:
                conversation.platform_conversation_id = resolved_platform_id
                db.commit()
        except Exception as exc:
            logger.warning(
                "chatwoot_bridge.sync_conversation_platform_id_failed "
                "instance=%s original=%s resolved=%s error=%s",
                instance.instance_key,
                original_platform_id,
                resolved_platform_id,
                exc,
            )

    async def _post_message_to_chatwoot(
        self,
        client: ChatwootClient,
        account_id: int,
        conversation_id: int,
        data: Dict[str, Any],
        attachments: List[Dict[str, Any]],
    ) -> Any:
        """Post a message to Chatwoot, with or without attachments."""
        files: List[tuple[str, bytes, Optional[str]]] = []
        if attachments:
            for att in attachments:
                content = att.get("content")
                if not isinstance(content, bytes):
                    continue
                filename = self._unique_attachment_filename(
                    att.get("filename") or "file"
                )
                content_type = att.get("content_type") or "application/octet-stream"
                files.append((filename, content, content_type))

        if files:
            logger.info(
                "chatwoot_bridge.posting_attachments conversation_id=%s count=%s details=%s",
                conversation_id,
                len(files),
                [
                    {"name": f[0], "size": len(f[1]), "type": f[2], "magic": f[1][:8].hex()}
                    for f in files
                ],
            )
            return await client.post_message_with_attachments(
                account_id, conversation_id, data, files
            )
        return await client.post_message(account_id, conversation_id, data)

    @staticmethod
    def _unique_attachment_filename(filename: str) -> str:
        """Return a unique filename so saved GIFs/stickers/media do not collide.

        A short UUID suffix is appended before the extension while preserving
        the original base name. This keeps the file human-readable and avoids
        overwriting earlier attachments that share generic names such as
        ``sticker.webp`` or ``photo.jpg``.
        """
        base = str(filename or "file").strip() or "file"
        path = Path(base)
        return f"{path.stem}_{uuid.uuid4().hex[:8]}{path.suffix}"

    @staticmethod
    def _is_missing_chatwoot_conversation(response: Optional[httpx.Response]) -> bool:
        """Return True if Chatwoot reports the conversation as missing/resolved."""
        if response is None or response.status_code != 404:
            return False
        body = ""
        try:
            body = str(response.text or "").strip().lower()
        except Exception:
            body = ""
        return "resource could not be found" in body or "not found" in body

    async def _recreate_chatwoot_conversation(
        self,
        db: Session,
        client: ChatwootClient,
        *,
        instance: Instance,
        account_id: int,
        inbox_id: int,
        contact_id: int,
        chat_id: str,
        old_conversation: Optional[Conversation] = None,
        from_name: Optional[str] = None,
        phone_number: Optional[str] = None,
        chat_type: str = "private",
        platform_key: str = "bale_pv_enterprise",
    ) -> Conversation:
        """Create a new Chatwoot conversation and update the local mapping.

        Marks the old conversation mapping inactive and points the platform chat
        id to the newly created Chatwoot conversation.
        """
        # Try to reuse an existing remote conversation in this inbox first.
        try:
            remote_convs = await client.list_contact_conversations(account_id, contact_id)
            for item in self._extract_conversation_list(remote_convs):
                if str(item.get("inbox_id")) == str(inbox_id):
                    remote_status = str(item.get("status") or "").strip().lower()
                    if remote_status not in ("resolved", "closed"):
                        conv_id = self._extract_id(item)
                        if conv_id:
                            return self._ensure_local_conversation(
                                db, instance, chat_id, conv_id, contact_id, inbox_id
                            )
        except Exception as exc:
            logger.warning(
                "chatwoot_bridge.recreate_list_remote_failed instance=%s error=%s",
                instance.instance_key,
                exc,
            )

        # No reusable remote conversation; create a new one.
        try:
            created = await client.create_conversation(
                account_id,
                {"contact_id": str(contact_id), "inbox_id": str(inbox_id)},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise
            # The locally mapped contact was deleted remotely, so the create
            # 404s. Deactivate the stale mapping and re-run the full remote
            # get-or-create-contact + create-conversation flow exactly once.
            logger.warning(
                "chatwoot_bridge.recreate_contact_missing instance=%s contact_id=%s chat_id=%s; deactivating stale mapping and retrying once",
                instance.instance_key,
                contact_id,
                chat_id,
            )
            stale = (
                db.query(Conversation)
                .filter(
                    Conversation.instance_id == instance.id,
                    Conversation.platform_conversation_id == chat_id,
                    Conversation.is_active.is_(True),
                )
                .first()
            )
            if stale:
                # Do NOT null out chatwoot_conversation_id/chatwoot_contact_id
                # here: chatwoot_conversation_id is NOT NULL, so that UPDATE
                # dies with IntegrityError and the whole recreate path aborts
                # (observed on demo after contact deletion). Deactivating the
                # row is sufficient — the get-or-create helpers only consider
                # active rows, and _ensure_local_conversation below re-points
                # this same row at the fresh contact/conversation.
                stale.is_active = False
                db.add(stale)
                db.commit()
            ContactMappingRepository(db).delete(instance.id, chat_id)
            contact_id, _ = await self._get_or_create_contact(
                client,
                account_id=account_id,
                inbox_id=inbox_id,
                chat_id=chat_id,
                from_name=from_name or f"User {chat_id}",
                phone_number=phone_number,
                chat_type=chat_type,
                platform_key=platform_key,
                db=db,
                instance=instance,
            )
            created = await client.create_conversation(
                account_id,
                {"contact_id": str(contact_id), "inbox_id": str(inbox_id)},
            )
        new_conv_id = self._extract_id(created) or self._extract_id((created or {}).get("payload"))
        if not new_conv_id:
            raise RuntimeError("Failed to create replacement Chatwoot conversation")

        # Mark the old local mapping inactive so we don't reuse it again.
        if old_conversation:
            old_conversation.is_active = False
            db.add(old_conversation)
            db.commit()

        return self._ensure_local_conversation(
            db, instance, chat_id, new_conv_id, contact_id, inbox_id
        )

    @staticmethod
    def _is_chatwoot_message_deleted(payload: Dict[str, Any]) -> bool:
        """Detect whether a Chatwoot message_updated webhook signals deletion."""
        content_attributes = payload.get("content_attributes") if isinstance(payload.get("content_attributes"), dict) else {}
        message_obj = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        msg_content_attributes = (
            message_obj.get("content_attributes") if isinstance(message_obj.get("content_attributes"), dict) else {}
        )
        return bool(
            content_attributes.get("deleted")
            or msg_content_attributes.get("deleted")
        )

    @staticmethod
    def _mapped_chatwoot_message(
        db: Session,
        instance: Instance,
        payload: Dict[str, Any],
    ) -> tuple[Optional[MessageMapping], Optional[Conversation]]:
        """Resolve a webhook message mapping within its instance/conversation."""
        message_id = MessagePayloadParser.extract_message_id(payload)
        if not message_id:
            return None, None

        conversation_id = MessagePayloadParser.extract_conversation_id(payload)
        conversations = ConversationRepository(db)
        mappings = MessageMappingRepository(db)

        if conversation_id:
            conversation = conversations.get_by_chatwoot_id(
                str(instance.id), conversation_id
            )
            if not conversation:
                return None, None
            return (
                mappings.get_by_chatwoot_message_id(
                    str(conversation.id), message_id
                ),
                conversation,
            )

        # Older webhook fixtures did not include a conversation id. Preserve
        # compatibility while still preventing mappings from another instance
        # from being selected.
        mapping = (
            db.query(MessageMapping)
            .join(Conversation, MessageMapping.conversation_id == Conversation.id)
            .filter(
                Conversation.instance_id == str(instance.id),
                MessageMapping.chatwoot_message_id == message_id,
            )
            .first()
        )
        if not mapping:
            return None, None
        return mapping, conversations.get_by_id(str(mapping.conversation_id))

    async def _handle_chatwoot_message_updated(
        self,
        db: Session,
        instance: Instance,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Propagate an edit of a Chatwoot-originated message back to its platform.

        The authenticated platform user's inbound messages have their own platform
        update flow.  This webhook path is deliberately limited to messages
        Chatwoot sent through Wootify, because only those mappings identify a
        Bale message owned by the configured authenticated account.
        """
        if self._is_chatwoot_message_deleted(payload):
            return await self._handle_chatwoot_message_deleted(db, instance, payload)

        content = str(payload.get("content") or "").strip()
        if not content:
            return {"ok": True, "ignored": True, "reason": "empty_content", "detail": "empty_content"}

        message_id = MessagePayloadParser.extract_message_id(payload)
        if not message_id:
            return {"ok": True, "ignored": True, "reason": "no_message_id", "detail": "no_message_id"}

        mapping, conversation = self._mapped_chatwoot_message(db, instance, payload)
        if not mapping:
            return {"ok": True, "ignored": True, "reason": "no_mapping", "detail": "no_mapping"}

        if mapping.direction != MessageDirection.chatwoot_to_platform:
            return {
                "ok": True,
                "ignored": True,
                "reason": "not_chatwoot_outbound",
                "detail": "not_chatwoot_outbound",
            }

        # Skip edit-replies we created ourselves to avoid edit loops.
        if ":edit:" in str(mapping.platform_message_id or ""):
            return {"ok": True, "ignored": True, "reason": "edit_reply", "detail": "edit_reply"}

        old_text = (mapping.platform_payload_json or {}).get("text") or ""
        if old_text == content:
            return {"ok": True, "ignored": True, "reason": "content_unchanged", "detail": "content_unchanged"}

        if not conversation:
            return {"ok": False, "detail": "conversation_not_found"}

        peer_id = conversation.platform_conversation_id
        if not peer_id:
            return {"ok": False, "detail": "peer_id_not_found"}

        runtime = get_runtime(instance.instance_key)
        if not runtime or runtime.status != "open":
            return {"ok": False, "detail": "instance_not_connected"}

        try:
            result = await runtime.adapter.edit_message(
                peer_id=str(peer_id),
                message_id=mapping.platform_message_id,
                text=content,
            )
        except Exception as exc:
            logger.exception(
                "chatwoot_bridge.edit_propagation_failed instance=%s chatwoot_message_id=%s platform_message_id=%s error=%s",
                instance.instance_key,
                message_id,
                mapping.platform_message_id,
                exc,
            )
            return {"ok": False, "detail": f"edit_failed: {exc}"}

        mapping.platform_payload_json = {**(mapping.platform_payload_json or {}), "text": content}
        db.commit()

        logger.info(
            "chatwoot_bridge.edit_propagated instance=%s chatwoot_message_id=%s platform_message_id=%s",
            instance.instance_key,
            message_id,
            mapping.platform_message_id,
        )
        return {
            "ok": True,
            "status": "edit_propagated",
            "chatwoot_message_id": str(message_id),
            "platform_message_id": mapping.platform_message_id,
            "bale_result": result,
        }

    async def _handle_chatwoot_message_deleted(
        self,
        db: Session,
        instance: Instance,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Propagate a Chatwoot message deletion back to the platform.

        Chatwoot's ``destroy`` action fires ``message_updated`` with
        ``content_attributes.deleted = true``. The local message mapping gives
        us the platform message id, and the adapter deletes it via the
        authenticated platform session.
        """
        attributes = payload.get('content_attributes') or {}
        if isinstance(attributes, dict) and attributes.get('wootify_deleted_parts'):
            return {'ok': True, 'ignored': True, 'reason': 'platform_part_delete_echo', 'detail': 'platform_part_delete_echo'}
        message_id = MessagePayloadParser.extract_message_id(payload)
        if not message_id:
            return {"ok": True, "ignored": True, "reason": "no_message_id", "detail": "no_message_id"}

        mapping, conversation = self._mapped_chatwoot_message(db, instance, payload)
        if str(getattr(instance.platform_type, 'key', '') or '') in CONFIRMED_DELIVERY_PLATFORMS:
            # Cancel even offline jobs with no platform ID or mapping yet.
            for delivery in self._delivery_rows(db, instance.instance_key, payload):
                if (delivery.payload_json or {}).get('event') == 'message_created':
                    delivery.payload_json = {**(delivery.payload_json or {}), '_wootify_cancelled': True}
                    delivery.status = 'failed'
                    delivery.next_attempt_at = None
                    delivery.last_error = 'cancelled_by_chatwoot_delete'
            if mapping and mapping.direction == MessageDirection.chatwoot_to_platform:
                state = self._bale_outbound.state(mapping)
                if state:
                    state['cancelled'] = True
                    self._bale_outbound.save(db, mapping, state)
            db.commit()
        if not mapping:
            return {"ok": True, "ignored": True, "reason": "no_mapping", "detail": "no_mapping"}

        # A Bale-originated deletion is applied to Chatwoot through this same
        # endpoint, which then emits message_updated. Only send a delete back
        # to Bale when the mapped message originally came from Chatwoot.
        if mapping.direction != MessageDirection.chatwoot_to_platform:
            return {
                "ok": True,
                "ignored": True,
                "reason": "not_chatwoot_outbound",
                "detail": "not_chatwoot_outbound",
            }

        # Skip edit-replies we created ourselves; they only exist in Chatwoot.
        if ":edit:" in str(mapping.platform_message_id or ""):
            return {"ok": True, "ignored": True, "reason": "edit_reply", "detail": "edit_reply"}

        payload_state = mapping.platform_payload_json

        if not conversation:
            return {"ok": False, "detail": "conversation_not_found"}

        peer_id = conversation.platform_conversation_id
        if not peer_id:
            return {"ok": False, "detail": "peer_id_not_found"}

        runtime = get_runtime(instance.instance_key)
        if not runtime or runtime.status != "open":
            return {"ok": False, "detail": "instance_not_connected"}

        adapter_delete = getattr(runtime.adapter, "delete_message", None)
        if adapter_delete is None:
            return {"ok": True, "ignored": True, "reason": "delete_not_supported", "detail": "delete_not_supported"}

        batch_id = str((payload_state or {}).get('batch_message_id') or message_id)
        members = [member for member in db.query(MessageMapping).filter(
            MessageMapping.conversation_id == conversation.id,
            MessageMapping.direction == MessageDirection.chatwoot_to_platform,
        ).all() if member.id == mapping.id or str((member.platform_payload_json or {}).get('batch_message_id') or '') == batch_id]
        if all((member.platform_payload_json or {}).get('deleted') for member in members):
            return {'ok': True, 'ignored': True, 'reason': 'already_deleted', 'detail': 'already_deleted'}
        if not any(member.platform_message_id for member in members):
            return {'ok': True, 'ignored': True, 'reason': 'no_platform_message_id', 'detail': 'no_platform_message_id'}
        result = None
        try:
            for member in members:
                if not member.platform_message_id or (member.platform_payload_json or {}).get('deleted'):
                    continue
                result = await adapter_delete(peer_id=str(peer_id), message_id=member.platform_message_id)
                if isinstance(result, dict) and result.get('ok') is False:
                    raise RuntimeError('platform rejected delete')
                member.platform_payload_json = {**(member.platform_payload_json or {}), 'deleted': True}
                db.commit()  # A retry resumes only the remaining confirmed parts.
        except Exception as exc:
            logger.exception(
                "chatwoot_bridge.delete_propagation_failed instance=%s chatwoot_message_id=%s platform_message_id=%s error=%s",
                instance.instance_key,
                message_id,
                mapping.platform_message_id,
                exc,
            )
            return {"ok": False, "detail": f"delete_failed: {exc}"}

        if isinstance(result, dict) and result.get("ok") is False:
            return {"ok": False, "detail": "delete_failed: platform rejected delete"}

        mapping.platform_payload_json = {
            **(mapping.platform_payload_json or {}),
            "deleted": True,
        }
        db.commit()

        logger.info(
            "chatwoot_bridge.delete_propagated instance=%s chatwoot_message_id=%s platform_message_id=%s",
            instance.instance_key,
            message_id,
            mapping.platform_message_id,
        )
        return {
            "ok": True,
            "status": "delete_propagated",
            "chatwoot_message_id": str(message_id),
            "platform_message_id": mapping.platform_message_id,
            "bale_result": result,
        }

    def _handle_conversation_status_change(
        self,
        db: Session,
        instance: Instance,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Mark local conversation inactive when Chatwoot resolves it."""
        try:
            conv_payload = payload.get("conversation") or {}
            status = str(
                payload.get("status") or conv_payload.get("status") or ""
            ).strip().lower()
            chatwoot_conv_id = str(
                self._extract_id(payload)
                or self._extract_id(conv_payload)
                or ""
            )
            if not chatwoot_conv_id or status not in ("resolved", "closed"):
                return {"ok": True, "ignored": True, "reason": "not_resolved"}

            conversation = (
                db.query(Conversation)
                .filter(
                    Conversation.instance_id == instance.id,
                    Conversation.chatwoot_conversation_id == chatwoot_conv_id,
                )
                .first()
            )
            if conversation:
                conversation.is_active = False
                db.commit()
                return {
                    "ok": True,
                    "conversation_id": chatwoot_conv_id,
                    "status": "marked_inactive",
                }
            return {"ok": True, "ignored": True, "reason": "conversation_not_found"}
        except Exception as exc:
            logger.warning(
                "chatwoot_bridge.status_change_failed instance=%s error=%s",
                instance.instance_key,
                exc,
            )
            return {"ok": False, "detail": str(exc)}


chatwoot_bridge = ChatwootBridgeService()
