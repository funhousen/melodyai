-- Run once in Supabase SQL Editor AFTER schema.sql. Required before the new backend will work.
alter table songs add column if not exists owner text not null default 'user';  -- 'platform' = made on the free plan

-- Only the server (service key) can write these; users can only read their own rows.
create table if not exists subscriptions(
  user_id uuid primary key references auth.users on delete cascade,
  plan text not null check (plan in ('weekly','monthly')),
  expires_at timestamptz not null,
  updated_at timestamptz default now());
create table if not exists payments(
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references auth.users on delete cascade,
  reference text unique not null,
  plan text not null, amount_kes int not null,
  status text not null default 'pending' check (status in ('pending','paid')),
  created_at timestamptz default now(), paid_at timestamptz);
create index if not exists payments_user_idx on payments(user_id);
alter table subscriptions enable row level security;
alter table payments enable row level security;
create policy "own subscription read" on subscriptions for select using (user_id = auth.uid());
create policy "own payments read" on payments for select using (user_id = auth.uid());
