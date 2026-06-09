# app.py — Multi-tenant AI Chatbot SaaS
# Platforms: WhatsApp (Twilio), Telegram, and generic JSON webhook
# Storage:   SQLite locally, PostgreSQL on Railway/Render (set DATABASE_URL)
# Admin:     POST /admin/tenants  (X-Admin-Key header required)

import os
import json
import logging
import uuid
import hmac
import hashlib
import base64
from datetime import datetime, timezone
from functools import wraps
from typing import Optional, Tuple

from dotenv import load_dotenv
from flask import Flask, request, jsonify, make_response
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from groq import Groq
import gspread
import requests as http_requests
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, JSON, String, Text,
    create_engine, select, func
)
from sqlalchemy.orm import DeclarativeBase, sessionmaker, scoped_session

load_dotenv()

# ── Logging ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# ── Database ───────────────────────────────────────────────────────────────────
_raw_db_url = os.getenv("DATABASE_URL", "sqlite:///chatbot.db")
# Railway/Heroku expose postgres:// but SQLAlchemy needs postgresql://
DATABASE_URL = _raw_db_url.replace("postgres://", "postgresql://", 1)

_connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=_connect_args, pool_pre_ping=True)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    """One row per paying client. Stores all their bot config."""
    __tablename__ = "tenants"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    api_key = Column(String(64), unique=True, nullable=False,
                     default=lambda: uuid.uuid4().hex)
    business_name = Column(String(255), nullable=False)
    spreadsheet_name = Column(String(255), default="")
    model = Column(String(100), default="meta-llama/llama-4-scout-17b-16e-instruct")
    system_prompt = Column(Text, default="You are a helpful assistant.")
    steps = Column(JSON, nullable=False)              # [{id, question}, ...]
    google_credentials = Column(JSON, nullable=True)  # Service-account JSON dict
    groq_api_key = Column(String(200), nullable=True) # BYOK; falls back to platform key
    telegram_bot_token = Column(String(200), nullable=True)
    twilio_auth_token = Column(String(200), nullable=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class ChatSession(Base):
    """Active conversation for one user on one tenant."""
    __tablename__ = "chat_sessions"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id = Column(String(36), nullable=False, index=True)
    user_id = Column(String(255), nullable=False)     # "<platform>:<platform-id>"
    platform = Column(String(50), default="webhook")  # webhook | whatsapp | telegram
    step_index = Column(Integer, default=0)           # index of the question last asked
    data = Column(JSON, default=dict)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


Base.metadata.create_all(engine)
db_session = scoped_session(sessionmaker(bind=engine))

# ── Flask app ──────────────────────────────────────────────────────────────────
app = Flask(__name__)
# Trust the X-Forwarded-Proto/Host headers set by Railway/Render's reverse proxy
# so request.url reflects the real public https:// URL (required for Twilio sig verification)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
CORS(app)

_redis_url = os.getenv("REDIS_URL")
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["300 per day", "60 per hour"],
    storage_uri=_redis_url if _redis_url else "memory://",
)

PLATFORM_GROQ_KEY = os.getenv("GROQ_API_KEY")
SESSION_EXPIRY_HOURS = int(os.getenv("SESSION_EXPIRY_HOURS", "24"))

# Generate a random admin key if none is set (printed to logs so you can copy it)
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY")
if not ADMIN_API_KEY:
    ADMIN_API_KEY = uuid.uuid4().hex
    logger.warning(
        "ADMIN_API_KEY env var not set. Generated for this run: %s  "
        "(add it to your .env to keep it stable)",
        ADMIN_API_KEY,
    )


@app.teardown_appcontext
def _cleanup_db(exc=None):
    db_session.remove()


# ── Auth decorator ─────────────────────────────────────────────────────────────
def require_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        key = request.headers.get("X-Admin-Key", "")
        if not key or key != ADMIN_API_KEY:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated


# ── DB helpers ─────────────────────────────────────────────────────────────────
def _get_tenant(tenant_id: str) -> Optional[Tenant]:
    return db_session.execute(
        select(Tenant).where(Tenant.id == tenant_id, Tenant.is_active == True)
    ).scalar_one_or_none()


