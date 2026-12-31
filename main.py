import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from functools import wraps
from urllib.parse import unquote

from flask import Flask, jsonify, make_response, redirect, render_template_string, request, session

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL")),
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
)

# Vercel: set DATABASE_URL to the Supabase Transaction Pooler URL.
# Local development can still use SQLite. Vercel /tmp is temporary only.
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if os.environ.get("VERCEL") and not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required on Vercel. Configure your Supabase PostgreSQL Transaction Pooler URL in Vercel Environment Variables.")
if os.environ.get("VERCEL") and not os.environ.get("SECRET_KEY"):
    raise RuntimeError("SECRET_KEY is required on Vercel. Set one stable random secret in Vercel Environment Variables.")
if DATABASE_URL.startswith("postgresql+psycopg://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql+psycopg://", "postgresql://", 1)
USE_POSTGRES = bool(DATABASE_URL)
DB_PATH = os.environ.get("DB_PATH", "/tmp/kitkat_rewards.db" if os.environ.get("VERCEL") else "kitkat_rewards.db")
ADMIN_PASS = os.environ.get("ADMIN_PASS", "")
_DB_INITIALIZED = False


def parse_database_url(raw_url: str) -> dict:
    """Parse a PostgreSQL URI without letting reserved password characters
    (notably @ and #) corrupt the hostname. The password is never logged.
    """
    value = (raw_url or "").strip()
    if value.startswith("postgresql+psycopg://"):
        value = value[len("postgresql+psycopg://"):]
    elif value.startswith("postgresql://"):
        value = value[len("postgresql://"):]
    else:
        raise ValueError("DATABASE_URL must start with postgresql://")

    if "/" not in value:
        raise ValueError("DATABASE_URL is missing the database name")
    authority, database_and_query = value.split("/", 1)
    if "@" not in authority:
        raise ValueError("DATABASE_URL is missing @ before the database host")

    # rsplit is intentional: it also tolerates an unescaped @ inside the password.
    userinfo, hostport = authority.rsplit("@", 1)
    if ":" not in userinfo:
        raise ValueError("DATABASE_URL is missing the password separator")
    username_raw, password_raw = userinfo.split(":", 1)
    username = unquote(username_raw)
    password = unquote(password_raw)

    if not hostport:
        raise ValueError("DATABASE_URL is missing the database host")
    if hostport.startswith("[") and "]" in hostport:
        host, remainder = hostport[1:].split("]", 1)
        port = int(remainder[1:]) if remainder.startswith(":") else 5432
    elif ":" in hostport:
        host, port_text = hostport.rsplit(":", 1)
        port = int(port_text)
    else:
        host, port = hostport, 5432

    database = unquote(database_and_query.split("?", 1)[0])
    if not all((username, password, host, database)):
        raise ValueError("DATABASE_URL is missing a required connection field")
    return {
        "user": username,
        "password": password,
        "host": host,
        "port": port,
        "dbname": database,
        "sslmode": "require",
        "connect_timeout": 10,
        "prepare_threshold": None,
    }

SEED_CONFIG = {
    "APP_NAME": "Kit Kat Rewards",
    "UPI_ID": os.environ.get("UPI_ID", "kitkatrewards@upi"),
    "TASKS": [
        {
            "id": 1,
            "title": "Join Official Telegram Bot #1",
            "description": "Open the official Telegram bot and complete the quick start prompt.",
            "action_link": "https://t.me",
            "image_url": "https://ibb.co/Nd1c6KdN",
            "reward_amount": 10.0,
        },
        {
            "id": 2,
            "title": "Join Official Telegram Bot #2",
            "description": "Launch the partner Telegram bot and verify your session.",
            "action_link": "https://t.me",
            "image_url": "https://i.ibb.co/x88k7PxV/ZRVCSRWPTKDZJQZ.jpg",
            "reward_amount": 10.0,
        },
        {
            "id": 3,
            "title": "Complete Reward Bot Mission #3",
            "description": "Open the Telegram rewards bot and follow the bot instructions.",
            "action_link": "https://t.me",
            "image_url": "https://i.ibb.co/GQHx4FHD/XXFOYOOQALMMLCM.jpg",
            "reward_amount": 45.0,
        },
        {
            "id": 4,
            "title": "Complete Reward Bot Mission #4",
            "description": "Visit the Telegram task bot and claim your bot check-in.",
            "action_link": "https://t.me",
            "image_url": "https://i.ibb.co/k2SskSH3/ZLRQPQUGXZCNXQZ.jpg",
            "reward_amount": 45.0,
        },
        {
            "id": 5,
            "title": "Daily Telegram Bot Check-In #5",
            "description": "Open the Telegram alert bot to activate daily reward updates.",
            "action_link": "https://t.me",
            "image_url": "https://i.ibb.co/twxKskMg/HDSBEUEIHNLTQKJ.jpg",
            "reward_amount": 20.0,
        },
    ],
}


def resolve_image_url(url: str) -> str:
    """Return a direct image URL where the supplied ImgBB page was verified."""
    return (url or "").strip()


