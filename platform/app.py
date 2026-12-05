from __future__ import annotations

import json
import hashlib
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import sys
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from getpass import getpass
from html import escape
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

import requests
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from flask import Flask, abort, flash, g, has_request_context, redirect, render_template, request, session, url_for
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import check_password_hash, generate_password_hash

from instagrapi import Client
from instagrapi.exceptions import ClientError, TwoFactorRequired
from saas_db import control_connection, postgres_enabled, schema_name, workspace_connection

load_dotenv(Path(__file__).resolve().parent / ".env")

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = Path(os.getenv("PLATFORM_INSTANCE_DIR", BASE_DIR / "instance"))
DB_PATH = INSTANCE_DIR / "agency.sqlite3"
CONTROL_DB_PATH = INSTANCE_DIR / "saas.sqlite3"
WORKSPACES_DIR = INSTANCE_DIR / "workspaces"
DATABASE_URL = os.getenv("DATABASE_URL")
SESSION_PATH = INSTANCE_DIR / "instagram-session.enc"
USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9._]{1,30}$")
TELEGRAM_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{5,32}$")
TELEGRAM_CHAT_ID_PATTERN = re.compile(r"^-?\d+$")
CHART_COLORS = ("#5544d8", "#16876c", "#e78b32", "#c24569", "#2972b8", "#8562bb")
VA_REEL_RECENT_DAYS = 3
LOW_REEL_VIEW_THRESHOLD = 100
LOW_REEL_VIEW_AGE_HOURS = 5
DAILY_COACHING_TASK_COUNT = 5
POSTING_SLOT_HOURS = 2
MIN_POSTS_PER_RECOMMENDED_SLOT = 3
MAX_RECOMMENDED_POSTING_SLOTS = 3
MAX_HASHTAGS_PER_NICHE = 3
TELEGRAM_MESSAGE_LIMIT = 3900
DAILY_SYNC_POLL_SECONDS = 30
NICHE_ANALYSIS_LOOKBACK_DAYS = 30
COMPARABLE_POST_AGE_HOURS = 48
POST_AGE_TOLERANCE_HOURS = 24
DISCOVERY_REELS_PER_HASHTAG = 12
DISCOVERY_FEED_REEL_LIMIT = 10
MAX_DISCOVERY_PROFILES_PER_NICHE = 8
DISCOVERY_ACTIVE_DAYS = 7
DISCOVERY_GROWTH_WINDOW_DAYS = 7
DISCOVERY_MIN_FOLLOWER_GROWTH_PERCENT = 10
DISCOVERY_MIN_REEL_VIEW_RATIO = 2
FRENCH_TIMEZONE = ZoneInfo("Europe/Paris")
FRENCH_WEEKDAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
FRENCH_MONTHS = (
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)
VIEWS = {
    "overview": "Tableau de bord",
    "accounts": "Comptes VA",
    "niches": "Niches surveillées",
    "recommendations": "Profils observés & conseils",
    "management": "Gestion & paramètres",
}

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("PLATFORM_SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=(
        os.getenv("COOKIE_SECURE", "").lower() in {"1", "true", "yes"}
        or bool(os.getenv("RAILWAY_ENVIRONMENT"))
    ),
    PREFERRED_URL_SCHEME="https" if os.getenv("RAILWAY_ENVIRONMENT") else "http",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)
if os.getenv("RAILWAY_ENVIRONMENT") and not os.getenv("PLATFORM_SECRET_KEY"):
    raise RuntimeError("PLATFORM_SECRET_KEY doit être défini sur Railway.")
app.config["WTF_CSRF_TIME_LIMIT"] = 3600
CSRFProtect(app)
logger = logging.getLogger(__name__)
DUMMY_PASSWORD_HASH = generate_password_hash("invalid-account-placeholder")
_daily_sync_scheduler_lock = threading.Lock()
_daily_sync_scheduler_thread: threading.Thread | None = None
_daily_sync_scheduler_stop = threading.Event()
_sync_execution_lock = threading.Lock()
_workspace_context: ContextVar[str | None] = ContextVar("workspace_id", default=None)
DEFAULT_WORKSPACE_ID: str | None = None


@contextmanager
def control_db():
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    with control_connection(CONTROL_DB_PATH, DATABASE_URL) as connection:
        yield connection


def active_workspace_id() -> str | None:
    if has_request_context():
        return getattr(g, "workspace_id", None)
    return _workspace_context.get() or DEFAULT_WORKSPACE_ID


@contextmanager
def workspace_context(workspace_id: str):
    token = _workspace_context.set(workspace_id)
    try:
        yield
    finally:
        _workspace_context.reset(token)


@contextmanager
def database(workspace_id: str | None = None):
    resolved_workspace_id = workspace_id or active_workspace_id()
    if not resolved_workspace_id:
        raise RuntimeError("Aucun espace de travail n’est sélectionné.")
    with workspace_connection(resolved_workspace_id, WORKSPACES_DIR, DATABASE_URL) as connection:
        yield connection


