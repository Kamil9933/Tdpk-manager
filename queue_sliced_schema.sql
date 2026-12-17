-- Real print time and grams on every queue job (Dec 2026). Run after
-- queue_plan_schema.sql and queue_eta_schema.sql.
--
-- Each job keeps its own variant, colour, minutes and grams, worked out from
-- the variant's tdpk.print_minutes / tdpk.grams (variant_print_data, refreshed
-- by the queue-eta function). A size without a slice gets 2 h and 50 g a
-- piece, marked "estimated". Filament is taken from stock when a job is
-- printed, not when the order ships; open jobs reserve their grams.

alter table print_queue
  add column if not exists variant_id bigint,
  add column if not exists print_minutes numeric,   -- the whole job
  add column if not exists time_source text,        -- sliced | estimated | typed | none
  add column if not exists grams numeric,           -- the whole job
  add column if not exists grams_source text;       -- sliced | estimated | none
alter table filament_types add column if not exists restock_days numeric;   -- days to get more; 3 if empty
alter table filament_consumption add column if not exists print_queue_id uuid unique references print_queue(id) on delete set null;
alter table eta_runs add column if not exists last_rev bigint;

-- "Grey" in stock and "Gray" on the store are the same colour.
create or replace function colour_key(c text) returns text
language sql immutable set search_path = public as $$
  select nullif(regexp_replace(replace(lower(trim(coalesce(c, ''))), 'grey', 'gray'), '\s+', ' ', 'g'), '')
$$;

-- The colour in a variant title ("Yellow / Small", "Medium / Green", "Gold").
create or replace function queue_colour_of(title text) returns text
language sql stable set search_path = public as $$
  select initcap(colour_key(p)) from unnest(string_to_array(coalesce(title, ''), '/')) with ordinality x(p, n)
  where colour_key(p) in (select colour_key(color) from filament_types where active
    union select unnest(array['black','white','gray','red','blue','green','yellow','purple','orange','pink','gold','silver','brown']))
  order by n limit 1
$$;

-- Fills variant, colour, minutes and grams on a job.
create or replace function queue_fill(inout j print_queue)
language plpgsql stable set search_path = public as $$
declare li jsonb := queue_job_line(j); n int := greatest(coalesce(j.qty, 1), 1); v variant_print_data;
begin
  j.variant_id := coalesce((li->>'variant_id')::bigint, j.variant_id);
  if coalesce(j.colour, '') = '' then
    j.colour := coalesce(queue_colour_of(coalesce(li->>'variant', j.extra->>'variant_title')),
                         queue_colour_of(substring(j.name from ' - (.*)$')));
  end if;
  if coalesce(li->>'product_id', j.extra->>'product_id') = '8828693807278' then   -- "Single line text", not a print
    j.print_minutes := 0; j.time_source := 'none'; j.grams := 0; j.grams_source := 'none'; return;
  end if;
  select * into v from variant_print_data where variant_id = j.variant_id;
  if coalesce(j.print_time_hours, 0) > 0 then j.print_minutes := round(j.print_time_hours * 60); j.time_source := 'typed';
  elsif v.print_minutes is not null then j.print_minutes := v.print_minutes * n; j.time_source := 'sliced';
  else j.print_minutes := 120 * n; j.time_source := 'estimated';
  end if;
  if v.grams is not null then j.grams := round(v.grams * n, 1); j.grams_source := 'sliced';
  else j.grams := 50 * n; j.grams_source := 'estimated';
  end if;
end $$;

create or replace function print_queue_touch() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  if tg_op = 'UPDATE' then new.updated_at := now(); end if;
  new := queue_fill(new);
  return new;
end $$;
drop trigger if exists print_queue_touch on print_queue;
create trigger print_queue_touch before insert or update on print_queue for each row execute function print_queue_touch();