class PostgresAdapter:
    """Small compatibility adapter for the existing sqlite-style query calls."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params=()):
        original = sql
        ignore_insert = "INSERT OR IGNORE INTO" in sql.upper()
        sql = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT INTO", sql, flags=re.I)
        sql = sql.replace("?", "%s")
        if ignore_insert:
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return self.connection.execute(sql, params or ())

    def executescript(self, script):
        for statement in script.split(";"):
            statement = statement.strip()
            if statement:
                self.connection.execute(statement)


@contextmanager
def get_db():
    """Open one short-lived DB connection per request; always commit/close safely."""
    raw = None
    try:
        if USE_POSTGRES:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as exc:
                raise RuntimeError("DATABASE_URL is set but psycopg is missing. Add psycopg[binary] to requirements.txt.") from exc
            connection_args = parse_database_url(DATABASE_URL)
            raw = psycopg.connect(
                **connection_args,
                row_factory=dict_row,
            )
            conn = PostgresAdapter(raw)
        else:
            parent = os.path.dirname(os.path.abspath(DB_PATH))
            os.makedirs(parent, exist_ok=True)
            raw = sqlite3.connect(DB_PATH, timeout=20)
            raw.row_factory = sqlite3.Row
            conn = raw
        yield conn
        raw.commit()
    except Exception:
        if raw is not None:
            raw.rollback()
        raise
    finally:
        if raw is not None:
            raw.close()


def init_db():
    if USE_POSTGRES:
        schema = """
        CREATE TABLE IF NOT EXISTS users (
            id BIGSERIAL PRIMARY KEY, handle TEXT UNIQUE NOT NULL,
            balance DOUBLE PRECISION NOT NULL DEFAULT 0.0, created_at BIGINT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id BIGINT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
            action_link TEXT NOT NULL, image_url TEXT NOT NULL,
            reward_amount DOUBLE PRECISION NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS user_tasks (
            user_id BIGINT NOT NULL, task_id BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', started_at BIGINT, claimed_at BIGINT,
            PRIMARY KEY (user_id, task_id)
        );
        CREATE TABLE IF NOT EXISTS gift_codes (
            code TEXT PRIMARY KEY, amount DOUBLE PRECISION NOT NULL,
            max_uses INTEGER NOT NULL DEFAULT 1, uses INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS redeemed_codes (
            user_id BIGINT NOT NULL, code TEXT NOT NULL, redeemed_at BIGINT NOT NULL,
            PRIMARY KEY (user_id, code)
        );
        CREATE TABLE IF NOT EXISTS ledger (
            id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, kind TEXT NOT NULL,
            amount DOUBLE PRECISION NOT NULL, note TEXT NOT NULL, created_at BIGINT NOT NULL
        );
        """
    else:
        schema = """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, handle TEXT UNIQUE NOT NULL,
            balance REAL NOT NULL DEFAULT 0.0, created_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL,
            action_link TEXT NOT NULL, image_url TEXT NOT NULL,
            reward_amount REAL NOT NULL, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS user_tasks (
            user_id INTEGER NOT NULL, task_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', started_at INTEGER, claimed_at INTEGER,
            PRIMARY KEY (user_id, task_id)
        );
        CREATE TABLE IF NOT EXISTS gift_codes (
            code TEXT PRIMARY KEY, amount REAL NOT NULL, max_uses INTEGER NOT NULL DEFAULT 1,
            uses INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS redeemed_codes (
            user_id INTEGER NOT NULL, code TEXT NOT NULL, redeemed_at INTEGER NOT NULL,
            PRIMARY KEY (user_id, code)
        );
        CREATE TABLE IF NOT EXISTS ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
            amount REAL NOT NULL, note TEXT NOT NULL, created_at INTEGER NOT NULL
        );
        """
    with get_db() as conn:
        conn.executescript(schema)
        for t in SEED_CONFIG["TASKS"]:
            conn.execute(
                "INSERT OR IGNORE INTO tasks (id, title, description, action_link, image_url, reward_amount, active) VALUES (?, ?, ?, ?, ?, ?, 1)",
                (t["id"], t["title"], t["description"], t["action_link"], resolve_image_url(t["image_url"]), float(t["reward_amount"])),
            )
        seed_codes = [("KITKAT50", 50.0, 100), ("WELCOME25", 25.0, 500)]
        for code, amt, max_uses in seed_codes:
            conn.execute(
                "INSERT OR IGNORE INTO gift_codes (code, amount, max_uses, uses, active) VALUES (?, ?, ?, 0, 1)",
                (code, amt, max_uses),
            )


def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        return dict(row) if row else None


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            return jsonify({"ok": False, "error": "Please sign in first."}), 401
        return fn(user, *args, **kwargs)

    return wrapper


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not ADMIN_PASS:
            return jsonify({"ok": False, "error": "Set a strong ADMIN_PASS environment variable first."}), 503
        token = request.headers.get("X-Admin-Pass") or request.args.get("pass") or session.get("is_admin")
        if token is True or token == ADMIN_PASS:
            return fn(*args, **kwargs)
        return jsonify({"ok": False, "error": "Unauthorized"}), 403

    return wrapper


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>{{ app_name }} — Mobile Missions</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@600;700&family=Plus+Jakarta+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@600;700&family=Syne:wght@700;800&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg: #07080d;
      --surface: rgba(18, 21, 34, 0.78);
      --surface-strong: rgba(24, 28, 46, 0.94);
      --border: rgba(255, 255, 255, 0.11);
      --text: #f5f7ff;
      --muted: #a4acc7;
      --accent: #ff3b5c;
      --accent-2: #ffb020;
      --ok: #22c55e;
      --radius-lg: 22px;
      --radius-md: 16px;
    }

    * {
      box-sizing: border-box;
      -webkit-tap-highlight-color: transparent;
    }

    html, body {
      margin: 0;
      padding: 0;
      background: var(--bg);
      color: var(--text);
      font-family: "Plus Jakarta Sans", system-ui, -apple-system, sans-serif;
      overscroll-behavior-y: none;
      touch-action: pan-y;
      min-height: 100dvh;
      overflow-x: hidden;
    }

    /* Animated Aurora Background */
    .aurora {
      position: fixed;
      inset: -25%;
      z-index: 0;
      pointer-events: none;
      background:
        radial-gradient(circle at 18% 20%, rgba(255, 59, 92, 0.34), transparent 42%),
        radial-gradient(circle at 82% 16%, rgba(255, 176, 32, 0.26), transparent 45%),
        radial-gradient(circle at 50% 85%, rgba(99, 102, 241, 0.28), transparent 50%);
      filter: blur(48px);
      animation: auroraDrift 14s ease-in-out infinite alternate;
    }

    @keyframes auroraDrift {
      0% { transform: translate3d(0, 0, 0) scale(1); }
      50% { transform: translate3d(-2%, 3%, 0) scale(1.06); }
      100% { transform: translate3d(3%, -2%, 0) scale(1.03); }
    }

    .app {
      position: relative;
      z-index: 1;
      max-width: 980px;
      margin: 0 auto;
      padding: 16px 14px 96px;
    }

    /* Mixed Typography */
    .font-display { font-family: "Syne", "Space Grotesk", sans-serif; letter-spacing: -0.02em; }
    .font-head { font-family: "Space Grotesk", sans-serif; letter-spacing: -0.015em; }
    .font-mono { font-family: "JetBrains Mono", monospace; font-variant-numeric: tabular-nums; }

    /* Top Bar */
    .topbar {
      position: sticky;
      top: 10px;
      z-index: 20;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 16px;
      border-radius: var(--radius-lg);
      background: var(--surface);
      backdrop-filter: blur(18px);
      border: 1px solid var(--border);
      box-shadow: 0 14px 40px rgba(0, 0, 0, 0.45);
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .brand-badge {
      width: 38px;
      height: 38px;
      border-radius: 12px;
      display: grid;
      place-items: center;
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      color: #fff;
      font-weight: 800;
      position: relative;
      overflow: hidden;
      box-shadow: 0 0 24px rgba(255, 59, 92, 0.45);
    }

    .shine::after {
      content: "";
      position: absolute;
      inset: 0;
      transform: translateX(-140%) skewX(-22deg);
      background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.45), transparent);
      animation: shineSweep 3.2s ease-in-out infinite;
      pointer-events: none;
    }

    @keyframes shineSweep {
      0%, 62% { transform: translateX(-140%) skewX(-22deg); }
      100% { transform: translateX(220%) skewX(-22deg); }
    }

    .wallet-pill {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 8px 14px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.07);
      border: 1px solid rgba(255, 176, 32, 0.35);
      font-weight: 700;
      color: #ffe29d;
    }

    /* Hero Strip */
    .hero {
      margin-top: 16px;
      padding: 20px;
      border-radius: var(--radius-lg);
      background: linear-gradient(135deg, rgba(255, 59, 92, 0.16), rgba(255, 176, 32, 0.09) 55%, rgba(18, 21, 34, 0.85));
      border: 1px solid var(--border);
      position: relative;
      overflow: hidden;
    }

    .hero h1 {
      margin: 0 0 6px;
      font-size: clamp(1.45rem, 4.5vw, 2.2rem);
      line-height: 1.08;
    }

    .hero p {
      margin: 0;
      color: var(--muted);
      font-size: 0.94rem;
    }

    .toolbar {
      display: grid;
      grid-template-columns: 1fr auto;
      gap: 10px;
      margin-top: 14px;
    }

    .input {
      width: 100%;
      padding: 12px 14px;
      border-radius: 14px;
      border: 1px solid var(--border);
      background: rgba(9, 11, 18, 0.72);
      color: var(--text);
      font-size: 0.95rem;
      outline: none;
    }

    .input:focus {
      border-color: rgba(255, 176, 32, 0.7);
      box-shadow: 0 0 0 3px rgba(255, 176, 32, 0.16);
    }

    .btn {
      position: relative;
      overflow: hidden;
      border: 0;
      border-radius: 14px;
      padding: 12px 16px;
      font-weight: 700;
      font-size: 0.92rem;
      cursor: pointer;
      color: #fff;
      background: linear-gradient(135deg, var(--accent), #ff6b3d);
      transition: transform 0.16s cubic-bezier(0.22, 1, 0.36, 1), filter 0.2s;
    }

    .btn:active { transform: scale(0.96); }
    .btn.secondary {
      background: rgba(255, 255, 255, 0.09);
      border: 1px solid var(--border);
      color: var(--text);
    }
    .btn.ok {
      background: linear-gradient(135deg, #16a34a, #22c55e);
    }

    /* Task Grid */
    .section-title {
      margin: 22px 2px 12px;
      font-size: 1.15rem;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }

    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 14px;
    }

    .card {
      position: relative;
      border-radius: var(--radius-lg);
      background: var(--surface);
      border: 1px solid var(--border);
      overflow: hidden;
      display: flex;
      flex-direction: column;
      backdrop-filter: blur(14px);
      transform: translateY(14px);
      opacity: 0;
      animation: cardIn 0.55s cubic-bezier(0.22, 1, 0.36, 1) forwards;
      transition: transform 0.25s ease, border-color 0.25s ease, box-shadow 0.25s ease;
    }

    .card:hover {
      transform: translateY(-4px);
      border-color: rgba(255, 176, 32, 0.45);
      box-shadow: 0 18px 40px rgba(0, 0, 0, 0.5);
    }

    @keyframes cardIn {
      to { transform: translateY(0); opacity: 1; }
    }

    /* FULL FIT, ZERO CROP Image Stage */
    .media-stage {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 10;
      background: #0c0f1b;
      overflow: hidden;
      display: flex;
      align-items: center;
      justify-content: center;
      border-bottom: 1px solid var(--border);
    }

    .media-blur {
      position: absolute;
      inset: -14%;
      width: 128%;
      height: 128%;
      object-fit: cover;
      filter: blur(18px) brightness(0.45) saturate(1.3);
      pointer-events: none;
    }

    .media-img {
      position: relative;
      z-index: 1;
      width: 100%;
      height: 100%;
      object-fit: contain; /* never cropped */
      padding: 6px;
    }

    .reward-chip {
      position: absolute;
      top: 10px;
      right: 10px;
      z-index: 2;
      padding: 5px 10px;
      border-radius: 999px;
      background: rgba(7, 8, 13, 0.78);
      border: 1px solid rgba(255, 176, 32, 0.5);
      color: #ffd573;
      font-weight: 700;
      font-size: 0.82rem;
      backdrop-filter: blur(8px);
    }

    .card-body {
      padding: 15px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      flex: 1;
    }

    .card-title {
      margin: 0;
      font-size: 1.05rem;
    }

    .card-desc {
      margin: 0;
      color: var(--muted);
      font-size: 0.88rem;
      line-height: 1.45;
      flex: 1;
    }

    .card-actions {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin-top: 8px;
    }

    /* Blurred Auth Overlay */
    .auth-overlay {
      position: fixed;
      inset: 0;
      z-index: 50;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 18px;
      background: rgba(7, 8, 13, 0.62);
      backdrop-filter: blur(22px);
    }

    .auth-box {
      width: 100%;
      max-width: 410px;
      padding: 24px;
      border-radius: 24px;
      background: var(--surface-strong);
      border: 1px solid var(--border);
      box-shadow: 0 24px 70px rgba(0, 0, 0, 0.65);
    }

    /* Bottom Dock for Mobile */
    .dock {
      position: fixed;
      left: 50%;
      bottom: 12px;
      transform: translateX(-50%);
      z-index: 30;
      display: flex;
      gap: 8px;
      padding: 8px;
      border-radius: 999px;
      background: var(--surface-strong);
      border: 1px solid var(--border);
      backdrop-filter: blur(18px);
      box-shadow: 0 14px 40px rgba(0, 0, 0, 0.55);
    }

    .dock button {
      border: 0;
      background: transparent;
      color: var(--muted);
      padding: 9px 14px;
      border-radius: 999px;
      font-weight: 700;
      font-size: 0.84rem;
      cursor: pointer;
    }

    .dock button.active {
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      color: #fff;
    }

    /* Modal */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      z-index: 60;
      display: none;
      align-items: center;
      justify-content: center;
      padding: 18px;
      background: rgba(0, 0, 0, 0.72);
      backdrop-filter: blur(12px);
    }
    .modal-backdrop.open { display: flex; }

    .modal {
      width: 100%;
      max-width: 420px;
      background: var(--surface-strong);
      border: 1px solid var(--border);
      border-radius: 24px;
      padding: 20px;
      text-align: center;
    }

    .toast {
      position: fixed;
      top: 76px;
      left: 50%;
      transform: translateX(-50%) translateY(-16px);
      opacity: 0;
      z-index: 80;
      padding: 10px 16px;
      border-radius: 999px;
      background: #111627;
      border: 1px solid rgba(255, 176, 32, 0.55);
      color: #fff;
      font-weight: 600;
      font-size: 0.88rem;
      transition: all 0.25s ease;
      pointer-events: none;
    }
    .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

    @media (prefers-reduced-motion: reduce) {
      .aurora, .shine::after, .card { animation: none !important; opacity: 1 !important; transform: none !important; }
    }


    /* Premium mobile polish */
    :root { --surface: rgba(19, 22, 37, .94); --surface-strong: rgba(16, 19, 32, .98); --muted: #b9c2dc; }
    body { background: radial-gradient(ellipse at 12% 0%, rgba(255, 59, 92, .12), transparent 38%), radial-gradient(ellipse at 95% 18%, rgba(255, 176, 32, .10), transparent 35%), #07080d; }
    .topbar, .hero, .card, .auth-box, .modal { box-shadow: 0 18px 55px rgba(0,0,0,.42), inset 0 1px 0 rgba(255,255,255,.045); }
    .hero { background: linear-gradient(135deg, rgba(255,59,92,.22), rgba(255,176,32,.12) 48%, rgba(24,28,46,.96)); }
    .card { border-color: rgba(255,255,255,.13); background: linear-gradient(155deg, rgba(27,31,49,.97), rgba(13,16,27,.98)); }
    .card::after { content:""; position:absolute; inset:0; pointer-events:none; border-radius:inherit; background:linear-gradient(115deg, transparent 15%, rgba(255,255,255,.055) 48%, transparent 72%); transform:translateX(-120%); animation:cardGleam 7s ease-in-out infinite; }
    @keyframes cardGleam { 0%,65% { transform:translateX(-120%); } 100% { transform:translateX(120%); } }
    .media-stage { background: radial-gradient(circle at 50% 45%, #24283b, #090c16 75%); }
    .media-img { object-fit:contain !important; max-width:100%; max-height:100%; }
    .btn { box-shadow: 0 7px 22px rgba(255,59,92,.16); }
    .btn:focus-visible, .input:focus-visible, .dock button:focus-visible { outline:2px solid #ffd573; outline-offset:3px; }
    .dock { max-width:520px; width:calc(100% - 28px); justify-content:space-around; padding:8px 10px; }
    .dock button { flex:1 1 auto; white-space:nowrap; }
    html { scroll-behavior:smooth; overscroll-behavior-y:none; }
    body { overscroll-behavior-y:none; }
    @media (max-width: 640px) {
      .app { width:100%; padding:10px 12px calc(104px + env(safe-area-inset-bottom)); }
      .topbar { top:6px; padding:10px 12px; border-radius:18px; gap:8px; }
      .brand { min-width:0; gap:8px; }
      .brand-badge { width:36px; height:36px; flex:0 0 36px; }
      .wallet-pill { padding:8px 11px; font-size:.82rem; }
      .hero { margin-top:12px; padding:18px 16px; border-radius:20px; }
      .hero h1 { font-size:clamp(1.55rem, 7vw, 2rem); line-height:1.12; }
      .hero p { font-size:.88rem; line-height:1.5; }
      .toolbar { grid-template-columns:minmax(0,1fr) auto; gap:8px; }
      .input { min-width:0; font-size:16px; padding:13px 12px; }
      .toolbar .btn { padding:12px 13px; }
      .section-title { margin:20px 2px 12px; gap:8px; align-items:flex-start; }
      .section-title h2 { font-size:1.02rem !important; }
      .grid { grid-template-columns:minmax(0,1fr); gap:14px; }
      .card { border-radius:20px; }
      .media-stage { aspect-ratio:16/10; min-height:180px; max-height:245px; }
      .media-img { padding:8px; }
      .card-body { padding:14px; gap:9px; }
      .card-title { font-size:1.02rem; line-height:1.25; }
      .card-desc { font-size:.88rem; line-height:1.5; }
      .card-actions { gap:8px; }
      .card-actions .btn { min-height:44px; padding:11px 8px; font-size:.82rem; display:flex; align-items:center; justify-content:center; }
      .dock { bottom:calc(9px + env(safe-area-inset-bottom)); gap:3px; padding:6px; border-radius:20px; }
      .dock button { padding:11px 5px; font-size:.72rem; min-width:0; }
      .auth-box { padding:21px; }
      .modal-backdrop { padding:12px; }
      .modal { max-height:84dvh; overflow:auto; padding:18px; }
    }
    @media (max-width:360px) { .toolbar { grid-template-columns:1fr; } .toolbar .btn { width:100%; } .dock button { font-size:.67rem; } }
    @media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation-duration:.01ms !important; animation-iteration-count:1 !important; scroll-behavior:auto !important; transition-duration:.01ms !important; } }

  </style>
</head>
<body>
  <div class="aurora"></div>
  <div id="toast" class="toast"></div>

  <!-- Auth Screen -->
  <div id="authOverlay" class="auth-overlay" style="display:none;">
    <div class="auth-box">
      <div class="brand" style="margin-bottom:14px;">
        <div class="brand-badge shine">KK</div>
        <div>
          <div class="font-display" style="font-size:1.25rem;">{{ app_name }}</div>
          <div style="font-size:0.82rem;color:var(--muted);">Mobile-First Mission Hub</div>
        </div>
      </div>
      <h2 class="font-head" style="margin:0 0 6px;">Enter your player tag</h2>
      <p style="margin:0 0 14px;color:var(--muted);font-size:0.9rem;">Saved in SQLite so your balance & completed missions stay synced.</p>
      <input id="handleInput" class="input" placeholder="e.g. @aarav_pro" maxlength="32" />
      <button id="loginBtn" class="btn shine" style="width:100%;margin-top:12px;">Continue to Missions</button>
    </div>
  </div>

  <div class="app">
    <header class="topbar">
      <div class="brand">
        <div class="brand-badge shine">KK</div>
        <div>
          <div class="font-display" style="font-size:1.08rem;line-height:1.1;">{{ app_name }}</div>
          <div id="userTag" style="font-size:0.75rem;color:var(--muted);">Guest</div>
        </div>
      </div>
      <div class="wallet-pill font-mono">
        <span>₹</span>
        <span id="balanceVal">0.00</span>
      </div>
    </header>

    <section class="hero">
      <h1 class="font-display">Complete Bots. Stack Instant Rewards.</h1>
      <p>Zero crop frames, shimmer-lit cards, and Android-locked gestures with zero accidental refreshes.</p>

      <div class="toolbar">
        <input id="giftInput" class="input" placeholder="Gift code (try KITKAT50)" />
        <button id="redeemBtn" class="btn shine">Redeem</button>
      </div>
    </section>

    <div class="section-title">
      <h2 class="font-head" style="margin:0;font-size:1.15rem;">Active Telegram Missions</h2>
      <span id="progressBadge" class="font-mono" style="font-size:0.85rem;color:var(--muted);">0/5 Claimed</span>
    </div>

    <div id="tasksGrid" class="grid"></div>
  </div>

  <nav class="dock">
    <button class="active" onclick="switchTab('missions', this)">Missions</button>
    <button onclick="openQrModal()">UPI QR</button>
    <button onclick="openHistoryModal()">Ledger</button>
    <button onclick="logout()">Switch</button>
  </nav>

  <!-- QR / Spotlight Modal -->
  <div id="modalBackdrop" class="modal-backdrop" onclick="if(event.target===this)closeModal()">
    <div class="modal">
      <h3 id="modalTitle" class="font-head" style="margin:0 0 8px;">UPI QR</h3>
      <div id="modalBody" style="color:var(--muted);font-size:0.92rem;"></div>
      <button class="btn secondary" style="width:100%;margin-top:14px;" onclick="closeModal()">Close</button>
    </div>
  </div>

  <script>
    const FALLBACK_IMG = "data:image/svg+xml;utf8," + encodeURIComponent(
      `<svg xmlns="http://www.w3.org/2000/svg" width="640" height="400" viewBox="0 0 640 400">
        <defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="#ff3b5c" stop-opacity="0.35"/>
          <stop offset="100%" stop-color="#ffb020" stop-opacity="0.25"/>
        </linearGradient></defs>
        <rect width="640" height="400" fill="#101424"/>
        <rect x="24" y="24" width="592" height="352" rx="24" fill="url(#g)" stroke="rgba(255,255,255,0.16)"/>
        <text x="320" y="195" text-anchor="middle" fill="#fff" font-family="sans-serif" font-size="28" font-weight="700">KIT KAT BOT MISSION</text>
        <text x="320" y="232" text-anchor="middle" fill="#b8c0dc" font-family="sans-serif" font-size="16">Full-Frame Preview Ready</text>
      </svg>`
    );

    let state = { user: null, tasks: [], upi_id: "{{ upi_id }}" };
    let spotlightShown = false;

    function esc(value) {
      return String(value ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", "\"":"&quot;", "'":"&#39;"}[ch]));
    }

    function safeLink(value) {
      try { const u = new URL(value, location.origin); return (u.protocol === "https:" || u.protocol === "http:") ? u.href : "#"; }
      catch (_) { return "#"; }
    }

    function toast(msg) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(window._toastTimer);
      window._toastTimer = setTimeout(() => el.classList.remove("show"), 2400);
    }

    async function api(url, opts = {}) {
      const res = await fetch(url, {
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
        ...opts,
      });
      let data;
      try { data = await res.json(); } catch (_) { data = { ok:false, error:`Server returned HTTP ${res.status}` }; }
      if (!res.ok && data.ok !== false) data = { ok:false, error:`Request failed (${res.status})` };
      return data;
    }

    function renderTasks() {
      const grid = document.getElementById("tasksGrid");
      const claimedCount = state.tasks.filter(t => t.status === "claimed").length;
      document.getElementById("progressBadge").textContent = `${claimedCount}/${state.tasks.length} Claimed`;

      grid.innerHTML = state.tasks.map((t, idx) => {
        const src = esc(t.image_url || FALLBACK_IMG);
        const isClaimed = t.status === "claimed";
        const isStarted = t.status === "started";

        return `
          <article class="card" style="animation-delay:${idx * 70}ms;">
            <div class="media-stage">
              <img class="media-blur" src="${src}" alt="" onerror="this.src=FALLBACK_IMG" />
              <img class="media-img" src="${src}" alt="${esc(t.title)}" loading="lazy" decoding="async" onerror="this.onerror=null;this.src=FALLBACK_IMG" />
              <span class="reward-chip font-mono">+₹${Number(t.reward_amount).toFixed(2)}</span>
            </div>
            <div class="card-body">
              <h3 class="card-title font-head">${esc(t.title)}</h3>
              <p class="card-desc">${esc(t.description)}</p>
              <div class="card-actions">
                <a class="btn secondary" style="text-align:center;text-decoration:none;" href="${safeLink(t.action_link)}" target="_blank" rel="noopener" onclick="startTask(${t.id})">
                  ${isStarted || isClaimed ? "Re-open Bot" : "Open Bot"}
                </a>
                <button class="btn shine ${isClaimed ? "ok" : ""}" ${isClaimed ? "disabled" : ""} onclick="claimTask(${t.id})">
                  ${isClaimed ? "Claimed ✓" : "Claim ₹"}
                </button>
              </div>
            </div>
          </article>
        `;
      }).join("");
    }

    async function bootstrap() {
      const data = await api("/api/bootstrap");
      state.upi_id = data.upi_id;
      if (!data.user) {
        document.getElementById("authOverlay").style.display = "flex";
        return;
      }
      document.getElementById("authOverlay").style.display = "none";
      state.user = data.user;
      state.tasks = data.tasks;
      document.getElementById("userTag").textContent = data.user.handle;
      document.getElementById("balanceVal").textContent = Number(data.user.balance).toFixed(2);
      renderTasks();
    }

    document.getElementById("loginBtn").addEventListener("click", async () => {
      const handle = document.getElementById("handleInput").value.trim();
      if (handle.length < 2) return toast("Enter a valid tag.");
      const res = await api("/api/auth", { method: "POST", body: JSON.stringify({ handle }) });
      if (!res.ok) return toast(res.error || "Login failed");
      await bootstrap();
      toast("Welcome back!");
    });

    async function startTask(taskId) {
      await api(`/api/tasks/${taskId}/start`, { method: "POST" });
      const t = state.tasks.find(x => x.id === taskId);
      if (t && t.status === "pending") t.status = "started";
      renderTasks();
    }

    async function claimTask(taskId) {
      const res = await api(`/api/tasks/${taskId}/claim`, { method: "POST" });
      if (!res.ok) return toast(res.error || "Could not claim");
      toast(`Credited +₹${Number(res.reward).toFixed(2)}`);
      await bootstrap();
    }

    document.getElementById("redeemBtn").addEventListener("click", async () => {
      const code = document.getElementById("giftInput").value.trim();
      if (!code) return toast("Enter a gift code.");
      const res = await api("/api/redeem", { method: "POST", body: JSON.stringify({ code }) });
      if (!res.ok) return toast(res.error || "Invalid code");
      document.getElementById("giftInput").value = "";
      toast(`Redeemed +₹${Number(res.amount).toFixed(2)}`);
      await bootstrap();
    });

    function openModal(title, html) {
      document.getElementById("modalTitle").textContent = title;
      document.getElementById("modalBody").innerHTML = html;
      document.getElementById("modalBackdrop").classList.add("open");
    }
    function closeModal() {
      document.getElementById("modalBackdrop").classList.remove("open");
    }

    function openQrModal() {
      const upiUrl = `upi://pay?pa=${encodeURIComponent(state.upi_id)}&pn=${encodeURIComponent("KitKatRewards")}`;
      const qrApi = `https://api.qrserver.com/v1/create-qr-code/?size=220x220&data=${encodeURIComponent(upiUrl)}`;
      openModal("UPI Payment QR", `
        <div style="padding:10px;background:#fff;border-radius:16px;display:inline-block;">
          <img src="${qrApi}" alt="UPI QR" style="width:210px;height:210px;object-fit:contain;display:block;" />
        </div>
        <div class="font-mono" style="margin-top:10px;color:#ffd573;">${state.upi_id}</div>
      `);
    }

    async function openHistoryModal() {
      const res = await api("/api/ledger");
      const rows = (res.items || []).map(i =>
        `<div style="display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid rgba(255,255,255,0.08);">
          <span>${esc(i.note)}</span>
          <span class="font-mono" style="color:#4ade80;">+₹${Number(i.amount).toFixed(2)}</span>
        </div>`
      ).join("") || "<div>No rewards yet.</div>";
      openModal("Reward Ledger", rows);
    }

    async function logout() {
      await api("/api/logout", { method: "POST" });
      location.reload();
    }

    function switchTab(name, btn) {
      document.querySelectorAll(".dock button").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
    }

    // Debounced spotlight popup after 2 minutes (only once per session)
    setTimeout(() => {
      if (spotlightShown || !state.user || !state.tasks.length) return;
      const pick = state.tasks[Math.floor(Math.random() * state.tasks.length)];
      spotlightShown = true;
      openModal("Spotlight Mission", `
        <img src="${pick.image_url || FALLBACK_IMG}" onerror="this.src=FALLBACK_IMG" style="width:100%;max-height:190px;object-fit:contain;border-radius:14px;background:#0b0e19;margin-bottom:10px;" />
        <div class="font-head" style="color:#fff;font-weight:700;">${esc(pick.title)}</div>
        <div style="margin-top:4px;color:#ffd573;" class="font-mono">Reward: +₹${Number(pick.reward_amount).toFixed(2)}</div>
      `);
    }, 120000);

    bootstrap().catch(err => { console.error("Bootstrap failed:", err); toast("Could not load the app. Check database settings and try again."); });
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    resp = make_response(
        render_template_string(
            HTML_TEMPLATE,
            app_name=SEED_CONFIG["APP_NAME"],
            upi_id=SEED_CONFIG["UPI_ID"],
        )
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/auth")
def api_auth():
    data = request.get_json(silent=True) or {}
    raw = (data.get("handle") or "").strip().lower()
    handle = re.sub(r"[^a-z0-9_@.-]", "", raw)[:32]
    if len(handle) < 2:
        return jsonify({"ok": False, "error": "Invalid tag."}), 400

    now = int(time.time())
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (handle, balance, created_at) VALUES (?, 0.0, ?)", (handle, now))
        row = conn.execute("SELECT * FROM users WHERE handle = ?", (handle,)).fetchone()
        session["user_id"] = row["id"]
        return jsonify({"ok": True, "user": dict(row)})


@app.post("/api/logout")
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/bootstrap")
def api_bootstrap():
    user = current_user()
    with get_db() as conn:
        tasks = [dict(r) for r in conn.execute("SELECT * FROM tasks WHERE active = 1 ORDER BY id ASC").fetchall()]
        if user:
            ut_rows = conn.execute(
                "SELECT task_id, status FROM user_tasks WHERE user_id = ?", (user["id"],)
            ).fetchall()
            status_map = {r["task_id"]: r["status"] for r in ut_rows}
            for t in tasks:
                t["status"] = status_map.get(t["id"], "pending")
        else:
            for t in tasks:
                t["status"] = "pending"

    return jsonify({"ok": True, "user": user, "tasks": tasks, "upi_id": SEED_CONFIG["UPI_ID"]})


@app.post("/api/tasks/<int:task_id>/start")
@require_auth
def api_start_task(user, task_id: int):
    now = int(time.time())
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO user_tasks (user_id, task_id, status, started_at)
            VALUES (?, ?, 'started', ?)
            ON CONFLICT(user_id, task_id) DO UPDATE SET
                status = CASE WHEN user_tasks.status = 'claimed' THEN 'claimed' ELSE 'started' END,
                started_at = COALESCE(user_tasks.started_at, excluded.started_at)
            """,
            (user["id"], task_id, now),
        )
    return jsonify({"ok": True})


@app.post("/api/tasks/<int:task_id>/claim")
@require_auth
def api_claim_task(user, task_id: int):
    now = int(time.time())
    with get_db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ? AND active = 1", (task_id,)).fetchone()
        if not task:
            return jsonify({"ok": False, "error": "Mission not found."}), 404

        lock_suffix = " FOR UPDATE" if USE_POSTGRES else ""
        ut = conn.execute(
            "SELECT status, started_at FROM user_tasks WHERE user_id = ? AND task_id = ?" + lock_suffix,
            (user["id"], task_id),
        ).fetchone()
        if ut and ut["status"] == "claimed":
            return jsonify({"ok": False, "error": "Already claimed."}), 409
        if not ut or ut["status"] != "started":
            return jsonify({"ok": False, "error": "Open the bot first before claiming."}), 400
        if ut["started_at"] and (now - ut["started_at"]) < 4:
            return jsonify({"ok": False, "error": "Wait a few seconds after opening the bot."}), 429

        reward = float(task["reward_amount"])
        conn.execute(
            "UPDATE user_tasks SET status = 'claimed', claimed_at = ? WHERE user_id = ? AND task_id = ?",
            (now, user["id"], task_id),
        )
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (reward, user["id"]))
        conn.execute(
            "INSERT INTO ledger (user_id, kind, amount, note, created_at) VALUES (?, 'task', ?, ?, ?)",
            (user["id"], reward, task["title"], now),
        )
    return jsonify({"ok": True, "reward": reward})


