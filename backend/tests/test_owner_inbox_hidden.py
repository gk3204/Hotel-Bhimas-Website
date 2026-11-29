"""v8z.4: the desk inbox must never show the owners' threads or owner-only messages.

Prod 28-29 Nov: an owner had replied once, so their number became a desk "conversation", and its
thread carried every approval code the hotel sent the owner. Reception read the codes there.
"""
import pytest
from fastapi import HTTPException

from models import WhatsAppMessage
from routers import whatsapp as wa_router

OWNER = "919866394025"
GUEST = "919000000001"
RECEPTION = {"role": "reception", "username": "velu", "user_id": None}
ADMIN = {"role": "admin", "username": "admin", "user_id": None}


@pytest.fixture()
def inbox(db, monkeypatch):
    monkeypatch.setattr(wa_router.wa, "owner_numbers", lambda _db: [OWNER])
    monkeypatch.setattr(wa_router.wa, "within_window", lambda _db, _n: (True, None))
    monkeypatch.setattr(wa_router, "_guest_name", lambda _db, _n, _g: None)   # Postgres-only lookup
    rows = [
        WhatsAppMessage(direction="out", to_number=OWNER, template="owner_otp",
                        body="872149 is your Hotel Bhimas approval code.", status="delivered"),
        WhatsAppMessage(direction="in", to_number=OWNER, template="inbound", body="ok", status="received"),
        WhatsAppMessage(direction="in", to_number=GUEST, template="inbound", body="hi", status="received"),
        # an owner-only template that somehow landed on a guest number must not show either
        WhatsAppMessage(direction="out", to_number=GUEST, template="fraud_alert",
                        body="fraud!", status="delivered"),
    ]
    db.add_all(rows)
    db.commit()
    return db


def test_reception_list_hides_owner_threads(inbox):
    phones = [c["phone"] for c in wa_router.list_conversations_ep(db=inbox, user=RECEPTION)["data"]]
    assert phones == [GUEST]


def test_reception_guest_preview_is_not_owner_only(inbox):
    conv = wa_router.list_conversations_ep(db=inbox, user=RECEPTION)["data"][0]
    assert conv["last_body"] == "hi"


def test_admin_at_desk_also_sees_no_owner_threads(inbox):
    phones = [c["phone"] for c in wa_router.list_conversations_ep(db=inbox, user=ADMIN)["data"]]
    assert phones == [GUEST]


def test_reception_cannot_open_read_or_reply_owner_thread(inbox):
    for call in (lambda: wa_router.get_conversation_ep(OWNER, db=inbox, user=RECEPTION),
                 lambda: wa_router.mark_conversation_read_ep(OWNER, db=inbox, user=RECEPTION)):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 404


def test_reception_guest_thread_drops_owner_only_templates(inbox):
    msgs = wa_router.get_conversation_ep(GUEST, db=inbox, user=RECEPTION)["messages"]
    assert [m["body"] for m in msgs] == ["hi"]


def test_admin_cannot_open_owner_thread_in_inbox(inbox):
    with pytest.raises(HTTPException) as e:
        wa_router.get_conversation_ep(OWNER, db=inbox, user=ADMIN)
    assert e.value.status_code == 404


def test_admin_delivery_log_still_lists_owner_codes(inbox):
    rows = wa_router.list_messages_ep(status=None, direction=None, limit=100, db=inbox, user=ADMIN)["data"]
    assert any("approval code" in (m["body"] or "") for m in rows)


def test_unread_count_ignores_owner_replies(inbox):
    assert wa_router.unread_count_ep(db=inbox, user=RECEPTION)["unread"] == 1
    assert wa_router.unread_count_ep(db=inbox, user=ADMIN)["unread"] == 1


def test_media_of_owner_thread_does_not_open(inbox):
    from models import WhatsAppMessage as M
    import json
    row = M(direction="in", to_number=OWNER, template="inbound", body="[image]", status="received",
            params=json.dumps({"media": {"kind": "image", "id": "m1", "mime": "image/jpeg"}}))
    inbox.add(row)
    inbox.commit()
    with pytest.raises(HTTPException) as e:
        wa_router.get_media_ep(row.id, download=False, db=inbox, user=ADMIN)
    assert e.value.status_code == 404


def test_cannot_send_media_to_owner_number(inbox):
    import asyncio
    with pytest.raises(HTTPException) as e:
        asyncio.run(wa_router.send_media_ep(OWNER, file=None, caption=None, db=inbox, user=RECEPTION))
    assert e.value.status_code == 404
