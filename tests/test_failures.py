"""Failure-mode tests: each one tries to break a safety rule and checks the database stops it.

Runs against your Supabase database inside a transaction that is always rolled back,
so nothing is left behind:  DATABASE_URL=postgresql://...  pytest tests/
"""
import os
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest


@pytest.fixture
def h():
    # prepare_threshold=None: Supabase's transaction pooler can't handle prepared statements
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, prepare_threshold=None) as conn:
        with conn.transaction(force_rollback=True):  # nothing a test writes is kept
            cur = conn.cursor()
            cur.execute("update settings set value = 1000 where key = 'daily_budget_usd'")  # real spend today mustn't trip tests
            s = uuid4().hex[:10]
            h = SimpleNamespace(conn=conn, cur=cur, guest=f"g{s}", tech=f"t{s}", mgr=f"m{s}")
            h.tech_id = q(h, "insert into technicians (name, chat_id, skills) values ('T', %s, '{hvac}') returning id", h.tech)[0][0]
            q(h, "insert into managers (name, chat_id) values ('M', %s)", h.mgr)
            q(h, "insert into reservations (guest_name, contact, room, check_in, check_out)"
                 " values ('G', %s, '204', current_date, current_date + 1)", h.guest)
            yield h


def q(h, sql, *args):
    h.cur.execute(sql, args)
    return h.cur.fetchall() if h.cur.description else None


def raises(h, match, sql, *args):
    with pytest.raises(psycopg.Error, match=match):
        with h.conn.transaction():  # savepoint, so the test can keep going after the error
            h.cur.execute(sql, args)


def ingest(h, sender, body="AC not working in room 204", media="", channel="telegram", msg_id=None):
    """Returns (decision, inbound_id)."""
    return q(h, "select decision, inbound_id from ingest_message(%s::channel_t, %s, %s, %s, %s)",
             channel, msg_id or uuid4().hex, sender, body, media)[0]


def status(h, ticket_id):
    return q(h, "select status from tickets where id = %s", ticket_id)[0][0]


def open_ticket(h):
    """Guest message -> Router creates ticket -> Dispatcher assigns it."""
    _, inbound = ingest(h, h.guest)
    ticket_id = q(h, "select id from create_ticket('router', %s, 'hvac', 'normal', 'AC not cooling', '204')", inbound)[0][0]
    q(h, "select * from assign_ticket('dispatcher', %s, %s)", ticket_id, h.tech_id)
    return ticket_id


def send_proof(h, ticket_id):
    _, inbound = ingest(h, h.tech, f"#{ticket_id} replaced the capacitor", media="photo1")
    q(h, "select * from submit_proof(%s)", inbound)


def test_duplicate_webhook_is_ignored(h):
    msg_id = uuid4().hex
    assert ingest(h, h.guest, msg_id=msg_id)[0] == "guest"
    assert ingest(h, h.guest, msg_id=msg_id)[0] == "duplicate"
    assert q(h, "select count(*) from inbound_messages where msg_id = %s", msg_id)[0][0] == 1


def test_duplicate_email_is_ignored(h):
    email = f"{h.guest}@example.com"
    q(h, "insert into reservations (guest_name, contact, room, check_in, check_out)"
         " values ('G', %s, '204', current_date, current_date + 1)", email)
    msg_id = uuid4().hex
    assert ingest(h, email.upper(), channel="email", msg_id=msg_id)[0] == "guest"
    assert ingest(h, email, channel="email", msg_id=msg_id)[0] == "duplicate"


def test_retried_ticket_creation_makes_one_ticket(h):
    _, inbound = ingest(h, h.guest)
    first = q(h, "select id from create_ticket('router', %s, 'hvac', 'normal', 'AC not cooling', '204')", inbound)
    again = q(h, "select id from create_ticket('router', %s, 'hvac', 'normal', 'AC not cooling', '204')", inbound)
    assert first == again
    assert q(h, "select count(*) from tickets where inbound_id = %s", inbound)[0][0] == 1


def test_message_flood_trips_the_breaker(h):
    limit = int(q(h, "select setting('sender_limit_5min')")[0][0])
    decisions = [ingest(h, h.guest)[0] for _ in range(20)]
    assert decisions[:limit] == ["guest"] * limit
    assert set(decisions[limit:]) == {"breaker_sender"}


def test_budget_cap_sends_messages_to_a_human(h):
    q(h, "update settings set value = 0 where key = 'daily_budget_usd'")
    assert ingest(h, h.guest)[0] == "breaker_budget"
    assert ingest(h, h.tech, "#1 fixed", media="p")[0] == "breaker_budget"


def test_unknown_sender_goes_to_a_human(h):
    assert ingest(h, f"stranger{uuid4().hex}")[0] == "unknown_guest"


def test_bad_ai_output_is_rejected(h):
    _, inbound = ingest(h, h.guest)
    raises(h, "invalid input value for enum", "select create_ticket('router', %s, 'banana', 'normal', 'x y z', '204')", inbound)
    raises(h, "invalid input value for enum", "select create_ticket('router', %s, 'hvac', 'asap!!', 'x y z', '204')", inbound)
    raises(h, "check constraint", "select create_ticket('router', %s, 'hvac', 'normal', '', '204')", inbound)