def _get_or_create_session(
    tenant_id: str, user_id: str, platform: str
) -> Tuple[ChatSession, bool]:
    """Returns (session, was_just_created)."""
    session = db_session.execute(
        select(ChatSession).where(
            ChatSession.tenant_id == tenant_id,
            ChatSession.user_id == user_id,
        )
    ).scalar_one_or_none()

    if session:
        # Expire stale sessions so the user can start fresh
        age = (datetime.now(timezone.utc) - session.updated_at.replace(tzinfo=timezone.utc)).total_seconds()
        if age > SESSION_EXPIRY_HOURS * 3600:
            db_session.delete(session)
            db_session.commit()
            session = None

    if session is None:
        session = ChatSession(tenant_id=tenant_id, user_id=user_id, platform=platform)
        db_session.add(session)
        db_session.commit()
        db_session.refresh(session)
        return session, True

    return session, False


def _save_session(session: ChatSession):
    session.updated_at = datetime.now(timezone.utc)
    db_session.merge(session)
    db_session.commit()


def _delete_session(session: ChatSession):
    obj = db_session.merge(session)
    db_session.delete(obj)
    db_session.commit()


# ── Services ───────────────────────────────────────────────────────────────────
def _groq_client(tenant: Tenant) -> Groq:
    key = tenant.groq_api_key or PLATFORM_GROQ_KEY
    if not key:
        raise RuntimeError("No Groq API key configured")
    return Groq(api_key=key)


def get_ai_closing_message(tenant: Tenant, collected_data: dict) -> str:
    """Call Groq to generate a personalised closing message."""
    try:
        summary = ", ".join(f"{k}: {v}" for k, v in collected_data.items())
        response = _groq_client(tenant).chat.completions.create(
            model=tenant.model,
            messages=[
                {"role": "system", "content": _render(tenant.system_prompt, tenant)},
                {
                    "role": "user",
                    "content": f"User details: {summary}. Write a short warm closing message.",
                },
            ],
            max_tokens=200,
        )
        return response.choices[0].message.content.strip()
    except Exception as exc:
        logger.error("Groq error (tenant=%s): %s", tenant.id, exc)
        return f"Thank you! The {tenant.business_name} team will be in touch shortly."


def save_to_sheet(tenant: Tenant, data_dict: dict):
    """Append one row to the tenant's Google Sheet."""
    if not tenant.google_credentials or not tenant.spreadsheet_name:
        logger.info("Sheets skipped for tenant %s (no credentials or sheet name)", tenant.id)
        return
    try:
        gc = gspread.service_account_from_dict(tenant.google_credentials)
        sheet = gc.open(tenant.spreadsheet_name).sheet1

        # Auto-create header row the first time a lead lands in a new sheet
        if not sheet.cell(1, 1).value:
            headers = [_prettify_header(s["id"]) for s in tenant.steps] + ["Timestamp"]
            sheet.insert_row(headers, 1)
            logger.info("Created header row for tenant %s", tenant.id)

        step_ids = [s["id"] for s in tenant.steps]
        row = [data_dict.get(sid, "N/A") for sid in step_ids]
        row.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        sheet.append_row(row)
        logger.info("Sheet row saved (tenant=%s)", tenant.id)
    except Exception as exc:
        logger.error("Sheets error (tenant=%s): %s", tenant.id, exc)


def _send_telegram(tenant: Tenant, chat_id, text: str):
    """Post a message back to a Telegram chat via the Bot API."""
    token = tenant.telegram_bot_token
    if not token:
        logger.error("No Telegram token for tenant %s", tenant.id)
        return
    try:
        http_requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=10,
        )
    except Exception as exc:
        logger.error("Telegram send error (tenant=%s): %s", tenant.id, exc)


# ── Core conversation logic ────────────────────────────────────────────────────
def _sanitize(text: str, max_len: int = 500) -> str:
    return str(text).strip()[:max_len]


def _prettify_header(field_id: str) -> str:
    """'fitness_goal' → 'Fitness Goal'"""
    return field_id.replace("_", " ").title()


def _render(text: str, tenant: Tenant) -> str:
    """Substitute {business_name} placeholders so templates stay reusable across clients."""
    return text.replace("{business_name}", tenant.business_name)


def process_message(
    tenant: Tenant, session: ChatSession, message: str
) -> Tuple[Optional[str], bool]:
    """
    Save the user's answer for the current step, advance, and return
    (next_question_or_None, is_conversation_done).
    Mutates `session` in-place; caller is responsible for calling _save_session().
    """
    steps = tenant.steps
    step_index = session.step_index

    if step_index >= len(steps):
        return None, True  # Guard: already finished

    # Persist the answer to the question we most recently asked
    if message:
        data = dict(session.data)  # copy triggers SQLAlchemy change detection
        data[steps[step_index]["id"]] = _sanitize(message)
        session.data = data

    next_index = step_index + 1
    session.step_index = next_index

    if next_index < len(steps):
        return _render(steps[next_index]["question"], tenant), False
    return None, True


