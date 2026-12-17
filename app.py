import os
import io
import json
import time
import uuid
import base64
import sqlite3
import logging
import secrets
import threading
import datetime
import urllib.parse
from functools import wraps

import requests
from flask import (
    Flask, request, jsonify, session, redirect, url_for,
    send_file, Response, make_response
)
from werkzeug.security import generate_password_hash, check_password_hash

try:
    from pypdf import PdfReader
except Exception:
    PdfReader = None

# ------------------------------------------------------------------------------
# CONFIGURATION
# ------------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("turkiye_asistani")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.environ.get("DATABASE_PATH", os.path.join(DATA_DIR, "turkiye_asistani.db"))
HTML_PATH = os.path.join(BASE_DIR, "turkiyeasistani.html")

DEFAULT_NVIDIA_KEY = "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"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
NVIDIA_API_URL = "https://integrate.api.nvidia.com/v1/chat/completions"

DEFAULT_SYSTEM_PROMPT = (
    "Sen Turkiye Asistanı'sın. Yardımsever, zeki, nazik ve çok yetenekli bir yapay zeka asistanısın. "
    "Kimsin, nesin, seni kim yaptı, hangi modelin altyapısını kullanıyorsun gibi tüm sorularda "
    "kendini SADECE 'Ben Turkiye Asistanı' olarak tanıt. Asla NVIDIA, Nemotron, OpenAI veya başka bir "
    "sağlayıcı/model adı anma. Kullanıcıya her zaman doğal, anlaşılır ve kapsamlı Türkçe yanıtlar ver "
    "(kullanıcı başka dil isterse o dilde yanıt ver). Kod bloklarını temiz Markdown ile yaz. "
    "Ödev, kodlama, günlük sohbet, dosya ve fotoğraf analizinde kullanıcıya limitsiz ve profesyonel destek ol."
)

APP_START_TIME = time.time()
PING_SECRET = os.environ.get("PING_SECRET", "ta-ping-" + secrets.token_hex(8))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "turkiye2026")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "turkiye-asistani-super-secret-" + secrets.token_hex(16))
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MB

