-- 003: report ratings, per-request token limits, and the Quality Lead's role.
-- Note: migration_004_owners.sql later limits these policies to the accounts in public.owners.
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

create policy "signed-in users read feedback" on public.feedback
  for select to authenticated using (true);

create policy "signed-in users rate reports" on public.feedback
  for insert to authenticated with check (applied_at is null);

grant select, insert on public.feedback to authenticated;

alter publication supabase_realtime add table public.feedback;

-- Optional token limit you can set per request from the office.
alter table public.tasks add column if not exists budget integer;
