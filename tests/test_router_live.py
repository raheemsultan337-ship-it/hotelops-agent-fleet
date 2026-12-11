"""The Router prompt against the real Gemini model: does it ask for the location instead of guessing?

Uses the exact prompt and output schema from n8n/hotelops.workflow.json. Costs a few cents' fraction per run.
  GEMINI_API_KEY=... pytest tests/test_router_live.py
"""
import json
import os
import pathlib
import urllib.request

import pytest

KEY = os.environ.get("GEMINI_API_KEY", "")
pytestmark = pytest.mark.skipif(not KEY, reason="set GEMINI_API_KEY to run against the real model")
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

wf = json.loads((pathlib.Path(__file__).parent.parent / "n8n" / "hotelops.workflow.json").read_text(encoding="utf-8"))
system = next(n for n in wf["nodes"] if n["name"] == "Router agent")["parameters"]["options"]["systemMessage"]
schema = json.loads(next(n for n in wf["nodes"] if n["name"] == "Output schema (Router agent)")["parameters"]["inputSchema"])


def ask(history, message):
    contents = [{"role": r, "parts": [{"text": t}]} for r, t in history]
    contents.append({"role": "user", "parts": [{"text": f"Message from Alex:\n{message}"}]})
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
            "tools": [{"functionDeclarations": [{"name": "format_final_json_response", "description": "final answer",
                                                 "parameters": schema}]}],
            "toolConfig": {"functionCallingConfig": {"mode": "ANY"}}, "generationConfig": {"temperature": 0}}
    req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
                                 data=json.dumps(body).encode(), headers={"content-type": "application/json", "x-goog-api-key": KEY})
    return json.load(urllib.request.urlopen(req, timeout=60))["candidates"][0]["content"]["parts"][0]["functionCall"]["args"]


old_ticket = [("user", "Message from Alex:\nThe AC in room 204 is not cooling"),
              ("model", json.dumps({"needs_ticket": True, "location": "204", "summary": "AC not cooling", "reply": "A technician is on the way."}))]
asked = [("user", "Message from Alex:\nThe AC is not cooling"),
         ("model", json.dumps({"needs_ticket": False, "location": "", "summary": "AC not cooling", "reply": "Sorry! Which room or area is this in?"}))]
cases = [
    ("new problem, no room", [], "The AC is not cooling", lambda a: not a['needs_ticket'] and not a['location']),
    ("answers 'which room?'", asked, "204", lambda a: a['needs_ticket'] and '204' in a['location']),
    ("new problem after old room", old_ticket, "Now the shower is cold", lambda a: not a['needs_ticket'] and not a['location']),
    ("states room directly", [], "Shower in room 204 is cold", lambda a: a['needs_ticket'] and '204' in a['location']),
    ("shared area", [], "The lobby lights are flickering", lambda a: a['needs_ticket'] and 'lobby' in a['location'].lower()),
]


@pytest.mark.parametrize("name,history,message,check", cases, ids=[c[0] for c in cases])
def test_router_location_behaviour(name, history, message, check):
    answer = ask(history, message)
    assert check(answer), answer
