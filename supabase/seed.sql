-- Demo data. Replace the chat ids and emails with your own before running.
-- Your Telegram chat id: message the bot once, then look at "chat":{"id":...} in
-- https://api.telegram.org/bot<token>/getUpdates (or ask @userinfobot).
-- With one Telegram account: make it the technician AND the manager, and be the guest by email.

insert into technicians (name, chat_id, skills) values
  ('Ali', '100000001', '{hvac,electrical,plumbing,housekeeping,other}'),
  ('Sara', '100000002', '{plumbing,housekeeping}');

insert into managers (name, chat_id, email) values
  ('Duty manager', '100000001', 'you@example.com');   -- email = your dashboard login

insert into reservations (guest_name, contact, room, check_in, check_out) values
  ('Demo guest', 'guest@example.com', '204', current_date - 1, current_date + 7),
  ('Demo guest (Telegram)', '100000003', '305', current_date - 1, current_date + 7);