def _finish_conversation(tenant: Tenant, session: ChatSession) -> str:
    """Persist data, delete session, return AI closing message."""
    collected = dict(session.data)
    _delete_session(session)
    save_to_sheet(tenant, collected)
    return get_ai_closing_message(tenant, collected)


def _verify_twilio_signature(auth_token: str, req) -> bool:
    """
    Verify that a POST request genuinely came from Twilio.
    Twilio signs each request with HMAC-SHA1 using your auth token.
    https://www.twilio.com/docs/usage/webhooks/webhooks-security
    """
    signature = req.headers.get("X-Twilio-Signature", "")
    if not signature:
        return False

    # Build the string Twilio signed: URL + sorted POST params concatenated
    sorted_params = "".join(
        f"{k}{req.form.get(k)}" for k in sorted(req.form.keys())
    )
    to_sign = (req.url + sorted_params).encode("utf-8")

    mac = hmac.new(auth_token.encode("utf-8"), to_sign, hashlib.sha1)
    expected = base64.b64encode(mac.digest()).decode("utf-8")
    return hmac.compare_digest(expected, signature)


def _twiml(text: str):
    """Wrap a reply in Twilio TwiML XML."""
    safe = (
        text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
    )
    xml = f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{safe}</Message></Response>'
    resp = make_response(xml, 200)
    resp.headers["Content-Type"] = "text/xml"
    return resp


# ── Webhook routes ─────────────────────────────────────────────────────────────
@app.route("/health")
def health():
    return jsonify({"status": "ok", "ts": datetime.now(timezone.utc).isoformat()})


@app.route("/webhook/<tenant_id>", methods=["POST"])
@limiter.limit("30 per minute")
def generic_webhook(tenant_id: str):
    """Generic JSON webhook — integrate with any platform."""
    tenant = _get_tenant(tenant_id)
    if not tenant:
        return jsonify({"error": "Tenant not found"}), 404
    if not tenant.steps:
        return jsonify({"error": "Bot not configured (no steps)"}), 503

    body = request.get_json(silent=True) or {}
    raw_uid = _sanitize(str(body.get("user_id", "")), 100)
    if not raw_uid:
        return jsonify({"error": "user_id is required"}), 400

    message = _sanitize(str(body.get("message", "")), 500)
    session, just_started = _get_or_create_session(tenant_id, f"wh:{raw_uid}", "webhook")

    if just_started:
        _save_session(session)
        return jsonify({"reply": _render(tenant.steps[0]["question"], tenant)})

    reply, done = process_message(tenant, session, message)
    if done:
        reply = _finish_conversation(tenant, session)
    else:
        _save_session(session)

    return jsonify({"reply": reply})


@app.route("/webhook/whatsapp/<tenant_id>", methods=["POST"])
@limiter.limit("60 per minute")
def whatsapp_webhook(tenant_id: str):
    """Twilio WhatsApp webhook — configure this URL in your Twilio console."""
    tenant = _get_tenant(tenant_id)
    if not tenant:
        return "Tenant not found", 404
    if not tenant.steps:
        return _twiml("Sorry, this bot is not configured yet.")

    # Verify the request came from Twilio (skip only if auth token not configured — dev mode)
    if tenant.twilio_auth_token:
        if not _verify_twilio_signature(tenant.twilio_auth_token, request):
            logger.warning("Twilio signature verification failed for tenant %s", tenant_id)
            return "Forbidden", 403
    else:
        logger.warning("twilio_auth_token not set for tenant %s — skipping verification (dev mode)", tenant_id)

    from_number = _sanitize(request.form.get("From", ""), 30)
    body_text = _sanitize(request.form.get("Body", ""), 500)

    if not from_number:
        return _twiml("Sorry, we couldn't identify your number.")

    session, just_started = _get_or_create_session(tenant_id, f"wa:{from_number}", "whatsapp")

    if just_started:
        _save_session(session)
        return _twiml(_render(tenant.steps[0]["question"], tenant))

    reply, done = process_message(tenant, session, body_text)
    if done:
        reply = _finish_conversation(tenant, session)
    else:
        _save_session(session)

    return _twiml(reply)


