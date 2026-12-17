-- Print times and the two-printer plan. Run after queue_shared_schema.sql.
-- The plan is worked out on every read (nothing to go stale) and is the same
-- for q and the Manager. It never changes a job's own printer.

-- tdpk.print_minutes / tdpk.grams from Shopify, filled by core/print_data.py.
create table if not exists variant_print_data (
  variant_id bigint primary key,
  print_minutes integer check (print_minutes > 0),
  grams numeric check (grams > 0),
  checked_at timestamptz not null default now()
);
alter table variant_print_data enable row level security;
revoke all on variant_print_data from anon, authenticated;

-- The Shopify line a job came from.
create or replace function queue_job_line(j print_queue) returns jsonb
language sql stable set search_path = public as $$
  select li from shopify_orders o, jsonb_array_elements(o.line_items) li
  where o.id = case when j.shopify_order_id ~ '^\d{1,18}$' then j.shopify_order_id::bigint end
    and li->>'id' = j.shopify_item_id limit 1
$$;

-- Variants whose print time the open jobs need.
create or replace function queue_variant_ids() returns setof bigint
language sql stable set search_path = public as $$
  select distinct (queue_job_line(j)->>'variant_id')::bigint from print_queue j
  where j.status in ('queued', 'printing', 'paused', 'failed') and not j.extra ? 'removed'
    and queue_job_line(j)->>'variant_id' is not null
$$;

-- Minutes for the whole job and where they came from:
--   typed   = hours entered on the job;  shopify = tdpk.print_minutes x quantity
--   none    = a text add-on, not a print; default = 2 hours a piece, needs review
create or replace function queue_job_minutes(j print_queue, out minutes numeric, out source text)
language plpgsql stable set search_path = public as $$
declare li jsonb; m integer; n integer := greatest(coalesce(j.qty, 1), 1);
begin
  if coalesce(j.print_time_hours, 0) > 0 then
    minutes := j.print_time_hours * 60; source := 'typed'; return;
  end if;
  li := queue_job_line(j);
  if li->>'product_id' = '8828693807278' then     -- "Single line text"
    minutes := 0; source := 'none'; return;
  end if;
  select print_minutes into m from variant_print_data where variant_id = (li->>'variant_id')::bigint;
  if m is not null then minutes := m * n; source := 'shopify'; return; end if;
  minutes := 120 * n; source := 'default';
end $$;

-- Printers run 08:00 to 24:00 Pakistan time (16 hours a day).
create or replace function queue_work_add(t timestamptz, mins numeric) returns timestamptz
language plpgsql immutable set search_path = public as $$
declare l timestamp := t at time zone 'Asia/Karachi'; room numeric;
begin
  loop
    if l::time < '08:00' then l := date_trunc('day', l) + interval '8 hours'; end if;
    room := extract(epoch from date_trunc('day', l) + interval '1 day' - l) / 60;
    if mins <= room then return (l + mins * interval '1 minute') at time zone 'Asia/Karachi'; end if;
    mins := mins - room;
    l := date_trunc('day', l) + interval '1 day';
  end loop;
end $$;

-- High priority first, then the oldest order. A job with a printer chosen
-- waits for that printer; the others take whichever A1 is free first.
create or replace function queue_plan(p_now timestamptz default now()) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare
  t0 timestamptz := date_bin('15 minutes', p_now, timestamptz '2026-01-01 00:00+00');
  free jsonb; j print_queue; jm record; lane text; s timestamptz; e timestamptz; left_min numeric;
  jobs jsonb := '{}'; ships jsonb := '{}'; total numeric := 0; missing int := 0; k text; d date;
