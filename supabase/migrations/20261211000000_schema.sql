-- HotelOps Agent Fleet schema.
-- The safety rules live in the database, not in n8n or the prompts, so they hold
-- even when an AI agent or a workflow misbehaves.

create type channel_t as enum ('telegram', 'email');
create type category_t as enum ('hvac', 'plumbing', 'electrical', 'housekeeping', 'other');
create type urgency_t as enum ('low', 'normal', 'urgent');
create type ticket_status as enum ('open', 'assigned', 'proof_submitted', 'qa_passed', 'closed', 'escalated');

create table settings (key text primary key, value numeric not null);
insert into settings values
  ('sender_limit_5min', 5),          -- more guest messages than this in 5 minutes trips the breaker
  ('daily_budget_usd', 1.00),        -- AI spend cap per day; at the cap, messages wait for a human
  ('max_handoffs', 3),               -- (re)assignments per ticket before a human takes over
  ('usd_per_1k_tokens', 0.0004);

create function setting(k text) returns numeric language sql stable as $$
  select value from settings where key = k
$$;

create table technicians (
  id bigint generated always as identity primary key,
  name text not null,
  chat_id text not null unique,      -- Telegram chat id, the number Telegram sends as message.chat.id
  skills category_t[] not null,
  on_shift boolean not null default true
);

create table managers (
  id bigint generated always as identity primary key,
  name text not null,
  chat_id text not null unique,
  email text unique                  -- allowed to sign in to the dashboard
);

create table reservations (
  id bigint generated always as identity primary key,
  guest_name text not null,
  contact text not null,             -- Telegram chat id or lowercase email
  room text not null,
  check_in date not null,
  check_out date not null
);
create index on reservations (contact);

create table inbound_messages (
  id bigint generated always as identity primary key,
  channel channel_t not null,
  msg_id text not null,
  sender text not null,
  body text not null default '',
  media_id text,
  decision text not null,
  received_at timestamptz not null default now(),
  unique (channel, msg_id)           -- a replayed webhook or re-polled email is a no-op
);
create index on inbound_messages (sender, received_at);

