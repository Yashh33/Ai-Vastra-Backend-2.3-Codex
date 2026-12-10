-- 2026-12-10: two new generation_attempts.attempt_type values, for the AI cost of preparing
-- Instagram posts in the worker: 'ig_frame_pick' (cheap picture pick) and 'ig_model_image'
-- (Nano Banana 2.1 "worn by a model" image).
--
-- ADD-ONLY in effect: the allowed list only grows. Every existing value ('look', 'tryon',
-- 'look_tryon') stays allowed and no row is changed. The column-level CHECK has to be replaced
-- to widen it (Postgres cannot add values to an existing CHECK); both steps run in one
-- transaction, so there is never a moment without the check.
--
-- Until this runs, the worker still prepares Instagram posts normally; only those two kinds of
-- log row are not saved (one "attempt_log write failed" line each in the worker log).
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
  check (attempt_type in ('look', 'tryon', 'look_tryon', 'ig_frame_pick', 'ig_model_image'));

commit;
