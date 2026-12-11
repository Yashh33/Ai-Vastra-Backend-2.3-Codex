-- Instagram try-on, shop self-serve (shop app "Instagram" tab) + module switches.
-- ADD-ONLY: new columns (all nullable or with a default), one new table. Nothing is dropped,
-- renamed or changed. Safe to run more than once. Run BEFORE deploying the backend + worker.
--
--   shops.fabrics_enabled                 module switch for the fabric features (default true:
--                                          existing shops keep everything they have today)
--   instagram_posts.posted_at             when the post went up on Instagram (from the Graph API)
--   instagram_posts.display_url           the post's picture as shown on the profile grid
--                                          (Instagram CDN link, refreshed every few hours)
--   instagram_posts.display_url_at        when display_url was last read
--   ig_held_comments                      keyword comments on posts that are not live yet: the
--                                          DM is sent when the shop sets the post live (< 7 days)

alter table public.shops add column if not exists fabrics_enabled boolean not null default true;

alter table public.instagram_posts add column if not exists posted_at timestamptz;
alter table public.instagram_posts add column if not exists display_url text;
alter table public.instagram_posts add column if not exists display_url_at timestamptz;
create index if not exists instagram_posts_shop_posted_idx on public.instagram_posts (shop_id, posted_at desc);

create table if not exists public.ig_held_comments (
  id uuid primary key default gen_random_uuid(),
  shop_id uuid not null references public.shops(id),
  post_id uuid not null references public.instagram_posts(id),
  ig_comment_id text not null unique,
  ig_commenter_id text,
  commented_at timestamptz not null default now(),
  status text not null default 'held' check (status in ('held', 'released', 'expired')),
  released_at timestamptz,
  created_at timestamptz not null default now()
);
create index if not exists ig_held_comments_post_status_idx on public.ig_held_comments (post_id, status);
create index if not exists ig_held_comments_shop_created_idx on public.ig_held_comments (shop_id, created_at);

alter table public.ig_held_comments enable row level security;
do $$
begin
  if not exists (
    select 1 from pg_policies
    where schemaname = 'public' and tablename = 'ig_held_comments' and policyname = 'ig_held_comments_service_all'
  ) then
    create policy ig_held_comments_service_all on public.ig_held_comments
      for all to service_role using (true) with check (true);
  end if;
end $$;
