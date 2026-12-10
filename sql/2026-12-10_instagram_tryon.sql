-- ALREADY RUN in Supabase on 2026-12-10 by the owner. Recorded here for history.

alter table public.shops add column if not exists ig_enabled boolean not null default false;
alter table public.shops add column if not exists ig_keywords text[] not null default '{try,price,rate,details,bhav,kitna}'::text[];
alter table public.shops add column if not exists ig_allowed_cities text[] not null default '{Ahmedabad,Gandhinagar}'::text[];
alter table public.shops add column if not exists ig_voucher_text text;
alter table public.shops add column if not exists ig_voucher_valid_days integer not null default 7;
alter table public.shops add column if not exists ig_daily_tryon_limit integer not null default 30;
alter table public.shops add column if not exists store_address text;
alter table public.shops add column if not exists store_maps_url text;
create table if not exists public.instagram_accounts (id uuid primary key default gen_random_uuid(), shop_id uuid not null unique references public.shops(id), ig_user_id text not null unique, ig_username text, access_token text not null, token_expires_at timestamptz, connected_at timestamptz not null default now(), disconnected_at timestamptz, created_at timestamptz not null default now(), updated_at timestamptz not null default now());
create table if not exists public.instagram_posts (id uuid primary key default gen_random_uuid(), shop_id uuid not null references public.shops(id), ig_media_id text not null unique, media_type text, permalink text, caption text, piece_type text not null default 'unknown' check (piece_type in ('earrings','necklace','ring','bangle','set','other','unknown')), source_frame_path text, model_image_path text, status text not null default 'pending' check (status in ('pending','preparing','ready','failed')), error text, is_overridden boolean not null default false, prepared_at timestamptz, created_at timestamptz not null default now(), updated_at timestamptz not null default now());
create index if not exists instagram_posts_shop_created_idx on public.instagram_posts (shop_id, created_at);
alter table public.instagram_posts add column if not exists voucher_text text;
alter table public.instagram_posts add column if not exists voucher_valid_days integer;
create table if not exists public.ig_tryon_sessions (id uuid primary key default gen_random_uuid(), code text not null unique, shop_id uuid not null references public.shops(id), post_id uuid references public.instagram_posts(id), ig_comment_id text unique, ig_commenter_id text, ig_username text, city text, status text not null default 'dm_sent' check (status in ('dm_sent','opened','outside_city','selfie_taken','number_given','generating','sent','failed','limit_reached')), error text, created_at timestamptz not null default now(), opened_at timestamptz, completed_at timestamptz);
create index if not exists ig_tryon_sessions_shop_created_idx on public.ig_tryon_sessions (shop_id, created_at);
create table if not exists public.tryon_leads (id uuid primary key default gen_random_uuid(), shop_id uuid not null references public.shops(id), session_id uuid unique references public.ig_tryon_sessions(id), post_id uuid references public.instagram_posts(id), phone_number text not null, city text, consent_text text not null, consented_at timestamptz not null default now(), voucher_code text unique, voucher_expires_at timestamptz, whatsapp_message_id text, whatsapp_status text, opted_out_at timestamptz, created_at timestamptz not null default now());
create index if not exists tryon_leads_shop_created_idx on public.tryon_leads (shop_id, created_at);
create index if not exists tryon_leads_phone_idx on public.tryon_leads (phone_number);
create or replace function public.ig_tryon_set_updated_at() returns trigger language plpgsql as $$ begin new.updated_at = now(); return new; end; $$;
drop trigger if exists ig_accounts_set_updated_at on public.instagram_accounts;
create trigger ig_accounts_set_updated_at before update on public.instagram_accounts for each row execute function public.ig_tryon_set_updated_at();
drop trigger if exists ig_posts_set_updated_at on public.instagram_posts;
create trigger ig_posts_set_updated_at before update on public.instagram_posts for each row execute function public.ig_tryon_set_updated_at();
alter table public.instagram_accounts enable row level security;
alter table public.instagram_posts enable row level security;
alter table public.ig_tryon_sessions enable row level security;
alter table public.tryon_leads enable row level security;
-- plus one service_role-only ALL policy on each of the 4 tables (ig_accounts_service_all, ig_posts_service_all, ig_sessions_service_all, tryon_leads_service_all), created inside a DO block only if missing
insert into storage.buckets (id, name, public) values ('instagram-posts', 'instagram-posts', false) on conflict (id) do nothing;