-- New slices reach the open jobs straight away (only rows that change).
create or replace function queue_refill() returns int
language plpgsql security definer set search_path = public as $$
declare n int;
begin
  if not exists (select 1 from print_queue q, queue_fill(q) f where q.status in ('queued', 'printing', 'paused', 'failed') and not q.extra ? 'removed'
      and (f.print_minutes, f.grams, f.time_source, f.variant_id, f.colour) is distinct from (q.print_minutes, q.grams, q.time_source, q.variant_id, q.colour)) then
    return 0;
  end if;
  with u as (update print_queue q set print_minutes = null
    where q.status in ('queued', 'printing', 'paused', 'failed') and not q.extra ? 'removed'
      and ((queue_fill(q)).print_minutes, (queue_fill(q)).grams, (queue_fill(q)).time_source, (queue_fill(q)).variant_id, (queue_fill(q)).colour)
        is distinct from (q.print_minutes, q.grams, q.time_source, q.variant_id, q.colour) returning 1)
  select count(*) into n from u;
  return n;
end $$;
create or replace function variant_print_data_changed() returns trigger
language plpgsql security definer set search_path = public as $$
begin perform queue_refill(); return null; end $$;
drop trigger if exists variant_print_data_changed on variant_print_data;
create trigger variant_print_data_changed after insert or update or delete on variant_print_data
  for each statement execute function variant_print_data_changed();

-- Kept for anything still calling it: the job's stored minutes.
drop function if exists queue_job_minutes(print_queue);
create function queue_job_minutes(j print_queue, out minutes numeric, out source text)
language sql stable set search_path = public as $$
  select coalesce(j.print_minutes, (queue_fill(j)).print_minutes), coalesce(j.time_source, (queue_fill(j)).time_source)
$$;

-- Variants the open jobs need.
create or replace function queue_variant_ids() returns setof bigint
language sql stable set search_path = public as $$
  select distinct variant_id from print_queue
  where status in ('queued', 'printing', 'paused', 'failed') and not extra ? 'removed' and variant_id is not null
$$;

-- Open jobs whose order isn't saved here yet: the function asks Shopify.
create or replace function queue_jobs_without_variant() returns table(legacy_id text, item_id text)
language sql stable set search_path = public as $$
  select legacy_id, shopify_item_id from print_queue
  where status in ('queued', 'printing', 'paused', 'failed') and not extra ? 'removed'
    and variant_id is null and shopify_item_id ~ '^\d{1,18}$' and coalesce(time_source, '') <> 'none'
$$;
create or replace function queue_set_variants(p jsonb) returns int
language sql security definer set search_path = public as $$
  with u as (update print_queue q set variant_id = (x->>'variant_id')::bigint,
      extra = q.extra || jsonb_strip_nulls(jsonb_build_object('variant_title', x->>'variant_title', 'product_id', x->>'product_id'))
    from jsonb_array_elements(coalesce(p, '[]')) x
    where q.legacy_id = x->>'id' and q.variant_id is null and x->>'variant_id' ~ '^\d{1,18}$' returning 1)
  select count(*)::int from u
$$;

-- Printers run 08:00 to 24:00. Printing jobs first (time left), then by
-- priority and age, each on its chosen printer or whichever is free first.
-- Done, failed and cancelled jobs take no time.
create or replace function queue_plan(p_now timestamptz default now()) returns jsonb
language plpgsql stable security definer set search_path = public as $$
declare
  t0 timestamptz := date_bin('15 minutes', p_now, timestamptz '2026-01-01 00:00+00');
  free jsonb := jsonb_build_object('bambu1', t0, 'bambu2', t0);
  work jsonb := jsonb_build_object('bambu1', 0, 'bambu2', 0);
  j print_queue; m numeric; src text; lane text; s timestamptz; e timestamptz; left_min numeric;
  jobs jsonb := '{}'; ships jsonb := '{}'; total numeric := 0; guessed int := 0; k text; d date;