begin
  free := jsonb_build_object('bambu1', t0, 'bambu2', t0);
  for j in select * from print_queue q where not q.extra ? 'removed' and q.status = 'printing'
           order by q.printer is null, q.printing_started_at loop
    select * into jm from queue_job_minutes(j);
    lane := coalesce(j.printer, (select key from jsonb_each_text(free) f where key in ('bambu1', 'bambu2') order by value::timestamptz, key limit 1));
    s := coalesce(j.printing_started_at, t0);
    left_min := greatest(jm.minutes - greatest(extract(epoch from p_now - s) / 60, 0), 0);
    e := queue_work_add(t0, left_min);
    free := free || jsonb_build_object(lane, greatest(e, coalesce((free->>lane)::timestamptz, t0)));
    total := total + left_min;
    missing := missing + (jm.source = 'default')::int;
    jobs := jobs || jsonb_build_object(j.legacy_id, jsonb_build_object('printer', lane, 'start', q_ms(s), 'end', q_ms(e),
      'hours', round(jm.minutes / 60, 2), 'source', jm.source));
  end loop;
  for j in select * from print_queue q where not q.extra ? 'removed' and q.status in ('queued', 'paused', 'failed')
           order by case q.priority when 'high' then 0 when 'low' then 2 else 1 end, q.created_at, q.sort_order loop
    select * into jm from queue_job_minutes(j);
    if jm.minutes = 0 then
      jobs := jobs || jsonb_build_object(j.legacy_id, jsonb_build_object('hours', 0, 'source', jm.source));
      continue;
    end if;
    lane := coalesce(j.printer, (select key from jsonb_each_text(free) f where key in ('bambu1', 'bambu2') order by value::timestamptz, key limit 1));
    s := queue_work_add(coalesce((free->>lane)::timestamptz, t0), 0);
    if (s at time zone 'Asia/Karachi')::time = '00:00' then s := s + interval '8 hours'; end if;
    e := queue_work_add(s, jm.minutes);
    free := free || jsonb_build_object(lane, e);
    total := total + jm.minutes;
    missing := missing + (jm.source = 'default')::int;
    jobs := jobs || jsonb_build_object(j.legacy_id, jsonb_build_object('printer', lane, 'start', q_ms(s), 'end', q_ms(e),
      'hours', round(jm.minutes / 60, 2), 'source', jm.source));
  end loop;
  -- An order ships when its last piece is printed, plus 1 day of finishing.
  for k, d in
    select coalesce(nullif(q.order_id, ''), q.legacy_id),
      max((greatest(case when q.status = 'done' then coalesce(q.completed_at, t0) else to_timestamp((jobs->q.legacy_id->>'end')::numeric / 1000) end
        + interval '1 day', t0) at time zone 'Asia/Karachi')::date)
    from print_queue q where not q.extra ? 'removed' and (q.status = 'done' or jobs->q.legacy_id ? 'end') group by 1 loop
    ships := ships || jsonb_build_object(k, d);
  end loop;
  for j in select * from print_queue q where not q.extra ? 'removed' and q.status in ('printing', 'queued', 'paused', 'failed', 'done') loop
    k := coalesce(nullif(j.order_id, ''), j.legacy_id);
    if ships ? k then
      jobs := jobs || jsonb_build_object(j.legacy_id, coalesce(jobs->j.legacy_id, '{}') || jsonb_build_object('ready', ships->k));
    end if;
  end loop;
  return jsonb_build_object('jobs', jobs, 'hours_ahead', round(total / 60, 1), 'printers', 2, 'hours_per_day', 16, 'missing_times', missing);
end $$;

-- Keep the real print time on the job once it starts or finishes.
create or replace function print_queue_touch() returns trigger
language plpgsql security definer set search_path = public as $$
declare jm record;
begin
  new.updated_at := now();
  if new.status in ('printing', 'done') and new.status is distinct from old.status and coalesce(new.print_time_hours, 0) = 0 then
    select * into jm from queue_job_minutes(new);
    if jm.source = 'shopify' then new.print_time_hours := round(jm.minutes / 60, 2); end if;
  end if;
  return new;
end $$;

-- q gets the plan with every read. A problem in the plan never hides the queue.
create or replace function q_queue_get(p_key text, p_rev bigint default null) returns jsonb
language plpgsql security definer set search_path = public as $$
declare a q_access; plan jsonb;
begin
  perform q_check_key(p_key);
  select * into a from q_access;
  if a.imported_at is null then return jsonb_build_object('needs_import', true); end if;
  if exists (select 1 from print_queue where status = 'shipped' and shipped_at < now() - interval '7 days') then
    update print_queue set status = 'archived', auto_archived_at = now()
      where status = 'shipped' and shipped_at < now() - interval '7 days';
    select * into a from q_access;
  end if;
  begin plan := queue_plan(); exception when others then raise warning 'queue_plan: %', sqlerrm; end;
  if p_rev = a.rev then return jsonb_build_object('rev', a.rev, 'plan', plan); end if;
  return jsonb_build_object('rev', a.rev, 'plan', plan, 'queue', coalesce(
    (select jsonb_agg(q_job_json(t) order by t.sort_order, t.created_at) from print_queue t where not t.extra ? 'removed'), '[]'::jsonb));
end $$;

revoke execute on function queue_job_line(print_queue), queue_variant_ids(), queue_job_minutes(print_queue), queue_work_add(timestamptz, numeric),
  queue_plan(timestamptz) from public, anon, authenticated;
grant execute on function queue_variant_ids(), queue_plan(timestamptz), queue_job_line(print_queue) to service_role;
