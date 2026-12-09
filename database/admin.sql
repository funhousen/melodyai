-- Run once in Supabase SQL Editor. Stores admin-editable prices and limits. Server-only: no user policies.
create table if not exists app_settings(
  key text primary key, value jsonb not null, updated_at timestamptz default now());
alter table app_settings enable row level security;
