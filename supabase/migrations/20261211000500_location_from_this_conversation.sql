-- Don't trust the AI to keep an old ticket's room out of a new problem: the location has to come from the
-- guest in this conversation, either in this message or in their previous message (last 30 minutes) that
-- didn't open a ticket, e.g. "room 204" sent just before "AC not cooling".
create or replace function create_ticket(p_agent text, p_inbound_id bigint, p_category text, p_urgency text,
                                         p_summary text, p_location text)
returns setof tickets language plpgsql set search_path = public, pg_temp as $$
#variable_conflict use_column
declare
  m inbound_messages;
  prev inbound_messages;
  v_location text := trim(coalesce(p_location, ''));
  v_room text;
  v_place text;
  v_said text;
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
  v_said := coalesce(v_room, v_location);
  select * into prev from inbound_messages
  where sender = m.sender and id < m.id order by id desc limit 1;
  if position(lower(v_said) in lower(m.body)) = 0
     and not (prev.decision = 'guest' and prev.received_at > m.received_at - interval '30 minutes'
              and position(lower(v_said) in lower(prev.body)) > 0
              and not exists (select 1 from tickets where inbound_id = prev.id)) then
    raise exception 'location % not stated by the guest: ask the guest which room or area the problem is in', v_said;
  end if;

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