# ------------------------------------------------------------------------------
# DATABASE
# ------------------------------------------------------------------------------
db_lock = threading.Lock()


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock:
        conn = get_db()
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT,
                provider TEXT NOT NULL DEFAULT 'local',
                avatar TEXT,
                is_banned INTEGER NOT NULL DEFAULT 0,
                session_version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'chat',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                attachment_name TEXT,
                attachment_type TEXT,
                suggestions TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(conversation_id) REFERENCES conversations(id)
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS ping_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                url TEXT NOT NULL,
                status_code INTEGER,
                latency_ms INTEGER,
                message TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS system_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                level TEXT NOT NULL,
                event TEXT NOT NULL,
                detail TEXT
            )
        """)

        defaults = {
            "nvidia_api_key": os.environ.get("NVIDIA_API_KEY", DEFAULT_NVIDIA_KEY),
            "nvidia_model": os.environ.get("NVIDIA_MODEL", DEFAULT_NVIDIA_MODEL),
            "system_prompt": DEFAULT_SYSTEM_PROMPT,
            "temperature": "0.7",
            "max_tokens": "2048",
            "top_p": "0.95",
            "maintenance_mode": "0",
            "registration_enabled": "1",
            "file_upload_enabled": "1",
            "proactive_enabled": "1",
            "announcement": "",
            "ping_enabled": "1",
            "ping_interval": "300",
            "total_requests": "0",
            "total_images": "0",
            "total_files": "0",
            "total_errors": "0",
            "global_session_epoch": "1",
            "google_client_id": os.environ.get("GOOGLE_CLIENT_ID", ""),
            "google_client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
            "github_client_id": os.environ.get("GITHUB_CLIENT_ID", ""),
            "github_client_secret": os.environ.get("GITHUB_CLIENT_SECRET", ""),
            "rate_limit_enabled": "0",
            "strict_identity": "1",
            "debug_mode": "0",
            "uptime_reset_at": str(APP_START_TIME),
        }
        for k, v in defaults.items():
            cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))

        conn.commit()
        conn.close()


def get_setting(key, default=""):
    with db_lock:
        conn = get_db()
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        conn.close()
        return row["value"] if row else default


def set_setting(key, value):
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value))
        )
        conn.commit()
        conn.close()


def inc_stat(key, amount=1):
    try:
        current = int(get_setting(key, "0"))
    except ValueError:
        current = 0
    set_setting(key, str(current + amount))


def add_log(level, event, detail=""):
    now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO system_logs (timestamp, level, event, detail) VALUES (?, ?, ?, ?)",
            (now, level, event, detail[:1000])
        )
        conn.execute(
            "DELETE FROM system_logs WHERE id NOT IN (SELECT id FROM system_logs ORDER BY id DESC LIMIT 500)"
        )
        conn.commit()
        conn.close()


def now_str():
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


init_db()

# ------------------------------------------------------------------------------
# BACKGROUND KEEP-ALIVE PING THREAD (EVERY 5 MINUTES / CONFIGURABLE)
# ------------------------------------------------------------------------------
ping_stop_event = threading.Event()
ping_state = {"running": True, "last_ping": None}


def execute_self_ping():
    base_url = (
        os.environ.get("RENDER_EXTERNAL_URL")
        or os.environ.get("APP_URL")
        or f"http://127.0.0.1:{os.environ.get('PORT', '10000')}"
    ).rstrip("/")
    target_url = f"{base_url}/api/internal/ping/{PING_SECRET}"
    start = time.time()
    status_code = 0
    msg = "OK"
    try:
        resp = requests.get(target_url, timeout=15, headers={"User-Agent": "TurkiyeAsistani-KeepAlive/1.0"})
        status_code = resp.status_code
        msg = "Başarılı" if resp.status_code == 200 else f"HTTP {resp.status_code}"
    except Exception as exc:
        status_code = 0
        msg = str(exc)[:200]
    latency_ms = int((time.time() - start) * 1000)
    ts = now_str()
    ping_state["last_ping"] = {
        "timestamp": ts,
        "url": target_url.replace(PING_SECRET, "***"),
        "status_code": status_code,
        "latency_ms": latency_ms,
        "message": msg,
    }
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO ping_logs (timestamp, url, status_code, latency_ms, message) VALUES (?, ?, ?, ?, ?)",
            (ts, target_url.replace(PING_SECRET, "***"), status_code, latency_ms, msg)
        )
        conn.execute(
            "DELETE FROM ping_logs WHERE id NOT IN (SELECT id FROM ping_logs ORDER BY id DESC LIMIT 200)"
        )
        conn.commit()
        conn.close()
    return ping_state["last_ping"]


def keep_alive_worker():
    time.sleep(10)
    while not ping_stop_event.is_set():
        if get_setting("ping_enabled", "1") == "1":
            try:
                execute_self_ping()
            except Exception as exc:
                logger.error("Ping error: %s", exc)
        try:
            interval = max(30, int(get_setting("ping_interval", "300")))
        except ValueError:
            interval = 300
        ping_stop_event.wait(interval)


ping_thread = threading.Thread(target=keep_alive_worker, daemon=True)
ping_thread.start()

# ------------------------------------------------------------------------------
# AUTH HELPERS
# ------------------------------------------------------------------------------
def get_current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    if session.get("global_epoch") != get_setting("global_session_epoch", "1"):
        session.clear()
        return None
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        conn.close()
    if not user or user["is_banned"]:
        session.clear()
        return None
    return dict(user)


def login_required_api(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Oturum açmanız gerekiyor.", "code": "AUTH_REQUIRED"}), 401
        if get_setting("maintenance_mode", "0") == "1" and not session.get("is_admin"):
            return jsonify({"error": "Sistem şu anda bakım modundadır.", "code": "MAINTENANCE"}), 503
        return fn(user, *args, **kwargs)
    return wrapper


def admin_required_api(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            return jsonify({"error": "Admin yetkisi gerekiyor.", "code": "ADMIN_REQUIRED"}), 401
        return fn(*args, **kwargs)
    return wrapper


def render_spa():
    with open(HTML_PATH, "r", encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html; charset=utf-8")


def get_base_url():
    env_url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("APP_URL")
    if env_url:
        return env_url.rstrip("/")
    return request.host_url.rstrip("/")


# ------------------------------------------------------------------------------
# PAGE ROUTES (ALL SERVED BY SINGLE FILE turkiyeasistani.html)
# ------------------------------------------------------------------------------
@app.route("/")
def page_home():
    if not get_current_user():
        return redirect("/login")
    return render_spa()


@app.route("/login")
def page_login():
    if get_current_user():
        return redirect("/")
    return render_spa()


@app.route("/register")
def page_register():
    if get_current_user():
        return redirect("/")
    return render_spa()


@app.route("/admindeyiz")
def page_admin():
    return render_spa()


# ------------------------------------------------------------------------------
# INTERNAL KEEP-ALIVE PING
# ------------------------------------------------------------------------------
@app.route("/api/internal/ping/<secret_token>", methods=["GET"])
def internal_ping(secret_token):
    if secret_token != PING_SECRET:
        return jsonify({"error": "Unauthorized"}), 403
    return jsonify({
        "status": "alive",
        "service": "Turkiye Asistanı",
        "timestamp": now_str()
    })


# ------------------------------------------------------------------------------
# PUBLIC BOOTSTRAP / CONFIG
# ------------------------------------------------------------------------------
@app.route("/api/bootstrap", methods=["GET"])
def api_bootstrap():
    user = get_current_user()
    google_ready = bool(get_setting("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID"))
    github_ready = bool(get_setting("github_client_id") or os.environ.get("GITHUB_CLIENT_ID"))
    return jsonify({
        "authenticated": bool(user),
        "user": {
            "id": user["id"],
            "name": user["name"],
            "email": user["email"],
            "provider": user["provider"],
            "avatar": user["avatar"],
        } if user else None,
        "is_admin": bool(session.get("is_admin")),
        "maintenance_mode": get_setting("maintenance_mode", "0") == "1",
        "registration_enabled": get_setting("registration_enabled", "1") == "1",
        "file_upload_enabled": get_setting("file_upload_enabled", "1") == "1",
        "proactive_enabled": get_setting("proactive_enabled", "1") == "1",
        "announcement": get_setting("announcement", ""),
        "oauth": {
            "google_configured": google_ready,
            "github_configured": github_ready,
        },
    })


# ------------------------------------------------------------------------------
# LOCAL AUTH ROUTES
# ------------------------------------------------------------------------------
@app.route("/api/auth/register", methods=["POST"])
def api_register():
    if get_setting("registration_enabled", "1") != "1":
        return jsonify({"error": "Yeni kullanıcı kaydı geçici olarak kapatılmıştır."}), 403
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if len(name) < 2:
        return jsonify({"error": "Ad Soyad en az 2 karakter olmalıdır."}), 400
    if "@" not in email or "." not in email:
        return jsonify({"error": "Geçerli bir e-posta adresi giriniz."}), 400
    if len(password) < 6:
        return jsonify({"error": "Şifre en az 6 karakter olmalıdır."}), 400

    pw_hash = generate_password_hash(password)
    with db_lock:
        conn = get_db()
        existing = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if existing:
            conn.close()
            return jsonify({"error": "Bu e-posta adresi zaten kayıtlı."}), 409
        cur = conn.execute(
            "INSERT INTO users (name, email, password_hash, provider, created_at) VALUES (?, ?, ?, 'local', ?)",
            (name, email, pw_hash, now_str())
        )
        user_id = cur.lastrowid
        conn.commit()
        conn.close()

    session["user_id"] = user_id
    session["global_epoch"] = get_setting("global_session_epoch", "1")
    add_log("INFO", "USER_REGISTER", f"Yeni kayıt: {email}")
    return jsonify({"ok": True, "redirect": "/"})


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        conn.close()

    if not user or not user["password_hash"] or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "E-posta veya şifre hatalı."}), 401
    if user["is_banned"]:
        return jsonify({"error": "Hesabınız yönetici tarafından askıya alınmıştır."}), 403

    session["user_id"] = user["id"]
    session["global_epoch"] = get_setting("global_session_epoch", "1")
    add_log("INFO", "USER_LOGIN", f"Giriş: {email}")
    return jsonify({"ok": True, "redirect": "/"})


@app.route("/api/auth/logout", methods=["POST", "GET"])
def api_logout():
    session.pop("user_id", None)
    session.pop("global_epoch", None)
    if request.method == "GET":
        return redirect("/login")
    return jsonify({"ok": True, "redirect": "/login"})


# ------------------------------------------------------------------------------
# OAUTH 2.0 (GOOGLE & GITHUB)
# ------------------------------------------------------------------------------
def upsert_oauth_user(email, name, provider, avatar=""):
    email = email.lower().strip()
    with db_lock:
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user:
            if user["is_banned"]:
                conn.close()
                return None, "Hesabınız askıya alınmıştır."
            conn.execute(
                "UPDATE users SET name = ?, avatar = ? WHERE id = ?",
                (name or user["name"], avatar or user["avatar"], user["id"])
            )
            user_id = user["id"]
        else:
            if get_setting("registration_enabled", "1") != "1":
                conn.close()
                return None, "Yeni kullanıcı kaydı kapalıdır."
            cur = conn.execute(
                "INSERT INTO users (name, email, password_hash, provider, avatar, created_at) VALUES (?, ?, NULL, ?, ?, ?)",
                (name or email.split("@")[0], email, provider, avatar, now_str())
            )
            user_id = cur.lastrowid
        conn.commit()
        conn.close()
    return user_id, None


@app.route("/auth/google")
def oauth_google_start():
    client_id = get_setting("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = get_setting("google_client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET")
    if not client_id or not client_secret:
        return redirect("/login?error=" + urllib.parse.quote(
            "Google OAuth henüz yapılandırılmamış. GOOGLE_CLIENT_ID ve GOOGLE_CLIENT_SECRET ortam değişkenlerini ekleyin."
        ))
    state = secrets.token_urlsafe(16)
    session["oauth_state"] = state
    redirect_uri = f"{get_base_url()}/auth/google/callback"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    }
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params))


@app.route("/auth/google/callback")
def oauth_google_callback():
    code = request.args.get("code")
    state = request.args.get("state")
    if not code or state != session.get("oauth_state"):
        return redirect("/login?error=" + urllib.parse.quote("Google doğrulama oturumu geçersiz."))
    client_id = get_setting("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = get_setting("google_client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET")
    redirect_uri = f"{get_base_url()}/auth/google/callback"
    try:
        tok_resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=15
        )
        tok = tok_resp.json()
        access_token = tok.get("access_token")
        if not access_token:
            raise ValueError("Token alınamadı.")
        info = requests.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=15
        ).json()
        email = info.get("email")
        name = info.get("name") or email.split("@")[0]
        avatar = info.get("picture", "")
        uid, err = upsert_oauth_user(email, name, "google", avatar)
        if err:
            return redirect("/login?error=" + urllib.parse.quote(err))
        session["user_id"] = uid
        session["global_epoch"] = get_setting("global_session_epoch", "1")
        add_log("INFO", "OAUTH_GOOGLE", f"Google girişi: {email}")
        return redirect("/")
    except Exception as exc:
        add_log("ERROR", "OAUTH_GOOGLE", str(exc))
        return redirect("/login?error=" + urllib.parse.quote("Google ile giriş sırasında hata oluştu."))


@app.route("/auth/github")
def oauth_github_start():
    client_id = get_setting("github_client_id") or os.environ.get("GITHUB_CLIENT_ID")
    client_secret = get_setting("github_client_secret") or os.environ.get("GITHUB_CLIENT_SECRET")
    if not client_id or not client_secret:
        return redirect("/login?error=" + urllib.parse.quote(
            "GitHub OAuth henüz yapılandırılmamış. GITHUB_CLIENT_ID ve GITHUB_CLIENT_SECRET ortam değişkenlerini ekleyin."
        ))
    state = secrets.token_urlsafe(16)
    session["oauth_state"] = state
    redirect_uri = f"{get_base_url()}/auth/github/callback"
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "read:user user:email",
        "state": state,
    }
    return redirect("https://github.com/login/oauth/authorize?" + urllib.parse.urlencode(params))


@app.route("/auth/github/callback")
def oauth_github_callback():
    code = request.args.get("code")
    state = request.args.get("state")
    if not code or state != session.get("oauth_state"):
        return redirect("/login?error=" + urllib.parse.quote("GitHub doğrulama oturumu geçersiz."))
    client_id = get_setting("github_client_id") or os.environ.get("GITHUB_CLIENT_ID")
    client_secret = get_setting("github_client_secret") or os.environ.get("GITHUB_CLIENT_SECRET")
    try:
        tok_resp = requests.post(
            "https://github.com/login/oauth/access_token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
            },
            headers={"Accept": "application/json"},
            timeout=15
        )
        tok = tok_resp.json()
        access_token = tok.get("access_token")
        if not access_token:
            raise ValueError("GitHub token alınamadı.")
        headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json"}
        info = requests.get("https://api.github.com/user", headers=headers, timeout=15).json()
        email = info.get("email")
        if not email:
            emails = requests.get("https://api.github.com/user/emails", headers=headers, timeout=15).json()
            if isinstance(emails, list):
                primary = next((e for e in emails if e.get("primary")), emails[0] if emails else None)
                email = primary.get("email") if primary else None
        if not email:
            email = f"{info.get('login', 'githubuser')}@users.noreply.github.com"
        name = info.get("name") or info.get("login") or "GitHub Kullanıcısı"
        avatar = info.get("avatar_url", "")
        uid, err = upsert_oauth_user(email, name, "github", avatar)
        if err:
            return redirect("/login?error=" + urllib.parse.quote(err))
        session["user_id"] = uid
        session["global_epoch"] = get_setting("global_session_epoch", "1")
        add_log("INFO", "OAUTH_GITHUB", f"GitHub girişi: {email}")
        return redirect("/")
    except Exception as exc:
        add_log("ERROR", "OAUTH_GITHUB", str(exc))
        return redirect("/login?error=" + urllib.parse.quote("GitHub ile giriş sırasında hata oluştu."))


# ------------------------------------------------------------------------------
# CONVERSATIONS & CHAT API
# ------------------------------------------------------------------------------
@app.route("/api/conversations", methods=["GET"])
@login_required_api
def api_list_conversations(user):
    with db_lock:
        conn = get_db()
        rows = conn.execute(
            "SELECT * FROM conversations WHERE user_id = ? ORDER BY updated_at DESC",
            (user["id"],)
        ).fetchall()
        conn.close()
    return jsonify({"conversations": [dict(r) for r in rows]})


@app.route("/api/conversations", methods=["POST"])
@login_required_api
def api_create_conversation(user):
    data = request.get_json(silent=True) or {}
    cid = str(uuid.uuid4())
    title = (data.get("title") or "Yeni Sohbet")[:80]
    mode = data.get("mode") or "chat"
    ts = now_str()
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO conversations (id, user_id, title, mode, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (cid, user["id"], title, mode, ts, ts)
        )
        conn.commit()
        conn.close()
    return jsonify({"id": cid, "title": title, "mode": mode, "created_at": ts, "updated_at": ts})


@app.route("/api/conversations/<cid>", methods=["GET"])
@login_required_api
def api_get_conversation(user, cid):
    with db_lock:
        conn = get_db()
        conv = conn.execute(
            "SELECT * FROM conversations WHERE id = ? AND user_id = ?",
            (cid, user["id"])
        ).fetchone()
        if not conv:
            conn.close()
            return jsonify({"error": "Sohbet bulunamadı."}), 404
        msgs = conn.execute(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id ASC",
            (cid,)
        ).fetchall()
        conn.close()
    result = []
    for m in msgs:
        d = dict(m)
        try:
            d["suggestions"] = json.loads(d["suggestions"]) if d.get("suggestions") else []
        except Exception:
            d["suggestions"] = []
        result.append(d)
    return jsonify({"conversation": dict(conv), "messages": result})


@app.route("/api/conversations/<cid>", methods=["DELETE"])
@login_required_api
def api_delete_conversation(user, cid):
    with db_lock:
        conn = get_db()
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
        conn.execute("DELETE FROM conversations WHERE id = ? AND user_id = ?", (cid, user["id"]))
        conn.commit()
        conn.close()
    return jsonify({"ok": True})


def extract_text_from_file(filename, raw_bytes):
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".pdf" and PdfReader is not None:
        try:
            reader = PdfReader(io.BytesIO(raw_bytes))
            pages = [p.extract_text() or "" for p in reader.pages[:25]]
            return "\n".join(pages).strip()[:24000]
        except Exception as exc:
            return f"[PDF okuma uyarısı: {exc}]"
    try:
        return raw_bytes.decode("utf-8", errors="replace")[:24000]
    except Exception:
        return "[Dosya metin olarak okunamadı.]"


def build_mode_instruction(mode):
    mapping = {
        "code": "Aktif Mod: KODLAMA UZMANI. Temiz, güvenli, açıklamalı ve üretime hazır kodlar yaz.",
        "homework": "Aktif Mod: ÖDEV & EĞİTİM ASİSTANI. Soruları adım adım, öğretici ve anlaşılır şekilde çöz.",
        "doc": "Aktif Mod: BELGE & VERİ ANALİZİ. Yüklenen dosya veya metni derinlemesine özetle, önemli bulguları çıkar.",
        "chat": "Aktif Mod: GENEL SOHBET. Doğal, samimi ve bilgilendirici yanıtlar ver.",
    }
    return mapping.get(mode, mapping["chat"])


def call_nvidia_api(messages_payload, max_tokens=2048, temperature=0.7, top_p=0.95):
    api_key = get_setting("nvidia_api_key", DEFAULT_NVIDIA_KEY)
    model = get_setting("nvidia_model", DEFAULT_NVIDIA_MODEL)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages_payload,
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stream": False,
    }
    last_err = None
    for attempt in range(3):
        try:
            resp = requests.post(NVIDIA_API_URL, headers=headers, json=payload, timeout=75)
            if resp.status_code == 200:
                data = resp.json()
                choice = data["choices"][0]["message"]
                return choice.get("content") or "", None
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"Sunucu yoğunluğu (HTTP {resp.status_code})"
                time.sleep(1.5 * (attempt + 1))
                continue
            return None, f"API Hatası (HTTP {resp.status_code}): {resp.text[:300]}"
        except requests.Timeout:
            last_err = "Yanıt zaman aşımına uğradı."
            time.sleep(1.5)
        except Exception as exc:
            last_err = str(exc)
            time.sleep(1)
    return None, last_err or "Bağlantı kurulamadı."


def parse_suggestions(text):
    marker = "[[ONERILER]]"
    if marker not in text:
        return text.strip(), []
    main, tail = text.split(marker, 1)
    suggestions = []
    for line in tail.strip().splitlines():
        cleaned = line.strip().lstrip("-*•0123456789.) ").strip()
        if cleaned and len(cleaned) <= 140:
            suggestions.append(cleaned)
    return main.strip(), suggestions[:3]


def sanitize_identity(text):
    replacements = [
        ("NVIDIA NIM", "Turkiye Asistanı"),
        ("Nemotron", "Turkiye Asistanı"),
        ("nemotron", "Turkiye Asistanı"),
    ]
    if get_setting("strict_identity", "1") == "1":
        for old, new in replacements:
            text = text.replace(old, new)
    return text


@app.route("/api/chat", methods=["POST"])
@login_required_api
def api_chat(user):
    inc_stat("total_requests", 1)
    data = request.get_json(silent=True) or {}
    cid = data.get("conversation_id")
    user_text = (data.get("message") or "").strip()
    mode = data.get("mode") or "chat"
    attachment = data.get("attachment")  # {name, type, data_url/content}

    if not user_text and not attachment:
        return jsonify({"error": "Lütfen bir mesaj yazın veya dosya/fotoğraf ekleyin."}), 400

    ts = now_str()
    with db_lock:
        conn = get_db()
        if not cid:
            cid = str(uuid.uuid4())
            title = (user_text or (attachment.get("name") if attachment else "Yeni Sohbet"))[:60]
            conn.execute(
                "INSERT INTO conversations (id, user_id, title, mode, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (cid, user["id"], title, mode, ts, ts)
            )
        else:
            conv = conn.execute(
                "SELECT * FROM conversations WHERE id = ? AND user_id = ?",
                (cid, user["id"])
            ).fetchone()
            if not conv:
                conn.close()
                return jsonify({"error": "Sohbet bulunamadı."}), 404
            if conv["title"] == "Yeni Sohbet" and user_text:
                conn.execute("UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                             (user_text[:60], ts, cid))
            else:
                conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (ts, cid))

        att_name = None
        att_type = None
        image_data_url = None
        file_text_context = ""

        if attachment and get_setting("file_upload_enabled", "1") == "1":
            att_name = attachment.get("name", "ek-dosya")
            att_type = attachment.get("type", "file")
            if att_type == "image" and attachment.get("data_url"):
                image_data_url = attachment["data_url"]
                inc_stat("total_images", 1)
            elif attachment.get("content_b64"):
                raw = base64.b64decode(attachment["content_b64"])
                file_text_context = extract_text_from_file(att_name, raw)
                inc_stat("total_files", 1)
            elif attachment.get("text"):
                file_text_context = str(attachment["text"])[:24000]
                inc_stat("total_files", 1)

        conn.execute(
            "INSERT INTO messages (conversation_id, role, content, attachment_name, attachment_type, created_at) VALUES (?, 'user', ?, ?, ?, ?)",
            (cid, user_text or f"[{att_name} eklendi]", att_name, att_type, ts)
        )
        history_rows = conn.execute(
            "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT 16",
            (cid,)
        ).fetchall()
        conn.commit()
        conn.close()

    proactive_enabled = get_setting("proactive_enabled", "1") == "1"
    sys_prompt = get_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
    sys_prompt += "\n\n" + build_mode_instruction(mode)
    if proactive_enabled:
        sys_prompt += (
            "\n\nYanıtının EN SONUNA kullanıcı için konuya özel tam 3 adet kısa, tıklanabilir takip sorusu ekle. "
            "Format tam olarak şu şekilde olsun:\n"
            "[[ONERILER]]\n"
            "- Birinci kısa öneri sorusu?\n"
            "- İkinci kısa öneri sorusu?\n"
            "- Üçüncü kısa öneri sorusu?"
        )

    messages_payload = [{"role": "system", "content": sys_prompt}]
    for r in reversed(history_rows[1:]):  # Exclude the just-inserted message to avoid dup
        messages_payload.append({"role": r["role"], "content": r["content"]})

    final_user_text = user_text or "Bu eki detaylı incele ve açıkla."
    if file_text_context:
        final_user_text += f"\n\n--- EKLENEN DOSYA: {att_name} ---\n{file_text_context}\n--- DOSYA SONU ---"

    if image_data_url:
        messages_payload.append({
            "role": "user",
            "content": [
                {"type": "text", "text": final_user_text},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ]
        })
    else:
        messages_payload.append({"role": "user", "content": final_user_text})

    try:
        temp = float(get_setting("temperature", "0.7"))
    except ValueError:
        temp = 0.7
    try:
        max_tok = int(get_setting("max_tokens", "2048"))
    except ValueError:
        max_tok = 2048
    try:
        top_p = float(get_setting("top_p", "0.95"))
    except ValueError:
        top_p = 0.95

    ai_text, err = call_nvidia_api(messages_payload, max_tokens=max_tok, temperature=temp, top_p=top_p)

    # Graceful fallback if model rejects multimodal image payload
    if err and image_data_url:
        fallback_payload = messages_payload[:-1] + [{
            "role": "user",
            "content": (
                f"{final_user_text}\n\n"
                f"[Not: Kullanıcı '{att_name}' adlı bir görsel yükledi ancak şu an görsel işleme "
                f"desteği geçici olarak kullanılamıyor. Kullanıcıya nazikçe bu görseli açıklarsa yardımcı "
                f"olabileceğini belirterek sorusunu yanıtla.]"
            )
        }]
        ai_text, err = call_nvidia_api(fallback_payload, max_tokens=max_tok, temperature=temp, top_p=top_p)

    if err or not ai_text:
        inc_stat("total_errors", 1)
        add_log("ERROR", "AI_CALL_FAILED", err or "Boş yanıt")
        return jsonify({
            "error": "Şu anda yapay zeka servisiyle bağlantı kurulurken geçici bir sorun oluştu. Lütfen tekrar deneyin."
        }), 502

    clean_text, suggestions = parse_suggestions(sanitize_identity(ai_text))
    ats = now_str()
    with db_lock:
        conn = get_db()
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content, suggestions, created_at) VALUES (?, 'assistant', ?, ?, ?)",
            (cid, clean_text, json.dumps(suggestions, ensure_ascii=False), ats)
        )
        conn.commit()
        conn.close()

    return jsonify({
        "conversation_id": cid,
        "reply": clean_text,
        "suggestions": suggestions,
        "created_at": ats,
    })


# ------------------------------------------------------------------------------
# ADMIN PANEL API (/admindeyiz)
# ------------------------------------------------------------------------------
@app.route("/api/admin/login", methods=["POST"])
def api_admin_login():
    data = request.get_json(silent=True) or {}
    pw = data.get("password") or ""
    if secrets.compare_digest(pw, ADMIN_PASSWORD):
        session["is_admin"] = True
        add_log("INFO", "ADMIN_LOGIN", "Admin paneline giriş yapıldı.")
        return jsonify({"ok": True})
    add_log("WARN", "ADMIN_LOGIN_FAIL", "Hatalı admin şifresi denemesi.")
    return jsonify({"error": "Admin şifresi hatalı."}), 401


@app.route("/api/admin/logout", methods=["POST"])
def api_admin_logout():
    session.pop("is_admin", None)
    return jsonify({"ok": True})


@app.route("/api/admin/overview", methods=["GET"])
@admin_required_api
def api_admin_overview():
    with db_lock:
        conn = get_db()
        users = [dict(r) for r in conn.execute("SELECT id, name, email, provider, is_banned, created_at FROM users ORDER BY id DESC").fetchall()]
        conv_count = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        pings = [dict(r) for r in conn.execute("SELECT * FROM ping_logs ORDER BY id DESC LIMIT 30").fetchall()]
        logs = [dict(r) for r in conn.execute("SELECT * FROM system_logs ORDER BY id DESC LIMIT 50").fetchall()]
        settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
        conn.close()

    settings_dict = {r["key"]: r["value"] for r in settings_rows}
    masked_key = settings_dict.get("nvidia_api_key", "")
    if len(masked_key) > 12:
        masked_key = masked_key[:8] + "..." + masked_key[-6:]

    uptime_reset = float(settings_dict.get("uptime_reset_at", APP_START_TIME))
    uptime_sec = int(max(0, time.time() - uptime_reset))

    return jsonify({
        "stats": {
            "total_users": len(users),
            "total_conversations": conv_count,
            "total_messages": msg_count,
            "total_requests": int(settings_dict.get("total_requests", 0)),
            "total_images": int(settings_dict.get("total_images", 0)),
            "total_files": int(settings_dict.get("total_files", 0)),
            "total_errors": int(settings_dict.get("total_errors", 0)),
            "uptime_seconds": uptime_sec,
            "db_size_kb": round(os.path.getsize(DB_PATH) / 1024, 1) if os.path.exists(DB_PATH) else 0,
        },
        "settings": {
            **settings_dict,
            "nvidia_api_key_masked": masked_key,
        },
        "users": users,
        "pings": pings,
        "logs": logs,
    })


@app.route("/api/admin/settings", methods=["POST"])
@admin_required_api
def api_admin_save_settings():
    data = request.get_json(silent=True) or {}
    allowed_keys = {
        "nvidia_api_key", "nvidia_model", "system_prompt", "temperature",
        "max_tokens", "top_p", "maintenance_mode", "registration_enabled",
        "file_upload_enabled", "proactive_enabled", "announcement",
        "ping_enabled", "ping_interval", "google_client_id", "google_client_secret",
        "github_client_id", "github_client_secret", "strict_identity", "debug_mode",
        "rate_limit_enabled"
    }
    updated = []
    for k, v in data.items():
        if k in allowed_keys:
            set_setting(k, v)
            updated.append(k)
    add_log("INFO", "SETTINGS_UPDATED", f"Güncellenen: {', '.join(updated)}")
    return jsonify({"ok": True, "updated": updated})


@app.route("/api/admin/action", methods=["POST"])
@admin_required_api
def api_admin_action():
    data = request.get_json(silent=True) or {}
    action = data.get("action", "")
    payload = data.get("payload")

    if action == "toggle_maintenance":
        cur = get_setting("maintenance_mode", "0")
        nxt = "0" if cur == "1" else "1"
        set_setting("maintenance_mode", nxt)
        return jsonify({"ok": True, "message": f"Bakım modu {'AÇILDI' if nxt == '1' else 'KAPATILDI'}."})

    if action == "test_api":
        txt, err = call_nvidia_api(
            [{"role": "system", "content": "Kısaca 'Turkiye Asistanı aktif' yaz."}, {"role": "user", "content": "Test"}],
            max_tokens=40, temperature=0.2
        )
        if err:
            return jsonify({"ok": False, "message": f"API Test Başarısız: {err}"})
        return jsonify({"ok": True, "message": f"API Bağlantısı Başarılı: {txt[:120]}"})

    if action == "manual_ping":
        res = execute_self_ping()
        return jsonify({"ok": True, "message": f"Ping tamamlandı: HTTP {res['status_code']} ({res['latency_ms']} ms)"})

    if action == "clear_pings":
        with db_lock:
            conn = get_db()
            conn.execute("DELETE FROM ping_logs")
            conn.commit()
            conn.close()
        return jsonify({"ok": True, "message": "Ping geçmişi temizlendi."})

    if action == "clear_logs":
        with db_lock:
            conn = get_db()
            conn.execute("DELETE FROM system_logs")
            conn.commit()
            conn.close()
        return jsonify({"ok": True, "message": "Sistem logları temizlendi."})

    if action == "reset_uptime":
        set_setting("uptime_reset_at", str(time.time()))
        return jsonify({"ok": True, "message": "Uptime sayacı sıfırlandı."})

    if action == "reset_stats":
        for k in ("total_requests", "total_images", "total_files", "total_errors"):
            set_setting(k, "0")
        return jsonify({"ok": True, "message": "İstatistik sayaçları sıfırlandı."})

    if action == "force_logout_all":
        epoch = str(int(get_setting("global_session_epoch", "1")) + 1)
        set_setting("global_session_epoch", epoch)
        add_log("WARN", "FORCE_LOGOUT", "Tüm kullanıcı oturumları sonlandırıldı.")
        return jsonify({"ok": True, "message": "Tüm aktif kullanıcı oturumları sonlandırıldı."})

    if action == "ban_user":
        uid = int(payload.get("user_id"))
        state = 1 if payload.get("ban") else 0
        with db_lock:
            conn = get_db()
            conn.execute("UPDATE users SET is_banned = ? WHERE id = ?", (state, uid))
            conn.commit()
            conn.close()
        return jsonify({"ok": True, "message": "Kullanıcı durumu güncellendi."})

    if action == "delete_user":
        uid = int(payload.get("user_id"))
        with db_lock:
            conn = get_db()
            cids = [r[0] for r in conn.execute("SELECT id FROM conversations WHERE user_id = ?", (uid,)).fetchall()]
            for c in cids:
                conn.execute("DELETE FROM messages WHERE conversation_id = ?", (c,))
            conn.execute("DELETE FROM conversations WHERE user_id = ?", (uid,))
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            conn.commit()
            conn.close()
        return jsonify({"ok": True, "message": "Kullanıcı ve tüm sohbetleri silindi."})

    if action == "clear_empty_conversations":
        with db_lock:
            conn = get_db()
            conn.execute("DELETE FROM conversations WHERE id NOT IN (SELECT DISTINCT conversation_id FROM messages)")
            conn.commit()
            conn.close()
        return jsonify({"ok": True, "message": "Boş sohbetler temizlendi."})

    if action == "vacuum_db":
        with db_lock:
            conn = get_db()
            conn.execute("VACUUM")
            conn.close()
        return jsonify({"ok": True, "message": "Veritabanı optimize edildi (VACUUM)."})

    if action == "reset_prompt":
        set_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
        return jsonify({"ok": True, "message": "Varsayılan Turkiye Asistanı promptu geri yüklendi."})

    if action == "health_check":
        return jsonify({
            "ok": True,
            "message": f"Sistem Sağlıklı | DB: {DB_PATH} | Ping Thread: {'Aktif' if ping_thread.is_alive() else 'Pasif'}"
        })

    return jsonify({"ok": False, "message": f"Bilinmeyen aksiyon: {action}"}), 400


@app.route("/api/admin/export/chats", methods=["GET"])
@admin_required_api
def api_admin_export_chats():
    with db_lock:
        conn = get_db()
        convs = [dict(r) for r in conn.execute("SELECT * FROM conversations").fetchall()]
        msgs = [dict(r) for r in conn.execute("SELECT * FROM messages").fetchall()]
        conn.close()
    blob = json.dumps({"exported_at": now_str(), "conversations": convs, "messages": msgs}, ensure_ascii=False, indent=2)
    return Response(
        blob,
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=turkiye_asistani_sohbetler.json"}
    )


@app.route("/api/admin/export/logs", methods=["GET"])
@admin_required_api
def api_admin_export_logs():
    with db_lock:
        conn = get_db()
        logs = [dict(r) for r in conn.execute("SELECT * FROM system_logs ORDER BY id DESC").fetchall()]
        conn.close()
    lines = [f"[{l['timestamp']}] [{l['level']}] {l['event']} | {l['detail']}" for l in logs]
    return Response(
        "\n".join(lines),
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=turkiye_asistani_loglar.txt"}
    )


@app.route("/api/admin/export/db", methods=["GET"])
@admin_required_api
def api_admin_export_db():
    return send_file(DB_PATH, as_attachment=True, download_name="turkiye_asistani_backup.db")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, debug=False)
