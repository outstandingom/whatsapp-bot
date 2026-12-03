import os
import re
import html
import json
import time
import hmac
import hashlib
import asyncio
import logging
import mimetypes
import httpx
from fastapi import FastAPI, Request, Response, Form, Query, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv, set_key

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_PATH = os.path.join(BASE_DIR, ".env")
STATIC_DIR = os.path.join(BASE_DIR, "static")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")

load_dotenv(ENV_PATH)

# Import internal modules AFTER loading .env so Supabase Cloud URL & keys are immediately available
try:
    from api import db
    from api.bot_engine import generate_ai_reply
    from api.dna_service import dynamic_dna
    from api.supabase_store import get_cloud_store
    from api import security_guard
    from api import auth_billing
    from api import webhook_runtime
    from api import voice_service
    from api.whatsapp_service import (
        get_env_var,
        send_meta_whatsapp_message,
        send_meta_typing_indicator,
        upload_meta_media,
        send_meta_whatsapp_media,
        download_meta_media,
        discover_meta_waba_id,
        inspect_meta_token_and_waba,
        fetch_meta_templates,
        create_meta_template,
        delete_meta_template,
        send_meta_whatsapp_template,
        parse_meta_error,
        UPLOAD_DIR,
    )
    from api.instagram_service import (
        exchange_instagram_oauth_code,
        fetch_instagram_user_profile,
        send_instagram_dm,
        reply_to_instagram_comment,
        parse_instagram_error,
    )
except ImportError:
    import db
    from bot_engine import generate_ai_reply
    from dna_service import dynamic_dna
    from supabase_store import get_cloud_store
    import security_guard
    import auth_billing
    import webhook_runtime
    import voice_service
    from whatsapp_service import (
        get_env_var,
        send_meta_whatsapp_message,
        send_meta_typing_indicator,
        upload_meta_media,
        send_meta_whatsapp_media,
        download_meta_media,
        discover_meta_waba_id,
        inspect_meta_token_and_waba,
        fetch_meta_templates,
        create_meta_template,
        delete_meta_template,
        send_meta_whatsapp_template,
        parse_meta_error,
        UPLOAD_DIR,
    )
    from instagram_service import (
        exchange_instagram_oauth_code,
        fetch_instagram_user_profile,
        send_instagram_dm,
        reply_to_instagram_comment,
        parse_instagram_error,
    )

neo4j_store = get_cloud_store()

db.init_db()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("whatsapp_support_bot")

