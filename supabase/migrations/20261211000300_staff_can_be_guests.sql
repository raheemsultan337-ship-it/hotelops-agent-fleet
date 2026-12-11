-- Staff messages are recognised by their form, so a staff member staying at the hotel can still be a guest:
--   manager + "APPROVE 12" / "REJECT 12"    -> manager decision
--   technician + photo or "#12" in the text -> proof
--   anyone with a current booking           -> guest
--   other staff messages                    -> their staff path, which replies with how to use it
create or replace function ingest_message(p_channel channel_t, p_msg_id text, p_sender text, p_body text, p_media_id text default '')
returns table (decision text, inbound_id bigint, channel channel_t, sender text, body text, guest_name text, room text)
language plpgsql set search_path = public, pg_temp as $$
#variable_conflict use_column
declare
  v_sender text := lower(trim(p_sender));
  v_body text := coalesce(p_body, '');
  v_id bigint;
  v_decision text;
  v_res reservations;
  v_manager boolean;
  v_technician boolean;
begin
  insert into inbound_messages (channel, msg_id, sender, body, media_id, decision)
  values (p_channel, p_msg_id, v_sender, v_body, nullif(p_media_id, ''), 'pending')
  on conflict (channel, msg_id) do nothing
  returning id into v_id;

  if v_id is null then
    return query select 'duplicate'::text, null::bigint, p_channel, v_sender, v_body, null::text, null::text;
    return;
  end if;

  v_manager := v_sender in (select chat_id from managers);
  v_technician := v_sender in (select chat_id from technicians);
  select * into v_res from reservations r
  where r.contact = v_sender and current_date between r.check_in and r.check_out
  order by r.check_in desc limit 1;

  if v_manager and v_body ~* '^\s*(approve|reject)\s+#?\d+' then
    v_decision := 'manager';
  elsif v_technician and (nullif(p_media_id, '') is not null or v_body ~ '#\d+') then
    v_decision := 'technician';
  elsif v_res.id is not null or not (v_manager or v_technician) then
    if (select count(*) from inbound_messages m
        where m.sender = v_sender and m.received_at > now() - interval '5 minutes') > setting('sender_limit_5min') then
      v_decision := 'breaker_sender';
    else
      v_decision := case when v_res.id is null then 'unknown_guest' else 'guest' end;
    end if;
  elsif v_technician then
    v_decision := 'technician';
  else
    v_decision := 'manager';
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
