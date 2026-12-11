"""End-to-end: real n8n workflow, real database, fake Meta + Gemini (tests/e2e/fakes.mjs).

Sends Telegram webhooks into n8n and checks what lands in the database and who gets messaged.
Use a test database: unlike the other tests, these rows are committed.

  N8N_URL=http://localhost:5678 FAKES_URL=http://127.0.0.1:8899 TG_WEBHOOK_SECRET=... \
  DATABASE_URL=postgresql://... pytest tests/e2e
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest

N8N = os.environ.get("N8N_URL", "http://localhost:5678")
FAKES = os.environ.get("FAKES_URL", "http://127.0.0.1:8899")
SECRET = os.environ.get("TG_WEBHOOK_SECRET", "")
HOOK = f"{N8N}/webhook/telegram"
pytestmark = pytest.mark.skipif("N8N_URL" not in os.environ, reason="needs a running n8n: set N8N_URL")


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def sent_to(chat_id):
    return [m["text"] for m in json.loads(http("GET", f"{FAKES}/_sent")[1]) if m["to"] == chat_id]


def telegram(sender, text="", photo_id=None, secret=None):
    """Post a Telegram update the way Telegram does, with the webhook secret header."""
    global _update_id
    _update_id += 1
    m = {"message_id": _update_id, "chat": {"id": int(sender), "type": "private"}, "date": int(time.time())}
    m |= {"photo": [{"file_id": f"{photo_id}-small"}, {"file_id": photo_id}], "caption": text} if photo_id else {"text": text}
    body = json.dumps({"update_id": _update_id, "message": m}).encode()
    status, _ = http("POST", HOOK, body, {"content-type": "application/json",
                                          "x-telegram-bot-api-secret-token": secret or SECRET})
    assert status == 200
    return str(_update_id)


_update_id = int(time.time() * 1000)  # unique per run, like Telegram's own counter


def wait_for(check, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {check.__doc__ or check}")


@pytest.fixture(scope="module")
def hotel():
    db = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None)
    run = uuid4().hex[:6]
    num = lambda n: f"9{int(run, 16) % 10**8:08d}{n}"  # fresh chat ids each run
    h = SimpleNamespace(db=db, guest=num(1), tech=num(2), mgr=num(3))
    db.execute("update settings set value = 1000 where key = 'daily_budget_usd'")
    db.execute("update technicians set on_shift = false where name like 'E2E tech %'")  # earlier runs' technicians
    db.execute("insert into technicians (name, chat_id, skills) values (%s, %s, '{hvac}')", (f"E2E tech {run}", h.tech))
    db.execute("insert into managers (name, chat_id) values (%s, %s)", (f"E2E manager {run}", h.mgr))
    db.execute("insert into reservations (guest_name, contact, room, check_in, check_out)"
               " values ('E2E guest', %s, '204', current_date, current_date + 1)", (h.guest,))
    yield h
    db.close()


def one(h, sql, *args):
    row = h.db.execute(sql, args).fetchone()
    return row[0] if row else None


def test_forged_webhook_is_dropped(hotel):
    msg_id = telegram(hotel.guest, "AC not working", secret="not-the-webhook-secret")
    time.sleep(3)
    assert one(hotel, "select count(*) from inbound_messages where msg_id = %s", msg_id) == 0


def test_full_ticket_lifecycle(hotel):
    msg_id = telegram(hotel.guest, "The AC in room 204 is not cooling")

    def ticket():
        """ticket assigned"""
        return hotel.db.execute("select t.id, t.status from tickets t join inbound_messages m on m.id = t.inbound_id"
                                " where m.msg_id = %s and t.status = 'assigned'", (msg_id,)).fetchone()
    ticket_id, _ = wait_for(ticket)
    assert wait_for(lambda: sent_to(hotel.tech))[-1].startswith(f"New job #{ticket_id}")
    assert "technician is on the way" in wait_for(lambda: sent_to(hotel.guest))[-1]

    # Telegram retries the same update: still one message, one ticket
    replay = json.dumps({"update_id": int(msg_id), "message": {"message_id": 1, "chat": {"id": int(hotel.guest)},
                                                              "date": 0, "text": "The AC in room 204 is not cooling"}}).encode()
    assert http("POST", HOOK, replay, {"content-type": "application/json", "x-telegram-bot-api-secret-token": SECRET})[0] == 200
    time.sleep(3)
    assert one(hotel, "select count(*) from inbound_messages where msg_id = %s", msg_id) == 1
    assert one(hotel, "select count(*) from tickets t join inbound_messages m on m.id = t.inbound_id where m.msg_id = %s", msg_id) == 1

    # proof without a photo is refused
    telegram(hotel.tech, f"#{ticket_id} done")
    assert "Proof not accepted" in wait_for(lambda: [t for t in sent_to(hotel.tech) if "Proof not accepted" in t])[-1]

    # proof with a photo -> QA passes -> manager is asked
    telegram(hotel.tech, f"#{ticket_id} replaced the capacitor", photo_id="photo-123")
    wait_for(lambda: one(hotel, "select status = 'qa_passed' from tickets where id = %s", ticket_id))
    assert f"APPROVE {ticket_id}" in wait_for(lambda: sent_to(hotel.mgr))[-1]

    telegram(hotel.mgr, f"APPROVE {ticket_id}")
    wait_for(lambda: one(hotel, "select status = 'closed' from tickets where id = %s", ticket_id))
    assert "is fixed" in wait_for(lambda: [t for t in sent_to(hotel.guest) if "is fixed" in t])[-1]
    assert one(hotel, "select approved_by from tickets where id = %s", ticket_id) == hotel.mgr
    kinds = [r[0] for r in hotel.db.execute("select kind from events where ticket_id = %s order by id", (ticket_id,))]
    assert kinds == ["status:open", "status:assigned", "status:proof_submitted", "status:qa_passed", "status:closed"]
    assert one(hotel, "select count(*) from agent_runs a join inbound_messages m on m.id = a.inbound_id"
                      " where m.msg_id = %s", msg_id) == 2  # router + dispatcher


def test_router_asks_for_the_location_then_uses_the_answer(hotel):
    guest = f"6{uuid4().int % 10**9:09d}"  # fresh chat, so memory starts empty
    hotel.db.execute("insert into reservations (guest_name, contact, room, check_in, check_out)"
                     " values ('Asker', %s, '305', current_date, current_date + 1)", (guest,))
    first = telegram(guest, "The AC is not cooling")
    assert "Which room" in wait_for(lambda: sent_to(guest))[-1]
    assert one(hotel, "select count(*) from tickets t join inbound_messages m on m.id = t.inbound_id where m.msg_id = %s", first) == 0
    second = telegram(guest, "room 305")
    assert wait_for(lambda: one(hotel, "select t.room from tickets t join inbound_messages m on m.id = t.inbound_id"
                                       " where m.msg_id = %s", second)) == "Room 305"


def test_fallback_model_takes_over_when_the_primary_quota_runs_out(hotel):
    guest = f"5{uuid4().int % 10**9:09d}"
    hotel.db.execute("insert into reservations (guest_name, contact, room, check_in, check_out)"
                     " values ('Quota', %s, '410', current_date, current_date + 1)", (guest,))
    msg_id = telegram(guest, "QUOTA test: the AC in room 410 is not cooling")
    assert wait_for(lambda: one(hotel, "select t.room from tickets t join inbound_messages m on m.id = t.inbound_id"
                                       " where m.msg_id = %s", msg_id)) == "Room 410"
    calls = [c["path"] for c in json.loads(http("GET", f"{FAKES}/_gemini")[1]) if "QUOTA" in json.dumps(c["request"])]
    assert any("flash-lite" in p for p in calls) and any("2.5-flash" in p for p in calls), calls


def test_old_room_is_not_reused_for_a_new_problem(hotel):
    guest = f"4{uuid4().int % 10**9:09d}"
    hotel.db.execute("insert into reservations (guest_name, contact, room, check_in, check_out)"
                     " values ('Repeat', %s, '512', current_date, current_date + 1)", (guest,))
    telegram(guest, "The AC in room 512 is not cooling")
    wait_for(lambda: one(hotel, "select count(*) from tickets where guest_contact = %s", guest))
    telegram(guest, "Now the shower is cold")
    assert "Which room" in wait_for(lambda: [t for t in sent_to(guest) if "Which room" in t])[-1]
    assert one(hotel, "select count(*) from tickets where guest_contact = %s", guest) == 1


def test_small_talk_gets_a_reply_and_no_ticket(hotel):
    msg_id = telegram(hotel.guest, "thanks so much!")
    assert "welcome" in wait_for(lambda: [t for t in sent_to(hotel.guest) if "welcome" in t])[-1]
    assert one(hotel, "select count(*) from tickets t join inbound_messages m on m.id = t.inbound_id where m.msg_id = %s", msg_id) == 0


def test_unknown_sender_gets_the_front_desk_reply():
    stranger = f"8{uuid4().int % 10**9:09d}"
    telegram(stranger, "hello?")
    assert "front desk" in wait_for(lambda: sent_to(stranger))[-1]


def test_agent_failure_escalates_to_a_human(hotel):
    msg_id = telegram(hotel.guest, "BADJSON please")
    wait_for(lambda: one(hotel, "select decision = 'escalated' from inbound_messages where msg_id = %s", msg_id))
    assert any("Needs a human" in t for t in wait_for(lambda: [t for t in sent_to(hotel.mgr) if "Needs a human" in t]))


def test_flood_is_cut_off(hotel):
    flooder = f"7{uuid4().int % 10**9:09d}"
    hotel.db.execute("insert into reservations (guest_name, contact, room, check_in, check_out)"
                     " values ('Flood', %s, '301', current_date, current_date + 1)", (flooder,))
    for i in range(8):
        telegram(flooder, "thanks so much!")
    wait_for(lambda: one(hotel, "select count(*) = 8 from inbound_messages where sender = %s", flooder))
    decisions = [r[0] for r in hotel.db.execute("select decision from inbound_messages where sender = %s", (flooder,))]
    assert decisions.count("breaker_sender") == 3
    time.sleep(5)
    assert len(sent_to(flooder)) == 5  # only the messages under the limit got a reply
