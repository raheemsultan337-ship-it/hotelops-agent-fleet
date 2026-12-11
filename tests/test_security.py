"""Security tests: what the browser roles (Supabase's anon key and signed-in users) can reach.

Same setup as test_failures.py: DATABASE_URL=postgresql://...  pytest tests/
"""
import json

import psycopg
import pytest

from test_failures import h, ingest, open_ticket, q  # noqa: F401  (h is the shared fixture)

TABLES_A_MANAGER_MAY_READ = {"settings", "inbound_messages", "tickets", "agent_runs", "events"}


def as_user(h, role, email=None):
    """Switch the rest of the test's transaction to a browser role."""
    q(h, f"set local role {role}")
    if email:
        q(h, "select set_config('request.jwt.claims', %s, true)", json.dumps({"email": email}))


def visible(h, relation):
    """Rows the current role can see. Being refused outright counts as seeing none."""
    try:
        with h.conn.transaction():
            return q(h, f"select count(*) from {relation}")[0][0]
    except psycopg.errors.InsufficientPrivilege:
        return 0


def attempt(h, sql, *args):
    """Run a write the current role should not be able to make; a refusal is fine."""
    try:
        with h.conn.transaction():
            q(h, sql, *args)
    except psycopg.errors.InsufficientPrivilege:
        pass


def public_tables(h):
    return [r[0] for r in q(h, "select relname from pg_class where relnamespace = 'public'::regnamespace and relkind = 'r'")]


def test_every_table_has_row_level_security(h):
    off = q(h, "select relname from pg_class where relnamespace = 'public'::regnamespace"
               " and relkind = 'r' and not relrowsecurity")
    assert off == []


def test_every_view_respects_the_callers_rls(h):
    unsafe = q(h, "select relname from pg_class where relnamespace = 'public'::regnamespace and relkind = 'v'"
                  " and not coalesce(reloptions @> '{security_invoker=true}', false)")
    assert unsafe == []


def test_browser_roles_cannot_call_pipeline_functions(h):
    exposed = q(h, """
        select p.proname, r.rolname from pg_proc p cross join (values ('anon'), ('authenticated')) r(rolname)
        where p.pronamespace = 'public'::regnamespace
          and has_function_privilege(r.rolname, p.oid, 'execute')""")
    assert exposed == []


def test_every_function_pins_its_search_path(h):
    loose = q(h, "select proname from pg_proc where pronamespace = 'public'::regnamespace"
                 " and not coalesce(proconfig::text like '%%search_path%%', false)")
    assert loose == []


@pytest.mark.parametrize("role,email", [("anon", None), ("authenticated", "stranger@example.com")])
def test_outsiders_see_nothing(h, role, email):
    open_ticket(h)
    tables = public_tables(h)
    as_user(h, role, email)
    for relation in tables + ["v_ticket_counts", "v_cost_today", "human_queue", "available_technicians"]:
        assert visible(h, relation) == 0, relation


def test_outsiders_cannot_write(h):
    ticket_id = open_ticket(h)
    as_user(h, "anon")
    attempt(h, "update tickets set status = 'closed' where id = %s", ticket_id)
    attempt(h, "delete from tickets where id = %s", ticket_id)
    with pytest.raises(psycopg.Error, match="row-level security|permission denied"):
        with h.conn.transaction():
            q(h, "insert into settings values ('daily_budget_usd_2', 999)")
    q(h, "reset role")
    assert q(h, "select status from tickets where id = %s", ticket_id) == [("assigned",)]


def test_manager_reads_operations_but_not_guest_or_staff_details(h):
    open_ticket(h)
    q(h, "select log_agent_run('router', null, 400)")
    q(h, """insert into n8n_chat_histories (session_id, message) values ('x', '{"text": "my passport number is ..."}')""")
    q(h, "update managers set email = 'boss@example.com' where chat_id = %s", h.mgr)
    tables = public_tables(h)
    as_user(h, "authenticated", "boss@example.com")
    for table in tables:
        assert (visible(h, table) > 0) == (table in TABLES_A_MANAGER_MAY_READ), table


def test_manager_cannot_change_anything_from_the_browser(h):
    ticket_id = open_ticket(h)
    q(h, "update managers set email = 'boss@example.com' where chat_id = %s", h.mgr)
    as_user(h, "authenticated", "boss@example.com")
    attempt(h, "update tickets set status = 'closed' where id = %s", ticket_id)
    attempt(h, "update settings set value = 999 where key = 'daily_budget_usd'")
    q(h, "reset role")
    assert q(h, "select status from tickets where id = %s", ticket_id) == [("assigned",)]
    assert q(h, "select value from settings where key = 'daily_budget_usd'") != [(999,)]


def test_message_text_is_stored_as_data(h):
    evil = "'); drop table tickets; -- <script>alert(1)</script>"
    decision, inbound = ingest(h, h.guest, evil)
    assert decision == "guest"
    assert q(h, "select body from inbound_messages where id = %s", inbound) == [(evil,)]
    assert q(h, "select to_regclass('tickets')")[0][0] is not None