def test_location_must_be_the_guests_room_or_a_shared_area(h):
    def create(location):
        _, inbound = ingest(h, h.guest, f"Something is broken in {location}")
        return q(h, "select room from create_ticket('router', %s, 'hvac', 'normal', 'AC not cooling', %s)", inbound, location)[0][0]
    assert create("room 204") == "Room 204"
    assert create("204") == "Room 204"
    assert create("pool area") == "Pool Area"
    _, inbound = ingest(h, h.guest, "The AC in room 305 is not cooling")
    raises(h, "not booked in room 305", "select create_ticket('router', %s, 'hvac', 'normal', 'AC', 'room 305')", inbound)
    raises(h, "no location", "select create_ticket('router', %s, 'hvac', 'normal', 'AC', '  ')", inbound)


def test_location_must_come_from_this_conversation(h):
    create = "select room from create_ticket('router', %s, 'plumbing', 'normal', 'Shower cold', '204')"
    _, old = ingest(h, h.guest, "The AC in room 204 is not cooling")
    q(h, "select create_ticket('router', %s, 'hvac', 'normal', 'AC not cooling', '204')", old)
    _, new_problem = ingest(h, h.guest, "Now the shower is cold")   # an old ticket's room doesn't carry over
    raises(h, "not stated by the guest", create, new_problem)
    _, room_first = ingest(h, h.guest, "I'm in room 204")             # room said just before the problem counts
    _, problem = ingest(h, h.guest, "the shower is cold")
    assert q(h, create, problem) == [("Room 204",)]


def test_agents_can_only_make_their_own_writes(h):
    ticket_id = open_ticket(h)
    send_proof(h, ticket_id)
    raises(h, "permission denied", "select record_qa('router', %s, true, 'ok')", ticket_id)
    raises(h, "permission denied", "select record_qa('dispatcher', %s, true, 'ok')", ticket_id)
    raises(h, "permission denied", "select assign_ticket('qa', %s, %s)", ticket_id, h.tech_id)


def test_dispatcher_cannot_pick_a_technician_without_the_skill(h):
    _, inbound = ingest(h, h.guest)
    ticket_id = q(h, "select id from create_ticket('router', %s, 'plumbing', 'normal', 'Sink blocked', '204')", inbound)[0][0]
    raises(h, "not on shift with plumbing skills", "select assign_ticket('dispatcher', %s, %s)", ticket_id, h.tech_id)


def test_no_proof_no_closure(h):
    ticket_id = open_ticket(h)
    raises(h, "No Proof = No Closure", "update tickets set status = 'closed' where id = %s", ticket_id)
    send_proof(h, ticket_id)
    q(h, "select * from record_qa('qa', %s, true, 'note matches the fault')", ticket_id)
    # QA passed but no manager has approved yet
    raises(h, "No Proof = No Closure", "update tickets set status = 'closed' where id = %s", ticket_id)


def test_proof_needs_a_photo(h):
    ticket_id = open_ticket(h)
    _, inbound = ingest(h, h.tech, f"#{ticket_id} done")
    raises(h, "send a photo", "select submit_proof(%s)", inbound)


def test_technician_cannot_submit_proof_for_someone_elses_ticket(h):
    ticket_id = open_ticket(h)
    other = f"t{uuid4().hex}"
    q(h, "insert into technicians (name, chat_id, skills) values ('Other', %s, '{hvac}')", other)
    _, inbound = ingest(h, other, f"#{ticket_id} fixed", media="photo1")
    raises(h, "not assigned to you", "select submit_proof(%s)", inbound)


def test_qa_failure_loop_escalates_to_a_human(h):
    ticket_id = open_ticket(h)
    for _ in range(3):
        send_proof(h, ticket_id)
        q(h, "select * from record_qa('qa', %s, false, 'note does not show a fix')", ticket_id)
    assert status(h, ticket_id) == "escalated"


def test_happy_path_closes_after_manager_approval(h):
    ticket_id = open_ticket(h)
    send_proof(h, ticket_id)
    q(h, "select * from record_qa('qa', %s, true, 'note matches the fault')", ticket_id)
    decision, inbound = ingest(h, h.mgr, f"APPROVE {ticket_id}")
    assert decision == "manager"
    q(h, "select * from manager_decision(%s)", inbound)
    assert status(h, ticket_id) == "closed"
    raises(h, "already closed", "update tickets set status = 'assigned' where id = %s", ticket_id)


def test_staff_member_staying_at_the_hotel_is_routed_by_message_form(h):
    q(h, "insert into reservations (guest_name, contact, room, check_in, check_out)"
         " values ('Staff guest', %s, '110', current_date, current_date + 1)", h.tech)
    q(h, "insert into managers (name, chat_id) select 'M2', %s", h.tech)
    assert ingest(h, h.tech, "The shower in my room is cold")[0] == "guest"
    assert ingest(h, h.tech, "#5 replaced the valve", media="p")[0] == "technician"
    assert ingest(h, h.tech, "APPROVE 5")[0] == "manager"
    assert ingest(h, h.tech, "photo only", media="p")[0] == "technician"


def test_event_log_is_append_only(h):
    open_ticket(h)
    raises(h, "append-only", "update events set kind = 'edited'")
    raises(h, "append-only", "delete from events")
