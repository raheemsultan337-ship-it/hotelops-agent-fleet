"""Black-box check of the live Supabase REST API with the public key, the way an outsider would try it.

  SUPABASE_URL=https://<ref>.supabase.co SUPABASE_PUBLISHABLE_KEY=sb_publishable_... pytest tests/test_rest_api.py
"""
import json
import os
import urllib.error
import urllib.request

import pytest

URL = os.environ.get("SUPABASE_URL", "")
KEY = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")
pytestmark = pytest.mark.skipif(not (URL and KEY), reason="set SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY")

TABLES = ["settings", "technicians", "managers", "reservations", "inbound_messages", "tickets",
          "agent_runs", "events", "agent_permissions", "n8n_chat_histories",
          "v_ticket_counts", "v_cost_today", "human_queue", "available_technicians"]
FUNCTIONS = {"ingest_message": {"p_channel": "telegram", "p_msg_id": "x", "p_sender": "1", "p_body": "hi"},
             "create_ticket": {"p_agent": "router", "p_inbound_id": 1, "p_category": "hvac", "p_urgency": "low", "p_summary": "xyz", "p_location": "lobby"},
             "assign_ticket": {"p_agent": "dispatcher", "p_ticket_id": 1, "p_technician_id": 1},
             "submit_proof": {"p_inbound_id": 1}, "record_qa": {"p_agent": "qa", "p_ticket_id": 1, "p_pass": True, "p_reason": "x"},
             "manager_decision": {"p_inbound_id": 1}, "escalate": {"p_inbound_id": 1, "p_reason": "x"},
             "log_agent_run": {"p_agent": "x", "p_inbound_id": 1, "p_chars": 1}, "setting": {"k": "daily_budget_usd"}}


def api(method, path, body=None):
    req = urllib.request.Request(f"{URL}/rest/v1/{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"apikey": KEY, "content-type": "application/json", "prefer": "return=representation"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


@pytest.mark.parametrize("table", TABLES)
def test_public_key_reads_nothing(table):
    status, body = api("GET", f"{table}?select=*&limit=5")
    assert status in (401, 403, 404) or body == [], (status, body)


@pytest.mark.parametrize("function", FUNCTIONS)
def test_public_key_cannot_call_pipeline_functions(function):
    status, body = api("POST", f"rpc/{function}", FUNCTIONS[function])
    assert status in (401, 403, 404), (status, body)


@pytest.mark.parametrize("table,match,row", [("tickets", "id=gt.0", {"status": "closed"}),
                                             ("settings", "key=eq.daily_budget_usd", {"value": 0})])
def test_public_key_cannot_write(table, match, row):
    assert api("POST", table, row)[0] in (401, 403, 404)
    status, body = api("PATCH", f"{table}?{match}", row)
    assert status in (401, 403, 404) or body == [], (status, body)