@app.route("/webhook/telegram/<tenant_id>", methods=["POST"])
@limiter.limit("60 per minute")
def telegram_webhook(tenant_id: str):
    """Telegram Bot webhook — set via /admin/tenants/<id>/setup-telegram."""
    tenant = _get_tenant(tenant_id)
    if not tenant:
        return jsonify({"ok": False, "error": "Tenant not found"}), 404
    if not tenant.steps:
        return jsonify({"ok": True})

    update = request.get_json(silent=True) or {}
    msg_obj = update.get("message") or update.get("edited_message")
    if not msg_obj:
        return jsonify({"ok": True})  # Ignore channel posts, callback queries, etc.

    chat_id = msg_obj.get("chat", {}).get("id")
    text = _sanitize(msg_obj.get("text", ""), 500)

    if not chat_id:
        return jsonify({"ok": True})

    session, just_started = _get_or_create_session(tenant_id, f"tg:{chat_id}", "telegram")

    if just_started:
        _save_session(session)
        _send_telegram(tenant, chat_id, _render(tenant.steps[0]["question"], tenant))
        return jsonify({"ok": True})

    reply, done = process_message(tenant, session, text)
    if done:
        reply = _finish_conversation(tenant, session)
    else:
        _save_session(session)

    _send_telegram(tenant, chat_id, reply)
    return jsonify({"ok": True})


# ── Admin API ──────────────────────────────────────────────────────────────────
@app.route("/admin/tenants", methods=["POST"])
@require_admin
def create_tenant():
    body = request.get_json(silent=True) or {}

    if not body.get("business_name") or not body.get("steps"):
        return jsonify({"error": "business_name and steps are required"}), 400

    steps = body["steps"]
    if not isinstance(steps, list) or not all(
        isinstance(s, dict) and "id" in s and "question" in s for s in steps
    ):
        return jsonify({"error": "steps must be a list of {id, question} objects"}), 400

    tenant = Tenant(
        business_name=body["business_name"],
        spreadsheet_name=body.get("spreadsheet_name", ""),
        model=body.get("model", "meta-llama/llama-4-scout-17b-16e-instruct"),
        system_prompt=body.get("system_prompt", "You are a helpful assistant."),
        steps=steps,
        google_credentials=body.get("google_credentials"),
        groq_api_key=body.get("groq_api_key"),
        telegram_bot_token=body.get("telegram_bot_token"),
        twilio_auth_token=body.get("twilio_auth_token"),
    )
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)
    logger.info("Created tenant %s (%s)", tenant.id, tenant.business_name)

    return jsonify({
        "id": tenant.id,
        "api_key": tenant.api_key,
        "business_name": tenant.business_name,
        "webhooks": {
            "generic":   f"/webhook/{tenant.id}",
            "whatsapp":  f"/webhook/whatsapp/{tenant.id}",
            "telegram":  f"/webhook/telegram/{tenant.id}",
        },
    }), 201


@app.route("/admin/tenants", methods=["GET"])
@require_admin
def list_tenants():
    tenants = db_session.execute(select(Tenant)).scalars().all()
    return jsonify([{
        "id": t.id,
        "business_name": t.business_name,
        "is_active": t.is_active,
        "created_at": t.created_at.isoformat(),
    } for t in tenants])


@app.route("/admin/tenants/<tenant_id>", methods=["GET"])
@require_admin
def get_tenant_detail(tenant_id: str):
    t = db_session.execute(
        select(Tenant).where(Tenant.id == tenant_id)
    ).scalar_one_or_none()
    if not t:
        return jsonify({"error": "Not found"}), 404
    return jsonify({
        "id": t.id,
        "api_key": t.api_key,
        "business_name": t.business_name,
        "spreadsheet_name": t.spreadsheet_name,
        "model": t.model,
        "steps": t.steps,
        "is_active": t.is_active,
        "created_at": t.created_at.isoformat(),
        "webhooks": {
            "generic":  f"/webhook/{t.id}",
            "whatsapp": f"/webhook/whatsapp/{t.id}",
            "telegram": f"/webhook/telegram/{t.id}",
        },
    })


