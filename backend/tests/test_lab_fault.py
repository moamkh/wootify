from types import SimpleNamespace

from wootify.infrastructure.chatwoot import lab_fault
from wootify.plugins.eitaa_pv.connector import EitaaPvConnector


def test_lab_fault_is_scoped_to_the_incoming_delivery_request(monkeypatch):
    stamp = [1.0]
    monkeypatch.setattr(lab_fault.time, "monotonic", lambda: stamp[0])
    path = "/api/v1/accounts/2/conversations/10/messages"
    marker = "[delivery 12345678-0000-0000-0000-000000000001]"
    lab_fault.arm(2, 10, marker, duration=8)
    payload = {"message_type": "incoming", "content": marker}
    stamp[0] += 29
    assert lab_fault.blocks("POST", path, payload)
    assert not lab_fault.blocks("GET", path, payload)
    assert not lab_fault.blocks("POST", path.replace("/2/", "/3/"), payload)
    assert not lab_fault.blocks("POST", path.replace("/10/", "/20/"), payload)
    assert not lab_fault.blocks("POST", path, dict(payload, content="another message"))
    assert not lab_fault.blocks("POST", path, dict(payload, message_type="outgoing"))
    assert lab_fault.state(2, 10, marker) == {"active": True, "attempts": 1, "remaining": 8.0}
    stamp[0] += 8
    assert not lab_fault.blocks("POST", path, payload)
    assert lab_fault.state(2, 10, marker, restore=True) == {"active": False, "attempts": 1, "remaining": 0.0}
    assert lab_fault.state(2, 10, marker) == {"active": False, "attempts": 0, "remaining": 0.0}


def test_eitaa_reads_the_authenticated_identity_from_the_session_user():
    connector = EitaaPvConnector()
    profile = SimpleNamespace(user={"id": 91234}, authenticated=True)
    connector._runtimes["paired"] = SimpleNamespace(client=SimpleNamespace(profile=profile))
    assert connector.get_self_id("paired") == "91234"
    assert connector.get_self_id("unknown") is None
