-- Copy of Shopify orders for reporting (16 Dec 2026). Safe to re-run.
--
-- Shopify only shows an app the last 60 days of orders unless it has the
-- read_all_orders permission, so yearly reports silently missed ~90% of
-- revenue. This table keeps every order: the year from 16 Dec 2025 was loaded
-- once from a Shopify bulk export, and the cron tick saves new and changed
-- orders (core/orders_store.py). The Shopify order id is the primary key, so
-- saving the same order again updates it and can never duplicate it.
--
-- No customer name, phone, email or address is stored here.
create table if not exists shopify_orders (
  id bigint primary key,                        -- Shopify order id
  name text not null,                           -- "#1860"
  created_at timestamptz not null,
  updated_at timestamptz,
  cancelled_at timestamptz,
  financial_status text,                        -- lowercase: pending, paid, voided...
  fulfillment_status text,                      -- fulfilled, partial, unfulfilled
  payment_gateways text[] not null default '{}',
  source_name text,
  is_test boolean not null default false,
  subtotal numeric not null default 0,          -- items after discounts, as ordered
  discounts numeric not null default 0,
  shipping numeric not null default 0,          -- delivery charged, as ordered
  tax numeric not null default 0,
  total numeric not null default 0,
  current_subtotal numeric not null default 0,  -- items after returns/cancellation (net sales)
  current_shipping numeric not null default 0,  -- delivery still charged
  current_total numeric not null default 0,
  line_items jsonb not null default '[]'::jsonb,-- id, product_id, variant_id, title, variant, quantity, current_quantity, price
  synced_at timestamptz not null default now()
);

create index if not exists shopify_orders_created_idx on shopify_orders(created_at);
alter table shopify_orders enable row level security;  -- service role only
