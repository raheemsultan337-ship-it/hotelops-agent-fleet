-- The RLS helper doesn't need to be callable over the REST API, so move it out of the
-- exposed schema (Supabase linter: authenticated_security_definer_function_executable).
-- Policies point at the function itself, not its name, so they keep working.
create schema if not exists private;
grant usage on schema private to authenticated;
alter function public.is_dashboard_user() set schema private;
