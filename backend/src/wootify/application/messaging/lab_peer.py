"""Read the two paired test accounts' private thread without consuming bridge updates."""

from dataclasses import dataclass

from bale_pv_connector.dialog_parser import parse_load_history_response
from bale_pv_connector.reactions_client import BaleReactionsClient

from wootify.plugins.bale_pv.connector import bale_pv
from wootify.plugins.eitaa_pv.connector import eitaa_pv


@dataclass(frozen=True)
class PeerMessage:
    id: str
    direction: str
    text: str
    media: str | None = None
    reply_to: str | None = None
    date: int | None = None


def media_type(mime: str, filename: str = "") -> str:
    mime = mime.partition(";")[0].strip().lower()
    if mime in ("", "application/octet-stream", "application/ogg") and filename.lower().endswith(".ogg"):
        return "voice/audio"
    if mime == "image/gif":
        return "GIF"
    return {"image": "image", "video": "video", "audio": "voice/audio"}.get(mime.split("/")[0], "file")


async def ensure_eitaa_peer(instance: str, peer_id: str, phone: str | None):
    runtime = eitaa_pv._authenticated_runtime(instance)
    if peer_id not in runtime.peer_refs:
        dialogs = await runtime.client.dialogs.list(limit=100)
        eitaa_pv._check_response(runtime, dialogs)
        entities = eitaa_pv._entity_map(dialogs)
        for dialog in dialogs.get("dialogs", []):
            key, reference = eitaa_pv._peer_identity(dialog.get("peer") or {}, entities)
            if key and not reference.endswith(":0"):
                runtime.peer_refs[key] = reference
    if peer_id not in runtime.peer_refs and phone:
        resolved = await eitaa_pv.resolve_phone_to_user(instance, phone)
        if str(resolved.get("id")) != peer_id:
            raise ValueError("The configured Eitaa phone resolved to a different account")
    return runtime, eitaa_pv._peer_ref(runtime, peer_id)


async def read_peer(channel: str, instance: str, peer: str, own_id: str, phone: str | None = None) -> list[PeerMessage]:
    if channel == "bale":
        bale_runtime = bale_pv._get_runtime(instance)
        if bale_runtime.auth_state != "authenticated" or bale_runtime.client is None:
            raise ValueError("The Bale customer is not connected")
        history = await bale_runtime.client.load_history(int(peer), peer_type=1, limit=30)
        if not isinstance(history, bytes):
            raise ValueError("Bale did not return customer history")
        result = parse_load_history_response(history)
        messages = []
        for raw in result["history"]:
            content = raw.get("message") or {}
            actor = str(raw.get("sender_uid"))
            if not raw.get("rid") or actor not in (peer, own_id):
                continue
            if content.get("type") == "text":
                text, media = content.get("text") or "", None
            elif content.get("type") == "document":
                text = content.get("caption") or ""
                media = media_type(content.get("mime_type") or "", content.get("name") or "")
            else:
                continue
            messages.append(PeerMessage(
                str(raw["rid"]), "customer" if actor == own_id else "agent",
                text, media, str(raw["reply_to"]) if raw.get("reply_to") else None, raw.get("date"),
            ))
        return messages

    runtime, reference = await ensure_eitaa_peer(instance, peer, phone)
    history = await runtime.client.messages.history(reference, limit=30)
    eitaa_pv._check_response(runtime, history)
    messages = []
    for row in history.get("messages") or []:
        if not row.get("id") or row.get("_") == "messageEmpty":
            continue
        outgoing = row.get("out") or (row.get("pFlags") or {}).get("out")
        media = row.get("media") or {}
        kind = media.get("_")
        attachment = None
        if kind == "messageMediaPhoto":
            attachment = "image"
        elif kind == "messageMediaDocument":
            attachment = media_type((media.get("document") or {}).get("mime_type") or "")
        elif kind in ("messageMediaGeo", "messageMediaVenue", "messageMediaGeoLive"):
            attachment = "location"
        elif kind == "messageMediaContact":
            attachment = "contact"
        reply_header = row.get("reply_to") or {}
        reply_id = reply_header.get("reply_to_msg_id") or row.get("reply_to_msg_id")
        messages.append(PeerMessage(
            str(row["id"]), "customer" if outgoing else "agent", row.get("message") or "",
            attachment, str(reply_id) if reply_id else None, row.get("date"),
        ))
    return messages


async def add_bale_reaction(instance: str, peer: str, message: PeerMessage):
    runtime = bale_pv._get_runtime(instance)
    if runtime.client is None or message.date is None:
        raise ValueError("Bale did not expose a reaction reference")
    await BaleReactionsClient(runtime.client.ws).set_reaction(int(peer), int(message.id), "👍", date=message.date)
