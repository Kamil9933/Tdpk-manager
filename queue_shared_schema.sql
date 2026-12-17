-- One print queue for the Manager and q.thirddimension.pk (Dec 2026).
-- Run after printers_queue_schema.sql.
--
-- q used to keep its own queue_data.json. It now reads and writes print_queue
-- through the q_queue_* functions below, straight from its PHP server, so it
-- doesn't depend on Render being awake. q proves who it is with a random key
-- made on its own server; only the key's SHA-256 is stored here.

create sequence if not exists print_queue_number_seq start 2000000000000;

alter table print_queue
  add column if not exists sort_order bigint default nextval('print_queue_number_seq'),
  add column if not exists extra jsonb not null default '{}'::jsonb;   -- q-only fields (merged, shopify_draft_id, ...)

-- q needs a numeric id on every job, including ones the Manager adds.
alter table print_queue alter column legacy_id set default nextval('print_queue_number_seq')::text;

create table if not exists q_access (
  id boolean primary key default true check (id),
  key_sha256 text,
  imported_at timestamptz,
  rev bigint not null default 1          -- goes up on every queue change
);
alter table q_access enable row level security;
revoke all on q_access from anon, authenticated;
insert into q_access default values on conflict do nothing;

create or replace function print_queue_touch() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  new.updated_at := now();
  return new;
end $$;
create or replace function print_queue_bump() returns trigger
language plpgsql security definer set search_path = public as $$
begin
  update q_access set rev = rev + 1 where id;
  return null;
end $$;
drop trigger if exists print_queue_touch on print_queue;
create trigger print_queue_touch before update on print_queue for each row execute function print_queue_touch();
drop trigger if exists print_queue_bump on print_queue;
create trigger print_queue_bump after insert or update or delete on print_queue for each statement execute function print_queue_bump();

create or replace function q_check_key(p_key text) returns void
language plpgsql stable security definer set search_path = public as $$
begin
  if not exists (select 1 from q_access where key_sha256 = encode(sha256(convert_to(coalesce(p_key, ''), 'UTF8')), 'hex')) then
    raise exception 'denied' using errcode = '42501';
  end if;
end $$;

