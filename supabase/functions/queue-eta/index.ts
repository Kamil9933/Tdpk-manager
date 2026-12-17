// Hourly queue update, run by Supabase (queue_eta_schema.sql schedules it).
//   1. Print times: tdpk.print_minutes / tdpk.grams of the open jobs' variants.
//   2. PostEx tracking numbers for jobs that have none yet.
//   3. Shop metafield tdpk.queue: {hours_ahead, printers, hours_per_day, updated_at}.
// Runs at most once every 50 minutes however often it's called, so it can be
// public. Logins are Edge Function secrets: SHOPIFY_STORE, and SHOPIFY_TOKEN or
// SHOPIFY_CLIENT_ID + SHOPIFY_CLIENT_SECRET, and POSTEX_TOKEN.
import { createClient } from "jsr:@supabase/supabase-js@2";

const env = (k: string) => Deno.env.get(k) ?? "";
const db = createClient(env("SUPABASE_URL"), env("SUPABASE_SERVICE_ROLE_KEY"), { auth: { persistSession: false } });
const STORE = env("SHOPIFY_STORE").replace(/\/$/, "");
const SHOP = STORE.startsWith("http") ? STORE : `https://${STORE}`;
const API = env("SHOPIFY_API_VERSION") || "2026-01";
const POSTEX = env("POSTEX_BASE") || "https://api.postex.pk/services/integration/api/order";

async function shopifyToken(): Promise<string> {
  if (env("SHOPIFY_TOKEN")) return env("SHOPIFY_TOKEN");
  const r = await fetch(`${SHOP}/admin/oauth/access_token`, {
    method: "POST",
    body: new URLSearchParams({ grant_type: "client_credentials", client_id: env("SHOPIFY_CLIENT_ID"), client_secret: env("SHOPIFY_CLIENT_SECRET") }),
  });
  if (!r.ok) throw new Error(`Shopify login answered ${r.status}`);
  return (await r.json()).access_token;
}

async function gql(token: string, query: string, variables: unknown = {}) {
  const r = await fetch(`${SHOP}/admin/api/${API}/graphql.json`, {
    method: "POST",
    headers: { "X-Shopify-Access-Token": token, "Content-Type": "application/json" },
    body: JSON.stringify({ query, variables }),
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok || j.errors) throw new Error(`Shopify answered ${r.status}: ${JSON.stringify(j.errors ?? "").slice(0, 200)}`);
  return j.data;
}

function positive(field: { value?: string } | null, whole: boolean) {
  const n = Number(field?.value);
  if (!Number.isFinite(n) || n <= 0 || n >= 1e6) return null;
  const v = whole ? Math.round(n) : n;
  return v > 0 ? v : null;
}

async function printTimes(token: string) {
  const { data: ids, error } = await db.rpc("queue_variant_ids");
  if (error) throw new Error(error.message);
  const rows = [];
  for (let i = 0; i < ids.length; i += 100) {
    const d = await gql(token, `query($ids: [ID!]!) { nodes(ids: $ids) { ... on ProductVariant { id
      minutes: metafield(namespace: "tdpk", key: "print_minutes") { value }
      grams: metafield(namespace: "tdpk", key: "grams") { value } } } }`,
      { ids: ids.slice(i, i + 100).map((v: number) => `gid://shopify/ProductVariant/${v}`) });
    for (const n of d.nodes) {
      if (n?.id) rows.push({ variant_id: Number(n.id.split("/").pop()), print_minutes: positive(n.minutes, true),
        grams: positive(n.grams, false), checked_at: new Date().toISOString() });
    }
  }
  if (rows.length) {
    const { error: e } = await db.from("variant_print_data").upsert(rows);
    if (e) throw new Error(e.message);
  }
  return rows.filter((r) => r.print_minutes).length;
}

async function trackingNumbers() {
  const day = (d: Date) => d.toISOString().slice(0, 10);
  const q = { orderStatusId: "0", startDate: day(new Date(Date.now() - 30 * 864e5)), endDate: day(new Date(Date.now() + 864e5)) };
  const r = await fetch(`${POSTEX}/v1/get-all-order?${new URLSearchParams(q)}`, { headers: { token: env("POSTEX_TOKEN"), ...q } });
  if (!r.ok) throw new Error(`PostEx answered ${r.status}`);
  const parcels = ((await r.json()).dist ?? []) as Record<string, string>[];
  // Newest booking wins. A cancelled or not yet booked parcel gives no number.
  parcels.sort((a, b) => String(a.transactionDate ?? a.orderDate ?? "").localeCompare(String(b.transactionDate ?? b.orderDate ?? "")));
  const byOrder: Record<string, string> = {};
  for (const p of parcels) {
    if (!p.trackingNumber || /cancel|unbooked/i.test(String(p.transactionStatus ?? ""))) continue;
    for (const n of new Set(String(p.orderRefNumber ?? "").match(/(?<!\d)\d{4,6}(?!\d)/g) ?? [])) byOrder[`#${n}`] = String(p.trackingNumber);
  }
  const pairs = Object.entries(byOrder).map(([order, tracking]) => ({ order, tracking }));
  const { data, error } = await db.rpc("queue_fill_tracking", { p_pairs: pairs });
  if (error) throw new Error(error.message);
  return data;
}

async function shopMetafield(token: string) {
  const { data: plan, error } = await db.rpc("queue_plan");
  if (error) throw new Error(error.message);
  const value = { hours_ahead: plan.hours_ahead, printers: plan.printers, hours_per_day: plan.hours_per_day, updated_at: new Date().toISOString() };
  const shop = (await gql(token, "{ shop { id } }")).shop.id;
  const d = await gql(token, `mutation($m: [MetafieldsSetInput!]!) { metafieldsSet(metafields: $m) { userErrors { field message } } }`,
    { m: [{ ownerId: shop, namespace: "tdpk", key: "queue", type: "json", value: JSON.stringify(value) }] });
  if (d.metafieldsSet.userErrors.length) throw new Error(JSON.stringify(d.metafieldsSet.userErrors));
  return value;
}

Deno.serve(async () => {
  const { data: go, error } = await db.rpc("eta_claim");
  if (error) return Response.json({ error: "database" }, { status: 500 });
  if (!go) return Response.json({ skipped: "ran less than 50 minutes ago" });
  const out: Record<string, unknown> = {};
  const step = async (name: string, f: () => Promise<unknown>) => {
    try { out[name] = await f(); } catch (e) { out[`${name}_error`] = String((e as Error).message ?? e).slice(0, 300); }
  };
  let token = "";
  await step("shopify_login", async () => { token = await shopifyToken(); return true; });
  if (token) await step("print_times", () => printTimes(token));
  if (env("POSTEX_TOKEN")) await step("tracking_filled", trackingNumbers);
  if (token) await step("queue_metafield", () => shopMetafield(token));
  await db.rpc("eta_finish", { p_result: out });
  return Response.json(out);
});