create table tickets (
  id bigint generated always as identity primary key,
  inbound_id bigint not null unique references inbound_messages,  -- one ticket per message, so retries can't duplicate
  channel channel_t not null,
  guest_contact text not null,
  room text not null,
  category category_t not null,
  urgency urgency_t not null,
  summary text not null check (length(summary) between 3 and 500),
  status ticket_status not null default 'open',
  technician_id bigint references technicians,
  handoffs int not null default 0,
  proof_media_id text,
  proof_note text,
  qa_passed boolean,
  qa_reason text,
  approved_by text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table agent_runs (
  id bigint generated always as identity primary key,
  agent text not null,
  inbound_id bigint references inbound_messages,
  tokens int not null,
  cost_usd numeric not null,
  created_at timestamptz not null default now()
);

create table events (
  id bigint generated always as identity primary key,
  ticket_id bigint references tickets,
  inbound_id bigint references inbound_messages,
  kind text not null,
  detail jsonb not null default '{}',
  created_at timestamptz not null default now()
);

-- Which write each agent may make. No agent may close a ticket: only a manager's approval does.
create table agent_permissions (agent text not null, action text not null, primary key (agent, action));
insert into agent_permissions values
  ('router', 'create_ticket'),
  ('dispatcher', 'assign_ticket'),
  ('qa', 'record_qa');

-- n8n's Postgres Chat Memory table (guest conversation history). Created here so RLS covers it;
-- n8n only creates it when missing.
create table n8n_chat_histories (
  id serial primary key,
  session_id varchar(255) not null,
  message jsonb not null
);

-- ---------------------------------------------------------------- helpers

create function log_event(p_kind text, p_ticket bigint, p_inbound bigint, p_detail jsonb default '{}')
returns void language sql as $$
  insert into events (kind, ticket_id, inbound_id, detail) values (p_kind, p_ticket, p_inbound, p_detail)
$$;

create function require_permission(p_agent text, p_action text) returns void language plpgsql as $$
begin
  if not exists (select 1 from agent_permissions where agent = p_agent and action = p_action) then
    raise exception 'permission denied: agent % may not %', p_agent, p_action;
  end if;
end $$;

create function forbid_change() returns trigger language plpgsql as $$
begin
  raise exception '% is append-only', tg_table_name;
end $$;
create trigger events_append_only before update or delete on events
  for each row execute function forbid_change();

-- ---------------------------------------------------------------- ticket rules

create function tickets_guard() returns trigger language plpgsql as $$
begin
  if tg_op = 'UPDATE' and old.status = 'closed' then
    raise exception 'ticket % is already closed', old.id;
  end if;
  new.updated_at := now();

  -- Loop guard: every (re)assignment counts. Past the limit, a human takes over.
  if new.status = 'assigned' and (tg_op = 'INSERT' or old.status <> 'assigned') then
    new.handoffs := new.handoffs + 1;
    if new.handoffs > setting('max_handoffs') then
      new.status := 'escalated';
    end if;
  end if;

  -- No Proof = No Closure
  if new.status = 'closed'
     and (new.proof_media_id is null or new.qa_passed is not true or new.approved_by is null) then
    raise exception 'No Proof = No Closure: ticket % needs a photo, a QA pass and manager approval', new.id;
  end if;
  return new;
end $$;
create trigger tickets_guard before insert or update on tickets
  for each row execute function tickets_guard();

create function tickets_log() returns trigger language plpgsql as $$
begin
  if tg_op = 'INSERT' or old.status is distinct from new.status then
    perform log_event('status:' || new.status, new.id, null, jsonb_build_object(
      'from', case when tg_op = 'UPDATE' then old.status end, 'handoffs', new.handoffs));
  end if;
  return null;
end $$;
create trigger tickets_log after insert or update on tickets
  for each row execute function tickets_log();

-- ---------------------------------------------------------------- pipeline steps (called by n8n)

-- Step 1 for every message: dedup, work out who sent it, apply the breakers.
create function ingest_message(p_channel channel_t, p_msg_id text, p_sender text, p_body text, p_media_id text default '')
returns table (decision text, inbound_id bigint, channel channel_t, sender text, body text, guest_name text, room text)
language plpgsql as $$
#variable_conflict use_column
declare
  v_sender text := lower(trim(p_sender));
  v_body text := coalesce(p_body, '');
  v_id bigint;
  v_decision text;
  v_res reservations;
begin
  insert into inbound_messages (channel, msg_id, sender, body, media_id, decision)
  values (p_channel, p_msg_id, v_sender, v_body, nullif(p_media_id, ''), 'pending')
  on conflict (channel, msg_id) do nothing
  returning id into v_id;

  if v_id is null then
    return query select 'duplicate'::text, null::bigint, p_channel, v_sender, v_body, null::text, null::text;
    return;
  end if;

  if v_sender in (select chat_id from managers) and v_body ~* '^\s*(approve|reject)\s+#?\d+' then
    v_decision := 'manager';
  elsif v_sender in (select chat_id from technicians) then
    v_decision := 'technician';
  elsif v_sender in (select chat_id from managers) then
    v_decision := 'manager';
  elsif (select count(*) from inbound_messages m
         where m.sender = v_sender and m.received_at > now() - interval '5 minutes') > setting('sender_limit_5min') then
    v_decision := 'breaker_sender';
  else
    select * into v_res from reservations r
    where r.contact = v_sender and current_date between r.check_in and r.check_out
    order by r.check_in desc limit 1;
    v_decision := case when v_res.id is null then 'unknown_guest' else 'guest' end;
  end if;

  -- Budget breaker: anything that would reach an AI agent waits for a human once today's spend hits the cap.
  if v_decision in ('guest', 'technician')
     and (select coalesce(sum(cost_usd), 0) from agent_runs where created_at >= current_date) >= setting('daily_budget_usd') then
    v_decision := 'breaker_budget';
  end if;

  update inbound_messages set decision = v_decision where id = v_id;
  perform log_event('inbound:' || v_decision, null, v_id);
  return query select v_decision, v_id, p_channel, v_sender, v_body, v_res.guest_name, v_res.room;
end $$;

-- Router agent's write. The room comes from the reservation, never from the AI or the guest's text.
-- Bad AI output (unknown category/urgency, empty summary) fails the enum casts and checks.
create function create_ticket(p_agent text, p_inbound_id bigint, p_category text, p_urgency text, p_summary text)
returns setof tickets language plpgsql as $$
#variable_conflict use_column
declare
  m inbound_messages;
  v_room text;
begin
  perform require_permission(p_agent, 'create_ticket');
  select * into m from inbound_messages where id = p_inbound_id and decision = 'guest';
  if m.id is null then
    raise exception 'inbound % is not a guest message', p_inbound_id;
  end if;
  select room into v_room from reservations
  where contact = m.sender and current_date between check_in and check_out
  order by check_in desc limit 1;

  insert into tickets (inbound_id, channel, guest_contact, room, category, urgency, summary)
  values (m.id, m.channel, m.sender, v_room, p_category::category_t, p_urgency::urgency_t, p_summary)
  on conflict (inbound_id) do nothing;
  return query select * from tickets where inbound_id = p_inbound_id;
end $$;

-- What the Dispatcher agent's read-only tool sees.
create view available_technicians with (security_invoker = true) as
select t.id, t.name, t.skills,
       count(k.id) filter (where k.status in ('assigned', 'proof_submitted')) as open_jobs
from technicians t
left join tickets k on k.technician_id = t.id
where t.on_shift
group by t.id;

-- Dispatcher agent's write. The database checks the pick is on shift and has the skill.
create function assign_ticket(p_agent text, p_ticket_id bigint, p_technician_id bigint)
returns table (ticket_id bigint, status ticket_status, technician_chat_id text, technician_name text)
language plpgsql as $$
#variable_conflict use_column
declare
  t tickets;
  tech technicians;
begin
  perform require_permission(p_agent, 'assign_ticket');
  select * into t from tickets where id = p_ticket_id for update;
  select * into tech from technicians where id = p_technician_id;
  if t.status = 'assigned' and t.technician_id = p_technician_id then
    return query select t.id, t.status, tech.chat_id, tech.name;  -- retried call: already done
    return;
  end if;
  if t.id is null or t.status <> 'open' then
    raise exception 'ticket % is not open', p_ticket_id;
  end if;
  if tech.id is null or not tech.on_shift or not (t.category = any (tech.skills)) then
    raise exception 'technician % is not on shift with % skills', p_technician_id, t.category;
  end if;
  update tickets set status = 'assigned', technician_id = tech.id where id = t.id returning * into t;
  return query select t.id, t.status, tech.chat_id, tech.name;
end $$;

-- A technician's Telegram reply: photo captioned "#12 replaced the capacitor".
-- Only the assigned technician can submit, and only with a photo.
create function submit_proof(p_inbound_id bigint)
returns table (ticket_id bigint, room text, category category_t, summary text, proof_note text)
language plpgsql as $$
#variable_conflict use_column
declare
  m inbound_messages;
  t tickets;
  v_ticket bigint;
begin
  select * into m from inbound_messages where id = p_inbound_id and decision = 'technician';
  if m.id is null then
    raise exception 'inbound % is not a technician message', p_inbound_id;
  end if;
  v_ticket := (regexp_match(m.body, '#(\d+)'))[1]::bigint;
  if v_ticket is null then
    raise exception 'to send proof, reply with a photo captioned "#<ticket> what you did"';
  end if;
  select k.* into t from tickets k join technicians tech on tech.id = k.technician_id
  where k.id = v_ticket and tech.chat_id = m.sender
  for update of k;
  if t.id is null then
    raise exception 'ticket #% is not assigned to you', v_ticket;
  end if;
  if t.status <> 'assigned' then
    raise exception 'ticket #% is %, not waiting for proof', t.id, t.status;
  end if;
  if m.media_id is null then
    raise exception 'send a photo of the fix, captioned "#% what you did"', t.id;
  end if;
  update tickets
  set status = 'proof_submitted', proof_media_id = m.media_id,
      proof_note = trim(regexp_replace(m.body, '#\d+', ''))
  where id = t.id returning * into t;
  return query select t.id, t.room, t.category, t.summary, t.proof_note;
end $$;

-- QA agent's write. It can only pass or fail the proof; closing needs a manager.
create function record_qa(p_agent text, p_ticket_id bigint, p_pass boolean, p_reason text)
returns table (ticket_id bigint, status ticket_status, room text, summary text, proof_note text,
               qa_reason text, technician_chat_id text, manager_chat_ids text[])
language plpgsql as $$
#variable_conflict use_column
declare
  t tickets;
begin
  perform require_permission(p_agent, 'record_qa');
  select * into t from tickets where id = p_ticket_id for update;
  if t.status is distinct from 'proof_submitted' then
    raise exception 'ticket % has no proof waiting for QA', p_ticket_id;
  end if;
  if p_pass then
    update tickets set status = 'qa_passed', qa_passed = true, qa_reason = p_reason
    where id = t.id returning * into t;
  else
    -- Back to the technician for another try; the loop guard escalates after too many rounds.
    update tickets set status = 'assigned', qa_passed = false, qa_reason = p_reason, proof_media_id = null
    where id = t.id returning * into t;
  end if;
  return query select t.id, t.status, t.room, t.summary, t.proof_note, t.qa_reason,
    (select chat_id from technicians where id = t.technician_id),
    (select array_agg(chat_id) from managers);
end $$;

-- A manager's Telegram reply: "APPROVE 12" or "REJECT 12".
create function manager_decision(p_inbound_id bigint)
returns table (ticket_id bigint, status ticket_status, room text, guest_channel channel_t,
               guest_contact text, technician_chat_id text)
language plpgsql as $$
#variable_conflict use_column
declare
  m inbound_messages;
  t tickets;
  v_match text[];
begin
  select * into m from inbound_messages where id = p_inbound_id and decision = 'manager';
  if m.id is null then
    raise exception 'inbound % is not a manager message', p_inbound_id;
  end if;
  v_match := regexp_match(m.body, '^\s*(approve|reject)\s+#?(\d+)', 'i');
  if v_match is null then
    raise exception 'reply APPROVE <ticket> or REJECT <ticket>';
  end if;
  select * into t from tickets where id = v_match[2]::bigint for update;
  if t.id is null or t.status <> 'qa_passed' then
    raise exception 'ticket #% is not waiting for approval', v_match[2];
  end if;
  if lower(v_match[1]) = 'approve' then
    update tickets set status = 'closed', approved_by = m.sender where id = t.id returning * into t;
  else
    update tickets set status = 'assigned', qa_passed = null, proof_media_id = null
    where id = t.id returning * into t;
  end if;
  return query select t.id, t.status, t.room, t.channel, t.guest_contact,
    (select chat_id from technicians where id = t.technician_id);
end $$;

-- Any step that fails (agent error, bad output, database rejection) hands the message to a human.
create function escalate(p_inbound_id bigint, p_reason text)
returns table (channel channel_t, sender text, ticket_id bigint, reason text, manager_chat_ids text[])
language plpgsql as $$
#variable_conflict use_column
declare
  m inbound_messages;
  v_ticket bigint;
begin
  select * into m from inbound_messages where id = p_inbound_id;
  if m.id is null then
    raise exception 'inbound % not found', p_inbound_id;
  end if;
  update inbound_messages set decision = 'escalated' where id = m.id;
  -- the ticket this message created, or the one a technician's caption names
  select coalesce(
    (select id from tickets where inbound_id = m.id),
    (select k.id from tickets k join technicians tech on tech.id = k.technician_id
     where tech.chat_id = m.sender and k.id = (regexp_match(m.body, '#(\d+)'))[1]::bigint))
  into v_ticket;
  update tickets set status = 'escalated' where id = v_ticket and status <> 'closed';
  perform log_event('escalated', v_ticket, m.id, jsonb_build_object('reason', left(p_reason, 500)));
  return query select m.channel, m.sender, v_ticket, left(p_reason, 500), (select array_agg(chat_id) from managers);
end $$;

-- shortcut: estimates tokens as chars/4 because n8n's Agent node doesn't expose token usage;
-- read usage from the model API if billing accuracy matters.
create function log_agent_run(p_agent text, p_inbound_id bigint, p_chars int) returns void language sql as $$
  insert into agent_runs (agent, inbound_id, tokens, cost_usd)
  values (p_agent, p_inbound_id, ceil(p_chars / 4.0), ceil(p_chars / 4.0) / 1000 * setting('usd_per_1k_tokens'))
$$;

-- ---------------------------------------------------------------- dashboard views

create view v_ticket_counts with (security_invoker = true) as
select status, count(*) as tickets from tickets group by status;

create view v_cost_today with (security_invoker = true) as
select agent, count(*) as runs, sum(tokens) as tokens, round(sum(cost_usd), 4) as cost_usd
from agent_runs where created_at >= current_date group by agent;

create view human_queue with (security_invoker = true) as
select 'ticket' as kind, t.id as ref, t.guest_contact as sender,
       'room ' || t.room || ': ' || t.summary as detail, t.updated_at as at
from tickets t where t.status = 'escalated'
union all
-- shortcut: messages drop off after a day; add a "resolved" flag if staff need to tick them off.
select 'message', m.id, m.sender, m.decision || ': ' || left(m.body, 200), m.received_at
from inbound_messages m
where m.decision in ('breaker_sender', 'breaker_budget', 'unknown_guest', 'escalated')
  and m.received_at > now() - interval '1 day';

-- ---------------------------------------------------------------- security

-- RLS on everything. n8n and the tests connect as the database owner, which bypasses it.
-- The browser (anon key) sees nothing; a signed-in manager listed in `managers` can read.
alter table settings enable row level security;
alter table technicians enable row level security;
alter table managers enable row level security;
alter table reservations enable row level security;
alter table inbound_messages enable row level security;
alter table tickets enable row level security;
alter table agent_runs enable row level security;
alter table events enable row level security;
alter table agent_permissions enable row level security;
alter table n8n_chat_histories enable row level security;

create function is_dashboard_user() returns boolean
language sql stable security definer set search_path = public as $$
  select exists (select 1 from managers where email = auth.jwt() ->> 'email')
$$;

create policy dashboard_read on settings for select to authenticated using (is_dashboard_user());
create policy dashboard_read on inbound_messages for select to authenticated using (is_dashboard_user());
create policy dashboard_read on tickets for select to authenticated using (is_dashboard_user());
create policy dashboard_read on agent_runs for select to authenticated using (is_dashboard_user());
create policy dashboard_read on events for select to authenticated using (is_dashboard_user());

-- What the dashboard reads as a signed-in user; the policies above decide which rows.
-- Explicit so it works whether or not the project grants new tables to the API automatically.
grant select on settings, inbound_messages, tickets, agent_runs, events,
  v_ticket_counts, v_cost_today, human_queue to authenticated;

-- Supabase exposes public functions over its REST API by default. None of these are for the browser.
revoke all on all functions in schema public from public, anon, authenticated;
grant execute on function is_dashboard_user() to authenticated;