create or replace function q_ms(t timestamptz) returns bigint
language sql immutable set search_path = public as $$ select (extract(epoch from t) * 1000)::bigint $$;
create or replace function q_ts(v jsonb) returns timestamptz
language sql immutable set search_path = public as $$ select case when jsonb_typeof(v) = 'number' then to_timestamp((v #>> '{}')::numeric / 1000) end $$;

-- A row in the shape q's pages use.
create or replace function q_job_json(r print_queue) returns jsonb
language sql stable set search_path = public as $$
  select (r.extra - 'removed') || jsonb_build_object(
    'id', r.legacy_id, 'name', r.name, 'type', r.type, 'priority', r.priority, 'customer', r.customer,
    'orderId', r.order_id, 'phone', r.phone, 'time', coalesce(r.print_time_hours, 0), 'material', r.material,
    'colour', r.colour, 'printer', r.printer, 'postex_tracking', r.postex_tracking, 'notes', r.notes,
    'status', r.status, 'image', r.image, 'qty', coalesce(r.qty, 1), 'cod_amount', coalesce(r.cod_amount, 0),
    'shopify_order_id', r.shopify_order_id, 'shopify_item_id', r.shopify_item_id,
    'shopify_customer_id', r.shopify_customer_id, 'fails', coalesce(r.fails, '[]'::jsonb))
  || jsonb_build_object(
    'created', q_ms(r.created_at), 'printingStarted', q_ms(r.printing_started_at), 'completedAt', q_ms(r.completed_at),
    'shippedAt', q_ms(r.shipped_at), 'autoArchivedAt', q_ms(r.auto_archived_at))
$$;

-- Writes only the fields present in p (q's field names) to one row.
create or replace function q_apply(p_row uuid, p jsonb) returns void
language plpgsql security definer set search_path = public as $$
declare
  known text[] := array['id','name','type','priority','customer','orderId','phone','time','material','colour','printer',
    'postex_tracking','notes','status','image','qty','cod_amount','shopify_order_id','shopify_item_id',
    'shopify_customer_id','fails','created','printingStarted','completedAt','shippedAt','autoArchivedAt','_saved','removed'];
begin
  update print_queue t set
    name = case when p ? 'name' then coalesce(nullif(p->>'name', ''), 'Unnamed') else t.name end,
    type = case when p ? 'type' then coalesce(p->>'type', 'custom') else t.type end,
    priority = case when p ? 'priority' then coalesce(p->>'priority', 'normal') else t.priority end,
    customer = case when p ? 'customer' then p->>'customer' else t.customer end,
    order_id = case when p ? 'orderId' then p->>'orderId' else t.order_id end,
    phone = case when p ? 'phone' then p->>'phone' else t.phone end,
    print_time_hours = case when p ? 'time' then coalesce((p->>'time')::numeric, 0) else t.print_time_hours end,
    material = case when p ? 'material' then p->>'material' else t.material end,
    colour = case when p ? 'colour' then p->>'colour' else t.colour end,
    printer = case when p ? 'printer' then nullif(p->>'printer', '') else t.printer end,
    postex_tracking = case when p ? 'postex_tracking' then p->>'postex_tracking' else t.postex_tracking end,
    notes = case when p ? 'notes' then p->>'notes' else t.notes end,
    status = case when p ? 'status' then coalesce(nullif(p->>'status', ''), 'queued') else t.status end,
    image = case when p ? 'image' then p->>'image' else t.image end,
    qty = case when p ? 'qty' then greatest(1, coalesce((p->>'qty')::numeric, 1))::int else t.qty end,
    cod_amount = case when p ? 'cod_amount' then coalesce((p->>'cod_amount')::numeric, 0) else t.cod_amount end,
    shopify_order_id = case when p ? 'shopify_order_id' then nullif(p->>'shopify_order_id', '') else t.shopify_order_id end,
    shopify_item_id = case when p ? 'shopify_item_id' then nullif(p->>'shopify_item_id', '') else t.shopify_item_id end,
    shopify_customer_id = case when p ? 'shopify_customer_id' then nullif(p->>'shopify_customer_id', '') else t.shopify_customer_id end,
    fails = case when jsonb_typeof(p->'fails') = 'array' then p->'fails' else t.fails end,
    created_at = case when p ? 'created' then coalesce(q_ts(p->'created'), t.created_at) else t.created_at end,
    printing_started_at = case when p ? 'printingStarted' then q_ts(p->'printingStarted') else t.printing_started_at end,
    completed_at = case when p ? 'completedAt' then q_ts(p->'completedAt') else t.completed_at end,
    shipped_at = case when p ? 'shippedAt' then q_ts(p->'shippedAt') else t.shipped_at end,
    auto_archived_at = case when p ? 'autoArchivedAt' then q_ts(p->'autoArchivedAt') else t.auto_archived_at end,
    extra = t.extra || (p - known)
  where t.id = p_row;
end $$;

-- The queue, or just the revision when q already has this one.
create or replace function q_queue_get(p_key text, p_rev bigint default null) returns jsonb
language plpgsql security definer set search_path = public as $$
declare a q_access;
begin
  perform q_check_key(p_key);
  select * into a from q_access;
  if a.imported_at is null then return jsonb_build_object('needs_import', true); end if;
  if exists (select 1 from print_queue where status = 'shipped' and shipped_at < now() - interval '7 days') then
    update print_queue set status = 'archived', auto_archived_at = now()
      where status = 'shipped' and shipped_at < now() - interval '7 days';
    select * into a from q_access;
  end if;
  if p_rev = a.rev then return jsonb_build_object('rev', a.rev); end if;
  return jsonb_build_object('rev', a.rev, 'queue', coalesce(
    (select jsonb_agg(q_job_json(t) order by t.sort_order, t.created_at) from print_queue t where not t.extra ? 'removed'), '[]'::jsonb));
end $$;

-- p_changes: [{id, set:{field: value}}], an unknown id is a new job.
-- p_deleted: ids. Removed jobs are archived and hidden, never erased, so the
-- order import can't bring them back. p_order: ids in display order, or null.
create or replace function q_queue_save(p_key text, p_changes jsonb, p_deleted text[] default '{}', p_order text[] default null) returns jsonb
language plpgsql security definer set search_path = public as $$
declare c jsonb; v uuid; n int := 0;
begin
  perform q_check_key(p_key);
  if (select imported_at from q_access) is null then raise exception 'not imported'; end if;
  for c in select * from jsonb_array_elements(coalesce(p_changes, '[]'::jsonb)) loop
    if c->>'id' !~ '^\d{1,18}$' then raise exception 'bad id'; end if;
    select id into v from print_queue where legacy_id = c->>'id';
    if v is null then
      insert into print_queue (legacy_id, name) values (c->>'id', 'Unnamed') returning id into v;
    end if;
    perform q_apply(v, c->'set');
    n := n + 1;
  end loop;
  update print_queue set status = 'archived', auto_archived_at = coalesce(auto_archived_at, now()), extra = extra || '{"removed": true}'
    where legacy_id = any(p_deleted);
  if p_order is not null then
    update print_queue t set sort_order = o.n from unnest(p_order) with ordinality o(id, n)
      where t.legacy_id = o.id and t.sort_order is distinct from o.n;
  end if;
  return jsonb_build_object('saved', n, 'rev', (select rev from q_access));
end $$;

-- New Shopify orders: an order that already has jobs (or had them) is skipped.
create or replace function q_queue_add(p_key text, p_jobs jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare j jsonb; v uuid; n int := 0; seen text[];
begin
  perform q_check_key(p_key);
  perform pg_advisory_xact_lock(7314001);
  select coalesce(array_agg(distinct shopify_order_id), '{}') into seen from print_queue where shopify_order_id is not null;
  for j in select * from jsonb_array_elements(p_jobs) loop
    continue when coalesce(j->>'shopify_order_id', '') = '' or j->>'shopify_order_id' = any(seen);
    insert into print_queue (name) values ('Unnamed') returning id into v;
    perform q_apply(v, j);
    n := n + 1;
  end loop;
  return jsonb_build_object('added', n);
end $$;

-- Once: takes over q's queue_data.json. q's copy wins over the old one here.
create or replace function q_queue_import(p_key text, p_jobs jsonb) returns jsonb
language plpgsql security definer set search_path = public as $$
declare j jsonb; pos bigint; v uuid; done uuid[] := '{}'; added int := 0;
begin
  perform q_check_key(p_key);
  perform pg_advisory_xact_lock(7314001);
  if (select imported_at from q_access) is not null then return jsonb_build_object('already', true); end if;
  for j, pos in select e, o from jsonb_array_elements(p_jobs) with ordinality x(e, o) loop
    v := null;
    select id into v from print_queue where legacy_id = j->>'id' and not id = any(done);
    if v is null and coalesce(j->>'shopify_item_id', '') <> '' then
      select id into v from print_queue
        where shopify_item_id = j->>'shopify_item_id' and legacy_id is null and not id = any(done) limit 1;
    end if;
    if v is null then
      insert into print_queue (name) values ('Unnamed') returning id into v;
      added := added + 1;
    end if;
    -- Two old jobs can share an id; the second one keeps its new number.
    if not exists (select 1 from print_queue where legacy_id = j->>'id') then
      update print_queue set legacy_id = j->>'id' where id = v;
    end if;
    perform q_apply(v, j);
    update print_queue set sort_order = pos where id = v;
    done := done || v;
  end loop;
  -- Jobs q had already removed.
  update print_queue set status = 'archived', auto_archived_at = coalesce(auto_archived_at, now()), extra = extra || '{"removed": true}'
    where not id = any(done);
  update print_queue set legacy_id = nextval('print_queue_number_seq')::text where legacy_id is null;
  update q_access set imported_at = now() where id;
  return jsonb_build_object('jobs', cardinality(done), 'added', added);
end $$;

revoke execute on function q_check_key(text), q_apply(uuid, jsonb), q_job_json(print_queue), print_queue_touch(), print_queue_bump(),
  q_queue_get(text, bigint), q_queue_save(text, jsonb, text[], text[]), q_queue_add(text, jsonb), q_queue_import(text, jsonb)
  from public, anon, authenticated;
grant execute on function q_queue_get(text, bigint), q_queue_save(text, jsonb, text[], text[]), q_queue_add(text, jsonb), q_queue_import(text, jsonb) to anon;
