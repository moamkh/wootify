import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from wootify.application.messaging.lab_peer import media_type
from wootify.presentation.http.routers import lab_delivery


MARKER = "[delivery 123e4567-e89b-42d3-a456-426614174000]"


def test_generic_ogg_history_entry_is_classified_as_audio():
    assert media_type("application/octet-stream", "lab-audio.ogg") == "voice/audio"
    assert media_type("application/octet-stream", "lab-file.txt") == "file"
    assert media_type("video/ogg", "video.ogg") == "video"


def payload():
    return lab_delivery.LabTextRequest(sender_key="standalone", target_key="linked", text=MARKER)


def runtime(platform="bale_pv_enterprise", enabled=True, inbox_id=None):
    return SimpleNamespace(
        instance=SimpleNamespace(is_enabled=enabled),
        platform_type=SimpleNamespace(key=platform),
        platform_metadata={}, chatwoot={"inbox_id": inbox_id} if inbox_id else {},
    )


def call(monkeypatch, token="lab-token", authorization="Bearer lab-token", sender=None, target=None):
    monkeypatch.setenv("WOOTIFY_LAB_BRIDGE_TOKEN", token)
    sender = sender or runtime()
    target = target or runtime(inbox_id=9)
    monkeypatch.setattr(lab_delivery.instances, "get_runtime_instance", lambda _db, key: sender if key == "standalone" else target)
    return asyncio.run(lab_delivery.send_lab_text(payload(), authorization=authorization, db=object()))


def test_bridge_is_disabled_without_dedicated_token(monkeypatch):
    with pytest.raises(HTTPException) as error:
        call(monkeypatch, token="")
    assert error.value.status_code == 404


def test_bridge_requires_bearer_token_even_with_normal_panel_auth_disabled(monkeypatch):
    with pytest.raises(HTTPException) as error:
        call(monkeypatch, authorization="")
    assert error.value.status_code == 401


@pytest.mark.parametrize("sender,target", [
    (runtime(enabled=False), runtime(inbox_id=9)),
    (runtime(inbox_id=8), runtime(inbox_id=9)),
    (runtime(platform="eitaa_pv_enterprise"), runtime(inbox_id=9)),
])
def test_bridge_rejects_invalid_route_prerequisites(monkeypatch, sender, target):
    with pytest.raises(HTTPException) as error:
        call(monkeypatch, sender=sender, target=target)
    assert error.value.status_code == 409


def test_bridge_uses_registered_target_self_identity_and_native_sender(monkeypatch):
    monkeypatch.setenv("WOOTIFY_LAB_BRIDGE_TOKEN", "lab-token")
    monkeypatch.setattr(lab_delivery.instances, "get_runtime_instance", lambda _db, key: runtime(inbox_id=9 if key == "linked" else None))
    sent = []

    class Adapter:
        def __init__(self, self_id):
            self.self_id = self_id

        def get_self_id(self):
            return self.self_id

        async def send_text(self, peer_id, text, **kwargs):
            sent.append((peer_id, text, kwargs))

    sender_adapter = Adapter("100")
    target_adapter = Adapter("200")
    monkeypatch.setattr(lab_delivery.runtime_registry.registry, "get", lambda key: SimpleNamespace(
        adapter=sender_adapter if key == "standalone" else target_adapter,
    ))
    result = asyncio.run(lab_delivery.send_lab_text(payload(), authorization="Bearer lab-token", db=object()))
    assert result == {"status": "accepted", "sender_id": "100"}
    assert sent == [("200", MARKER, {"mirror_echo": False})]


@pytest.mark.parametrize("channel,platform", [("bale", "bale_pv_enterprise"), ("eitaa", "eitaa_pv_enterprise")])
def test_role_moves_reuse_exact_inbox_without_replacing_paired_account(monkeypatch, channel, platform):
    monkeypatch.setenv("WOOTIFY_LAB_BRIDGE_TOKEN", "lab-token")
    monkeypatch.setenv("WOOTIFY_LAB_CHATVAND_ACCOUNT", "2")
    monkeypatch.setenv("WOOTIFY_LAB_CHATVAND_TOKEN", "fixture-token")
    instance = runtime(platform=platform)
    original = instance.instance
    events = []
    monkeypatch.setattr(lab_delivery.instances, "get_runtime_instance", lambda *_: instance)
    monkeypatch.setattr(lab_delivery.instances, "list_instances", lambda *_: [])
    monkeypatch.setattr(lab_delivery, "_save_chatwoot", lambda _, row, config: setattr(row, "chatwoot", dict(config)))

    async def provision(_, key, **options):
        events.append(("inbox", key, options["chatwoot_override"]["inbox_id"]))
        assert options["persist"] is False
        assert options["allow_name_lookup"] is False
        return {"inbox_id": 41}

    async def webhook(_, key, *, callback_url):
        events.append(("webhook", key))
        assert callback_url == "http://wootify:8000/api/v1/webhooks/chatwoot/lab-user"

    monkeypatch.setattr(lab_delivery.bridge, "create_chatwoot_inbox", provision)
    monkeypatch.setattr(lab_delivery.chatwoot_webhooks, "configure", webhook)

    def move(role, authorization="Bearer lab-token"):
        return asyncio.run(lab_delivery.set_lab_account_role(
            "lab-user", lab_delivery.LabRoleRequest(channel=channel, role=role), authorization, object(),
        ))

    with pytest.raises(HTTPException) as error:
        move("primary", authorization="")
    assert error.value.status_code == 401
    assert move("primary")["inbox_id"] == 41
    assert move("customer")["inbox_id"] is None
    assert instance.chatwoot["lab_detached_inbox_id"] == 41
    assert move("primary")["inbox_id"] == 41
    assert instance.instance is original
    assert events == [
        ("inbox", "lab-user", None), ("webhook", "lab-user"),
        ("inbox", "lab-user", 41), ("webhook", "lab-user"),
    ]