begin
  for j in select * from print_queue q where not q.extra ? 'removed' and q.status in ('printing', 'queued', 'paused')
           order by q.status <> 'printing', q.printer is null, q.printing_started_at,
                    case q.priority when 'high' then 0 when 'low' then 2 else 1 end, q.created_at, q.sort_order loop
    select minutes, source into m, src from queue_job_minutes(j);
    if m = 0 then
      jobs := jobs || jsonb_build_object(j.legacy_id, jsonb_build_object('hours', 0, 'source', src));
      continue;
    end if;
    lane := case when j.printer in ('bambu1', 'bambu2') then j.printer
                 else (select key from jsonb_each_text(free) order by value::timestamptz, (work->>key)::numeric, key limit 1) end;
    if j.status = 'printing' then
      s := coalesce(j.printing_started_at, t0);
      left_min := greatest(m - greatest(extract(epoch from p_now - s) / 60, 0), 0);
      e := queue_work_add(greatest(t0, (free->>lane)::timestamptz), left_min);
    else
      left_min := m;
      s := queue_work_add((free->>lane)::timestamptz, 0);
      if (s at time zone 'Asia/Karachi')::time = '00:00' then s := s + interval '8 hours'; end if;
      e := queue_work_add(s, m);
    end if;
    free := free || jsonb_build_object(lane, e);
    work := work || jsonb_build_object(lane, (work->>lane)::numeric + left_min);
    total := total + left_min;
    guessed := guessed + (src = 'estimated')::int;
    jobs := jobs || jsonb_build_object(j.legacy_id, jsonb_build_object('printer', lane, 'start', q_ms(s), 'end', q_ms(e),
      'hours', round(m / 60, 2), 'left', round(left_min / 60, 2), 'source', src));
  end loop;
  -- An order ships when its last piece is printed, plus 1 day of finishing.
  for k, d in
    select coalesce(nullif(q.order_id, ''), q.legacy_id),
      max((greatest(case when q.status = 'done' then coalesce(q.completed_at, t0) else to_timestamp((jobs->q.legacy_id->>'end')::numeric / 1000) end
        + interval '1 day', t0) at time zone 'Asia/Karachi')::date)
    from print_queue q where not q.extra ? 'removed' and (q.status = 'done' or jobs->q.legacy_id ? 'end') group by 1 loop
    ships := ships || jsonb_build_object(k, d);
  end loop;
  for j in select * from print_queue q where not q.extra ? 'removed' and q.status in ('printing', 'queued', 'paused', 'done') loop
    k := coalesce(nullif(j.order_id, ''), j.legacy_id);
    if ships ? k then
      jobs := jobs || jsonb_build_object(j.legacy_id, coalesce(jobs->j.legacy_id, '{}') || jsonb_build_object('ready', ships->k));
    end if;
  end loop;
  return jsonb_build_object('jobs', jobs, 'hours_ahead', round(total / 60, 1), 'printers', 2, 'hours_per_day', 16,
    'printer_free_in_hours', jsonb_build_array(round((work->>'bambu1')::numeric / 60, 1), round((work->>'bambu2')::numeric / 60, 1)),
    'estimated', guessed, 'missing_times', guessed);
end $$;

-- ── Filament ──
create or replace function filament_type_for(c text) returns uuid
language sql stable set search_path = public as $$
  select case when count(*) = 1 then min(id::text)::uuid end from filament_types where active and colour_key(color) = colour_key(c)
$$;

-- Printed: its grams leave stock. Back in the queue: they return.
create or replace function queue_filament_used() returns trigger
language plpgsql security definer set search_path = public as $$
declare t uuid;
begin
  if new.status in ('done', 'shipped') and old.status in ('queued', 'printing', 'paused', 'failed')
     and not new.extra ? 'removed' and coalesce(new.grams, 0) > 0 then
    t := filament_type_for(new.colour);
    insert into filament_consumption (filament_type_id, grams, shopify_order_id, shopify_order_name, product_id, variant_id,
        product_title, variant_title, matched, print_queue_id)
    values (t, new.grams, case when new.shopify_order_id ~ '^\d{1,18}$' then new.shopify_order_id::bigint end, new.order_id,
        (queue_job_line(new)->>'product_id')::bigint, new.variant_id, new.name, new.colour,
        case when t is not null and new.grams_source = 'sliced' then 'auto' else 'needs_review' end, new.id)
    on conflict (print_queue_id) do nothing;
  elsif new.status in ('queued', 'printing', 'paused') and old.status in ('done', 'shipped') then
    delete from filament_consumption where print_queue_id = new.id and matched <> 'manual';
  end if;
  return null;
