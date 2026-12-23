-- Agent Company schema for Supabase
-- Run this once in the Supabase SQL editor.

create extension if not exists pgcrypto;

create table if not exists public.agents (
  id text primary key,
  name text not null,
  title text not null default '',
  dept text not null default '',
  role text not null default 'worker' check (role in ('ceo', 'head', 'worker')),
  reports_to text references public.agents(id),
  status text not null default 'offline',
  task text not null default '',
  progress int,
  detail text not null default '',
  current_task uuid,
  tokens_today bigint not null default 0,
  updated_at timestamptz not null default now()
);

create table if not exists public.tasks (
  id uuid primary key default gen_random_uuid(),
  parent_id uuid references public.tasks(id) on delete cascade,
  title text not null,
  brief text not null default '',
  assignee text not null references public.agents(id),
  created_by text not null default 'owner',
  status text not null default 'queued' check (status in
    ('queued', 'running', 'waiting', 'review', 'needs_approval', 'approved', 'rejected', 'done', 'failed', 'cancelled')),
  result text,
  artifacts jsonb not null default '[]',
  approval jsonb,
  attempts int not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index if not exists tasks_status_idx on public.tasks (status);
create index if not exists tasks_parent_idx on public.tasks (parent_id);

create table if not exists public.events (
  id bigint generated always as identity primary key,
  ts timestamptz not null default now(),
  agent_id text,
  task_id uuid,
  kind text not null default 'info',
  text text not null
);
create index if not exists events_ts_idx on public.events (ts desc);

create table if not exists public.runner (
  id int primary key default 1,
  last_seen timestamptz,
  host text,
  tokens_today bigint not null default 0,
  token_budget bigint,
  note text
);
insert into public.runner (id) values (1) on conflict do nothing;

-- Owners: the only accounts allowed to see or change anything. Add yours after you create it:
--   insert into public.owners (user_id) values ('<your user id from Authentication > Users>');
create table if not exists public.owners (
  user_id uuid primary key references auth.users(id) on delete cascade
);
alter table public.owners enable row level security;
drop policy if exists "see own row" on public.owners;
create policy "see own row" on public.owners for select to authenticated using (user_id = auth.uid());
grant select on public.owners to authenticated;

-- Row level security: only owners can read; owners can create tasks and approve/reject.
-- The runner uses the service role key, which bypasses RLS.
alter table public.agents enable row level security;
alter table public.tasks enable row level security;
alter table public.events enable row level security;
alter table public.runner enable row level security;

drop policy if exists "read agents" on public.agents;
create policy "read agents" on public.agents for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "read tasks" on public.tasks;
create policy "read tasks" on public.tasks for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "owner creates tasks" on public.tasks;
create policy "owner creates tasks" on public.tasks for insert to authenticated
  with check (created_by = 'owner' and parent_id is null and status = 'queued' and auth.uid() in (select user_id from public.owners));

drop policy if exists "owner approves" on public.tasks;
create policy "owner approves" on public.tasks for update to authenticated
  using (status in ('needs_approval', 'queued') and auth.uid() in (select user_id from public.owners))
  with check (status in ('approved', 'rejected', 'cancelled'));

drop policy if exists "read events" on public.events;
create policy "read events" on public.events for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "read runner" on public.runner;
create policy "read runner" on public.runner for select to authenticated using (auth.uid() in (select user_id from public.owners));

-- Table access for signed-in users (row level security above still limits what they can do)
grant select on public.agents, public.events, public.runner to authenticated;
grant select, insert, update on public.tasks to authenticated;

-- Live updates for the office page
do $$
begin
  begin alter publication supabase_realtime add table public.agents; exception when duplicate_object then null; end;
  begin alter publication supabase_realtime add table public.tasks; exception when duplicate_object then null; end;
  begin alter publication supabase_realtime add table public.events; exception when duplicate_object then null; end;
  begin alter publication supabase_realtime add table public.runner; exception when duplicate_object then null; end;
end $$;

-- ---------------------------------------------------------------
-- Migration 002: testers and performance reviews. Run once in the Supabase SQL editor.

alter table public.agents add column if not exists strikes int not null default 0;
alter table public.agents add column if not exists generation int not null default 1;
alter table public.agents add column if not exists persona_override text;
alter table public.agents add column if not exists hired_at timestamptz not null default now();
alter table public.agents drop constraint if exists agents_role_check;
alter table public.agents add constraint agents_role_check
  check (role in ('ceo', 'head', 'worker', 'tester', 'hr'));

alter table public.tasks add column if not exists tokens int not null default 0;
alter table public.tasks add column if not exists test jsonb;
alter table public.tasks drop constraint if exists tasks_status_check;
alter table public.tasks add constraint tasks_status_check
  check (status in ('queued', 'running', 'waiting', 'review', 'testing', 'hr_hold',
                    'needs_approval', 'approved', 'rejected', 'done', 'failed', 'cancelled'));

create table if not exists public.hr_cases (
  id uuid primary key default gen_random_uuid(),
  agent_id text not null references public.agents(id),
  task_id uuid references public.tasks(id) on delete set null,
  tester_id text,
  offense int not null,
  generation int not null,
  findings jsonb,
  decision text not null default 'pending' check (decision in ('pending', 'coached', 'retrained')),
  reason text,
  new_style text,
  created_at timestamptz not null default now(),
  decided_at timestamptz
);

alter table public.hr_cases enable row level security;
drop policy if exists "read hr cases" on public.hr_cases;
create policy "read hr cases" on public.hr_cases for select to authenticated using (auth.uid() in (select user_id from public.owners));
grant select on public.hr_cases to authenticated;

do $$
begin
  begin alter publication supabase_realtime add table public.hr_cases; exception when duplicate_object then null; end;
end $$;
-- 003: report ratings, per-request token limits, and the Quality Lead's role.
-- Run once in Supabase (SQL Editor), then restart the runner.

create table if not exists public.feedback (
  id bigint generated always as identity primary key,
  task_id uuid not null references public.tasks(id) on delete cascade,
  rating smallint not null check (rating in (-1, 1)),
  note text not null default '',
  created_at timestamptz not null default now(),
  applied_at timestamptz
);

alter table public.feedback enable row level security;

drop policy if exists "signed-in users read feedback" on public.feedback;
create policy "signed-in users read feedback" on public.feedback
  for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "signed-in users rate reports" on public.feedback;
create policy "signed-in users rate reports" on public.feedback
  for insert to authenticated with check (applied_at is null and auth.uid() in (select user_id from public.owners));

grant select, insert on public.feedback to authenticated;

alter publication supabase_realtime add table public.feedback;

-- Optional token limit you can set per request from the office.
alter table public.tasks add column if not exists budget integer;