@app.route("/admin/tenants/<tenant_id>", methods=["PATCH"])
@require_admin
def update_tenant(tenant_id: str):
    t = db_session.execute(
        select(Tenant).where(Tenant.id == tenant_id)
    ).scalar_one_or_none()
    if not t:
        return jsonify({"error": "Not found"}), 404

    body = request.get_json(silent=True) or {}
    updatable = {
        "business_name", "spreadsheet_name", "model", "system_prompt",
        "steps", "google_credentials", "groq_api_key",
        "telegram_bot_token", "twilio_auth_token", "is_active",
    }
    for field in updatable:
        if field in body:
            setattr(t, field, body[field])
    db_session.commit()
    return jsonify({"success": True})


@app.route("/admin/tenants/<tenant_id>", methods=["DELETE"])
@require_admin
def deactivate_tenant(tenant_id: str):
    t = db_session.execute(
        select(Tenant).where(Tenant.id == tenant_id)
    ).scalar_one_or_none()
    if not t:
        return jsonify({"error": "Not found"}), 404
    t.is_active = False
    db_session.commit()
    logger.info("Deactivated tenant %s", tenant_id)
    return jsonify({"success": True})


@app.route("/admin/tenants/<tenant_id>/setup-telegram", methods=["POST"])
@require_admin
def setup_telegram_webhook(tenant_id: str):
    """
    Convenience endpoint: registers your webhook URL with Telegram.
    Body: {"base_url": "https://your-deployed-app.com"}
    """
    t = db_session.execute(
        select(Tenant).where(Tenant.id == tenant_id)
    ).scalar_one_or_none()
    if not t:
        return jsonify({"error": "Not found"}), 404
    if not t.telegram_bot_token:
        return jsonify({"error": "tenant has no telegram_bot_token set"}), 400

    body = request.get_json(silent=True) or {}
    base_url = body.get("base_url", "").rstrip("/")
    if not base_url:
        return jsonify({"error": "base_url is required"}), 400

    webhook_url = f"{base_url}/webhook/telegram/{tenant_id}"
    try:
        resp = http_requests.post(
            f"https://api.telegram.org/bot{t.telegram_bot_token}/setWebhook",
            json={"url": webhook_url},
            timeout=10,
        )
        data = resp.json()
        if data.get("ok"):
            logger.info("Telegram webhook set for tenant %s → %s", tenant_id, webhook_url)
            return jsonify({"success": True, "webhook_url": webhook_url})
        return jsonify({"success": False, "telegram_response": data}), 502
    except Exception as exc:
        logger.error("Telegram setup error (tenant=%s): %s", tenant_id, exc)
        return jsonify({"error": str(exc)}), 502


# ── Error handlers ─────────────────────────────────────────────────────────────
@app.errorhandler(429)
def rate_limit_error(e):
    return jsonify({"error": "Too many requests — please slow down."}), 429


@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(500)
def internal_error(e):
    logger.exception("Unhandled exception")
    return jsonify({"error": "Internal server error"}), 500


# ── Startup: seed default tenant from config.json (first run only) ─────────────
def _seed_default_tenant():
    if not os.path.exists("config.json"):
        return

    tenant_count = db_session.execute(select(func.count(Tenant.id))).scalar()
    if tenant_count > 0:
        return  # Already have tenants; skip seeding

    try:
        with open("config.json") as f:
            cfg = json.load(f)

        # Env var takes priority (Railway/Render); file is the local-dev fallback
        google_creds = None
        _creds_env = os.getenv("GOOGLE_CREDENTIALS_JSON")
        if _creds_env:
            google_creds = json.loads(_creds_env)
        elif os.path.exists("credentials.json"):
            with open("credentials.json") as f:
                google_creds = json.load(f)

        t = Tenant(
            business_name=cfg.get("business_name", "Default"),
            spreadsheet_name=cfg.get("spreadsheet_name", ""),
            model=cfg.get("model", "meta-llama/llama-4-scout-17b-16e-instruct"),
            system_prompt=cfg.get("system_prompt", "You are a helpful assistant."),
            steps=cfg.get("steps", []),
            google_credentials=google_creds,
        )
        db_session.add(t)
        db_session.commit()
        db_session.refresh(t)
        logger.info(
            "Seeded default tenant: %s  id=%s  api_key=%s",
            t.business_name, t.id, t.api_key,
        )
    except Exception as exc:
        logger.error("Failed to seed default tenant: %s", exc)


with app.app_context():
    _seed_default_tenant()


if __name__ == "__main__":
    app.run(port=5000, debug=True)