end $$;
drop trigger if exists queue_filament_used on print_queue;
create trigger queue_filament_used after update of status on print_queue for each row execute function queue_filament_used();

-- Per colour: stock, grams the open jobs still need, and what's left.
create or replace function filament_available()
returns table(colour text, filament_type_ids uuid[], stock numeric, reserved numeric, available numeric, restock_days numeric)
language sql stable security definer set search_path = public as $$
  with st as (
    select colour_key(t.color) k, array_agg(t.id) ids, min(t.restock_days) days,
      sum(coalesce((select sum(grams) from filament_purchases p where p.filament_type_id = t.id), 0)
        - coalesce((select sum(grams) from filament_consumption c where c.filament_type_id = t.id), 0)) stock
    from filament_types t where t.active group by 1),
  rs as (
    select colour_key(colour) k, sum(grams) reserved from print_queue
    where status in ('queued', 'printing', 'paused') and not extra ? 'removed' and colour_key(colour) is not null group by 1)
  select initcap(coalesce(st.k, rs.k)), coalesce(st.ids, '{}'), round(coalesce(st.stock, 0), 1), round(coalesce(rs.reserved, 0), 1),
    round(coalesce(st.stock, 0) - coalesce(rs.reserved, 0), 1), coalesce(st.days, 3)
  from st full join rs on rs.k = st.k
$$;

-- The shop metafield tdpk.queue. No grams or minutes in it.
create or replace function queue_publish() returns jsonb
language sql stable security definer set search_path = public as $$
  with p as (select queue_plan() v)
  select jsonb_build_object('hours_ahead', (v->>'hours_ahead')::numeric, 'printers', 2, 'hours_per_day', 16,
    'printer_free_in_hours', v->'printer_free_in_hours',
    'low_colours', coalesce((select jsonb_object_agg(colour, restock_days order by colour) from filament_available() where available < 300), '{}'),
    'updated_at', to_char(now() at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
  from p
$$;

-- Every 5 minutes: runs when the queue changed (at most every 4 minutes) and
-- at least every 55 minutes.
create or replace function eta_claim() returns boolean
language sql security definer set search_path = public as $$
  with u as (update eta_runs set last_run = now() where id and (last_run is null or last_run < now() - interval '55 minutes'
    or (last_rev is distinct from (select rev from q_access) and last_run < now() - interval '4 minutes')) returning 1)
  select exists (select 1 from u)
$$;
create or replace function eta_finish(p_result jsonb) returns void
language sql security definer set search_path = public as $$
  update eta_runs set last_result = p_result, last_rev = (select rev from q_access) where id
$$;
select cron.schedule('queue-eta-hourly', '*/5 * * * *', $c$
  select net.http_post(url := 'https://uiidryzbeurtxidhahjx.supabase.co/functions/v1/queue-eta',
    body := '{}'::jsonb, timeout_milliseconds := 60000) $c$);

revoke execute on function colour_key(text), queue_colour_of(text), queue_fill(print_queue), queue_refill(), variant_print_data_changed(),
  queue_job_minutes(print_queue), queue_variant_ids(), queue_jobs_without_variant(), queue_set_variants(jsonb), queue_plan(timestamptz),
  filament_type_for(text), queue_filament_used(), filament_available(), queue_publish(), eta_claim(), eta_finish(jsonb)
  from public, anon, authenticated;
grant execute on function queue_variant_ids(), queue_jobs_without_variant(), queue_set_variants(jsonb), queue_plan(timestamptz),
  filament_available(), queue_publish(), eta_claim(), eta_finish(jsonb) to service_role;

-- Existing jobs: fill them once.
update print_queue set print_minutes = null where not extra ? 'removed' and status in ('queued', 'printing', 'paused', 'failed', 'done');
