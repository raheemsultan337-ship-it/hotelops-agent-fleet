# HotelOps Agent Fleet

Hotel guests report problems on Telegram or email ("AC not working"). A team of AI agents turns each message into a maintenance ticket, picks a technician and checks the technician's proof of the fix. A human manager approves before anything closes. The safety rules live in Postgres, so they hold even when an agent or the workflow gets something wrong.

**Stack:** n8n · Supabase (Postgres, Auth, RLS) · Gemini · Telegram Bot API · Gmail · Python (tests)

Messaging runs on Telegram because Meta's developer phone verification was blocked. Swapping in WhatsApp Cloud API only touches the intake and outbox nodes: everything after `ingest_message` is channel-agnostic.

```mermaid
flowchart LR
  TG[Telegram webhook<br>secret token checked] --> N[Normalize]
  EM[Gmail trigger] --> N
  N --> I[ingest_message<br>dedup · breakers · who sent it]
  I -->|guest| R[Router agent<br>+ guest memory] --> T[create_ticket] --> D[Dispatcher agent<br>+ Find technicians tool] --> A[assign_ticket]
  I -->|technician photo| P[submit_proof] --> Q[QA agent] --> RQ[record_qa]
  I -->|manager: APPROVE 12| M[manager_decision] --> C[closed]
  I -->|unknown sender / over budget| H[Human]
  R & T & D & A & Q & RQ -.error.-> E[escalate] --> H
  A & RQ & C --> O[Outbox: Telegram or email]
```

Every step writes to an append-only `events` table, and every agent call is logged with its cost in `agent_runs`.

## The agents

| Agent | Decides | Tools (read-only) | Its one write | Can't |
|---|---|---|---|---|
| Router | Does this need a ticket? Where, category, urgency, reply to the guest. Asks for the room or area if the guest hasn't said | — (has per-guest memory) | `create_ticket` | Open a ticket for a room the guest isn't booked in |
| Dispatcher | Which technician | `Find technicians` | `assign_ticket` | Assign someone off shift or without the skill |
| QA | Does the technician's note show a real fix? | — | `record_qa` | Close tickets |
| Manager (human) | Approve or reject the closure | Telegram: `APPROVE 12` / `REJECT 12` | `manager_decision` | Close without proof and a QA pass |

The agents only propose. Each write goes through a database function that checks the agent is allowed to make it (`agent_permissions`) and that the values are valid.

## Safety rules

| Rule | Where it's enforced | Test |
|---|---|---|
| Duplicate webhooks (Telegram retries) and re-polled emails do nothing | unique `(channel, msg_id)` | `test_duplicate_webhook_is_ignored`, `test_duplicate_email_is_ignored` |
| Retried steps don't double up | unique `tickets.inbound_id`, idempotent `assign_ticket` | `test_retried_ticket_creation_makes_one_ticket` |
| Message flood → human | `ingest_message` (more than 5 in 5 min) | `test_message_flood_trips_the_breaker` |
| Daily AI budget cap → human | `ingest_message` checks `agent_runs` | `test_budget_cap_sends_messages_to_a_human` |
| Unknown sender → human | must match a current reservation | `test_unknown_sender_goes_to_a_human` |
| Tickets only for the guest's own room (or a shared area), stated in this conversation | `create_ticket` checks the room against the booking, and that the guest actually said it (an old ticket's room isn't reused); if not, the guest is asked | `test_location_must_be_the_guests_room_or_a_shared_area`, `test_location_must_come_from_this_conversation`, `e2e/test_router_asks_for_the_location_then_uses_the_answer`, `e2e/test_old_room_is_not_reused_for_a_new_problem`, `test_router_live.py` (real Gemini) |
| A staff member staying at the hotel is still a guest | `ingest_message` routes by message form (`APPROVE 12`, photo or `#12`) | `test_staff_member_staying_at_the_hotel_is_routed_by_message_form` |
| Bad AI output is rejected | enum types, check constraints, n8n output schema | `test_bad_ai_output_is_rejected` |
| Agents only make their own writes | `agent_permissions` | `test_agents_can_only_make_their_own_writes`, `test_dispatcher_cannot_pick_a_technician_without_the_skill` |
| **No Proof = No Closure** | `tickets_guard` trigger: photo + QA pass + manager approval | `test_no_proof_no_closure`, `test_proof_needs_a_photo` |
| Only the assigned technician can submit proof | `submit_proof` | `test_technician_cannot_submit_proof_for_someone_elses_ticket` |
| Loop guard: more than 3 handoffs → human | `tickets_guard` counts handoffs | `test_qa_failure_loop_escalates_to_a_human` |
| Event log can't be edited | `events_append_only` trigger | `test_event_log_is_append_only` |
| Forged webhooks are dropped | constant-time check of Telegram's `X-Telegram-Bot-Api-Secret-Token` in n8n | `e2e/test_forged_webhook_is_dropped` |
| Browser can't read data or call the pipeline | RLS on every table, functions revoked from `anon`/`authenticated`, RLS helper in a non-API schema | `test_security.py`, `test_rest_api.py` (live API, public key) |
| Functions can't be hijacked through `search_path` | every function pins `search_path` | `test_every_function_pins_its_search_path` |
| Retry caps | agents: 2 tries; sends and ingest: 3 tries, 2s apart | — |
| A model's quota or outage doesn't stop the fleet | every agent has a fallback model (`gemini-3.5-flash-lite`, then `gemini-2.5-flash`), each with its own free-tier quota | `e2e/test_fallback_model_takes_over_when_the_primary_quota_runs_out` |