@pytest.mark.parametrize("channel,platform", [("bale", "bale_pv_enterprise"), ("eitaa", "eitaa_pv_enterprise")])
def test_primary_overwrites_stale_chatwoot_config_on_unbound_instance(monkeypatch, channel, platform):
    monkeypatch.setenv("WOOTIFY_LAB_BRIDGE_TOKEN", "lab-token")
    monkeypatch.setenv("WOOTIFY_LAB_CHATVAND_ACCOUNT", "2")
    monkeypatch.setenv("WOOTIFY_LAB_CHATVAND_TOKEN", "fixture-token")
    monkeypatch.setattr(lab_delivery.settings, "CHATWOOT_BASE_URL", "http://chatvand:3000/")
    instance = runtime(platform=platform)
    instance.chatwoot = {
        "base_url": "http://localhost:3000",
        "account_id": 1,
        "api_access_token": "stale-token",
    }
    monkeypatch.setattr(lab_delivery.instances, "get_runtime_instance", lambda *_: instance)
    monkeypatch.setattr(lab_delivery.instances, "list_instances", lambda *_: [])
    monkeypatch.setattr(lab_delivery, "_save_chatwoot", lambda _, row, config: setattr(row, "chatwoot", dict(config)))
    provisioned = []
    webhooks = []

    async def provision(_, key, **options):
        provisioned.append((key, dict(options["chatwoot_override"])))
        assert options["require_configured_inbox"] is False
        return {"inbox_id": 41}

    async def webhook(_, key, *, callback_url):
        webhooks.append((key, callback_url))

    monkeypatch.setattr(lab_delivery.bridge, "create_chatwoot_inbox", provision)
    monkeypatch.setattr(lab_delivery.chatwoot_webhooks, "configure", webhook)

    result = asyncio.run(lab_delivery.set_lab_account_role(
        "lab-user", lab_delivery.LabRoleRequest(channel=channel, role="primary"), "Bearer lab-token", object(),
    ))

    assert result == {"status": "ok", "instance_key": "lab-user", "channel": channel, "role": "primary", "inbox_id": 41}
    assert instance.chatwoot == {
        "base_url": "http://chatvand:3000",
        "account_id": 2,
        "api_access_token": "fixture-token",
        "inbox_name": "Wootify lab: lab-user",
        "inbox_id": 41,
        "lab_detached_inbox_id": None,
        "auto_create": False,
    }
    assert provisioned == [("lab-user", {
        "base_url": "http://chatvand:3000",
        "account_id": 2,
        "api_access_token": "fixture-token",
        "inbox_name": "Wootify lab: lab-user",
        "inbox_id": None,
        "auto_create": False,
    })]
    assert webhooks == [("lab-user", "http://wootify:8000/api/v1/webhooks/chatwoot/lab-user")]


@pytest.mark.parametrize("role,binding_field", [
    ("primary", "inbox_id"),
    ("primary", "lab_detached_inbox_id"),
    ("customer", "inbox_id"),
])
def test_role_rejects_conflicting_existing_binding_without_provisioning(monkeypatch, role, binding_field):
    monkeypatch.setenv("WOOTIFY_LAB_BRIDGE_TOKEN", "lab-token")
    monkeypatch.setenv("WOOTIFY_LAB_CHATVAND_ACCOUNT", "2")
    monkeypatch.setenv("WOOTIFY_LAB_CHATVAND_TOKEN", "fixture-token")
    monkeypatch.setattr(lab_delivery.settings, "CHATWOOT_BASE_URL", "http://chatvand:3000")
    instance = runtime()
    instance.chatwoot = {
        "base_url": "http://localhost:3000",
        "account_id": 1,
        "api_access_token": "stale-token",
        binding_field: 41,
    }
    original = dict(instance.chatwoot)
    monkeypatch.setattr(lab_delivery.instances, "get_runtime_instance", lambda *_: instance)
    provisioned = []
    saved = []

    async def provision(*args, **kwargs):
        provisioned.append((args, kwargs))
        return {"inbox_id": 42}

    monkeypatch.setattr(lab_delivery.bridge, "create_chatwoot_inbox", provision)
    monkeypatch.setattr(lab_delivery, "_save_chatwoot", lambda *args: saved.append(args))

    with pytest.raises(HTTPException) as error:
        asyncio.run(lab_delivery.set_lab_account_role(
            "lab-user", lab_delivery.LabRoleRequest(channel="bale", role=role), "Bearer lab-token", object(),
        ))

    assert error.value.status_code == 409
    assert instance.chatwoot == original
    assert provisioned == []
    assert saved == []
