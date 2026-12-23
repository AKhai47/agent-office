-- 004: lock every table to the accounts listed in public.owners.
-- Without this, anyone who signs up on your Supabase project could read tasks and approve runs.
-- Run once in Supabase (SQL Editor), then add your user id (see below).

-- Owners: the only accounts allowed to see or change anything. Add yours after you create it:
--   insert into public.owners (user_id) values ('<your user id from Authentication > Users>');
create table if not exists public.owners (
  user_id uuid primary key references auth.users(id) on delete cascade
);
alter table public.owners enable row level security;
drop policy if exists "see own row" on public.owners;
create policy "see own row" on public.owners for select to authenticated using (user_id = auth.uid());
grant select on public.owners to authenticated;

drop policy if exists "read agents" on public.agents;
create policy "read agents" on public.agents for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "read tasks" on public.tasks;
create policy "read tasks" on public.tasks for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "read events" on public.events;
create policy "read events" on public.events for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "read runner" on public.runner;
create policy "read runner" on public.runner for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "read hr cases" on public.hr_cases;
create policy "read hr cases" on public.hr_cases for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "signed-in users read feedback" on public.feedback;
create policy "signed-in users read feedback" on public.feedback for select to authenticated using (auth.uid() in (select user_id from public.owners));

drop policy if exists "owner creates tasks" on public.tasks;
create policy "owner creates tasks" on public.tasks for insert to authenticated
  with check (created_by = 'owner' and parent_id is null and status = 'queued' and auth.uid() in (select user_id from public.owners));

drop policy if exists "owner approves" on public.tasks;
create policy "owner approves" on public.tasks for update to authenticated
  using (status in ('needs_approval', 'queued') and auth.uid() in (select user_id from public.owners))
  with check (status in ('approved', 'rejected', 'cancelled'));

drop policy if exists "signed-in users rate reports" on public.feedback;
create policy "signed-in users rate reports" on public.feedback
  for insert to authenticated with check (applied_at is null and auth.uid() in (select user_id from public.owners));
