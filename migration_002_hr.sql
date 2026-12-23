-- Migration 002: testers and performance reviews. Run once in the Supabase SQL editor.
-- Note: migration_004_owners.sql later limits these policies to the accounts in public.owners.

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
create policy "read hr cases" on public.hr_cases for select to authenticated using (true);
grant select on public.hr_cases to authenticated;

do $$
begin
  begin alter publication supabase_realtime add table public.hr_cases; exception when duplicate_object then null; end;
end $$;
