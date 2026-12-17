// Queue update, called every 5 minutes by Supabase (queue_sliced_schema.sql).
// Runs when the queue changed (at most every 4 minutes) and at least hourly,
// however often it's called, so it can be public.
//   1. Sizes of new jobs whose order isn't saved yet, straight from Shopify.
//   2. tdpk.print_minutes / tdpk.grams of the open jobs' variants. The
//      database puts them on the jobs.
//   3. PostEx tracking numbers for jobs that have none yet.
//   4. Shop metafield tdpk.queue (queue_publish): hours ahead, hours per
//      printer and colours running low. No minutes or grams.
// Logins are Edge Function secrets: SHOPIFY_STORE, and SHOPIFY_TOKEN or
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

async function jobVariants(token: string) {
  const { data: jobs, error } = await db.rpc("queue_jobs_without_variant");
  if (error) throw new Error(error.message);
  const out: Record<string, string | null>[] = [];
  for (let i = 0; i < jobs.length; i += 100) {
    const part = jobs.slice(i, i + 100);
    const d = await gql(token, `query($ids: [ID!]!) { nodes(ids: $ids) { ... on LineItem { id variantTitle variant { id } product { id } } } }`,
      { ids: part.map((j: { item_id: string }) => `gid://shopify/LineItem/${j.item_id}`) });
    d.nodes.forEach((n: { variantTitle?: string; variant?: { id: string }; product?: { id: string } } | null, k: number) => {
      if (n?.variant?.id) out.push({ id: part[k].legacy_id, variant_id: n.variant.id.split("/").pop() ?? null,
        variant_title: n.variantTitle ?? null, product_id: n.product?.id.split("/").pop() ?? null });
    });
  }
  if (!out.length) return 0;
  const { data, error: e } = await db.rpc("queue_set_variants", { p: out });
  if (e) throw new Error(e.message);
  return data;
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
  const { data: value, error } = await db.rpc("queue_publish");
  if (error) throw new Error(error.message);
  const shop = (await gql(token, "{ shop { id } }")).shop.id;
  const d = await gql(token, `mutation($m: [MetafieldsSetInput!]!) { metafieldsSet(metafields: $m) { userErrors { field message } } }`,
    { m: [{ ownerId: shop, namespace: "tdpk", key: "queue", type: "json", value: JSON.stringify(value) }] });
  if (d.metafieldsSet.userErrors.length) throw new Error(JSON.stringify(d.metafieldsSet.userErrors));
  return value;
}

Deno.serve(async () => {
  const { data: go, error } = await db.rpc("eta_claim");
  if (error) return Response.json({ error: "database" }, { status: 500 });
  if (!go) return Response.json({ skipped: "nothing changed" });
  const out: Record<string, unknown> = {};
  const step = async (name: string, f: () => Promise<unknown>) => {
    try { out[name] = await f(); } catch (e) { out[`${name}_error`] = String((e as Error).message ?? e).slice(0, 300); }
  };
  let token = "";
  await step("shopify_login", async () => { token = await shopifyToken(); return true; });
  if (token) await step("job_variants", () => jobVariants(token));
  if (token) await step("print_times", () => printTimes(token));
  if (env("POSTEX_TOKEN")) await step("tracking_filled", trackingNumbers);
  if (token) await step("queue_metafield", () => shopMetafield(token));
  await db.rpc("eta_finish", { p_result: out });
  return Response.json(out);
});
