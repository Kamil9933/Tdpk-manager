-- Hourly queue update (supabase/functions/queue-eta). Run after queue_plan_schema.sql.

create table if not exists eta_runs (
  id boolean primary key default true check (id),
  last_run timestamptz,
  last_result jsonb
);
alter table eta_runs enable row level security;
revoke all on eta_runs from anon, authenticated;
insert into eta_runs default values on conflict do nothing;

-- True at most once every 50 minutes, so calling the function more often does nothing.
create or replace function eta_claim() returns boolean
language sql security definer set search_path = public as $$
  with u as (update eta_runs set last_run = now() where id and (last_run is null or last_run < now() - interval '50 minutes') returning 1)
  select exists (select 1 from u)
$$;

create or replace function eta_finish(p_result jsonb) returns void
language sql security definer set search_path = public as $$ update eta_runs set last_result = p_result where id $$;

-- PostEx numbers for jobs that have none. Never overwrites one already there.
create or replace function queue_fill_tracking(p_pairs jsonb) returns integer
language sql security definer set search_path = public as $$
  with u as (
    update print_queue q set postex_tracking = p->>'tracking'
    from jsonb_array_elements(coalesce(p_pairs, '[]')) p
    where q.order_id = p->>'order' and coalesce(q.postex_tracking, '') = '' and p->>'tracking' ~ '^[A-Za-z0-9-]{8,30}$'
      and q.status <> 'cancelled' and not q.extra ? 'removed'
    returning 1)
  select count(*)::int from u
$$;

revoke execute on function eta_claim(), eta_finish(jsonb), queue_fill_tracking(jsonb) from public, anon, authenticated;
grant execute on function eta_claim(), eta_finish(jsonb), queue_fill_tracking(jsonb) to service_role;

-- The schedule (needs the Edge Function secrets saved first):
create extension if not exists pg_cron;
select cron.schedule('queue-eta-hourly', '5 * * * *', $$
  select net.http_post(url := 'https://uiidryzbeurtxidhahjx.supabase.co/functions/v1/queue-eta',
    body := '{}'::jsonb, timeout_milliseconds := 60000) $$);
