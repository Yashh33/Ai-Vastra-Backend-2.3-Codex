-- ALREADY RUN in Supabase on 2026-12-10 (by the owner, exactly as below). Recorded here for history.
--
-- 2026-12-10: three new generation_attempts.attempt_type values: 'ig_frame_pick' (worker, cheap
-- picture pick of an Instagram post), 'ig_model_image' (worker, Nano Banana 2.1 "worn by a model"
-- image) and 'ig_tryon' (backend, a customer try-on from the public page /t/<code>).
--
-- ADD-ONLY in effect: the allowed list only grows. Every existing value ('look', 'tryon',
-- 'look_tryon') stays allowed and no row is changed. The column-level CHECK has to be replaced
-- to widen it (Postgres cannot add values to an existing CHECK); both steps run in one
-- transaction, so there is never a moment without the check.
--
-- Until this runs, Instagram posts and try-ons still work normally; only those kinds of log row
-- are not saved (one "attempt_log write failed" line each in the log).
-- Safe to run more than once.

begin;

do $$
declare
  c record;
begin
  for c in
    select conname
    from pg_constraint
    where conrelid = 'public.generation_attempts'::regclass
      and contype = 'c'
      and pg_get_constraintdef(oid) ilike '%attempt_type%'
  loop
    execute format('alter table public.generation_attempts drop constraint %I', c.conname);
  end loop;
end $$;

alter table public.generation_attempts
  add constraint generation_attempts_attempt_type_check
  check (attempt_type in ('look', 'tryon', 'look_tryon', 'ig_frame_pick', 'ig_model_image', 'ig_tryon'));

commit;