app = FastAPI(title="Growhaz • Multi-Tenant WhatsApp AI SaaS & CRM")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static files; uploaded media served via resilient /uploads/{filename} handler below
os.makedirs(STATIC_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

SERVER_START_TIME = time.time()

# In-memory typing status tracker scoped by (tenant_id, phone)
ACTIVE_TYPING_CHATS: dict[str, float] = {}


def _typing_key(phone: str, tenant_id: str = "default") -> str:
    key = db.normalize_phone_key(phone) or str(phone or "").replace("+", "").strip()
    tid = str(tenant_id or "default").strip() or "default"
    return f"{tid}:{key}" if key else ""


def set_typing_state(phone: str, active: bool, tenant_id: str = "default"):
    tkey = _typing_key(phone, tenant_id)
    if not tkey:
        return
    if active:
        ACTIVE_TYPING_CHATS[tkey] = time.time()
    else:
        ACTIVE_TYPING_CHATS.pop(tkey, None)


def is_chat_typing(phone: str, tenant_id: str = "default") -> bool:
    tkey = _typing_key(phone, tenant_id)
    if not tkey:
        return False
    ts = ACTIVE_TYPING_CHATS.get(tkey)
    if not ts:
        return False
    if (time.time() - ts) > 30.0:
        ACTIVE_TYPING_CHATS.pop(tkey, None)
        return False
    return True


def _resolve_tenant_credentials(tenant: dict) -> dict:
    """Resolve effective AI + Meta + OpenRouter Guard credentials for a tenant without leaking platform keys."""
    tid = str((tenant or {}).get("tenant_id") or "default")
    is_admin = bool((tenant or {}).get("is_admin")) or tid == "default"

    sarvam_key = (tenant.get("sarvam_api_key") or "").strip()
    if not sarvam_key or sarvam_key.startswith("sk_your") or sarvam_key.startswith("sarvam_your"):
        sarvam_key = get_env_var("SARVAM_API_KEY")
    sarvam_model = (tenant.get("sarvam_model") or get_env_var("SARVAM_MODEL", "sarvam-105b")).strip() or "sarvam-105b"
    default_ai_provider = (tenant.get("default_ai_provider") or get_env_var("DEFAULT_AI_PROVIDER", "auto")).strip().lower() or "auto"

    deepseek_key = (tenant.get("deepseek_api_key") or "").strip()
    if not deepseek_key or deepseek_key.startswith("sk_your"):
        deepseek_key = get_env_var("DEEPSEEK_API_KEY")
    deepseek_model = (tenant.get("deepseek_model") or get_env_var("DEEPSEEK_MODEL", "deepseek-chat")).strip()

    groq_key = (tenant.get("groq_api_key") or "").strip()
    if not groq_key or groq_key.startswith("gsk_your"):
        groq_key = get_env_var("GROQ_API_KEY")
    groq_model = (tenant.get("groq_model") or get_env_var("GROQ_MODEL", "llama-3.3-70b-versatile")).strip()

    openrouter_key = (tenant.get("openrouter_api_key") or get_env_var("OPENROUTER_API_KEY")).strip()
    openrouter_guard_model = (tenant.get("openrouter_guard_model") or get_env_var("OPENROUTER_GUARD_MODEL", security_guard.DEFAULT_GUARD_MODEL)).strip()

    own_wa_token = (tenant.get("whatsapp_token") or "").strip()
    own_wa_phone_id = (tenant.get("whatsapp_phone_number_id") or "").strip()
    own_verify_token = (tenant.get("whatsapp_verify_token") or "").strip()
    own_waba_id = (tenant.get("whatsapp_waba_id") or "").strip()

    billing_mode = (tenant.get("billing_mode") or "managed_meta").strip()
    if own_wa_token and own_wa_phone_id:
        wa_token = own_wa_token
        wa_phone_id = own_wa_phone_id
        wa_waba_id = own_waba_id
        has_own_meta = True
    elif is_admin or billing_mode == "managed_meta":
        wa_token = get_env_var("WHATSAPP_TOKEN")
        wa_phone_id = get_env_var("WHATSAPP_PHONE_NUMBER_ID")
        wa_waba_id = own_waba_id or get_env_var("WHATSAPP_WABA_ID")
        has_own_meta = False
    else:
        wa_token = ""
        wa_phone_id = ""
        wa_waba_id = own_waba_id
        has_own_meta = False

    verify_token = own_verify_token or get_env_var("WHATSAPP_VERIFY_TOKEN", "")
    own_secret = (tenant.get("meta_app_secret") or "").strip()
    app_secret = own_secret or (get_env_var("META_APP_SECRET", "") if (is_admin or not has_own_meta) else "")

    own_ig_token = (tenant.get("instagram_access_token") or "").strip()
    own_ig_account_id = (tenant.get("instagram_account_id") or "").strip()
    own_ig_username = (tenant.get("instagram_username") or "").strip()
    own_ig_app_id = (tenant.get("instagram_app_id") or "").strip()
    own_ig_secret = (tenant.get("instagram_app_secret") or "").strip()
    own_ig_verify = (tenant.get("instagram_verify_token") or "").strip()

    ig_access_token = own_ig_token or (get_env_var("INSTAGRAM_ACCESS_TOKEN", "") if is_admin else "")
    ig_account_id = own_ig_account_id or (get_env_var("INSTAGRAM_ACCOUNT_ID", "") if is_admin else "")
    ig_username = own_ig_username or (get_env_var("INSTAGRAM_USERNAME", "") if is_admin else "")
    ig_app_id = own_ig_app_id or get_env_var("INSTAGRAM_APP_ID", "")
    ig_app_secret = own_ig_secret or get_env_var("INSTAGRAM_APP_SECRET", "") or app_secret
    ig_verify_token = own_ig_verify or (get_env_var("INSTAGRAM_VERIFY_TOKEN", "") if is_admin else "") or verify_token

    return {
        "tenant_id": tid,
        "sarvam_api_key": sarvam_key,
        "sarvam_model": sarvam_model,
        "default_ai_provider": default_ai_provider,
        "deepseek_api_key": deepseek_key,
        "deepseek_model": deepseek_model,
        "groq_api_key": groq_key,
        "groq_model": groq_model,
        "openrouter_api_key": openrouter_key,
        "openrouter_guard_model": openrouter_guard_model,
        "whatsapp_token": wa_token,
        "whatsapp_phone_number_id": wa_phone_id,
        "whatsapp_verify_token": verify_token,
        "whatsapp_waba_id": wa_waba_id,
        "meta_app_secret": app_secret,
        "has_own_meta": has_own_meta,
        "instagram_access_token": ig_access_token,
        "instagram_account_id": ig_account_id,
        "instagram_username": ig_username,
        "instagram_app_id": ig_app_id,
        "instagram_app_secret": ig_app_secret,
        "instagram_verify_token": ig_verify_token,
    }


async def _resolve_or_discover_waba_id(tenant: dict, creds: dict) -> str:
    """Return configured WABA ID or auto-discover and cache it from Meta Graph API."""
    pid = (creds.get("whatsapp_phone_number_id") or "").strip()
    cur_waba = (creds.get("whatsapp_waba_id") or "").strip()
    if cur_waba and cur_waba != pid:
        return cur_waba
    if not creds.get("whatsapp_token"):
        return ""
    found = await asyncio.to_thread(
        discover_meta_waba_id,
        creds["whatsapp_token"],
        pid,
    )
    if found:
        tid = creds.get("tenant_id") or (tenant or {}).get("tenant_id") or "default"
        db.update_tenant_settings(tid, whatsapp_waba_id=found)
        creds["whatsapp_waba_id"] = found
    return found


async def _recover_waba_on_error(tenant: dict, creds: dict, current_waba_id: str, raw_err: str) -> tuple[str, str]:
    """On Meta #100 object/permission errors, resolve Business Portfolio ID -> WABA ID or return actionable fix hint."""
    err_str = str(raw_err or "").strip()
    low = err_str.lower()
    if not any(tok in low for tok in ("#100", "unsupported post request", "unsupported get request", "does not exist", "missing permissions")):
        return "", err_str

    diag = await asyncio.to_thread(
        inspect_meta_token_and_waba,
        creds.get("whatsapp_token", ""),
        current_waba_id,
        creds.get("whatsapp_phone_number_id", ""),
    )
    resolved = str(diag.get("resolved_waba_id") or "").strip()
    if resolved and resolved != str(current_waba_id or "").strip():
        tid = creds.get("tenant_id") or (tenant or {}).get("tenant_id") or "default"
        db.update_tenant_settings(tid, whatsapp_waba_id=resolved)
        creds["whatsapp_waba_id"] = resolved
        if (tenant or {}).get("is_admin"):
            os.environ["WHATSAPP_WABA_ID"] = resolved
            try:
                set_key(ENV_PATH, "WHATSAPP_WABA_ID", resolved)
            except Exception:
                pass
        return resolved, ""

    hint = str(diag.get("hint") or "").strip()
    if hint:
        return "", f"{err_str}\n\nFix: {hint}"
    return "", err_str


def _pick_real_recipient_name(explicit_name: str, profile: dict, phone_key: str) -> str:
    """Choose best human/business name without falling back to 'Customer' or 'Lead #N'."""
    for candidate in (
        explicit_name,
        profile.get("contact_name", "") if profile else "",
        profile.get("business_name", "") if profile else "",
    ):
        val = str(candidate or "").strip()
        if not val:
            continue
        low = val.lower()
        if low in {"customer", "lead", "user", "unknown", "business", "business lead", "valued business", "there"}:
            continue
        if re.match(r"^(lead|business|unnamed lead|contact)\s*#?\d+$", low):
            continue
        if val.isdigit() or val == phone_key:
            continue
        return val
    return ""


def render_template_placeholders(
    text: str,
    phone: str = "",
    explicit_name: str = "",
    profile: dict = None,
    tenant_id: str = "default",
) -> str:
    """Resolve {{name}}, {{business}}, {{area}}, {{phone}}, {{service}}, {{date_time}} per recipient."""
    raw = str(text or "")
    if "{{" not in raw:
        return raw

    phone_key = db.normalize_phone_key(phone) if phone else ""
    clean_phone = phone_key or re.sub(r"\D", "", str(phone or ""))
    prof = profile if profile is not None else (db.get_customer_profile(phone, tenant_id=tenant_id) if phone else {})

    resolved_name = _pick_real_recipient_name(explicit_name, prof, clean_phone) or "there"
    resolved_business = (
        prof.get("business_name")
        if db._is_meaningful_profile_val(prof.get("business_name", ""), "business_name")
        else (resolved_name if resolved_name != "there" else "your business")
    )
    resolved_area = (
        prof.get("area")
        if db._is_meaningful_profile_val(prof.get("area", ""), "area")
        else "your area"
    )
    resolved_category = (
        prof.get("business_category")
        if db._is_meaningful_profile_val(prof.get("business_category", ""), "business_category")
        else "business"
    )

    out = re.sub(r"\{\{\s*(?:name|customer_name|user_name)\s*\}\}", lambda _m: resolved_name, raw, flags=re.IGNORECASE)
    out = re.sub(r"\{\{\s*(?:business|business_name|company|company_name)\s*\}\}", lambda _m: resolved_business, out, flags=re.IGNORECASE)
    out = re.sub(r"\{\{\s*(?:area|city|locality|location)\s*\}\}", lambda _m: resolved_area, out, flags=re.IGNORECASE)
    out = re.sub(r"\{\{\s*(?:category|business_category|industry)\s*\}\}", lambda _m: resolved_category, out, flags=re.IGNORECASE)
    out = re.sub(r"\{\{\s*phone\s*\}\}", lambda _m: clean_phone, out, flags=re.IGNORECASE)
    out = re.sub(r"\{\{\s*service\s*\}\}", lambda _m: "Website, App & WhatsApp Automation", out, flags=re.IGNORECASE)
    out = re.sub(r"\{\{\s*(?:date_time|datetime|date)\s*\}\}", lambda _m: "your preferred time", out, flags=re.IGNORECASE)
    return out


def get_ai_reply(
    prompt: str,
    customer_id: str = "",
    tenant: Optional[dict] = None,
    channel: str = "whatsapp",
    sender_name: str = "",
    is_voice: bool = False,
) -> tuple[str, float, str]:
    """Route AI responses through Fail-Safe Security Shield -> Agent Guardrails -> DNA Graph -> Sarvam/DeepSeek/Groq -> Sanitizer."""
    tcfg = tenant or {"tenant_id": "default"}
    creds = _resolve_tenant_credentials(tcfg)
    return generate_ai_reply(
        user_prompt=prompt,
        deepseek_api_key=creds["deepseek_api_key"],
        deepseek_model=creds["deepseek_model"],
        groq_api_key=creds["groq_api_key"],
        groq_model=creds["groq_model"],
        customer_id=customer_id,
        tenant_id=creds["tenant_id"],
        tenant_config=tcfg,
        openrouter_api_key=creds["openrouter_api_key"],
        openrouter_guard_model=creds["openrouter_guard_model"],
        channel=channel,
        sender_name=sender_name,
        is_voice=is_voice,
        sarvam_api_key=creds["sarvam_api_key"],
        sarvam_model=creds["sarvam_model"],
        default_ai_provider=creds["default_ai_provider"],
    )


@app.get("/api/health")
@app.get("/health")
async def health_check():
    """Health check endpoint for Render, UptimeRobot, and cron services."""
    cloud = get_cloud_store().get_status()
    return JSONResponse({
        "status": "healthy",
        "service": "growhaz-whatsapp-saas",
        "provider": cloud.get("provider", "supabase"),
        "cloud_connected": cloud.get("connected", False),
        "neo4j_connected": cloud.get("connected", False),
        "cloud_error": cloud.get("error"),
        "openrouter_guard_configured": bool(get_env_var("OPENROUTER_API_KEY")),
        "security_fail_closed": os.getenv("SECURITY_FAIL_CLOSED", "true").strip().lower() not in {"0", "false", "no"},
        "webhook_signature_enforced": bool(get_env_var("META_APP_SECRET")) or os.getenv("WEBHOOK_SIGNATURE_REQUIRED", "false").lower() in {"1", "true", "yes"},
        "queue": webhook_runtime.webhook_queue.get_stats(),
        "uptime_seconds": round(time.time() - SERVER_START_TIME, 1),
        "timestamp": int(time.time()),
    })


async def keep_alive_worker():
    """Background task that pings both this service and dna-modal every 5 minutes so Render never sleeps."""
    await asyncio.sleep(30)
    while True:
        try:
            render_hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME")
            base_url = (
                (f"https://{render_hostname}" if render_hostname else None)
                or os.getenv("RENDER_EXTERNAL_URL")
                or os.getenv("APP_URL")
                or "https://whatsapp-bot-tsof.onrender.com"
            ).rstrip("/")
            raw_dna_url = (os.getenv("DNA_API_URL") or "").strip().rstrip("/")
            dna_url = "" if raw_dna_url.lower() in {"", "off", "none", "disabled"} else raw_dna_url

            targets = []
            if "localhost" not in base_url and "127.0.0.1" not in base_url:
                targets.append(f"{base_url}/api/health")
            if dna_url and "localhost" not in dna_url and "127.0.0.1" not in dna_url:
                targets.append(f"{dna_url}/ping")

            if targets:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    results = await asyncio.gather(*(client.get(u) for u in targets), return_exceptions=True)
                    for u, res in zip(targets, results):
                        if isinstance(res, Exception):
                            logger.warning(f"[Keep-Alive] Ping failed for {u}: {res}")
                        else:
                            logger.info(f"[Keep-Alive] Heartbeat {u} -> {res.status_code}")
        except Exception as e:
            logger.warning(f"[Keep-Alive] Warning: keep-alive loop error: {e}")
        await asyncio.sleep(300)


@app.on_event("startup")
async def startup_tasks():
    # Restore persistent chats, tenants, profiles, templates & billing from Supabase Cloud DB
    sync_summary = await asyncio.to_thread(db.sync_with_neo4j_on_boot)
    logger.info(f"[Startup] Cloud DB sync summary: {sync_summary}")
    webhook_runtime.webhook_queue.set_handler(_process_meta_webhook_job)
    await webhook_runtime.webhook_queue.start()
    asyncio.create_task(keep_alive_worker())


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ====================================================================
# 0. GROWHAZ AUTHENTICATION & BILLING / WALLET ENDPOINTS
# ====================================================================

@app.post("/api/auth/login")
async def auth_login(request: Request):
    allowed, retry_after = webhook_runtime.rate_limiter.allow(f"auth_login:{_client_ip(request)}", max_calls=20, window_sec=60)
    if not allowed:
        return JSONResponse({"error": f"Too many login attempts. Retry in {retry_after}s."}, status_code=429)
    data = await request.json()
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    if not email or not password:
        return JSONResponse({"error": "Email and password are required."}, status_code=400)

    sb_res = await asyncio.to_thread(auth_billing.supabase_sign_in, email, password)
    access_token = sb_res.get("access_token", "")
    user = await asyncio.to_thread(auth_billing.supabase_verify_jwt, access_token)
    if not user:
        return JSONResponse({"error": "Failed to verify Growhaz session."}, status_code=401)

    is_admin = await asyncio.to_thread(auth_billing.supabase_check_is_admin, access_token, user["user_id"], user["email"])
    workspace_id = "default" if is_admin else user["user_id"]
    tenant = db.ensure_tenant(workspace_id, email=user["email"], full_name=user["full_name"])
    tenant.update({"is_admin": is_admin, "supabase_user_id": user["user_id"], "access_token": access_token})
    billing = await asyncio.to_thread(auth_billing.get_billing_summary, tenant, access_token)

    return JSONResponse({
        "success": True,
        "access_token": access_token,
        "user": {**user, "is_admin": is_admin},
        "billing": billing,
    })


@app.post("/api/auth/register")
async def auth_register(request: Request):
    allowed, retry_after = webhook_runtime.rate_limiter.allow(f"auth_reg:{_client_ip(request)}", max_calls=15, window_sec=60)
    if not allowed:
        return JSONResponse({"error": f"Too many registration attempts. Retry in {retry_after}s."}, status_code=429)
    data = await request.json()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    if not email or len(password) < 6:
        return JSONResponse({"error": "Valid email and password (min 6 characters) are required."}, status_code=400)

    sb_res = await asyncio.to_thread(auth_billing.supabase_sign_up, email, password, full_name)
    access_token = sb_res.get("access_token") or (sb_res.get("session") or {}).get("access_token") or ""
    if not access_token:
        return JSONResponse({
            "success": True,
            "needs_email_verification": True,
            "message": "Account created on Growhaz! Please check your email to verify your account, then sign in.",
        })

    user = await asyncio.to_thread(auth_billing.supabase_verify_jwt, access_token)
    tenant = db.ensure_tenant(user["user_id"], email=user["email"], full_name=user["full_name"])
    tenant.update({"is_admin": False, "supabase_user_id": user["user_id"], "access_token": access_token})
    billing = await asyncio.to_thread(auth_billing.get_billing_summary, tenant, access_token)

    return JSONResponse({
        "success": True,
        "access_token": access_token,
        "user": {**user, "is_admin": False},
        "billing": billing,
    })


@app.post("/api/auth/sso")
async def auth_sso(request: Request):
    data = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    tok = (data.get("access_token") or auth_billing.extract_bearer_token(request) or "").strip()
    if not tok:
        raise HTTPException(status_code=401, detail="Missing Growhaz SSO token.")
    user = await asyncio.to_thread(auth_billing.supabase_verify_jwt, tok)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired Growhaz session.")

    is_admin = await asyncio.to_thread(auth_billing.supabase_check_is_admin, tok, user["user_id"], user["email"])
    workspace_id = "default" if is_admin else user["user_id"]
    tenant = db.ensure_tenant(workspace_id, email=user["email"], full_name=user["full_name"])
    tenant.update({"is_admin": is_admin, "supabase_user_id": user["user_id"], "access_token": tok})
    billing = await asyncio.to_thread(auth_billing.get_billing_summary, tenant, tok)

    return JSONResponse({
        "success": True,
        "access_token": tok,
        "user": {**user, "is_admin": is_admin},
        "billing": billing,
    })


@app.get("/api/auth/me")
async def auth_me(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    billing = await asyncio.to_thread(auth_billing.get_billing_summary, tenant, tenant.get("access_token", ""))
    return JSONResponse({
        "success": True,
        "user": {
            "user_id": tenant.get("supabase_user_id"),
            "tenant_id": tenant.get("tenant_id"),
            "email": tenant.get("email"),
            "full_name": tenant.get("full_name"),
            "is_admin": tenant.get("is_admin", False),
        },
        "billing": billing,
    })


@app.get("/api/billing/status")
async def billing_status(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    summary = await asyncio.to_thread(auth_billing.get_billing_summary, tenant, tenant.get("access_token", ""))
    return JSONResponse({"success": True, "billing": summary})


@app.post("/api/billing/mode")
async def billing_update_mode(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    mode = (data.get("billing_mode") or "").strip()
    if mode not in ("managed_meta", "byo_meta"):
        return JSONResponse({"error": "Invalid billing_mode. Must be 'managed_meta' or 'byo_meta'."}, status_code=400)
    updated = db.update_tenant_settings(tenant["tenant_id"], billing_mode=mode)
    updated.update({"is_admin": tenant.get("is_admin"), "supabase_user_id": tenant.get("supabase_user_id"), "access_token": tenant.get("access_token")})
    summary = await asyncio.to_thread(auth_billing.get_billing_summary, updated, tenant.get("access_token", ""))
    return JSONResponse({"success": True, "billing": summary})


@app.post("/api/billing/subscribe")
async def billing_subscribe(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    plan_id = (data.get("plan_id") or "").strip()
    mode = (data.get("billing_mode") or tenant.get("billing_mode") or "managed_meta").strip()
    res = await asyncio.to_thread(auth_billing.subscribe_tenant_plan, tenant, plan_id, mode, tenant.get("access_token", ""))
    return JSONResponse(res)


@app.post("/api/billing/estimate")
async def billing_estimate(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    phones = data.get("phone_numbers") or []
    if isinstance(phones, str):
        phones = [p.strip() for p in re.split(r"[\n,;]+", phones) if p.strip()]
    est = await asyncio.to_thread(auth_billing.estimate_send_billing, tenant, phones, tenant.get("access_token", ""))
    return JSONResponse({"success": True, "estimate": est})


# ====================================================================
# 1. WEBHOOKS (META CLOUD API & TWILIO — TENANT AWARE)
# ====================================================================

async def _verify_meta_webhook_impl(
    tenant_id: str,
    hub_mode: str,
    hub_verify_token: str,
    hub_challenge: str,
):
    received_token = (hub_verify_token or "").strip().strip('"').strip("'")
    tenant = db.find_tenant_for_webhook(tenant_id=tenant_id, verify_token=received_token)
    tid = tenant.get("tenant_id", "default")
    expected_token = (tenant.get("whatsapp_verify_token") or get_env_var("WHATSAPP_VERIFY_TOKEN", "")).strip()
    is_valid = bool(received_token and expected_token and webhook_runtime.hmac.compare_digest(received_token, expected_token))
    if not is_valid and tid == "default":
        env_tok = (get_env_var("WHATSAPP_VERIFY_TOKEN", "") or "").strip()
        is_valid = bool(received_token and env_tok and webhook_runtime.hmac.compare_digest(received_token, env_tok))

    db.save_webhook_log(
        endpoint=f"/api/webhook/{tid}" if tenant_id else "/api/webhook",
        method="GET",
        payload={"hub.mode": hub_mode, "hub.verify_token": "***", "hub.challenge": hub_challenge},
        status_code=200 if (hub_mode == "subscribe" and is_valid) else 403,
        tenant_id=tid,
    )

    if hub_mode == "subscribe" and is_valid:
        return PlainTextResponse(content=str(hub_challenge), status_code=200)
    return PlainTextResponse(content="Forbidden: Verification token mismatch or unconfigured", status_code=403)


async def _process_instagram_dm_job(job: dict):
    """Background worker handler for incoming Instagram Direct Messages (IGSID scoped as ig:<id>)."""
    tid = str(job.get("tenant_id") or "default")
    tenant = db.get_tenant(tid)
    creds = _resolve_tenant_credentials(tenant)
    sender_id = str(job.get("sender_id") or "").strip()
    if not sender_id:
        return

    ig_key = f"ig:{sender_id}"
    ig_token = creds.get("instagram_access_token", "")
    ig_account_id = str(job.get("entry_id") or creds.get("instagram_account_id") or "me").strip() or "me"
    msg = dict(job.get("msg") or {})
    incoming_mid = str(msg.get("mid") or job.get("event_id") or "").strip()

    user_text = str(msg.get("text") or "").strip()
    media_type = None
    media_url = None
    media_filename = None
    voice_disabled_reply = ""

    attachments = msg.get("attachments") or []
    if attachments and isinstance(attachments, list) and isinstance(attachments[0], dict):
        att = attachments[0]
        att_type = str(att.get("type") or "").strip().lower()
        att_url = str((att.get("payload") or {}).get("url") or "").strip()
        if att_type in ("image", "photo"):
            media_type = "image"
            media_url = att_url
            if not user_text:
                user_text = "📷 [Instagram Photo]"
        elif att_type == "video":
            media_type = "video"
            media_url = att_url
            if not user_text:
                user_text = "🎬 [Instagram Video]"
        elif att_type == "audio":
            media_type = "audio"
            media_url = att_url
            voice_enabled = os.getenv("ENABLE_VOICE_TRANSCRIPTION", "false").strip().lower() in {"1", "true", "yes"}
            if not voice_enabled:
                user_text = user_text or "🎤 [Voice Note — voice processing disabled]"
                voice_disabled_reply = (
                    "Voice notes are currently disabled. Please type your message as text so we can help you right away!"
                )
        elif att_type in ("file", "document"):
            media_type = "document"
            media_url = att_url
            media_filename = "Instagram_Attachment"
            if not user_text:
                user_text = "📄 [Instagram File]"
        else:
            media_url = att_url or None
            if not user_text:
                user_text = f"📲 [Instagram {att_type.replace('_', ' ').title() or 'Attachment'}]"

    if not user_text:
        user_text = "[Instagram Message]"

    sender_name = str(job.get("sender_name") or "").strip()
    if not sender_name:
        prof = db.get_customer_profile(ig_key, tenant_id=tid)
        if prof and prof.get("contact_name"):
            sender_name = str(prof["contact_name"]).strip()
    if not sender_name and ig_token:
        ig_prof = await asyncio.to_thread(fetch_instagram_user_profile, sender_id, ig_token)
        uname = str(ig_prof.get("username") or "").strip()
        full_n = str(ig_prof.get("name") or "").strip()
        if full_n and uname:
            sender_name = f"{full_n} (@{uname})"
        elif uname:
            sender_name = f"@{uname}"
        elif full_n:
            sender_name = full_n
    if not sender_name:
        sender_name = "Instagram User"

    db.save_message(
        phone_number=ig_key,
        sender_name=sender_name,
        message=user_text,
        direction="inbound",
        channel="instagram",
        raw_payload={"entry_id": ig_account_id, "sender": {"id": sender_id}, "message": msg},
        media_type=media_type,
        media_url=media_url,
        media_filename=media_filename,
        tenant_id=tid,
        wamid=incoming_mid,
    )
    if sender_name and sender_name.lower() not in {"instagram user", "customer", "user", "unknown"}:
        db.upsert_customer_profile(
            ig_key,
            overwrite_existing=False,
            tenant_id=tid,
            contact_name=sender_name,
            existing_ecosystem="Instagram",
            data_source="instagram_dm",
        )

    bot_active = db.is_bot_enabled_for_contact(ig_key, tenant_id=tid)
    if not bot_active:
        return

    set_typing_state(ig_key, True, tenant_id=tid)
    try:
        if voice_disabled_reply:
            reply = voice_disabled_reply
            latency_ms = 0.0
            engine_used = "Text-Only Notice"
        else:
            try:
                dynamic_dna.record_interaction(
                    customer_id=f"{tid}:{ig_key}",
                    action="received_message",
                    target_id="instagram_dm",
                    attributes={"snippet": user_text[:60]},
                )
            except Exception:
                pass
            reply, latency_ms, engine_used = await asyncio.to_thread(
                get_ai_reply,
                user_text,
                ig_key,
                tenant,
                "instagram",
                sender_name,
                False,
            )
    finally:
        set_typing_state(ig_key, False, tenant_id=tid)

    if ig_token:
        success, send_res = await asyncio.to_thread(
            send_instagram_dm,
            sender_id,
            reply,
            ig_token,
            ig_account_id,
        )
    else:
        success, send_res = False, {"error": "Instagram Access Token is not configured in Settings."}

    db.save_message(
        phone_number=ig_key,
        sender_name="Support Agent (AI)",
        message=reply,
        direction="outbound",
        channel="instagram",
        status="sent" if success else "failed",
        raw_payload={"instagram_api_response": send_res},
        ai_model=engine_used,
        latency_ms=latency_ms,
        tenant_id=tid,
        wamid=str((send_res or {}).get("message_id") or ""),
    )


async def _process_instagram_comment_job(job: dict):
    """Background worker handler for incoming Instagram post comments."""
    tid = str(job.get("tenant_id") or "default")
    tenant = db.get_tenant(tid)
    creds = _resolve_tenant_credentials(tenant)
    comment_id = str(job.get("comment_id") or "").strip()
    comment_text = str(job.get("text") or "").strip()
    if not comment_id:
        return

    from_id = str(job.get("from_id") or "").strip()
    from_username = str(job.get("from_username") or "").strip().lstrip("@")
    ig_key = f"ig:{from_id}" if from_id else f"ig:comment_{comment_id}"
    sender_name = f"@{from_username}" if from_username else "Instagram Commenter"
    ig_token = creds.get("instagram_access_token", "")
    ig_account_id = str(job.get("entry_id") or creds.get("instagram_account_id") or "me").strip() or "me"

    db.save_message(
        phone_number=ig_key,
        sender_name=sender_name,
        message=f"[IG Comment] {comment_text}" if comment_text else "[IG Comment]",
        direction="inbound",
        channel="instagram_comment",
        raw_payload=job.get("raw") or {},
        tenant_id=tid,
        wamid=f"ig_cmt:{comment_id}",
    )

    bot_active = db.is_bot_enabled_for_contact(ig_key, tenant_id=tid)
    if not (bot_active and comment_text and ig_token):
        return

    prompt_text = (
        f"[Instagram Post Comment from {sender_name}] {comment_text}\n"
        "Write a warm, helpful public reply in 1-2 short sentences (invite them to DM if they want details)."
    )
    set_typing_state(ig_key, True, tenant_id=tid)
    try:
        reply, latency_ms, engine_used = await asyncio.to_thread(
            get_ai_reply,
            prompt_text,
            ig_key,
            tenant,
            "instagram_comment",
            sender_name,
            False,
        )
    finally:
        set_typing_state(ig_key, False, tenant_id=tid)

    success, c_res = await asyncio.to_thread(
        reply_to_instagram_comment,
        comment_id,
        reply,
        ig_token,
        False,
        ig_account_id,
    )
    db.save_message(
        phone_number=ig_key,
        sender_name="Support Agent (AI)",
        message=reply,
        direction="outbound",
        channel="instagram_comment",
        status="sent" if success else "failed",
        raw_payload={"instagram_api_response": c_res},
        ai_model=engine_used,
        latency_ms=latency_ms,
        tenant_id=tid,
        wamid=str((c_res or {}).get("id") or ""),
    )


async def _process_meta_webhook_job(job: dict):
    """Background worker handler executed with exponential-backoff retries + DLQ."""
    job_type = str(job.get("job_type") or "whatsapp").strip().lower()
    if job_type == "instagram_dm":
        await _process_instagram_dm_job(job)
        return
    if job_type == "instagram_comment":
        await _process_instagram_comment_job(job)
        return

    tid = str(job.get("tenant_id") or "default")
    tenant = db.get_tenant(tid)
    creds = _resolve_tenant_credentials(tenant)
    incoming_phone_id = str(job.get("incoming_phone_id") or "")
    sender_name = str(job.get("sender_name") or "Customer")
    msg = dict(job.get("msg") or {})
    msg_type = msg.get("type")
    sender_id = str(msg.get("from") or "")
    if not sender_id:
        return

    user_text = ""
    media_type = None
    media_url = None
    media_filename = None
    has_real_caption = False
    is_voice = False
    voice_unclear_reply = ""
    voice_disabled_reply = ""
    incoming_wamid = str(msg.get("id") or "").strip()

    if msg_type == "text":
        user_text = msg.get("text", {}).get("body", "").strip()
    elif msg_type == "image":
        media_type = "image"
        img_data = msg.get("image", {})
        user_text = img_data.get("caption", "").strip()
        has_real_caption = bool(user_text)
        media_id = img_data.get("id")
        if media_id:
            media_url, media_filename, _ = await asyncio.to_thread(
                download_meta_media, media_id, ".jpg", creds["whatsapp_token"]
            )
            media_url = media_url or f"/api/media/{media_id}"
        if not user_text:
            user_text = "📷 [Photo Received]"
    elif msg_type == "document":
        media_type = "document"
        doc_data = msg.get("document", {})
        user_text = doc_data.get("caption", "").strip()
        has_real_caption = bool(user_text)
        media_id = doc_data.get("id")
        orig_fname = doc_data.get("filename", "")
        if media_id:
            media_url, media_filename, _ = await asyncio.to_thread(
                download_meta_media, media_id, ".pdf", creds["whatsapp_token"], orig_fname
            )
            media_url = media_url or f"/api/media/{media_id}"
        if orig_fname:
            media_filename = orig_fname
        if not user_text:
            user_text = f"📄 [Document: {media_filename or 'File'}]"
    elif msg_type == "video":
        media_type = "video"
        vid_data = msg.get("video", {})
        user_text = vid_data.get("caption", "").strip()
        has_real_caption = bool(user_text)
        media_id = vid_data.get("id")
        if media_id:
            media_url, media_filename, _ = await asyncio.to_thread(
                download_meta_media, media_id, ".mp4", creds["whatsapp_token"]
            )
            media_url = media_url or f"/api/media/{media_id}"
        if not user_text:
            user_text = "🎬 [Video Received]"
    elif msg_type == "sticker":
        media_type = "sticker"
        stk_data = msg.get("sticker", {})
        media_id = stk_data.get("id")
        if media_id:
            media_url, media_filename, _ = await asyncio.to_thread(
                download_meta_media, media_id, ".webp", creds["whatsapp_token"]
            )
            media_url = media_url or f"/api/media/{media_id}"
        user_text = "🏷️ [Sticker Received]"
    elif msg_type == "audio":
        media_type = "audio"
        voice_enabled = os.getenv("ENABLE_VOICE_TRANSCRIPTION", "false").strip().lower() in {"1", "true", "yes"}
        if not voice_enabled:
            is_voice = False
            user_text = "🎤 [Voice Note — voice processing disabled]"
            voice_disabled_reply = (
                "Voice notes are currently disabled. Please type your message as text so we can help you right away!"
            )
        else:
            is_voice = True
            aud_data = msg.get("audio", {})
            media_id = aud_data.get("id")
            if media_id:
                media_url, media_filename, _ = await asyncio.to_thread(
                    download_meta_media, media_id, ".ogg", creds["whatsapp_token"]
                )
                media_url = media_url or f"/api/media/{media_id}"
            if media_filename:
                local_audio = os.path.join(UPLOAD_DIR, media_filename)
                tx = await asyncio.to_thread(voice_service.transcribe_audio_with_groq, local_audio, creds["groq_api_key"])
                if tx.get("ok") and tx.get("text"):
                    user_text = tx["text"].strip()
                else:
                    voice_unclear_reply = (
                        "🎤 I couldn't hear that voice message clearly (or transcription confidence was low). "
                        "Could you please type your message or send a clearer audio note?"
                    )
                    user_text = f"🎤 [Voice Note: {media_filename}]"
            else:
                user_text = "🎤 [Voice Note Received]"
                voice_unclear_reply = "🎤 Received your voice note, though I couldn't download it cleanly. Could you type your inquiry?"

    db.save_message(
        phone_number=sender_id,
        sender_name=sender_name,
        message=user_text,
        direction="inbound",
        channel="meta_whatsapp",
        raw_payload=msg,
        media_type=media_type,
        media_url=media_url,
        media_filename=media_filename,
        tenant_id=tid,
        wamid=incoming_wamid,
    )
    if sender_name and sender_name.strip().lower() not in {"customer", "user", "unknown"}:
        db.upsert_customer_profile(
            sender_id,
            overwrite_existing=False,
            tenant_id=tid,
            contact_name=sender_name.strip(),
            data_source="whatsapp_chat",
        )

    bot_active = db.is_bot_enabled_for_contact(sender_id, tenant_id=tid)
    if not bot_active:
        return

    target_phone_id = incoming_phone_id or creds["whatsapp_phone_number_id"]
    if incoming_wamid and creds["whatsapp_token"]:
        try:
            await asyncio.to_thread(send_meta_typing_indicator, incoming_wamid, target_phone_id, creds["whatsapp_token"])
        except Exception as _te:
            logger.debug(f"Typing indicator warning: {_te}")

    set_typing_state(sender_id, True, tenant_id=tid)
    try:
        if voice_disabled_reply:
            reply = voice_disabled_reply
            latency_ms = 0.0
            engine_used = "Text-Only Notice"
        elif media_type in ("image", "document", "video", "sticker") and not has_real_caption:
            bname = tenant.get("business_name") or "Growhaz"
            label_map = {"image": "photo", "document": "document", "video": "video", "sticker": "sticker"}
            file_note = f" ({media_filename})" if media_filename and media_type == "document" else ""
            reply = (
                f"Thank you for sharing your {label_map.get(media_type, media_type)}{file_note}! 📄\n\n"
                f"We have received your file at *{bname}*. "
                "Our team is reviewing it and will update you shortly."
            )
            latency_ms = 0.0
            engine_used = "Growhaz Assistant"
        elif voice_unclear_reply:
            reply = voice_unclear_reply
            latency_ms = 0.0
            engine_used = "Voice Pipeline (Clarification)"
        else:
            prompt_for_ai = (
                f"[Customer attached a {media_type}: {media_filename or 'file'}] {user_text}"
                if (has_real_caption and media_type)
                else user_text
            )
            try:
                dynamic_dna.record_interaction(
                    customer_id=f"{tid}:{sender_id}",
                    action="received_message",
                    target_id="chat_interaction",
                    attributes={"snippet": prompt_for_ai[:60]},
                )
            except Exception:
                pass
            reply, latency_ms, engine_used = await asyncio.to_thread(
                get_ai_reply,
                prompt_for_ai,
                sender_id,
                tenant,
                "meta_whatsapp",
                sender_name,
                is_voice,
            )
    finally:
        set_typing_state(sender_id, False, tenant_id=tid)

    success, send_res = await asyncio.to_thread(
        send_meta_whatsapp_message,
        sender_id,
        reply,
        target_phone_id,
        creds["whatsapp_token"],
    )

    db.save_message(
        phone_number=sender_id,
        sender_name="Support Agent (AI)",
        message=reply,
        direction="outbound",
        channel="meta_whatsapp",
        status="sent" if success else "failed",
        raw_payload=send_res,
        ai_model=engine_used,
        latency_ms=latency_ms,
        tenant_id=tid,
    )


webhook_runtime.webhook_queue.set_handler(_process_meta_webhook_job)


async def _handle_meta_webhook_impl(request: Request, explicit_tenant_id: str = ""):
    ip_ok, retry_after = webhook_runtime.rate_limiter.allow(
        f"webhook_ip:{_client_ip(request)}", max_calls=120, window_sec=60
    )
    if not ip_ok:
        return JSONResponse({"error": f"Rate limit exceeded. Retry in {retry_after}s."}, status_code=429)

    raw_body = await request.body()
    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as e:
        db.save_webhook_log(
            endpoint="/api/webhook",
            method="POST",
            payload=str(e),
            status_code=400,
            tenant_id=explicit_tenant_id or "default",
        )
        return JSONResponse({"status": "invalid json"}, status_code=400)

    # Identify tenant for HMAC signature check
    first_phone_id = ""
    try:
        entries = body.get("entry", [])
        if entries:
            changes = entries[0].get("changes", [])
            if changes:
                first_phone_id = (changes[0].get("value", {}).get("metadata", {}).get("phone_number_id") or "").strip()
    except Exception:
        first_phone_id = ""

    pre_tenant = db.find_tenant_for_webhook(tenant_id=explicit_tenant_id, phone_number_id=first_phone_id)
    pre_tid = pre_tenant.get("tenant_id", "default")
    pre_creds = _resolve_tenant_credentials(pre_tenant)
    sig_required = os.getenv("WEBHOOK_SIGNATURE_REQUIRED", "false").strip().lower() in {"1", "true", "yes"}
    app_secret = pre_creds.get("meta_app_secret", "")

    if app_secret or sig_required:
        sig_hdr = request.headers.get("X-Hub-Signature-256", "")
        if sig_required and not app_secret:
            return JSONResponse({"error": "Webhook signature verification required but META_APP_SECRET is not configured."}, status_code=403)
        sig_ok, sig_reason = webhook_runtime.verify_meta_signature(raw_body, sig_hdr, app_secret)
        if not sig_ok:
            db.save_security_event(pre_tid, "meta_webhook", f"Rejected webhook POST: {sig_reason}", "X-Hub-Signature-256", sig_reason, True)
            db.log_action_audit(pre_tid, _client_ip(request), "webhook_signature_check", "rejected", "high", "", {"reason": sig_reason})
            return JSONResponse({"error": sig_reason}, status_code=403)

    webhook_runtime.webhook_queue.set_handler(_process_meta_webhook_job)
    try:
        entries = body.get("entry", [])
        for entry in entries:
            for change in entry.get("changes", []):
                val = change.get("value", {})
                metadata = val.get("metadata", {})
                incoming_phone_id = (metadata.get("phone_number_id") or "").strip()

                tenant = db.find_tenant_for_webhook(tenant_id=explicit_tenant_id, phone_number_id=incoming_phone_id)
                tid = tenant.get("tenant_id", "default")
                if tid == "default" and incoming_phone_id:
                    os.environ["WHATSAPP_PHONE_NUMBER_ID"] = incoming_phone_id

                db.save_webhook_log(
                    endpoint=f"/api/webhook/{tid}" if explicit_tenant_id else "/api/webhook",
                    method="POST",
                    payload=body,
                    status_code=200,
                    tenant_id=tid,
                )

                # Process Meta delivery status updates (sent / delivered / read / failed)
                for st in val.get("statuses", []) or []:
                    st_wamid = str(st.get("id") or "").strip()
                    st_status = str(st.get("status") or "").strip().lower()
                    if not st_wamid or not st_status:
                        continue
                    err_detail = ""
                    errs = st.get("errors") or []
                    if errs and isinstance(errs, list):
                        e0 = errs[0] if isinstance(errs[0], dict) else {}
                        ecode = e0.get("code")
                        etitle = e0.get("title") or e0.get("message") or ""
                        edetails = (e0.get("error_data") or {}).get("details", "") if isinstance(e0.get("error_data"), dict) else ""
                        err_detail = f"#{ecode}: {etitle}" if ecode is not None else str(etitle)
                        if edetails and edetails not in err_detail:
                            err_detail = f"{err_detail} ({edetails})"
                        if str(ecode) == "131047":
                            err_detail += " — 24h customer window expired; send an Approved Meta Template instead."
                    db.update_message_status_by_wamid(tid, st_wamid, st_status, err_detail)

                contacts = val.get("contacts", [])
                sender_name = contacts[0].get("profile", {}).get("name", "Customer") if contacts else "Customer"

                for msg in val.get("messages", []):
                    msg_type = msg.get("type")
                    if msg_type in ["text", "image", "document", "video", "sticker", "audio"]:
                        sender_id = msg.get("from")
                        if not sender_id:
                            continue

                        event_id = str(msg.get("id") or hashlib.sha256(json.dumps(msg, sort_keys=True).encode()).hexdigest()[:24])
                        if not db.claim_webhook_event(tid, event_id, sender_id):
                            logger.info(f"[Webhook Dedup] Skipping duplicate message event {event_id} for tenant={tid}")
                            continue

                        s_ok, _ = webhook_runtime.rate_limiter.allow(
                            f"wh_sender:{tid}:{sender_id}", max_calls=30, window_sec=60
                        )
                        if not s_ok:
                            db.log_action_audit(tid, sender_id, "webhook_sender_rate_limit", "throttled", "medium", sender_id, {"event_id": event_id})
                            continue

                        await webhook_runtime.webhook_queue.enqueue({
                            "tenant_id": tid,
                            "incoming_phone_id": incoming_phone_id,
                            "sender_name": sender_name,
                            "event_id": event_id,
                            "phone_number": sender_id,
                            "msg": msg,
                        })
    except Exception as err:
        logger.error(f"Error handling Meta WhatsApp webhook: {err}")

    return JSONResponse({"status": "success"}, status_code=200)


@app.get("/api/webhook")
@app.get("/webhook")
async def verify_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    return await _verify_meta_webhook_impl("", hub_mode, hub_verify_token, hub_challenge)


@app.get("/api/webhook/{tenant_id}")
@app.get("/webhook/{tenant_id}")
async def verify_tenant_webhook(
    tenant_id: str,
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    return await _verify_meta_webhook_impl(tenant_id, hub_mode, hub_verify_token, hub_challenge)


@app.post("/api/webhook")
@app.post("/webhook")
async def handle_meta_webhook(request: Request):
    return await _handle_meta_webhook_impl(request, "")


@app.post("/api/webhook/{tenant_id}")
@app.post("/webhook/{tenant_id}")
async def handle_tenant_meta_webhook(tenant_id: str, request: Request):
    return await _handle_meta_webhook_impl(request, tenant_id)


# ====================================================================
# 1B. INSTAGRAM BUSINESS API (OAUTH CALLBACK & WEBHOOKS)
# ====================================================================

def _build_external_base_url(request: Request) -> str:
    """Resolve public https base URL respecting APP_URL or X-Forwarded-Proto on Render."""
    app_url = get_env_var("APP_URL")
    if app_url:
        return app_url.rstrip("/")
    base = str(request.base_url).rstrip("/")
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if fwd_proto == "https" and base.startswith("http://"):
        base = "https://" + base[len("http://"):]
    return base


async def _instagram_oauth_callback_impl(
    request: Request,
    tenant_id: str = "",
    code: str = None,
    state: str = None,
    error: str = None,
    error_description: str = None,
):
    raw_state = str(state or "").strip()
    tid = str(tenant_id or "").strip()
    if not tid and raw_state and re.match(r"^[a-zA-Z0-9_-]{1,64}$", raw_state):
        tid = raw_state
    tid = tid or "default"

    if error:
        err_title = html.escape(str(error))
        err_desc = html.escape(str(error_description or "Authorization was denied or cancelled."))
        return HTMLResponse(
            f"<html><body style='font-family:sans-serif;max-width:560px;margin:60px auto;padding:24px;'>"
            f"<h2 style='color:#be123c;'>Instagram Login Failed</h2>"
            f"<p><strong>{err_title}:</strong> {err_desc}</p>"
            f"<p><a href='/dashboard'>Return to Dashboard</a></p></body></html>",
            status_code=400,
        )

    if not code:
        cb_path = f"/api/instagram/auth/callback/{tenant_id.strip()}" if tenant_id.strip() else "/api/instagram/auth/callback"
        cb_url = f"{_build_external_base_url(request)}{cb_path}"
        return HTMLResponse(
            f"<html><body style='font-family:sans-serif;max-width:580px;margin:60px auto;padding:24px;'>"
            f"<h2 style='color:#0f172a;'>Instagram OAuth Redirect URL Ready</h2>"
            f"<p>Register this exact Redirect URL inside <strong>Meta App &rarr; Instagram API &rarr; Step 1 (Redirect URL)</strong>:</p>"
            f"<code style='display:block;padding:12px;background:#f1f5f9;border-radius:8px;'>{html.escape(cb_url)}</code>"
            f"<p style='margin-top:16px;'><a href='/dashboard'>Back to Growhaz Dashboard</a></p></body></html>",
            status_code=200,
        )

    tenant = db.get_tenant(tid)
    creds = _resolve_tenant_credentials(tenant)
    cb_path = f"/api/instagram/auth/callback/{tenant_id.strip()}" if tenant_id.strip() else "/api/instagram/auth/callback"
    redirect_uri = f"{_build_external_base_url(request)}{cb_path}"

    ok, res = await asyncio.to_thread(
        exchange_instagram_oauth_code,
        code,
        redirect_uri,
        creds.get("instagram_app_id", ""),
        creds.get("instagram_app_secret", ""),
    )
    if not ok:
        err_msg = html.escape(str((res or {}).get("error") or "Token exchange failed."))
        return HTMLResponse(
            f"<html><body style='font-family:sans-serif;max-width:580px;margin:60px auto;padding:24px;'>"
            f"<h2 style='color:#be123c;'>Could Not Complete Instagram Token Exchange</h2>"
            f"<p>{err_msg}</p>"
            f"<p>Verify your <strong>Instagram App ID</strong> &amp; <strong>Instagram App Secret</strong> in Settings and ensure Redirect URL matches <code>{html.escape(redirect_uri)}</code>.</p>"
            f"<p><a href='/dashboard'>Return to Dashboard</a></p></body></html>",
            status_code=400,
        )

    updates = {"instagram_access_token": res.get("access_token", "")}
    if res.get("ig_account_id"):
        updates["instagram_account_id"] = res["ig_account_id"]
    if res.get("username"):
        updates["instagram_username"] = res["username"]
    db.update_tenant_settings(tid, **updates)

    if tid == "default":
        for k, env_k in [
            ("instagram_access_token", "INSTAGRAM_ACCESS_TOKEN"),
            ("instagram_account_id", "INSTAGRAM_ACCOUNT_ID"),
            ("instagram_username", "INSTAGRAM_USERNAME"),
        ]:
            val = updates.get(k, "")
            if val:
                os.environ[env_k] = val
                try:
                    set_key(ENV_PATH, env_k, val)
                except Exception:
                    pass

    uname = html.escape(res.get("username") or "Instagram Business")
    acc_id = html.escape(res.get("ig_account_id") or "")
    return HTMLResponse(
        f"<html><body style='font-family:sans-serif;max-width:560px;margin:60px auto;padding:24px;text-align:center;'>"
        f"<h2 style='color:#059669;'>Instagram Connected Successfully!</h2>"
        f"<p>Connected account: <strong>@{uname}</strong>"
        + (f" (ID: <code>{acc_id}</code>)" if acc_id else "")
        + "</p><p>Long-lived token saved to your workspace. You can now receive &amp; auto-reply to Instagram DMs and Comments.</p>"
        f"<p style='margin-top:24px;'><a href='/dashboard' style='background:#059669;color:#fff;padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:bold;'>Go to Dashboard</a></p>"
        f"</body></html>",
        status_code=200,
    )


async def _verify_instagram_webhook_impl(
    tenant_id: str,
    hub_mode: str,
    hub_verify_token: str,
    hub_challenge: str,
):
    received_token = (hub_verify_token or "").strip().strip('"').strip("'")
    tenant = db.find_tenant_for_instagram_webhook(tenant_id=tenant_id, verify_token=received_token)
    tid = tenant.get("tenant_id", "default")

    candidates = []
    for tok in (
        tenant.get("instagram_verify_token"),
        tenant.get("whatsapp_verify_token"),
        get_env_var("INSTAGRAM_VERIFY_TOKEN", "") if tid == "default" else "",
        get_env_var("WHATSAPP_VERIFY_TOKEN", "") if tid == "default" else "",
    ):
        clean_tok = str(tok or "").strip()
        if clean_tok and clean_tok not in candidates:
            candidates.append(clean_tok)

    is_valid = bool(
        received_token
        and any(webhook_runtime.hmac.compare_digest(received_token, expected) for expected in candidates)
    )
    db.save_webhook_log(
        endpoint=f"/api/instagram/webhook/{tid}" if tenant_id else "/api/instagram/webhook",
        method="GET",
        payload={"hub.mode": hub_mode, "hub.verify_token": "***", "hub.challenge": hub_challenge},
        status_code=200 if (hub_mode == "subscribe" and is_valid) else 403,
        tenant_id=tid,
    )
    if hub_mode == "subscribe" and is_valid:
        return PlainTextResponse(content=str(hub_challenge), status_code=200)
    return PlainTextResponse(content="Forbidden: Instagram webhook verification token mismatch", status_code=403)


async def _handle_instagram_webhook_impl(request: Request, explicit_tenant_id: str = ""):
    ip_ok, retry_after = webhook_runtime.rate_limiter.allow(
        f"wh_ig_ip:{_client_ip(request)}", max_calls=120, window_sec=60
    )
    if not ip_ok:
        return JSONResponse({"error": f"Rate limit exceeded. Retry in {retry_after}s."}, status_code=429)

    raw_body = await request.body()
    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as e:
        db.save_webhook_log(
            endpoint="/api/instagram/webhook",
            method="POST",
            payload=str(e),
            status_code=400,
            tenant_id=explicit_tenant_id or "default",
        )
        return JSONResponse({"status": "invalid json"}, status_code=400)

    entries = body.get("entry", []) or []
    first_ig_id = ""
    try:
        if entries and isinstance(entries[0], dict):
            first_ig_id = str(entries[0].get("id") or "").strip()
    except Exception:
        first_ig_id = ""

    pre_tenant = db.find_tenant_for_instagram_webhook(
        tenant_id=explicit_tenant_id,
        ig_account_id=first_ig_id,
    )
    pre_tid = pre_tenant.get("tenant_id", "default")
    pre_creds = _resolve_tenant_credentials(pre_tenant)
    sig_required = os.getenv("WEBHOOK_SIGNATURE_REQUIRED", "false").strip().lower() in {"1", "true", "yes"}

    candidate_secrets = []
    for sec in (pre_creds.get("instagram_app_secret"), pre_creds.get("meta_app_secret")):
        clean_sec = str(sec or "").strip()
        if clean_sec and clean_sec not in candidate_secrets:
            candidate_secrets.append(clean_sec)

    if candidate_secrets or sig_required:
        sig_hdr = request.headers.get("X-Hub-Signature-256", "")
        if sig_required and not candidate_secrets:
            return JSONResponse({"error": "Webhook signature verification required but App Secret is not configured."}, status_code=403)
        sig_verified = False
        last_reason = "Invalid signature"
        for sec in candidate_secrets:
            ok_sig, reason = webhook_runtime.verify_meta_signature(raw_body, sig_hdr, sec)
            if ok_sig:
                sig_verified = True
                break
            last_reason = reason
        if not sig_verified:
            db.save_security_event(pre_tid, "instagram_webhook", f"Rejected IG webhook POST: {last_reason}", "X-Hub-Signature-256", last_reason, True)
            db.log_action_audit(pre_tid, _client_ip(request), "ig_webhook_signature_check", "rejected", "high", "", {"reason": last_reason})
            return JSONResponse({"error": last_reason}, status_code=403)

    webhook_runtime.webhook_queue.set_handler(_process_meta_webhook_job)
    try:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_id = str(entry.get("id") or "").strip()
            tenant = db.find_tenant_for_instagram_webhook(
                tenant_id=explicit_tenant_id,
                ig_account_id=entry_id,
            )
            tid = tenant.get("tenant_id", "default")
            creds = _resolve_tenant_credentials(tenant)

            db.save_webhook_log(
                endpoint=f"/api/instagram/webhook/{tid}" if explicit_tenant_id else "/api/instagram/webhook",
                method="POST",
                payload=body,
                status_code=200,
                tenant_id=tid,
            )

            self_ids = {s for s in (entry_id, str(creds.get("instagram_account_id") or "").strip()) if s}
            self_username = str(creds.get("instagram_username") or "").strip().lower().lstrip("@")

            # Normalize messaging events + changes[field=messages] (used by Meta dashboard Test events)
            dm_events = list(entry.get("messaging") or [])
            for ch in (entry.get("changes") or []):
                if isinstance(ch, dict) and str(ch.get("field") or "").lower() == "messages":
                    val = ch.get("value")
                    if isinstance(val, dict):
                        dm_events.append(val)

            for m_ev in dm_events:
                if not isinstance(m_ev, dict):
                    continue
                msg_obj = m_ev.get("message")
                if not isinstance(msg_obj, dict) or not msg_obj:
                    continue
                if msg_obj.get("is_echo"):
                    continue
                sender_id = str((m_ev.get("sender") or {}).get("id") or "").strip()
                if not sender_id or sender_id in self_ids:
                    continue

                mid = str(msg_obj.get("mid") or hashlib.sha256(json.dumps(m_ev, sort_keys=True).encode()).hexdigest()[:24])
                ig_key = f"ig:{sender_id}"
                if not db.claim_webhook_event(tid, mid, ig_key):
                    logger.info(f"[IG Webhook Dedup] Skipping duplicate DM event {mid} for tenant={tid}")
                    continue

                s_ok, _ = webhook_runtime.rate_limiter.allow(
                    f"wh_ig_sender:{tid}:{sender_id}", max_calls=30, window_sec=60
                )
                if not s_ok:
                    db.log_action_audit(tid, ig_key, "ig_webhook_sender_rate_limit", "throttled", "medium", ig_key, {"event_id": mid})
                    continue

                await webhook_runtime.webhook_queue.enqueue({
                    "job_type": "instagram_dm",
                    "tenant_id": tid,
                    "entry_id": entry_id,
                    "sender_id": sender_id,
                    "event_id": mid,
                    "phone_number": ig_key,
                    "msg": msg_obj,
                })

            # Handle Instagram post comments (changes[field=comments])
            for ch in (entry.get("changes") or []):
                if not isinstance(ch, dict) or str(ch.get("field") or "").lower() != "comments":
                    continue
                val = ch.get("value") or {}
                if not isinstance(val, dict):
                    continue
                comment_id = str(val.get("id") or "").strip()
                from_obj = val.get("from") or {}
                from_id = str(from_obj.get("id") or "").strip()
                from_username = str(from_obj.get("username") or "").strip()
                if not comment_id:
                    continue
                if (from_id and from_id in self_ids) or (self_username and from_username.lower().lstrip("@") == self_username):
                    continue

                event_id = f"ig_cmt:{comment_id}"
                contact_ref = f"ig:{from_id or comment_id}"
                if not db.claim_webhook_event(tid, event_id, contact_ref):
                    continue

                await webhook_runtime.webhook_queue.enqueue({
                    "job_type": "instagram_comment",
                    "tenant_id": tid,
                    "entry_id": entry_id,
                    "comment_id": comment_id,
                    "from_id": from_id,
                    "from_username": from_username,
                    "text": str(val.get("text") or "").strip(),
                    "event_id": event_id,
                    "phone_number": contact_ref,
                    "raw": ch,
                })
    except Exception as err:
        logger.error(f"Error handling Instagram webhook: {err}")

    return JSONResponse({"status": "success"}, status_code=200)


@app.get("/api/instagram/auth/callback")
async def instagram_oauth_callback(
    request: Request,
    code: str = Query(None),
    state: str = Query(None),
    error: str = Query(None),
    error_description: str = Query(None),
):
    return await _instagram_oauth_callback_impl(request, "", code, state, error, error_description)


@app.get("/api/instagram/auth/callback/{tenant_id}")
async def tenant_instagram_oauth_callback(
    tenant_id: str,
    request: Request,
    code: str = Query(None),
    state: str = Query(None),
    error: str = Query(None),
    error_description: str = Query(None),
):
    return await _instagram_oauth_callback_impl(request, tenant_id, code, state, error, error_description)


@app.get("/api/instagram/webhook")
@app.get("/instagram/webhook")
async def verify_instagram_webhook(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    return await _verify_instagram_webhook_impl("", hub_mode, hub_verify_token, hub_challenge)


@app.get("/api/instagram/webhook/{tenant_id}")
@app.get("/instagram/webhook/{tenant_id}")
async def verify_tenant_instagram_webhook(
    tenant_id: str,
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
):
    return await _verify_instagram_webhook_impl(tenant_id, hub_mode, hub_verify_token, hub_challenge)


@app.post("/api/instagram/webhook")
@app.post("/instagram/webhook")
async def handle_instagram_webhook(request: Request):
    return await _handle_instagram_webhook_impl(request, "")


@app.post("/api/instagram/webhook/{tenant_id}")
@app.post("/instagram/webhook/{tenant_id}")
async def handle_tenant_instagram_webhook(tenant_id: str, request: Request):
    return await _handle_instagram_webhook_impl(request, tenant_id)


@app.post("/api/twilio")
async def handle_twilio_webhook(From: str = Form(None), Body: str = Form(None), ProfileName: str = Form("Customer")):
    user_text = (Body or "").strip()
    sender_id = (From or "unknown").replace("whatsapp:", "")
    tid = "default"
    tenant = db.get_tenant(tid)

    db.save_webhook_log(endpoint="/api/twilio", method="POST", payload={"From": From, "Body": Body, "ProfileName": ProfileName}, tenant_id=tid)

    if not user_text:
        return Response(content='<?xml version="1.0" encoding="UTF-8"?><Response></Response>', media_type="application/xml")

    db.save_message(phone_number=sender_id, sender_name=ProfileName, message=user_text, direction="inbound", channel="twilio", tenant_id=tid)
    if ProfileName and ProfileName.strip().lower() not in {"customer", "user", "unknown"}:
        db.upsert_customer_profile(sender_id, overwrite_existing=False, tenant_id=tid, contact_name=ProfileName.strip(), data_source="twilio")

    bot_active = db.is_bot_enabled_for_contact(sender_id, tenant_id=tid)
    reply = "Your message has been received by our support team."
    engine_used = "Support Desk"
    latency_ms = 0.0

    if bot_active:
        set_typing_state(sender_id, True, tenant_id=tid)
        try:
            reply, latency_ms, engine_used = await asyncio.to_thread(get_ai_reply, user_text, sender_id, tenant)
        finally:
            set_typing_state(sender_id, False, tenant_id=tid)

    db.save_message(phone_number=sender_id, sender_name="Support Agent (AI)", message=reply, direction="outbound", channel="twilio", status="sent", ai_model=engine_used, latency_ms=latency_ms, tenant_id=tid)

    escaped = reply.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")
    return Response(content=f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{escaped}</Message></Response>', media_type="application/xml")


# ====================================================================
# 2. TENANT DASHBOARD DATA, KNOWLEDGE GRAPH, SECURITY, & ACTIONS
# ====================================================================

@app.get("/api/dashboard/stats")
async def get_dashboard_stats(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)
    stats = db.get_stats(tenant_id=tid)
    sarvam_ok = bool(creds["sarvam_api_key"] and not creds["sarvam_api_key"].startswith(("sk_your", "sarvam_your")))
    deepseek_ok = bool(creds["deepseek_api_key"] and not creds["deepseek_api_key"].startswith("sk_your"))
    groq_ok = bool(creds["groq_api_key"] and not creds["groq_api_key"].startswith("gsk_your"))
    pref = creds.get("default_ai_provider") or "auto"
    active_engine = "Growhaz Smart Agent"
    candidates = {
        "sarvam": (sarvam_ok, f"Sarvam AI ({creds['sarvam_model']})"),
        "deepseek": (deepseek_ok, f"DeepSeek ({creds['deepseek_model']})"),
        "groq": (groq_ok, f"Groq ({creds['groq_model']})"),
    }
    order = ["sarvam", "deepseek", "groq"] if pref in ("auto", "sarvam") else ([pref] + [p for p in ("sarvam", "deepseek", "groq") if p != pref])
    for p in order:
        ok, label = candidates.get(p, (False, ""))
        if ok:
            active_engine = label
            break

    stats["sarvam_configured"] = sarvam_ok
    stats["sarvam_model"] = creds["sarvam_model"]
    stats["default_ai_provider"] = pref
    stats["deepseek_configured"] = deepseek_ok
    stats["deepseek_model"] = creds["deepseek_model"]
    stats["groq_configured"] = groq_ok
    stats["groq_model"] = creds["groq_model"]
    stats["ai_services_ready"] = bool(sarvam_ok or deepseek_ok or groq_ok)
    stats["active_ai_engine"] = active_engine
    stats["meta_configured"] = bool(creds["whatsapp_token"] and creds["whatsapp_phone_number_id"])
    stats["instagram_configured"] = bool(creds["instagram_access_token"])
    stats["openrouter_guard_configured"] = bool(creds["openrouter_api_key"])
    stats["openrouter_guard_model"] = creds["openrouter_guard_model"]
    stats["neo4j"] = neo4j_store.get_status(tenant_id=tid)
    return JSONResponse(stats)


@app.get("/api/dashboard/conversations")
async def get_conversations(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    convs = db.get_conversations(tenant_id=tid)
    for c in convs:
        c["is_typing"] = is_chat_typing(c.get("phone_number", ""), tenant_id=tid)
    return JSONResponse({"conversations": convs})


@app.get("/api/dashboard/messages")
async def get_messages(request: Request, phone: str = Query(None), limit: int = Query(200)):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    messages = db.get_messages(phone_number=phone, limit=limit, tenant_id=tid)
    bot_enabled = db.is_bot_enabled_for_contact(phone, tenant_id=tid) if phone else True
    is_typing = is_chat_typing(phone, tenant_id=tid) if phone else False
    profile = db.get_customer_profile(phone, tenant_id=tid) if phone else None
    return JSONResponse({
        "messages": messages,
        "phone": phone,
        "bot_enabled": bot_enabled,
        "is_typing": is_typing,
        "customer_profile": profile,
    })


@app.get("/api/dashboard/dna/{phone}")
async def get_customer_dna(phone: str, request: Request):
    """Retrieves customer's dynamic DNA predictions, Neo4j subgraph, and relational bonds."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    try:
        clean_phone = phone.strip()
        scoped_id = f"{tid}:{clean_phone}"
        pred = dynamic_dna.predict_customer_behavior(scoped_id)
        facts = dynamic_dna.decode_customer_facts(scoped_id)
        neo_sub = await asyncio.to_thread(neo4j_store.get_customer_subgraph, tid, clean_phone)

        rels_data = []
        if dynamic_dna.system:
            rels = dynamic_dna.system.relation_registry.retrieve_relations(subject_id=scoped_id)
            for r in rels:
                rels_data.append({
                    "id": r.id,
                    "subject": r.subject_id,
                    "relation_type": r.relation_type,
                    "object": r.object_id,
                    "confidence": r.confidence,
                    "strength": r.strength,
                    "timestamp": r.timestamp,
                })

        return JSONResponse({
            "success": True,
            "dna": {"prediction": pred, "facts": facts, "relations": rels_data},
            "neo4j_graph": neo_sub,
        })
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@app.get("/api/dashboard/graph/status")
async def get_graph_status(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    neo_status = await asyncio.to_thread(neo4j_store.get_status, tid)
    dna_atoms = dynamic_dna.system.dna_registry.count() if dynamic_dna.system else 0
    dna_assemblies = dynamic_dna.system.assembly_engine.count() if dynamic_dna.system else 0
    return JSONResponse({
        "success": True,
        "neo4j": neo_status,
        "dna_memory": {"atoms": dna_atoms, "assemblies": dna_assemblies},
    })


@app.get("/api/dashboard/graph/customer/{phone}")
async def get_graph_customer(phone: str, request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    sub = await asyncio.to_thread(neo4j_store.get_customer_subgraph, tid, phone)
    profile = db.get_customer_profile(phone, tenant_id=tid)
    return JSONResponse({"success": True, "profile": profile, "graph": sub})


@app.post("/api/dashboard/graph/query")
async def query_graph(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    data = await request.json()
    query = (data.get("query") or "").strip()
    res = await asyncio.to_thread(neo4j_store.query_tenant_graph, tid, query, 35)
    dna_hits = dynamic_dna.search_related_concepts(query, top_k=5) if query else []
    return JSONResponse({"success": True, "neo4j": res, "dna_matches": dna_hits})


@app.get("/api/dashboard/security-events")
async def list_security_events(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)
    events = db.get_security_events(tenant_id=tid, limit=30)
    return JSONResponse({
        "success": True,
        "openrouter_configured": bool(creds["openrouter_api_key"]),
        "guard_model": creds["openrouter_guard_model"],
        "events": events,
    })


@app.get("/api/dashboard/audit-logs")
async def list_audit_logs(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    audits = db.get_action_audits(tenant_id=tenant["tenant_id"], limit=50)
    return JSONResponse({"success": True, "audits": audits})


@app.get("/api/dashboard/dead-letters")
async def list_dead_letters(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    jobs = db.get_dead_letter_jobs(tenant_id=tenant["tenant_id"], limit=30)
    return JSONResponse({"success": True, "jobs": jobs, "queue": webhook_runtime.webhook_queue.get_stats()})


@app.post("/api/dashboard/test-guard")
async def test_prompt_guard(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)
    data = await request.json()
    text = (data.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "Text to inspect is required."}, status_code=400)

    res = await asyncio.to_thread(
        security_guard.evaluate_user_input,
        text,
        creds["openrouter_api_key"],
        creds["openrouter_guard_model"],
    )
    if res.get("blocked"):
        db.save_security_event(tid, "security_tester", text, res.get("detector", "Guard"), res.get("reason", ""), True)
    return JSONResponse({"success": True, **res})


@app.get("/api/dashboard/templates")
async def get_templates(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    return JSONResponse({"templates": db.get_templates(tenant_id=tenant["tenant_id"])})


@app.post("/api/dashboard/templates")
async def add_template(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    title = (data.get("title") or "Custom Template").strip()
    category = (data.get("category") or "General").strip()
    content = (data.get("content") or "").strip()
    shortcut = (data.get("shortcut") or "").strip()

    t_id = db.save_template(
        title=title,
        category=category,
        content=content,
        shortcut=shortcut,
        tenant_id=tenant["tenant_id"],
    )

    meta_submission = None
    if bool(data.get("submit_to_meta", False)):
        creds = _resolve_tenant_credentials(tenant)
        waba_id = await _resolve_or_discover_waba_id(tenant, creds)
        if not creds.get("whatsapp_token") or not waba_id:
            meta_submission = {
                "ok": False,
                "error": "Meta Access Token or WABA ID not configured. Configure in Settings first.",
            }
        else:
            meta_ok, meta_res = await asyncio.to_thread(
                create_meta_template,
                waba_id,
                creds["whatsapp_token"],
                title,
                data.get("meta_category", "UTILITY"),
                data.get("meta_language", "en_US"),
                content,
                data.get("header_text", ""),
                data.get("footer_text", ""),
            )
            if not meta_ok:
                alt_waba, enriched_err = await _recover_waba_on_error(tenant, creds, waba_id, str(meta_res))
                if alt_waba:
                    waba_id = alt_waba
                    meta_ok, meta_res = await asyncio.to_thread(
                        create_meta_template,
                        waba_id,
                        creds["whatsapp_token"],
                        title,
                        data.get("meta_category", "UTILITY"),
                        data.get("meta_language", "en_US"),
                        content,
                        data.get("header_text", ""),
                        data.get("footer_text", ""),
                    )
                else:
                    meta_res = enriched_err
            meta_submission = {
                "ok": meta_ok,
                "result": meta_res if meta_ok else None,
                "error": "" if meta_ok else str(meta_res),
            }

    return JSONResponse({"success": bool(t_id), "id": t_id, "meta_submission": meta_submission})


@app.delete("/api/dashboard/templates")
async def delete_template(request: Request, id: int = Query(...)):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    success = db.delete_template(id, tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success})


@app.get("/api/dashboard/meta-templates")
async def get_meta_templates_endpoint(request: Request):
    """Fetch official WhatsApp templates directly from Meta Graph API for this tenant's WABA."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    creds = _resolve_tenant_credentials(tenant)
    if not creds.get("whatsapp_token"):
        return JSONResponse({
            "success": False,
            "waba_id": creds.get("whatsapp_waba_id", ""),
            "templates": [],
            "error": "Connect your Meta WhatsApp Access Token in Settings to manage official Meta templates.",
        })

    waba_id = await _resolve_or_discover_waba_id(tenant, creds)
    if not waba_id:
        return JSONResponse({
            "success": False,
            "waba_id": "",
            "templates": [],
            "error": "WhatsApp Business Account ID (WABA ID) could not be auto-detected. Please enter your WABA ID in Settings → Meta WhatsApp Cloud API.",
        })

    ok, result = await asyncio.to_thread(fetch_meta_templates, waba_id, creds["whatsapp_token"])
    if not ok:
        alt_waba, enriched_err = await _recover_waba_on_error(tenant, creds, waba_id, str(result))
        if alt_waba:
            waba_id = alt_waba
            ok, result = await asyncio.to_thread(fetch_meta_templates, waba_id, creds["whatsapp_token"])
        else:
            result = enriched_err

    return JSONResponse({
        "success": ok,
        "waba_id": waba_id,
        "templates": result if ok else [],
        "error": "" if ok else str(result),
    })


@app.post("/api/dashboard/meta-templates")
async def create_meta_template_endpoint(request: Request):
    """Create and submit a new official WhatsApp template to Meta Graph API for approval."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    creds = _resolve_tenant_credentials(tenant)
    data = await request.json()

    name = (data.get("name") or data.get("title") or "").strip()
    body_text = (data.get("body_text") or data.get("content") or "").strip()
    category = (data.get("category") or "UTILITY").strip().upper()
    language = (data.get("language") or "en_US").strip() or "en_US"
    header_text = (data.get("header_text") or "").strip()
    footer_text = (data.get("footer_text") or "").strip()
    save_local = bool(data.get("save_local", True))

    if not name or not body_text:
        return JSONResponse({"success": False, "error": "Template name and body text are required."}, status_code=400)
    if not creds.get("whatsapp_token"):
        return JSONResponse({"success": False, "error": "Meta WhatsApp Access Token is not configured in Settings."}, status_code=400)

    waba_id = await _resolve_or_discover_waba_id(tenant, creds)
    if not waba_id:
        return JSONResponse({
            "success": False,
            "error": "WhatsApp Business Account ID (WABA ID) is required. Set it in Settings → Meta WhatsApp Cloud API.",
        }, status_code=400)

    ok, result = await asyncio.to_thread(
        create_meta_template,
        waba_id,
        creds["whatsapp_token"],
        name,
        category,
        language,
        body_text,
        header_text,
        footer_text,
    )
    if not ok:
        alt_waba, enriched_err = await _recover_waba_on_error(tenant, creds, waba_id, str(result))
        if alt_waba:
            waba_id = alt_waba
            ok, result = await asyncio.to_thread(
                create_meta_template,
                waba_id,
                creds["whatsapp_token"],
                name,
                category,
                language,
                body_text,
                header_text,
                footer_text,
            )
            if not ok:
                _, result = await _recover_waba_on_error(tenant, creds, waba_id, str(result))
        else:
            result = enriched_err

    if not ok:
        return JSONResponse({"success": False, "error": str(result)}, status_code=400)

    local_id = None
    if save_local:
        local_id = db.save_template(
            title=name,
            category=category.title(),
            content=body_text,
            shortcut="",
            tenant_id=tenant["tenant_id"],
        )

    return JSONResponse({
        "success": True,
        "waba_id": waba_id,
        "template": result,
        "local_template_id": local_id,
        "message": f"Submitted '{result.get('name')}' to Meta for approval!",
    })


@app.delete("/api/dashboard/meta-templates")
async def delete_meta_template_endpoint(request: Request, name: str = Query(...)):
    """Delete an official Meta template by name."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    creds = _resolve_tenant_credentials(tenant)
    waba_id = await _resolve_or_discover_waba_id(tenant, creds)
    if not creds.get("whatsapp_token") or not waba_id:
        return JSONResponse({"success": False, "error": "Meta Access Token or WABA ID not configured."}, status_code=400)

    ok, result = await asyncio.to_thread(delete_meta_template, waba_id, creds["whatsapp_token"], name)
    if not ok:
        alt_waba, enriched_err = await _recover_waba_on_error(tenant, creds, waba_id, str(result))
        if alt_waba:
            waba_id = alt_waba
            ok, result = await asyncio.to_thread(delete_meta_template, waba_id, creds["whatsapp_token"], name)
        else:
            result = enriched_err

    if not ok:
        return JSONResponse({"success": False, "error": str(result)}, status_code=400)
    return JSONResponse({"success": True, "message": f"Deleted Meta template '{name}'."})


@app.post("/api/dashboard/contact/bot-toggle")
async def toggle_contact_bot(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    phone = data.get("phone", "")
    enabled = bool(data.get("enabled", True))
    success = db.set_bot_enabled_for_contact(phone, enabled, tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success, "phone": phone, "bot_enabled": enabled})


@app.get("/api/dashboard/bookings")
async def get_bookings(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    return JSONResponse({"bookings": db.get_bookings(tenant_id=tenant["tenant_id"])})


@app.post("/api/dashboard/bookings/update")
async def update_booking(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    success = db.update_booking_status(data.get("id"), data.get("status"), tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success})


@app.post("/api/dashboard/bookings/add")
async def add_booking(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    b_id = db.add_manual_booking(
        phone_number=data.get("phone", ""),
        customer_name=data.get("name", "Customer"),
        service=data.get("service", "General Support"),
        date_time=data.get("date_time", "Pending Schedule"),
        status=data.get("status", "confirmed"),
        notes=data.get("notes", ""),
        tenant_id=tenant["tenant_id"],
    )
    return JSONResponse({"success": bool(b_id), "id": b_id})


@app.post("/api/dashboard/trigger-ai-reply")
async def trigger_ai_reply(request: Request):
    """Force generate an AI bot reply to a specific customer's latest message."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    data = await request.json()
    phone = (data.get("phone") or "").strip()
    prompt = (data.get("prompt") or "").strip()

    if not prompt and phone:
        msgs = db.get_messages(phone_number=phone, limit=5, tenant_id=tid)
        inbounds = [m for m in msgs if m["direction"] == "inbound"]
        if inbounds:
            prompt = inbounds[-1]["message"]

    if not prompt:
        prompt = "Hello! How can customer support help me today?"

    set_typing_state(phone, True, tenant_id=tid)
    try:
        reply, latency_ms, engine_used = await asyncio.to_thread(get_ai_reply, prompt, phone, tenant)
    finally:
        set_typing_state(phone, False, tenant_id=tid)

    msg_id = None
    if phone:
        msg_id = db.save_message(
            phone_number=phone,
            sender_name="Support Agent (AI)",
            message=reply,
            direction="outbound",
            channel="meta_whatsapp",
            status="sent",
            ai_model=engine_used,
            latency_ms=latency_ms,
            tenant_id=tid,
        )

    return JSONResponse({
        "success": True,
        "message_id": msg_id,
        "reply": reply,
        "engine": engine_used,
        "latency_ms": latency_ms,
    })


@app.post("/api/dashboard/send")
async def send_dashboard_reply(request: Request):
    """Send or simulate a dashboard message (enforcing 3 free demos + 24h billing window)."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    ok_rate, retry_sec = webhook_runtime.rate_limiter.allow(f"dash_send:{tid}", max_calls=60, window_sec=60)
    if not ok_rate:
        return JSONResponse({"error": f"Send rate limit exceeded. Retry in {retry_sec}s."}, status_code=429)
    creds = _resolve_tenant_credentials(tenant)

    data = await request.json()
    phone = (data.get("phone") or "+14155550199").strip()
    customer_name = (data.get("name") or "Customer").strip()
    msg_input = (data.get("message") or "").strip()
    role = data.get("role", "customer")
    send_via_meta = bool(data.get("send_via_meta", False))

    if not phone or not msg_input:
        return JSONResponse({"error": "Phone number and message text are required."}, status_code=400)

    is_instagram = phone.lower().startswith("ig:")
    if is_instagram:
        is_demo_channel = not (send_via_meta and creds.get("instagram_access_token"))
    else:
        is_demo_channel = not (send_via_meta and creds["whatsapp_token"] and creds["whatsapp_phone_number_id"])
    bill = await asyncio.to_thread(
        auth_billing.charge_and_open_window,
        tenant,
        phone,
        tenant.get("access_token", ""),
        is_demo_channel=is_demo_channel,
    )
    if not bill.get("allowed"):
        return JSONResponse(bill, status_code=402)

    # Case 1: Customer Simulator turn
    if role == "customer":
        inbound_id = db.save_message(
            phone_number=phone,
            sender_name=customer_name,
            message=msg_input,
            direction="inbound",
            channel="simulator",
            status="received",
            tenant_id=tid,
        )
        if customer_name and customer_name.lower() not in {"customer", "user", "unknown"}:
            db.upsert_customer_profile(phone, overwrite_existing=False, tenant_id=tid, contact_name=customer_name, data_source="simulator")

        bot_active = db.is_bot_enabled_for_contact(phone, tenant_id=tid)
        ai_reply = ""
        latency_ms = 0.0
        engine_used = ""
        outbound_id = None

        if bot_active:
            set_typing_state(phone, True, tenant_id=tid)
            try:
                ai_reply, latency_ms, engine_used = await asyncio.to_thread(get_ai_reply, msg_input, phone, tenant)
            finally:
                set_typing_state(phone, False, tenant_id=tid)

            outbound_id = db.save_message(
                phone_number=phone,
                sender_name="Support Agent (AI)",
                message=ai_reply,
                direction="outbound",
                channel="simulator",
                status="sent",
                ai_model=engine_used,
                latency_ms=latency_ms,
                tenant_id=tid,
            )

        return JSONResponse({
            "success": True,
            "inbound_id": inbound_id,
            "outbound_id": outbound_id,
            "customer_message": msg_input,
            "ai_reply": ai_reply,
            "engine": engine_used,
            "latency_ms": latency_ms,
            "billing": bill,
        })

    # Case 2: Agent or AI Reply
    if role == "ai":
        set_typing_state(phone, True, tenant_id=tid)
        try:
            reply_body, latency_ms, engine_used = await asyncio.to_thread(get_ai_reply, msg_input, phone, tenant)
        finally:
            set_typing_state(phone, False, tenant_id=tid)
        sender_name = "Support Agent (AI)"
    else:
        reply_body = render_template_placeholders(msg_input, phone=phone, explicit_name=customer_name, tenant_id=tid)
        latency_ms = 0.0
        engine_used = None
        sender_name = tenant.get("business_name") or "Growhaz Support"
        if bool(data.get("pause_bot", False)):
            db.set_bot_enabled_for_contact(phone, False, tenant_id=tid)

    status = "sent"
    meta_payload = {}
    if send_via_meta:
        if is_instagram:
            success, ig_res = await asyncio.to_thread(
                send_instagram_dm,
                phone,
                reply_body,
                creds.get("instagram_access_token", ""),
                creds.get("instagram_account_id", "") or "me",
            )
            status = "sent" if success else "failed"
            meta_payload = {"instagram_api_response": ig_res}
        else:
            success, meta_res = await asyncio.to_thread(
                send_meta_whatsapp_message,
                phone,
                reply_body,
                creds["whatsapp_phone_number_id"],
                creds["whatsapp_token"],
            )
            status = "sent" if success else "failed"
            meta_payload = {"meta_api_response": meta_res}

    out_channel = "instagram" if is_instagram else ("manual_admin" if role != "ai" else "meta_whatsapp")
    msg_id = db.save_message(
        phone_number=phone,
        sender_name=sender_name,
        message=reply_body,
        direction="outbound",
        channel=out_channel,
        status=status,
        raw_payload=meta_payload,
        ai_model=engine_used,
        latency_ms=latency_ms,
        tenant_id=tid,
    )

    return JSONResponse({
        "success": True,
        "message_id": msg_id,
        "phone": phone,
        "message": reply_body,
        "engine": engine_used,
        "status": status,
        "latency_ms": latency_ms,
        "billing": bill,
    })


_INLINE_MIME_EXT_MAP = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".3gp": "video/3gpp",
    ".mov": "video/quicktime",
    ".ogg": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
}


def _infer_media_mime_and_name(fpath: str, orig_filename: str = "", explicit_mime: str = "") -> tuple[str, str]:
    """Infer an accurate Content-Type & display filename so PDFs/docs/images preview inline."""
    base_name = os.path.basename(orig_filename or "") or os.path.basename(fpath)
    mime = str(explicit_mime or "").split(";")[0].strip().lower()
    if mime in ("", "application/octet-stream", "binary/octet-stream"):
        mime = ""
    for candidate in (orig_filename, fpath):
        if mime:
            break
        if candidate:
            ext = os.path.splitext(str(candidate).strip())[1].lower()
            if ext and ext != ".bin":
                mime = _INLINE_MIME_EXT_MAP.get(ext) or (mimetypes.guess_type(f"file{ext}")[0] or "")
    return (mime or "application/octet-stream"), base_name


def _resolve_media_token_and_filename(media_id: str, request: Request) -> tuple[str, str]:
    """Resolve Meta token + original filename from auth header or owning message row (<img>/<iframe> lack headers)."""
    token = ""
    orig_filename = ""
    try:
        tenant = auth_billing.resolve_tenant_from_request(request, False)
        if tenant:
            token = _resolve_tenant_credentials(tenant).get("whatsapp_token", "")
    except Exception:
        token = ""

    media_info = db.find_media_message_info(media_id)
    if media_info:
        orig_filename = str(media_info.get("media_filename") or "").strip()
        if not token and media_info.get("tenant_id"):
            msg_tenant = db.get_tenant(media_info["tenant_id"])
            if msg_tenant:
                token = _resolve_tenant_credentials(msg_tenant).get("whatsapp_token", "")

    if not token:
        token = get_env_var("WHATSAPP_TOKEN")
    if not token:
        token = db.find_any_whatsapp_token()
    return token, orig_filename


@app.get("/api/media/{media_id}")
async def proxy_meta_media(media_id: str, request: Request, download: bool = False):
    """Serve cached uploaded media inline (or ?download=1), re-fetching from Meta Graph API if wiped."""
    clean_id = str(media_id or "").strip()
    if not re.match(r"^[a-zA-Z0-9_-]{3,80}$", clean_id):
        raise HTTPException(status_code=400, detail="Invalid media ID")

    disp_type = "attachment" if download else "inline"
    token, orig_filename = await asyncio.to_thread(_resolve_media_token_and_filename, clean_id, request)

    # 1. Serve from local cache if present
    try:
        for fn in os.listdir(UPLOAD_DIR):
            if fn.startswith(f"wa_{clean_id}.") or fn == f"wa_{clean_id}":
                fpath = os.path.join(UPLOAD_DIR, fn)
                if os.path.isfile(fpath):
                    mime, disp_name = _infer_media_mime_and_name(fpath, orig_filename)
                    return FileResponse(fpath, media_type=mime, filename=disp_name, content_disposition_type=disp_type)
    except Exception:
        pass

    # 2. Re-download from Meta Graph API on cache miss (e.g., Render restart)
    if not token:
        raise HTTPException(status_code=404, detail="Media file unavailable and Meta token not configured")

    orig_ext = os.path.splitext(orig_filename)[1].lower() if orig_filename else ""
    default_ext = orig_ext if re.match(r"^\.[a-z0-9]{1,8}$", orig_ext) else ".bin"
    _, fname, mime_type = await asyncio.to_thread(download_meta_media, clean_id, default_ext, token, orig_filename)
    if fname:
        fpath = os.path.join(UPLOAD_DIR, fname)
        if os.path.isfile(fpath):
            mime, disp_name = _infer_media_mime_and_name(fpath, orig_filename, mime_type or "")
            return FileResponse(fpath, media_type=mime, filename=disp_name, content_disposition_type=disp_type)

    raise HTTPException(status_code=404, detail="Media not found or expired on Meta servers")


@app.get("/uploads/{filename}")
async def serve_upload_or_recover(filename: str, request: Request, download: bool = False):
    """Serve uploaded or received media file inline (or ?download=1), transparently re-fetching wa_{media_id}."""
    if not filename or ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    safe_name = os.path.basename(filename)
    disp_type = "attachment" if download else "inline"
    m = re.match(r"^wa_([a-zA-Z0-9_-]{3,80})(?:\.[a-z0-9]{1,8})?$", safe_name)
    fpath = os.path.join(UPLOAD_DIR, safe_name)
    if os.path.isfile(fpath):
        orig_name = ""
        if m and safe_name.endswith(".bin"):
            info = await asyncio.to_thread(db.find_media_message_info, m.group(1))
            orig_name = str((info or {}).get("media_filename") or "").strip()
        mime, disp_name = _infer_media_mime_and_name(fpath, orig_name)
        return FileResponse(fpath, media_type=mime, filename=disp_name, content_disposition_type=disp_type)

    if m:
        return await proxy_meta_media(m.group(1), request, download=download)

    raise HTTPException(status_code=404, detail="File not found")


@app.post("/api/dashboard/send-media")
async def send_dashboard_media(
    request: Request,
    phone: str = Form(...),
    caption: str = Form(""),
    media_type: str = Form("image"),
    send_via_meta: bool = Form(True),
    file: UploadFile = File(None),
    media_url: str = Form(None),
):
    """Send photo, video, or document to customer from dashboard."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)

    phone = (phone or "").strip()
    caption = (caption or "").strip()
    media_type = (media_type or "image").strip().lower()
    if media_type not in ("image", "document", "video"):
        media_type = "document"
    if not phone:
        return JSONResponse({"error": "Phone number is required"}, status_code=400)

    meta_configured = bool(creds["whatsapp_token"] and creds["whatsapp_phone_number_id"])
    if send_via_meta and not meta_configured:
        return JSONResponse(
            {"error": "Meta WhatsApp Token or Phone Number ID is not configured. Configure in Settings or uncheck 'Send to WhatsApp Customer'."},
            status_code=400,
        )

    filename = ""
    saved_url = media_url or ""
    mime_type = "application/octet-stream"
    meta_id = None
    meta_payload = {}
    status = "sent"
    meta_error = ""

    if file and file.filename:
        filename = os.path.basename(file.filename)
        mime_type = (file.content_type or "").strip() or (
            "image/jpeg" if media_type == "image" else ("video/mp4" if media_type == "video" else "application/pdf")
        )
        if mime_type.startswith("video/"):
            media_type = "video"
        elif mime_type.startswith("image/") and media_type != "document":
            media_type = "image"

        contents = await file.read()
        if len(contents) > 16 * 1024 * 1024:
            return JSONResponse({"error": "File exceeds WhatsApp 16 MB upload limit."}, status_code=400)

        safe_base = re.sub(r"[^a-zA-Z0-9._-]", "_", filename)
        clean_fname = f"{int(time.time())}_{safe_base}"
        local_path = os.path.join(UPLOAD_DIR, clean_fname)
        with open(local_path, "wb") as f:
            f.write(contents)
        saved_url = f"/uploads/{clean_fname}"

        if send_via_meta:
            meta_id = await asyncio.to_thread(
                upload_meta_media,
                contents,
                filename,
                mime_type,
                creds["whatsapp_phone_number_id"],
                creds["whatsapp_token"],
            )
            if not meta_id and not (media_url and str(media_url).startswith("http")):
                return JSONResponse(
                    {"error": "Failed to upload file to Meta WhatsApp Media API. Verify file format/size and Meta Access Token."},
                    status_code=400,
                )

    if not saved_url and not meta_id:
        return JSONResponse({"error": "Please provide a file or media URL"}, status_code=400)

    is_demo_channel = not (send_via_meta and meta_configured)
    bill = await asyncio.to_thread(auth_billing.charge_and_open_window, tenant, phone, tenant.get("access_token", ""), is_demo_channel)
    if not bill.get("allowed"):
        return JSONResponse(bill, status_code=402)

    if send_via_meta:
        default_name = "video.mp4" if media_type == "video" else ("document.pdf" if media_type == "document" else "image.jpg")
        success, meta_res = await asyncio.to_thread(
            send_meta_whatsapp_media,
            recipient_number=phone,
            media_type=media_type,
            media_id=meta_id,
            media_link=saved_url if not meta_id and saved_url.startswith("http") else None,
            caption=caption,
            filename=filename or default_name,
            phone_id=creds["whatsapp_phone_number_id"],
            token=creds["whatsapp_token"],
        )
        status = "sent" if success else "failed"
        if not success:
            meta_error = parse_meta_error(meta_res)
        meta_payload = {"meta_api_response": meta_res}
    else:
        status = "simulated"

    fallback_label = "🎬 Video" if media_type == "video" else ("📷 Photo" if media_type == "image" else f"📄 Document: {filename or 'File'}")
    display_msg = caption if caption else fallback_label
    msg_id = db.save_message(
        phone_number=phone,
        sender_name=tenant.get("business_name") or "Growhaz Support",
        message=display_msg,
        direction="outbound",
        channel="manual_admin" if send_via_meta else "simulator",
        status=status,
        raw_payload=meta_payload,
        media_type=media_type,
        media_url=saved_url,
        media_filename=filename,
        tenant_id=tid,
    )

    return JSONResponse({
        "success": status != "failed",
        "message_id": msg_id,
        "phone": phone,
        "media_type": media_type,
        "media_url": saved_url,
        "media_filename": filename,
        "caption": caption,
        "status": status,
        "meta_error": meta_error,
        "billing": bill,
    })


@app.post("/api/dashboard/simulate-inbound")
async def simulate_inbound(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    data = await request.json()
    phone = (data.get("phone") or "+14155550199").strip()
    name = (data.get("name") or "Sarah Jenkins").strip()
    user_msg = (data.get("message") or "Hi! I need help with a website security scan.").strip()
    auto_reply = data.get("auto_reply", True)

    bill = await asyncio.to_thread(auth_billing.charge_and_open_window, tenant, phone, tenant.get("access_token", ""), is_demo_channel=True)
    if not bill.get("allowed"):
        return JSONResponse(bill, status_code=402)

    in_id = db.save_message(
        phone_number=phone,
        sender_name=name,
        message=user_msg,
        direction="inbound",
        channel="simulator",
        status="received",
        tenant_id=tid,
    )
    if name and name.lower() not in {"customer", "user", "unknown"}:
        db.upsert_customer_profile(phone, overwrite_existing=False, tenant_id=tid, contact_name=name, data_source="simulator")

    out_id = None
    ai_reply = ""
    latency_ms = 0.0
    engine_used = ""

    bot_active = db.is_bot_enabled_for_contact(phone, tenant_id=tid)
    if auto_reply and bot_active:
        set_typing_state(phone, True, tenant_id=tid)
        try:
            ai_reply, latency_ms, engine_used = await asyncio.to_thread(get_ai_reply, user_msg, phone, tenant)
        finally:
            set_typing_state(phone, False, tenant_id=tid)

        out_id = db.save_message(
            phone_number=phone,
            sender_name="Support Agent (AI)",
            message=ai_reply,
            direction="outbound",
            channel="simulator",
            status="sent",
            ai_model=engine_used,
            latency_ms=latency_ms,
            tenant_id=tid,
        )

    return JSONResponse({
        "success": True,
        "inbound_id": in_id,
        "outbound_id": out_id,
        "phone": phone,
        "user_message": user_msg,
        "ai_reply": ai_reply,
        "engine": engine_used,
        "latency_ms": latency_ms,
        "billing": bill,
    })


@app.post("/api/dashboard/test-ai")
async def test_ai_endpoint(request: Request):
    """Test AI bot reply (including OpenRouter security guard & Neo4j graph)."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    creds = _resolve_tenant_credentials(tenant)
    data = await request.json()
    prompt = data.get("prompt", "Hello, what services does Growhaz provide?")
    phone = (data.get("phone") or "").strip()
    reply, latency_ms, engine_used = await asyncio.to_thread(get_ai_reply, prompt, phone, tenant)
    return JSONResponse({
        "prompt": prompt,
        "reply": reply,
        "engine": engine_used,
        "latency_ms": latency_ms,
        "deepseek_configured": bool(creds["deepseek_api_key"] and not creds["deepseek_api_key"].startswith("sk_your")),
        "groq_configured": bool(creds["groq_api_key"] and not creds["groq_api_key"].startswith("gsk_your")),
    })


@app.get("/api/dashboard/settings")
async def get_settings(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    is_admin = bool(tenant.get("is_admin"))

    def _mask(k: str) -> str:
        val = (k or "").strip()
        if not val:
            return ""
        return (val[:4] + "..." + val[-4:]) if len(val) > 8 else "Configured"

    own_sarvam = (tenant.get("sarvam_api_key") or "").strip()
    own_ds = (tenant.get("deepseek_api_key") or "").strip()
    own_groq = (tenant.get("groq_api_key") or "").strip()
    own_wa = (tenant.get("whatsapp_token") or "").strip()
    own_or = (tenant.get("openrouter_api_key") or "").strip()
    own_app_sec = (tenant.get("meta_app_secret") or "").strip()
    own_ig_tok = (tenant.get("instagram_access_token") or "").strip()
    own_ig_sec = (tenant.get("instagram_app_secret") or "").strip()

    if is_admin:
        own_sarvam = own_sarvam or get_env_var("SARVAM_API_KEY")
        own_ds = own_ds or get_env_var("DEEPSEEK_API_KEY")
        own_groq = own_groq or get_env_var("GROQ_API_KEY")
        own_wa = own_wa or get_env_var("WHATSAPP_TOKEN")
        own_or = own_or or get_env_var("OPENROUTER_API_KEY")
        own_app_sec = own_app_sec or get_env_var("META_APP_SECRET")
        own_ig_tok = own_ig_tok or get_env_var("INSTAGRAM_ACCESS_TOKEN")
        own_ig_sec = own_ig_sec or get_env_var("INSTAGRAM_APP_SECRET")

    base_url = _build_external_base_url(request)
    webhook_url = f"{base_url}/api/webhook" if tid == "default" else f"{base_url}/api/webhook/{tid}"
    ig_webhook_url = f"{base_url}/api/instagram/webhook" if tid == "default" else f"{base_url}/api/instagram/webhook/{tid}"
    ig_redirect_url = f"{base_url}/api/instagram/auth/callback" if tid == "default" else f"{base_url}/api/instagram/auth/callback/{tid}"

    return JSONResponse({
        "tenant_id": tid,
        "is_admin": is_admin,
        "business_name": tenant.get("business_name") or "",
        "custom_system_prompt": tenant.get("custom_system_prompt") or "",
        "billing_mode": tenant.get("billing_mode") or "managed_meta",
        "webhook_url": webhook_url,
        "instagram_webhook_url": ig_webhook_url,
        "instagram_redirect_url": ig_redirect_url,
        "instagram_access_token_set": bool(own_ig_tok),
        "instagram_access_token_masked": _mask(own_ig_tok),
        "instagram_account_id": (tenant.get("instagram_account_id") or (get_env_var("INSTAGRAM_ACCOUNT_ID") if is_admin else "")),
        "instagram_username": (tenant.get("instagram_username") or (get_env_var("INSTAGRAM_USERNAME") if is_admin else "")),
        "instagram_app_id": (tenant.get("instagram_app_id") or get_env_var("INSTAGRAM_APP_ID", "")),
        "instagram_app_secret_set": bool(own_ig_sec),
        "instagram_app_secret_masked": _mask(own_ig_sec),
        "instagram_verify_token": (tenant.get("instagram_verify_token") or (get_env_var("INSTAGRAM_VERIFY_TOKEN") if is_admin else "") or (tenant.get("whatsapp_verify_token") or get_env_var("WHATSAPP_VERIFY_TOKEN", ""))),
        "sarvam_api_key_set": bool(own_sarvam and not own_sarvam.startswith(("sk_your", "sarvam_your"))),
        "sarvam_api_key_masked": _mask(own_sarvam),
        "sarvam_model": tenant.get("sarvam_model") or get_env_var("SARVAM_MODEL", "sarvam-105b"),
        "default_ai_provider": (tenant.get("default_ai_provider") or get_env_var("DEFAULT_AI_PROVIDER", "auto")).strip().lower() or "auto",
        "deepseek_api_key_set": bool(own_ds and not own_ds.startswith("sk_your")),
        "deepseek_api_key_masked": _mask(own_ds),
        "deepseek_model": tenant.get("deepseek_model") or get_env_var("DEEPSEEK_MODEL", "deepseek-chat"),
        "groq_api_key_set": bool(own_groq and not own_groq.startswith("gsk_your")),
        "groq_api_key_masked": _mask(own_groq),
        "groq_model": tenant.get("groq_model") or get_env_var("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "whatsapp_token_set": bool(own_wa and not own_wa.startswith("your_meta")),
        "whatsapp_token_masked": _mask(own_wa),
        "whatsapp_phone_number_id": (tenant.get("whatsapp_phone_number_id") or (get_env_var("WHATSAPP_PHONE_NUMBER_ID") if is_admin else "")),
        "whatsapp_verify_token": (tenant.get("whatsapp_verify_token") or get_env_var("WHATSAPP_VERIFY_TOKEN", "")),
        "whatsapp_waba_id": (tenant.get("whatsapp_waba_id") or (get_env_var("WHATSAPP_WABA_ID") if is_admin else "")),
        "meta_app_secret_set": bool(own_app_sec),
        "meta_app_secret_masked": _mask(own_app_sec),
        "openrouter_guard_set": bool(own_or or get_env_var("OPENROUTER_API_KEY")),
        "openrouter_guard_masked": _mask(own_or) if is_admin else ("Platform Shield Active" if get_env_var("OPENROUTER_API_KEY") else ""),
        "openrouter_guard_model": tenant.get("openrouter_guard_model") or get_env_var("OPENROUTER_GUARD_MODEL", security_guard.DEFAULT_GUARD_MODEL),
    })


@app.post("/api/dashboard/settings")
async def save_settings(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    is_admin = bool(tenant.get("is_admin"))
    data = await request.json()

    updates = {}
    for key in (
        "business_name", "custom_system_prompt", "sarvam_model", "default_ai_provider",
        "deepseek_model", "groq_model", "whatsapp_phone_number_id", "whatsapp_verify_token",
        "whatsapp_waba_id", "billing_mode",
        "instagram_account_id", "instagram_username", "instagram_app_id", "instagram_verify_token",
    ):
        if key in data and data.get(key) is not None:
            updates[key] = str(data.get(key)).strip()

    for secret_key, env_key in [
        ("sarvam_api_key", "SARVAM_API_KEY"),
        ("deepseek_api_key", "DEEPSEEK_API_KEY"),
        ("groq_api_key", "GROQ_API_KEY"),
        ("whatsapp_token", "WHATSAPP_TOKEN"),
        ("meta_app_secret", "META_APP_SECRET"),
        ("instagram_access_token", "INSTAGRAM_ACCESS_TOKEN"),
        ("instagram_app_secret", "INSTAGRAM_APP_SECRET"),
        ("openrouter_api_key", "OPENROUTER_API_KEY"),
    ]:
        val = (data.get(secret_key) or "").strip()
        if val and "..." not in val:
            if secret_key == "openrouter_api_key" and not is_admin:
                continue
            updates[secret_key] = val
            if is_admin:
                os.environ[env_key] = val
                try:
                    set_key(ENV_PATH, env_key, val)
                except Exception:
                    pass

    if is_admin:
        for norm_k, env_k in [
            ("sarvam_model", "SARVAM_MODEL"),
            ("default_ai_provider", "DEFAULT_AI_PROVIDER"),
            ("deepseek_model", "DEEPSEEK_MODEL"),
            ("groq_model", "GROQ_MODEL"),
            ("whatsapp_phone_number_id", "WHATSAPP_PHONE_NUMBER_ID"),
            ("whatsapp_verify_token", "WHATSAPP_VERIFY_TOKEN"),
            ("whatsapp_waba_id", "WHATSAPP_WABA_ID"),
            ("instagram_account_id", "INSTAGRAM_ACCOUNT_ID"),
            ("instagram_username", "INSTAGRAM_USERNAME"),
            ("instagram_app_id", "INSTAGRAM_APP_ID"),
            ("instagram_verify_token", "INSTAGRAM_VERIFY_TOKEN"),
            ("openrouter_guard_model", "OPENROUTER_GUARD_MODEL"),
        ]:
            val = (data.get(norm_k) or "").strip()
            if val:
                os.environ[env_k] = val
                try:
                    set_key(ENV_PATH, env_k, val)
                except Exception:
                    pass

    if data.get("openrouter_guard_model") and is_admin:
        updates["openrouter_guard_model"] = str(data["openrouter_guard_model"]).strip()

    # Auto-switch billing mode to byo_meta (half price) when a user connects their own Meta credentials
    if not is_admin and updates.get("whatsapp_token") and (updates.get("whatsapp_phone_number_id") or tenant.get("whatsapp_phone_number_id")):
        if "billing_mode" not in updates:
            updates["billing_mode"] = "byo_meta"

    db.update_tenant_settings(tid, **updates)
    return JSONResponse({"success": True, "message": "Settings saved & synced to cloud!"})


@app.delete("/api/dashboard/messages")
async def delete_messages_endpoint(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    ids = data.get("ids", [])
    if isinstance(ids, (int, str)):
        ids = [ids]
    success = db.delete_messages(ids, tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success, "deleted_count": len(ids)})


@app.delete("/api/dashboard/conversation")
async def delete_conv(request: Request, phone: str = Query(...)):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    success = db.delete_contact(phone, tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success, "phone": phone})


@app.delete("/api/dashboard/clear")
async def clear_all(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    success = db.clear_data(tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success})


@app.get("/api/dashboard/webhooks")
async def get_webhooks(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    return JSONResponse({"logs": db.get_webhook_logs(50, tenant_id=tenant["tenant_id"])})


@app.post("/api/chat")
async def direct_chat(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    data = await request.json()
    msg = data.get("message", "")
    phone = data.get("phone", "+18005550199")
    if not msg:
        return JSONResponse({"error": "Empty message"}, status_code=400)

    db.save_message(phone, msg, "inbound", "Customer", "simulator", tenant_id=tid)
    set_typing_state(phone, True, tenant_id=tid)
    try:
        reply, latency, engine = await asyncio.to_thread(get_ai_reply, msg, phone, tenant)
    finally:
        set_typing_state(phone, False, tenant_id=tid)
    db.save_message(phone, reply, "outbound", "Support Agent (AI)", "simulator", "sent", None, engine, latency, tenant_id=tid)
    return JSONResponse({"reply": reply, "model": engine, "latency_ms": latency})


# ====================================================================
# BULK BROADCAST, CONTEXT WINDOW & LEADS CRM ENDPOINTS (TENANT SCOPED + BILLED)
# ====================================================================

@app.get("/api/dashboard/context-window")
async def get_context_window(request: Request, phone: str = Query(...)):
    """Check whether a contact's 24-hour Meta free customer-service window is currently active."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    info = await asyncio.to_thread(db.get_contact_free_window, tenant["tenant_id"], phone)
    return JSONResponse({"success": True, **info})


async def _deliver_and_record_bulk_recipient(
    *,
    tid: str,
    tenant: dict,
    creds: dict,
    phone: str,
    display_name: str,
    sender_label: str,
    final_msg: str,
    send_via_meta: bool,
    channel: str,
    bill: dict,
    add_as_leads: bool,
    lead_source: str,
    lead_notes: str = "",
    meta_template_name: str = "",
    meta_template_language: str = "en_US",
    meta_template_params: list = None,
    raw_extra: dict = None,
    client_id=None,
) -> tuple[dict, bool, bool]:
    """Send a single text or official Meta template broadcast item, persist message + lead, and return (result, is_sent, outside_24h)."""
    win = db.get_contact_free_window(tid, phone)
    win_active = bool(win.get("free_window_active"))
    outside_24h = bool(send_via_meta and not meta_template_name and not win_active)

    status = "sent"
    err_msg = None
    meta_res = {}

    if send_via_meta:
        if meta_template_name:
            success, meta_res = await asyncio.to_thread(
                send_meta_whatsapp_template,
                phone,
                meta_template_name,
                meta_template_language,
                meta_template_params or [],
                creds["whatsapp_phone_number_id"],
                creds["whatsapp_token"],
            )
        else:
            success, meta_res = await asyncio.to_thread(
                send_meta_whatsapp_message,
                phone,
                final_msg,
                creds["whatsapp_phone_number_id"],
                creds["whatsapp_token"],
            )
        if success:
            status = "sent"
        else:
            status = "failed"
            err_msg = parse_meta_error(meta_res)
    else:
        status = "simulated"

    is_sent = status in ("sent", "simulated")
    payload_meta = {"broadcast": True, **(raw_extra or {}), "meta_response": meta_res}
    if meta_template_name:
        payload_meta["meta_template"] = meta_template_name

    db.save_message(
        phone_number=phone,
        sender_name=sender_label,
        message=final_msg,
        direction="outbound",
        channel=channel if send_via_meta else "simulator",
        status=status,
        raw_payload=payload_meta,
        tenant_id=tid,
    )

    if add_as_leads:
        db.add_or_update_lead(
            phone_number=phone,
            name=display_name if display_name not in ("Growhaz Support", "") else "Lead",
            source=lead_source,
            notes=lead_notes,
            status="Contacted" if is_sent else "New",
            tenant_id=tid,
        )
        db.record_lead_messaged(phone, status="Contacted" if is_sent else "Failed", tenant_id=tid)

    res_item = {
        "phone": phone,
        "name": display_name,
        "status": status,
        "error": err_msg,
        "resolved_message": final_msg,
        "free_window_active": win_active,
        "coins_charged": bill.get("charged", 0),
        "charge_source": bill.get("source", ""),
    }
    if client_id is not None:
        res_item["client_id"] = client_id
    return res_item, is_sent, outside_24h


def _insufficient_coins_response(est: dict):
    msg = (
        f"Insufficient Growhaz Coins: need {est['total_coins_required']} coins "
        f"({est['unit_cost_coins']} coins/customer) for {est['billable_new_windows']} recipients, "
        f"current balance: {est['wallet_balance']:.0f}. Please add coins on Growhaz Wallet first!"
    )
    return JSONResponse(
        {
            "success": False,
            "code": "INSUFFICIENT_COINS",
            "needed": est["total_coins_required"],
            "balance": est["wallet_balance"],
            "wallet_url": auth_billing.GROWHAZ_WALLET_URL,
            "error": msg,
            "message": msg,
        },
        status_code=402,
    )


@app.post("/api/dashboard/broadcast")
@app.post("/api/dashboard/bulk-send")
async def bulk_broadcast(request: Request):
    """Send bulk WhatsApp text or approved Meta template messages with 24h billing and safe error halting."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)
    access_token = tenant.get("access_token", "")

    data = await request.json()
    personalized_items = data.get("personalized_messages", [])
    numbers_raw = data.get("phone_numbers", [])
    default_message = (data.get("message") or "").strip()
    meta_tpl_name = (data.get("meta_template_name") or "").strip()
    meta_tpl_lang = (data.get("meta_template_language") or "en_US").strip() or "en_US"
    raw_tpl_params = data.get("meta_template_params") or []
    if not isinstance(raw_tpl_params, list):
        raw_tpl_params = []

    send_via_meta = bool(data.get("send_via_meta", True))
    add_as_leads = bool(data.get("add_as_leads", True))
    lead_source = (data.get("lead_source") or ("Meta Template Broadcast" if meta_tpl_name else "Bulk Broadcast")).strip()
    raw_recipient_names = data.get("recipient_names") or {}
    recipient_names = {}
    if isinstance(raw_recipient_names, dict):
        for k, v in raw_recipient_names.items():
            nk = db.normalize_phone_key(k) or re.sub(r"\D", "", str(k or ""))
            if nk and str(v or "").strip():
                recipient_names[nk] = str(v).strip()

    meta_ready = bool(creds["whatsapp_token"] and creds["whatsapp_phone_number_id"])
    if send_via_meta and not meta_ready:
        return JSONResponse(
            {
                "success": False,
                "error": "Meta WhatsApp Token or Phone Number ID is not configured. Connect them in Settings or uncheck 'Send via Official Meta WhatsApp Cloud API'.",
            },
            status_code=400,
        )

    is_demo_channel = not (send_via_meta and meta_ready)

    def _billing_summary_now():
        fresh_t = db.get_tenant(tid)
        fresh_t.update({
            "is_admin": tenant.get("is_admin"),
            "supabase_user_id": tenant.get("supabase_user_id"),
            "access_token": access_token,
        })
        return auth_billing.get_billing_summary(fresh_t, access_token)

    # Case 1: Personalized AI / Recipient Campaign
    if personalized_items and isinstance(personalized_items, list):
        pre_phones = [
            db.normalize_phone_key(it.get("phone") or it.get("contact_number") or "")
            or re.sub(r"[^0-9]", "", str(it.get("phone") or it.get("contact_number") or ""))
            for it in personalized_items
        ]
        pre_phones = [p for p in pre_phones if len(p) >= 10]
        if pre_phones:
            est = await asyncio.to_thread(auth_billing.estimate_send_billing, tenant, pre_phones, access_token)
            if not est.get("can_afford", True):
                return _insufficient_coins_response(est)

        results = []
        sent_count = 0
        failed_count = 0
        total_coins_charged = 0.0
        outside_24h_warnings = 0
        billing_halted = False
        billing_error = ""

        for item in personalized_items:
            raw_phone = item.get("phone") or item.get("contact_number") or ""
            digits = db.normalize_phone_key(raw_phone) or re.sub(r"[^0-9]", "", str(raw_phone))
            client_id = item.get("id")

            lead_name = (item.get("name") or item.get("business_name") or "").strip()
            item_msg = (item.get("message") or item.get("personalized_message") or default_message).strip()
            if not item_msg and meta_tpl_name:
                item_msg = f"[Meta Template: {meta_tpl_name}]"
            item_category = (item.get("category") or item.get("business_category") or "").strip()
            item_area = (item.get("area") or item.get("area_or_locality") or "").strip()
            item_website = (item.get("website") or item.get("Website_or_Social_Link") or "").strip()

            if not digits or len(digits) < 10:
                failed_count += 1
                results.append({
                    "phone": raw_phone or "N/A",
                    "name": lead_name or "Unknown",
                    "status": "failed",
                    "error": "Missing or invalid phone number (requires 10+ digits)",
                    **({"client_id": client_id} if client_id is not None else {}),
                })
                continue

            if not item_msg:
                failed_count += 1
                results.append({
                    "phone": digits,
                    "name": lead_name or digits,
                    "status": "failed",
                    "error": "Message content was empty for this lead",
                    **({"client_id": client_id} if client_id is not None else {}),
                })
                continue

            bill = await asyncio.to_thread(auth_billing.charge_and_open_window, tenant, digits, access_token, is_demo_channel)
            if not bill.get("allowed"):
                failed_count += 1
                err_txt = bill.get("message") or "Billing limit reached"
                results.append({
                    "phone": digits,
                    "name": lead_name or digits,
                    "status": "failed",
                    "error": err_txt,
                    "billing_code": bill.get("code"),
                    **({"client_id": client_id} if client_id is not None else {}),
                })
                if bill.get("code") in {"INSUFFICIENT_COINS", "SETUP_META_REQUIRED", "WALLET_AUTH_REQUIRED"}:
                    billing_halted = True
                    billing_error = err_txt
                    break
                continue
            total_coins_charged += float(bill.get("charged") or 0)

            profile_kwargs = {
                "business_name": lead_name,
                "business_category": item_category,
                "area": item_area,
                "data_source": "csv_campaign",
            }
            if item_website:
                low_web = item_website.lower()
                if "instagram.com" in low_web:
                    profile_kwargs["existing_ecosystem"] = "Instagram"
                elif "facebook.com" in low_web or "fb.com" in low_web:
                    profile_kwargs["existing_ecosystem"] = "Facebook"
                elif "wa.me/" in low_web or "whatsapp.com" in low_web:
                    profile_kwargs["existing_ecosystem"] = "WhatsApp"
                else:
                    profile_kwargs["website_url"] = item_website
                    profile_kwargs["has_website"] = "yes"
            stored_profile = db.upsert_customer_profile(digits, overwrite_existing=True, tenant_id=tid, **profile_kwargs)

            resolved_msg = security_guard.sanitize_outbound_reply(
                render_template_placeholders(
                    item_msg,
                    phone=digits,
                    explicit_name=lead_name,
                    profile=stored_profile,
                    tenant_id=tid,
                )
            )
            item_params = item.get("meta_template_params") if isinstance(item.get("meta_template_params"), list) else raw_tpl_params
            resolved_params = [
                render_template_placeholders(str(p or ""), phone=digits, explicit_name=lead_name, profile=stored_profile, tenant_id=tid)
                for p in item_params
            ]
            display_name = lead_name or stored_profile.get("business_name") or stored_profile.get("contact_name") or "Growhaz Support"
            lead_notes = f"{item_category} • {item_area}".strip(" •")

            res_item, is_sent, outside_24h = await _deliver_and_record_bulk_recipient(
                tid=tid,
                tenant=tenant,
                creds=creds,
                phone=digits,
                display_name=display_name,
                sender_label=display_name,
                final_msg=resolved_msg,
                send_via_meta=send_via_meta,
                channel="ai_campaign",
                bill=bill,
                add_as_leads=add_as_leads,
                lead_source=lead_source,
                lead_notes=lead_notes,
                meta_template_name=meta_tpl_name,
                meta_template_language=meta_tpl_lang,
                meta_template_params=resolved_params,
                raw_extra={"campaign": True, "lead_name": display_name},
                client_id=client_id,
            )
            results.append(res_item)
            if is_sent:
                sent_count += 1
            else:
                failed_count += 1
            if outside_24h:
                outside_24h_warnings += 1

            if send_via_meta and len(personalized_items) > 1:
                await asyncio.sleep(0.2)

        billing_after = await asyncio.to_thread(_billing_summary_now)
        return JSONResponse({
            "success": True,
            "mode": "meta_template" if meta_tpl_name else "personalized",
            "total": len(personalized_items),
            "sent": sent_count,
            "failed": failed_count,
            "outside_24h_warnings": outside_24h_warnings,
            "billing_halted": billing_halted,
            "billing_error": billing_error,
            "coins_charged": total_coins_charged,
            "billing": billing_after,
            "results": results,
        })

    # Case 2: Standard Single-Message / Official Meta Template Broadcast
    if not default_message and not meta_tpl_name:
        return JSONResponse({"error": "Message content cannot be empty"}, status_code=400)
    if not default_message and meta_tpl_name:
        default_message = f"[Meta Template: {meta_tpl_name}]"

    if isinstance(numbers_raw, str):
        numbers_raw = [n.strip() for n in re.split(r"[\n,;]+", numbers_raw) if n.strip()]

    clean_numbers = []
    seen = set()
    for raw in numbers_raw:
        digits = db.normalize_phone_key(raw) or re.sub(r"[^0-9]", "", str(raw))
        if len(digits) >= 10 and digits not in seen:
            clean_numbers.append(digits)
            seen.add(digits)

    if not clean_numbers:
        return JSONResponse({"error": "No valid phone numbers found. Please enter 10+ digit numbers with country code."}, status_code=400)

    est = await asyncio.to_thread(auth_billing.estimate_send_billing, tenant, clean_numbers, access_token)
    if not est.get("can_afford", True):
        return _insufficient_coins_response(est)

    results = []
    sent_count = 0
    failed_count = 0
    total_coins_charged = 0.0
    outside_24h_warnings = 0
    billing_halted = False
    billing_error = ""

    for phone in clean_numbers:
        bill = await asyncio.to_thread(auth_billing.charge_and_open_window, tenant, phone, access_token, is_demo_channel)
        if not bill.get("allowed"):
            failed_count += 1
            err_txt = bill.get("message") or "Billing limit reached"
            results.append({
                "phone": phone,
                "name": recipient_names.get(phone, "Lead"),
                "status": "failed",
                "error": err_txt,
                "billing_code": bill.get("code"),
            })
            if bill.get("code") in {"INSUFFICIENT_COINS", "SETUP_META_REQUIRED", "WALLET_AUTH_REQUIRED"}:
                billing_halted = True
                billing_error = err_txt
                break
            continue
        total_coins_charged += float(bill.get("charged") or 0)

        explicit_n = recipient_names.get(phone, "")
        profile = db.get_customer_profile(phone, tenant_id=tid)
        if explicit_n and db._is_meaningful_profile_val(explicit_n, "contact_name"):
            profile = db.upsert_customer_profile(phone, overwrite_existing=False, tenant_id=tid, contact_name=explicit_n, data_source="broadcast")
        final_msg = security_guard.sanitize_outbound_reply(
            render_template_placeholders(default_message, phone=phone, explicit_name=explicit_n, profile=profile, tenant_id=tid)
        )
        resolved_params = [
            render_template_placeholders(str(p or ""), phone=phone, explicit_name=explicit_n, profile=profile, tenant_id=tid)
            for p in raw_tpl_params
        ]
        display_name = _pick_real_recipient_name(explicit_n, profile, phone) or "Lead"
        sender_label = display_name if display_name != "Lead" else (tenant.get("business_name") or "Growhaz Support")

        res_item, is_sent, outside_24h = await _deliver_and_record_bulk_recipient(
            tid=tid,
            tenant=tenant,
            creds=creds,
            phone=phone,
            display_name=display_name,
            sender_label=sender_label,
            final_msg=final_msg,
            send_via_meta=send_via_meta,
            channel="bulk_broadcast",
            bill=bill,
            add_as_leads=add_as_leads,
            lead_source=lead_source,
            meta_template_name=meta_tpl_name,
            meta_template_language=meta_tpl_lang,
            meta_template_params=resolved_params,
        )
        results.append(res_item)
        if is_sent:
            sent_count += 1
        else:
            failed_count += 1
        if outside_24h:
            outside_24h_warnings += 1

        if send_via_meta and len(clean_numbers) > 1:
            await asyncio.sleep(0.2)

    billing_after = await asyncio.to_thread(_billing_summary_now)
    return JSONResponse({
        "success": True,
        "mode": "meta_template" if meta_tpl_name else "standard",
        "total": len(clean_numbers),
        "sent": sent_count,
        "failed": failed_count,
        "outside_24h_warnings": outside_24h_warnings,
        "billing_halted": billing_halted,
        "billing_error": billing_error,
        "coins_charged": total_coins_charged,
        "billing": billing_after,
        "results": results,
    })


@app.post("/api/dashboard/broadcast-promo")
async def broadcast_promo_free_windows(request: Request):
    """Send promotional message strictly to contacts with active 24h Meta free windows."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)
    access_token = tenant.get("access_token", "")

    data = await request.json()
    promo_msg = (data.get("message") or "").strip()
    send_via_meta = bool(data.get("send_via_meta", True))
    raw_numbers = data.get("phone_numbers") or []

    if not promo_msg:
        return JSONResponse({"error": "Promotional message cannot be empty."}, status_code=400)
    meta_ready = bool(creds["whatsapp_token"] and creds["whatsapp_phone_number_id"])
    if send_via_meta and not meta_ready:
        return JSONResponse({"error": "Meta WhatsApp credentials are not configured in Settings."}, status_code=400)

    convs = db.get_conversations(tenant_id=tid)
    active_map = {}
    for c in convs:
        if c.get("free_window_active") and c.get("phone_number"):
            norm = db.normalize_phone_key(c["phone_number"]) or re.sub(r"\D", "", str(c["phone_number"]))
            if norm:
                active_map[norm] = c.get("sender_name") or ""

    skipped_expired = 0
    target_phones = []
    if raw_numbers:
        if isinstance(raw_numbers, str):
            raw_numbers = [n.strip() for n in re.split(r"[\n,;]+", raw_numbers) if n.strip()]
        seen = set()
        for raw in raw_numbers:
            norm = db.normalize_phone_key(raw) or re.sub(r"\D", "", str(raw))
            if not norm or len(norm) < 10 or norm in seen:
                continue
            seen.add(norm)
            if norm in active_map or db.get_contact_free_window(tid, norm).get("free_window_active"):
                target_phones.append(norm)
            else:
                skipped_expired += 1
    else:
        target_phones = list(active_map.keys())

    if not target_phones:
        return JSONResponse(
            {
                "success": True,
                "sent": 0,
                "failed": 0,
                "skipped_expired": skipped_expired,
                "results": [],
                "message": "No customers currently have an active 24-hour free window.",
            }
        )

    est = await asyncio.to_thread(auth_billing.estimate_send_billing, tenant, target_phones, access_token)
    if not est.get("can_afford", True):
        return _insufficient_coins_response(est)

    is_demo_channel = not (send_via_meta and meta_ready)
    results = []
    sent_count = 0
    failed_count = 0
    total_coins = 0.0

    for phone in target_phones:
        bill = await asyncio.to_thread(auth_billing.charge_and_open_window, tenant, phone, access_token, is_demo_channel)
        if not bill.get("allowed"):
            failed_count += 1
            results.append({"phone": phone, "status": "failed", "error": bill.get("message") or "Billing limit reached"})
            if bill.get("code") in {"INSUFFICIENT_COINS", "SETUP_META_REQUIRED", "WALLET_AUTH_REQUIRED"}:
                break
            continue
        total_coins += float(bill.get("charged") or 0)

        explicit_n = active_map.get(phone, "")
        profile = db.get_customer_profile(phone, tenant_id=tid)
        final_msg = security_guard.sanitize_outbound_reply(
            render_template_placeholders(promo_msg, phone=phone, explicit_name=explicit_n, profile=profile, tenant_id=tid)
        )
        display_name = _pick_real_recipient_name(explicit_n, profile, phone) or "Customer"

        res_item, is_sent, _ = await _deliver_and_record_bulk_recipient(
            tid=tid,
            tenant=tenant,
            creds=creds,
            phone=phone,
            display_name=display_name,
            sender_label=tenant.get("business_name") or "Growhaz Promo",
            final_msg=final_msg,
            send_via_meta=send_via_meta,
            channel="free_window_promo",
            bill=bill,
            add_as_leads=False,
            lead_source="Free Window Promo",
        )
        results.append(res_item)
        if is_sent:
            sent_count += 1
        else:
            failed_count += 1
        if send_via_meta and len(target_phones) > 1:
            await asyncio.sleep(0.2)

    return JSONResponse({
        "success": True,
        "total": len(target_phones),
        "sent": sent_count,
        "failed": failed_count,
        "skipped_expired": skipped_expired,
        "coins_charged": total_coins,
        "results": results,
    })


@app.post("/api/dashboard/ai-personalize-campaign")
async def ai_personalize_campaign(request: Request):
    """Generate customized, ecosystem-focused AI outreach messages concurrently across a list of businesses."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)

    try:
        from api.bot_engine import generate_personalized_campaign_pitch

        data = await request.json()
        leads = data.get("leads", [])
        campaign_goal = (data.get("campaign_goal") or "Helping integrate practical technology (website, automation & WhatsApp workflows) into your existing business ecosystem").strip()
        tone = (data.get("tone") or "friendly_warm").strip()
        custom_notes = (data.get("custom_notes") or "").strip()

        if not leads or not isinstance(leads, list):
            return JSONResponse({"error": "A list of leads/businesses is required."}, status_code=400)

        sem = asyncio.Semaphore(5)

        async def _gen_one(idx: int, lead: dict) -> dict:
            b_name = (lead.get("business_name") or lead.get("name") or lead.get("Business_Name") or "").strip()
            b_cat = (lead.get("category") or lead.get("business_category") or lead.get("Business_Category") or "").strip()
            b_area = (lead.get("area") or lead.get("area_or_locality") or lead.get("Area_or_Locality") or "").strip()
            b_phone = (lead.get("phone") or lead.get("contact_number") or lead.get("Contact_Number") or "").strip()
            b_web = (lead.get("website") or lead.get("website_url") or lead.get("Website_or_Social_Link") or "").strip()
            b_eco = (lead.get("existing_ecosystem") or "").strip()

            dna_insight = ""
            if b_phone:
                stored = db.get_customer_profile(b_phone, tenant_id=tid)
                if not db._is_meaningful_profile_val(b_name, "business_name") and stored.get("business_name"):
                    b_name = stored["business_name"]
                if not db._is_meaningful_profile_val(b_cat, "business_category") and stored.get("business_category"):
                    b_cat = stored["business_category"]
                if not db._is_meaningful_profile_val(b_area, "area") and stored.get("area"):
                    b_area = stored["area"]
                if not b_web and stored.get("website_url"):
                    b_web = stored["website_url"]
                if not b_eco and stored.get("existing_ecosystem"):
                    b_eco = stored["existing_ecosystem"]
                try:
                    scoped_id = f"{tid}:{b_phone}"
                    pred = dynamic_dna.predict_customer_behavior(scoped_id)
                    if pred and pred.get("predicted_event") not in (None, "", "unknown"):
                        dna_insight = f"Predicted next action: {pred.get('predicted_event')} ({pred.get('predicted_target') or 'general'})"
                except Exception:
                    pass

            async with sem:
                try:
                    pitch, eng = await asyncio.to_thread(
                        generate_personalized_campaign_pitch,
                        business_name=b_name,
                        category=b_cat,
                        area=b_area,
                        campaign_goal=campaign_goal,
                        tone=tone,
                        custom_notes=custom_notes,
                        deepseek_api_key=creds["deepseek_api_key"],
                        deepseek_model=creds["deepseek_model"],
                        groq_api_key=creds["groq_api_key"],
                        groq_model=creds["groq_model"],
                        website_url=b_web,
                        existing_ecosystem=b_eco,
                        dna_insight=dna_insight,
                        sarvam_api_key=creds["sarvam_api_key"],
                        sarvam_model=creds["sarvam_model"],
                        default_ai_provider=creds["default_ai_provider"],
                    )
                except Exception as item_err:
                    logger.warning(f"[Campaign AI] Error generating pitch for {b_name or idx}: {item_err}")
                    if b_name:
                        area_txt = f" in {b_area}" if b_area else ""
                        pitch = (
                            f"Hello {b_name} team! 👋 Greetings from Growhaz. We help {b_cat or 'local businesses'}{area_txt} "
                            "integrate automated WhatsApp replies and web tools smoothly into their existing workflow. "
                            "Do you already have a website, or would you like a quick 2-minute example?"
                        )
                    else:
                        pitch = (
                            "Hello! 👋 Greetings from Growhaz. We help business owners integrate practical technology smoothly into their existing workflow. "
                            "Before sharing suggestions, could you share your business name, what work you do, and whether you already have a website?"
                        )
                    eng = "Fallback Template"

            updated_lead = dict(lead)
            updated_lead["business_name"] = b_name
            updated_lead["category"] = b_cat
            updated_lead["area"] = b_area
            updated_lead["phone"] = b_phone
            updated_lead["website"] = b_web
            updated_lead["personalized_message"] = pitch
            updated_lead["engine_used"] = eng
            return updated_lead

        personalized_leads = list(await asyncio.gather(*[_gen_one(i, l) for i, l in enumerate(leads)]))
        engine_used = personalized_leads[0]["engine_used"] if personalized_leads else "AI Engine"

        return JSONResponse({
            "success": True,
            "total": len(personalized_leads),
            "engine_used": engine_used,
            "leads": personalized_leads,
        })
    except Exception as e:
        logger.error(f"[Campaign AI] Error in personalize campaign: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


def _analyze_tenant_behavior_segments(tid: str) -> dict:
    """Aggregate customer profiles, message timestamps, bookings, and DNA predictions into actionable segments."""
    from collections import Counter
    from datetime import datetime as _dt

    conn = db.get_connection()
    cur = conn.cursor()
    prof_rows = [dict(r) for r in cur.execute("SELECT * FROM customer_profiles WHERE tenant_id = ?", (tid,)).fetchall()]
    lead_rows = [dict(r) for r in cur.execute("SELECT * FROM leads WHERE tenant_id = ?", (tid,)).fetchall()]
    msg_rows = [dict(r) for r in cur.execute("SELECT phone_number, direction, created_at FROM messages WHERE tenant_id = ? ORDER BY id DESC LIMIT 5000", (tid,)).fetchall()]
    booking_rows = [dict(r) for r in cur.execute("SELECT phone_number, service_requested, status, created_at FROM bookings WHERE tenant_id = ?", (tid,)).fetchall()]
    conn.close()

    by_phone: dict[str, dict] = {}
    for p in prof_rows:
        ph = db.normalize_phone_key(p.get("phone_number") or "")
        if ph:
            by_phone[ph] = {
                "phone": ph,
                "business_name": p.get("business_name") or "",
                "contact_name": p.get("contact_name") or "",
                "category": p.get("business_category") or "",
                "area": p.get("area") or "",
                "has_website": (p.get("has_website") or "").lower(),
                "website_url": p.get("website_url") or "",
                "existing_ecosystem": p.get("existing_ecosystem") or "",
                "msg_count": 0,
                "booking_count": 0,
                "hours": [],
            }
    for l in lead_rows:
        ph = db.normalize_phone_key(l.get("phone_number") or "")
        if ph and ph not in by_phone:
            by_phone[ph] = {
                "phone": ph,
                "business_name": l.get("name") or "",
                "contact_name": "",
                "category": "",
                "area": "",
                "has_website": "",
                "website_url": "",
                "existing_ecosystem": "",
                "msg_count": 0,
                "booking_count": 0,
                "hours": [],
            }

    global_hours: Counter = Counter()
    for m in msg_rows:
        ph = db.normalize_phone_key(m.get("phone_number") or "")
        if ph in by_phone and m.get("direction") == "inbound":
            by_phone[ph]["msg_count"] += 1
        ts = str(m.get("created_at") or "").strip()
        if ts:
            try:
                hr = _dt.fromisoformat(ts.replace("Z", "+00:00")).hour
                global_hours[hr] += 1
                if ph in by_phone:
                    by_phone[ph]["hours"].append(hr)
            except Exception:
                pass

    for b in booking_rows:
        ph = db.normalize_phone_key(b.get("phone_number") or "")
        if ph in by_phone:
            by_phone[ph]["booking_count"] += 1

    customers = []
    segments: dict[str, list[dict]] = {
        "has_website_security_fit": [],
        "no_website_starter_fit": [],
        "repeat_high_intent": [],
        "booked_buyers": [],
    }
    category_counts: Counter = Counter()

    for ph, c in by_phone.items():
        pred = {}
        try:
            pred = dynamic_dna.predict_customer_behavior(f"{tid}:{ph}") or {}
        except Exception:
            pred = {}
        peak_hr = Counter(c["hours"]).most_common(1)[0][0] if c["hours"] else None
        has_site = bool(c["website_url"] or c["has_website"] == "yes")
        if has_site:
            rec_service = "Security Audit (AlphaG5) / Appify Mobile App"
        elif c["msg_count"] >= 3 or c["booking_count"] > 0:
            rec_service = "WhatsApp AI Automation + Static Website"
        else:
            rec_service = "Starter Website & WhatsApp Workflow"

        entry = {
            **c,
            "peak_hour": peak_hr,
            "dna_prediction": pred.get("predicted_event") or "unknown",
            "dna_target": pred.get("predicted_target") or "",
            "recommended_service": rec_service,
        }
        entry.pop("hours", None)
        customers.append(entry)
        if c["category"]:
            category_counts[c["category"]] += 1

        if has_site:
            segments["has_website_security_fit"].append(entry)
        elif c["has_website"] == "no" or not has_site:
            segments["no_website_starter_fit"].append(entry)
        if c["msg_count"] >= 3 or entry["dna_prediction"] != "unknown":
            segments["repeat_high_intent"].append(entry)
        if c["booking_count"] > 0:
            segments["booked_buyers"].append(entry)

    peak_windows = [f"{hr:02d}:00-{hr:02d}:59 ({cnt} msgs)" for hr, cnt in global_hours.most_common(3)]
    return {
        "total_customers": len(customers),
        "peak_activity_windows": peak_windows,
        "top_categories": [{"category": k, "count": v} for k, v in category_counts.most_common(8)],
        "segments": {
            "has_website_security_fit": {"label": "Has Website (Security / Appify Fit)", "count": len(segments["has_website_security_fit"]), "customers": segments["has_website_security_fit"]},
            "no_website_starter_fit": {"label": "No Website Yet (Website + WhatsApp Fit)", "count": len(segments["no_website_starter_fit"]), "customers": segments["no_website_starter_fit"]},
            "repeat_high_intent": {"label": "Repeat / High-Intent (DNA Active)", "count": len(segments["repeat_high_intent"]), "customers": segments["repeat_high_intent"]},
            "booked_buyers": {"label": "Past Buyers / Bookings", "count": len(segments["booked_buyers"]), "customers": segments["booked_buyers"]},
        },
    }


@app.get("/api/dashboard/behavior-segments")
async def get_behavior_segments(request: Request):
    """Admin analytics: groups customers by buying/inquiry patterns, peak hours, and DNA-matched services."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await asyncio.to_thread(_analyze_tenant_behavior_segments, tenant["tenant_id"])
    return JSONResponse({"success": True, **data})


@app.post("/api/dashboard/dna-segment-campaign")
async def dna_segment_campaign(request: Request):
    """Match a DNA behavior segment (up to N customers, e.g. 200) and generate a customized message for each user."""
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    creds = _resolve_tenant_credentials(tenant)

    body = await request.json()
    segment_id = str(body.get("segment_id") or "repeat_high_intent").strip()
    service_offer = str(body.get("service_offer") or "").strip()
    tone = str(body.get("tone") or "friendly_warm").strip()
    limit = max(1, min(int(body.get("limit") or 200), 500))

    analysis = await asyncio.to_thread(_analyze_tenant_behavior_segments, tid)
    seg = analysis["segments"].get(segment_id)
    if not seg:
        return JSONResponse({"error": f"Unknown segment_id '{segment_id}'"}, status_code=400)

    targets = seg["customers"][:limit]
    from api.bot_engine import generate_personalized_campaign_pitch

    sem = asyncio.Semaphore(5)

    async def _pitch(c: dict) -> dict:
        goal = service_offer or c.get("recommended_service") or "Helping integrate practical automation into your business"
        dna_note = (
            f"Segment: {seg['label']}; Peak active hour: {c.get('peak_hour')}:00; "
            f"Messages: {c.get('msg_count', 0)}; Bookings: {c.get('booking_count', 0)}; "
            f"DNA prediction: {c.get('dna_prediction')} ({c.get('dna_target') or 'general'})"
        )
        async with sem:
            msg, eng = await asyncio.to_thread(
                generate_personalized_campaign_pitch,
                business_name=c.get("business_name") or c.get("contact_name") or "",
                category=c.get("category") or "",
                area=c.get("area") or "",
                campaign_goal=goal,
                tone=tone,
                deepseek_api_key=creds["deepseek_api_key"],
                deepseek_model=creds["deepseek_model"],
                groq_api_key=creds["groq_api_key"],
                groq_model=creds["groq_model"],
                website_url=c.get("website_url") or "",
                existing_ecosystem=c.get("existing_ecosystem") or "",
                dna_insight=dna_note,
                sarvam_api_key=creds["sarvam_api_key"],
                sarvam_model=creds["sarvam_model"],
                default_ai_provider=creds["default_ai_provider"],
            )
        return {**c, "personalized_message": msg, "engine_used": eng}

    customized = list(await asyncio.gather(*[_pitch(c) for c in targets]))
    return JSONResponse({
        "success": True,
        "segment_id": segment_id,
        "segment_label": seg["label"],
        "peak_activity_windows": analysis["peak_activity_windows"],
        "matched_count": len(customized),
        "leads": customized,
    })


@app.get("/api/dashboard/leads")
async def get_all_leads(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    leads = db.get_leads(tenant_id=tenant["tenant_id"])
    return JSONResponse({"leads": leads, "total": len(leads)})


@app.post("/api/dashboard/leads")
async def add_leads_endpoint(request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    tid = tenant["tenant_id"]
    data = await request.json()
    numbers_raw = data.get("phone_numbers", [])
    name = (data.get("name") or "Lead").strip()
    source = (data.get("source") or "Manual Import").strip()
    notes = (data.get("notes") or "").strip()
    status = (data.get("status") or "New").strip()

    if isinstance(numbers_raw, str):
        numbers_raw = [n.strip() for n in re.split(r"[\n,;]+", numbers_raw) if n.strip()]

    added = 0
    for raw in numbers_raw:
        digits = db.normalize_phone_key(raw) or re.sub(r"[^0-9]", "", str(raw))
        if len(digits) >= 10:
            db.add_or_update_lead(digits, name=name, source=source, status=status, notes=notes, tenant_id=tid)
            added += 1

    return JSONResponse({"success": True, "added_count": added})


@app.delete("/api/dashboard/leads/{lead_id}")
async def delete_lead_endpoint(lead_id: int, request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    success = db.delete_lead(lead_id, tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success, "lead_id": lead_id})


@app.put("/api/dashboard/leads/{lead_id}/status")
async def update_lead_status_endpoint(lead_id: int, request: Request):
    tenant = await asyncio.to_thread(auth_billing.resolve_tenant_from_request, request, True)
    data = await request.json()
    status = data.get("status", "Contacted")
    success = db.update_lead_status(lead_id, status, tenant_id=tenant["tenant_id"])
    return JSONResponse({"success": success, "lead_id": lead_id, "status": status})


# ====================================================================
# 3. DASHBOARD USER INTERFACE & POLICIES
# ====================================================================

@app.api_route("/dashboard", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_dashboard():
    index_path = os.path.join(TEMPLATES_DIR, "index.html")
    if os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    return HTMLResponse("<h1>Growhaz Support Hub</h1><p>Dashboard template not found.</p>")


@app.api_route("/privacy", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/privacy-policy", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_privacy():
    return HTMLResponse("""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Privacy Policy - Growhaz WhatsApp Bot</title>
        <style>body{font-family:sans-serif;max-width:800px;margin:40px auto;padding:0 20px;line-height:1.6;color:#333;}</style>
    </head>
    <body>
        <h1>Privacy Policy</h1>
        <p><strong>Effective Date:</strong> November 18, 2026</p>
        <p>This Privacy Policy describes how Growhaz ("we", "our") collects, uses, and safeguards information when you interact with our WhatsApp automation service.</p>
        <h2>1. Information We Collect</h2>
        <p>We receive incoming WhatsApp messages, sender phone numbers, and message timestamps through the official Meta WhatsApp Cloud API to provide automated customer support and booking assistance.</p>
        <h2>2. How We Use Information</h2>
        <p>Your messages are processed strictly to answer customer inquiries, manage service appointments, and generate relevant support responses via AI and automated workflows.</p>
        <h2>3. Data Protection</h2>
        <p>We do not sell, rent, or trade your personal information. Data transmitted is encrypted using standard HTTPS/TLS protocols.</p>
        <h2>4. Contact & Data Deletion</h2>
        <p>If you wish to request deletion of your contact records, email us at <a href="mailto:info.growhaz@gmail.com">info.growhaz@gmail.com</a>.</p>
    </body>
    </html>
    """)


@app.api_route("/terms", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/terms-of-service", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_terms():
    return HTMLResponse("""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Terms of Service - Growhaz WhatsApp Bot</title>
        <style>body{font-family:sans-serif;max-width:800px;margin:40px auto;padding:0 20px;line-height:1.6;color:#333;}</style>
    </head>
    <body>
        <h1>Terms of Service</h1>
        <p><strong>Effective Date:</strong> November 18, 2026</p>
        <h2>1. Acceptance of Terms</h2>
        <p>By interacting with the Growhaz WhatsApp bot, you agree to these Terms of Service.</p>
        <h2>2. Service Description</h2>
        <p>Growhaz provides automated messaging and customer support services via WhatsApp Business Platform.</p>
        <h2>3. User Conduct</h2>
        <p>Users agree not to transmit spam, abusive language, or prohibited content through the messaging interface.</p>
        <h2>4. Contact</h2>
        <p>For questions or support, contact <a href="mailto:info.growhaz@gmail.com">info.growhaz@gmail.com</a>.</p>
    </body>
    </html>
    """)


@app.api_route("/data-deletion", methods=["GET", "HEAD"], response_class=HTMLResponse)
@app.api_route("/user-data-deletion", methods=["GET", "HEAD"], response_class=HTMLResponse)
async def serve_data_deletion():
    return HTMLResponse("""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>User Data Deletion Instructions - Growhaz</title>
        <style>body{font-family:sans-serif;max-width:800px;margin:40px auto;padding:0 20px;line-height:1.6;color:#333;}</style>
    </head>
    <body>
        <h1>User Data Deletion Instructions</h1>
        <p>In accordance with Meta Platform policies, users have the right to request deletion of their data collected via our WhatsApp application.</p>
        <h2>How to Request Data Deletion:</h2>
        <ol>
            <li>Send an email to <strong>info.growhaz@gmail.com</strong> with the subject <em>"Data Deletion Request"</em>.</li>
            <li>Include your WhatsApp phone number (with country code).</li>
            <li>We will delete all associated chat logs, contact information, and booking records from our database within 48 hours.</li>
            <li>You will receive a confirmation email once your data has been completely erased.</li>
        </ol>
    </body>
    </html>
    """)
