import os, json, asyncio, hashlib, csv, io
from contextlib import asynccontextmanager, AsyncExitStack
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Request, HTTPException, Depends, BackgroundTasks, UploadFile, File, Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

load_dotenv()

from core.auth import verify_session, create_session, delete_session
from core.shopify import ShopifyClient
from core.supabase_client import db, MediaError, MEDIA_MAX_BYTES, ASSET_MAX_BYTES, media_content_type
from core import media, media_jobs, media_edit
from core.media_edit import EditError
from core.operations import run_operation, REMOVE_COLOR_WARNING
from core.intelligence import generate_briefing
from core.postex import PostexClient, sync_real_fees
from core.pnl import build_pnl
from core.accounting import straight_line_depreciation, calc_cash_balance, reconcile_postex
from core.meta import MetaClient, MetaError
from core.mcp_server import build_mcp_server, MCPAuthMiddleware
from core.agent import run_agent_turn, AgentUnavailableError
from core.notify import notify_all, send_telegram, format_for_telegram, TELEGRAM_WEBHOOK_SECRET, TELEGRAM_CHAT_ID
from core.digest import generate_digest
from core.filament import deduct_filament_for_order, compute_filament_status, sync_fulfilled_orders, add_reserved
from core.returns import compute_product_return_breakdown
from core.orders_store import sync_orders
from core.print_data import sync_print_data
from core.print_log import sync_print_log
from core import bambu_cloud
from core.gemini_fallback import redact
from core import risk, costing, seo_queue, seo_overview

shopify = ShopifyClient(
    store=os.getenv("SHOPIFY_STORE", "1gdih3-zv.myshopify.com"),
    token=os.getenv("SHOPIFY_TOKEN", ""),
    client_id=os.getenv("SHOPIFY_CLIENT_ID", ""),
    client_secret=os.getenv("SHOPIFY_CLIENT_SECRET", "")
)
postex = PostexClient(token=os.getenv("POSTEX_TOKEN", ""))
meta = MetaClient()

# The MCP connector is built here (before the FastAPI app itself) because its
# ASGI app's own lifespan (mcp_server.session_manager.run()) has to be combined
# into the main app's lifespan below -- Starlette doesn't automatically run a
# mounted sub-app's lifespan, only the top-level app's.
# resolve_scope is passed as a lazy lookup (not the function object directly)
# because _resolve_scope itself is defined further down in this file, after
# this line runs -- the lambda only resolves the name when actually called,
# by which point the whole module has finished loading.
mcp_server = build_mcp_server(shopify, postex, db, meta, resolve_scope=lambda scope: _resolve_scope(scope))
mcp_asgi_app = mcp_server.streamable_http_app()

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(mcp_server.session_manager.run())
        try:
            await db.fail_stale_media_jobs()  # edits cut off by a restart/redeploy
        except Exception:
            pass
        yield

app = FastAPI(title="TD Shopify Manager v3", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

COST_CONFIG = costing.COST_CONFIG

# ── Health ────────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    return {"status": "ok", "version": "3.0", "ffmpeg": media_edit.ffmpeg_source()}

# ── Auth ──────────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    token = request.cookies.get("session")
    if token and await verify_session(request, return_bool=True):
        return RedirectResponse("/dashboard")
    return templates.TemplateResponse("login.html", {"request": request})

@app.post("/api/auth/login")
async def login(request: Request):
    data = await request.json()
    from core.auth import verify_pin, verify_totp, client_ip, login_locked_for, record_failed_login, clear_failed_logins
    ip = client_ip(request)
    wait = login_locked_for(ip)
    if wait:
        raise HTTPException(status_code=429, detail=f"Too many failed attempts -- try again in {wait // 60 + 1} min")
    if not verify_pin(data.get("pin", "")):
        record_failed_login(ip)
        raise HTTPException(status_code=401, detail="Invalid PIN")
    if not verify_totp(data.get("totp", "")):
        record_failed_login(ip)
        raise HTTPException(status_code=401, detail="Invalid 2FA code")
    clear_failed_logins(ip)
    token = await create_session()
    response = JSONResponse({"ok": True})
    response.set_cookie("session", token, httponly=True, secure=True, samesite="strict", max_age=60*60*8)
    return response

@app.post("/api/auth/logout")
async def logout(request: Request):
    token = request.cookies.get("session")
    if token:
        await delete_session(token)
    r = JSONResponse({"ok": True})
    r.delete_cookie("session")
    return r

@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    if os.getenv("PIN_HASH"):
        return RedirectResponse("/")
    return templates.TemplateResponse("setup.html", {"request": request})

@app.post("/api/setup")
async def setup(request: Request):
    if os.getenv("PIN_HASH"):
        raise HTTPException(status_code=403, detail="Already configured")
    data = await request.json()
    pin = data.get("pin", "")
    if not pin.isdigit() or not (4 <= len(pin) <= 6):
        raise HTTPException(status_code=400, detail="PIN must be 4 to 6 digits")
    from core.auth import hash_pin, generate_totp_secret
    return {"pin_hash": hash_pin(pin), "totp_secret": generate_totp_secret()}

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, session=Depends(verify_session)):
    return templates.TemplateResponse("dashboard.html", {"request": request})