Supabase's Security Advisor reports 0 errors and 0 warnings. Its 5 "RLS enabled, no policy" notes are deliberate: staff, reservation, permission and chat-history tables are closed to the browser entirely.

```bash
pip install -r requirements-dev.txt
DATABASE_URL=postgresql://... pytest tests/    # database + security tests, rolled back after each test
SUPABASE_URL=... SUPABASE_PUBLISHABLE_KEY=... pytest tests/test_rest_api.py   # attacks the live REST API with the public key
```

| Suite | What it runs against |
|---|---|
| `test_failures.py` | Every safety rule, by trying to break it |
| `test_security.py` | RLS, grants, `search_path`, and what each browser role can see or change |
| `test_rest_api.py` | The live Supabase REST API, using the public key as an outsider would |
| `test_router_live.py` | The Router prompt against the real Gemini model (needs `GEMINI_API_KEY`) |
| `e2e/test_workflow.py` | The real n8n workflow fed Telegram webhooks; `e2e/fakes.mjs` stands in for Telegram and Gemini, so every path runs without accounts |

On a plain Postgres instead of Supabase, run `tests/local_supabase.sql` first. It recreates Supabase's roles and default grants.

## Setup

1. **Supabase.** Create a project. In the SQL editor, run the files in `supabase/migrations/` in order, then `supabase/seed.sql` with your own Telegram chat ids and emails. Under Authentication, add a user with the manager's email (that's the dashboard login) and turn off public sign-ups.
2. **Telegram.** In Telegram, message **@BotFather**, send `/newbot` and copy the bot token. Send your bot any message, then read your chat id from `https://api.telegram.org/bot<token>/getUpdates` (`"chat":{"id":...}`).
3. **Gemini.** Get an API key from Google AI Studio.
4. **n8n.** Run `npx n8n` (Node 24) or use n8n Cloud. Set the variables from `.env.example`. Expose port 5678 with a tunnel (for example `cloudflared tunnel --url http://localhost:5678`) and put that URL in `WEBHOOK_URL`.
   - Create these credentials: **Supabase Postgres** (the Session pooler connection from Supabase → Connect, SSL `require`), **Gemini**, **Gmail** (OAuth2), and **Telegram bot** (the token).
   - Import `n8n/hotelops.workflow.json`. Open any node with a credential warning and pick the matching credential, then publish the workflow.
   - Point Telegram at it, with the same secret as `TG_WEBHOOK_SECRET`:
     `curl "https://api.telegram.org/bot<token>/setWebhook" -d url=<WEBHOOK_URL>/webhook/telegram -d secret_token=<TG_WEBHOOK_SECRET> -d allowed_updates='["message"]'`
5. **Dashboard.** Put your project URL and publishable key in `dashboard/index.html`, open it in a browser and sign in as the manager.

## Demo (about 3 minutes)

With one Telegram account: in the seed, make your chat id both the technician and the manager, and be the guest by email. Press **Start** in your bot's chat once, since bots can only message people who've started them.

1. **Happy path.** Email "The AC in my room isn't cooling". Then: ticket → the technician gets a Telegram message → reply with a photo captioned `#1 replaced the capacitor` → QA passes → the manager gets "Reply APPROVE 1" → approve → the guest gets an email saying it's fixed.
2. **Duplicate webhook.** Replay a captured webhook with curl: there's still only one ticket.
3. **Flood.** Send 10 quick messages from the guest: the breaker trips and the messages show under "Needs a human".
4. **Bad output or forced failure.** Set `daily_budget_usd` to 0: new messages go to a human. Or send proof without a photo and the technician is told why it was refused.
5. **No Proof = No Closure.** In the SQL editor, run `update tickets set status = 'closed' where id = 2;` and the database refuses.
6. Run `pytest tests/` on screen.

## Known limits

- Token costs are estimates (characters ÷ 4), because n8n's Agent node doesn't expose usage. Good enough for a budget breaker, not for billing.
- The proof photo is kept as a Telegram `file_id`, which only this bot can download. For an audit trail outside Telegram, copy it to Supabase Storage.
- Email senders can be spoofed. Email is only trusted as far as matching a reservation, and staff actions are Telegram-only.
- If the database is down when a webhook arrives, n8n retries 3 times. After that the message is lost, because Telegram already got its 200.
- Verified on n8n 2.50.9 end-to-end with fakes for Telegram and Gemini. The Gmail nodes are disabled in that run, so they're untested until a Google account is connected.

## Layout

```
supabase/migrations/   schema, safety rules, pipeline functions, RLS
supabase/seed.sql      demo hotel staff and reservations
n8n/                   the workflow (import into n8n) and build_workflow.py, which generates it
tests/                 failure-mode, security, live-API and end-to-end tests
dashboard/index.html   live status, cost, human queue and events
```

Work is tracked in Jira: every branch and commit starts with its ticket key (`NX-12: add dedup constraint`).
