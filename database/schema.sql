-- Run once in Supabase: SQL Editor > New query > paste > Run.
create table if not exists profiles(
  id uuid primary key references auth.users on delete cascade,
  username text, email text, avatar_url text, created_at timestamptz default now());
create table if not exists songs(
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users on delete cascade,
  title text, prompt text, lyrics text, genre text, language text, vocal_type text, mood text,
  audio_url text, audio_path text, artwork_url text, error_message text,
  status text not null default 'queued' check (status in ('queued','running','done','failed')),
  created_at timestamptz default now());
create table if not exists generation_jobs(
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users on delete cascade,
  song_id uuid references songs on delete cascade,
  job_type text not null, model_name text, params jsonb default '{}',
  status text not null default 'queued' check (status in ('queued','running','done','failed')),
  progress int not null default 0, error_message text,
  created_at timestamptz default now(), updated_at timestamptz default now());
create table if not exists covers(
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users on delete cascade,
  original_audio_url text, voice_model text, output_audio_url text, status text default 'queued',
  created_at timestamptz default now());
create table if not exists voice_models(
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users on delete cascade,
  voice_name text, model_path text,
  consent_confirmed boolean not null check (consent_confirmed = true),
  created_at timestamptz default now());

create index if not exists songs_user_idx on songs(user_id, created_at desc);
create index if not exists jobs_queue_idx on generation_jobs(status, created_at);
create index if not exists jobs_user_idx on generation_jobs(user_id);
create index if not exists covers_user_idx on covers(user_id);
create index if not exists voices_user_idx on voice_models(user_id);

-- Row Level Security: users only see their own rows. The API uses the service key for writes.
alter table profiles enable row level security;
alter table songs enable row level security;
alter table generation_jobs enable row level security;
alter table covers enable row level security;
alter table voice_models enable row level security;
create policy "own profile read" on profiles for select using (id = auth.uid());
create policy "own profile update" on profiles for update using (id = auth.uid());
create policy "own songs read" on songs for select using (user_id = auth.uid());
create policy "own songs delete" on songs for delete using (user_id = auth.uid());
create policy "own jobs read" on generation_jobs for select using (user_id = auth.uid());
create policy "own covers all" on covers for all using (user_id = auth.uid()) with check (user_id = auth.uid());
create policy "own voices all" on voice_models for all using (user_id = auth.uid()) with check (user_id = auth.uid());

create or replace function handle_new_user() returns trigger language plpgsql security definer set search_path = public as $$
begin insert into profiles(id, email) values (new.id, new.email); return new; end $$;
drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created after insert on auth.users for each row execute function handle_new_user();

-- Private storage bucket for audio; users can read only files under their own user-id folder.
insert into storage.buckets(id, name, public) values ('songs','songs',false) on conflict do nothing;
create policy "own audio read" on storage.objects for select
  using (bucket_id = 'songs' and (storage.foldername(name))[1] = auth.uid()::text);