# ── Products ──────────────────────────────────────────────────────────────────
@app.get("/api/products")
async def get_products(
    page: int = 1, per_page: int = 50,
    collection_id: str = None, tag: str = None,
    status: str = None, search: str = None,
    min_price: float = None, max_price: float = None,
    vendor: str = None, product_type: str = None,
    sort_by: str = "title", sort_dir: str = "asc",
    no_image: bool = False, zero_price: bool = False,
    zero_stock: bool = False, no_tags: bool = False,
    session=Depends(verify_session)
):
    products = await shopify.get_all_products(collection_id=collection_id, tag=tag, status=status)
    if search:
        s = search.lower()
        products = [p for p in products if s in p.get("title","").lower() or s in p.get("vendor","").lower()]
    if vendor:
        products = [p for p in products if p.get("vendor","").lower() == vendor.lower()]
    if product_type:
        products = [p for p in products if p.get("product_type","").lower() == product_type.lower()]
    if min_price is not None or max_price is not None:
        products = [p for p in products if _price_in_range(p, min_price, max_price)]
    if no_image:
        products = [p for p in products if not p.get("images")]
    if zero_price:
        products = [p for p in products if all(float(v.get("price",0))==0 for v in p.get("variants",[]))]
    if zero_stock:
        products = [p for p in products if sum(v.get("inventory_quantity",0) for v in p.get("variants",[]))<=0]
    if no_tags:
        products = [p for p in products if not p.get("tags","").strip()]

    reverse = sort_dir == "desc"
    if sort_by == "price":
        products.sort(key=lambda p: float(p["variants"][0]["price"]) if p.get("variants") else 0, reverse=reverse)
    elif sort_by == "stock":
        products.sort(key=lambda p: sum(v.get("inventory_quantity",0) for v in p.get("variants",[])), reverse=reverse)
    elif sort_by == "updated":
        products.sort(key=lambda p: p.get("updated_at",""), reverse=reverse)
    else:
        products.sort(key=lambda p: p.get("title","").lower(), reverse=reverse)

    cost_data = await _load_costing()
    for p in products:
        p["_price_health"] = _calc_price_health(p, cost_data)
        p["_completeness"] = _calc_completeness(p)

    total = len(products)
    start = (page-1)*per_page
    return {"products": products[start:start+per_page], "total": total, "page": page, "per_page": per_page, "pages": max(1,-(-total//per_page))}

@app.get("/api/products/{product_id}")
async def get_product(product_id: int, session=Depends(verify_session)):
    data = await shopify._get(f"/products/{product_id}.json")
    p = data.get("product", {})
    p["_price_health"] = _calc_price_health(p, await _load_costing())
    p["_completeness"] = _calc_completeness(p)
    return p

@app.put("/api/products/{product_id}")
async def update_product(product_id: int, request: Request, session=Depends(verify_session)):
    data = await request.json()
    return await shopify.update_product(product_id, data)

@app.put("/api/products/{product_id}/variants/{variant_id}")
async def update_variant(product_id: int, variant_id: int, request: Request, session=Depends(verify_session)):
    data = await request.json()
    return await shopify.update_variant(product_id, variant_id, data)

@app.get("/api/collections")
async def get_collections(session=Depends(verify_session)):
    return await shopify.get_collections()

@app.get("/api/tags")
async def get_tags(session=Depends(verify_session)):
    return await shopify.get_all_tags()

@app.get("/api/locations")
async def get_locations(session=Depends(verify_session)):
    return {"locations": await shopify.get_locations()}

@app.get("/api/vendors")
async def get_vendors(session=Depends(verify_session)):
    products = await shopify.get_all_products()
    vendors = sorted(set(p.get("vendor","") for p in products if p.get("vendor","")))
    return {"vendors": vendors}

# ── Store Stats ───────────────────────────────────────────────────────────────
@app.get("/api/store/stats")
async def store_stats(session=Depends(verify_session)):
    products = await shopify.get_all_products()
    orders = await shopify.get_all_orders(days=30)
    return _calc_store_stats(products, orders)

@app.get("/api/briefing")
async def morning_briefing(session=Depends(verify_session)):
    products = await shopify.get_all_products()
    orders_today = await shopify.get_all_orders(days=1)
    orders_30 = await shopify.get_all_orders(days=30)
    briefing = generate_briefing(products, orders_today, orders_30, COST_CONFIG)
    # Add Postex COD pending if token available
    if os.getenv("POSTEX_TOKEN"):
        try:
            px = await postex.get_dashboard_summary(days=30)
            briefing["postex"] = {
                "pending_cod": px.get("pending_cod", 0),
                "in_transit": px.get("in_transit", 0),
                "delivery_rate": px.get("delivery_rate", 0),
            }
        except:
            briefing["postex"] = None
    return briefing

# ── Orders ────────────────────────────────────────────────────────────────────
@app.get("/api/orders")
async def get_orders(
    days: int = 30, status: str = "any",
    from_date: str = None, to_date: str = None,
    city: str = None, min_amount: float = None,
    session=Depends(verify_session)
):
    if from_date and to_date:
        # Custom date range
        orders = await shopify.get_all_orders_range(from_date, to_date, status)
    else:
        orders = await shopify.get_all_orders(status=status, days=days)

    if city:
        orders = [o for o in orders if city.lower() in str(o.get("shipping_address",{}).get("city","")).lower()]
    if min_amount:
        orders = [o for o in orders if float(o.get("total_price","0")) >= min_amount]

    return {"orders": orders, "total": len(orders)}

@app.get("/api/orders/analytics")
async def orders_analytics(days: int = 30, from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    if from_date and to_date:
        orders = await shopify.get_all_orders_range(from_date, to_date)
    else:
        orders = await shopify.get_all_orders(days=days)
    return _calc_order_analytics(orders)

@app.get("/api/orders/{order_id}")
async def get_order(order_id: int, session=Depends(verify_session)):
    data = await shopify._get(f"/orders/{order_id}.json")
    return data.get("order", {})

@app.put("/api/orders/{order_id}/fulfill")
async def fulfill_order(order_id: int, request: Request, session=Depends(verify_session)):
    data = await request.json()
    tracking = data.get("tracking_number", "")
    # Get fulfillment order
    try:
        fo_data = await shopify._get(f"/orders/{order_id}/fulfillment_orders.json")
        fo_id = fo_data["fulfillment_orders"][0]["id"]
        payload = {
            "fulfillment": {
                "line_items_by_fulfillment_order": [{"fulfillment_order_id": fo_id}],
                "tracking_info": {"number": tracking} if tracking else {}
            }
        }
        result = await shopify._post("/fulfillments.json", payload)
        filament_result = await deduct_filament_for_order(db, shopify, order_id)
        return {"ok": True, "fulfillment": result, "filament": filament_result}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/abandoned")
async def abandoned_carts(session=Depends(verify_session)):
    checkouts = await shopify.get_abandoned_checkouts()
    total_value = sum(float(c.get("total_price","0")) for c in checkouts)
    return {"checkouts": checkouts[:50], "total": len(checkouts), "total_value": round(total_value, 2)}

# ── Customers ─────────────────────────────────────────────────────────────────
@app.get("/api/customers")
async def get_customers(page: int = 1, per_page: int = 50, search: str = None, session=Depends(verify_session)):
    customers = await shopify.get_all_customers()
    if search:
        s = search.lower()
        customers = [c for c in customers if s in f"{c.get('first_name','')} {c.get('last_name','')} {c.get('email','')}".lower()]
    customers.sort(key=lambda c: float(c.get("total_spent","0")), reverse=True)
    total = len(customers)
    start = (page-1)*per_page
    return {"customers": customers[start:start+per_page], "total": total, "pages": max(1,-(-total//per_page))}

# ── Postex ────────────────────────────────────────────────────────────────────
@app.get("/api/postex/summary")
async def postex_summary(days: int = 30, session=Depends(verify_session)):
    return await postex.get_dashboard_summary(days=days)

@app.get("/api/postex/orders")
async def postex_orders(
    from_date: str = None, to_date: str = None,
    status_id: str = None, page: int = 1,
    session=Depends(verify_session)
):
    if not from_date:
        from_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    if not to_date:
        to_date = datetime.now().strftime("%Y-%m-%d")
    return await postex.get_orders(status_id=status_id, from_date=from_date, to_date=to_date, page=page)

@app.get("/api/postex/track/{tracking_number}")
async def track_postex(tracking_number: str, session=Depends(verify_session)):
    return await postex.track_order(tracking_number)

@app.get("/api/postex/statuses")
async def postex_statuses(session=Depends(verify_session)):
    return await postex.get_order_statuses()

# ── Meta: ads, Facebook, Instagram ──────────────────────────────────────────────
# Every write here (pausing/resuming an ad, changing a budget, publishing a
# post, replying to a comment) requires `confirm: true` in the request body --
# without it, the route returns a preview of exactly what would happen and
# changes nothing. This is the same preview-then-confirm pattern the original
# local meta-mcp tool used, and it's deliberately always required for a
# live/human-driven request regardless of the automation_settings toggles
# below: those toggles govern what a *future autonomous* process (the Phase 3
# in-app agent, acting without a human typing confirm itself) is allowed to do
# unsupervised -- they don't relax the guardrail for a direct API call.
def _meta_preview(action, details):
    return {"ok": False, "preview": True, "action": action, "details": details,
            "note": "Nothing was changed. Resend with confirm=true to proceed."}

@app.get("/api/meta/check")
async def meta_check(session=Depends(verify_session)):
    try:
        return await meta.check_connection()
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/campaigns")
async def meta_campaigns(limit: int = 25, session=Depends(verify_session)):
    try:
        return await meta.list_campaigns(limit=limit)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/adsets")
async def meta_adsets(campaign_id: str = None, limit: int = 25, session=Depends(verify_session)):
    try:
        return await meta.list_adsets(campaign_id=campaign_id, limit=limit)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/insights")
async def meta_insights(date_preset: str = "last_7d", level: str = "campaign", object_id: str = None, session=Depends(verify_session)):
    try:
        return await meta.get_insights(date_preset=date_preset, level=level, object_id=object_id)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/meta/ads/status")
async def meta_ads_status(request: Request, session=Depends(verify_session)):
    data = await request.json()
    object_id, status, confirm = data.get("object_id"), data.get("status"), bool(data.get("confirm"))
    if status not in ("ACTIVE", "PAUSED"):
        raise HTTPException(status_code=400, detail="status must be ACTIVE or PAUSED")
    if not confirm:
        return _meta_preview("Change delivery status", {"object_id": object_id, "status": status})
    try:
        result = await meta.set_status(object_id, status)
        await db.add_notification("meta", f"Ad {object_id} set to {status}")
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/meta/ads/budget")
async def meta_ads_budget(request: Request, session=Depends(verify_session)):
    data = await request.json()
    adset_id, amount_minor, confirm = data.get("adset_id"), data.get("amount_minor"), bool(data.get("confirm"))
    try:
        amount_minor = int(amount_minor)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="amount_minor must be an integer (smallest currency unit)")
    settings = await db.get_automation_settings()
    ceiling = (settings.get("ads_budget_change", {}).get("config") or {}).get("ceiling_minor")
    if ceiling and amount_minor > int(ceiling):
        raise HTTPException(status_code=400, detail=f"Requested budget ({amount_minor}) exceeds your configured ceiling ({ceiling})")
    if not confirm:
        return _meta_preview("Change daily budget", {"adset_id": adset_id, "new_daily_budget_major_units": amount_minor / 100})
    try:
        result = await meta.set_daily_budget(adset_id, amount_minor)
        await db.add_notification("meta", f"Ad set {adset_id} budget changed to {amount_minor/100}")
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/posts")
async def meta_posts(limit: int = 10, session=Depends(verify_session)):
    try:
        return await meta.list_page_posts(limit=limit)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/meta/post")
async def meta_post(request: Request, session=Depends(verify_session)):
    data = await request.json()
    message, image_url, link = data.get("message", ""), data.get("image_url"), data.get("link")
    schedule_at, confirm = data.get("schedule_at"), bool(data.get("confirm"))
    if not confirm:
        return _meta_preview(
            "Schedule Facebook post" if schedule_at else "Publish Facebook post NOW",
            {"message": message, "image_url": image_url, "link": link,
             "schedule_at": datetime.fromtimestamp(schedule_at).isoformat() if schedule_at else "now"},
        )
    try:
        result = await meta.post_to_page(message, image_url=image_url, link=link, schedule_at=schedule_at)
        await db.add_notification("meta", "Facebook post published" if not schedule_at else "Facebook post scheduled")
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/ig/media")
async def meta_ig_media(limit: int = 12, session=Depends(verify_session)):
    try:
        return await meta.list_ig_media(limit=limit)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/ig/media/{media_id}/insights")
async def meta_ig_media_insights(media_id: str, session=Depends(verify_session)):
    try:
        return await meta.ig_insights(media_id)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/meta/ig/media/{media_id}/comments")
async def meta_ig_comments(media_id: str, limit: int = 25, session=Depends(verify_session)):
    try:
        return await meta.list_comments(media_id, limit=limit)
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/meta/ig/media/{media_id}/comments/reply")
async def meta_ig_reply(media_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    comment_id, message, confirm = data.get("comment_id"), data.get("message", ""), bool(data.get("confirm"))
    if not confirm:
        return _meta_preview("Reply to Instagram comment", {"comment_id": comment_id, "message": message})
    try:
        result = await meta.reply_to_comment(comment_id, message)
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/meta/ig/publish/image")
async def meta_ig_publish_image(request: Request, session=Depends(verify_session)):
    data = await request.json()
    image_url, caption, confirm = data.get("image_url"), data.get("caption", ""), bool(data.get("confirm"))
    if not confirm:
        return _meta_preview("Publish Instagram image NOW", {"image_url": image_url, "caption": caption})
    try:
        result = await meta.publish_ig_image(image_url, caption)
        await db.add_notification("meta", "Instagram image published")
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/meta/ig/publish/reel")
async def meta_ig_publish_reel(request: Request, session=Depends(verify_session)):
    data = await request.json()
    video_url, caption, confirm = data.get("video_url"), data.get("caption", ""), bool(data.get("confirm"))
    if not confirm:
        return _meta_preview("Publish Instagram Reel NOW", {"video_url": video_url, "caption": caption})
    try:
        result = await meta.publish_ig_reel(video_url, caption)
        await db.add_notification("meta", "Instagram Reel published")
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

# ── Social media files (Supabase Storage bucket `social-media`) ──────────────
# Instagram/Facebook fetch media by public URL, so edited photos and videos are
# uploaded here first. Publishing uses the same preview-then-confirm gate as
# every other Meta write above; the social_publish toggle never skips it.
@app.post("/api/media/upload")
async def media_upload(file: UploadFile = File(...), session=Depends(verify_session)):
    data = await file.read(MEDIA_MAX_BYTES + 1)
    try:
        return await db.upload_media(data, file.filename or "media", media_content_type(file.content_type, file.filename or ""))
    except MediaError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Upload to storage failed: {redact(e)}")

@app.get("/api/media")
async def media_list(session=Depends(verify_session)):
    try:
        items = await db.list_media()
        jobs = await db.list_media_jobs(limit=100)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not list media: {redact(e)}")
    edited_from = {r: j["source_paths"] for j in jobs if j.get("status") == "done" for r in (j.get("result_paths") or [])}
    for m in items:
        m["edited_from"] = edited_from.get(m["path"])
    return {"media": items}

# ── Editing (Phase 4 add-on): jobs run in the background, results are NEW files ──
async def _start_media_job(kind, preset, paths, options):
    try:
        return await media_jobs.start(db, kind, preset, paths, options or {})
    except (EditError, MediaError) as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/media/carousel")
async def media_carousel(request: Request, session=Depends(verify_session)):
    data = await request.json()
    return await _start_media_job("carousel", data.get("preset") or "carousel", data.get("paths") or [], data.get("options"))

@app.get("/api/media/jobs")
async def media_jobs_list(session=Depends(verify_session)):
    return {"jobs": await db.list_media_jobs(limit=20)}

@app.get("/api/media/jobs/{job_id}")
async def media_job_status(job_id: str, session=Depends(verify_session)):
    job = await db.get_media_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="No such job")
    job["results"] = [m for m in [await db.get_media(p) for p in job.get("result_paths") or []] if m]
    return job

@app.get("/api/media/assets")
async def media_assets_list(session=Depends(verify_session)):
    return {"assets": await db.list_media_assets()}

@app.post("/api/media/assets")
async def media_assets_upload(kind: str = Form(...), file: UploadFile = File(...), session=Depends(verify_session)):
    data = await file.read(ASSET_MAX_BYTES + 1)
    try:
        return await db.upload_media_asset(kind, data, file.filename or "")
    except MediaError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.delete("/api/media/assets/{path:path}")
async def media_assets_delete(path: str, session=Depends(verify_session)):
    await db.delete_media_asset(path)
    return {"ok": True}

@app.post("/api/media/{path}/edit")
async def media_edit_route(path: str, request: Request, session=Depends(verify_session)):
    """Body: {preset, options}. Videos may add options.join = [more clip paths]
    to join clips in order. Returns the job; poll /api/media/jobs/{id}."""
    data = await request.json()
    options = dict(data.get("options") or {})
    item = await db.get_media(path)
    if not item:
        raise HTTPException(status_code=404, detail=f"No uploaded file called '{path}'")
    paths = [path] + list(options.pop("join", None) or [])
    return await _start_media_job(item["kind"], data.get("preset") or ("reel" if item["kind"] == "video" else "feed"), paths, options)

@app.delete("/api/media/{path:path}")
async def media_delete(path: str, session=Depends(verify_session)):
    await db.delete_media(path)
    return {"ok": True}

@app.post("/api/media/publish")
async def media_publish(request: Request, session=Depends(verify_session)):
    """One file (path) or a carousel (paths: 2-10 photos)."""
    data = await request.json()
    target = data.get("target")
    caption, delete_after, confirm = data.get("caption", ""), bool(data.get("delete_after")), bool(data.get("confirm"))
    if target not in media.TARGETS:
        raise HTTPException(status_code=400, detail="target must be instagram or facebook")
    paths = data.get("paths") or ([data["path"]] if data.get("path") else [])
    if not paths:
        raise HTTPException(status_code=400, detail="path is required")
    try:
        items = [await media.resolve(db, media_id=p) for p in paths]
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    item = items if len(items) > 1 else items[0]
    if len(items) > 1 and (any(i["kind"] != "image" for i in items) or len(items) > 10):
        raise HTTPException(status_code=400, detail="A carousel is 2 to 10 photos.")
    if not confirm:
        try:
            account = (await meta.account_labels()).get("instagram" if target == "instagram" else "facebook_page")
        except MetaError:
            account = None
        settings = await db.get_automation_settings()
        return _meta_preview(media.action_label(item, target), {
            "media_url": items[0]["public_url"] if len(items) == 1 else [i["public_url"] for i in items],
            "kind": items[0]["kind"] if len(items) == 1 else "carousel", "caption": caption,
            "account": (("@" + account) if target == "instagram" and account else account) or "(could not read account name)",
            "delete_after_posting": delete_after,
            "auto_social_publishing": "on" if settings.get("social_publish", {}).get("enabled") else "off",
        })
    try:
        result = await media.publish(meta, item, target, caption)
    except (MetaError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    deleted = False
    if delete_after:
        try:
            for i in items:
                await db.delete_media(i["path"])
            deleted = True
        except Exception:
            pass  # posted fine; the 7-day cleanup will get the files
    await db.add_notification("meta", f"{media.action_label(item, target).replace(' NOW', '')}: done")
    return {"ok": True, "result": result, "deleted": deleted}

# ── New ad campaigns (Phase 2) ───────────────────────────────────────────────
@app.post("/api/meta/campaigns/create")
async def meta_create_campaign(request: Request, session=Depends(verify_session)):
    """Build a brand-new Campaign -> Ad Set -> Creative -> Ad chain. This NEVER
    skips the confirm gate -- there is deliberately no automation toggle for
    new-ad creation, unlike the Phase 1 actions below."""
    data = await request.json()
    confirm = bool(data.get("confirm"))
    name = (data.get("name") or "").strip()
    objective = data.get("objective")
    daily_budget = data.get("daily_budget")
    countries = data.get("countries") or ["PK"]
    message = data.get("message") or ""
    link = (data.get("link") or "").strip()
    image_url = data.get("image_url") or None
    cta = data.get("cta") or "SHOP_NOW"
    age_min = int(data.get("age_min") or 18)
    age_max = int(data.get("age_max") or 65)
    genders = data.get("genders") or None
    launch_active = bool(data.get("launch_active"))

    if not name or not objective or not daily_budget or not message or not link:
        raise HTTPException(status_code=400, detail="name, objective, daily_budget, message and link are all required")
    try:
        daily_budget_minor = int(round(float(daily_budget) * 100))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="daily_budget must be a number (PKR)")
    if daily_budget_minor <= 0:
        raise HTTPException(status_code=400, detail="daily_budget must be greater than 0")

    if not confirm:
        return _meta_preview("Create new ad campaign", {
            "campaign_name": name, "objective": objective,
            "daily_budget_pkr": daily_budget, "countries": countries,
            "age_range": f"{age_min}-{age_max}", "genders": genders or "all",
            "ad_message": message, "link": link,
            "image_url": image_url or "(none -- text/link ad using the page's own preview)",
            "call_to_action": cta,
            "launch_status": "ACTIVE immediately -- will start spending as soon as you confirm" if launch_active
                              else "Created PAUSED -- you turn it on from the Ads tab when you're ready",
        })
    try:
        result = await meta.create_full_campaign(
            name, objective, daily_budget_minor, countries, message, link,
            image_url=image_url, cta=cta, age_min=age_min, age_max=age_max,
            genders=genders, launch_active=launch_active,
        )
        await db.add_notification("meta", f"New campaign created: {name} ({result['status']})")
        return {"ok": True, "result": result}
    except MetaError as e:
        raise HTTPException(status_code=400, detail=str(e))

# ── Automation autonomy toggles ──────────────────────────────────────────────
@app.get("/api/settings/automation")
async def get_automation_settings(session=Depends(verify_session)):
    return await db.get_automation_settings()

@app.put("/api/settings/automation/{key}")
async def update_automation_setting(key: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    try:
        return await db.set_automation_setting(key, enabled=data.get("enabled"), config=data.get("config"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

# ── In-app Claude agent (Phase 3) ────────────────────────────────────────────
# Reuses the exact same tool implementations as the MCP connector (see
# core/agent.py's module docstring) -- one set of functions, three ways in
# (dashboard buttons, MCP connector, this chat).
@app.get("/api/agent/conversations")
async def agent_list_conversations(session=Depends(verify_session)):
    return {"conversations": await db.list_agent_conversations()}

@app.post("/api/agent/conversations")
async def agent_new_conversation(request: Request, session=Depends(verify_session)):
    data = await request.json() if await request.body() else {}
    return await db.create_agent_conversation(title=data.get("title"))

@app.put("/api/agent/conversations/{conversation_id}")
async def agent_rename_conversation(conversation_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    title = (data.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")
    await db.rename_agent_conversation(conversation_id, title)
    return {"ok": True}

@app.delete("/api/agent/conversations/{conversation_id}")
async def agent_delete_conversation(conversation_id: str, session=Depends(verify_session)):
    await db.delete_agent_conversation(conversation_id)
    return {"ok": True}

@app.get("/api/agent/conversations/{conversation_id}/messages")
async def agent_get_messages(conversation_id: str, session=Depends(verify_session)):
    return {"messages": await db.list_agent_messages(conversation_id)}

@app.post("/api/agent/conversations/{conversation_id}/messages")
async def agent_send_message(conversation_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Message text is required")
    try:
        return await run_agent_turn(mcp_server, db, conversation_id, text)
    except AgentUnavailableError as e:
        # Anthropic itself is unreachable (out of credit, overloaded, etc.)
        # and no rule-based bypass could handle this message -- surface it
        # as a normal assistant reply (not a 500) so it renders in the chat
        # like any other message instead of an error toast. Nothing was
        # lost: the user's message is already saved, see core/agent.py.
        return {
            "text": str(e), "tokens_in": 0, "tokens_out": 0,
            "cache_write_tokens": 0, "cache_read_tokens": 0,
            "est_cost_usd": 0, "tool_calls": [], "unavailable": True,
        }
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=redact(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact(f"Agent error: {e}"))

# ── SEO approval queue ───────────────────────────────────────────────────────
# Draft suggestions come from the GitHub Actions SEO report. Nothing here
# touches Shopify except /approve with confirm=true, which writes one SEO
# title/description to one product or collection (see core/seo_queue.py).
@app.get("/api/seo/suggestions")
async def seo_suggestions(status: str = "draft", session=Depends(verify_session)):
    targets = seo_queue.load_targets()
    rows = await db.list_seo_suggestions(status=None if status == "all" else status)
    for r in rows:
        res = seo_queue.resource_for(r["page_key"], targets)
        r["_page_name"] = res["name"] if res else r["page_key"]
        r["_page_url"] = res["url"] if res else None
        r["_can_apply"] = seo_queue.can_apply(r, res)
    return {"suggestions": rows, "last_run": await db.latest_seo_run()}

@app.get("/api/seo/overview")
async def seo_overview_route(days: str = "30", session=Depends(verify_session)):
    """SEO Rankings tab. Read-only: only selects from the seo_* tables."""
    if days not in seo_overview.PERIODS:
        raise HTTPException(status_code=400, detail="days must be 7, 30, 90 or all")
    try:
        raw = {
            "query_rows": await db.seo_history("seo_query_metrics", "query,page_url,window_end,tracked,clicks,impressions,ctr,position", "window_end"),
            "page_rows": await db.seo_history("seo_page_metrics", "page_key,window_end,clicks,impressions,ctr,position", "window_end"),
            "psi_rows": await db.seo_history("seo_pagespeed", "page_key,captured_at,strategy,performance,lcp_ms", "captured_at"),
            "index_rows": await db.seo_history("seo_index_status", "page_key,captured_at,verdict,coverage_state", "captured_at"),
            "ranking_rows": await db.seo_history("seo_rankings", "captured_at,query,device,position,ranking_url", "captured_at"),
        }
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not read SEO data: {redact(e)}")
    return seo_overview.build_overview(seo_queue.load_targets(), await db.latest_seo_run(), days=days, **raw)

async def _seo_open(suggestion_id):
    s = await db.get_seo_suggestion(suggestion_id)
    if not s:
        raise HTTPException(status_code=404, detail="Suggestion not found")
    return s, seo_queue.resource_for(s["page_key"])

@app.post("/api/seo/suggestions/{suggestion_id}/draft")
async def seo_draft(suggestion_id: str, session=Depends(verify_session)):
    s, res = await _seo_open(suggestion_id)
    if not seo_queue.can_apply(s, res):
        raise HTTPException(status_code=400, detail="This suggestion needs a manual fix, not new copy")
    try:
        current = await seo_queue.current_seo(shopify, res)
        copy = await seo_queue.draft_copy(s, res, current)
    except Exception as e:
        raise HTTPException(status_code=400, detail=redact(e))
    await db.update_seo_suggestion(suggestion_id, {"proposed_title": copy["title"], "proposed_description": copy["description"]})
    return {"current": current, "proposed": copy}

@app.post("/api/seo/suggestions/{suggestion_id}/approve")
async def seo_approve(suggestion_id: str, request: Request, session=Depends(verify_session)):
    """Without confirm: preview (current vs new). With confirm: apply to
    Shopify (copy suggestions) or just mark done (manual ones)."""
    data = await request.json()
    s, res = await _seo_open(suggestion_id)
    if s["status"] != "draft":
        raise HTTPException(status_code=400, detail=f"Already {s['status']}")
    if not seo_queue.can_apply(s, res):
        await db.update_seo_suggestion(suggestion_id, {"status": "done", "decided_at": seo_queue.now_iso()})
        return {"ok": True, "applied": False}
    title = (data.get("title") or s.get("proposed_title") or "").strip()
    description = (data.get("description") or s.get("proposed_description") or "").strip()
    if not title or not description:
        raise HTTPException(status_code=400, detail="Draft the copy first (or type a title and description)")
    if len(title) > seo_queue.TITLE_MAX or len(description) > seo_queue.DESCRIPTION_MAX:
        raise HTTPException(status_code=400, detail=f"Keep the title to {seo_queue.TITLE_MAX} and the description to {seo_queue.DESCRIPTION_MAX} characters")
    try:
        current = await seo_queue.current_seo(shopify, res)
        if not data.get("confirm"):
            return {"preview": True, "page": res["url"], "current": current, "new": {"title": title, "description": description},
                    "note": "Nothing was changed. Confirm to update this page on the live store."}
        await seo_queue.apply_copy(shopify, res, current["id"], title, description)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=redact(e))
    now = seo_queue.now_iso()
    await db.update_seo_suggestion(suggestion_id, {
        "status": "done", "proposed_title": title, "proposed_description": description,
        "previous_title": current["title"], "previous_description": current["description"],
        "decided_at": now, "applied_at": now})
    await db.add_notification("seo", f"SEO updated: {res['name']}", f"{title} | {description}")
    return {"ok": True, "applied": True, "previous": current}

@app.post("/api/seo/suggestions/{suggestion_id}/reject")
async def seo_reject(suggestion_id: str, session=Depends(verify_session)):
    await _seo_open(suggestion_id)
    await db.update_seo_suggestion(suggestion_id, {"status": "rejected", "decided_at": seo_queue.now_iso()})
    return {"ok": True}

# ── Operations ────────────────────────────────────────────────────────────────
@app.post("/api/operations/preview")
async def preview_operation(request: Request, session=Depends(verify_session)):
    data = await request.json()
    products = await _resolve_scope(data.get("scope", {}))
    warnings = []
    if data.get("scope", {}).get("type") == "all":
        warnings.append("This will affect ALL products")
    if data.get("operation") == "remove_color":
        warnings.append(REMOVE_COLOR_WARNING)
    return {
        "product_count": len(products),
        "sample": [{"id": p["id"], "title": p["title"]} for p in products[:5]],
        "warning": " ".join(warnings) or None
    }

@app.post("/api/operations/run")
async def execute_operation(request: Request, session=Depends(verify_session)):
    data = await request.json()
    operation = data.get("operation")
    params = data.get("params", {})
    scope = data.get("scope", {})
    if not operation:
        raise HTTPException(status_code=400, detail="No operation specified")
    products = await _resolve_scope(scope)
    if not products:
        return JSONResponse({"ok": False, "message": "No products matched"})
    log_id = await db.create_operation_log(operation, scope, params, len(products))
    await db.save_snapshot(log_id, products)
    result = await run_operation(operation, products, params, shopify)
    await db.complete_operation_log(log_id, result)
    return {"ok": True, "log_id": str(log_id), "result": result}

# ── Automation ────────────────────────────────────────────────────────────────
@app.get("/api/automation/rules")
async def get_rules(session=Depends(verify_session)):
    return await db.get_automation_rules()

@app.post("/api/automation/rules")
async def create_rule(request: Request, session=Depends(verify_session)):
    data = await request.json()
    rule_id = await db.create_automation_rule(data)
    return {"ok": True, "id": rule_id}

@app.delete("/api/automation/rules/{rule_id}")
async def delete_rule(rule_id: str, session=Depends(verify_session)):
    await db.delete_automation_rule(rule_id)
    return {"ok": True}

@app.post("/api/automation/rules/{rule_id}/run")
async def run_rule(rule_id: str, session=Depends(verify_session)):
    rules = await db.get_automation_rules()
    rule = next((r for r in rules.get("rules",[]) if r["id"] == rule_id), None)
    if not rule:
        raise HTTPException(status_code=404)
    products = await shopify.get_all_products()
    matched = _apply_rule_filter(products, rule)
    if not matched:
        return {"ok": True, "message": "No products matched rule conditions", "count": 0}
    result = await run_operation(rule["action"], matched, rule.get("action_params",{}), shopify)
    return {"ok": True, "count": len(matched), "result": result}

# ── History ───────────────────────────────────────────────────────────────────
@app.get("/api/history")
async def get_history(page: int = 1, session=Depends(verify_session)):
    return await db.get_operation_logs(page=page)

@app.post("/api/history/{log_id}/rollback")
async def rollback(log_id: str, session=Depends(verify_session)):
    snapshot = await db.get_snapshot(log_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Snapshot not found or expired (30 day limit)")
    products = snapshot["snapshot_data"]
    log = await db.get_operation_log(log_id) or {}
    operation = log.get("operation_name", "")
    restored = errors = 0
    totals = {"recreated": 0, "removed": 0, "stock_restored": 0}
    for product in products:
        try:
            r = await shopify.restore_product(product, operation=operation)
            for k in totals:
                totals[k] += r.get(k, 0)
            errors += r.get("errors", 0)
            restored += 1
        except Exception:
            errors += 1
    await db.create_operation_log(f"ROLLBACK of {log_id}", {"type":"rollback"}, totals, restored)
    return {"ok": True, "restored": restored, "errors": errors, **totals}

# ── Notifications ─────────────────────────────────────────────────────────────
@app.get("/api/notifications")
async def get_notifications(session=Depends(verify_session)):
    return await db.get_notifications()

@app.post("/api/notifications/read-all")
async def mark_all_read(session=Depends(verify_session)):
    await db.mark_notifications_read()
    return {"ok": True}

# ── Saved views ───────────────────────────────────────────────────────────────
@app.get("/api/saved-views")
async def get_saved_views(session=Depends(verify_session)):
    return await db.get_saved_views()

@app.post("/api/saved-views")
async def create_saved_view(request: Request, session=Depends(verify_session)):
    data = await request.json()
    view_id = await db.create_saved_view(data)
    return {"ok": True, "id": view_id}

@app.delete("/api/saved-views/{view_id}")
async def delete_saved_view(view_id: str, session=Depends(verify_session)):
    await db.delete_saved_view(view_id)
    return {"ok": True}

# ── Cost settings ─────────────────────────────────────────────────────────────
@app.get("/api/settings/costs")
async def get_cost_settings(session=Depends(verify_session)):
    return await db.get_cost_settings()

@app.post("/api/settings/costs")
async def update_cost_settings(request: Request, session=Depends(verify_session)):
    data = await request.json()
    await db.update_cost_settings(data)
    return {"ok": True}

# ── Accounting: Vendors ──────────────────────────────────────────────────────
@app.get("/api/accounting/vendors")
async def list_vendors(session=Depends(verify_session)):
    return {"vendors": await db.list_vendors()}

@app.post("/api/accounting/vendors")
async def create_vendor(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_vendor({
        "name": data.get("name", "Unnamed vendor"),
        "type": data.get("type", "other"),
        "contact": data.get("contact", ""),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "vendor": row}

@app.put("/api/accounting/vendors/{vendor_id}")
async def update_vendor(vendor_id: str, request: Request, session=Depends(verify_session)):
    await db.update_vendor(vendor_id, await request.json())
    return {"ok": True}

@app.delete("/api/accounting/vendors/{vendor_id}")
async def delete_vendor(vendor_id: str, session=Depends(verify_session)):
    await db.delete_vendor(vendor_id)
    return {"ok": True}

# ── Accounting: Vendor purchases ─────────────────────────────────────────────
@app.get("/api/accounting/purchases")
async def list_purchases(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"purchases": await db.list_vendor_purchases(from_date, to_date)}

@app.post("/api/accounting/purchases")
async def create_purchase(request: Request, session=Depends(verify_session)):
    data = await request.json()
    qty = float(data.get("quantity") or 0)
    unit_cost = float(data.get("unit_cost") or 0)
    total_cost = float(data.get("total_cost") or (qty * unit_cost) or 0)
    paid = float(data.get("amount_paid") or (total_cost if data.get("payment_status", "paid") == "paid" else 0))
    row = await db.create_vendor_purchase({
        "vendor_id": data.get("vendor_id"),
        "category": data.get("category", "other"),
        "description": data.get("description", ""),
        "quantity": qty or None,
        "unit": data.get("unit", ""),
        "unit_cost": unit_cost or None,
        "total_cost": total_cost,
        "purchase_date": data.get("purchase_date") or datetime.utcnow().date().isoformat(),
        "payment_status": data.get("payment_status", "paid"),
        "amount_paid": paid,
        "amount_due": round(total_cost - paid, 2),
        "receipt_note": data.get("receipt_note", ""),
    })
    return {"ok": True, "purchase": row}

@app.delete("/api/accounting/purchases/{purchase_id}")
async def delete_purchase(purchase_id: str, session=Depends(verify_session)):
    await db.delete_vendor_purchase(purchase_id)
    return {"ok": True}

# ── Accounting: Printers ─────────────────────────────────────────────────────
@app.get("/api/accounting/printers")
async def list_printers(session=Depends(verify_session)):
    printers = await db.list_printers()
    for p in printers:
        p["_depreciation"] = straight_line_depreciation(p)
    return {"printers": printers}

@app.post("/api/accounting/printers")
async def create_printer(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_printer({
        "name": data.get("name", "Unnamed printer"),
        "model": data.get("model", ""),
        "vendor_id": data.get("vendor_id"),
        "purchase_cost": float(data.get("purchase_cost") or 0),
        "purchase_date": data.get("purchase_date"),
        "useful_life_years": float(data.get("useful_life_years") or 3),
        "salvage_value": float(data.get("salvage_value") or 0),
        "status": data.get("status", "active"),
    })
    return {"ok": True, "printer": row}

@app.put("/api/accounting/printers/{printer_id}")
async def update_printer(printer_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    if "purchase_date" in data:
        data.setdefault("purchase_date_estimated", False)  # you typed the real one
    await db.update_printer(printer_id, data)
    return {"ok": True}

@app.delete("/api/accounting/printers/{printer_id}")
async def delete_printer(printer_id: str, session=Depends(verify_session)):
    await db.delete_printer(printer_id)
    return {"ok": True}

@app.post("/api/accounting/printers/{printer_id}/usage")
async def add_printer_usage(printer_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    total = await db.log_printer_usage(
        printer_id, float(data.get("hours") or 0),
        data.get("log_date"), data.get("notes", "")
    )
    return {"ok": True, "total_hours": total}

@app.get("/api/accounting/printers/{printer_id}/usage")
async def get_printer_usage(printer_id: str, session=Depends(verify_session)):
    return {"logs": await db.list_printer_usage(printer_id)}

@app.get("/api/accounting/maintenance")
async def list_maintenance(printer_id: str = None, from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"logs": await db.list_printer_maintenance(printer_id, from_date, to_date)}

@app.post("/api/accounting/maintenance")
async def add_maintenance(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.log_printer_maintenance({
        "printer_id": data.get("printer_id"),
        "log_date": data.get("log_date") or datetime.utcnow().date().isoformat(),
        "type": data.get("type", "routine"),
        "description": data.get("description", ""),
        "cost": float(data.get("cost") or 0),
    })
    return {"ok": True, "log": row}

@app.delete("/api/accounting/maintenance/{log_id}")
async def delete_maintenance(log_id: str, session=Depends(verify_session)):
    await db.delete_printer_maintenance(log_id)
    return {"ok": True}

# ── Accounting: Custom orders ────────────────────────────────────────────────
@app.get("/api/accounting/custom-orders")
async def list_custom_orders(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"orders": await db.list_custom_orders(from_date, to_date)}

@app.post("/api/accounting/custom-orders")
async def create_custom_order(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_custom_order({
        "customer_name": data.get("customer_name", "Unnamed customer"),
        "contact": data.get("contact", ""),
        "description": data.get("description", ""),
        "sale_price": float(data.get("sale_price") or 0),
        "tax_amount": float(data.get("tax_amount") or 0),
        "cost_estimate": float(data.get("cost_estimate") or 0),
        "payment_status": data.get("payment_status", "unpaid"),
        "amount_paid": float(data.get("amount_paid") or 0),
        "production_type": data.get("production_type", "in_house"),
        "status": data.get("status", "quoted"),
        "order_date": data.get("order_date") or datetime.utcnow().date().isoformat(),
        "delivery_date": data.get("delivery_date"),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "order": row}

@app.put("/api/accounting/custom-orders/{order_id}")
async def update_custom_order(order_id: str, request: Request, session=Depends(verify_session)):
    await db.update_custom_order(order_id, await request.json())
    return {"ok": True}

@app.delete("/api/accounting/custom-orders/{order_id}")
async def delete_custom_order(order_id: str, session=Depends(verify_session)):
    await db.delete_custom_order(order_id)
    return {"ok": True}

# ── Accounting: Outsourced production ────────────────────────────────────────
@app.get("/api/accounting/outsourced")
async def list_outsourced(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"jobs": await db.list_outsourced_jobs(from_date, to_date)}

@app.post("/api/accounting/outsourced")
async def create_outsourced(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_outsourced_job({
        "vendor_id": data.get("vendor_id"),
        "order_ref": data.get("order_ref", ""),
        "description": data.get("description", ""),
        "quantity": int(data.get("quantity") or 1),
        "cost_charged": float(data.get("cost_charged") or 0),
        "date_sent": data.get("date_sent") or datetime.utcnow().date().isoformat(),
        "expected_return_date": data.get("expected_return_date"),
        "actual_return_date": data.get("actual_return_date"),
        "status": data.get("status", "sent"),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "job": row}

@app.put("/api/accounting/outsourced/{job_id}")
async def update_outsourced(job_id: str, request: Request, session=Depends(verify_session)):
    await db.update_outsourced_job(job_id, await request.json())
    return {"ok": True}

@app.delete("/api/accounting/outsourced/{job_id}")
async def delete_outsourced(job_id: str, session=Depends(verify_session)):
    await db.delete_outsourced_job(job_id)
    return {"ok": True}

# ── Accounting: Expenses ─────────────────────────────────────────────────────
@app.get("/api/accounting/expenses")
async def list_expenses_route(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"expenses": await db.list_expenses(from_date, to_date)}

@app.post("/api/accounting/expenses")
async def create_expense(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_expense({
        "category": data.get("category", "other"),
        "description": data.get("description", ""),
        "amount": float(data.get("amount") or 0),
        "expense_date": data.get("expense_date") or datetime.utcnow().date().isoformat(),
        "recurring": bool(data.get("recurring", False)),
        "recurrence_period": data.get("recurrence_period"),
        "vendor_id": data.get("vendor_id"),
    })
    return {"ok": True, "expense": row}

@app.delete("/api/accounting/expenses/{expense_id}")
async def delete_expense(expense_id: str, session=Depends(verify_session)):
    await db.delete_expense(expense_id)
    return {"ok": True}

# ── Accounting: Employees & payments ─────────────────────────────────────────
@app.get("/api/accounting/employees")
async def list_employees_route(session=Depends(verify_session)):
    return {"employees": await db.list_employees()}

@app.post("/api/accounting/employees")
async def create_employee(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_employee({
        "name": data.get("name", "Unnamed"),
        "role": data.get("role", ""),
        "payment_type": data.get("payment_type", "fixed_salary"),
        "rate": float(data.get("rate") or 0),
        "contact": data.get("contact", ""),
        "active": bool(data.get("active", True)),
        "start_date": data.get("start_date"),
    })
    return {"ok": True, "employee": row}

@app.put("/api/accounting/employees/{employee_id}")
async def update_employee(employee_id: str, request: Request, session=Depends(verify_session)):
    await db.update_employee(employee_id, await request.json())
    return {"ok": True}

@app.delete("/api/accounting/employees/{employee_id}")
async def delete_employee(employee_id: str, session=Depends(verify_session)):
    await db.delete_employee(employee_id)
    return {"ok": True}

@app.get("/api/accounting/employees/payments")
async def list_employee_payments_route(employee_id: str = None, from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"payments": await db.list_employee_payments(employee_id, from_date, to_date)}

@app.post("/api/accounting/employees/payments")
async def create_employee_payment(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_employee_payment({
        "employee_id": data.get("employee_id"),
        "amount": float(data.get("amount") or 0),
        "payment_date": data.get("payment_date") or datetime.utcnow().date().isoformat(),
        "period_covered": data.get("period_covered", ""),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "payment": row}

@app.delete("/api/accounting/employees/payments/{payment_id}")
async def delete_employee_payment(payment_id: str, session=Depends(verify_session)):
    await db.delete_employee_payment(payment_id)
    return {"ok": True}

# ── Accounting: Cash accounts ────────────────────────────────────────────────
@app.get("/api/accounting/cash-accounts")
async def list_cash_accounts_route(session=Depends(verify_session)):
    accounts = await db.list_cash_accounts()
    for a in accounts:
        txns = await db.list_cash_transactions(a["id"])
        a["_balance"] = calc_cash_balance(a, txns)
    return {"accounts": accounts}

@app.post("/api/accounting/cash-accounts")
async def create_cash_account(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_cash_account({
        "name": data.get("name", "Unnamed account"),
        "account_type": data.get("account_type", "bank"),
        "opening_balance": float(data.get("opening_balance") or 0),
    })
    return {"ok": True, "account": row}

@app.delete("/api/accounting/cash-accounts/{account_id}")
async def delete_cash_account(account_id: str, session=Depends(verify_session)):
    await db.delete_cash_account(account_id)
    return {"ok": True}

@app.get("/api/accounting/cash-transactions")
async def list_cash_transactions_route(account_id: str = None, from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"transactions": await db.list_cash_transactions(account_id, from_date, to_date)}

@app.post("/api/accounting/cash-transactions")
async def create_cash_transaction(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_cash_transaction({
        "account_id": data.get("account_id"),
        "direction": data.get("direction", "in"),
        "amount": float(data.get("amount") or 0),
        "category": data.get("category", "other"),
        "reference": data.get("reference", ""),
        "txn_date": data.get("txn_date") or datetime.utcnow().date().isoformat(),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "transaction": row}

@app.delete("/api/accounting/cash-transactions/{txn_id}")
async def delete_cash_transaction(txn_id: str, session=Depends(verify_session)):
    await db.delete_cash_transaction(txn_id)
    return {"ok": True}

# ── Accounting: PostEx payouts & reconciliation ──────────────────────────────
@app.get("/api/accounting/postex-payouts")
async def list_postex_payouts_route(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"payouts": await db.list_postex_payouts(from_date, to_date)}

@app.post("/api/accounting/postex-payouts")
async def create_postex_payout(request: Request, session=Depends(verify_session)):
    data = await request.json()
    gross = float(data.get("gross_amount") or 0)
    fee = float(data.get("fee_deducted") or 0)
    net = float(data.get("net_amount") or (gross - fee))
    row = await db.create_postex_payout({
        "payout_date": data.get("payout_date") or datetime.utcnow().date().isoformat(),
        "gross_amount": gross,
        "fee_deducted": fee,
        "net_amount": net,
        "order_count": int(data.get("order_count") or 0),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "payout": row}

@app.delete("/api/accounting/postex-payouts/{payout_id}")
async def delete_postex_payout(payout_id: str, session=Depends(verify_session)):
    await db.delete_postex_payout(payout_id)
    return {"ok": True}

@app.get("/api/accounting/postex-reconcile")
async def postex_reconcile(days: int = 30, session=Depends(verify_session)):
    summary = await postex.get_dashboard_summary(days=days)
    from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    to_date = datetime.now().strftime("%Y-%m-%d")
    payouts = await db.list_postex_payouts(from_date, to_date)
    return reconcile_postex(summary, payouts)

# ── Accounting: P&L ───────────────────────────────────────────────────────────
@app.get("/api/accounting/pnl")
async def accounting_pnl(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    if not to_date:
        to_date = datetime.utcnow().date().isoformat()
    if not from_date:
        from_date = (datetime.utcnow() - timedelta(days=30)).date().isoformat()

    try:
        return await build_pnl(db, shopify, postex, meta, from_date, to_date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/accounting/export")
async def accounting_export(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    if not to_date:
        to_date = datetime.utcnow().date().isoformat()
    if not from_date:
        from_date = (datetime.utcnow() - timedelta(days=30)).date().isoformat()

    pnl = await accounting_pnl(from_date, to_date, session)
    purchases = await db.list_vendor_purchases(from_date, to_date)
    expenses = await db.list_expenses(from_date, to_date)
    custom_orders = await db.list_custom_orders(from_date, to_date)
    payments = await db.list_employee_payments(None, from_date, to_date)

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"TD Shopify Manager -- P&L export {from_date} to {to_date}"])
    w.writerow([])
    r, cash, per = pnl["revenue"], pnl["cash"], pnl["per_order"]
    w.writerow(["PROFIT STATUS", pnl["profit_status"].upper()])
    for line in pnl["incomplete_reasons"] + pnl["notes"]:
        w.writerow(["Note", line])
    w.writerow([])
    w.writerow(["Gross sales (Shopify)", r["gross_sales"]])
    w.writerow(["Discounts", -r["discounts"]])
    w.writerow(["Returns and cancellations", -r["returns_and_cancellations"]])
    w.writerow(["Net sales (Shopify)", r["shopify"]])
    w.writerow(["Delivery charged to customers", r["delivery_charged"]])
    w.writerow(["Custom orders", r["custom_orders"]])
    w.writerow(["Total revenue", r["total"]])
    w.writerow(["Tax included in revenue", r["tax_included"]])
    if cash:
        w.writerow([])
        w.writerow(["Cash received: COD delivered by PostEx", cash["cod_delivered"]])
        w.writerow(["Cash received: paid online", cash["paid_online"]])
        w.writerow(["Cash received: custom orders paid directly", cash["custom_orders_direct"]])
        w.writerow(["Total cash received", cash["received"]])
    w.writerow([])
    w.writerow(["Materials & packaging", pnl["cogs"]["materials_packaging"]])
    w.writerow(["Outsourced production", pnl["cogs"]["outsourced_production"]])
    w.writerow(["Printer maintenance", pnl["cogs"]["printer_maintenance"]])
    w.writerow(["Printer depreciation", pnl["cogs"]["printer_depreciation"]])
    w.writerow(["Total COGS", pnl["cogs"]["total"]])
    w.writerow([])
    for cat, amt in pnl["opex"]["by_category"].items():
        w.writerow([f"Expense: {cat}", amt])
    w.writerow(["Total operating expenses", pnl["opex"]["total"]])
    w.writerow(["Courier fees (PostEx, incl. tax)", pnl["courier_fees"]])
    w.writerow(["Labor cost", pnl["labor_cost"]])
    w.writerow([])
    w.writerow(["Total costs", pnl["total_costs"]])
    w.writerow(["Profit on Shopify sales", pnl["net_profit"]])
    w.writerow(["Profit on cash received", pnl["cash_profit"]])
    w.writerow([])
    w.writerow(["-- Per order --"])
    for k, v in per.items():
        w.writerow([k.replace("_", " "), v])
    if pnl["sales_check"]:
        w.writerow([])
        w.writerow(["-- Sales that never reached PostEx --"])
        w.writerow(["Order", "Date", "Amount", "Reason", "Payment status", "Parcel booked then cancelled"])
        for x in pnl["sales_check"]["not_in_postex"]:
            w.writerow([x["order"], x["date"], x["amount"], x["reason"], x["payment_status"], "yes" if x["parcel_booked_then_cancelled"] else ""])
    w.writerow([])
    w.writerow(["-- Vendor purchases --"])
    w.writerow(["Date", "Category", "Description", "Total cost", "Payment status"])
    for p in purchases:
        w.writerow([p.get("purchase_date"), p.get("category"), p.get("description"), p.get("total_cost"), p.get("payment_status")])
    w.writerow([])
    w.writerow(["-- Expenses --"])
    w.writerow(["Date", "Category", "Description", "Amount"])
    for e in expenses:
        w.writerow([e.get("expense_date"), e.get("category"), e.get("description"), e.get("amount")])
    w.writerow([])
    w.writerow(["-- Custom orders --"])
    w.writerow(["Date", "Customer", "Sale price", "Payment status"])
    for c in custom_orders:
        w.writerow([c.get("order_date"), c.get("customer_name"), c.get("sale_price"), c.get("payment_status")])
    w.writerow([])
    w.writerow(["-- Employee payments --"])
    w.writerow(["Date", "Amount", "Period covered", "Notes"])
    for pay in payments:
        w.writerow([pay.get("payment_date"), pay.get("amount"), pay.get("period_covered"), pay.get("notes")])

    return Response(
        content=buf.getvalue(), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="tdpk_accounts_{from_date}_to_{to_date}.csv"'}
    )

# ── Accounting: Filament inventory ───────────────────────────────────────────
@app.get("/api/accounting/filament-types")
async def list_filament_types_route(session=Depends(verify_session)):
    return {"types": await db.list_filament_types()}

@app.post("/api/accounting/filament-types")
async def create_filament_type_route(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_filament_type({
        "material": data.get("material", "PLA"),
        "color": data.get("color", "Unnamed"),
        "reorder_threshold_grams": float(data.get("reorder_threshold_grams") or 200),
        "spool_weight_grams": float(data.get("spool_weight_grams") or 1000),
        "vendor_id": data.get("vendor_id"),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "type": row}

@app.put("/api/accounting/filament-types/{type_id}")
async def update_filament_type_route(type_id: str, request: Request, session=Depends(verify_session)):
    await db.update_filament_type(type_id, await request.json())
    return {"ok": True}

@app.delete("/api/accounting/filament-types/{type_id}")
async def delete_filament_type_route(type_id: str, session=Depends(verify_session)):
    await db.delete_filament_type(type_id)
    return {"ok": True}

@app.get("/api/accounting/filament-purchases")
async def list_filament_purchases_route(from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    return {"purchases": await db.list_filament_purchases(from_date, to_date)}

@app.post("/api/accounting/filament-purchases")
async def create_filament_purchase_route(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_filament_purchase({
        "filament_type_id": data.get("filament_type_id"),
        "grams": float(data.get("grams") or 0),
        "cost": float(data.get("cost") or 0),
        "vendor_id": data.get("vendor_id"),
        "purchase_date": data.get("purchase_date") or datetime.utcnow().date().isoformat(),
        "notes": data.get("notes", ""),
    })
    return {"ok": True, "purchase": row}

@app.delete("/api/accounting/filament-purchases/{purchase_id}")
async def delete_filament_purchase_route(purchase_id: str, session=Depends(verify_session)):
    await db.delete_filament_purchase(purchase_id)
    return {"ok": True}

@app.get("/api/accounting/filament-status")
async def filament_status_route(lead_time_days: int = 14, session=Depends(verify_session)):
    types = await db.list_filament_types()
    purchases = await db.list_filament_purchases()
    consumption = await db.list_filament_consumption(days=60)
    status = compute_filament_status(types, purchases, consumption, lead_time_days=lead_time_days)
    try:
        add_reserved(status, await db.filament_available())
    except Exception:
        pass  # stock still shows without the queue's bookings
    return {"status": status}

@app.get("/api/accounting/filament-needs-review")
async def filament_needs_review_route(session=Depends(verify_session)):
    return {"items": await db.list_filament_needs_review()}

@app.post("/api/accounting/filament-consumption/{consumption_id}/resolve")
async def resolve_filament_consumption_route(consumption_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    filament_type_id = data.get("filament_type_id")
    if not filament_type_id:
        raise HTTPException(status_code=400, detail="filament_type_id is required")
    grams = data.get("grams")
    items = await db.list_filament_needs_review()
    item = next((i for i in items if i["id"] == consumption_id), None)
    await db.resolve_filament_consumption(consumption_id, filament_type_id, grams=float(grams) if grams is not None else None)
    if data.get("remember_for_product") and item and item.get("product_id"):
        await db.upsert_product_filament_link(
            item["product_id"], item.get("variant_id"), filament_type_id,
            float(grams) if grams is not None else (item.get("grams") or 50),
        )
    return {"ok": True}

# ── Product-level return breakdown (PostEx x Shopify cross-reference) ───────
@app.get("/api/postex/product-returns")
async def product_returns_route(days: int = 30, from_date: str = None, to_date: str = None, session=Depends(verify_session)):
    if not to_date:
        to_date = datetime.now().strftime("%Y-%m-%d")
    if not from_date:
        from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    postex_orders, _ = await postex.get_orders_classified(status_id=0, from_date=from_date, to_date=to_date)
    shopify_orders = await shopify.get_all_orders_range(from_date, to_date, status="any")
    result = compute_product_return_breakdown(postex_orders, shopify_orders)
    result["from_date"], result["to_date"] = from_date, to_date
    return result

# ── Reminders (agent follow-ups) ─────────────────────────────────────────────
@app.get("/api/reminders")
async def list_reminders_route(status: str = None, session=Depends(verify_session)):
    return {"reminders": await db.list_reminders(status=status)}

@app.post("/api/reminders/{reminder_id}/cancel")
async def cancel_reminder_route(reminder_id: str, session=Depends(verify_session)):
    await db.cancel_reminder(reminder_id)
    return {"ok": True}

# ── Notifications: test send ──────────────────────────────────────────────────
@app.post("/api/notifications/test")
async def test_notification_route(session=Depends(verify_session)):
    return await notify_all("TDPK Manager test", "This is a test notification from your dashboard.", db=db)

# ── Bambu Cloud login: diagnostic only, not yet wired into anything ──────────
# Step one of the printer-status work -- confirms Bambu's current (recently
# tightened) auth actually lets this account read bound-printer status at
# all before building anything that depends on it. Session-gated like every
# other admin route since the raw responses could include token material.
def _redact_tokens(obj):
    """Walks a dict/list and masks any value whose key looks like a token,
    so a live credential never round-trips into a browser console or a chat
    transcript -- the real value is still stored server-side separately."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            is_sensitive_key = "token" in k.lower() or k.lower() in ("jwt", "refreshtoken", "dev_access_code", "access_code")
            if isinstance(v, str) and len(v) > 5 and is_sensitive_key:
                out[k] = v[:2] + "…redacted…" + v[-2:] if len(v) > 12 else "…redacted…"
            else:
                out[k] = _redact_tokens(v)
        return out
    if isinstance(obj, list):
        return [_redact_tokens(x) for x in obj]
    return obj

@app.post("/api/printers/bambu/login-start")
async def bambu_login_start_route(session=Depends(verify_session)):
    return _redact_tokens(await bambu_cloud.login_start())

@app.post("/api/printers/bambu/login-verify")
async def bambu_login_verify_route(request: Request, session=Depends(verify_session)):
    body = await request.json()
    result = await bambu_cloud.login_verify(body.get("code", ""))
    if result.get("ok") and result.get("raw", {}).get("accessToken"):
        await db.update_cost_settings({
            "bambu_access_token": result["raw"]["accessToken"],
            # Community-documented expiresIn is ~7,776,000s (~90 days) but
            # unverified against Bambu's own docs (they don't publish any) --
            # storing when we got it lets us warn before it goes stale
            # instead of finding out when a poll silently starts failing.
            "bambu_token_obtained_at": datetime.utcnow().isoformat(),
        })
    return _redact_tokens(result)

@app.post("/api/printers/bambu/status-test")
async def bambu_status_test_route(session=Depends(verify_session)):
    settings = await db.get_cost_settings()
    token = settings.get("bambu_access_token", "")
    if not token:
        return {"ok": False, "error": "No stored token yet -- run login-start then login-verify first."}
    return _redact_tokens(await bambu_cloud.list_bound_devices(token))

@app.post("/api/printers/bambu/print-status-test")
async def bambu_print_status_test_route(session=Depends(verify_session)):
    """Community docs (OpenBambuAPI) describe this endpoint as returning
    per-device task_name/progress/prediction -- i.e. what's printing, how far
    along, and time left -- which /bind does not. Unverified until we see it
    return real non-null values for a job that's actually running."""
    settings = await db.get_cost_settings()
    token = settings.get("bambu_access_token", "")
    if not token:
        return {"ok": False, "error": "No stored token yet -- run login-start then login-verify first."}
    return _redact_tokens(await bambu_cloud.get_print_status(token))

@app.post("/api/printers/bambu/mqtt-status-test")
async def bambu_mqtt_status_test_route(request: Request, session=Depends(verify_session)):
    """The real test: REST only gave us online/RUNNING, not file name or
    percent -- this connects briefly to Bambu's cloud MQTT broker (same feed
    the app itself uses) for one of your printers and reports back whatever
    it captures. Pass {"dev_id": "..."} in the body -- use the dev_id values
    from status-test's response (03900D5A1906211 / 03919D470900302)."""
    body = await request.json()
    dev_id = body.get("dev_id", "")
    if not dev_id:
        return {"ok": False, "error": "Pass {\"dev_id\": \"...\"} in the request body."}

    settings = await db.get_cost_settings()
    token = settings.get("bambu_access_token", "")
    if not token:
        return {"ok": False, "error": "No stored token yet -- run login-start then login-verify first."}

    uid_result = await bambu_cloud.get_uid(token)
    if not uid_result.get("uid"):
        return {"ok": False, "error": "Could not resolve account uid", "uid_lookup": _redact_tokens(uid_result)}

    result = await bambu_cloud.mqtt_get_live_status(token, uid_result["uid"], dev_id)
    return _redact_tokens(result)

# ── Print Queue ───────────────────────────────────────────────────────────────
# Backs the dashboard's "Print Queue" tab -- replaces q.thirddimension.pk's
# PHP/queue_data.json setup with the shared `print_queue` Supabase table
# (see the create_print_queue migration + the one-time 373-row migration from
# the legacy JSON). Single login, no separate staff PIN -- confirmed only one
# person (the owner) manages the queue, so q.tdpk's PIN/staff-role layer was
# deliberately not rebuilt here.
QUEUE_STATUSES = ("queued", "printing", "paused", "done", "shipped", "archived")
# The cron only ticks twice a day, so opening the queue tab also refreshes
# printer status + queue sync in the background, at most this often.
QUEUE_REFRESH_MINUTES = 10

def _printers_stale(printers) -> bool:
    stamps = [p.get("live_status_updated_at") for p in printers if p.get("bambu_dev_id")]
    if not stamps:
        return False
    if not all(stamps):
        return True
    newest = max(datetime.fromisoformat(s.replace("Z", "+00:00")) for s in stamps)
    return datetime.now(timezone.utc) - newest > timedelta(minutes=QUEUE_REFRESH_MINUTES)

async def _refresh_printers_and_queue():
    await _poll_bambu_printers()
    await _sync_queue_with_printers()

@app.get("/api/queue")
async def list_queue(background_tasks: BackgroundTasks, status: str = None, printer: str = None, session=Depends(verify_session)):
    try:
        if _printers_stale(await db.list_printers()):
            background_tasks.add_task(_refresh_printers_and_queue)
    except Exception:
        pass  # a refresh problem must never stop the queue from loading
    statuses = [s.strip() for s in status.split(",")] if status else None
    jobs = await db.list_queue(statuses=statuses, printer=printer)
    try:
        plan = await db.queue_plan()
    except Exception:
        plan = None  # show the queue even when the plan can't be worked out
    return {"jobs": jobs, "plan": plan}

@app.get("/api/queue/summary")
async def queue_summary(session=Depends(verify_session)):
    jobs = await db.list_queue()
    by_status, by_printer = {}, {}
    for j in jobs:
        by_status[j.get("status") or "unknown"] = by_status.get(j.get("status") or "unknown", 0) + 1
        if j.get("status") in ("queued", "printing", "paused"):
            key = j.get("printer") or "unassigned"
            by_printer[key] = by_printer.get(key, 0) + 1
    return {"total": len(jobs), "by_status": by_status, "by_printer": by_printer}

@app.post("/api/queue")
async def create_queue_job_route(request: Request, session=Depends(verify_session)):
    data = await request.json()
    row = await db.create_queue_job({
        "name": data.get("name", "Untitled job"),
        "type": data.get("type", "custom"),
        "priority": data.get("priority", "normal"),
        "customer": data.get("customer", ""),
        "order_id": data.get("order_id", ""),
        "phone": data.get("phone", ""),
        "cod_amount": float(data.get("cod_amount") or 0),
        "print_time_hours": float(data.get("print_time_hours") or 0),
        "qty": int(data.get("qty") or 1),
        "material": data.get("material", ""),
        "colour": data.get("colour", ""),
        "printer": data.get("printer"),
        "notes": data.get("notes", ""),
        "status": data.get("status", "queued"),
        "image": data.get("image"),
    })
    return {"ok": True, "job": row}

@app.put("/api/queue/{job_id}")
async def update_queue_job_route(job_id: str, request: Request, session=Depends(verify_session)):
    data = await request.json()
    patch = {k: v for k, v in data.items() if k in (
        "name", "type", "priority", "customer", "order_id", "phone", "cod_amount",
        "print_time_hours", "qty", "material", "colour", "printer", "postex_tracking",
        "notes", "status", "image",
    )}
    # Stamp the matching timestamp whenever a status actually changes, same
    # fields the legacy q.tdpk queue tracked (printingStarted/completedAt/
    # shippedAt) -- lets the dashboard show "started 2h ago" etc.
    if "status" in patch:
        now = datetime.utcnow().isoformat()
        if patch["status"] == "printing":
            patch["printing_started_at"] = now
        elif patch["status"] == "done":
            patch["completed_at"] = now
        elif patch["status"] == "shipped":
            patch["shipped_at"] = now
        elif patch["status"] == "archived":
            patch["auto_archived_at"] = now
    await db.update_queue_job(job_id, patch)
    return {"ok": True}

@app.delete("/api/queue/{job_id}")
async def delete_queue_job_route(job_id: str, session=Depends(verify_session)):
    await db.delete_queue_job(job_id)
    return {"ok": True}

@app.post("/api/queue/fetch-orders")
async def fetch_queue_orders(session=Depends(verify_session)):
    """Pulls unfulfilled Shopify orders into the queue, one row per line
    item -- mirrors q.tdpk's fetch_orders action. Dedupes on
    (shopify_order_id, shopify_item_id) so re-running this is always safe."""
    orders = await shopify.get_orders(status="open")
    product_ids = {li["product_id"] for o in orders for li in o.get("line_items", []) if li.get("product_id")}
    images_by_product = {}
    if product_ids:
        products = await shopify.get_products_by_ids(list(product_ids))
        for p in products:
            img = (p.get("image") or {}).get("src")
            if img:
                images_by_product[p["id"]] = img

    created = 0
    for o in orders:
        if o.get("fulfillment_status") == "fulfilled" or o.get("cancelled_at"):
            continue
        customer = o.get("customer") or {}
        cust_name = f"{customer.get('first_name','')} {customer.get('last_name','')}".strip() or (o.get("email") or "Guest")
        phone = o.get("phone") or (o.get("shipping_address") or {}).get("phone") or customer.get("phone") or ""
        for li in o.get("line_items", []):
            if await db.find_queue_job_by_line_item(o["id"], li["id"]):
                continue
            await db.create_queue_job({
                "name": li.get("name") or li.get("title") or "Unnamed item",
                "type": "website",
                "priority": "normal",
                "customer": cust_name,
                "order_id": f"#{o.get('order_number')}",
                "phone": phone,
                "cod_amount": float(o.get("total_price") or 0),
                "qty": li.get("quantity", 1),
                "material": "",
                "colour": "",
                "notes": f"Qty: {li.get('quantity', 1)}",
                "status": "queued",
                "image": images_by_product.get(li.get("product_id")),
                "shopify_order_id": str(o["id"]),
                "shopify_item_id": str(li["id"]),
                "shopify_customer_id": str(customer.get("id")) if customer.get("id") else None,
                "created_at": o.get("created_at"),
            })
            created += 1
    return {"ok": True, "created": created, "orders_checked": len(orders)}

@app.post("/api/queue/{job_id}/fulfill")
async def fulfill_queue_job(job_id: str, request: Request, session=Depends(verify_session)):
    body = await request.json()
    tracking_number = body.get("tracking_number", "")
    job = await db.get_queue_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("shopify_order_id"):
        order_id = int(job["shopify_order_id"])
        fo_data = await shopify._get(f"/orders/{order_id}/fulfillment_orders.json")
        if fo_data.get("fulfillment_orders"):
            fo_id = fo_data["fulfillment_orders"][0]["id"]
            try:
                await shopify._post("/fulfillments.json", {
                    "fulfillment": {
                        "line_items_by_fulfillment_order": [{"fulfillment_order_id": fo_id}],
                        "tracking_info": {"number": tracking_number} if tracking_number else {},
                    }
                })
                await deduct_filament_for_order(db, shopify, order_id)
            except Exception as e:
                # Shopify side may already be fulfilled by another route (e.g.
                # the Orders tab) -- don't block updating the local queue row.
                pass
    await db.update_queue_job(job_id, {
        "status": "shipped", "postex_tracking": tracking_number,
        "shipped_at": datetime.utcnow().isoformat(),
    })
    return {"ok": True}

@app.post("/api/queue/{job_id}/cancel")
async def cancel_queue_job(job_id: str, request: Request, session=Depends(verify_session)):
    body = await request.json()
    job = await db.get_queue_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("shopify_order_id") and body.get("cancel_shopify"):
        try:
            await shopify._post(f"/orders/{job['shopify_order_id']}/cancel.json", {
                "reason": body.get("reason", "customer"), "restock": body.get("restock", True), "email": False,
            })
        except Exception:
            pass
    await db.update_queue_job(job_id, {"status": "archived", "auto_archived_at": datetime.utcnow().isoformat()})
    return {"ok": True}

@app.get("/api/queue/customer-history")
async def queue_customer_history(phone: str, session=Depends(verify_session)):
    local_jobs = await db.list_queue_by_phone(phone)
    shopify_orders = []
    try:
        all_orders = await shopify.get_all_orders(status="any", days=365)
        shopify_orders = [
            o for o in all_orders
            if phone and phone.replace("+92", "0").replace(" ", "") in
               ((o.get("phone") or "") + (o.get("shipping_address") or {}).get("phone", "")).replace("+92", "0").replace(" ", "")
        ]
    except Exception:
        pass
    return {"queue_jobs": local_jobs, "shopify_orders": shopify_orders}

# ── Telegram bot (two-way: the Manager agent talking back through Telegram) ──
# Telegram pushes updates here via webhook (registered once -- see the URL in
# core/notify.py's module docstring) rather than us polling for them, which
# fits a Render free-tier service far better: nothing has to run
# continuously, and the incoming request itself wakes the service if it was
# asleep. Only messages from TELEGRAM_CHAT_ID are processed -- this is a
# private single-user bot, not a public one, same principle as the MCP
# connector's bearer token. Replies go through the SAME Manager agent as the
# dashboard (shared tool registry, same Tier 1/2/3 guardrails -- Tier 1
# approvals work over a Telegram reply exactly like a dashboard chat reply)
# in one dedicated standing conversation, kept separate from whatever's open
# on the web dashboard so the two never cross-talk.
#
# The actual agent turn runs in a background task so this route can ack
# Telegram immediately: a full tool-calling agent turn plus a Render
# free-tier cold start can easily take longer than Telegram is willing to
# wait on the webhook response, and a slow/missing ack makes Telegram retry
# the same update, which would otherwise risk processing it twice.
async def _telegram_conversation_id():
    settings = await db.get_cost_settings()
    conv_id = settings.get("telegram_conversation_id")
    if conv_id:
        existing = await db.get_agent_conversation(conv_id)
        if existing:
            return conv_id
    conv = await db.create_agent_conversation(title="📱 Telegram")
    await db.update_cost_settings({"telegram_conversation_id": conv["id"]})
    return conv["id"]

async def _process_telegram_message(text: str):
    try:
        conv_id = await _telegram_conversation_id()
        result = await run_agent_turn(mcp_server, db, conv_id, text)
        await send_telegram(format_for_telegram(result.get("text") or "(no reply)"))
    except AgentUnavailableError as e:
        # Already a clean, user-facing message (credit/overload/etc.) -- send
        # as-is, no "Something went wrong" wrapper. The user's message was
        # already saved to this conversation's history before the API call
        # was attempted, so nothing needs retyping once Anthropic is back --
        # just reply again (or "yes"/"no" if it was a pending confirmation,
        # which may have already gone through via the rule-based bypass).
        await send_telegram(format_for_telegram(str(e)))
    except Exception as e:
        await send_telegram(redact(f"Something went wrong processing that: {e}"))

@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request, background_tasks: BackgroundTasks):
    if not TELEGRAM_WEBHOOK_SECRET or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != TELEGRAM_WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    update = await request.json()
    message = update.get("message") or update.get("edited_message")
    if not message or "text" not in message:
        return {"ok": True}  # nothing to do -- not a text message
    chat_id = str(message.get("chat", {}).get("id", ""))
    if not TELEGRAM_CHAT_ID or chat_id != TELEGRAM_CHAT_ID.strip():
        return {"ok": True}  # not you -- silently ignored, never processed or replied to
    background_tasks.add_task(_process_telegram_message, message["text"])
    return {"ok": True}

# ── Cron / scheduled jobs ─────────────────────────────────────────────────────
# Render's free plan has no built-in scheduler and the web service spins down
# when idle, so an external pinger (a GitHub Actions workflow in this repo --
# see .github/workflows/cron-tick.yml -- or any free cron-ping service) hits
# this endpoint periodically (twice a day, 09:00 and 21:00 PKT, to stay inside
# Render's free hours) to both wake the service up and drive anything
# time-based: the digest, due reminders and the daily/monthly syncs below.
# Every job checks "at or after its time, not yet done" rather than "inside
# its exact hour", so a sparse or late ping still runs it once.
# Idempotent per digest slot (digest_log) and per reminder (status flips to
# 'sent'), so pinging more often than needed is always safe, never causes a
# duplicate send. Each job CLAIMS its slot (inserts the digest_log row, which
# is unique) before doing the work, so two overlapping ticks can't both send
# or both log an expense; the trade-off is that a job that fails after
# claiming is not retried for that slot.
CRON_SECRET = os.getenv("CRON_SECRET", "")
PKT = timezone(timedelta(hours=5))  # Pakistan Standard Time -- fixed UTC+5 offset, no DST

def _digest_slots():
    raw = os.getenv("DIGEST_TIMES", "09:00,21:00")
    slots = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            hh, mm = part.split(":")
            slots.append((int(hh), int(mm)))
        except ValueError:
            continue
    return slots or [(9, 0)]

# GitHub Actions cron routinely starts runs 10-60+ min late, so the digest
# accepts a ping up to this many hours after its slot.
DIGEST_WINDOW_HOURS = int(os.getenv("DIGEST_WINDOW_HOURS", "3") or 3)
MEDIA_RETENTION_DAYS = int(os.getenv("MEDIA_RETENTION_DAYS", "7") or 7)

def _reached(now_pkt, hh, mm):
    return (now_pkt.hour, now_pkt.minute) >= (hh, mm)

def _parse_hhmm(raw, default=(1, 0)):
    try:
        hh, mm = raw.strip().split(":")
        return (int(hh), int(mm))
    except Exception:
        return default

@app.post("/api/cron/tick")
async def cron_tick(request: Request):
    if not CRON_SECRET or request.headers.get("X-Cron-Secret") != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Invalid or missing cron secret")

    fired = {"digests": [], "reminders": 0}
    now_pkt = datetime.now(timezone.utc).astimezone(PKT)

    for hh, mm in _digest_slots():
        # Fires once current PKT time has reached-or-passed the slot, within
        # DIGEST_WINDOW_HOURS (covers late GitHub cron starts), but a ping
        # outage longer than that doesn't fire a stale digest once service
        # resumes.
        slot_start = now_pkt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if slot_start <= now_pkt < slot_start + timedelta(hours=DIGEST_WINDOW_HOURS):
            slot_key = f"{now_pkt.date().isoformat()}:{hh:02d}:{mm:02d}"
            if await db.claim_slot(slot_key):
                text = await generate_digest(db, shopify, postex)
                await notify_all(f"TDPK daily digest ({hh:02d}:{mm:02d})", text, db=db)
                fired["digests"].append(slot_key)

    due = await db.list_due_reminders()
    for r in due:
        await notify_all("TDPK Manager reminder", r["message"], db=db)
        await db.mark_reminder_sent(r["id"])
        fired["reminders"] += 1

    # ── Daily Meta ad-spend -> expense sync ───────────────────────────────────
    # Logs YESTERDAY's full ad spend once per day (not "today"'s, which is
    # still accruing) as an operating expense (category "advertising"), so
    # get_pnl's opex picks it up automatically without anyone manually
    # transcribing numbers out of Ads Manager. Idempotent via the same
    # digest_log slot mechanism the digest already uses (slot "ad_sync:<date>"),
    # so a ping outage or extra-frequent pinging can't double-log a day.
    # AD_SYNC_TIME defaults to 01:00 PKT -- well after midnight, so "yesterday"
    # is a fully closed day in Meta's reporting. Runs on the first tick at or
    # after that time (the 09:00 one with the twice-daily schedule).
    ad_hh, ad_mm = _parse_hhmm(os.getenv("AD_SYNC_TIME", "01:00"))
    if _reached(now_pkt, ad_hh, ad_mm):
        y = (now_pkt.date() - timedelta(days=1)).isoformat()
        slot_key = f"ad_sync:{y}"
        if await db.claim_slot(slot_key):
            try:
                insights = await meta.get_insights(date_preset="yesterday", level="account")
                rows = insights.get("data") or []
                spend = round(sum(float(r.get("spend", 0) or 0) for r in rows), 2)
                if spend > 0:
                    await db.create_expense({
                        "category": "advertising", "description": "Meta ads spend (auto-synced)",
                        "amount": spend, "expense_date": y,
                        "recurring": False, "recurrence_period": None, "vendor_id": None,
                    })
                fired["ad_spend_synced"] = {"date": y, "amount": spend}
            except Exception as e:
                fired["ad_spend_sync_error"] = str(e)

    # ── Monthly Shopify subscription bill -> expense sync ─────────────────────
    # User's ask (simplified from an earlier "check the bill" idea): just log
    # the $25/mo Basic plan fee automatically each month, converted to PKR at
    # whatever the live rate is that day, regardless of whether it's actually
    # been paid yet ("bill generated should be logged in"). Fires once, on the
    # 1st of each calendar month (we don't know Shopify's actual billing
    # anniversary date, and the user said a monthly cadence is fine). Idempotent
    # via slot "shopify_bill:<YYYY-MM>". SHOPIFY_BILL_USD lets the amount be
    # changed later (e.g. if usage-based charges push the bill up) without a
    # code change.
    shopify_hh, shopify_mm = _parse_hhmm(os.getenv("SHOPIFY_SYNC_TIME", "03:00"))
    # Any tick from the 1st at SHOPIFY_SYNC_TIME onward logs the month once,
    # so a missed ping on the 1st doesn't skip the month.
    if now_pkt.day > 1 or _reached(now_pkt, shopify_hh, shopify_mm):
        month_key = f"{now_pkt.year:04d}-{now_pkt.month:02d}"
        slot_key = f"shopify_bill:{month_key}"
        if await db.claim_slot(slot_key):
            try:
                bill_usd = float(os.getenv("SHOPIFY_BILL_USD", "25"))
                usd_pkr = 280.0  # fallback if the live-rate fetch below fails
                try:
                    async with httpx.AsyncClient(timeout=10) as client:
                        r = await client.get("https://open.er-api.com/v6/latest/USD")
                        rate = (r.json() or {}).get("rates", {}).get("PKR")
                        if rate:
                            usd_pkr = float(rate)
                except Exception:
                    pass
                amount_pkr = round(bill_usd * usd_pkr, 2)
                await db.create_expense({
                    "category": "software", "description": f"Shopify monthly subscription (${bill_usd:g} @ {usd_pkr:.2f} PKR/USD, auto-logged)",
                    "amount": amount_pkr, "expense_date": now_pkt.date().isoformat(),
                    "recurring": True, "recurrence_period": "monthly", "vendor_id": None,
                })
                fired["shopify_bill_synced"] = {"month": month_key, "usd": bill_usd, "pkr": amount_pkr, "rate": usd_pkr}
            except Exception as e:
                fired["shopify_bill_sync_error"] = str(e)

    # ── PostEx courier fees (real, per parcel) -> postex_payouts ──────────────
    # PostEx's order data carries the actual fee on every parcel (delivery
    # fee/tax, or reversal fee/tax on a return), so this replaced the old
    # Rs 260/parcel estimate. See postex.sync_real_fees: each parcel is logged
    # once, when its fee appears, grouped by booking date. get_pnl's
    # courier-fee line and get_postex_reconciliation read these rows.
    try:
        fired["postex_fees"] = await sync_real_fees(db, postex, now_pkt.date())
    except Exception as e:
        fired["postex_fee_sync_error"] = redact(e)

    # COD risk alert: each new unfulfilled order that looks risky (refused
    # before, high-refusal city, high value) is pushed to Telegram ONCE
    # (slot "risk:<order id>"), so you can call before booking the parcel.
    try:
        fired["risk_alerts"] = await _risk_alerts()
    except Exception as e:
        fired["risk_alert_error"] = redact(e)

    # Save new and changed Shopify orders to our own table, since Shopify only
    # shows the app the last 60 days (core/orders_store.py).
    try:
        fired["orders_saved"] = await sync_orders(db, shopify)
    except Exception as e:
        fired["orders_save_error"] = redact(e)

    # Real print times for the open queue (core/print_data.py).
    try:
        fired["print_times"] = await sync_print_data(db, shopify)
    except Exception as e:
        fired["print_times_error"] = redact(e)

    # Filament used by orders fulfilled anywhere (Shopify admin, PostEx app,
    # TDPK) since the last tick. Never blocks the rest of the tick.
    try:
        fired["filament_synced"] = await sync_fulfilled_orders(db, shopify)
    except Exception as e:
        fired["filament_sync_error"] = redact(e)

    # Uploaded social media files are only needed until they're posted:
    # delete anything older than MEDIA_RETENTION_DAYS (default 7). Idempotent,
    # a repeat tick finds nothing old enough left.
    try:
        fired["media_deleted"] = len(await db.purge_old_media(MEDIA_RETENTION_DAYS))
    except Exception as e:
        fired["media_cleanup_error"] = redact(e)

    # Print hours per printer, from Bambu's print history (core/print_log.py).
    try:
        fired["prints_logged"] = await sync_print_log(db)
    except Exception as e:
        fired["print_log_error"] = redact(e)

    fired["printers_polled"] = await _poll_bambu_printers()
    fired["queue_synced"] = await _sync_queue_with_printers()

    return {"ok": True, "now_pkt": now_pkt.isoformat(), "fired": fired}

RISK_ALERT_MAX_AGE_DAYS = 3

async def _risk_alerts() -> int:
    today = datetime.now(PKT).date()
    history_orders, _ = await postex.get_orders_classified(
        status_id=0, from_date=(today - timedelta(days=90)).isoformat(), to_date=today.isoformat())
    if not history_orders:
        return 0
    history = risk.build_history(history_orders)
    cutoff = datetime.now(timezone.utc) - timedelta(days=RISK_ALERT_MAX_AGE_DAYS)
    flagged = []
    for o in risk.awaiting_booking(await shopify.get_orders(status="open")):
        created = datetime.fromisoformat((o.get("created_at") or "1970-01-01T00:00:00+00:00").replace("Z", "+00:00"))
        if created < cutoff:
            continue
        a = risk.assess(o, history)
        if a["level"] != "low" and await db.claim_slot(f"risk:{o['id']}"):
            flagged.append(a)
    if flagged:
        await notify_all("TDPK: call before booking", "\n".join(risk.format_flags(flagged)), db=db)
    return len(flagged)

async def _poll_bambu_printers() -> int:
    """Refreshes the live_status snapshot on every printer row that has a
    bambu_dev_id, every cron tick (twice a day) and when the queue tab is opened. Dashboard-tile use only, no
    notifications -- just overwrites "what's it doing right now" so the
    accounting > Printers tab can show it without the user having to check
    Bambu's own app. Entirely best-effort: any failure here (Bambu's API
    down, token expired, MQTT timeout) must never block the digest/reminder
    logic in the same tick, so everything is caught and swallowed per
    printer rather than raised."""
    try:
        printers = [p for p in await db.list_printers() if p.get("bambu_dev_id")]
        if not printers:
            return 0

        settings = await db.get_cost_settings()
        token = settings.get("bambu_access_token", "")
        if not token:
            return 0

        uid = settings.get("bambu_uid")
        if not uid:
            uid_result = await bambu_cloud.get_uid(token)
            uid = uid_result.get("uid")
            if uid:
                await db.update_cost_settings({"bambu_uid": uid})
        if not uid:
            return 0

        bind_result = await bambu_cloud.list_bound_devices(token)
        online_by_dev_id = {
            d.get("dev_id"): d.get("online", False)
            for d in bind_result.get("raw", {}).get("devices", [])
        }

        polled = 0
        for p in printers:
            dev_id = p["bambu_dev_id"]
            prev = p.get("live_status")
            try:
                prev = json.loads(prev) if isinstance(prev, str) else (prev or {})
            except Exception:
                prev = {}
            try:
                if not online_by_dev_id.get(dev_id, False):
                    await db.update_printer_live_status(p["id"], {"online": False})
                    polled += 1
                    continue

                live = await bambu_cloud.mqtt_get_live_status(token, uid, dev_id, listen_seconds=6)
                merged = live.get("merged_print_status", {}) if live.get("ok") else {}
                status = {
                    "online": True,
                    "gcode_state": merged.get("gcode_state"),
                    "mc_percent": merged.get("mc_percent"),
                    "mc_remaining_time": merged.get("mc_remaining_time"),
                    "gcode_file": merged.get("gcode_file"),
                    "subtask_name": merged.get("subtask_name"),
                    "layer_num": merged.get("layer_num"),
                    "total_layer_num": merged.get("total_layer_num"),
                    "nozzle_temper": merged.get("nozzle_temper"),
                    "bed_temper": merged.get("bed_temper"),
                    "mqtt_ok": live.get("ok", False),
                    # What the previous poll saw, so the queue sync can tell a
                    # finished-and-replaced job apart from the same job still running.
                    "prev_gcode_state": prev.get("gcode_state"),
                    "prev_subtask_name": prev.get("subtask_name"),
                }
                await db.update_printer_live_status(p["id"], status)
                polled += 1
            except Exception:
                continue  # one printer's failure shouldn't skip the others

        return polled
    except Exception:
        return 0

async def _sync_queue_with_printers() -> int:
    """Keeps print_queue job statuses lined up with what the printers are
    actually doing -- the owner explicitly asked for the dashboard to "keep
    the queue updated" rather than just display it. Runs right after
    _poll_bambu_printers() in the same tick so it reads a fresh live_status.
    Matching is by printers.name against print_queue.printer (both free-text
    labels like 'bambu1'/'bambu2') -- same convention the legacy q.tdpk queue
    used, and the data already migrated from it uses those same values.

    Deliberately conservative: never touches a job with no printer assigned,
    and never guesses which queued job to start if staff haven't assigned one
    to that printer yet.
      - printer reports RUNNING and has no job already 'printing' on it ->
        promote the oldest 'queued' job assigned to that printer to
        'printing'.
      - printer reports FINISH/IDLE and has a job 'printing' on it -> mark
        that job 'done' (staff still manually move it to 'shipped' once
        packed/fulfilled, via the queue tab's Fulfill action).
    Best-effort throughout -- one printer's or job's failure never blocks
    another, and this must never raise into the cron tick."""
    try:
        printers = [p for p in await db.list_printers() if p.get("bambu_dev_id") and p.get("name")]
        transitioned = 0
        for p in printers:
            try:
                live = p.get("live_status")
                live = json.loads(live) if isinstance(live, str) else (live or {})
                state = live.get("gcode_state")
                printer_name = p["name"]
                if state == "RUNNING":
                    # Same printer, different file than last poll while it was
                    # running: the job we had as 'printing' finished in between.
                    prev_task, task = live.get("prev_subtask_name"), live.get("subtask_name")
                    if live.get("prev_gcode_state") == "RUNNING" and prev_task and task and prev_task != task:
                        for job in await db.list_queue_by_printer_status(printer_name, "printing"):
                            await db.update_queue_job(job["id"], {
                                "status": "done",
                                "completed_at": datetime.utcnow().isoformat(),
                            })
                            transitioned += 1
                    if not await db.list_queue_by_printer_status(printer_name, "printing"):
                        queued = await db.list_queue_by_printer_status(printer_name, "queued")
                        if queued:
                            await db.update_queue_job(queued[0]["id"], {
                                "status": "printing",
                                "printing_started_at": datetime.utcnow().isoformat(),
                            })
                            transitioned += 1
                elif state in ("FINISH", "IDLE"):
                    for job in await db.list_queue_by_printer_status(printer_name, "printing"):
                        await db.update_queue_job(job["id"], {
                            "status": "done",
                            "completed_at": datetime.utcnow().isoformat(),
                        })
                        transitioned += 1
            except Exception:
                continue  # one printer's failure shouldn't skip the others
        return transitioned
    except Exception:
        return 0

# ── MCP connector ─────────────────────────────────────────────────────────────
# Mounted last (and at root "/") so it never shadows any of the specific routes
# above -- Starlette checks routes in registration order and a Route with an
# exact path match always wins before this catch-all Mount is even considered.
# The MCP app's own internal route is "/mcp", so the net effect is a single
# clean endpoint at /mcp with no other path affected.
app.mount("/", MCPAuthMiddleware(mcp_asgi_app))

# ── Helpers ───────────────────────────────────────────────────────────────────
async def _resolve_scope(scope):
    t = scope.get("type","all")
    if t == "ids":
        return await shopify.get_products_by_ids(scope.get("value",[]))
    elif t == "collection":
        return await shopify.get_all_products(collection_id=scope.get("value"))
    elif t == "tag":
        return await shopify.get_all_products(tag=scope.get("value"))
    elif t == "status":
        return await shopify.get_all_products(status=scope.get("value"))
    elif t == "price_range":
        v = scope.get("value",{})
        all_p = await shopify.get_all_products()
        return [p for p in all_p if _price_in_range(p, v.get("min"), v.get("max"))]
    else:
        return await shopify.get_all_products()

def _price_in_range(p, min_p, max_p):
    prices = [float(v["price"]) for v in p.get("variants",[]) if v.get("price")]
    if not prices: return False
    avg = sum(prices)/len(prices)
    if min_p is not None and avg < min_p: return False
    if max_p is not None and avg > max_p: return False
    return True

async def _load_costing():
    """(grams index, filament cost per gram) for _calc_price_health -- loaded
    once per request, not once per product."""
    links = await db.list_product_filament_links()
    purchases = await db.list_filament_purchases()
    return costing.links_index(links), costing.filament_cost_per_gram(purchases)

def _calc_price_health(product, cost_data=None):
    """Average margin over the priced variants. Uses each variant's real
    filament grams when known (core/costing.py), else the flat
    COST_CONFIG filament estimate; `basis` says which, and estimated labels
    get a "~"."""
    index, per_gram = cost_data or ({}, costing.FALLBACK_COST_PER_GRAM)
    rows = [r for r in costing.variant_margins(product, index, per_gram, COST_CONFIG) if r["price"] > 0]
    if not rows: return {"status":"red","label":"No price","margin":0,"basis":"estimate"}
    margin = sum(r["margin_pct"] for r in rows) / len(rows)
    basis = "real grams" if all(r["basis"] == "real grams" for r in rows) else "estimate"
    approx = "" if basis == "real grams" else "~"
    out = {"margin": round(margin, 1), "basis": basis}
    if margin < 0: return {**out, "status":"red","label":f"Loss ({approx}{margin:.0f}%)"}
    elif margin < 20: return {**out, "status":"orange","label":f"Thin ({approx}{margin:.0f}%)"}
    elif margin < 35: return {**out, "status":"yellow","label":f"OK ({approx}{margin:.0f}%)"}
    elif margin < 50: return {**out, "status":"green","label":f"Good ({approx}{margin:.0f}%)"}
    else: return {**out, "status":"blue","label":f"Excellent ({approx}{margin:.0f}%)"}

def _calc_completeness(product):
    checks = {
        "image": bool(product.get("images")),
        "description": len((product.get("body_html") or "").strip()) > 50,
        "price": any(float(v.get("price",0))>0 for v in product.get("variants",[])),
        "tags": bool(product.get("tags","").strip()),
        "type": bool(product.get("product_type","").strip()),
        "vendor": bool(product.get("vendor","").strip()),
    }
    score = sum(1 for v in checks.values() if v)
    return {"score": round((score/len(checks))*100), "checks": checks}

def _calc_store_stats(products, orders):
    total = len(products)
    active = sum(1 for p in products if p.get("status")=="active")
    draft = sum(1 for p in products if p.get("status")=="draft")
    zero_price = sum(1 for p in products if all(float(v.get("price",0))==0 for v in p.get("variants",[])))
    no_image = sum(1 for p in products if not p.get("images"))
    out_of_stock = sum(1 for p in products if sum(v.get("inventory_quantity",0) for v in p.get("variants",[]))<=0)
    inventory_value = sum(float(v.get("price",0))*max(0,v.get("inventory_quantity",0)) for p in products for v in p.get("variants",[]))
    revenue_30 = sum(float(o.get("total_price","0")) for o in orders)
    order_count = len(orders)
    avg_order = revenue_30/order_count if order_count else 0
    return {
        "products": {"total":total,"active":active,"draft":draft,"zero_price":zero_price,"no_image":no_image,"out_of_stock":out_of_stock},
        "inventory_value": round(inventory_value,0),
        "orders_30d": {"count":order_count,"revenue":round(revenue_30,0),"avg_order":round(avg_order,0)},
    }

def _calc_order_analytics(orders):
    if not orders: return {"total":0,"revenue":0,"avg_order":0,"by_day":{},"by_city":{},"top_products":{}}
    revenue = sum(float(o.get("total_price","0")) for o in orders)
    by_day, by_city, top_products = {}, {}, {}
    for o in orders:
        day = o.get("created_at","")[:10]
        by_day[day] = round(by_day.get(day,0) + float(o.get("total_price","0")), 0)
        city = o.get("shipping_address",{}).get("city","Unknown") if o.get("shipping_address") else "Unknown"
        by_city[city] = by_city.get(city,0) + 1
        for item in o.get("line_items",[]):
            title = item.get("title","Unknown")
            top_products[title] = top_products.get(title,0) + item.get("quantity",0)
    return {
        "total": len(orders),
        "revenue": round(revenue,0),
        "avg_order": round(revenue/len(orders),0),
        "by_day": dict(sorted(by_day.items())),
        "by_city": dict(sorted(by_city.items(), key=lambda x:x[1], reverse=True)[:10]),
        "top_products": dict(sorted(top_products.items(), key=lambda x:x[1], reverse=True)[:10]),
    }

def _apply_rule_filter(products, rule):
    condition = rule.get("condition","")
    value = rule.get("condition_value","")
    matched = []
    for p in products:
        if condition == "tag_contains" and value.lower() in p.get("tags","").lower(): matched.append(p)
        elif condition == "title_contains" and value.lower() in p.get("title","").lower(): matched.append(p)
        elif condition == "status_is" and p.get("status","") == value: matched.append(p)
        elif condition == "price_below":
            prices = [float(v.get("price",0)) for v in p.get("variants",[]) if float(v.get("price",0))>0]
            if prices and min(prices) < float(value or 0): matched.append(p)
        elif condition == "zero_stock":
            if sum(v.get("inventory_quantity",0) for v in p.get("variants",[])) <= 0: matched.append(p)
        elif condition == "no_image" and not p.get("images"): matched.append(p)
    return matched
