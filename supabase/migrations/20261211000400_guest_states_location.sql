-- The guest says where the problem is; the Router asks when they haven't. The database still decides:
-- a room number must be one the guest is booked into, anything else is a shared area (lobby, pool, gym).
drop function create_ticket(text, bigint, text, text, text);

create function create_ticket(p_agent text, p_inbound_id bigint, p_category text, p_urgency text,
                              p_summary text, p_location text)
returns setof tickets language plpgsql set search_path = public, pg_temp as $$
#variable_conflict use_column
declare
  m inbound_messages;
  v_location text := trim(coalesce(p_location, ''));
  v_room text;
  v_place text;
begin
  perform require_permission(p_agent, 'create_ticket');
  select * into m from inbound_messages where id = p_inbound_id and decision = 'guest';
  if m.id is null then
    raise exception 'inbound % is not a guest message', p_inbound_id;
  end if;
  if v_location = '' then
    raise exception 'no location: ask the guest which room or area the problem is in';
  end if;

  v_room := (regexp_match(v_location, '^(?:room\s*)?#?\s*(\w*\d\w*)$', 'i'))[1];  -- "204", "room 204", "12B"
  if v_room is not null then
    if not exists (select 1 from reservations
                   where contact = m.sender and upper(room) = upper(v_room)
                     and current_date between check_in and check_out) then
      raise exception 'guest is not booked in room %', v_room;
    end if;
    v_place := 'Room ' || upper(v_room);
  else
    v_place := initcap(left(v_location, 60));
  end if;

  insert into tickets (inbound_id, channel, guest_contact, room, category, urgency, summary)
  values (m.id, m.channel, m.sender, v_place, p_category::category_t, p_urgency::urgency_t, p_summary)
  on conflict (inbound_id) do nothing;
  return query select * from tickets where inbound_id = p_inbound_id;
end $$;

revoke all on function create_ticket(text, bigint, text, text, text, text) from public, anon, authenticated;

-- tickets.room now holds a label ("Room 204", "Pool"), so the queue no longer prefixes it
create or replace view human_queue with (security_invoker = true) as
select 'ticket' as kind, t.id as ref, t.guest_contact as sender,
       t.room || ': ' || t.summary as detail, t.updated_at as at
from tickets t where t.status = 'escalated'
union all
select 'message', m.id, m.sender, m.decision || ': ' || left(m.body, 200), m.received_at
from inbound_messages m
where m.decision in ('breaker_sender', 'breaker_budget', 'unknown_guest', 'escalated')
  and m.received_at > now() - interval '1 day';