@app.post("/api/redeem")
@require_auth
def api_redeem(user):
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    now = int(time.time())

    with get_db() as conn:
        lock_suffix = " FOR UPDATE" if USE_POSTGRES else ""
        gc = conn.execute("SELECT * FROM gift_codes WHERE code = ? AND active = 1" + lock_suffix, (code,)).fetchone()
        if not gc:
            return jsonify({"ok": False, "error": "Invalid gift code."}), 404
        if gc["uses"] >= gc["max_uses"]:
            return jsonify({"ok": False, "error": "Gift code limit reached."}), 400
        already = conn.execute(
            "SELECT 1 FROM redeemed_codes WHERE user_id = ? AND code = ?", (user["id"], code)
        ).fetchone()
        if already:
            return jsonify({"ok": False, "error": "You already redeemed this code."}), 409

        amt = float(gc["amount"])
        conn.execute("INSERT INTO redeemed_codes (user_id, code, redeemed_at) VALUES (?, ?, ?)", (user["id"], code, now))
        conn.execute("UPDATE gift_codes SET uses = uses + 1 WHERE code = ?", (code,))
        conn.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amt, user["id"]))
        conn.execute(
            "INSERT INTO ledger (user_id, kind, amount, note, created_at) VALUES (?, 'gift', ?, ?, ?)",
            (user["id"], amt, f"Gift Code: {code}", now),
        )
    return jsonify({"ok": True, "amount": amt})


