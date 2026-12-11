-- Pin search_path on every public function so a caller can't make them resolve
-- tables or helpers from another schema (Supabase linter: function_search_path_mutable).
do $$
declare f regprocedure;
begin
  for f in select oid::regprocedure from pg_proc
           where pronamespace = 'public'::regnamespace and proconfig is null loop
    execute format('alter function %s set search_path = public, pg_temp', f);
  end loop;
end $$;