def initialize_database(workspace_id: str | None = None) -> None:
    global DEFAULT_WORKSPACE_ID
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    resolved_workspace_id = workspace_id or str(uuid.uuid5(uuid.NAMESPACE_URL, "insta-ketrika:admin-workspace"))
    if workspace_id is None:
        DEFAULT_WORKSPACE_ID = resolved_workspace_id
    with control_db() as connection:
        if postgres_enabled(DATABASE_URL):
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_email TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    legacy_imported INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id BIGSERIAL PRIMARY KEY,
                    workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
                    email TEXT NOT NULL UNIQUE,
                    full_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'manager')),
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS manager_invitations (
                    id BIGSERIAL PRIMARY KEY,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    email TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    expires_at TEXT NOT NULL,
                    used_at TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id BIGSERIAL PRIMARY KEY,
                    actor_user_id BIGINT,
                    actor_email TEXT NOT NULL,
                    workspace_id TEXT,
                    action TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    ip_address TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS login_attempts (
                    email TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    window_started_at TEXT NOT NULL,
                    PRIMARY KEY(email, ip_address)
                )
                """
            )
        else:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_email TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
                    legacy_imported INTEGER NOT NULL DEFAULT 0 CHECK(legacy_imported IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY,
                    workspace_id TEXT REFERENCES workspaces(id) ON DELETE CASCADE,
                    email TEXT NOT NULL UNIQUE,
                    full_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'manager')),
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
                    created_at TEXT NOT NULL,
                    last_login_at TEXT
                );
                CREATE TABLE IF NOT EXISTS manager_invitations (
                    id INTEGER PRIMARY KEY,
                    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                    email TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    expires_at TEXT NOT NULL,
                    used_at TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY,
                    actor_user_id INTEGER,
                    actor_email TEXT NOT NULL,
                    workspace_id TEXT,
                    action TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    ip_address TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS login_attempts (
                    email TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    window_started_at TEXT NOT NULL,
                    PRIMARY KEY(email, ip_address)
                );
                """
            )
        if workspace_id is None:
            connection.execute(
                "INSERT INTO workspaces (id, name, owner_email, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(id) DO NOTHING",
                (resolved_workspace_id, "Espace administrateur", "admin@local.invalid", utc_now()),
            )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_platform_admin ON users(role) WHERE role='admin'"
        )
        if postgres_enabled(DATABASE_URL):
            connection.execute(
                """
                CREATE OR REPLACE FUNCTION public.datetime(value text)
                RETURNS timestamp with time zone
                LANGUAGE plpgsql STABLE AS $$
                BEGIN
                    IF value IS NULL THEN RETURN NULL; END IF;
                    IF lower(value) = 'now' THEN RETURN CURRENT_TIMESTAMP; END IF;
                    RETURN value::timestamp with time zone;
                END;
                $$
                """
            )
            connection.execute(
                """
                CREATE OR REPLACE FUNCTION public.datetime(value text, modifier text)
                RETURNS timestamp with time zone
                LANGUAGE plpgsql STABLE AS $$
                DECLARE
                    base_time timestamp with time zone;
                    day_offset integer;
                    parsed_modifier text[];
                BEGIN
                    base_time := public.datetime(value);
                    IF modifier IS NULL THEN RETURN base_time; END IF;
                    parsed_modifier := regexp_match(modifier, '^([+-]?[0-9]+) days?$');
                    IF parsed_modifier IS NULL THEN
                        RAISE EXCEPTION 'Unsupported datetime modifier: %', modifier;
                    END IF;
                    day_offset := parsed_modifier[1]::integer;
                    RETURN base_time + make_interval(days => day_offset);
                END;
                $$
                """
            )
            connection.execute(
                """
                CREATE OR REPLACE FUNCTION public.julianday(value text)
                RETURNS double precision
                LANGUAGE SQL STABLE AS $$
                    SELECT EXTRACT(EPOCH FROM value::timestamp with time zone) / 86400.0 + 2440587.5
                $$
                """
            )

    if workspace_id is None and not postgres_enabled(DATABASE_URL):
        workspace_path = WORKSPACES_DIR / f"{uuid.UUID(resolved_workspace_id).hex}.sqlite3"
        if not workspace_path.exists() and DB_PATH.is_file():
            source = sqlite3.connect(DB_PATH)
            try:
                legacy_tables = source.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='va_accounts'"
                ).fetchone()[0]
                if legacy_tables:
                    WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
                    destination = sqlite3.connect(workspace_path)
                    try:
                        source.backup(destination)
                    finally:
                        destination.close()
            finally:
                source.close()

    with database(resolved_workspace_id) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS va_accounts (
                id INTEGER PRIMARY KEY,
                va_name TEXT NOT NULL,
                expected_username TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS models (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                username TEXT NOT NULL UNIQUE,
                telegram_chat_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS model_va_assignments (
                model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                va_account_id INTEGER NOT NULL REFERENCES va_accounts(id) ON DELETE CASCADE,
                telegram_username TEXT NOT NULL DEFAULT '',
                telegram_thread_id INTEGER,
                PRIMARY KEY(model_id, va_account_id)
            );
            CREATE TABLE IF NOT EXISTS niches (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS niche_profiles (
                id INTEGER PRIMARY KEY,
                niche_id INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(niche_id, username)
            );
            CREATE TABLE IF NOT EXISTS follow_states (
                va_account_id INTEGER NOT NULL REFERENCES va_accounts(id) ON DELETE CASCADE,
                niche_profile_id INTEGER NOT NULL REFERENCES niche_profiles(id) ON DELETE CASCADE,
                state TEXT NOT NULL CHECK(state IN ('following', 'not_following')),
                updated_at TEXT NOT NULL,
                PRIMARY KEY(va_account_id, niche_profile_id)
            );
            CREATE TABLE IF NOT EXISTS account_snapshots (
                id INTEGER PRIMARY KEY,
                va_account_id INTEGER NOT NULL REFERENCES va_accounts(id) ON DELETE CASCADE,
                followers_count INTEGER,
                media_count INTEGER,
                synced_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profile_snapshots (
                id INTEGER PRIMARY KEY,
                niche_profile_id INTEGER NOT NULL REFERENCES niche_profiles(id) ON DELETE CASCADE,
                followers_count INTEGER,
                media_count INTEGER,
                synced_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS recent_posts (
                id INTEGER PRIMARY KEY,
                owner_type TEXT NOT NULL CHECK(owner_type IN ('va', 'niche')),
                owner_id INTEGER NOT NULL,
                media_id TEXT NOT NULL,
                caption TEXT,
                media_type TEXT,
                permalink TEXT,
                published_at TEXT,
                like_count INTEGER,
                comments_count INTEGER,
                view_count INTEGER,
                synced_at TEXT NOT NULL,
                UNIQUE(owner_type, owner_id, media_id)
            );
            CREATE TABLE IF NOT EXISTS post_metric_snapshots (
                id INTEGER PRIMARY KEY,
                recent_post_id INTEGER NOT NULL REFERENCES recent_posts(id) ON DELETE CASCADE,
                observation_date TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                followers_count INTEGER,
                view_count INTEGER,
                like_count INTEGER,
                comments_count INTEGER,
                UNIQUE(recent_post_id, observation_date)
            );
            CREATE TABLE IF NOT EXISTS daily_coaching_tasks (
                id INTEGER PRIMARY KEY,
                va_account_id INTEGER NOT NULL REFERENCES va_accounts(id) ON DELETE CASCADE,
                task_date TEXT NOT NULL,
                task_order INTEGER NOT NULL,
                title TEXT NOT NULL,
                instruction TEXT NOT NULL,
                source TEXT NOT NULL CHECK(source IN ('gemini', 'rules')),
                completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0, 1)),
                created_at TEXT NOT NULL,
                UNIQUE(va_account_id, task_date, task_order)
            );
            CREATE TABLE IF NOT EXISTS niche_hashtags (
                id INTEGER PRIMARY KEY,
                niche_id INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
                hashtag TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(niche_id, hashtag)
            );
            CREATE TABLE IF NOT EXISTS discovered_profiles (
                id INTEGER PRIMARY KEY,
                niche_id INTEGER NOT NULL REFERENCES niches(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                UNIQUE(niche_id, username)
            );
            CREATE TABLE IF NOT EXISTS discovered_profile_snapshots (
                id INTEGER PRIMARY KEY,
                discovered_profile_id INTEGER NOT NULL
                    REFERENCES discovered_profiles(id) ON DELETE CASCADE,
                followers_count INTEGER,
                synced_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS discovered_reels (
                id INTEGER PRIMARY KEY,
                discovered_profile_id INTEGER NOT NULL
                    REFERENCES discovered_profiles(id) ON DELETE CASCADE,
                media_id TEXT NOT NULL,
                permalink TEXT NOT NULL,
                published_at TEXT NOT NULL,
                view_count INTEGER,
                synced_at TEXT NOT NULL,
                UNIQUE(discovered_profile_id, media_id)
            );
            CREATE TABLE IF NOT EXISTS telegram_settings (
                id INTEGER PRIMARY KEY CHECK(id=1),
                encrypted_bot_token BLOB NOT NULL,
                chat_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gemini_settings (
                id INTEGER PRIMARY KEY CHECK(id=1),
                encrypted_api_key BLOB NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_sync_settings (
                id INTEGER PRIMARY KEY CHECK(id=1),
                enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
                sync_time TEXT NOT NULL DEFAULT '08:00',
                last_run_date TEXT,
                last_run_at TEXT,
                last_run_status TEXT NOT NULL DEFAULT 'never',
                last_run_message TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_niche_hashtags_niche_id
                ON niche_hashtags(niche_id);
            CREATE INDEX IF NOT EXISTS idx_model_va_assignments_va_id
                ON model_va_assignments(va_account_id);
            CREATE INDEX IF NOT EXISTS idx_discovered_snapshots_profile_synced
                ON discovered_profile_snapshots(discovered_profile_id, synced_at);
            CREATE INDEX IF NOT EXISTS idx_discovered_reels_profile_published
                ON discovered_reels(discovered_profile_id, published_at);
            CREATE INDEX IF NOT EXISTS idx_post_metric_snapshots_post_observed
                ON post_metric_snapshots(recent_post_id, observed_at);
            CREATE INDEX IF NOT EXISTS idx_daily_coaching_tasks_date_account
                ON daily_coaching_tasks(task_date, va_account_id, task_order);
            """
        )
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS crm_tasks (
                id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                due_at TEXT,
                completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0, 1)),
                va_account_id INTEGER REFERENCES va_accounts(id) ON DELETE SET NULL,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS account_notes (
                id INTEGER PRIMARY KEY,
                va_account_id INTEGER REFERENCES va_accounts(id) ON DELETE CASCADE,
                niche_profile_id INTEGER REFERENCES niche_profiles(id) ON DELETE CASCADE,
                note TEXT NOT NULL,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                CHECK((va_account_id IS NOT NULL) != (niche_profile_id IS NOT NULL))
            );
            CREATE INDEX IF NOT EXISTS idx_crm_tasks_due_completed
                ON crm_tasks(completed, due_at);
            CREATE INDEX IF NOT EXISTS idx_account_notes_va_created
                ON account_notes(va_account_id, created_at);
            """
        )
        if postgres_enabled(DATABASE_URL):
            model_columns = {
                row["column_name"]
                for row in connection.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='models'"
                ).fetchall()
            }
            assignment_columns = {
                row["column_name"]
                for row in connection.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='model_va_assignments'"
                ).fetchall()
            }
        else:
            model_columns = {row["name"] for row in connection.execute("PRAGMA table_info(models)")}
            assignment_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(model_va_assignments)")
            }
        if "telegram_chat_id" not in model_columns:
            connection.execute("ALTER TABLE models ADD COLUMN telegram_chat_id TEXT NOT NULL DEFAULT ''")
        if "telegram_username" not in assignment_columns:
            connection.execute(
                "ALTER TABLE model_va_assignments ADD COLUMN telegram_username TEXT NOT NULL DEFAULT ''"
            )
        if "telegram_thread_id" not in assignment_columns:
            connection.execute("ALTER TABLE model_va_assignments ADD COLUMN telegram_thread_id INTEGER")

    if workspace_id is None:
        if postgres_enabled(DATABASE_URL):
            migrate_legacy_data(resolved_workspace_id)
        else:
            with control_db() as connection:
                workspace = connection.execute(
                    "SELECT legacy_imported FROM workspaces WHERE id=?",
                    (resolved_workspace_id,),
                ).fetchone()
                if workspace and not workspace["legacy_imported"]:
                    workspace_path = WORKSPACES_DIR / f"{uuid.UUID(resolved_workspace_id).hex}.sqlite3"
                    if workspace_path.is_file() and DB_PATH.is_file():
                        source = sqlite3.connect(DB_PATH)
                        try:
                            has_legacy_data = source.execute(
                                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='va_accounts'"
                            ).fetchone()[0]
                        finally:
                            source.close()
                        if has_legacy_data:
                            connection.execute(
                                "UPDATE workspaces SET legacy_imported=1 WHERE id=?",
                                (resolved_workspace_id,),
                            )


def create_workspace(name: str, owner_email: str) -> str:
    workspace_id = str(uuid.uuid4())
    with control_db() as connection:
        connection.execute(
            "INSERT INTO workspaces (id, name, owner_email, created_at) VALUES (?, ?, ?, ?)",
            (workspace_id, name, owner_email, utc_now()),
        )
    initialize_database(workspace_id)
    return workspace_id


def migrate_legacy_data(workspace_id: str) -> int:
    if not DATABASE_URL or not DB_PATH.is_file():
        return 0
    with control_db() as connection:
        workspace = connection.execute(
            "SELECT legacy_imported FROM workspaces WHERE id=?",
            (workspace_id,),
        ).fetchone()
    if not workspace or workspace["legacy_imported"]:
        return 0

    source = sqlite3.connect(DB_PATH)
    source.row_factory = sqlite3.Row
    try:
        table_names = [
            row["name"]
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY rowid"
            )
        ]
        if "va_accounts" not in table_names:
            return 0
        copied_rows = 0
        with database(workspace_id) as destination:
            for table_name in table_names:
                columns = [
                    row["name"]
                    for row in source.execute(f'PRAGMA table_info("{table_name}")')
                ]
                if not columns:
                    continue
                quoted_columns = ", ".join(f'"{column}"' for column in columns)
                placeholders = ", ".join("?" for _ in columns)
                rows = source.execute(f'SELECT {quoted_columns} FROM "{table_name}"').fetchall()
                for row in rows:
                    destination.execute(
                        f'INSERT INTO "{table_name}" ({quoted_columns}) VALUES ({placeholders}) '
                        "ON CONFLICT DO NOTHING",
                        tuple(row[column] for column in columns),
                    )
                    copied_rows += 1
                if "id" in columns:
                    sequence_name = destination.execute(
                        "SELECT pg_get_serial_sequence(?, 'id') AS sequence_name",
                        (f"{schema_name(workspace_id)}.{table_name}",),
                    ).fetchone()["sequence_name"]
                    if sequence_name:
                        max_id = destination.execute(f'SELECT MAX(id) AS max_id FROM "{table_name}"').fetchone()[
                            "max_id"
                        ]
                        destination.execute(
                            "SELECT setval(?, ?, ?)",
                            (sequence_name, max_id or 1, max_id is not None),
                        )
            destination.execute(
                "UPDATE public.workspaces SET legacy_imported=1 WHERE id=?",
                (workspace_id,),
            )
        return copied_rows
    finally:
        source.close()


def valid_email(value: str) -> bool:
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value))


def current_platform_user():
    return getattr(g, "current_user", None) if has_request_context() else None


def require_admin():
    user = current_platform_user()
    if not user or user["role"] != "admin":
        abort(403)
    return user


@app.before_request
def load_authenticated_workspace():
    if request.endpoint in {"static", "setup", "login", "accept_invitation"}:
        return None

    with control_db() as connection:
        user_count = connection.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
        if not user_count:
            return redirect(url_for("setup"))
        user = None
        user_id = session.get("user_id")
        if user_id:
            user = connection.execute(
                "SELECT id, workspace_id, email, full_name, role, active FROM users WHERE id=?",
                (user_id,),
            ).fetchone()
            if not user or not user["active"]:
                user = None
                session.clear()
        if user and user["role"] == "manager":
            workspace = connection.execute(
                "SELECT id FROM workspaces WHERE id=? AND enabled=1",
                (user["workspace_id"],),
            ).fetchone()
            if not workspace:
                user = None
                session.clear()

    if not user:
        return redirect(url_for("login", next=request.full_path))
    g.current_user = user
    if user["role"] == "manager":
        g.workspace_id = user["workspace_id"]
    else:
        selected_workspace = session.get("active_workspace_id") or user["workspace_id"]
        with control_db() as connection:
            workspace = connection.execute(
                "SELECT id FROM workspaces WHERE id=? AND enabled=1",
                (selected_workspace,),
            ).fetchone()
        if not workspace:
            selected_workspace = user["workspace_id"]
        g.workspace_id = selected_workspace
    if request.endpoint and request.endpoint.startswith("admin_") and user["role"] != "admin":
        abort(403)
    return None


@app.after_request
def record_audit_event(response):
    user = current_platform_user()
    if user and request.method in {"POST", "PUT", "PATCH", "DELETE"} and response.status_code < 400:
        with control_db() as connection:
            connection.execute(
                """
                INSERT INTO audit_events
                    (actor_user_id, actor_email, workspace_id, action, created_at, ip_address)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    user["id"],
                    user["email"],
                    getattr(g, "workspace_id", None),
                    f"{request.method} {request.endpoint or 'unknown'}",
                    utc_now(),
                    request.remote_addr or "",
                ),
            )
    return response


def login_user(user) -> None:
    session.clear()
    session["user_id"] = user["id"]
    if user["role"] == "admin":
        session["active_workspace_id"] = user["workspace_id"]
    session.permanent = True


def normalize_email(value: str) -> str:
    return value.strip().casefold()


def send_manager_invitation(email: str, full_name: str, invite_url: str) -> None:
    host = os.getenv("SMTP_HOST")
    sender = os.getenv("SMTP_FROM")
    if not host or not sender:
        raise RuntimeError("Configure SMTP_HOST et SMTP_FROM avant d’envoyer des invitations.")
    message = EmailMessage()
    message["Subject"] = "Invitation à rejoindre Vigie Niche"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        f"Bonjour {full_name},\n\n"
        "Un administrateur vous invite à créer votre espace manager Vigie Niche.\n"
        f"Ce lien expire dans 48 heures : {invite_url}\n"
    )
    port = int(os.getenv("SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.ehlo()
        if os.getenv("SMTP_STARTTLS", "true").lower() in {"1", "true", "yes"}:
            smtp.starttls()
            smtp.ehlo()
        username = os.getenv("SMTP_USERNAME")
        if username:
            smtp.login(username, os.getenv("SMTP_PASSWORD", ""))
        smtp.send_message(message)


@app.route("/setup", methods=["GET", "POST"])
def setup():
    with control_db() as connection:
        existing_users = connection.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
    if existing_users:
        return redirect(url_for("login"))
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        if not full_name or len(full_name) > 120 or not valid_email(email):
            flash("Indique un nom et une adresse e-mail valides.", "error")
        elif len(password) < 12:
            flash("Le mot de passe doit contenir au moins 12 caractères.", "error")
        else:
            with control_db() as connection:
                existing_users = connection.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
                if existing_users:
                    return redirect(url_for("login"))
                connection.execute(
                    "UPDATE workspaces SET owner_email=? WHERE id=?",
                    (email, DEFAULT_WORKSPACE_ID),
                )
                connection.execute(
                    """
                    INSERT INTO users
                        (workspace_id, email, full_name, password_hash, role, created_at)
                    VALUES (?, ?, ?, ?, 'admin', ?)
                    """,
                    (DEFAULT_WORKSPACE_ID, email, full_name, generate_password_hash(password), utc_now()),
                )
                user = connection.execute(
                    "SELECT id, workspace_id, email, full_name, role FROM users WHERE email=?",
                    (email,),
                ).fetchone()
            login_user(user)
            flash("Compte administrateur créé. Bienvenue sur Vigie Niche.", "success")
            return redirect(url_for("admin_dashboard"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    with control_db() as connection:
        existing_users = connection.execute("SELECT COUNT(*) AS count FROM users").fetchone()["count"]
    if not existing_users:
        return redirect(url_for("setup"))
    if request.method == "POST":
        email = normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        ip_address = request.remote_addr or ""
        window_start = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(timespec="seconds")
        with control_db() as connection:
            attempts = connection.execute(
                "SELECT attempts, window_started_at FROM login_attempts WHERE email=? AND ip_address=?",
                (email, ip_address),
            ).fetchone()
            locked = bool(attempts and attempts["attempts"] >= 5 and attempts["window_started_at"] > window_start)
            user = connection.execute(
                """
                SELECT id, workspace_id, email, full_name, password_hash, role, active
                FROM users WHERE email=?
                """,
                (email,),
            ).fetchone()
        password_matches = (
            check_password_hash(user["password_hash"], password)
            if user
            else check_password_hash(DUMMY_PASSWORD_HASH, password)
        )
        if not locked and user and user["active"] and password_matches:
            login_user(user)
            with control_db() as connection:
                connection.execute("UPDATE users SET last_login_at=? WHERE id=?", (utc_now(), user["id"]))
                connection.execute(
                    "DELETE FROM login_attempts WHERE email=? AND ip_address=?",
                    (email, ip_address),
                )
            destination = request.args.get("next", "")
            if destination.startswith("/") and not destination.startswith("//"):
                return redirect(destination)
            return redirect(url_for("admin_dashboard" if user["role"] == "admin" else "dashboard"))
        if not locked:
            now = utc_now()
            if attempts and attempts["window_started_at"] > window_start:
                attempt_count = attempts["attempts"] + 1
                started_at = attempts["window_started_at"]
            else:
                attempt_count = 1
                started_at = now
            with control_db() as connection:
                connection.execute(
                    """
                    INSERT INTO login_attempts (email, ip_address, attempts, window_started_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(email, ip_address) DO UPDATE SET
                        attempts=excluded.attempts,
                        window_started_at=excluded.window_started_at
                    """,
                    (email, ip_address, attempt_count, started_at),
                )
        flash("Connexion impossible. Vérifie tes informations ou réessaie dans 15 minutes.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/invitation/<token>", methods=["GET", "POST"])
def accept_invitation(token: str):
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with control_db() as connection:
        invitation = connection.execute(
            """
            SELECT id, workspace_id, email, full_name
            FROM manager_invitations
            WHERE token_hash=? AND used_at IS NULL AND expires_at>?
            """,
            (token_hash, utc_now()),
        ).fetchone()
    if not invitation:
        return render_template("invitation.html", invalid=True), 410
    if request.method == "POST":
        password = request.form.get("password", "")
        confirmation = request.form.get("password_confirm", "")
        if len(password) < 12:
            flash("Le mot de passe doit contenir au moins 12 caractères.", "error")
        elif password != confirmation:
            flash("Les mots de passe ne correspondent pas.", "error")
        else:
            with control_db() as connection:
                updated = connection.execute(
                    """
                    UPDATE manager_invitations SET used_at=?
                    WHERE id=? AND used_at IS NULL AND expires_at>?
                    """,
                    (utc_now(), invitation["id"], utc_now()),
                )
                if updated.rowcount != 1:
                    return render_template("invitation.html", invalid=True), 410
                connection.execute(
                    """
                    INSERT INTO users
                        (workspace_id, email, full_name, password_hash, role, created_at)
                    VALUES (?, ?, ?, ?, 'manager', ?)
                    """,
                    (
                        invitation["workspace_id"],
                        invitation["email"],
                        invitation["full_name"],
                        generate_password_hash(password),
                        utc_now(),
                    ),
                )
                user = connection.execute(
                    "SELECT id, workspace_id, email, full_name, role "
                    "FROM users WHERE email=?",
                    (invitation["email"],),
                ).fetchone()
            login_user(user)
            flash("Votre espace manager est prêt.", "success")
            return redirect(url_for("dashboard"))
    return render_template("invitation.html", invalid=False, invitation=invitation)


@app.get("/admin")
def admin_dashboard():
    require_admin()
    with control_db() as connection:
        managers = connection.execute(
            """
            SELECT w.id AS workspace_id, w.name AS workspace_name, w.owner_email, w.enabled,
                u.id AS user_id, u.full_name, u.email, u.active, u.last_login_at
            FROM workspaces w
            LEFT JOIN users u ON u.workspace_id=w.id AND u.role='manager'
            ORDER BY w.created_at DESC
            """
        ).fetchall()
        invitations = connection.execute(
            """
            SELECT i.email, i.full_name, i.expires_at, i.created_at, w.name AS workspace_name
            FROM manager_invitations i JOIN workspaces w ON w.id=i.workspace_id
            WHERE i.used_at IS NULL AND i.expires_at>?
            ORDER BY i.created_at DESC
            """,
            (utc_now(),),
        ).fetchall()
        audit_events = connection.execute(
            "SELECT actor_email, workspace_id, action, created_at, ip_address "
            "FROM audit_events ORDER BY id DESC LIMIT 100"
        ).fetchall()
    return render_template(
        "admin.html",
        managers=managers,
        invitations=invitations,
        audit_events=audit_events,
        active_workspace_id=getattr(g, "workspace_id", None),
    )


@app.post("/admin/managers/invite")
def admin_invite_manager():
    require_admin()
    full_name = request.form.get("full_name", "").strip()
    email = normalize_email(request.form.get("email", ""))
    workspace_name = request.form.get("workspace_name", "").strip()
    if (
        not full_name
        or len(full_name) > 120
        or not workspace_name
        or len(workspace_name) > 120
        or not valid_email(email)
    ):
        flash("Complète le nom, l’e-mail et le nom de l’espace avec des valeurs valides.", "error")
        return redirect(url_for("admin_dashboard"))

    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    workspace_id = str(uuid.uuid4())
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=48)).isoformat(timespec="seconds")
    with control_db() as connection:
        exists = connection.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone()
        pending = connection.execute(
            "SELECT 1 FROM manager_invitations WHERE email=? AND used_at IS NULL AND expires_at>?",
            (email, utc_now()),
        ).fetchone()
        if exists or pending:
            flash("Cette adresse possède déjà un compte ou une invitation active.", "error")
            return redirect(url_for("admin_dashboard"))
        connection.execute(
            "INSERT INTO workspaces (id, name, owner_email, created_at) VALUES (?, ?, ?, ?)",
            (workspace_id, workspace_name, email, utc_now()),
        )
        connection.execute(
            """
            INSERT INTO manager_invitations
                (workspace_id, email, full_name, token_hash, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (workspace_id, email, full_name, token_hash, expires_at, utc_now()),
        )
    initialize_database(workspace_id)
    public_base_url = os.getenv("PUBLIC_BASE_URL", request.url_root).rstrip("/")
    invite_url = f"{public_base_url}{url_for('accept_invitation', token=token)}"
    try:
        send_manager_invitation(email, full_name, invite_url)
    except (OSError, smtplib.SMTPException, RuntimeError) as error:
        with control_db() as connection:
            connection.execute("DELETE FROM manager_invitations WHERE token_hash=?", (token_hash,))
            connection.execute("DELETE FROM workspaces WHERE id=?", (workspace_id,))
        flash(f"Invitation non envoyée : {error}", "error")
    else:
        flash(f"Invitation envoyée à {email}.", "success")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/managers/<int:user_id>/toggle")
def admin_toggle_manager(user_id: int):
    require_admin()
    with control_db() as connection:
        manager = connection.execute(
            "SELECT id, workspace_id, active FROM users WHERE id=? AND role='manager'",
            (user_id,),
        ).fetchone()
        if not manager:
            abort(404)
        new_active = 0 if manager["active"] else 1
        connection.execute("UPDATE users SET active=? WHERE id=?", (new_active, user_id))
        connection.execute(
            "UPDATE workspaces SET enabled=? WHERE id=?",
            (new_active, manager["workspace_id"]),
        )
    flash("Accès manager mis à jour.", "success")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/workspaces/<workspace_id>/open")
def admin_open_workspace(workspace_id: str):
    require_admin()
    with control_db() as connection:
        workspace = connection.execute(
            "SELECT id FROM workspaces WHERE id=? AND enabled=1",
            (workspace_id,),
        ).fetchone()
    if not workspace:
        abort(404)
    session["active_workspace_id"] = workspace_id
    flash("Espace manager ouvert en mode administrateur.", "success")
    return redirect(url_for("dashboard"))


@app.post("/admin/workspaces/close")
def admin_close_workspace():
    user = require_admin()
    session["active_workspace_id"] = user["workspace_id"]
    return redirect(url_for("admin_dashboard"))


def parse_crm_due_at(value: str) -> str | None:
    if not value:
        return None
    try:
        due_at = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("La date de rappel est invalide.") from error
    if due_at.tzinfo is None:
        due_at = due_at.replace(tzinfo=FRENCH_TIMEZONE)
    return due_at.astimezone(timezone.utc).isoformat(timespec="seconds")


@app.post("/crm/tasks")
def create_crm_task():
    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    try:
        due_at = parse_crm_due_at(request.form.get("due_at", ""))
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("dashboard", view="overview"))
    va_id_value = request.form.get("va_account_id", "")
    va_account_id = int(va_id_value) if va_id_value.isdigit() else None
    if not title or len(title) > 160 or len(description) > 2000:
        flash("La tâche doit avoir un titre (160 caractères maximum).", "error")
        return redirect(url_for("dashboard", view="overview"))
    with database() as connection:
        if va_account_id and not connection.execute(
            "SELECT 1 FROM va_accounts WHERE id=?",
            (va_account_id,),
        ).fetchone():
            flash("Le compte VA sélectionné n’existe pas.", "error")
            return redirect(url_for("dashboard", view="overview"))
        user = current_platform_user()
        connection.execute(
            """
            INSERT INTO crm_tasks
                (title, description, due_at, va_account_id, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (title, description, due_at, va_account_id, user["email"], utc_now()),
        )
    flash("Tâche ajoutée à l’agenda.", "success")
    return redirect(url_for("dashboard", view="overview"))


@app.post("/crm/tasks/<int:task_id>/toggle")
def toggle_crm_task(task_id: int):
    with database() as connection:
        task = connection.execute(
            "SELECT completed FROM crm_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if not task:
            abort(404)
        completed = 0 if task["completed"] else 1
        connection.execute(
            "UPDATE crm_tasks SET completed=?, completed_at=? WHERE id=?",
            (completed, utc_now() if completed else None, task_id),
        )
    return redirect(url_for("dashboard", view="overview"))


@app.post("/crm/notes")
def add_account_note():
    target_type, separator, target_id = request.form.get("target", "").partition(":")
    note = request.form.get("note", "").strip()
    if not separator or target_type not in {"va", "profile"} or not target_id.isdigit() or not note or len(note) > 2000:
        flash("Choisis un compte ou un profil et saisis une note (2 000 caractères maximum).", "error")
        return redirect(url_for("dashboard", view="overview"))
    target_id_value = int(target_id)
    with database() as connection:
        if target_type == "va":
            exists = connection.execute("SELECT 1 FROM va_accounts WHERE id=?", (target_id_value,)).fetchone()
            va_id, profile_id = target_id_value, None
        else:
            exists = connection.execute(
                "SELECT 1 FROM niche_profiles WHERE id=?",
                (target_id_value,),
            ).fetchone()
            va_id, profile_id = None, target_id_value
        if not exists:
            flash("Le compte sélectionné n’existe pas.", "error")
            return redirect(url_for("dashboard", view="overview"))
        connection.execute(
            """
            INSERT INTO account_notes
                (va_account_id, niche_profile_id, note, created_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (va_id, profile_id, note, current_platform_user()["email"], utc_now()),
        )
    flash("Note ajoutée à l’historique.", "success")
    return redirect(url_for("dashboard", view="overview"))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_count(value: int) -> str:
    return f"{value:,}".replace(",", " ")


def format_percentage(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",")


def select_comparable_metric_observations(posts: list[sqlite3.Row]) -> list[sqlite3.Row]:
    selected: dict[int, tuple[float, sqlite3.Row]] = {}
    minimum_age = COMPARABLE_POST_AGE_HOURS - POST_AGE_TOLERANCE_HOURS
    maximum_age = COMPARABLE_POST_AGE_HOURS + POST_AGE_TOLERANCE_HOURS
    for post in posts:
        age_hours = post["age_hours"]
        if age_hours is None or not minimum_age <= float(age_hours) <= maximum_age:
            continue
        distance = abs(float(age_hours) - COMPARABLE_POST_AGE_HOURS)
        post_id = post["post_id"]
        if post_id not in selected or distance < selected[post_id][0]:
            selected[post_id] = (distance, post)
    return [record[1] for record in selected.values()]


def load_niche_view_posts(
    connection: sqlite3.Connection,
    niche_scope_va_id: int | None = None,
) -> list[sqlite3.Row]:
    minimum_age = COMPARABLE_POST_AGE_HOURS - POST_AGE_TOLERANCE_HOURS
    maximum_age = COMPARABLE_POST_AGE_HOURS + POST_AGE_TOLERANCE_HOURS
    observations = connection.execute(
        """
        SELECT n.id AS niche_id, n.name AS niche_name, p.id AS post_id,
            p.published_at, p.media_type, s.view_count, s.followers_count,
            (julianday(s.observed_at) - julianday(p.published_at)) * 24 AS age_hours,
            1 AS age_comparable
        FROM post_metric_snapshots s
        JOIN recent_posts p ON p.id=s.recent_post_id
        JOIN niche_profiles profile ON profile.id=p.owner_id
        JOIN niches n ON n.id=profile.niche_id
        WHERE p.owner_type='niche'
            AND datetime(p.published_at) >= datetime('now', ?)
            AND datetime(p.published_at) <= datetime('now')
            AND (
                (lower(p.media_type) IN ('clips', 'clip', 'reel') AND s.view_count IS NOT NULL)
                OR (
                    lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                    AND s.view_count > 0
                )
            )
            AND (julianday(s.observed_at) - julianday(p.published_at)) * 24 BETWEEN ? AND ?
            AND (
                CAST(? AS BIGINT) IS NULL OR EXISTS (
                    SELECT 1 FROM follow_states state
                    WHERE state.niche_profile_id=profile.id
                        AND state.va_account_id=? AND state.state='following'
                )
            )
        ORDER BY p.id, s.observed_at
        """,
        (
            f"-{NICHE_ANALYSIS_LOOKBACK_DAYS} days",
            minimum_age,
            maximum_age,
            niche_scope_va_id,
            niche_scope_va_id,
        ),
    ).fetchall()
    comparable_observations = select_comparable_metric_observations(observations)
    if comparable_observations:
        return comparable_observations

    return connection.execute(
        """
        SELECT n.id AS niche_id, n.name AS niche_name, p.id AS post_id,
            p.published_at, p.media_type, p.view_count,
            (SELECT s.followers_count FROM profile_snapshots s
             WHERE s.niche_profile_id=profile.id
             ORDER BY datetime(s.synced_at) DESC, s.id DESC LIMIT 1) AS followers_count,
            NULL AS age_hours, 0 AS age_comparable
        FROM recent_posts p
        JOIN niche_profiles profile ON profile.id=p.owner_id
        JOIN niches n ON n.id=profile.niche_id
        WHERE p.owner_type='niche'
            AND datetime(p.published_at) >= datetime('now', ?)
            AND datetime(p.published_at) <= datetime('now')
            AND (
                (lower(p.media_type) IN ('clips', 'clip', 'reel') AND p.view_count IS NOT NULL)
                OR (
                    lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                    AND p.view_count > 0
                )
            )
            AND (
                CAST(? AS BIGINT) IS NULL OR EXISTS (
                    SELECT 1 FROM follow_states state
                    WHERE state.niche_profile_id=profile.id
                        AND state.va_account_id=? AND state.state='following'
                )
            )
        ORDER BY p.published_at DESC, p.id DESC
        """,
        (
            f"-{NICHE_ANALYSIS_LOOKBACK_DAYS} days",
            niche_scope_va_id,
            niche_scope_va_id,
        ),
    ).fetchall()


def load_va_reel_posts(
    connection: sqlite3.Connection,
    va_account_id: int | None = None,
) -> list[sqlite3.Row]:
    minimum_age = COMPARABLE_POST_AGE_HOURS - POST_AGE_TOLERANCE_HOURS
    maximum_age = COMPARABLE_POST_AGE_HOURS + POST_AGE_TOLERANCE_HOURS
    observations = connection.execute(
        """
        SELECT a.id AS va_account_id, a.va_name, p.id AS post_id, p.published_at,
            s.view_count, s.followers_count,
            (julianday(s.observed_at) - julianday(p.published_at)) * 24 AS age_hours,
            1 AS age_comparable
        FROM post_metric_snapshots s
        JOIN recent_posts p ON p.id=s.recent_post_id
        JOIN va_accounts a ON a.id=p.owner_id
        WHERE p.owner_type='va'
            AND lower(p.media_type) IN ('clips', 'clip', 'reel')
            AND s.view_count IS NOT NULL
            AND datetime(p.published_at) >= datetime('now', ?)
            AND datetime(p.published_at) <= datetime('now')
            AND (julianday(s.observed_at) - julianday(p.published_at)) * 24 BETWEEN ? AND ?
            AND (CAST(? AS BIGINT) IS NULL OR a.id=?)
        ORDER BY a.id, p.id, s.observed_at
        """,
        (
            f"-{NICHE_ANALYSIS_LOOKBACK_DAYS} days",
            minimum_age,
            maximum_age,
            va_account_id,
            va_account_id,
        ),
    ).fetchall()
    comparable_observations = select_comparable_metric_observations(observations)
    if comparable_observations:
        return comparable_observations

    return connection.execute(
        """
        SELECT a.id AS va_account_id, a.va_name, p.id AS post_id, p.published_at,
            p.view_count,
            (SELECT s.followers_count FROM account_snapshots s
             WHERE s.va_account_id=a.id
             ORDER BY datetime(s.synced_at) DESC, s.id DESC LIMIT 1) AS followers_count,
            NULL AS age_hours, 0 AS age_comparable
        FROM recent_posts p
        JOIN va_accounts a ON a.id=p.owner_id
        WHERE p.owner_type='va'
            AND lower(p.media_type) IN ('clips', 'clip', 'reel')
            AND p.view_count IS NOT NULL
            AND datetime(p.published_at) >= datetime('now', ?)
            AND datetime(p.published_at) <= datetime('now')
            AND (CAST(? AS BIGINT) IS NULL OR a.id=?)
        ORDER BY a.id, p.published_at DESC, p.id DESC
        """,
        (
            f"-{NICHE_ANALYSIS_LOOKBACK_DAYS} days",
            va_account_id,
            va_account_id,
        ),
    ).fetchall()


def build_posting_time_insights(
    niches: list[sqlite3.Row],
    posts: list[sqlite3.Row],
) -> list[dict]:
    views_by_slot: dict[int, dict[tuple[int, int], list[tuple[int, int | None, bool]]]] = {
        niche["id"]: {} for niche in niches
    }
    for post in posts:
        published_at = datetime.fromisoformat(post["published_at"])
        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        local_time = published_at.astimezone(FRENCH_TIMEZONE)
        slot_start = (local_time.hour // POSTING_SLOT_HOURS) * POSTING_SLOT_HOURS
        slot_key = (local_time.weekday(), slot_start)
        row_keys = post.keys()
        followers_count = post["followers_count"] if "followers_count" in row_keys else None
        age_comparable = post["age_comparable"] if "age_comparable" in row_keys else True
        views_by_slot[post["niche_id"]].setdefault(slot_key, []).append(
            (int(post["view_count"]), followers_count, bool(age_comparable))
        )

    insights = []
    for niche in niches:
        slot_groups = []
        for (weekday, slot_start), samples in views_by_slot[niche["id"]].items():
            views = [sample[0] for sample in samples]
            normalized_views = [
                (view_count / int(followers_count)) * 100
                for view_count, followers_count, _ in samples
                if followers_count is not None and followers_count > 0
            ]
            comparable_count = sum(age_comparable for _, _, age_comparable in samples)
            median_views_per_follower_percent = (
                round(median(normalized_views), 1) if normalized_views else None
            )
            slot_groups.append(
                {
                    "weekday": weekday,
                    "slot_start": slot_start,
                    "weekday_name": FRENCH_WEEKDAYS[weekday].capitalize(),
                    "time_window": f"{slot_start:02d}:00–{slot_start + POSTING_SLOT_HOURS:02d}:00",
                    "average_views": round(sum(views) / len(views)),
                    "median_views_per_follower_percent": median_views_per_follower_percent,
                    "median_views_per_follower_label": (
                        f"{format_percentage(median_views_per_follower_percent)} %"
                        if median_views_per_follower_percent is not None
                        else None
                    ),
                    "sample_count": len(samples),
                    "age_comparable_sample_count": comparable_count,
                    "reliable": comparable_count >= MIN_POSTS_PER_RECOMMENDED_SLOT,
                }
            )
        slot_groups.sort(
            key=lambda slot: (
                slot["median_views_per_follower_percent"] is not None,
                slot["median_views_per_follower_percent"]
                if slot["median_views_per_follower_percent"] is not None
                else slot["average_views"],
                slot["average_views"],
                slot["sample_count"],
                -slot["weekday"],
                -slot["slot_start"],
            ),
            reverse=True,
        )
        reliable_slots = [slot for slot in slot_groups if slot["reliable"]]
        selected_slots = (reliable_slots or slot_groups)[:MAX_RECOMMENDED_POSTING_SLOTS]
        coaching_hint = None
        if selected_slots:
            best_slot = selected_slots[0]
            if best_slot["reliable"]:
                coaching_hint = (
                    f"Teste {best_slot['weekday_name']} {best_slot['time_window']} "
                    f"sur un contenu comparable; {best_slot['sample_count']} mesures autour de 48 h."
                )
            else:
                coaching_hint = (
                    f"Piste à tester : {best_slot['weekday_name']} {best_slot['time_window']}; "
                    "les mesures comparables à 48 h sont encore en constitution."
                )
        insights.append(
            {
                "niche_name": niche["name"],
                "post_count": sum(slot["sample_count"] for slot in slot_groups),
                "age_comparable_post_count": sum(
                    slot["age_comparable_sample_count"] for slot in slot_groups
                ),
                "coaching_hint": coaching_hint,
                "slots": selected_slots,
            }
        )
    return insights


def build_carousel_engagement_insights(
    niches: list[sqlite3.Row],
    posts: list[sqlite3.Row],
) -> list[dict]:
    interactions_by_slot: dict[int, dict[tuple[int, int], list[tuple[int, int]]]] = {
        niche["id"]: {} for niche in niches
    }
    for post in posts:
        local_time = as_utc_datetime(post["published_at"]).astimezone(FRENCH_TIMEZONE)
        slot_start = (local_time.hour // POSTING_SLOT_HOURS) * POSTING_SLOT_HOURS
        slot_key = (local_time.weekday(), slot_start)
        interactions_by_slot[post["niche_id"]].setdefault(slot_key, []).append(
            (int(post["like_count"] or 0), int(post["comments_count"] or 0))
        )

    insights = []
    for niche in niches:
        slot_groups = []
        for (weekday, slot_start), counts in interactions_by_slot[niche["id"]].items():
            like_total = sum(likes for likes, _ in counts)
            comment_total = sum(comments for _, comments in counts)
            sample_count = len(counts)
            slot_groups.append(
                {
                    "weekday": weekday,
                    "slot_start": slot_start,
                    "weekday_name": FRENCH_WEEKDAYS[weekday].capitalize(),
                    "time_window": f"{slot_start:02d}:00–{slot_start + POSTING_SLOT_HOURS:02d}:00",
                    "average_likes": round(like_total / sample_count),
                    "average_comments": round(comment_total / sample_count),
                    "average_interactions": round((like_total + comment_total) / sample_count),
                    "sample_count": sample_count,
                    "reliable": sample_count >= MIN_POSTS_PER_RECOMMENDED_SLOT,
                }
            )
        slot_groups.sort(
            key=lambda slot: (
                slot["average_interactions"],
                slot["sample_count"],
                -slot["weekday"],
                -slot["slot_start"],
            ),
            reverse=True,
        )
        reliable_slots = [slot for slot in slot_groups if slot["reliable"]]
        selected_slots = (reliable_slots or slot_groups)[:MAX_RECOMMENDED_POSTING_SLOTS]
        insights.append(
            {
                "niche_name": niche["name"],
                "carousel_count": sum(slot["sample_count"] for slot in slot_groups),
                "slots": selected_slots,
            }
        )
    return insights


def build_va_performance_summaries(posts: list[sqlite3.Row]) -> dict[int, dict]:
    posts_by_va: dict[int, list[sqlite3.Row]] = {}
    for post in posts:
        posts_by_va.setdefault(post["va_account_id"], []).append(post)

    summaries = {}
    for va_id, va_posts in posts_by_va.items():
        views = [int(post["view_count"]) for post in va_posts if post["view_count"] is not None]
        normalized_views = [
            (int(post["view_count"]) / int(post["followers_count"])) * 100
            for post in va_posts
            if post["view_count"] is not None
            and post["followers_count"] is not None
            and int(post["followers_count"]) > 0
        ]
        age_comparable_count = sum(bool(post["age_comparable"]) for post in va_posts)
        summaries[va_id] = {
            "reel_count": len(views),
            "age_comparable_reel_count": age_comparable_count,
            "median_views": round(median(views)) if views else None,
            "median_views_per_follower_percent": (
                round(median(normalized_views), 1) if normalized_views else None
            ),
        }
    return summaries


def select_best_niche_slot(niche_insights: list[dict]) -> tuple[str, dict] | None:
    candidates = [
        (insight["niche_name"], slot)
        for insight in niche_insights
        for slot in insight["slots"]
    ]
    if not candidates:
        return None

    return max(
        candidates,
        key=lambda item: (
            item[1]["reliable"],
            item[1]["median_views_per_follower_percent"] is not None,
            item[1]["median_views_per_follower_percent"]
            if item[1]["median_views_per_follower_percent"] is not None
            else item[1]["average_views"],
            item[1]["average_views"],
        ),
    )


def format_slot_time_window(time_window: str) -> str:
    return time_window.replace(":00", "h")


def format_french_long_datetime(value: datetime) -> str:
    return (
        f"{value.day:02d} {FRENCH_MONTHS[value.month - 1].capitalize()} "
        f"{value.year} à {value:%H:%M}"
    )


def next_slot_test_label(slot: dict, now: datetime | None = None) -> str:
    current_time = as_utc_datetime(now or datetime.now(timezone.utc)).astimezone(FRENCH_TIMEZONE)
    days_until = (slot["weekday"] - current_time.weekday()) % 7
    if days_until == 0 and current_time.hour >= slot["slot_start"]:
        days_until = 7
    test_date = current_time.date() + timedelta(days=days_until)
    weekday_name = FRENCH_WEEKDAYS[slot["weekday"]].capitalize()
    return f"{weekday_name} {test_date.strftime('%d/%m')} · {format_slot_time_window(slot['time_window'])}"


def build_data_coaching_recommendation(
    niche_insights: list[dict],
    va_performance: dict | None = None,
) -> str:
    selected = select_best_niche_slot(niche_insights)
    if selected is None:
        return (
            "Pas encore assez de données pour choisir un horaire fiable. "
            "Teste un créneau régulier et compare les vues après 5 h et 48 h."
        )

    niche_name, best_slot = selected
    if best_slot["reliable"]:
        recommendation = (
            f"Les données de {niche_name} indiquent une piste solide, à vérifier sur ton propre compte. "
            "Compare les résultats après le même délai."
        )
    else:
        recommendation = (
            f"Le créneau proposé pour {niche_name} reste une piste. "
            "Teste-le une fois, puis compare les vues après 5 h et 48 h."
        )
    if va_performance and va_performance["age_comparable_reel_count"]:
        recommendation += " Ne change qu’un élément à la fois pour comprendre ce qui attire ton audience."
    return recommendation


def build_niche_slot_summary(
    view_insights: list[dict],
) -> list[str]:
    lines = []
    insights_with_slots = [insight for insight in view_insights if insight["slots"]]
    if insights_with_slots:
        needs_confirmation = False
        for insight in insights_with_slots:
            lines.append(f"📍 {insight['niche_name']}")
            for index, slot in enumerate(insight["slots"], start=1):
                lines.append(
                    f"- {slot['weekday_name'].capitalize()} {'⭐' * (4 - index)} : "
                    f"{format_slot_time_window(slot['time_window'])}"
                )
            if any(not slot["reliable"] for slot in insight["slots"]):
                needs_confirmation = True
    else:
        lines.append("Pas encore assez de publications observées pour proposer des horaires.")
        return lines

    best_candidate = select_best_niche_slot(view_insights)
    if best_candidate is not None:
        _, best_slot = best_candidate
        confirmation = (
            "♻️ Pistes à confirmer : trois mesures comparables sont nécessaires par créneau. "
            if needs_confirmation
            else ""
        )
        lines.append(f"{confirmation}Premier test conseillé : {next_slot_test_label(best_slot)}.")
        lines.append(
            "Ces horaires sont calculés à partir des publications observées dans les profils de la même niche."
        )
    return lines


def post_age_hours(published_at: datetime | str | None, observed_at: datetime | str | None) -> float | None:
    if not published_at or not observed_at:
        return None
    age_hours = (as_utc_datetime(observed_at) - as_utc_datetime(published_at)).total_seconds() / 3600
    return age_hours if age_hours >= 0 else None


def format_post_age(age_hours: float | None) -> str:
    if age_hours is None:
        return "âge de mesure inconnu"
    total_minutes = int(age_hours * 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes:02d} min"
    if hours:
        return f"{hours} h"
    return f"{minutes} min"


def telegram_reel_status(
    latest_views: int | None,
    previous_views: int | None,
    latest_age_hours: float | None,
    previous_age_hours: float | None = None,
) -> str:
    if latest_views is None:
        return "⚪ Vues indisponibles"
    if latest_age_hours is None:
        return "⚪ Âge de la mesure indisponible"
    if latest_age_hours < LOW_REEL_VIEW_AGE_HOURS:
        return f"🕒 En observation (avant {LOW_REEL_VIEW_AGE_HOURS} h)"
    if latest_views < LOW_REEL_VIEW_THRESHOLD:
        if (
            previous_views is not None
            and previous_views < LOW_REEL_VIEW_THRESHOLD
            and previous_age_hours is not None
            and previous_age_hours >= LOW_REEL_VIEW_AGE_HOURS
        ):
            return "🔴 Faible portée sur les 2 derniers Reels · vérifie le statut du compte"
        return (
            f"🔴 Faible portée après {LOW_REEL_VIEW_AGE_HOURS} h · à vérifier, "
            "ce n’est pas une preuve de shadowban"
        )
    if latest_views <= 1000:
        return "🟢 Correct (100–1 000 vues)"
    return "🔵 Forte audience (>1 000 vues)"


def saved_gemini_api_key() -> str | None:
    with database() as connection:
        setting = connection.execute(
            "SELECT encrypted_api_key FROM gemini_settings WHERE id=1"
        ).fetchone()
    if setting is None:
        return None
    try:
        return session_cipher().decrypt(setting["encrypted_api_key"]).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError) as error:
        raise RuntimeError(
            "Impossible de déchiffrer la clé Gemini. Vérifie SESSION_ENCRYPTION_KEY ou reconfigure Gemini."
        ) from error


def gemini_api_key() -> str:
    saved_key = saved_gemini_api_key()
    if saved_key:
        return saved_key
    env_key = os.getenv("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    raise RuntimeError("Gemini n’est pas configurée. Ajoute la clé API dans Gestion & paramètres.")


def save_gemini_api_key(api_key: str) -> None:
    key = api_key.strip()
    with database() as connection:
        current = connection.execute(
            "SELECT encrypted_api_key FROM gemini_settings WHERE id=1"
        ).fetchone()
    if key:
        if len(key) > 512 or any(character.isspace() for character in key):
            raise ValueError("La clé API Gemini est invalide.")
        encrypted_key = session_cipher().encrypt(key.encode("utf-8"))
    elif current is not None:
        encrypted_key = current["encrypted_api_key"]
    else:
        env_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not env_key:
            raise ValueError("Saisis une clé API Gemini pour enregistrer la configuration.")
        encrypted_key = session_cipher().encrypt(env_key.encode("utf-8"))

    with database() as connection:
        connection.execute(
            """
            INSERT INTO gemini_settings (id, encrypted_api_key, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                encrypted_api_key=excluded.encrypted_api_key,
                updated_at=excluded.updated_at
            """,
            (encrypted_key, utc_now()),
        )


def delete_gemini_settings() -> None:
    with database() as connection:
        connection.execute("DELETE FROM gemini_settings WHERE id=1")


def gemini_settings_state() -> dict:
    with database() as connection:
        saved = connection.execute("SELECT id FROM gemini_settings WHERE id=1").fetchone()
    if saved is not None:
        return {"configured": True, "source": "interface"}
    configured_from_env = bool(os.getenv("GEMINI_API_KEY", "").strip())
    return {
        "configured": configured_from_env,
        "source": "environment" if configured_from_env else "none",
    }


def daily_sync_settings_state() -> dict:
    with database() as connection:
        settings = connection.execute(
            """
            SELECT enabled, sync_time, last_run_at, last_run_status, last_run_message
            FROM daily_sync_settings WHERE id=1
            """
        ).fetchone()
    if settings is None:
        return {
            "enabled": False,
            "sync_time": "08:00",
            "last_run_display": None,
            "last_run_status": "never",
            "last_run_message": "",
        }
    last_run_display = None
    if settings["last_run_at"]:
        last_run = datetime.fromisoformat(settings["last_run_at"]).astimezone(FRENCH_TIMEZONE)
        last_run_display = format_french_long_datetime(last_run)
    return {
        "enabled": bool(settings["enabled"]),
        "sync_time": settings["sync_time"],
        "last_run_display": last_run_display,
        "last_run_status": settings["last_run_status"],
        "last_run_message": settings["last_run_message"],
    }


def save_daily_sync_settings(enabled: bool, sync_time: str) -> None:
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", sync_time):
        raise ValueError("Choisis une heure valide au format HH:MM.")
    with database() as connection:
        connection.execute(
            """
            INSERT INTO daily_sync_settings (id, enabled, sync_time, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                enabled=excluded.enabled,
                sync_time=excluded.sync_time,
                updated_at=excluded.updated_at
            """,
            (int(enabled), sync_time, utc_now()),
        )


def generate_gemini_niche_recommendation(
    view_insights: list[dict],
    carousel_insights: list[dict] | None = None,
    va_performance: dict | None = None,
) -> str:
    api_key = gemini_api_key()
    view_data = [
        {
            "niche": insight["niche_name"],
            "posts_with_views_observed": insight["post_count"],
            "top_slots": [
                {
                    "day": slot["weekday_name"],
                    "time_paris": slot["time_window"],
                    "average_views": slot["average_views"],
                    "sample_count": slot["sample_count"],
                }
                for slot in insight["slots"]
            ],
        }
        for insight in view_insights
        if insight["slots"]
    ]
    carousel_data = [
        {
            "niche": insight["niche_name"],
            "carousels_observed": insight["carousel_count"],
            "top_slots_by_engagement": [
                {
                    "day": slot["weekday_name"],
                    "time_paris": slot["time_window"],
                    "average_likes": slot["average_likes"],
                    "average_comments": slot["average_comments"],
                    "average_interactions": slot["average_interactions"],
                    "sample_count": slot["sample_count"],
                }
                for slot in insight["slots"]
            ],
        }
        for insight in carousel_insights or []
        if insight["slots"]
    ]
    report_data = {
        "publication_views": view_data,
        "carousel_engagement_not_views": carousel_data,
        "va_recent_reel_performance": va_performance,
    }
    if not view_data and not carousel_data:
        raise RuntimeError("Aucun créneau avec vues ou interactions de carrousel n’est disponible pour Gemini.")

    prompt = (
        "Tu es un coach bienveillant qui guide une VA débutante. Analyse uniquement les statistiques "
        "agrégées ci-dessous; les heures sont en Europe/Paris. Les vues des publications et les likes/"
        "commentaires des carrousels sont des mesures distinctes. Les créneaux sont déjà affichés : "
        "ne répète ni leurs horaires ni les statistiques. Donne un conseil simple, concret et adapté, "
        "les likes/commentaires ne sont jamais des vues. En français courant et en une ou deux "
        "phrases courtes, explique quoi tester ou observer et "
        "comment comparer le résultat après un délai similaire. Si les données sont limitées, dis-le "
        "sans jargon. N’invente aucune donnée, ne promets pas de résultat et n’utilise aucun champ technique.\n\n"
        f"Statistiques agrégées JSON : {json.dumps(report_data, ensure_ascii=False)}"
    )
    try:
        response = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent",
            headers={"x-goog-api-key": api_key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 256},
            },
            timeout=20,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        raise RuntimeError("Impossible de joindre Gemini. Vérifie la connexion et la clé API.") from error
    try:
        result = response.json()
    except ValueError as error:
        raise RuntimeError("Gemini a renvoyé une réponse invalide.") from error
    if not isinstance(result, dict):
        raise RuntimeError("Gemini a renvoyé une réponse invalide.")
    try:
        candidate = result["candidates"][0]
        parts = candidate["content"]["parts"]
    except (IndexError, KeyError, TypeError) as error:
        raise RuntimeError("Gemini n’a fourni aucune conclusion exploitable.") from error
    if candidate.get("finishReason") == "MAX_TOKENS":
        raise RuntimeError("Gemini a renvoyé une conclusion incomplète; consulte les créneaux ci-dessus.")
    if not isinstance(parts, list):
        raise RuntimeError("Gemini n’a fourni aucune conclusion exploitable.")
    recommendation = "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ).strip()
    if not recommendation:
        raise RuntimeError("Gemini n’a fourni aucune conclusion exploitable.")
    recommendation = re.sub(r"(?m)^\s*(?:[-*•]|\d+[.)])\s*", "• ", recommendation)
    if (
        len(recommendation) > 400
        or len(recommendation.splitlines()) > 2
        or not recommendation.endswith((".", "!", "?"))
        or re.search(r"\b(?:slot|views|sample|avg_views|average_views|top_slots)\b", recommendation, re.I)
    ):
        raise RuntimeError("Gemini a renvoyé un format incomplet ou technique; consulte les créneaux ci-dessus.")
    return recommendation


def build_fallback_daily_tasks(account_metrics: dict, niche_insights: list[dict]) -> list[dict[str, str]]:
    latest_views = account_metrics.get("latest_reel_views")
    latest_age = account_metrics.get("latest_reel_age_hours")
    if latest_views is None:
        first_task = {
            "title": "Prépare ton prochain Reel",
            "instruction": "Choisis un sujet précis de ta niche et écris une accroche claire pour les premières secondes.",
        }
    elif latest_age is not None and latest_age < LOW_REEL_VIEW_AGE_HOURS:
        first_task = {
            "title": f"Laisse le Reel atteindre {LOW_REEL_VIEW_AGE_HOURS} heures",
            "instruction": (
                f"Il a {format_count(latest_views)} vues à {format_post_age(latest_age)}. "
                f"Note le compteur après {LOW_REEL_VIEW_AGE_HOURS} h avant de juger sa portée."
            ),
        }
    elif latest_age is None:
        first_task = {
            "title": "Vérifie l’heure du dernier relevé",
            "instruction": (
                "L’âge du compteur est inconnu. Compare les vues à partir d’une mesure faite au moins "
                f"{LOW_REEL_VIEW_AGE_HOURS} h après la publication."
            ),
        }
    elif latest_views < LOW_REEL_VIEW_THRESHOLD:
        first_task = {
            "title": "Vérifie la portée du dernier Reel",
            "instruction": (
                f"Il a moins de {LOW_REEL_VIEW_THRESHOLD} vues après {LOW_REEL_VIEW_AGE_HOURS} h. "
                "Vérifie qu’il est public et consulte le Statut du compte; ne conclus pas à un shadowban."
            ),
        }
    else:
        first_task = {
            "title": "Note la performance du dernier Reel",
            "instruction": (
                f"Il a {format_count(latest_views)} vues après {format_post_age(latest_age)}. "
                "Compare son résultat à celui de tes Reels précédents."
            ),
        }

    selected_slot = select_best_niche_slot(niche_insights)
    if selected_slot:
        niche_name, best_slot = selected_slot
        slot_task = {
            "title": "Prépare un Reel pour le créneau conseillé",
            "instruction": (
                f"Prépare un Reel pour le prochain test de la niche {niche_name}. "
                "Compare ensuite ses vues à celles de tes autres Reels au même âge."
            ),
        }
    else:
        slot_task = {
            "title": "Prépare un prochain test",
            "instruction": (
                "Choisis une heure que tu peux répéter pour ton prochain Reel, puis note-la."
            ),
        }

    return [
        first_task,
        {
            "title": "Prépare un contenu facile à comprendre",
            "instruction": (
                "Présente une seule idée, ajoute un exemple utile et termine par une question simple à ton audience."
            ),
        },
        {
            "title": "Observe un exemple de ta niche",
            "instruction": (
                "Choisis une publication performante parmi les comptes suivis; note son sujet et son accroche, "
                "puis adapte l’idée sans copier."
            ),
        },
        slot_task,
        {
            "title": "Tiens un suivi simple",
            "instruction": (
                f"Note les vues du Reel après {LOW_REEL_VIEW_AGE_HOURS} h et 48 h. "
                "Pour un carrousel, note les vues publiques si disponibles; sinon, suis ses likes et commentaires."
            ),
        },
    ]


def generate_gemini_daily_tasks(account_metrics: dict, niche_insights: list[dict]) -> list[dict[str, str]]:
    api_key = gemini_api_key()
    niche_slots = [
        {
            "niche": insight["niche_name"],
            "slots": [
                {
                    "day": slot["weekday_name"],
                    "time_paris": slot["time_window"],
                    "sample_count": slot["sample_count"],
                    "reliable": slot["reliable"],
                    "average_views": slot["average_views"],
                }
                for slot in insight["slots"]
            ],
        }
        for insight in niche_insights
        if insight["slots"]
    ]
    task_context = {
        "followers_count": account_metrics.get("followers_count"),
        "latest_reel": {
            "views": account_metrics.get("latest_reel_views"),
            "age_hours": account_metrics.get("latest_reel_age_hours"),
        },
        "latest_carousel": {
            "public_views": account_metrics.get("latest_carousel_views"),
            "age_hours": account_metrics.get("latest_carousel_age_hours"),
        },
        "niche_slots": niche_slots,
    }
    prompt = (
        "Crée un plan quotidien de exactement cinq tâches, en français facile pour une personne débutante "
        "qui veut améliorer progressivement la visibilité de son compte Instagram. Appuie-toi uniquement sur "
        "les données ci-dessous. Présente les tâches dans cet ordre : surveiller le dernier Reel, préparer un "
        "contenu simple, observer un exemple de la niche, préparer un test au créneau conseillé, puis comparer "
        "les vues après 5 h et 48 h. Chaque tâche doit avoir un titre court et une instruction concrète, "
        "réalisable aujourd’hui. Explique les mots techniques simplement. N’affirme "
        "jamais qu’un compte est shadowban à partir des vues seules. N’invente pas d’informations et ne promets "
        "pas de croissance. Ne propose aucune action automatique (publication, like, abonnement, commentaire, "
        "message), ni d’achat d’abonnés. Réponds uniquement en JSON sous la forme "
        '{"tasks":[{"title":"...","instruction":"..."}]} avec exactement cinq tâches. '
        f"Données du compte et des niches : {json.dumps(task_context, ensure_ascii=False)}"
    )
    try:
        response = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent",
            headers={"x-goog-api-key": api_key},
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.3,
                    "maxOutputTokens": 1200,
                    "responseMimeType": "application/json",
                },
            },
            timeout=25,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        raise RuntimeError("Impossible de joindre Gemini pour préparer les tâches du jour.") from error
    try:
        result = response.json()
        text = result["candidates"][0]["content"]["parts"][0]["text"]
        payload = json.loads(text)
    except (ValueError, IndexError, KeyError, TypeError) as error:
        raise RuntimeError("Gemini a renvoyé un plan de tâches invalide.") from error
    tasks = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(tasks, list) or len(tasks) != DAILY_COACHING_TASK_COUNT:
        raise RuntimeError("Gemini n’a pas fourni exactement cinq tâches.")

    validated_tasks = []
    for task in tasks:
        if not isinstance(task, dict):
            raise RuntimeError("Gemini a renvoyé une tâche au format invalide.")
        title = " ".join(str(task.get("title", "")).split())
        instruction = " ".join(str(task.get("instruction", "")).split())
        if (
            not title
            or len(title) > 80
            or not instruction
            or len(instruction) > 240
            or re.search(r"https?://|\b(?:automatiser|automatisation|shadowban confirmé)\b", instruction, re.I)
        ):
            raise RuntimeError("Gemini a renvoyé une tâche incomplète ou inadaptée.")
        validated_tasks.append({"title": title, "instruction": instruction})
    return validated_tasks


def ensure_daily_coaching_tasks(
    va_account_id: int,
    account_metrics: dict,
    niche_insights: list[dict],
    task_date: str | None = None,
) -> list[dict]:
    date_key = task_date or datetime.now(FRENCH_TIMEZONE).date().isoformat()
    with database() as connection:
        existing = connection.execute(
            """
            SELECT id, va_account_id, task_date, task_order, title, instruction, source, completed
            FROM daily_coaching_tasks
            WHERE va_account_id=? AND task_date=?
            ORDER BY task_order
            """,
            (va_account_id, date_key),
        ).fetchall()
    if len(existing) == DAILY_COACHING_TASK_COUNT:
        return [dict(task) for task in existing]

    source = "rules"
    if not app.testing and gemini_settings_state()["configured"]:
        try:
            tasks = generate_gemini_daily_tasks(account_metrics, niche_insights)
        except RuntimeError as error:
            print(f"Gemini daily coaching unavailable for VA {va_account_id}: {error}")
            tasks = build_fallback_daily_tasks(account_metrics, niche_insights)
        else:
            source = "gemini"
    else:
        tasks = build_fallback_daily_tasks(account_metrics, niche_insights)

    created_at = utc_now()
    with database() as connection:
        connection.executemany(
            """
            INSERT INTO daily_coaching_tasks
                (va_account_id, task_date, task_order, title, instruction, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            [
                (va_account_id, date_key, index, task["title"], task["instruction"], source, created_at)
                for index, task in enumerate(tasks, start=1)
            ],
        )
        saved = connection.execute(
            """
            SELECT id, va_account_id, task_date, task_order, title, instruction, source, completed
            FROM daily_coaching_tasks
            WHERE va_account_id=? AND task_date=?
            ORDER BY task_order
            """,
            (va_account_id, date_key),
        ).fetchall()
    return [dict(task) for task in saved]


def ensure_daily_coaching_for_all_vas() -> None:
    with database() as connection:
        accounts = connection.execute(
            """
            SELECT a.id,
                (SELECT s.followers_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY datetime(s.synced_at) DESC, s.id DESC LIMIT 1)
                    AS followers_count,
                (SELECT p.view_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_views,
                (SELECT p.published_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_published_at,
                (SELECT p.synced_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_observed_at,
                (SELECT p.view_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_views,
                (SELECT p.published_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_published_at,
                (SELECT p.synced_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_observed_at
            FROM va_accounts a
            ORDER BY a.id
            """
        ).fetchall()
        contexts = []
        for account in accounts:
            followed_niches = connection.execute(
                """
                SELECT DISTINCT n.id, n.name
                FROM niches n
                JOIN niche_profiles profile ON profile.niche_id=n.id
                JOIN follow_states state ON state.niche_profile_id=profile.id
                    AND state.va_account_id=? AND state.state='following'
                ORDER BY n.name
                """,
                (account["id"],),
            ).fetchall()
            niche_scope_va_id = account["id"] if followed_niches else None
            niches = followed_niches or connection.execute(
                "SELECT id, name FROM niches ORDER BY name"
            ).fetchall()
            niche_posts = load_niche_view_posts(connection, niche_scope_va_id)
            niche_insights = build_posting_time_insights(niches, niche_posts)
            metrics = {
                "followers_count": account["followers_count"],
                "latest_reel_views": account["latest_reel_views"],
                "latest_reel_age_hours": post_age_hours(
                    account["latest_reel_published_at"],
                    account["latest_reel_observed_at"],
                ),
                "latest_carousel_views": account["latest_carousel_views"],
                "latest_carousel_age_hours": post_age_hours(
                    account["latest_carousel_published_at"],
                    account["latest_carousel_observed_at"],
                ),
            }
            contexts.append((account["id"], metrics, niche_insights))

    for va_id, metrics, niche_insights in contexts:
        ensure_daily_coaching_tasks(va_id, metrics, niche_insights)


def build_activity_chart(
    va_accounts: list[sqlite3.Row],
    snapshots: list[sqlite3.Row],
    metric: str,
    title: str,
    chart_id: str,
    start_day: date,
    end_day: date,
) -> dict:
    values_by_account: dict[int, list[tuple[date, int]]] = {}
    for snapshot in snapshots:
        value = snapshot[metric]
        if value is not None:
            values_by_account.setdefault(snapshot["va_account_id"], []).append(
                (date.fromisoformat(snapshot["snapshot_date"]), int(value))
            )

    all_values = [value for history in values_by_account.values() for _, value in history]
    chart = {
        "id": chart_id,
        "title": title,
        "has_data": bool(all_values),
        "series": [],
        "x_ticks": [],
        "y_ticks": [],
    }
    if not all_values:
        return chart

    minimum = min(all_values)
    maximum = max(all_values)
    padding = max(1, (maximum - minimum) * 0.08)
    lower_bound = max(0, minimum - padding)
    upper_bound = maximum + padding
    if upper_bound == lower_bound:
        upper_bound += 1

    left, right, top, bottom = 60, 740, 24, 226
    plot_width = right - left
    plot_height = bottom - top
    day_span = max((end_day - start_day).days, 1)

    for fraction in (0, 0.5, 1):
        value = upper_bound - fraction * (upper_bound - lower_bound)
        chart["y_ticks"].append(
            {
                "y": round(top + fraction * plot_height, 1),
                "label": format_count(round(value)),
            }
        )

    tick_day = start_day
    while tick_day <= end_day:
        day_offset = (tick_day - start_day).days
        if day_offset % 3 == 0 or tick_day == end_day:
            chart["x_ticks"].append(
                {
                    "x": round(left + day_offset / day_span * plot_width, 1),
                    "label": tick_day.strftime("%d/%m"),
                }
            )
        tick_day += timedelta(days=1)

    for account_index, account in enumerate(va_accounts):
        history = values_by_account.get(account["id"], [])
        if not history:
            continue
        history.sort(key=lambda item: item[0])
        points = []
        markers = []
        for snapshot_day, value in history:
            x = left + (snapshot_day - start_day).days / day_span * plot_width
            y = top + (upper_bound - value) / (upper_bound - lower_bound) * plot_height
            points.append(f"{x:.1f},{y:.1f}")
            markers.append(
                {
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "value": format_count(value),
                    "date": snapshot_day.strftime("%d/%m/%Y"),
                }
            )
        chart["series"].append(
            {
                "name": f"{account['va_name']} (@{account['expected_username']})",
                "color": CHART_COLORS[account_index % len(CHART_COLORS)],
                "points": " ".join(points),
                "markers": markers,
            }
        )
    return chart


def normalize_username(value: str) -> str:
    return value.strip().removeprefix("@").strip().lower()


def is_valid_username(value: str) -> bool:
    return USERNAME_PATTERN.fullmatch(value) is not None


def parse_niche_hashtags(value: str) -> list[str]:
    hashtags = []
    invalid = []
    for raw_hashtag in value.split(","):
        raw_hashtag = raw_hashtag.strip()
        if not raw_hashtag:
            continue
        hashtag = unicodedata.normalize("NFC", raw_hashtag.lstrip("#").strip()).casefold()
        if (
            not hashtag
            or len(hashtag) > 30
            or any(not (character.isalnum() or character == "_") for character in hashtag)
        ):
            invalid.append(raw_hashtag)
        elif hashtag not in hashtags:
            hashtags.append(hashtag)
    if invalid:
        raise ValueError(f"Hashtag(s) invalide(s) : {', '.join(invalid)}.")
    if len(hashtags) > MAX_HASHTAGS_PER_NICHE:
        raise ValueError(f"Indique au maximum {MAX_HASHTAGS_PER_NICHE} hashtags par niche.")
    return hashtags


def as_utc_datetime(value: datetime | str) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def media_view_count(media) -> int | None:
    view_count = getattr(media, "view_count", None)
    if getattr(media, "media_type", None) == 8:
        if view_count is not None and view_count > 0:
            return view_count
        play_count = getattr(media, "play_count", None)
        return play_count if play_count is not None and play_count > 0 else None
    if view_count is not None and view_count > 0:
        return view_count
    play_count = getattr(media, "play_count", None)
    if play_count is not None and play_count > 0:
        return play_count
    return view_count if view_count is not None else play_count


def build_discovery_recommendations(
    niches: list[sqlite3.Row],
    candidates: list[sqlite3.Row],
    now: datetime | None = None,
) -> list[dict]:
    current_time = as_utc_datetime(now or datetime.now(timezone.utc))
    active_after = current_time - timedelta(days=DISCOVERY_ACTIVE_DAYS)
    groups = [{"niche_id": niche["id"], "niche_name": niche["name"], "candidates": []} for niche in niches]
    groups_by_id = {group["niche_id"]: group for group in groups}

    for row in candidates:
        if not row["latest_reel_published_at"]:
            continue
        latest_reel_at = as_utc_datetime(row["latest_reel_published_at"])
        if latest_reel_at < active_after:
            continue

        followers_count = row["followers_count"]
        if followers_count is None or followers_count <= 0:
            continue
        views_count = row["best_recent_reel_views"]
        previous_followers = row["previous_followers_count"]
        growth_percent = None
        if previous_followers and previous_followers > 0:
            growth_percent = (followers_count - previous_followers) / previous_followers * 100
        view_ratio = views_count / followers_count if views_count is not None else None
        has_growth_signal = growth_percent is not None and growth_percent >= DISCOVERY_MIN_FOLLOWER_GROWTH_PERCENT
        has_reach_signal = view_ratio is not None and view_ratio >= DISCOVERY_MIN_REEL_VIEW_RATIO
        if not has_growth_signal and not has_reach_signal:
            continue

        group = groups_by_id.get(row["niche_id"])
        if group is None:
            continue
        group["candidates"].append(
            {
                "username": row["username"],
                "followers_label": format_count(followers_count),
                "growth_percent": growth_percent,
                "growth_label": (
                    f"{growth_percent:+.1f}% en {DISCOVERY_GROWTH_WINDOW_DAYS} jours"
                    if growth_percent is not None
                    else None
                ),
                "views_label": format_count(views_count) if views_count is not None else None,
                "view_ratio": view_ratio,
                "view_ratio_label": f"{view_ratio:.1f}× les abonnés" if view_ratio is not None else None,
                "reel_permalink": row["best_recent_reel_permalink"] or row["latest_reel_permalink"],
                "reel_published_at": latest_reel_at.astimezone(FRENCH_TIMEZONE).strftime("%d/%m/%Y %H:%M"),
                "best_reel_published_at": (
                    as_utc_datetime(row["best_recent_reel_published_at"])
                    .astimezone(FRENCH_TIMEZONE)
                    .strftime("%d/%m/%Y %H:%M")
                    if row["best_recent_reel_published_at"]
                    else None
                ),
                "strong_signal": has_growth_signal and has_reach_signal,
            }
        )

    for group in groups:
        group["candidates"].sort(
            key=lambda candidate: (
                candidate["strong_signal"],
                candidate["growth_percent"] if candidate["growth_percent"] is not None else float("-inf"),
                candidate["view_ratio"] if candidate["view_ratio"] is not None else float("-inf"),
            ),
            reverse=True,
        )
    return groups


def split_telegram_message(message: str) -> list[str]:
    chunks = []
    current = ""
    for line in message.splitlines(keepends=True):
        while line:
            available = TELEGRAM_MESSAGE_LIMIT - len(current)
            current += line[:available]
            line = line[available:]
            if len(current) == TELEGRAM_MESSAGE_LIMIT:
                chunks.append(current)
                current = ""
    if current:
        chunks.append(current)
    return chunks or [""]


def format_telegram_html(message: str) -> str:
    bold_prefixes = (
        "📊 RAPPORT JOURNALIER",
        "🛰️ Vigie Niche",
        "📁 Dossier :",
        "📩 Pour :",
        "👤 SYNTHÈSE DES COMPTES VA",
        "👤 ",
        "🔴 ",
        "🟠 ",
        "🟢 ",
        "🔵 ",
        "📍 ",
        "Activité :",
        "⏰ HORAIRES À TESTER",
    )
    formatted_lines = []
    for line in message.splitlines():
        link_prefix = "🔗 Lien : "
        if line.startswith(link_prefix + "https://www.instagram.com/"):
            instagram_url = line[len(link_prefix):]
            formatted_lines.append(
                f'{escape(link_prefix, quote=False)}'
                f'<a href="{escape(instagram_url, quote=True)}">Ouvrir le compte Instagram ici</a>'
            )
            continue
        safe_line = escape(line, quote=False)
        if line.startswith(bold_prefixes):
            safe_line = f"<b>{safe_line}</b>"
        formatted_lines.append(safe_line)
    return "\n".join(formatted_lines)


def build_telegram_report(
    va_account_id: int | None = None,
    group_name: str | None = None,
    telegram_username: str | None = None,
) -> str:
    generated_at = datetime.now(FRENCH_TIMEZONE).strftime("%d/%m/%Y · %H:%M")
    lines = [
        "━━━━━━━━━━━━━━━━━━━━",
        "📊 RAPPORT JOURNALIER",
        f"🛰️ Vigie Niche · {generated_at} (heure de Paris)",
    ]
    if group_name:
        lines.append(f"📁 Dossier : {group_name}")
    if telegram_username:
        lines.append(f"📩 Pour : VA @{telegram_username.removeprefix('@')}")
    lines.extend(["", "━━━━━━━━━━━━━━━━━━━━", "", "👤 SYNTHÈSE DES COMPTES VA", ""])

    with database() as connection:
        va_accounts = connection.execute(
            """
            SELECT a.id, a.va_name, a.expected_username,
                (SELECT s.followers_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1)
                    AS followers_count,
                (SELECT s.followers_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1 OFFSET 1)
                    AS previous_followers_count,
                (SELECT s.media_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1)
                    AS media_count,
                (SELECT s.synced_at FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1)
                    AS last_synced,
                (SELECT p.view_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_views,
                (SELECT p.published_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_published_at,
                (SELECT p.synced_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_observed_at,
                (SELECT p.permalink FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_reel_permalink,
                (SELECT p.view_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1 OFFSET 1)
                    AS previous_reel_views,
                (SELECT p.published_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1 OFFSET 1)
                    AS previous_reel_published_at,
                (SELECT p.synced_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1 OFFSET 1)
                    AS previous_reel_observed_at,
                (SELECT p.view_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_views,
                (SELECT p.like_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_likes,
                (SELECT p.comments_count FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_comments,
                (SELECT p.published_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_published_at,
                (SELECT p.synced_at FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_observed_at,
                (SELECT p.permalink FROM recent_posts p
                 WHERE p.owner_type='va' AND p.owner_id=a.id
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                 ORDER BY datetime(p.published_at) DESC, p.id DESC LIMIT 1)
                    AS latest_carousel_permalink
            FROM va_accounts a
            WHERE (CAST(? AS BIGINT) IS NULL OR a.id=?)
            ORDER BY lower(a.va_name), a.id
            """,
            (va_account_id, va_account_id),
        ).fetchall()
        niche_scope_va_id = va_account_id
        if va_account_id is None:
            niches = connection.execute("SELECT id, name FROM niches ORDER BY name").fetchall()
        else:
            niches = connection.execute(
                """
                SELECT DISTINCT n.id, n.name
                FROM niches n
                JOIN niche_profiles profile ON profile.niche_id=n.id
                JOIN follow_states state ON state.niche_profile_id=profile.id
                    AND state.va_account_id=? AND state.state='following'
                ORDER BY n.name
                """,
                (va_account_id,),
            ).fetchall()
            if not niches:
                niches = connection.execute(
                    """
                    SELECT DISTINCT n.id, n.name
                    FROM niches n
                    JOIN niche_profiles profile ON profile.niche_id=n.id
                    ORDER BY n.name
                    """
                ).fetchall()
                niche_scope_va_id = None
        niche_view_posts = load_niche_view_posts(connection, niche_scope_va_id)
    niche_insights = build_posting_time_insights(niches, niche_view_posts)
    for account in va_accounts:
        account_metrics = {
            "followers_count": account["followers_count"],
            "latest_reel_views": account["latest_reel_views"],
            "latest_reel_age_hours": post_age_hours(
                account["latest_reel_published_at"],
                account["latest_reel_observed_at"],
            ),
            "latest_carousel_views": account["latest_carousel_views"],
            "latest_carousel_age_hours": post_age_hours(
                account["latest_carousel_published_at"],
                account["latest_carousel_observed_at"],
            ),
        }
        ensure_daily_coaching_tasks(account["id"], account_metrics, niche_insights)

    if not va_accounts:
        lines.append("Aucun compte VA enregistré.")
    for account_index, account in enumerate(va_accounts):
        if account_index:
            lines.extend(["", "────────────────────", ""])
        name = " ".join(account["va_name"].split())
        username = account["expected_username"]
        latest_reel_age = post_age_hours(
            account["latest_reel_published_at"],
            account["latest_reel_observed_at"],
        )
        previous_reel_age = post_age_hours(
            account["previous_reel_published_at"],
            account["previous_reel_observed_at"],
        )
        reel_status = telegram_reel_status(
            account["latest_reel_views"],
            account["previous_reel_views"],
            latest_reel_age,
            previous_reel_age,
        )
        lines.append(f"👤 {name} (@{username})")
        lines.append(f"🔗 Lien : https://www.instagram.com/{username}/")
        if account["followers_count"] is None:
            lines.append("- Followers : aucun relevé disponible")
        else:
            audience = f"- Followers : {format_count(account['followers_count'])} abonnés"
            if account["previous_followers_count"] is not None:
                change = account["followers_count"] - account["previous_followers_count"]
                audience += f" ({change:+,} depuis le relevé précédent)".replace(",", " ")
            lines.append(audience)
        if account["media_count"] is None:
            lines.append("- Publications : aucun relevé disponible")
        else:
            lines.append(f"- Publications : {format_count(account['media_count'])} posts")
        lines.append(f"- Statut : {reel_status}")
        lines.append("Activité :")
        if account["latest_reel_published_at"]:
            published_at = as_utc_datetime(account["latest_reel_published_at"]).astimezone(FRENCH_TIMEZONE)
            reel_views = (
                f"{format_count(account['latest_reel_views'])} vues"
                if account["latest_reel_views"] is not None
                else "vues indisponibles"
            )
            lines.append(
                f"- ⏰ Dernier Reel : {reel_views} · publié le {published_at.strftime('%d/%m à %H:%M')} "
                f"· relevé après {format_post_age(latest_reel_age)}"
            )
        else:
            lines.append("- ⏰ Dernier Reel : aucun Reel trouvé")
        if account["previous_reel_published_at"]:
            previous_published_at = as_utc_datetime(account["previous_reel_published_at"]).astimezone(
                FRENCH_TIMEZONE
            )
            previous_views = (
                f"{format_count(account['previous_reel_views'])} vues"
                if account["previous_reel_views"] is not None
                else "vues indisponibles"
            )
            lines.append(
                f"- ⏰ Reel précédent : {previous_views} · publié le "
                f"{previous_published_at.strftime('%d/%m à %H:%M')}"
            )
        if account["latest_carousel_published_at"]:
            published_at = as_utc_datetime(account["latest_carousel_published_at"]).astimezone(FRENCH_TIMEZONE)
            carousel_views = (
                f"{format_count(account['latest_carousel_views'])} vues publiques"
                if account["latest_carousel_views"] is not None
                else "compteur de vues public indisponible"
            )
            engagement = []
            if account["latest_carousel_likes"] is not None:
                engagement.append(f"{format_count(account['latest_carousel_likes'])} likes")
            if account["latest_carousel_comments"] is not None:
                engagement.append(f"{format_count(account['latest_carousel_comments'])} commentaires")
            engagement_text = (
                f" ({' + '.join(engagement)})"
                if engagement
                else " (likes + commentaires indisponibles)"
            )
            lines.append(
                f"- ⏰ Dernier carrousel : {carousel_views} · publié le "
                f"{published_at.strftime('%d/%m à %H:%M')}{engagement_text}"
            )
        else:
            lines.append("- ⏰ Dernier carrousel : aucun trouvé")

    lines.extend(["", "━━━━━━━━━━━━━━━━━━━━", "", "⏰ HORAIRES À TESTER · HEURE DE PARIS"])
    if niches:
        lines.extend(build_niche_slot_summary(niche_insights))
        lines.extend(
            [
                "",
                "Nb : N’oublie pas de prendre en compte le décalage horaire.",
            ]
        )
    else:
        lines.append("Aucune publication de niche disponible pour calculer des horaires.")
    lines.extend(["", "Bon travail et bonne progression !!!💸", ""])
    for account in va_accounts:
        if account["last_synced"]:
            synced_at = as_utc_datetime(account["last_synced"]).astimezone(FRENCH_TIMEZONE)
            account_label = (
                f" (@{account['expected_username']})"
                if len(va_accounts) > 1
                else ""
            )
            lines.append(
                f"🕒 Synchronisé{account_label} : {format_french_long_datetime(synced_at)}"
            )
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)


def saved_telegram_credentials() -> tuple[str, str] | None:
    with database() as connection:
        settings = connection.execute(
            "SELECT encrypted_bot_token, chat_id FROM telegram_settings WHERE id=1"
        ).fetchone()
    if settings is None:
        return None
    try:
        token = session_cipher().decrypt(settings["encrypted_bot_token"]).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError) as error:
        raise RuntimeError(
            "Impossible de déchiffrer le token Telegram. Vérifie SESSION_ENCRYPTION_KEY ou reconfigure le bot."
        ) from error
    return token, settings["chat_id"]


def telegram_credentials(required: bool = False) -> tuple[str, str] | None:
    saved_credentials = saved_telegram_credentials()
    if saved_credentials is not None:
        return saved_credentials
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        if chat_id:
            raise RuntimeError("TELEGRAM_BOT_TOKEN est requis avec TELEGRAM_CHAT_ID.")
        if required:
            raise RuntimeError("Configure le bot Telegram dans Gestion & paramètres ou dans platform/.env.")
        return None
    return token, chat_id


def telegram_settings_state() -> dict:
    with database() as connection:
        saved = connection.execute("SELECT chat_id FROM telegram_settings WHERE id=1").fetchone()
    if saved is not None:
        return {"configured": True, "chat_id": saved["chat_id"], "source": "interface"}
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return {
        "configured": bool(token),
        "chat_id": chat_id,
        "source": "environment" if token or chat_id else "none",
    }


def save_telegram_settings(bot_token: str, chat_id: str) -> None:
    token = bot_token.strip()
    chat = chat_id.strip()
    if chat and not TELEGRAM_CHAT_ID_PATTERN.fullmatch(chat):
        raise ValueError("Le chat ID doit être un identifiant numérique Telegram.")
    if token and (len(token) > 512 or any(character.isspace() for character in token)):
        raise ValueError("Le token du bot est invalide.")

    with database() as connection:
        current = connection.execute("SELECT encrypted_bot_token FROM telegram_settings WHERE id=1").fetchone()
    if token:
        encrypted_token = session_cipher().encrypt(token.encode("utf-8"))
    elif current is not None:
        encrypted_token = current["encrypted_bot_token"]
    else:
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Saisis le token Telegram pour enregistrer la configuration.")
        encrypted_token = session_cipher().encrypt(token.encode("utf-8"))

    with database() as connection:
        connection.execute(
            """
            INSERT INTO telegram_settings (id, encrypted_bot_token, chat_id, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                encrypted_bot_token=excluded.encrypted_bot_token,
                chat_id=excluded.chat_id,
                updated_at=excluded.updated_at
            """,
            (encrypted_token, chat, utc_now()),
        )


def delete_telegram_settings() -> None:
    with database() as connection:
        connection.execute("DELETE FROM telegram_settings WHERE id=1")


def telegram_bot_token() -> str:
    saved_credentials = saved_telegram_credentials()
    if saved_credentials is not None:
        return saved_credentials[0]
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Configure d’abord TELEGRAM_BOT_TOKEN dans platform/.env.")
    return token


def send_telegram_message(
    message: str,
    required: bool = False,
    chat_id: str | None = None,
    thread_id: int | None = None,
) -> int:
    credentials = telegram_credentials(required)
    if credentials is None:
        return 0
    token, default_chat_id = credentials
    destination_chat_id = chat_id or default_chat_id
    if not destination_chat_id:
        raise RuntimeError("Aucun chat ID Telegram n’est configuré pour cette destination.")
    chunks = split_telegram_message(message)
    for chunk in chunks:
        payload = {
            "chat_id": destination_chat_id,
            "text": format_telegram_html(chunk),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if thread_id is not None:
            payload["message_thread_id"] = thread_id
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=payload,
                timeout=10,
            )
            response.raise_for_status()
        except requests.RequestException as error:
            raise RuntimeError("Échec de l’envoi Telegram. Vérifie la connexion et les identifiants du bot.") from error
        try:
            result = response.json()
        except ValueError as error:
            raise RuntimeError("Telegram a renvoyé une réponse invalide.") from error
        if not isinstance(result, dict) or result.get("ok") is not True:
            description = result.get("description") if isinstance(result, dict) else None
            raise RuntimeError(f"Telegram a refusé le rapport : {description or 'erreur inconnue'}.")
    return len(chunks)


def telegram_report_targets(default_chat_id: str) -> tuple[list[dict], list[str]]:
    with database() as connection:
        va_accounts = connection.execute("SELECT id, va_name, expected_username FROM va_accounts").fetchall()
        memberships = connection.execute(
            """
            SELECT assignment.model_id, assignment.va_account_id,
                assignment.telegram_username, assignment.telegram_thread_id,
                model.name AS group_name, model.telegram_chat_id,
                account.va_name, account.expected_username
            FROM model_va_assignments assignment
            JOIN models model ON model.id=assignment.model_id
            JOIN va_accounts account ON account.id=assignment.va_account_id
            ORDER BY lower(model.name), lower(account.va_name)
            """
        ).fetchall()

    targets = []
    missing_destinations = []
    grouped_va_ids = set()
    for membership in memberships:
        grouped_va_ids.add(membership["va_account_id"])
        group_chat_id = membership["telegram_chat_id"]
        destination_chat_id = group_chat_id or default_chat_id
        if not destination_chat_id:
            missing_destinations.append(f"groupe « {membership['group_name']} »")
            continue
        targets.append(
            {
                "chat_id": destination_chat_id,
                "thread_id": membership["telegram_thread_id"] if group_chat_id else None,
                "va_account_id": membership["va_account_id"],
                "group_name": membership["group_name"],
                "telegram_username": membership["telegram_username"],
            }
        )

    for account in va_accounts:
        if account["id"] in grouped_va_ids:
            continue
        if not default_chat_id:
            missing_destinations.append(f"VA @{account['expected_username']} sans dossier Telegram")
            continue
        targets.append(
            {
                "chat_id": default_chat_id,
                "thread_id": None,
                "va_account_id": account["id"],
                "group_name": None,
                "telegram_username": "",
            }
        )

    if not va_accounts and default_chat_id:
        targets.append(
            {
                "chat_id": default_chat_id,
                "thread_id": None,
                "va_account_id": None,
                "group_name": None,
                "telegram_username": "",
            }
        )
    return targets, missing_destinations


def send_telegram_report(
    sync_result: tuple[int, int, list[str]] | None = None,
    required: bool = False,
) -> int:
    credentials = telegram_credentials(required)
    if credentials is None:
        return 0
    _, default_chat_id = credentials
    targets, missing_destinations = telegram_report_targets(default_chat_id)
    if missing_destinations:
        missing = ", ".join(sorted(set(missing_destinations)))
        raise RuntimeError(f"Chat ID Telegram manquant pour {missing}. Configure les dossiers dans Gestion & paramètres.")
    if not targets:
        if required:
            raise RuntimeError("Aucun dossier VA ni chat ID par défaut n’est configuré pour recevoir le rapport.")
        return 0

    sent_messages = 0
    for target in targets:
        report = build_telegram_report(
            va_account_id=target["va_account_id"],
            group_name=target["group_name"],
            telegram_username=target["telegram_username"],
        )
        sent_messages += send_telegram_message(
            report,
            required=True,
            chat_id=target["chat_id"],
            thread_id=target["thread_id"],
        )
    return sent_messages


def fetch_telegram_chat_ids(bot_token: str | None = None) -> list[str]:
    token = bot_token.strip() if bot_token else telegram_bot_token()
    if not token:
        raise RuntimeError("Saisis le token du bot ou configure TELEGRAM_BOT_TOKEN.")
    try:
        response = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10)
        response.raise_for_status()
    except requests.RequestException as error:
        raise RuntimeError("Impossible de contacter Telegram. Vérifie la connexion et le token du bot.") from error
    try:
        result = response.json()
    except ValueError as error:
        raise RuntimeError("Telegram a renvoyé une réponse invalide.") from error
    if not isinstance(result, dict) or result.get("ok") is not True:
        description = result.get("description") if isinstance(result, dict) else None
        raise RuntimeError(f"Telegram a refusé la demande : {description or 'erreur inconnue'}.")
    updates = result.get("result")
    if not isinstance(updates, list):
        raise RuntimeError("Telegram a renvoyé une liste de mises à jour invalide.")
    chat_ids = set()
    for update in updates:
        if not isinstance(update, dict):
            continue
        message = update.get("message") or update.get("channel_post")
        if isinstance(message, dict) and isinstance(message.get("chat"), dict):
            chat_id = message["chat"].get("id")
            if isinstance(chat_id, (str, int)):
                chat_ids.add(str(chat_id))
    return sorted(chat_ids)


def collect_discovery_medias(medias: list, tracked_usernames: set[str], active_after: datetime) -> dict[str, list]:
    media_by_username: dict[str, list] = {}
    for media in medias:
        author = getattr(media, "user", None)
        username = normalize_username(getattr(author, "username", None) or "")
        if (
            not username
            or username in tracked_usernames
            or getattr(author, "is_private", False)
            or (getattr(media, "product_type", "") or "").casefold() != "clips"
            or not getattr(media, "code", None)
        ):
            continue
        if as_utc_datetime(media.taken_at) < active_after:
            continue
        media_by_username.setdefault(username, []).append(media)
    return media_by_username


def save_discovered_candidates(
    client: Client,
    niche: sqlite3.Row,
    media_by_username: dict[str, list],
) -> tuple[int, list[str]]:
    observed_candidates = 0
    for username, medias in sorted(
        media_by_username.items(),
        key=lambda item: max((media_view_count(media) or 0) for media in item[1]),
        reverse=True,
    )[:MAX_DISCOVERY_PROFILES_PER_NICHE]:
        try:
            user = client.user_info_by_username(username, use_cache=False)
        except (ClientError, requests.RequestException) as error:
            return observed_candidates, [f"@{username}: statistiques de découverte indisponibles : {error}"]
        if user.is_private:
            continue

        observed_at = utc_now()
        with database() as connection:
            connection.execute(
                """
                INSERT INTO discovered_profiles (niche_id, username, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(niche_id, username) DO UPDATE SET last_seen_at=excluded.last_seen_at
                """,
                (niche["id"], username, observed_at, observed_at),
            )
            candidate_id = connection.execute(
                "SELECT id FROM discovered_profiles WHERE niche_id=? AND username=?",
                (niche["id"], username),
            ).fetchone()["id"]
            connection.execute(
                """
                INSERT INTO discovered_profile_snapshots
                    (discovered_profile_id, followers_count, synced_at)
                VALUES (?, ?, ?)
                """,
                (candidate_id, user.follower_count, observed_at),
            )
            for media in medias:
                connection.execute(
                    """
                    INSERT INTO discovered_reels
                        (discovered_profile_id, media_id, permalink, published_at, view_count, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(discovered_profile_id, media_id) DO UPDATE SET
                        permalink=excluded.permalink,
                        published_at=excluded.published_at,
                        view_count=excluded.view_count,
                        synced_at=excluded.synced_at
                    """,
                    (
                        candidate_id,
                        str(media.pk),
                        f"https://www.instagram.com/reel/{media.code}/",
                        as_utc_datetime(media.taken_at).isoformat(),
                        media_view_count(media),
                        observed_at,
                    ),
                )
        observed_candidates += 1
    return observed_candidates, []


def discovery_tracked_usernames() -> set[str]:
    with database() as connection:
        return {
            row["username"].casefold() for row in connection.execute("SELECT username FROM niche_profiles").fetchall()
        }


def discover_niche_accounts(client: Client) -> tuple[int, list[str]]:
    with database() as connection:
        niches = connection.execute("SELECT id, name FROM niches ORDER BY id").fetchall()

    observed_candidates = 0
    active_after = datetime.now(timezone.utc) - timedelta(days=DISCOVERY_ACTIVE_DAYS)
    tracked_usernames = discovery_tracked_usernames()
    for niche in niches:
        with database() as connection:
            hashtags = connection.execute(
                "SELECT hashtag FROM niche_hashtags WHERE niche_id=? ORDER BY hashtag LIMIT ?",
                (niche["id"], MAX_HASHTAGS_PER_NICHE),
            ).fetchall()

        media_by_username: dict[str, list] = {}
        for hashtag_row in hashtags:
            hashtag = hashtag_row["hashtag"]
            try:
                medias = client.hashtag_medias_reels_v1(hashtag, amount=DISCOVERY_REELS_PER_HASHTAG)
            except (ClientError, requests.RequestException) as error:
                return observed_candidates, [f"#{hashtag}: découverte interrompue : {error}"]
            for username, candidate_medias in collect_discovery_medias(medias, tracked_usernames, active_after).items():
                media_by_username.setdefault(username, []).extend(candidate_medias)

        saved, failures = save_discovered_candidates(client, niche, media_by_username)
        observed_candidates += saved
        if failures:
            return observed_candidates, failures
    return observed_candidates, []


def discover_from_explore_feed(niche_id: int) -> tuple[int, list[str]]:
    with database() as connection:
        niche = connection.execute("SELECT id, name FROM niches WHERE id=?", (niche_id,)).fetchone()
    if not niche:
        return 0, ["Niche introuvable."]

    try:
        client = load_instagram_client()
    except RuntimeError as error:
        return 0, [str(error)]

    try:
        medias = client.explore_reels(amount=DISCOVERY_FEED_REEL_LIMIT)
    except (ClientError, requests.RequestException) as error:
        return 0, [f"Flux Explorer indisponible : {error}"]
    if not medias:
        return 0, ["Le flux Explorer n’a renvoyé aucun Reel. Vérifie la session ou réessaie plus tard."]

    active_after = datetime.now(timezone.utc) - timedelta(days=DISCOVERY_ACTIVE_DAYS)
    tracked_usernames = discovery_tracked_usernames()
    media_by_username = collect_discovery_medias(medias, tracked_usernames, active_after)
    if not media_by_username:
        return 0, ["Aucun nouveau compte public et actif trouvé dans les Reels Explorer reçus."]
    observed_candidates, failures = save_discovered_candidates(client, niche, media_by_username)
    return observed_candidates, failures


def session_cipher() -> Fernet:
    key = os.getenv("SESSION_ENCRYPTION_KEY")
    if not key:
        raise RuntimeError("SESSION_ENCRYPTION_KEY is required to store the Instagram session.")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as error:
        raise RuntimeError("SESSION_ENCRYPTION_KEY must be a valid Fernet key.") from error


def save_session(settings: dict) -> None:
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    encrypted = session_cipher().encrypt(json.dumps(settings).encode("utf-8"))
    temporary_path = SESSION_PATH.with_suffix(".tmp")
    temporary_path.write_bytes(encrypted)
    temporary_path.replace(SESSION_PATH)


def load_instagram_client() -> Client:
    if not SESSION_PATH.is_file():
        raise RuntimeError("Session Instagram absente. Lance `python platform/app.py login`.")
    try:
        encrypted = SESSION_PATH.read_bytes()
        settings = json.loads(session_cipher().decrypt(encrypted))
    except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "Impossible de lire la session chiffrée. Vérifie SESSION_ENCRYPTION_KEY ou reconnecte le compte."
        ) from error
    if not isinstance(settings, dict):
        raise RuntimeError("Le fichier de session Instagram est invalide. Reconnecte le compte.")
    client = Client()
    client.set_settings(settings)
    return client


def login_instagram() -> None:
    username = normalize_username(os.getenv("IG_USERNAME") or input("Pseudo du compte Instagram dédié : "))
    if not is_valid_username(normalize_username(username)):
        raise RuntimeError("Le pseudo Instagram contient des caractères non valides.")
    session_cipher()
    password = getpass("Mot de passe Instagram (non enregistré) : ")
    if not password:
        raise RuntimeError("Le mot de passe est requis pour créer/renouveler la session.")

    if SESSION_PATH.is_file():
        client = load_instagram_client()
    else:
        client = Client()
    try:
        logged_in = client.login(username, password)
    except TwoFactorRequired:
        verification_code = input("Code 2FA Instagram : ").strip()
        if not verification_code:
            raise RuntimeError("Le code 2FA est requis pour terminer la connexion.")
        logged_in = client.login(username, password, verification_code=verification_code)
    if not logged_in:
        raise RuntimeError("Instagram n’a pas confirmé la connexion.")
    save_session(client.get_settings())
    print(f"Session chiffrée enregistrée pour @{username}.")


def save_post_metric_snapshot(
    connection: sqlite3.Connection,
    recent_post_id: int,
    observed_at: datetime | str,
    followers_count: int | None,
    view_count: int | None,
    like_count: int | None,
    comments_count: int | None,
) -> None:
    observation_time = as_utc_datetime(observed_at)
    observation_date = observation_time.astimezone(FRENCH_TIMEZONE).date().isoformat()
    connection.execute(
        """
        INSERT INTO post_metric_snapshots
            (recent_post_id, observation_date, observed_at, followers_count,
             view_count, like_count, comments_count)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(recent_post_id, observation_date) DO UPDATE SET
            observed_at=excluded.observed_at,
            followers_count=excluded.followers_count,
            view_count=excluded.view_count,
            like_count=excluded.like_count,
            comments_count=excluded.comments_count
        """,
        (
            recent_post_id,
            observation_date,
            observation_time.isoformat(timespec="seconds"),
            followers_count,
            view_count,
            like_count,
            comments_count,
        ),
    )


def save_posts(
    connection: sqlite3.Connection,
    owner_type: str,
    owner_id: int,
    medias: list,
    followers_count: int | None = None,
) -> None:
    synced_at = utc_now()
    for media in medias:
        media_id = str(media.pk)
        if not media_id or not media.code:
            continue
        media_type = getattr(media, "media_type", None)
        route = "reel" if media.product_type == "clips" else "p"
        stored_media_type = "carousel" if media_type == 8 else media.product_type or str(media_type)
        view_count = media_view_count(media)
        connection.execute(
            """
            INSERT INTO recent_posts
                (owner_type, owner_id, media_id, caption, media_type, permalink,
                 published_at, like_count, comments_count, view_count, synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(owner_type, owner_id, media_id) DO UPDATE SET
                caption=excluded.caption,
                media_type=excluded.media_type,
                permalink=excluded.permalink,
                published_at=excluded.published_at,
                like_count=excluded.like_count,
                comments_count=excluded.comments_count,
                view_count=excluded.view_count,
                synced_at=excluded.synced_at
            """,
            (
                owner_type,
                owner_id,
                media_id,
                media.caption_text,
                stored_media_type,
                f"https://www.instagram.com/{route}/{media.code}/",
                media.taken_at.isoformat(),
                media.like_count,
                media.comment_count,
                view_count,
                synced_at,
            ),
        )
        recent_post_id = connection.execute(
            """
            SELECT id FROM recent_posts
            WHERE owner_type=? AND owner_id=? AND media_id=?
            """,
            (owner_type, owner_id, media_id),
        ).fetchone()["id"]
        save_post_metric_snapshot(
            connection,
            recent_post_id,
            synced_at,
            followers_count,
            view_count,
            media.like_count,
            media.comment_count,
        )


def save_snapshot(
    connection: sqlite3.Connection,
    table: str,
    foreign_key: str,
    owner_id: int,
    profile: dict,
) -> None:
    connection.execute(
        f"INSERT INTO {table} ({foreign_key}, followers_count, media_count, synced_at) VALUES (?, ?, ?, ?)",
        (owner_id, profile.get("followers_count"), profile.get("media_count"), utc_now()),
    )


def sync_profile(
    client: Client,
    owner_type: str,
    profile: sqlite3.Row,
) -> tuple[bool, str | None]:
    username = profile["username"]
    try:
        user = client.user_info_by_username(username, use_cache=False)
    except (ClientError, requests.RequestException) as error:
        return False, f"@{username}: {error}"

    media_error = None
    try:
        medias = client.user_medias(user.pk, amount=10)
    except (ClientError, requests.RequestException) as error:
        medias = []
        media_error = f"@{username}: stats synced, recent posts unavailable: {error}"

    with database() as connection:
        if owner_type == "va":
            save_snapshot(
                connection,
                "account_snapshots",
                "va_account_id",
                profile["id"],
                {"followers_count": user.follower_count, "media_count": user.media_count},
            )
        else:
            save_snapshot(
                connection,
                "profile_snapshots",
                "niche_profile_id",
                profile["id"],
                {"followers_count": user.follower_count, "media_count": user.media_count},
            )
        if not media_error:
            save_posts(
                connection,
                owner_type,
                profile["id"],
                medias,
                user.follower_count,
            )

    return True, media_error


def sync_all() -> tuple[int, int, list[str]]:
    with _sync_execution_lock:
        return _sync_all_unlocked()


def _sync_all_unlocked() -> tuple[int, int, list[str]]:
    try:
        client = load_instagram_client()
    except RuntimeError as error:
        return 0, 0, [str(error)]

    with database() as connection:
        va_accounts = connection.execute(
            "SELECT id, expected_username AS username FROM va_accounts ORDER BY id"
        ).fetchall()
        profiles = connection.execute("SELECT id, username FROM niche_profiles ORDER BY id").fetchall()

    synced = 0
    failures: list[str] = []
    for owner_type, records in (("va", va_accounts), ("niche", profiles)):
        for profile in records:
            profile_synced, failure = sync_profile(client, owner_type, profile)
            if profile_synced:
                synced += 1
            if failure:
                failures.append(failure)
    observed_candidates, discovery_failures = discover_niche_accounts(client)
    failures.extend(discovery_failures)
    try:
        ensure_daily_coaching_for_all_vas()
    except sqlite3.Error as error:
        failures.append(f"Impossible d’enregistrer le plan quotidien : {error}")
    return synced, observed_candidates, failures


def claim_daily_sync_run(now: datetime) -> bool:
    local_now = (
        now.replace(tzinfo=FRENCH_TIMEZONE)
        if now.tzinfo is None
        else now.astimezone(FRENCH_TIMEZONE)
    )
    date_key = local_now.date().isoformat()
    with database() as connection:
        result = connection.execute(
            """
            UPDATE daily_sync_settings
            SET last_run_date=?, last_run_at=?, last_run_status='running',
                last_run_message='Synchronisation en cours.'
            WHERE id=1 AND enabled=1 AND sync_time<=?
                AND (last_run_date IS NULL OR last_run_date<>?)
            """,
            (
                date_key,
                local_now.isoformat(timespec="seconds"),
                local_now.strftime("%H:%M"),
                date_key,
            ),
        )
    return result.rowcount == 1


def save_daily_sync_run_result(status: str, message: str) -> None:
    with database() as connection:
        connection.execute(
            """
            UPDATE daily_sync_settings
            SET last_run_status=?, last_run_message=?
            WHERE id=1
            """,
            (status, message),
        )


def enabled_workspace_ids() -> list[str]:
    with control_db() as connection:
        rows = connection.execute(
            "SELECT id FROM workspaces WHERE enabled=1 ORDER BY created_at, id"
        ).fetchall()
    return [row["id"] for row in rows]


def sync_all_workspaces_and_report() -> tuple[int, int, list[str]]:
    workspaces_run = 0
    failures: list[str] = []
    for workspace_id in enabled_workspace_ids():
        try:
            with workspace_context(workspace_id):
                if run_daily_sync_if_due():
                    workspaces_run += 1
        except Exception as error:
            logger.exception("Synchronisation planifiée échouée pour l’espace %s.", workspace_id)
            failures.append(f"{workspace_id}: {error}")
    return workspaces_run, 0, failures


def run_daily_sync_if_due(now: datetime | None = None) -> bool:
    if now is None:
        local_now = datetime.now(FRENCH_TIMEZONE)
    elif now.tzinfo is None:
        local_now = now.replace(tzinfo=FRENCH_TIMEZONE)
    else:
        local_now = now.astimezone(FRENCH_TIMEZONE)
    if not claim_daily_sync_run(local_now):
        return False

    try:
        synced, observed_candidates, failures = sync_all()
        try:
            sent_messages = send_telegram_report((synced, observed_candidates, failures))
        except RuntimeError as error:
            failures.append(f"Telegram : {error}")
            sent_messages = 0

        if failures:
            status = "partial"
            message = (
                f"Synchronisation avec {len(failures)} erreur(s). "
                "Consulte les journaux de l’application."
            )
            logger.warning("Échec partiel de la synchronisation automatique : %s", "; ".join(failures))
        else:
            status = "success"
            message = (
                f"{synced} profil(s) synchronisé(s), {observed_candidates} compte(s) de niche analysé(s), "
                f"{sent_messages} rapport(s) Telegram envoyé(s)."
            )
        save_daily_sync_run_result(status, message)
    except Exception:
        save_daily_sync_run_result(
            "error",
            "La synchronisation a échoué. Consulte les journaux de l’application.",
        )
        raise
    return True


def daily_sync_scheduler_loop() -> None:
    while not _daily_sync_scheduler_stop.is_set():
        for workspace_id in enabled_workspace_ids():
            try:
                with workspace_context(workspace_id):
                    run_daily_sync_if_due()
            except Exception:
                logger.exception("Erreur inattendue du planificateur pour l’espace %s.", workspace_id)
        _daily_sync_scheduler_stop.wait(DAILY_SYNC_POLL_SECONDS)


def start_daily_sync_scheduler() -> None:
    global _daily_sync_scheduler_thread
    with _daily_sync_scheduler_lock:
        if _daily_sync_scheduler_thread and _daily_sync_scheduler_thread.is_alive():
            return
        _daily_sync_scheduler_stop.clear()
        _daily_sync_scheduler_thread = threading.Thread(
            target=daily_sync_scheduler_loop,
            name="daily-sync-scheduler",
            daemon=True,
        )
        _daily_sync_scheduler_thread.start()
    logger.info("Planificateur quotidien démarré (fuseau Europe/Paris).")


@app.get("/")
def dashboard():
    view = request.args.get("view", "overview")
    if view not in VIEWS:
        abort(404)

    with database() as connection:
        crm_task_rows = connection.execute(
            """
            SELECT t.*, a.va_name, a.expected_username
            FROM crm_tasks t LEFT JOIN va_accounts a ON a.id=t.va_account_id
            ORDER BY t.completed, t.due_at IS NULL, t.due_at, t.id DESC
            LIMIT 30
            """
        ).fetchall()
        crm_note_rows = connection.execute(
            """
            SELECT n.*, a.va_name, a.expected_username, p.username AS profile_username
            FROM account_notes n
            LEFT JOIN va_accounts a ON a.id=n.va_account_id
            LEFT JOIN niche_profiles p ON p.id=n.niche_profile_id
            ORDER BY n.created_at DESC, n.id DESC
            LIMIT 10
            """
        ).fetchall()
        va_accounts = connection.execute(
            """
            SELECT a.*,
                (SELECT followers_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1) AS followers_count,
                (SELECT followers_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1 OFFSET 1)
                    AS previous_followers_count,
                (SELECT media_count FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1) AS media_count,
                (SELECT synced_at FROM account_snapshots s
                 WHERE s.va_account_id=a.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1) AS last_synced
            FROM va_accounts a ORDER BY a.created_at
            """
        ).fetchall()
        models = connection.execute("SELECT * FROM models ORDER BY lower(name)").fetchall()
        model_assignment_rows = connection.execute(
            """
            SELECT model_id, va_account_id, telegram_username, telegram_thread_id
            FROM model_va_assignments
            """
        ).fetchall()
        niches = connection.execute("SELECT * FROM niches ORDER BY name").fetchall()
        niche_hashtag_rows = connection.execute(
            "SELECT niche_id, hashtag FROM niche_hashtags ORDER BY hashtag"
        ).fetchall()
        profiles = connection.execute(
            """
            SELECT p.*,
                n.name AS niche_name,
                (SELECT followers_count FROM profile_snapshots s
                 WHERE s.niche_profile_id=p.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1) AS followers_count,
                (SELECT followers_count FROM profile_snapshots s
                 WHERE s.niche_profile_id=p.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1 OFFSET 1)
                    AS previous_followers_count,
                (SELECT media_count FROM profile_snapshots s
                 WHERE s.niche_profile_id=p.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1) AS media_count,
                (SELECT synced_at FROM profile_snapshots s
                 WHERE s.niche_profile_id=p.id ORDER BY s.synced_at DESC, s.id DESC LIMIT 1) AS last_synced
            FROM niche_profiles p JOIN niches n ON n.id=p.niche_id
            ORDER BY n.name, p.username
            """
        ).fetchall()
        follow_rows = connection.execute("SELECT * FROM follow_states").fetchall()
        post_rows = connection.execute(
            """
            SELECT * FROM recent_posts
            WHERE owner_type='niche'
            ORDER BY published_at DESC
            LIMIT 60
            """
        ).fetchall()
        va_reel_rows = []
        va_carousel_rows = []
        if view == "accounts":
            va_reel_rows = connection.execute(
                """
                SELECT p.*, a.id AS va_account_id, a.va_name, a.expected_username
                FROM recent_posts p
                JOIN va_accounts a ON a.id=p.owner_id
                WHERE p.owner_type='va'
                    AND lower(p.media_type) IN ('clips', 'clip', 'reel')
                    AND datetime(p.published_at) >= datetime('now', ?)
                    AND datetime(p.published_at) <= datetime('now')
                ORDER BY datetime(p.published_at) DESC, p.id DESC
                """,
                (f"-{VA_REEL_RECENT_DAYS} days",),
            ).fetchall()
            va_carousel_rows = connection.execute(
                """
                SELECT p.*, a.id AS va_account_id
                FROM recent_posts p
                JOIN va_accounts a ON a.id=p.owner_id
                WHERE p.owner_type='va'
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                    AND p.id=(
                        SELECT latest.id FROM recent_posts latest
                        WHERE latest.owner_type='va' AND latest.owner_id=p.owner_id
                            AND lower(latest.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                        ORDER BY datetime(latest.published_at) DESC, latest.id DESC LIMIT 1
                    )
                ORDER BY p.owner_id
                """
            ).fetchall()
        niche_view_post_rows = []
        niche_carousel_rows = []
        discovered_candidate_rows = []
        daily_coaching_task_rows = []
        if view == "recommendations":
            niche_view_post_rows = load_niche_view_posts(connection)
            daily_coaching_task_rows = connection.execute(
                """
                SELECT task.*, account.va_name, account.expected_username
                FROM daily_coaching_tasks task
                JOIN va_accounts account ON account.id=task.va_account_id
                WHERE task.task_date=?
                ORDER BY lower(account.va_name), task.task_order
                """,
                (datetime.now(FRENCH_TIMEZONE).date().isoformat(),),
            ).fetchall()
            niche_carousel_rows = connection.execute(
                """
                SELECT profile.niche_id, p.published_at, p.like_count, p.comments_count
                FROM recent_posts p
                JOIN niche_profiles profile ON profile.id=p.owner_id
                WHERE p.owner_type='niche'
                    AND lower(p.media_type) IN ('carousel', 'carousel_container', 'album', 'sidecar', '8')
                    AND p.published_at IS NOT NULL
                    AND datetime(p.published_at) >= datetime('now', ?)
                    AND datetime(p.published_at) <= datetime('now')
                    AND (p.like_count IS NOT NULL OR p.comments_count IS NOT NULL)
                ORDER BY p.published_at DESC, p.id DESC
                """,
                (f"-{NICHE_ANALYSIS_LOOKBACK_DAYS} days",),
            ).fetchall()
            discovered_candidate_rows = connection.execute(
                """
                SELECT d.niche_id, d.username,
                    (SELECT s.followers_count
                     FROM discovered_profile_snapshots s
                     WHERE s.discovered_profile_id=d.id
                     ORDER BY datetime(s.synced_at) DESC, s.id DESC LIMIT 1) AS followers_count,
                    (SELECT s.followers_count
                     FROM discovered_profile_snapshots s
                     WHERE s.discovered_profile_id=d.id
                        AND datetime(s.synced_at) <= datetime('now', ?)
                        AND s.followers_count IS NOT NULL
                     ORDER BY datetime(s.synced_at) DESC, s.id DESC LIMIT 1) AS previous_followers_count,
                    (SELECT r.published_at
                     FROM discovered_reels r
                     WHERE r.discovered_profile_id=d.id
                     ORDER BY datetime(r.published_at) DESC, r.id DESC LIMIT 1) AS latest_reel_published_at,
                    (SELECT r.permalink
                     FROM discovered_reels r
                     WHERE r.discovered_profile_id=d.id
                     ORDER BY datetime(r.published_at) DESC, r.id DESC LIMIT 1) AS latest_reel_permalink,
                    (SELECT r.view_count
                     FROM discovered_reels r
                     WHERE r.discovered_profile_id=d.id
                        AND r.view_count IS NOT NULL
                        AND datetime(r.published_at) >= datetime('now', ?)
                     ORDER BY r.view_count DESC, datetime(r.published_at) DESC, r.id DESC LIMIT 1)
                        AS best_recent_reel_views,
                    (SELECT r.permalink
                     FROM discovered_reels r
                     WHERE r.discovered_profile_id=d.id
                        AND r.view_count IS NOT NULL
                        AND datetime(r.published_at) >= datetime('now', ?)
                     ORDER BY r.view_count DESC, datetime(r.published_at) DESC, r.id DESC LIMIT 1)
                        AS best_recent_reel_permalink,
                    (SELECT r.published_at
                     FROM discovered_reels r
                     WHERE r.discovered_profile_id=d.id
                        AND r.view_count IS NOT NULL
                        AND datetime(r.published_at) >= datetime('now', ?)
                     ORDER BY r.view_count DESC, datetime(r.published_at) DESC, r.id DESC LIMIT 1)
                        AS best_recent_reel_published_at
                FROM discovered_profiles d
                WHERE NOT EXISTS (
                    SELECT 1 FROM niche_profiles p
                    WHERE lower(p.username)=lower(d.username)
                )
                """,
                (
                    f"-{DISCOVERY_GROWTH_WINDOW_DAYS} days",
                    f"-{DISCOVERY_ACTIVE_DAYS} days",
                    f"-{DISCOVERY_ACTIVE_DAYS} days",
                    f"-{DISCOVERY_ACTIVE_DAYS} days",
                ),
            ).fetchall()
        activity_charts = []
        if view == "overview":
            end_day = datetime.now(timezone.utc).date()
            start_day = end_day - timedelta(days=13)
            activity_snapshots = connection.execute(
                """
                SELECT s.va_account_id, substr(s.synced_at, 1, 10) AS snapshot_date,
                    s.followers_count, s.media_count
                FROM account_snapshots s
                WHERE substr(s.synced_at, 1, 10) BETWEEN ? AND ?
                    AND s.id = (
                        SELECT s2.id
                        FROM account_snapshots s2
                        WHERE s2.va_account_id=s.va_account_id
                            AND substr(s2.synced_at, 1, 10)=substr(s.synced_at, 1, 10)
                        ORDER BY s2.synced_at DESC, s2.id DESC
                        LIMIT 1
                    )
                ORDER BY substr(s.synced_at, 1, 10), s.va_account_id
                """,
                (start_day.isoformat(), end_day.isoformat()),
            ).fetchall()
            activity_charts = [
                build_activity_chart(
                    va_accounts,
                    activity_snapshots,
                    "followers_count",
                    "Évolution des abonnés des VA",
                    "followers-chart",
                    start_day,
                    end_day,
                ),
                build_activity_chart(
                    va_accounts,
                    activity_snapshots,
                    "media_count",
                    "Évolution des publications des VA",
                    "publications-chart",
                    start_day,
                    end_day,
                ),
            ]

    known_followers = [account["followers_count"] for account in va_accounts if account["followers_count"] is not None]
    known_publications = [account["media_count"] for account in va_accounts if account["media_count"] is not None]
    current_time = datetime.now(timezone.utc)
    crm_tasks = []
    for row in crm_task_rows:
        task = dict(row)
        task["is_overdue"] = (
            not task["completed"]
            and task["due_at"] is not None
            and as_utc_datetime(task["due_at"]) < current_time
        )
        task["due_label"] = (
            as_utc_datetime(task["due_at"]).astimezone(FRENCH_TIMEZONE).strftime("%d/%m · %H:%M")
            if task["due_at"]
            else "Sans échéance"
        )
        crm_tasks.append(task)
    pending_task_count = sum(not task["completed"] for task in crm_tasks)
    overdue_task_count = sum(task["is_overdue"] for task in crm_tasks)
    niche_profile_counts = {niche["id"]: 0 for niche in niches}
    hashtags_by_niche: dict[int, list[str]] = {niche["id"]: [] for niche in niches}
    for hashtag_row in niche_hashtag_rows:
        hashtags_by_niche[hashtag_row["niche_id"]].append(hashtag_row["hashtag"])
    for profile in profiles:
        niche_profile_counts[profile["niche_id"]] += 1
    ranked_va_accounts = [
        {
            "va_name": account["va_name"],
            "username": account["expected_username"],
            "followers_count": format_count(account["followers_count"]),
        }
        for account in sorted(
            (account for account in va_accounts if account["followers_count"] is not None),
            key=lambda account: account["followers_count"],
            reverse=True,
        )
    ]
    overview_stats = [
        {
            "label": "Comptes VA",
            "value": format_count(len(va_accounts)),
            "detail": "enregistrés",
            "url": url_for("dashboard", view="accounts"),
        },
        {
            "label": "Abonnés cumulés",
            "value": format_count(sum(known_followers)) if known_followers else "—",
            "detail": f"données de {len(known_followers)} compte(s)",
            "url": url_for("dashboard", view="accounts"),
        },
        {
            "label": "Publications cumulées",
            "value": format_count(sum(known_publications)) if known_publications else "—",
            "detail": f"données de {len(known_publications)} compte(s)",
            "url": url_for("dashboard", view="accounts"),
        },
        {
            "label": "Niches",
            "value": format_count(len(niches)),
            "detail": "enregistrées",
            "url": url_for("dashboard", view="niches"),
        },
        {
            "label": "Profils observés",
            "value": format_count(len(profiles)),
            "detail": "dans les niches",
            "url": url_for("dashboard", view="recommendations"),
        },
        {
            "label": "Tâches à suivre",
            "value": format_count(pending_task_count),
            "detail": f"{overdue_task_count} en retard",
            "url": url_for("dashboard", view="overview"),
        },
    ]
    follow_states = {(row["va_account_id"], row["niche_profile_id"]): row["state"] for row in follow_rows}
    model_va_ids: dict[int, set[int]] = {model["id"]: set() for model in models}
    model_va_settings: dict[int, dict[int, dict[str, str | int | None]]] = {model["id"]: {} for model in models}
    for assignment in model_assignment_rows:
        model_va_ids[assignment["model_id"]].add(assignment["va_account_id"])
        model_va_settings[assignment["model_id"]][assignment["va_account_id"]] = {
            "telegram_username": assignment["telegram_username"],
            "telegram_thread_id": assignment["telegram_thread_id"],
        }
    posts_by_profile: dict[int, list[sqlite3.Row]] = {}
    for post in post_rows:
        posts_by_profile.setdefault(post["owner_id"], []).append(post)
    va_reels_by_account: dict[int, list[sqlite3.Row]] = {}
    for reel in va_reel_rows:
        observation = dict(reel)
        observation["age_hours"] = post_age_hours(reel["published_at"], reel["synced_at"])
        observation["age_label"] = format_post_age(observation["age_hours"])
        observation["published_label"] = (
            as_utc_datetime(reel["published_at"])
            .astimezone(FRENCH_TIMEZONE)
            .strftime("%d/%m à %H:%M")
            if reel["published_at"]
            else "date inconnue"
        )
        observation["reach_alert"] = (
            reel["view_count"] is not None
            and reel["view_count"] < LOW_REEL_VIEW_THRESHOLD
            and observation["age_hours"] is not None
            and observation["age_hours"] >= LOW_REEL_VIEW_AGE_HOURS
        )
        observation["status"] = telegram_reel_status(
            reel["view_count"],
            None,
            observation["age_hours"],
        )
        va_reels_by_account.setdefault(reel["va_account_id"], []).append(observation)
    va_carousels_by_account = {}
    for carousel in va_carousel_rows:
        observation = dict(carousel)
        observation["age_hours"] = post_age_hours(carousel["published_at"], carousel["synced_at"])
        observation["age_label"] = format_post_age(observation["age_hours"])
        observation["published_label"] = (
            as_utc_datetime(carousel["published_at"])
            .astimezone(FRENCH_TIMEZONE)
            .strftime("%d/%m à %H:%M")
            if carousel["published_at"]
            else "date inconnue"
        )
        va_carousels_by_account[carousel["va_account_id"]] = observation
    va_reel_accounts = [
        {
            "account": account,
            "reels": va_reels_by_account.get(account["id"], []),
            "carousel": va_carousels_by_account.get(account["id"]),
            "has_low_reach": any(
                reel["reach_alert"]
                for reel in va_reels_by_account.get(account["id"], [])
            ),
        }
        for account in va_accounts
        if account["id"] in va_reels_by_account or account["id"] in va_carousels_by_account
    ]
    posting_time_insights = build_posting_time_insights(niches, niche_view_post_rows)
    carousel_engagement_by_niche = {
        insight["niche_name"]: insight
        for insight in build_carousel_engagement_insights(niches, niche_carousel_rows)
    }
    daily_coaching_groups_by_va = {}
    for task in daily_coaching_task_rows:
        group = daily_coaching_groups_by_va.setdefault(
            task["va_account_id"],
            {
                "va_account_id": task["va_account_id"],
                "va_name": task["va_name"],
                "username": task["expected_username"],
                "task_date": task["task_date"],
                "source": task["source"],
                "tasks": [],
            },
        )
        group["tasks"].append(task)
    daily_coaching_groups = list(daily_coaching_groups_by_va.values())
    discovery_recommendations = build_discovery_recommendations(niches, discovered_candidate_rows)
    with control_db() as connection:
        workspace = connection.execute(
            "SELECT name FROM workspaces WHERE id=?",
            (getattr(g, "workspace_id", None),),
        ).fetchone()
    return render_template(
        "index.html",
        va_accounts=va_accounts,
        models=models,
        model_va_ids=model_va_ids,
        model_va_settings=model_va_settings,
        niches=niches,
        profiles=profiles,
        follow_states=follow_states,
        posts_by_profile=posts_by_profile,
        session_configured=SESSION_PATH.is_file(),
        view=view,
        view_title=VIEWS[view],
        overview_stats=overview_stats,
        activity_charts=activity_charts,
        ranked_va_accounts=ranked_va_accounts,
        niche_profile_counts=niche_profile_counts,
        va_reel_accounts=va_reel_accounts,
        low_reel_view_threshold=LOW_REEL_VIEW_THRESHOLD,
        low_reel_view_age_hours=LOW_REEL_VIEW_AGE_HOURS,
        va_reel_recent_days=VA_REEL_RECENT_DAYS,
        posting_time_insights=posting_time_insights,
        carousel_engagement_by_niche=carousel_engagement_by_niche,
        daily_coaching_groups=daily_coaching_groups,
        crm_tasks=crm_tasks,
        crm_notes=crm_note_rows,
        hashtags_by_niche=hashtags_by_niche,
        discovery_recommendations=discovery_recommendations,
        discovery_active_days=DISCOVERY_ACTIVE_DAYS,
        discovery_growth_window_days=DISCOVERY_GROWTH_WINDOW_DAYS,
        discovery_min_follower_growth_percent=DISCOVERY_MIN_FOLLOWER_GROWTH_PERCENT,
        discovery_min_reel_view_ratio=DISCOVERY_MIN_REEL_VIEW_RATIO,
        telegram_settings=telegram_settings_state(),
        gemini_settings=gemini_settings_state(),
        daily_sync_settings=daily_sync_settings_state(),
        current_user=current_platform_user(),
        is_admin=current_platform_user()["role"] == "admin",
        workspace_name=workspace["name"] if workspace else "Espace manager",
    )


@app.post("/daily-tasks/<int:task_id>/toggle")
def toggle_daily_task(task_id: int):
    task_date = datetime.now(FRENCH_TIMEZONE).date().isoformat()
    with database() as connection:
        task = connection.execute(
            "SELECT task_date, completed FROM daily_coaching_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if task is None or task["task_date"] != task_date:
            abort(404)
        completed = 0 if task["completed"] else 1
        connection.execute(
            "UPDATE daily_coaching_tasks SET completed=? WHERE id=? AND task_date=?",
            (completed, task_id, task_date),
        )
    flash("Tâche mise à jour.", "success")
    return redirect(url_for("dashboard", view="recommendations"))


@app.post("/vas")
def add_va():
    name = request.form.get("va_name", "").strip()
    username = normalize_username(request.form.get("username", ""))
    if not name or not username:
        flash("Indique le nom de la VA et son pseudo Instagram.", "error")
    elif not is_valid_username(username):
        flash("Le pseudo Instagram contient des caractères non valides.", "error")
    else:
        with database() as connection:
            connection.execute(
                "INSERT INTO va_accounts (va_name, expected_username, created_at) VALUES (?, ?, ?)",
                (name, username, utc_now()),
            )
        flash(f"Compte VA @{username} ajouté à la synchronisation.", "success")
    return redirect(url_for("dashboard", view="accounts"))


@app.post("/models")
def add_model():
    name = request.form.get("model_name", "").strip()
    username = normalize_username(request.form.get("username", ""))
    if not name or not username:
        flash("Indique le nom du modèle et son pseudo Instagram.", "error")
    elif not is_valid_username(username):
        flash("Le pseudo Instagram du modèle contient des caractères non valides.", "error")
    else:
        try:
            with database() as connection:
                connection.execute(
                    "INSERT INTO models (name, username, created_at) VALUES (?, ?, ?)",
                    (name, username, utc_now()),
                )
            flash(f"Groupe créé pour le modèle @{username}.", "success")
        except sqlite3.IntegrityError:
            flash("Ce compte modèle est déjà enregistré.", "error")
    return redirect(url_for("dashboard", view="management", _anchor="model-groups"))


@app.post("/models/<int:model_id>/edit")
def edit_model(model_id: int):
    name = request.form.get("model_name", "").strip()
    username = normalize_username(request.form.get("username", ""))
    if not name or not username:
        flash("Indique le nom du modèle et son pseudo Instagram.", "error")
    elif not is_valid_username(username):
        flash("Le pseudo Instagram du modèle contient des caractères non valides.", "error")
    else:
        try:
            with database() as connection:
                result = connection.execute(
                    "UPDATE models SET name=?, username=? WHERE id=?",
                    (name, username, model_id),
                )
            if result.rowcount:
                flash("Modèle modifié. Les VA associées sont conservées.", "success")
            else:
                flash("Modèle introuvable.", "error")
        except sqlite3.IntegrityError:
            flash("Ce compte modèle est déjà enregistré.", "error")
    return redirect(url_for("dashboard", view="management", _anchor="model-groups"))


@app.post("/models/<int:model_id>/delete")
def delete_model(model_id: int):
    with database() as connection:
        result = connection.execute("DELETE FROM models WHERE id=?", (model_id,))
    if result.rowcount:
        flash("Groupe du modèle supprimé. Les comptes VA restent enregistrés.", "success")
    else:
        flash("Modèle introuvable.", "error")
    return redirect(url_for("dashboard", view="management", _anchor="model-groups"))


@app.post("/models/<int:model_id>/vas")
def update_model_vas(model_id: int):
    try:
        va_ids = sorted({int(value) for value in request.form.getlist("va_ids")})
    except ValueError:
        flash("La sélection contient un identifiant de VA invalide.", "error")
        return redirect(url_for("dashboard", view="management", _anchor="model-groups"))

    member_settings = {}
    for va_id in va_ids:
        raw_telegram_username = request.form.get(f"telegram_username_{va_id}", "").strip()
        telegram_username = raw_telegram_username.removeprefix("@")
        raw_thread_id = request.form.get(f"telegram_thread_id_{va_id}", "").strip()
        if raw_telegram_username and not TELEGRAM_USERNAME_PATTERN.fullmatch(telegram_username):
            flash(f"Le username Telegram de la VA {va_id} est invalide.", "error")
            return redirect(url_for("dashboard", view="management", _anchor="model-groups"))
        if raw_thread_id and (
            not raw_thread_id.isascii()
            or not raw_thread_id.isdecimal()
            or int(raw_thread_id) <= 0
        ):
            flash(f"Le thread ID de la VA {va_id} doit être un entier positif.", "error")
            return redirect(url_for("dashboard", view="management", _anchor="model-groups"))
        member_settings[va_id] = (
            telegram_username,
            int(raw_thread_id) if raw_thread_id else None,
        )

    with database() as connection:
        model_exists = connection.execute("SELECT 1 FROM models WHERE id=?", (model_id,)).fetchone()
        if not model_exists:
            flash("Modèle introuvable.", "error")
        else:
            if va_ids:
                placeholders = ",".join("?" for _ in va_ids)
                existing_ids = {
                    row["id"]
                    for row in connection.execute(
                        f"SELECT id FROM va_accounts WHERE id IN ({placeholders})",
                        va_ids,
                    ).fetchall()
                }
            else:
                existing_ids = set()
            if existing_ids != set(va_ids):
                flash("Un ou plusieurs comptes VA sélectionnés n’existent pas.", "error")
            else:
                connection.execute("DELETE FROM model_va_assignments WHERE model_id=?", (model_id,))
                connection.executemany(
                    """
                    INSERT INTO model_va_assignments
                        (model_id, va_account_id, telegram_username, telegram_thread_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (model_id, va_id, *member_settings[va_id])
                        for va_id in va_ids
                    ],
                )
                flash("Les VA du groupe ont été enregistrées.", "success")
    return redirect(url_for("dashboard", view="management", _anchor="model-groups"))


@app.post("/models/<int:model_id>/telegram")
def update_model_telegram(model_id: int):
    chat_id = request.form.get("telegram_chat_id", "").strip()
    if chat_id and not TELEGRAM_CHAT_ID_PATTERN.fullmatch(chat_id):
        flash("Le chat ID Telegram doit être numérique (un signe moins est accepté pour les groupes).", "error")
        return redirect(url_for("dashboard", view="management", _anchor="model-groups"))
    with database() as connection:
        result = connection.execute(
            "UPDATE models SET telegram_chat_id=? WHERE id=?",
            (chat_id, model_id),
        )
    if result.rowcount:
        flash("Chat ID Telegram du groupe enregistré.", "success")
    else:
        flash("Groupe modèle introuvable.", "error")
    return redirect(url_for("dashboard", view="management", _anchor="model-groups"))


@app.post("/models/<int:model_id>/telegram/test")
def test_model_telegram(model_id: int):
    with database() as connection:
        model = connection.execute(
            "SELECT name, telegram_chat_id FROM models WHERE id=?",
            (model_id,),
        ).fetchone()
    if not model:
        flash("Groupe modèle introuvable.", "error")
    elif not model["telegram_chat_id"]:
        flash("Configure d’abord le chat ID Telegram de ce groupe.", "error")
    else:
        try:
            send_telegram_message(
                f"✅ Test Telegram du groupe « {model['name']} ».",
                required=True,
                chat_id=model["telegram_chat_id"],
            )
        except RuntimeError as error:
            flash(f"Test Telegram échoué : {error}", "error")
        else:
            flash("Message de test envoyé au groupe Telegram.", "success")
    return redirect(url_for("dashboard", view="management", _anchor="model-groups"))


@app.post("/niches")
def add_niche():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Le nom de la niche est requis.", "error")
    else:
        try:
            with database() as connection:
                connection.execute(
                    "INSERT INTO niches (name, created_at) VALUES (?, ?)",
                    (name, utc_now()),
                )
            flash(f"Niche « {name} » créée.", "success")
        except sqlite3.IntegrityError:
            flash("Cette niche existe déjà.", "error")
    return redirect(url_for("dashboard", view="niches"))


@app.post("/niches/<int:niche_id>/hashtags")
def update_niche_hashtags(niche_id: int):
    try:
        hashtags = parse_niche_hashtags(request.form.get("hashtags", ""))
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("dashboard", view="niches"))

    with database() as connection:
        exists = connection.execute("SELECT 1 FROM niches WHERE id=?", (niche_id,)).fetchone()
        if exists:
            connection.execute("DELETE FROM niche_hashtags WHERE niche_id=?", (niche_id,))
            connection.executemany(
                "INSERT INTO niche_hashtags (niche_id, hashtag, created_at) VALUES (?, ?, ?)",
                [(niche_id, hashtag, utc_now()) for hashtag in hashtags],
            )
    if exists:
        flash("Hashtags de découverte enregistrés pour la prochaine synchronisation.", "success")
    else:
        flash("Niche introuvable.", "error")
    return redirect(url_for("dashboard", view="niches"))


@app.post("/niches/<int:niche_id>/discover-feed")
def discover_feed_for_niche(niche_id: int):
    observed_candidates, failures = discover_from_explore_feed(niche_id)
    if observed_candidates:
        flash(
            f"{observed_candidates} compte(s) public(s) trouvé(s) dans Explorer pour cette niche.",
            "success",
        )
    elif not failures:
        flash("Aucun nouveau compte public actif à recommander dans ce scan.", "error")
    for failure in failures:
        flash(failure, "error")
    return redirect(url_for("dashboard", view="recommendations"))


@app.post("/profiles")
def add_profile():
    username = normalize_username(request.form.get("username", ""))
    niche_id = request.form.get("niche_id", type=int)
    if not username or not niche_id:
        flash("Choisis une niche et indique le pseudo du profil.", "error")
        return redirect(url_for("dashboard", view="niches"))
    if not is_valid_username(username):
        flash("Le pseudo Instagram contient des caractères non valides.", "error")
        return redirect(url_for("dashboard", view="niches"))
    with database() as connection:
        niche = connection.execute("SELECT 1 FROM niches WHERE id=?", (niche_id,)).fetchone()
    if not niche:
        flash("La niche sélectionnée n’existe pas.", "error")
        return redirect(url_for("dashboard", view="niches"))
    try:
        with database() as connection:
            connection.execute(
                "INSERT INTO niche_profiles (niche_id, username, created_at) VALUES (?, ?, ?)",
                (niche_id, username, utc_now()),
            )
        flash(f"@{username} ajouté à la veille.", "success")
    except sqlite3.IntegrityError:
        flash("Ce profil est déjà enregistré dans cette niche.", "error")
    return redirect(url_for("dashboard", view="niches"))


@app.post("/vas/<int:va_id>/edit")
def edit_va(va_id: int):
    name = request.form.get("va_name", "").strip()
    username = normalize_username(request.form.get("username", ""))
    if not name or not username:
        flash("Indique le nom de la VA et son pseudo Instagram.", "error")
    elif not is_valid_username(username):
        flash("Le pseudo Instagram contient des caractères non valides.", "error")
    else:
        with database() as connection:
            result = connection.execute(
                "UPDATE va_accounts SET va_name=?, expected_username=? WHERE id=?",
                (name, username, va_id),
            )
        if result.rowcount:
            flash("Compte VA modifié. Son historique local est conservé.", "success")
        else:
            flash("Compte VA introuvable.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/vas/<int:va_id>/delete")
def delete_va(va_id: int):
    with database() as connection:
        exists = connection.execute("SELECT 1 FROM va_accounts WHERE id=?", (va_id,)).fetchone()
        if exists:
            connection.execute(
                "DELETE FROM recent_posts WHERE owner_type='va' AND owner_id=?",
                (va_id,),
            )
            connection.execute("DELETE FROM va_accounts WHERE id=?", (va_id,))
    if exists:
        flash("Compte VA supprimé avec ses données locales de suivi.", "success")
    else:
        flash("Compte VA introuvable.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/niches/<int:niche_id>/edit")
def edit_niche(niche_id: int):
    name = request.form.get("name", "").strip()
    if not name:
        flash("Le nom de la niche est requis.", "error")
    else:
        try:
            with database() as connection:
                result = connection.execute(
                    "UPDATE niches SET name=? WHERE id=?",
                    (name, niche_id),
                )
            if result.rowcount:
                flash("Niche modifiée.", "success")
            else:
                flash("Niche introuvable.", "error")
        except sqlite3.IntegrityError:
            flash("Une niche portant ce nom existe déjà.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/niches/<int:niche_id>/delete")
def delete_niche(niche_id: int):
    with database() as connection:
        exists = connection.execute("SELECT 1 FROM niches WHERE id=?", (niche_id,)).fetchone()
        if exists:
            connection.execute(
                """
                DELETE FROM recent_posts
                WHERE owner_type='niche'
                    AND owner_id IN (SELECT id FROM niche_profiles WHERE niche_id=?)
                """,
                (niche_id,),
            )
            connection.execute("DELETE FROM niches WHERE id=?", (niche_id,))
    if exists:
        flash("Niche supprimée avec les profils et leurs données locales.", "success")
    else:
        flash("Niche introuvable.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/profiles/<int:profile_id>/edit")
def edit_profile(profile_id: int):
    username = normalize_username(request.form.get("username", ""))
    niche_id = request.form.get("niche_id", type=int)
    if not username or not niche_id:
        flash("Choisis une niche et indique le pseudo du profil.", "error")
    elif not is_valid_username(username):
        flash("Le pseudo Instagram contient des caractères non valides.", "error")
    else:
        try:
            with database() as connection:
                niche = connection.execute("SELECT 1 FROM niches WHERE id=?", (niche_id,)).fetchone()
                if not niche:
                    flash("La niche sélectionnée n’existe pas.", "error")
                else:
                    result = connection.execute(
                        "UPDATE niche_profiles SET username=?, niche_id=? WHERE id=?",
                        (username, niche_id, profile_id),
                    )
                    if result.rowcount:
                        flash("Profil modifié. Son historique local est conservé.", "success")
                    else:
                        flash("Profil introuvable.", "error")
        except sqlite3.IntegrityError:
            flash("Ce profil existe déjà dans cette niche.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/profiles/<int:profile_id>/delete")
def delete_profile(profile_id: int):
    with database() as connection:
        exists = connection.execute(
            "SELECT 1 FROM niche_profiles WHERE id=?",
            (profile_id,),
        ).fetchone()
        if exists:
            connection.execute(
                "DELETE FROM recent_posts WHERE owner_type='niche' AND owner_id=?",
                (profile_id,),
            )
            connection.execute("DELETE FROM niche_profiles WHERE id=?", (profile_id,))
    if exists:
        flash("Profil supprimé avec ses statistiques, posts et statuts de suivi locaux.", "success")
    else:
        flash("Profil introuvable.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/follow/<int:va_id>/<int:profile_id>")
def update_follow_state(va_id: int, profile_id: int):
    state = request.form.get("state")
    if state not in {"following", "not_following", "unknown"}:
        flash("État de suivi invalide.", "error")
        return redirect(url_for("dashboard", view="recommendations"))
    with database() as connection:
        exists = connection.execute(
            """
            SELECT 1 FROM va_accounts a, niche_profiles p
            WHERE a.id=? AND p.id=?
            """,
            (va_id, profile_id),
        ).fetchone()
        if not exists:
            flash("Compte VA ou profil introuvable.", "error")
            return redirect(url_for("dashboard", view="recommendations"))
        if state == "unknown":
            connection.execute(
                "DELETE FROM follow_states WHERE va_account_id=? AND niche_profile_id=?",
                (va_id, profile_id),
            )
        else:
            connection.execute(
                """
                INSERT INTO follow_states (va_account_id, niche_profile_id, state, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(va_account_id, niche_profile_id) DO UPDATE SET
                    state=excluded.state, updated_at=excluded.updated_at
                """,
                (va_id, profile_id, state, utc_now()),
            )
    flash("Statut de suivi enregistré pour cette VA.", "success")
    return redirect(url_for("dashboard", view="recommendations"))


@app.post("/settings/telegram")
def configure_telegram():
    try:
        save_telegram_settings(
            request.form.get("bot_token", ""),
            request.form.get("chat_id", ""),
        )
    except (RuntimeError, ValueError) as error:
        flash(str(error), "error")
    else:
        flash("Configuration Telegram enregistrée de manière chiffrée.", "success")
    return redirect(url_for("dashboard", view="management"))


@app.post("/settings/daily-sync")
def configure_daily_sync():
    enabled = request.form.get("enabled") == "1"
    sync_time = request.form.get("sync_time", "").strip()
    try:
        save_daily_sync_settings(enabled, sync_time)
    except ValueError as error:
        flash(str(error), "error")
    else:
        if enabled:
            flash(
                f"Synchronisation automatique activée chaque jour à {sync_time} "
                "pour tous les comptes et profils (heure de Paris).",
                "success",
            )
        else:
            flash("Synchronisation automatique désactivée.", "success")
    return redirect(url_for("dashboard", view="management"))


@app.post("/settings/gemini")
def configure_gemini():
    try:
        save_gemini_api_key(request.form.get("api_key", ""))
    except (RuntimeError, ValueError) as error:
        flash(str(error), "error")
    else:
        flash("Clé Gemini enregistrée de manière chiffrée.", "success")
    return redirect(url_for("dashboard", view="management"))


@app.post("/settings/gemini/delete")
def remove_gemini_configuration():
    delete_gemini_settings()
    if gemini_settings_state()["configured"]:
        flash("Clé enregistrée supprimée. La variable GEMINI_API_KEY de platform/.env reste active.", "success")
    else:
        flash("Configuration Gemini supprimée.", "success")
    return redirect(url_for("dashboard", view="management"))


@app.post("/settings/telegram/chat-ids")
def find_telegram_chat_ids():
    try:
        chat_ids = fetch_telegram_chat_ids(request.form.get("bot_token", ""))
    except RuntimeError as error:
        flash(f"Recherche Telegram échouée : {error}", "error")
    else:
        if chat_ids:
            flash(
                f"Chat ID(s) trouvé(s) : {', '.join(chat_ids)}. Copie l’identifiant souhaité puis enregistre.",
                "success",
            )
        else:
            flash("Aucun chat trouvé. Envoie /start au bot puis relance la recherche.", "error")
    return redirect(url_for("dashboard", view="management"))


@app.post("/settings/telegram/test")
def test_telegram_configuration():
    try:
        sent_messages = send_telegram_message("✅ Le bot Telegram de Vigie Niche fonctionne.", required=True)
    except RuntimeError as error:
        flash(f"Test Telegram échoué : {error}", "error")
    else:
        flash(f"Message de test envoyé ({sent_messages} message(s)).", "success")
    return redirect(url_for("dashboard", view="management"))


@app.post("/settings/telegram/delete")
def remove_telegram_configuration():
    delete_telegram_settings()
    if telegram_settings_state()["configured"]:
        flash("Configuration enregistrée supprimée. Les variables de platform/.env restent actives.", "success")
    else:
        flash("Configuration Telegram supprimée.", "success")
    return redirect(url_for("dashboard", view="management"))


@app.post("/sync")
def sync_now():
    sync_result = sync_all()
    synced, observed_candidates, failures = sync_result
    if synced or observed_candidates:
        flash(
            f"Synchronisation terminée : {synced} profil(s) suivi(s), "
            f"{observed_candidates} compte(s) de niche analysé(s).",
            "success",
        )
    else:
        flash("Aucun profil ou compte de niche synchronisé.", "error")
    for failure in failures[:10]:
        flash(failure, "error")
    if len(failures) > 10:
        flash(f"{len(failures) - 10} autre(s) erreur(s) non affichée(s).", "error")
    try:
        sent_messages = send_telegram_report(sync_result)
    except RuntimeError as error:
        flash(f"Rapport Telegram non envoyé : {error}", "error")
    else:
        if sent_messages:
            flash(f"Rapport Telegram envoyé ({sent_messages} message(s)).", "success")
    return redirect(url_for("dashboard"))


if __name__ == "__main__":
    initialize_database()
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        try:
            login_instagram()
        except (ClientError, requests.RequestException, RuntimeError) as error:
            print(f"Échec de connexion Instagram : {error}")
            raise SystemExit(1) from error
        raise SystemExit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "sync-all":
        workspaces_run, _, failures = sync_all_workspaces_and_report()
        print(
            f"Vérification des synchronisations quotidiennes terminée : "
            f"{workspaces_run} espace(s) arrivé(s) à échéance."
        )
        for failure in failures:
            print(f"ERREUR: {failure}")
        raise SystemExit(1 if failures else 0)
    if len(sys.argv) > 1 and sys.argv[1] == "sync":
        synced, observed_candidates, failures = sync_all()
        print(
            f"Synchronisation terminée : {synced} profil(s) suivi(s), "
            f"{observed_candidates} compte(s) de niche analysé(s)."
        )
        try:
            sent_messages = send_telegram_report((synced, observed_candidates, failures))
        except RuntimeError as error:
            failures.append(f"Telegram : {error}")
        else:
            if sent_messages:
                print(f"Rapport Telegram envoyé ({sent_messages} message(s)).")
        for failure in failures:
            print(f"ERREUR: {failure}")
        raise SystemExit(1 if failures else 0)
    if len(sys.argv) > 1 and sys.argv[1] == "report":
        try:
            sent_messages = send_telegram_report(required=True)
        except RuntimeError as error:
            print(f"Échec du rapport Telegram : {error}")
            raise SystemExit(1) from error
        print(f"Rapport Telegram envoyé ({sent_messages} message(s)).")
        raise SystemExit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "telegram-chat-id":
        try:
            chat_ids = fetch_telegram_chat_ids()
        except RuntimeError as error:
            print(f"Échec de la recherche du chat Telegram : {error}")
            raise SystemExit(1) from error
        if not chat_ids:
            print("Aucun chat trouvé. Envoie /start au bot puis relance cette commande.")
            raise SystemExit(1)
        print("Chat ID(s) trouvé(s) :")
        for chat_id in chat_ids:
            print(chat_id)
        raise SystemExit(0)
    if not os.getenv("PLATFORM_SECRET_KEY"):
        print("AVERTISSEMENT: PLATFORM_SECRET_KEY non défini; sessions invalidées au redémarrage.")
    if not os.getenv("SESSION_ENCRYPTION_KEY"):
        print(
            "AVERTISSEMENT: SESSION_ENCRYPTION_KEY non défini; "
            "exécute d’abord la configuration décrite dans platform/README.md."
        )
    if not postgres_enabled(DATABASE_URL):
        start_daily_sync_scheduler()
    app.run(
        host="0.0.0.0" if os.getenv("RAILWAY_ENVIRONMENT") else "127.0.0.1",
        port=int(os.getenv("PORT", "5000")),
        debug=False,
    )