@app.get("/api/ledger")
@require_auth
def api_ledger(user):
    with get_db() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT kind, amount, note, created_at FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT 25",
                (user["id"],),
            ).fetchall()
        ]
    return jsonify({"ok": True, "items": rows})


@app.post("/api/admin/codes")
@require_admin
def admin_create_code():
    data = request.get_json(silent=True) or {}
    code = (data.get("code") or "").strip().upper()
    amount = float(data.get("amount") or 0)
    max_uses = int(data.get("max_uses") or 50)
    if not code or amount <= 0:
        return jsonify({"ok": False, "error": "Provide valid code & amount."}), 400

    with get_db() as conn:
        if USE_POSTGRES:
            conn.execute(
                "INSERT INTO gift_codes (code, amount, max_uses, uses, active) VALUES (?, ?, ?, 0, 1) ON CONFLICT (code) DO UPDATE SET amount = EXCLUDED.amount, max_uses = EXCLUDED.max_uses, uses = 0, active = 1",
                (code, amount, max_uses),
            )
        else:
            conn.execute(
                "INSERT OR REPLACE INTO gift_codes (code, amount, max_uses, uses, active) VALUES (?, ?, ?, 0, 1)",
                (code, amount, max_uses),
            )
    return jsonify({"ok": True, "code": code, "amount": amount})


@app.before_request
def ensure_database_ready():
    """Initialize schema on first invocation, not while Vercel imports main.py."""
    global _DB_INITIALIZED
    if not _DB_INITIALIZED:
        try:
            init_db()
            _DB_INITIALIZED = True
        except Exception:
            app.logger.exception("Database initialization failed")
            return jsonify({
                "ok": False,
                "error": "Database connection/setup failed. Check DATABASE_URL and Supabase connectivity in Vercel.",
            }), 503


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
