from __future__ import annotations

import os
import csv
import json
import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import time
from collections import Counter
from contextvars import ContextVar
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pypdf import PdfReader
from pydantic import BaseModel, Field

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "centralino.sqlite3"
KNOWLEDGE_PATH = DATA_DIR / "knowledge.txt"
BEHAVIOR_PATH = DATA_DIR / "behavior.txt"
DOCUMENTATION_PATH = DATA_DIR / "documentation.txt"

FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
ELEVENLABS_VERIFY_SSL = os.getenv("ELEVENLABS_VERIFY_SSL", "true").lower() not in {
    "0",
    "false",
    "no",
}
SESSION_COOKIE = "cp_agent_session"
PAGHE_COOKIE = "cp_agent_paghe_session"
PAGHE_AUTO_LOGIN = os.getenv("PAGHE_AUTO_LOGIN", "false").lower() in {"1", "true", "yes"}
PAGHE_TTL = 3600
SESSION_TTL_SECONDS = 12 * 60 * 60
PASSWORD_ITERATIONS = 310_000
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() in {"1", "true", "yes"}
COOKIE_SAMESITE = os.getenv("COOKIE_SAMESITE", "lax").lower()
if COOKIE_SAMESITE not in {"lax", "strict", "none"}:
    COOKIE_SAMESITE = "lax"
INITIAL_ADMIN_PASSWORD = os.getenv("INITIAL_ADMIN_PASSWORD", "Cambiami24!")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
VECTOR_STORE_API_TOKEN = os.getenv("VECTOR_STORE_API_TOKEN", "").strip()
OUTBOUND_RECONCILE_CHECKS: dict[int, float] = {}
CURRENT_TENANT_ID: ContextVar[int] = ContextVar("current_tenant_id", default=1)
DEV_ORIGINS = {
    FRONTEND_ORIGIN,
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
}

app = FastAPI(title="CP AGENTS")

app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(DEV_ORIGINS),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class KnowledgePayload(BaseModel):
    behavior: str = Field(default="", max_length=20_000)
    documentation: str = Field(default="", max_length=80_000)


class DocumentationPayload(BaseModel):
    documentation: str = Field(default="", max_length=80_000)


class PdfKnowledgeResult(KnowledgePayload):
    extracted_text: str
    extracted_chars: int
    pages: int


class BotBehaviorIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    content: str = Field(default="", max_length=20_000)


class BotBehavior(BotBehaviorIn):
    id: int
    is_active: bool
    created_at: str
    updated_at: str


class ElevenLabsAgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    agent_id: str = Field(min_length=1, max_length=180)


class ElevenLabsAgent(ElevenLabsAgentIn):
    id: int
    is_active: bool
    created_at: str
    updated_at: str


class ElevenLabsConfigIn(BaseModel):
    api_key: str = Field(default="", max_length=300)


class ElevenLabsDefaultsIn(BaseModel):
    inbound_agent_id: str | None = Field(default=None, max_length=180)
    outbound_agent_id: str | None = Field(default=None, max_length=180)
    presentation_agent_id: str | None = Field(default=None, max_length=180)


class ElevenLabsConfig(BaseModel):
    api_key: str
    agents: list[ElevenLabsAgent]
    active_agent_id: str | None
    inbound_agent_id: str | None
    outbound_agent_id: str | None
    presentation_agent_id: str | None
    inbound_source: str | None
    outbound_source: str | None
    presentation_source: str | None
    public_base_url: str
    tool_webhook_secret: str
    post_call_webhook_secret: str
    configured: bool


class ElevenLabsIntegrationIn(BaseModel):
    public_base_url: str = Field(default="", max_length=500)
    post_call_webhook_secret: str = Field(default="", max_length=500)


class FlowSourceIn(BaseModel):
    flow: str = Field(pattern="^(centralino-entrata|centralino-uscita|presentazione)$")
    source: str | None = Field(default=None, max_length=500)


class ElevenLabsPhoneNumber(BaseModel):
    phone_number_id: str
    label: str
    phone_number: str
    provider: str
    supports_outbound: bool = True


class VectorStoreStats(BaseModel):
    chunks: int
    sources: int


class VectorStorePdfResult(VectorStoreStats):
    source: str
    pages: int
    extracted_chars: int


class VectorStoreImportResult(BaseModel):
    status: str
    tenant_id: int
    tenant: str
    area: str
    module: str
    source: str
    pages: int
    extracted_chars: int
    indexed_chunks: int


class VectorStoreSource(BaseModel):
    source: str
    chunks: int
    chars: int
    preview: str


class KnowledgeDocument(BaseModel):
    id: int
    source: str
    chunks: int
    chars: int
    preview: str
    position: int
    module_id: int | None


class KnowledgeModule(BaseModel):
    id: int
    area_id: int
    name: str
    position: int
    documents: list[KnowledgeDocument]


class KnowledgeArea(BaseModel):
    id: int
    name: str
    position: int
    modules: list[KnowledgeModule]


class KnowledgeTree(BaseModel):
    areas: list[KnowledgeArea]
    unassigned_documents: list[KnowledgeDocument]


class KnowledgeNameIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class KnowledgeModuleIn(KnowledgeNameIn):
    area_id: int


class KnowledgeMoveIn(BaseModel):
    parent_id: int | None = None
    position: int = Field(default=0, ge=0)


class VectorSearchResult(BaseModel):
    id: int
    source: str
    chunk_index: int
    score: float
    text: str


class VectorSearchResponse(BaseModel):
    results: list[VectorSearchResult]


class AppointmentIn(BaseModel):
    customer_name: str = Field(min_length=1, max_length=160)
    date: str = Field(min_length=4, max_length=32)
    time: str = Field(min_length=2, max_length=32)
    phone: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=1000)


class Appointment(AppointmentIn):
    id: int
    created_at: str


class OutboundContactIn(BaseModel):
    reference: str = Field(min_length=1, max_length=160)
    phone: str = Field(min_length=3, max_length=40)


class OutboundContact(OutboundContactIn):
    id: int
    created_at: str
    updated_at: str


class OutboundCallIn(BaseModel):
    contact_id: int
    agent_id: str = Field(min_length=1, max_length=180)
    agent_phone_number_id: str = Field(min_length=1, max_length=180)
    source: str | None = Field(default=None, max_length=500)


class OutboundCall(BaseModel):
    id: int
    contact_id: int | None
    reference: str
    phone: str
    agent_id: str
    agent_phone_number_id: str | None
    source: str | None
    conversation_id: str | None
    call_sid: str | None
    status: str
    transcript: str
    error: str | None
    created_at: str
    updated_at: str
    completed_at: str | None


class OutboundCampaignIn(BaseModel):
    contact_ids: list[int] = Field(min_length=1, max_length=200)
    agent_id: str = Field(min_length=1, max_length=180)
    agent_phone_number_id: str = Field(min_length=1, max_length=180)
    source: str | None = Field(default=None, max_length=500)


class OutboundCampaignItem(BaseModel):
    id: int
    position: int
    contact_id: int | None
    reference: str
    phone: str
    status: str
    outbound_call_id: int | None
    conversation_id: str | None
    error: str | None
    started_at: str | None
    completed_at: str | None


class OutboundCampaign(BaseModel):
    id: int
    status: str
    total_count: int
    completed_count: int
    failed_count: int
    agent_id: str
    agent_phone_number_id: str
    source: str | None
    created_at: str
    started_at: str | None
    completed_at: str | None
    items: list[OutboundCampaignItem]


class OutboundCampaignPage(BaseModel):
    items: list[OutboundCampaign]
    total: int
    page: int
    page_size: int
    pages: int


class UsageSessionIn(BaseModel):
    channel: str = Field(pattern="^(inbound|outbound|presentation)$")
    origin: str = Field(default="web", pattern="^(web|phone)$")
    conversation_id: str | None = Field(default=None, max_length=180)
    agent_id: str | None = Field(default=None, max_length=180)
    source: str | None = Field(default=None, max_length=500)


class UsageSessionFinishIn(BaseModel):
    status: str = Field(default="completed", pattern="^(completed|failed|cancelled)$")


class UsageEvent(BaseModel):
    id: int
    operator_username: str | None
    channel: str
    origin: str
    conversation_id: str | None
    agent_id: str | None
    source: str | None
    status: str
    duration_seconds: int
    started_at: str
    completed_at: str | None


class UsageChannelStats(BaseModel):
    channel: str
    sessions: int
    completed: int
    failed: int
    duration_seconds: int
    average_duration_seconds: int


class UsageDailyStats(BaseModel):
    date: str
    inbound: int = 0
    outbound: int = 0
    presentation: int = 0


class UsageReport(BaseModel):
    tenant_id: int
    tenant_name: str
    days: int
    channels: list[UsageChannelStats]
    daily: list[UsageDailyStats]
    events: list[UsageEvent]
    total: int
    page: int
    page_size: int
    pages: int


class InboundDemoConfig(BaseModel):
    number: str = Field(pattern=r"^\+[1-9][0-9]{6,14}$")
    agent_id: str = Field(min_length=1, max_length=180)
    source: str = Field(min_length=1, max_length=260)
    transport: str = Field(default="tls", pattern="^(tls|tcp)$")
    authentication: str = Field(default="acl", pattern="^(acl|digest)$")


class InboundDemoContact(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    phone: str = Field(pattern=r"^\+[1-9][0-9]{6,14}$")


class InboundDemoInitiation(BaseModel):
    agent_id: str = Field(max_length=180)
    conversation_id: str | None = Field(default=None, max_length=180)
    caller_id: str | None = Field(default=None, max_length=80)
    called_number: str | None = Field(default=None, max_length=80)


class ToolKnowledgeIn(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=4, ge=1, le=6)
    conversation_id: str | None = Field(default=None, max_length=180)
    agent_id: str | None = Field(default=None, max_length=180)
    knowledge_source: str | None = Field(default=None, max_length=500)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=128)


class CommercialAccessRequestIn(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=8, max_length=128)


class CommercialAccessRequestCreated(BaseModel):
    id: int
    username: str
    status: str
    status_token: str
    created_at: str


class CommercialAccessRequestStatus(BaseModel):
    username: str
    status: str
    reviewed_at: str | None = None


class CommercialAccessRequest(BaseModel):
    id: int
    username: str
    status: str
    created_at: str
    reviewed_at: str | None = None
    reviewed_by: str | None = None


class UserCreateIn(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str = Field(min_length=8, max_length=128)
    role: str = Field(pattern="^(admin|user)$")
    can_inbound: bool = False
    can_outbound: bool = False
    can_presentation: bool = False


class UserUpdateIn(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    role: str = Field(pattern="^(admin|user)$")
    can_inbound: bool = False
    can_outbound: bool = False
    can_presentation: bool = False
    is_active: bool = True


class AdminPasswordResetIn(BaseModel):
    password: str = Field(min_length=8, max_length=128)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class AuthUser(BaseModel):
    id: int
    username: str
    role: str
    can_inbound: bool
    can_outbound: bool
    can_presentation: bool
    is_active: bool
    created_at: str
    updated_at: str
    tenant_id: int
    tenant_name: str


class TenantIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    slug: str = Field(min_length=2, max_length=80)


class Tenant(TenantIn):
    id: int
    is_active: bool
    created_at: str
    updated_at: str


class ContactImportResult(BaseModel):
    imported: int
    skipped: int
    errors: list[str]


TOKEN_RE = re.compile(r"[a-zA-ZÀ-ÿ0-9]{2,}")
STOPWORDS = {
    "alla",
    "alle",
    "allo",
    "anche",
    "che",
    "con",
    "dei",
    "del",
    "della",
    "delle",
    "dello",
    "gli",
    "il",
    "in",
    "la",
    "le",
    "lo",
    "nel",
    "nella",
    "per",
    "piu",
    "puo",
    "sul",
    "sulla",
    "tra",
    "una",
    "uno",
}


def split_legacy_knowledge(text: str) -> tuple[str, str]:
    markers = [
        "Vendiamo questo software",
        "NexaFlow 3.0",
        "INTRODUZIONE",
    ]
    for marker in markers:
        index = text.find(marker)
        if index > 0:
            return text[:index].strip(), text[index:].strip()

    return (
        "Rispondi in italiano, in modo naturale, breve e professionale.",
        text.strip(),
    )


def normalize_username(value: str) -> str:
    username = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,80}", username):
        raise HTTPException(
            status_code=400,
            detail="Lo username può contenere lettere, numeri, punto, trattino e underscore.",
        )
    return username


def hash_password(password: str, salt: bytes | None = None) -> str:
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="La password deve avere almeno 8 caratteri")
    password_salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        password_salt,
        PASSWORD_ITERATIONS,
    )
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${password_salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_hex, expected_hex = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations),
        )
        return hmac.compare_digest(digest.hex(), expected_hex)
    except (TypeError, ValueError):
        return False


def tenant_id() -> int:
    return CURRENT_TENANT_ID.get()


def normalize_tenant_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", value.strip().lower()).strip("-")
    if len(slug) < 2:
        raise HTTPException(status_code=400, detail="Slug tenant non valido")
    return slug


def add_tenant_column(conn: sqlite3.Connection, table: str) -> None:
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if "tenant_id" not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN tenant_id INTEGER NOT NULL DEFAULT 1")
    conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_tenant_id ON {table} (tenant_id)")


def ensure_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not BEHAVIOR_PATH.exists() or not DOCUMENTATION_PATH.exists():
        if KNOWLEDGE_PATH.exists():
            behavior, documentation = split_legacy_knowledge(
                KNOWLEDGE_PATH.read_text(encoding="utf-8")
            )
        else:
            behavior = (
                "Rispondi in italiano, in modo naturale, breve e professionale. "
                "Per fissare un appuntamento raccogli nome, data, ora e motivo. "
                "Non dire mai l'ID dell'appuntamento."
            )
            documentation = (
                "Siamo CP AGENTS. Orari: lunedi-venerdi 09:00-18:00."
            )

        if not BEHAVIOR_PATH.exists():
            BEHAVIOR_PATH.write_text(behavior, encoding="utf-8")
        if not DOCUMENTATION_PATH.exists():
            DOCUMENTATION_PATH.write_text(documentation, encoding="utf-8")

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                phone TEXT,
                date TEXT NOT NULL,
                time TEXT NOT NULL,
                notes TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_contacts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reference TEXT NOT NULL,
                phone TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vector_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                text TEXT NOT NULL,
                vector_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_vector_chunks_source
            ON vector_chunks (source)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_behaviors (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                content TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS elevenlabs_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                api_key TEXT NOT NULL DEFAULT '',
                inbound_agent_id TEXT,
                outbound_agent_id TEXT,
                presentation_agent_id TEXT,
                inbound_source TEXT,
                outbound_source TEXT,
                presentation_source TEXT,
                public_base_url TEXT NOT NULL DEFAULT '',
                tool_webhook_secret TEXT NOT NULL DEFAULT '',
                post_call_webhook_secret TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS elevenlabs_agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        config_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(elevenlabs_config)").fetchall()
        }
        for column_name in (
            "inbound_agent_id",
            "outbound_agent_id",
            "presentation_agent_id",
            "inbound_source",
            "outbound_source",
            "presentation_source",
        ):
            if column_name not in config_columns:
                conn.execute(f"ALTER TABLE elevenlabs_config ADD COLUMN {column_name} TEXT")
        for column_name in (
            "public_base_url",
            "tool_webhook_secret",
            "post_call_webhook_secret",
        ):
            if column_name not in config_columns:
                conn.execute(
                    f"ALTER TABLE elevenlabs_config ADD COLUMN {column_name} "
                    "TEXT NOT NULL DEFAULT ''"
                )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact_id INTEGER,
                reference TEXT NOT NULL,
                phone TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                agent_phone_number_id TEXT,
                source TEXT,
                operator_username TEXT,
                conversation_id TEXT UNIQUE,
                call_sid TEXT,
                status TEXT NOT NULL,
                transcript_json TEXT,
                transcript_text TEXT NOT NULL DEFAULT '',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                FOREIGN KEY (contact_id) REFERENCES outbound_contacts(id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_outbound_calls_created_at
            ON outbound_calls (created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,
                total_count INTEGER NOT NULL,
                completed_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                agent_id TEXT NOT NULL,
                agent_phone_number_id TEXT NOT NULL,
                source TEXT,
                operator_username TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outbound_campaign_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                contact_id INTEGER,
                reference TEXT NOT NULL,
                phone TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                outbound_call_id INTEGER,
                conversation_id TEXT,
                error TEXT,
                started_at TEXT,
                completed_at TEXT,
                FOREIGN KEY (campaign_id) REFERENCES outbound_campaigns(id),
                FOREIGN KEY (contact_id) REFERENCES outbound_contacts(id),
                FOREIGN KEY (outbound_call_id) REFERENCES outbound_calls(id),
                UNIQUE (campaign_id, position)
            )
            """
        )
        call_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(outbound_calls)").fetchall()
        }
        for column_name in ("campaign_id", "campaign_item_id"):
            if column_name not in call_columns:
                conn.execute(f"ALTER TABLE outbound_calls ADD COLUMN {column_name} INTEGER")
        if "operator_username" not in call_columns:
            conn.execute("ALTER TABLE outbound_calls ADD COLUMN operator_username TEXT")
        campaign_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(outbound_campaigns)").fetchall()
        }
        if "operator_username" not in campaign_columns:
            conn.execute("ALTER TABLE outbound_campaigns ADD COLUMN operator_username TEXT")
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_outbound_campaign_items_campaign
            ON outbound_campaign_items (campaign_id, position)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
                can_inbound INTEGER NOT NULL DEFAULT 0,
                can_outbound INTEGER NOT NULL DEFAULT 0,
                can_presentation INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_sessions_user_id
            ON user_sessions (user_id)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS commercial_access_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                status_token_hash TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected')),
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                reviewed_by INTEGER,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id),
                FOREIGN KEY (reviewed_by) REFERENCES users(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_commercial_access_requests_status
            ON commercial_access_requests (tenant_id, status, created_at)
            """
        )
        now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tenants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        if conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO tenants (id, name, slug, is_active, created_at, updated_at) VALUES (1, 'Tenant principale', 'principale', 1, ?, ?)",
                (now, now),
            )
        for table in (
            "appointments", "outbound_contacts", "vector_chunks", "bot_behaviors",
            "elevenlabs_agents", "outbound_calls", "outbound_campaigns",
            "outbound_campaign_items",
        ):
            add_tenant_column(conn, table)
        conn.execute(
            """
            UPDATE elevenlabs_agents
            SET tenant_id = CAST(updated_at AS INTEGER), updated_at = created_at
            WHERE CAST(updated_at AS INTEGER) IN (SELECT id FROM tenants)
              AND CAST(tenant_id AS TEXT) LIKE '____-__-__T%'
            """
        )
        user_columns = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "is_paghe_guest" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN is_paghe_guest INTEGER NOT NULL DEFAULT 0")
        if "tenant_id" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN tenant_id INTEGER NOT NULL DEFAULT 1")
        if "is_superadmin" not in user_columns:
            conn.execute("ALTER TABLE users ADD COLUMN is_superadmin INTEGER NOT NULL DEFAULT 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_tenant_id ON users (tenant_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inbound_demo_configs (
                tenant_id INTEGER PRIMARY KEY, number TEXT NOT NULL, agent_id TEXT NOT NULL,
                source TEXT NOT NULL, transport TEXT NOT NULL, authentication TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inbound_demo_calls (
                tenant_id INTEGER NOT NULL, conversation_id TEXT NOT NULL, agent_id TEXT NOT NULL,
                caller TEXT, outcome TEXT NOT NULL, completed_at TEXT NOT NULL,
                callback_status TEXT NOT NULL DEFAULT 'none', simulated INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (tenant_id, conversation_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inbound_demo_contacts (
                tenant_id INTEGER NOT NULL, phone TEXT NOT NULL, name TEXT NOT NULL,
                PRIMARY KEY (tenant_id, phone)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inbound_demo_scopes (
                tenant_id INTEGER NOT NULL, agent_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
                source TEXT NOT NULL, expires_at INTEGER NOT NULL,
                PRIMARY KEY (tenant_id, agent_id, conversation_id)
            )
        """)
        for table, column, definition in (
            ("inbound_demo_calls", "transcript", "TEXT NOT NULL DEFAULT ''"),
            ("inbound_demo_calls", "history_hidden", "INTEGER NOT NULL DEFAULT 0"),
            ("inbound_demo_configs", "auto_callback", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tenant_configs (
                tenant_id INTEGER PRIMARY KEY,
                api_key TEXT NOT NULL DEFAULT '',
                inbound_agent_id TEXT,
                outbound_agent_id TEXT,
                presentation_agent_id TEXT,
                inbound_source TEXT,
                outbound_source TEXT,
                presentation_source TEXT,
                public_base_url TEXT NOT NULL DEFAULT '',
                tool_webhook_secret TEXT NOT NULL DEFAULT '',
                post_call_webhook_secret TEXT NOT NULL DEFAULT '',
                behavior TEXT NOT NULL DEFAULT '',
                documentation TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                channel TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'web',
                reference_key TEXT,
                conversation_id TEXT,
                agent_id TEXT,
                source TEXT,
                operator_username TEXT,
                status TEXT NOT NULL DEFAULT 'started',
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                completed_at TEXT,
                metadata_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (tenant_id) REFERENCES tenants(id)
            )
            """
        )
        usage_columns = {row[1] for row in conn.execute("PRAGMA table_info(usage_events)").fetchall()}
        if "reference_key" not in usage_columns:
            conn.execute("ALTER TABLE usage_events ADD COLUMN reference_key TEXT")
        if "operator_username" not in usage_columns:
            conn.execute("ALTER TABLE usage_events ADD COLUMN operator_username TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_events_reference ON usage_events (tenant_id, reference_key) WHERE reference_key IS NOT NULL"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_usage_events_conversation ON usage_events (tenant_id, conversation_id) WHERE conversation_id IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_events_tenant_started ON usage_events (tenant_id, started_at DESC)"
        )
        conn.execute(
            """
            UPDATE usage_events
            SET reference_key = 'call:' || (
                SELECT c.id FROM outbound_calls c
                WHERE c.tenant_id = usage_events.tenant_id
                  AND c.conversation_id = usage_events.conversation_id
            )
            WHERE channel = 'outbound' AND reference_key IS NULL
              AND conversation_id IS NOT NULL
            """
        )
        conn.execute(
            "UPDATE usage_events SET reference_key = 'call:' || substr(reference_key, 10) WHERE reference_key LIKE 'outbound:%'"
        )
        conn.execute(
            """
            UPDATE usage_events
            SET channel = COALESCE((
                SELECT CASE
                    WHEN c.contact_id IS NOT NULL OR c.campaign_id IS NOT NULL THEN 'outbound'
                    WHEN c.agent_id = cfg.presentation_agent_id THEN 'presentation'
                    WHEN c.agent_id = cfg.inbound_agent_id THEN 'inbound'
                    ELSE 'outbound'
                END
                FROM outbound_calls c
                LEFT JOIN tenant_configs cfg ON cfg.tenant_id = c.tenant_id
                WHERE c.tenant_id = usage_events.tenant_id
                  AND c.conversation_id = usage_events.conversation_id
            ), channel)
            WHERE reference_key IS NOT NULL AND origin = 'phone'
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO usage_events (
                tenant_id, channel, origin, reference_key, conversation_id, agent_id, source,
                status, duration_seconds, started_at, completed_at,
                metadata_json, created_at, updated_at
            )
            SELECT c.tenant_id,
                   CASE
                       WHEN c.contact_id IS NOT NULL OR c.campaign_id IS NOT NULL THEN 'outbound'
                       WHEN c.agent_id = cfg.presentation_agent_id THEN 'presentation'
                       WHEN c.agent_id = cfg.inbound_agent_id THEN 'inbound'
                       ELSE 'outbound'
                   END,
                   'phone', 'call:' || c.id, c.conversation_id, c.agent_id, c.source,
                   CASE WHEN c.status = 'failed' THEN 'failed'
                        WHEN c.completed_at IS NOT NULL THEN 'completed'
                        ELSE 'started' END,
                   CASE WHEN c.completed_at IS NOT NULL
                        THEN MAX(0, CAST((julianday(c.completed_at) - julianday(c.created_at)) * 86400 AS INTEGER))
                        ELSE 0 END,
                   c.created_at, c.completed_at, NULL, c.created_at, c.updated_at
            FROM outbound_calls c
            LEFT JOIN tenant_configs cfg ON cfg.tenant_id = c.tenant_id
            """
        )
        historical_usage_rows = conn.execute(
            """
            SELECT u.id, c.transcript_json
            FROM usage_events u
            JOIN outbound_calls c
              ON c.tenant_id = u.tenant_id AND c.conversation_id = u.conversation_id
            WHERE u.origin = 'phone' AND u.metadata_json IS NULL
              AND u.reference_key LIKE 'call:%'
            """
        ).fetchall()
        for usage_id, transcript_json in historical_usage_rows:
            transcript_duration = 0
            try:
                transcript_entries = json.loads(transcript_json) if transcript_json else []
                transcript_duration = max(
                    (
                        int(entry.get("time_in_call_secs", 0))
                        for entry in transcript_entries
                        if isinstance(entry, dict)
                        and isinstance(entry.get("time_in_call_secs"), (int, float))
                    ),
                    default=0,
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                transcript_duration = 0
            conn.execute(
                "UPDATE usage_events SET duration_seconds = ? WHERE id = ?",
                (transcript_duration, usage_id),
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_areas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (tenant_id, name)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_modules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                area_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (tenant_id, area_id, name),
                FOREIGN KEY (area_id) REFERENCES knowledge_areas(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS knowledge_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL,
                source TEXT NOT NULL,
                module_id INTEGER,
                position INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (tenant_id, source),
                FOREIGN KEY (module_id) REFERENCES knowledge_modules(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_modules_area ON knowledge_modules (tenant_id, area_id, position)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_knowledge_documents_module ON knowledge_documents (tenant_id, module_id, position)")
        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_documents (
                tenant_id, source, module_id, position, created_at, updated_at
            )
            SELECT tenant_id, source, NULL, 0, MIN(created_at), ?
            FROM vector_chunks
            GROUP BY tenant_id, source
            """,
            (now,),
        )
        behaviors_count = conn.execute("SELECT COUNT(*) FROM bot_behaviors").fetchone()[0]
        if behaviors_count == 0:
            now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
            content = BEHAVIOR_PATH.read_text(encoding="utf-8").strip()
            conn.execute(
                """
                INSERT INTO bot_behaviors (name, content, is_active, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                ("Predefinito", content, now, now),
            )
        users_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if users_count == 0:
            conn.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, can_inbound, can_outbound,
                    can_presentation, is_active, created_at, updated_at
                ) VALUES (?, ?, 'admin', 1, 1, 1, 1, ?, ?)
                """,
                ("admin", hash_password(INITIAL_ADMIN_PASSWORD), now, now),
            )
        conn.execute("UPDATE users SET is_superadmin = 1, tenant_id = 1 WHERE username = 'admin'")
        conn.execute("DELETE FROM user_sessions WHERE expires_at <= ?", (int(time.time()),))
        config_count = conn.execute("SELECT COUNT(*) FROM elevenlabs_config").fetchone()[0]
        if config_count == 0:
            conn.execute(
                """
                INSERT INTO elevenlabs_config (
                    id, api_key, public_base_url, tool_webhook_secret,
                    post_call_webhook_secret, updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?)
                """,
                (
                    os.getenv("ELEVENLABS_API_KEY", "").strip(),
                    PUBLIC_BASE_URL,
                    secrets.token_urlsafe(32),
                    os.getenv("POST_CALL_WEBHOOK_SECRET", "").strip(),
                    now,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE elevenlabs_config
                SET tool_webhook_secret = ?
                WHERE id = 1 AND COALESCE(tool_webhook_secret, '') = ''
                """,
                (secrets.token_urlsafe(32),),
            )
            if PUBLIC_BASE_URL:
                conn.execute(
                    """
                    UPDATE elevenlabs_config
                    SET public_base_url = ?, updated_at = ?
                    WHERE id = 1 AND public_base_url != ?
                    """,
                    (PUBLIC_BASE_URL, now, PUBLIC_BASE_URL),
                )
        legacy_config = conn.execute(
            """
            SELECT COALESCE(api_key, ''), inbound_agent_id, outbound_agent_id,
                   presentation_agent_id, inbound_source, outbound_source,
                   presentation_source, COALESCE(public_base_url, ''),
                   COALESCE(tool_webhook_secret, ''),
                   COALESCE(post_call_webhook_secret, '')
            FROM elevenlabs_config WHERE id = 1
            """
        ).fetchone()
        if conn.execute("SELECT COUNT(*) FROM tenant_configs WHERE tenant_id = 1").fetchone()[0] == 0:
            conn.execute(
                """
                INSERT INTO tenant_configs (
                    tenant_id, api_key, inbound_agent_id, outbound_agent_id,
                    presentation_agent_id, inbound_source, outbound_source,
                    presentation_source, public_base_url, tool_webhook_secret,
                    post_call_webhook_secret, behavior, documentation, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    legacy_config[0] if legacy_config else "",
                    legacy_config[1] if legacy_config else None,
                    legacy_config[2] if legacy_config else None,
                    legacy_config[3] if legacy_config else None,
                    legacy_config[4] if legacy_config else None,
                    legacy_config[5] if legacy_config else None,
                    legacy_config[6] if legacy_config else None,
                    legacy_config[7] if legacy_config else PUBLIC_BASE_URL,
                    legacy_config[8] if legacy_config and legacy_config[8] else secrets.token_urlsafe(32),
                    legacy_config[9] if legacy_config else "",
                    BEHAVIOR_PATH.read_text(encoding="utf-8"),
                    DOCUMENTATION_PATH.read_text(encoding="utf-8"),
                    now,
                ),
            )
        agents_count = conn.execute("SELECT COUNT(*) FROM elevenlabs_agents").fetchone()[0]
        env_agent_id = os.getenv("ELEVENLABS_AGENT_ID", "").strip()
        if agents_count == 0 and env_agent_id:
            conn.execute(
                """
                INSERT INTO elevenlabs_agents (name, agent_id, is_active, created_at, updated_at)
                VALUES (?, ?, 1, ?, ?)
                """,
                ("Agente principale", env_agent_id, now, now),
            )
        conn.commit()


def row_to_auth_user(row: sqlite3.Row) -> AuthUser:
    is_superadmin = bool(row["is_superadmin"])
    is_admin = row["role"] == "admin" or is_superadmin
    return AuthUser(
        id=row["id"],
        username=row["username"],
        role="superadmin" if is_superadmin else row["role"],
        can_inbound=is_admin or bool(row["can_inbound"]),
        can_outbound=is_admin or bool(row["can_outbound"]),
        can_presentation=is_admin or bool(row["can_presentation"]),
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        tenant_id=row["tenant_id"],
        tenant_name=row["tenant_name"],
    )


def session_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def user_from_session(token: str | None, *, paghe: bool = False) -> AuthUser | None:
    if not token:
        return None
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT u.*, t.name AS tenant_name
            FROM user_sessions s
            JOIN users u ON u.id = s.user_id
            JOIN tenants t ON t.id = u.tenant_id
            WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1
              AND t.is_active = 1 AND u.is_paghe_guest = ?
              AND (? = 0 OR (u.tenant_id = 1 AND u.role = 'user' AND u.is_superadmin = 0))
            """,
            (session_token_hash(token), int(time.time()), int(paghe), int(paghe)),
        ).fetchone()
    return row_to_auth_user(row) if row else None


def request_user(request: Request) -> AuthUser:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Autenticazione richiesta")
    return user


def ensure_admin(user: AuthUser) -> None:
    if user.role not in {"admin", "superadmin"}:
        raise HTTPException(status_code=403, detail="Permessi amministratore richiesti")


def ensure_superadmin(user: AuthUser) -> None:
    if user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Permessi superadmin richiesti")


def api_error(request: Request, status_code: int, detail: str) -> JSONResponse:
    response = JSONResponse(status_code=status_code, content={"detail": detail})
    origin = request.headers.get("origin")
    if origin in DEV_ORIGINS:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    return response


def permission_denied(request: Request) -> JSONResponse:
    return api_error(request, 403, "Modulo non autorizzato")


@app.middleware("http")
async def authenticate_request(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path.rstrip("/") in {
        "/api/health",
        "/api/auth/login",
        "/api/create-vector-store",
    }:
        return await call_next(request)
    if (
        request.method == "POST" and path.rstrip("/") == "/api/commercial-access-requests"
    ) or (
        request.method == "GET" and path.startswith("/api/commercial-access-requests/status/")
    ):
        return await call_next(request)
    if request.method == "POST" and path == "/api/auth/paghe":
        return await call_next(request)
    if path.startswith("/api/tools/") or path.startswith("/api/webhooks/"):
        return await call_next(request)
    if not path.startswith("/api/"):
        return await call_next(request)

    paghe = request.headers.get("X-CP-Presentation") == "paghe"
    if paghe and not PAGHE_AUTO_LOGIN:
        return permission_denied(request)
    user = user_from_session(request.cookies.get(PAGHE_COOKIE if paghe else SESSION_COOKIE), paghe=paghe)
    if not user:
        return api_error(request, 401, "Autenticazione richiesta")
    request.state.paghe_guest = paghe
    request.state.user = user
    selected_tenant_id = user.tenant_id
    if user.role == "superadmin":
        requested_tenant = request.headers.get("X-Tenant-ID")
        if requested_tenant and requested_tenant.isdigit():
            with sqlite3.connect(DB_PATH) as conn:
                found = conn.execute(
                    "SELECT id FROM tenants WHERE id = ? AND is_active = 1",
                    (int(requested_tenant),),
                ).fetchone()
            if found:
                selected_tenant_id = found[0]
    request.state.tenant_id = selected_tenant_id
    tenant_token = CURRENT_TENANT_ID.set(selected_tenant_id)

    admin_only = (
        path.startswith("/api/users")
        or path.startswith("/api/elevenlabs/agents")
        or (
            path.startswith("/api/elevenlabs/config")
            and path != "/api/elevenlabs/config/source"
            and request.method != "GET"
        )
    )
    if admin_only and user.role not in {"admin", "superadmin"}:
        CURRENT_TENANT_ID.reset(tenant_token)
        return api_error(request, 403, "Permessi amministratore richiesti")

    if (
        path.startswith("/api/outbound-")
        or path == "/api/elevenlabs/phone-numbers"
    ) and not user.can_outbound:
        CURRENT_TENANT_ID.reset(tenant_token)
        return permission_denied(request)
    if path.startswith("/api/appointments") and not (user.can_inbound or user.can_outbound):
        CURRENT_TENANT_ID.reset(tenant_token)
        return permission_denied(request)
    if path in {"/api/elevenlabs/signed-url", "/api/elevenlabs/conversation-token"}:
        flow = request.query_params.get("flow")
        flow_allowed = {
            "centralino-entrata": user.can_inbound,
            "centralino-uscita": user.can_outbound,
            "presentazione": user.can_presentation,
        }
        if not flow or not flow_allowed.get(flow, False):
            CURRENT_TENANT_ID.reset(tenant_token)
            return permission_denied(request)

    try:
        if paghe:
            allowed = {
                ("GET", "/api/auth/me"), ("POST", "/api/auth/logout"),
                ("GET", "/api/knowledge-tree"), ("GET", "/api/elevenlabs/config"),
                ("GET", "/api/elevenlabs/signed-url"), ("GET", "/api/elevenlabs/conversation-token"),
                ("GET", "/api/vector-store/search"), ("GET", "/api/vector-store/overview"),
                ("POST", "/api/usage/sessions"),
            }
            if (request.method, path) not in allowed and not (
                request.method == "PUT" and re.fullmatch(r"/api/usage/sessions/\d+", path)
            ):
                return permission_denied(request)
            if path in {"/api/elevenlabs/signed-url", "/api/elevenlabs/conversation-token"}:
                agent_id = presentation_agent_id(get_elevenlabs_config_payload())
                if not agent_id or request.query_params.getlist("agent_id") != [agent_id]:
                    return permission_denied(request)
            if path in {"/api/vector-store/search", "/api/vector-store/overview"}:
                scopes = request.query_params.getlist("source")
                if len(scopes) != 1 or not paghe_scope_allowed(scopes[0]):
                    return permission_denied(request)
        return await call_next(request)
    finally:
        CURRENT_TENANT_ID.reset(tenant_token)


def row_to_bot_behavior(row: sqlite3.Row) -> BotBehavior:
    return BotBehavior(
        id=row["id"],
        name=row["name"],
        content=row["content"],
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def list_bot_behaviors() -> list[BotBehavior]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM bot_behaviors WHERE tenant_id = ?
            ORDER BY is_active DESC, updated_at DESC, id DESC
            """, (tenant_id(),)
        ).fetchall()

    return [row_to_bot_behavior(row) for row in rows]


def update_active_bot_behavior(content: str) -> None:
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        active_id = conn.execute(
            "SELECT id FROM bot_behaviors WHERE tenant_id = ? AND is_active = 1 ORDER BY id DESC LIMIT 1",
            (tenant_id(),),
        ).fetchone()
        if active_id:
            conn.execute(
                """
                UPDATE bot_behaviors
                SET content = ?, updated_at = ?
                WHERE id = ?
                """,
                (content, now, active_id[0]),
            )
        else:
            conn.execute(
                """
                INSERT INTO bot_behaviors (name, content, is_active, created_at, updated_at, tenant_id)
                VALUES (?, ?, 1, ?, ?, ?)
                """,
                ("Predefinito", content, now, now, tenant_id()),
            )
        conn.commit()


def row_to_elevenlabs_agent(row: sqlite3.Row) -> ElevenLabsAgent:
    return ElevenLabsAgent(
        id=row["id"],
        name=row["name"],
        agent_id=row["agent_id"],
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def list_elevenlabs_agents() -> list[ElevenLabsAgent]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM elevenlabs_agents WHERE tenant_id = ?
            ORDER BY is_active DESC, updated_at DESC, id DESC
            """, (tenant_id(),)
        ).fetchall()

    return [row_to_elevenlabs_agent(row) for row in rows]


def get_elevenlabs_config_payload() -> ElevenLabsConfig:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        config = conn.execute(
            "SELECT * FROM tenant_configs WHERE tenant_id = ?", (tenant_id(),)
        ).fetchone()

    api_key = config["api_key"] if config else ""
    agents = list_elevenlabs_agents()
    active_agent = next((agent for agent in agents if agent.is_active), None)
    return ElevenLabsConfig(
        api_key=api_key,
        agents=agents,
        active_agent_id=active_agent.agent_id if active_agent else None,
        inbound_agent_id=config["inbound_agent_id"] if config else None,
        outbound_agent_id=config["outbound_agent_id"] if config else None,
        presentation_agent_id=config["presentation_agent_id"] if config else None,
        inbound_source=config["inbound_source"] if config else None,
        outbound_source=config["outbound_source"] if config else None,
        presentation_source=config["presentation_source"] if config else None,
        public_base_url=config["public_base_url"] if config else "",
        tool_webhook_secret=config["tool_webhook_secret"] if config else "",
        post_call_webhook_secret=config["post_call_webhook_secret"] if config else "",
        configured=bool(api_key and agents),
    )


def get_elevenlabs_credentials(agent_id: str | None = None) -> tuple[str, str]:
    config = get_elevenlabs_config_payload()
    selected_agent_id = agent_id.strip() if agent_id else config.active_agent_id
    if not selected_agent_id:
        raise HTTPException(
            status_code=500,
            detail="Configura almeno un agent_id ElevenLabs",
        )
    if not config.api_key:
        raise HTTPException(
            status_code=500,
            detail="Configura ELEVENLABS_API_KEY nella pagina Configurazione",
        )

    configured_agent_ids = {agent.agent_id for agent in config.agents}
    if selected_agent_id not in configured_agent_ids:
        raise HTTPException(status_code=404, detail="Agent ID non trovato in configurazione")

    return config.api_key, selected_agent_id


def row_to_appointment(row: sqlite3.Row) -> Appointment:
    return Appointment(
        id=row["id"],
        customer_name=row["customer_name"],
        phone=row["phone"],
        date=row["date"],
        time=row["time"],
        notes=row["notes"],
        created_at=row["created_at"],
    )


def row_to_outbound_contact(row: sqlite3.Row) -> OutboundContact:
    return OutboundContact(
        id=row["id"],
        reference=row["reference"],
        phone=row["phone"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def row_to_outbound_call(row: sqlite3.Row) -> OutboundCall:
    return OutboundCall(
        id=row["id"],
        contact_id=row["contact_id"],
        reference=row["reference"],
        phone=row["phone"],
        agent_id=row["agent_id"],
        agent_phone_number_id=row["agent_phone_number_id"],
        source=row["source"],
        conversation_id=row["conversation_id"],
        call_sid=row["call_sid"],
        status=row["status"],
        transcript=row["transcript_text"] or "",
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
    )


def row_to_usage_event(row: sqlite3.Row) -> UsageEvent:
    return UsageEvent(
        id=row["id"],
        operator_username=row["operator_username"],
        channel=row["channel"],
        origin=row["origin"],
        conversation_id=row["conversation_id"],
        agent_id=row["agent_id"],
        source=row["source"],
        status=row["status"],
        duration_seconds=row["duration_seconds"] or 0,
        started_at=row["started_at"],
        completed_at=row["completed_at"],
    )


def parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.rstrip("Z"))
    except ValueError:
        return None


def elapsed_seconds(started_at: str, completed_at: str) -> int:
    started = parse_utc(started_at)
    completed = parse_utc(completed_at)
    if not started or not completed:
        return 0
    return max(0, int((completed - started).total_seconds()))


def webhook_duration_seconds(data: dict[str, Any], started_at: str, completed_at: str) -> int:
    metadata = data.get("metadata")
    if isinstance(metadata, dict):
        for key in ("call_duration_secs", "call_duration_seconds", "duration_seconds"):
            value = metadata.get(key)
            if isinstance(value, (int, float)):
                return max(0, int(value))
    return elapsed_seconds(started_at, completed_at)


def usage_channel_for_agent(agent_id: str) -> str:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        config = conn.execute(
            "SELECT inbound_agent_id, outbound_agent_id, presentation_agent_id FROM tenant_configs WHERE tenant_id = ?",
            (tenant_id(),),
        ).fetchone()
    if config:
        if agent_id == config["outbound_agent_id"]:
            return "outbound"
        if agent_id == config["presentation_agent_id"]:
            return "presentation"
    return "inbound"


def upsert_usage_event(
    conn: sqlite3.Connection,
    *,
    channel: str,
    origin: str,
    conversation_id: str | None,
    agent_id: str | None,
    source: str | None,
    operator_username: str | None,
    status: str,
    started_at: str,
    completed_at: str | None = None,
    duration_seconds: int = 0,
    metadata: dict[str, Any] | None = None,
) -> int:
    now = utc_now()
    existing = None
    if conversation_id:
        existing = conn.execute(
            "SELECT id, started_at, origin FROM usage_events WHERE tenant_id = ? AND conversation_id = ?",
            (tenant_id(), conversation_id),
        ).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE usage_events
            SET channel = ?, origin = ?, agent_id = COALESCE(?, agent_id),
                source = COALESCE(?, source),
                operator_username = COALESCE(?, operator_username),
                status = ?, duration_seconds = ?,
                completed_at = ?, metadata_json = COALESCE(?, metadata_json), updated_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (
                channel, existing["origin"], agent_id, source, operator_username,
                status, duration_seconds,
                completed_at, json.dumps(metadata, ensure_ascii=False) if metadata else None,
                now, existing["id"], tenant_id(),
            ),
        )
        return existing["id"]
    cursor = conn.execute(
        """
        INSERT INTO usage_events (
            tenant_id, channel, origin, conversation_id, agent_id, source, operator_username,
            status, duration_seconds, started_at, completed_at, metadata_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tenant_id(), channel, origin, conversation_id, agent_id, source, operator_username,
            status, duration_seconds, started_at, completed_at,
            json.dumps(metadata, ensure_ascii=False) if metadata else None, now, now,
        ),
    )
    return int(cursor.lastrowid)


def row_to_outbound_campaign_item(row: sqlite3.Row) -> OutboundCampaignItem:
    return OutboundCampaignItem(
        id=row["id"],
        position=row["position"],
        contact_id=row["contact_id"],
        reference=row["reference"],
        phone=row["phone"],
        status=row["status"],
        outbound_call_id=row["outbound_call_id"],
        conversation_id=row["conversation_id"],
        error=row["error"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
    )


def get_outbound_campaign(campaign_id: int) -> OutboundCampaign:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        campaign = conn.execute(
            "SELECT * FROM outbound_campaigns WHERE id = ? AND tenant_id = ?", (campaign_id, tenant_id())
        ).fetchone()
        if not campaign:
            raise HTTPException(status_code=404, detail="Campagna non trovata")
        items = conn.execute(
            """
            SELECT * FROM outbound_campaign_items
            WHERE campaign_id = ? AND tenant_id = ? ORDER BY position ASC
            """,
            (campaign_id, tenant_id()),
        ).fetchall()
    return OutboundCampaign(
        id=campaign["id"],
        status=campaign["status"],
        total_count=campaign["total_count"],
        completed_count=campaign["completed_count"],
        failed_count=campaign["failed_count"],
        agent_id=campaign["agent_id"],
        agent_phone_number_id=campaign["agent_phone_number_id"],
        source=campaign["source"],
        created_at=campaign["created_at"],
        started_at=campaign["started_at"],
        completed_at=campaign["completed_at"],
        items=[row_to_outbound_campaign_item(item) for item in items],
    )


def extract_pdf_text(contents: bytes) -> tuple[str, int]:
    try:
        reader = PdfReader(BytesIO(contents))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid PDF: {exc}") from exc

    page_texts: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot extract text from page {index}: {exc}",
            ) from exc

        cleaned = "\n".join(line.strip() for line in text.splitlines() if line.strip())
        if cleaned:
            page_texts.append(f"[Pagina {index}]\n{cleaned}")

    extracted = "\n\n".join(page_texts).strip()
    if not extracted:
        raise HTTPException(
            status_code=400,
            detail="No selectable text found in PDF. Scanned PDFs need OCR.",
        )

    return extracted, len(reader.pages)


def tokenize(text: str) -> list[str]:
    return [
        token
        for token in TOKEN_RE.findall(text.lower())
        if token not in STOPWORDS and not token.isdigit()
    ]


def embed_text(text: str) -> dict[str, float]:
    counts = Counter(tokenize(text))
    if not counts:
        return {}

    weighted = {token: 1.0 + math.log(count) for token, count in counts.items()}
    norm = math.sqrt(sum(weight * weight for weight in weighted.values()))
    if norm == 0:
        return {}

    return {token: weight / norm for token, weight in weighted.items()}


def chunk_text(text: str, max_chars: int = 1800, overlap: int = 220) -> list[str]:
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks: list[str] = []
    current = ""

    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if current:
                chunks.append(current.strip())
                current = ""
            start = 0
            while start < len(paragraph):
                chunks.append(paragraph[start : start + max_chars].strip())
                start += max_chars - overlap
            continue

        candidate = f"{current}\n\n{paragraph}".strip() if current else paragraph
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current.strip())
            current = paragraph

    if current:
        chunks.append(current.strip())

    return chunks


def index_vector_chunks(source: str, text: str, replace_source: bool = True) -> int:
    chunks = chunk_text(text)
    if not chunks:
        raise HTTPException(status_code=400, detail="No text chunks to index")

    created_at = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        if replace_source:
            conn.execute(
                "DELETE FROM vector_chunks WHERE source = ? AND tenant_id = ?",
                (source, tenant_id()),
            )

        inserted = 0
        for index, chunk in enumerate(chunks):
            vector = embed_text(chunk)
            if not vector:
                continue

            conn.execute(
                """
                INSERT INTO vector_chunks (source, chunk_index, text, vector_json, created_at, tenant_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    index,
                    chunk,
                    json.dumps(vector, ensure_ascii=False),
                    created_at,
                    tenant_id(),
                ),
            )
            inserted += 1

        conn.execute(
            """
            INSERT OR IGNORE INTO knowledge_documents (
                tenant_id, source, module_id, position, created_at, updated_at
            ) VALUES (
                ?, ?, NULL,
                COALESCE((SELECT MAX(position) + 1 FROM knowledge_documents WHERE tenant_id = ? AND module_id IS NULL), 0),
                ?, ?
            )
            """,
            (tenant_id(), source, tenant_id(), created_at, created_at),
        )

        conn.commit()

    if inserted == 0:
        raise HTTPException(status_code=400, detail="No indexable text found")

    return inserted


def search_vector_chunks(
    query: str,
    limit: int = 5,
    source: str | None = None,
) -> list[VectorSearchResult]:
    query_vector = embed_text(query)
    if not query_vector:
        return []

    sources = resolve_scope_sources(source)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if sources is not None:
            if not sources:
                return []
            placeholders = ",".join("?" for _ in sources)
            rows = conn.execute(
                f"""
                SELECT id, source, chunk_index, text, vector_json
                FROM vector_chunks
                WHERE source IN ({placeholders}) AND tenant_id = ?
                """,
                [*sources, tenant_id()],
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, source, chunk_index, text, vector_json FROM vector_chunks WHERE tenant_id = ?",
                (tenant_id(),),
            ).fetchall()

    scored: list[VectorSearchResult] = []
    query_terms = set(query_vector)
    for row in rows:
        vector = json.loads(row["vector_json"])
        overlap_terms = query_terms.intersection(vector)
        if not overlap_terms:
            continue

        score = sum(query_vector[term] * vector[term] for term in overlap_terms)
        if score <= 0:
            continue

        scored.append(
            VectorSearchResult(
                id=row["id"],
                source=row["source"],
                chunk_index=row["chunk_index"],
                score=round(score, 4),
                text=row["text"],
            )
        )

    scored.sort(key=lambda item: item.score, reverse=True)
    if sources is None or len(sources) < 2:
        return scored[:limit]

    diversified: list[VectorSearchResult] = []
    represented_sources: set[str] = set()
    for item in scored:
        if item.source in represented_sources:
            continue
        diversified.append(item)
        represented_sources.add(item.source)
        if len(diversified) == limit:
            return diversified

    selected_ids = {item.id for item in diversified}
    for item in scored:
        if item.id not in selected_ids:
            diversified.append(item)
        if len(diversified) == limit:
            break
    return diversified


def scope_overview_chunks(scope: str, limit: int = 24) -> list[VectorSearchResult]:
    sources = resolve_scope_sources(scope)
    if not sources:
        return []
    placeholders = ",".join("?" for _ in sources)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT id, source, chunk_index, text
            FROM vector_chunks
            WHERE tenant_id = ? AND source IN ({placeholders}) AND chunk_index = 0
            ORDER BY source COLLATE NOCASE
            LIMIT ?
            """,
            [tenant_id(), *sources, limit],
        ).fetchall()
    return [
        VectorSearchResult(
            id=row["id"],
            source=row["source"],
            chunk_index=row["chunk_index"],
            score=1.0,
            text=row["text"],
        )
        for row in rows
    ]


def get_vector_store_stats() -> VectorStoreStats:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        chunks = conn.execute("SELECT COUNT(*) FROM vector_chunks WHERE tenant_id = ?", (tenant_id(),)).fetchone()[0]
        sources = conn.execute(
            "SELECT COUNT(DISTINCT source) FROM vector_chunks WHERE tenant_id = ?", (tenant_id(),)
        ).fetchone()[0]

    return VectorStoreStats(chunks=chunks, sources=sources)


def list_vector_sources() -> list[VectorStoreSource]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT
                source,
                COUNT(*) AS chunks,
                SUM(LENGTH(text)) AS chars,
                MIN(id) AS first_id
            FROM vector_chunks
            WHERE tenant_id = ?
            GROUP BY source
            ORDER BY source ASC
            """, (tenant_id(),)
        ).fetchall()

        sources: list[VectorStoreSource] = []
        for row in rows:
            preview_row = conn.execute(
                "SELECT text FROM vector_chunks WHERE id = ? AND tenant_id = ?",
                (row["first_id"], tenant_id()),
            ).fetchone()
            preview = (preview_row["text"] if preview_row else "").strip()
            sources.append(
                VectorStoreSource(
                    source=row["source"],
                    chunks=row["chunks"],
                    chars=row["chars"] or 0,
                    preview=preview[:700],
                )
            )

    return sources


def knowledge_document_from_row(row: sqlite3.Row) -> KnowledgeDocument:
    return KnowledgeDocument(
        id=row["id"],
        source=row["source"],
        chunks=row["chunks"] or 0,
        chars=row["chars"] or 0,
        preview=(row["preview"] or "")[:700],
        position=row["position"],
        module_id=row["module_id"],
    )


def get_knowledge_tree() -> KnowledgeTree:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        area_rows = conn.execute(
            "SELECT * FROM knowledge_areas WHERE tenant_id = ? ORDER BY position, id",
            (tenant_id(),),
        ).fetchall()
        module_rows = conn.execute(
            "SELECT * FROM knowledge_modules WHERE tenant_id = ? ORDER BY position, id",
            (tenant_id(),),
        ).fetchall()
        document_rows = conn.execute(
            """
            SELECT d.id, d.source, d.module_id, d.position,
                   COUNT(v.id) AS chunks, COALESCE(SUM(LENGTH(v.text)), 0) AS chars,
                   (SELECT text FROM vector_chunks first
                    WHERE first.tenant_id = d.tenant_id AND first.source = d.source
                    ORDER BY first.chunk_index LIMIT 1) AS preview
            FROM knowledge_documents d
            LEFT JOIN vector_chunks v
              ON v.tenant_id = d.tenant_id AND v.source = d.source
            WHERE d.tenant_id = ?
            GROUP BY d.id
            ORDER BY d.position, d.id
            """,
            (tenant_id(),),
        ).fetchall()

    documents_by_module: dict[int, list[KnowledgeDocument]] = {}
    unassigned: list[KnowledgeDocument] = []
    for row in document_rows:
        document = knowledge_document_from_row(row)
        if document.module_id is None:
            unassigned.append(document)
        else:
            documents_by_module.setdefault(document.module_id, []).append(document)
    modules_by_area: dict[int, list[KnowledgeModule]] = {}
    for row in module_rows:
        module = KnowledgeModule(
            id=row["id"], area_id=row["area_id"], name=row["name"],
            position=row["position"], documents=documents_by_module.get(row["id"], []),
        )
        modules_by_area.setdefault(module.area_id, []).append(module)
    return KnowledgeTree(
        areas=[
            KnowledgeArea(
                id=row["id"], name=row["name"], position=row["position"],
                modules=modules_by_area.get(row["id"], []),
            )
            for row in area_rows
        ],
        unassigned_documents=unassigned,
    )


def paghe_knowledge_tree() -> KnowledgeTree:
    tree = get_knowledge_tree()
    return KnowledgeTree(
        areas=[area for area in tree.areas if area.name.strip().casefold() in {"paghe", "note cliente e circolari"}],
        unassigned_documents=[],
    )


def presentation_agent_id(config: ElevenLabsConfig) -> str | None:
    return config.presentation_agent_id or next(
        (agent.agent_id for agent in config.agents if "present" in agent.name.lower()),
        config.agents[0].agent_id if config.agents else None,
    )


def paghe_scope_allowed(scope: str | None) -> bool:
    if not scope:
        return False
    for area in paghe_knowledge_tree().areas:
        if scope == f"area:{area.id}":
            return True
        for module in area.modules:
            if scope == f"module:{module.id}" or any(
                scope == f"document:{doc.id}" for doc in module.documents
            ):
                return True
    return False


def resolve_scope_sources(scope: str | None) -> list[str] | None:
    normalized = scope.strip() if scope else ""
    if not normalized:
        return None
    with sqlite3.connect(DB_PATH) as conn:
        if normalized.startswith("area:") and normalized[5:].isdigit():
            rows = conn.execute(
                """
                SELECT d.source FROM knowledge_documents d
                JOIN knowledge_modules m ON m.id = d.module_id
                WHERE m.area_id = ? AND d.tenant_id = ? AND m.tenant_id = ?
                """,
                (int(normalized[5:]), tenant_id(), tenant_id()),
            ).fetchall()
        elif normalized.startswith("module:") and normalized[7:].isdigit():
            rows = conn.execute(
                "SELECT source FROM knowledge_documents WHERE module_id = ? AND tenant_id = ?",
                (int(normalized[7:]), tenant_id()),
            ).fetchall()
        elif normalized.startswith("document:") and normalized[9:].isdigit():
            rows = conn.execute(
                "SELECT source FROM knowledge_documents WHERE id = ? AND tenant_id = ?",
                (int(normalized[9:]), tenant_id()),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT source FROM vector_chunks WHERE source = ? AND tenant_id = ?",
                (normalized, tenant_id()),
            ).fetchall()
    return [row[0] for row in rows]


def utc_now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def normalize_public_url(value: str) -> str:
    value = value.strip().rstrip("/")
    if value and not value.startswith("https://"):
        raise HTTPException(
            status_code=400,
            detail="L'URL pubblico deve iniziare con https://",
        )
    return value


def ensure_known_source(source: str | None) -> str | None:
    normalized = source.strip() if source else None
    if not normalized:
        return None

    if not resolve_scope_sources(normalized):
        raise HTTPException(status_code=400, detail="Fonte PDF non trovata")
    return normalized


def require_tool_secret(provided_secret: str | None) -> None:
    if provided_secret:
        ensure_storage()
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                "SELECT tenant_id, tool_webhook_secret FROM tenant_configs"
            ).fetchall()
        for configured_tenant_id, configured_secret in rows:
            if configured_secret and hmac.compare_digest(provided_secret, configured_secret):
                CURRENT_TENANT_ID.set(configured_tenant_id)
                return
    raise HTTPException(status_code=401, detail="Webhook tool non autorizzato")


def require_vector_store_api_token(authorization: str | None) -> None:
    if not VECTOR_STORE_API_TOKEN:
        raise HTTPException(status_code=503, detail="API vector store non configurata")
    scheme, _, provided_token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not provided_token or not hmac.compare_digest(
        provided_token,
        VECTOR_STORE_API_TOKEN,
    ):
        raise HTTPException(status_code=401, detail="Token non valido o mancante")


def resolve_external_tenant(identifier: str) -> sqlite3.Row:
    normalized = identifier.strip()
    if not normalized:
        raise HTTPException(status_code=400, detail="Tenant obbligatorio")
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT id, name, slug FROM tenants
            WHERE is_active = 1 AND (CAST(id AS TEXT) = ? OR slug = ? COLLATE NOCASE)
            """,
            (normalized, normalized),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Tenant attivo non trovato")
    return row


def resolve_tool_source(
    conversation_id: str | None,
    agent_id: str | None,
    requested_source: str | None,
) -> str | None:
    if requested_source:
        return ensure_known_source(requested_source)

    if conversation_id:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT source FROM outbound_calls WHERE conversation_id = ? AND tenant_id = ?",
                (conversation_id, tenant_id()),
            ).fetchone()
            if not row or not row[0]:
                row = conn.execute(
                    "SELECT source FROM usage_events WHERE conversation_id = ? AND tenant_id = ?",
                    (conversation_id, tenant_id()),
                ).fetchone()
        if row and row[0]:
            return row[0]

    if not agent_id:
        return None

    config = get_elevenlabs_config_payload()
    agent_source_pairs = (
        (config.inbound_agent_id, config.inbound_source),
        (config.outbound_agent_id, config.outbound_source),
        (config.presentation_agent_id, config.presentation_source),
    )
    for configured_agent_id, source in agent_source_pairs:
        if configured_agent_id == agent_id:
            if configured_agent_id == config.presentation_agent_id:
                return None
            return source
    return None


def verify_elevenlabs_signature(
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> None:
    if not secret:
        raise HTTPException(status_code=503, detail="Webhook post-call non configurato")
    if not signature_header:
        raise HTTPException(status_code=401, detail="Firma ElevenLabs mancante")

    try:
        values = dict(
            part.split("=", 1) for part in signature_header.split(",") if "=" in part
        )
        timestamp = values["t"]
        signature = values["v0"]
        if abs(time.time() - int(timestamp)) > 30 * 60:
            raise ValueError("Firma scaduta")
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Firma ElevenLabs non valida") from exc

    expected = hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("utf-8") + b"." + raw_body,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="Firma ElevenLabs non valida")


def transcript_to_text(transcript: Any) -> str:
    if not isinstance(transcript, list):
        return ""

    lines: list[str] = []
    for entry in transcript:
        if not isinstance(entry, dict):
            continue
        message = entry.get("message")
        if not isinstance(message, str) or not message.strip():
            continue
        role = entry.get("role")
        label = "Agente" if role in {"agent", "ai"} else "Utente"
        lines.append(f"{label}: {message.strip()}")
    return "\n\n".join(lines)


@app.post("/api/auth/login", response_model=AuthUser)
def login(payload: LoginIn, response: Response) -> AuthUser:
    ensure_storage()
    username = payload.username.strip().lower()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT u.*, t.name AS tenant_name FROM users u JOIN tenants t ON t.id = u.tenant_id WHERE u.username = ? AND t.is_active = 1",
            (username,),
        ).fetchone()
        if not row or row["is_paghe_guest"] or not row["is_active"] or not verify_password(payload.password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Credenziali non valide")
        token = secrets.token_urlsafe(48)
        conn.execute(
            """
            INSERT INTO user_sessions (token_hash, user_id, expires_at, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (
                session_token_hash(token),
                row["id"],
                int(time.time()) + SESSION_TTL_SECONDS,
                utc_now(),
            ),
        )
        conn.commit()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE,
        path="/",
    )
    return row_to_auth_user(row)


class PagheLoginIn(BaseModel):
    username: str = Field(min_length=3, max_length=80)


@app.post("/api/auth/paghe", response_model=AuthUser)
def paghe_login(payload: PagheLoginIn, response: Response) -> AuthUser:
    if not PAGHE_AUTO_LOGIN:
        raise HTTPException(status_code=404, detail="Accesso Paghe Web non abilitato")
    username = payload.username.strip().lower()
    if not re.fullmatch(r"[a-z0-9._@+-]{3,80}", username):
        raise HTTPException(status_code=400, detail="Username Paghe Web non valido")
    ensure_storage()
    now = utc_now()
    token = secrets.token_urlsafe(48)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT INTO users (username, password_hash, role, can_presentation, is_paghe_guest,
                               created_at, updated_at, tenant_id)
            SELECT ?, '!paghe', 'user', 1, 1, ?, ?, id
            FROM tenants WHERE id = 1 AND is_active = 1
            ON CONFLICT(username) DO NOTHING
            """,
            (username, now, now),
        )
        row = conn.execute(
            """
            SELECT u.*, t.name AS tenant_name FROM users u JOIN tenants t ON t.id = u.tenant_id
            WHERE u.username = ? AND u.tenant_id = 1 AND u.is_paghe_guest = 1
              AND u.role = 'user' AND u.is_superadmin = 0 AND u.is_active = 1 AND t.is_active = 1
            """,
            (username,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=403, detail="Utente non disponibile per Paghe Web")
        conn.execute(
            "DELETE FROM user_sessions WHERE user_id = ? AND expires_at <= ?",
            (row["id"], int(time.time())),
        )
        conn.execute(
            "INSERT INTO user_sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (session_token_hash(token), row["id"], int(time.time()) + PAGHE_TTL, now),
        )
    response.set_cookie(
        PAGHE_COOKIE, token, max_age=PAGHE_TTL, httponly=True,
        secure=COOKIE_SECURE, samesite=COOKIE_SAMESITE, path="/api",
    )
    return row_to_auth_user(row)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response) -> dict[str, bool]:
    paghe = request.state.paghe_guest
    cookie = PAGHE_COOKIE if paghe else SESSION_COOKIE
    token = request.cookies.get(cookie)
    if token:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM user_sessions WHERE token_hash = ?", (session_token_hash(token),))
            conn.commit()
    response.delete_cookie(cookie, path="/api" if paghe else "/", secure=COOKIE_SECURE, samesite=COOKIE_SAMESITE)
    return {"ok": True}


@app.get("/api/auth/me", response_model=AuthUser)
def get_current_user(request: Request) -> AuthUser:
    return request_user(request)


@app.put("/api/auth/password")
def change_password(payload: PasswordChangeIn, request: Request) -> dict[str, bool]:
    user = request_user(request)
    token = request.cookies.get(SESSION_COOKIE, "")
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user.id,)).fetchone()
        if not row or not verify_password(payload.current_password, row[0]):
            raise HTTPException(status_code=400, detail="Password attuale non corretta")
        conn.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (hash_password(payload.new_password), utc_now(), user.id),
        )
        conn.execute(
            "DELETE FROM user_sessions WHERE user_id = ? AND token_hash <> ?",
            (user.id, session_token_hash(token)),
        )
        conn.commit()
    return {"ok": True}


@app.post("/api/usage/sessions", response_model=UsageEvent)
def start_usage_session(payload: UsageSessionIn, request: Request) -> UsageEvent:
    user = request_user(request)
    paghe = request.state.paghe_guest
    if paghe and (
        payload.channel != "presentation" or payload.origin != "web"
        or payload.agent_id != presentation_agent_id(get_elevenlabs_config_payload())
        or not paghe_scope_allowed(payload.source)
    ):
        raise HTTPException(status_code=403, detail="Sessione Paghe non valida")
    channel_allowed = {
        "inbound": user.can_inbound,
        "outbound": user.can_outbound,
        "presentation": user.can_presentation,
    }
    if not channel_allowed[payload.channel]:
        raise HTTPException(status_code=403, detail="Permesso modulo mancante")
    now = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        event_id = upsert_usage_event(
            conn,
            channel=payload.channel,
            origin=payload.origin,
            conversation_id=None if paghe else payload.conversation_id,
            agent_id=payload.agent_id,
            source=payload.source,
            operator_username=user.username,
            metadata={"origin": "paghe_web", "identity_verified": False} if paghe else None,
            status="started",
            started_at=now,
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM usage_events WHERE id = ? AND tenant_id = ?",
            (event_id, tenant_id()),
        ).fetchone()
    return row_to_usage_event(row)


@app.put("/api/usage/sessions/{event_id}", response_model=UsageEvent)
def finish_usage_session(event_id: int, payload: UsageSessionFinishIn, request: Request) -> UsageEvent:
    user = request_user(request)
    now = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM usage_events WHERE id = ? AND tenant_id = ?",
            (event_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Sessione di utilizzo non trovata")
        if request.state.paghe_guest and (
            row["operator_username"] != user.username
            or row["conversation_id"] is not None or row["channel"] != "presentation"
        ):
            raise HTTPException(status_code=404, detail="Sessione di utilizzo non trovata")
        duration = elapsed_seconds(row["started_at"], now)
        conn.execute(
            """
            UPDATE usage_events
            SET status = ?, duration_seconds = ?, completed_at = ?, updated_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (payload.status, duration, now, now, event_id, tenant_id()),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM usage_events WHERE id = ? AND tenant_id = ?",
            (event_id, tenant_id()),
        ).fetchone()
    return row_to_usage_event(updated)


@app.get("/api/usage", response_model=UsageReport)
def usage_report(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=5, le=100),
    channel: str | None = Query(default=None, pattern="^(inbound|outbound|presentation)$"),
) -> UsageReport:
    ensure_admin(request_user(request))
    cutoff = (datetime.utcnow() - timedelta(days=days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM usage_events
            WHERE tenant_id = ? AND started_at >= ?
            ORDER BY started_at DESC, id DESC
            """,
            (tenant_id(), cutoff),
        ).fetchall()

    channel_rows: dict[str, list[sqlite3.Row]] = {
        "inbound": [], "outbound": [], "presentation": []
    }
    daily_counts: dict[str, dict[str, int]] = {}
    for row in rows:
        if row["channel"] not in channel_rows:
            continue
        channel_rows[row["channel"]].append(row)
        day = row["started_at"][:10]
        daily_counts.setdefault(day, {"inbound": 0, "outbound": 0, "presentation": 0})
        daily_counts[day][row["channel"]] += 1

    channels: list[UsageChannelStats] = []
    for name in ("inbound", "outbound", "presentation"):
        values = channel_rows[name]
        duration = sum(int(row["duration_seconds"] or 0) for row in values)
        completed = sum(1 for row in values if row["status"] == "completed")
        failed = sum(1 for row in values if row["status"] in {"failed", "cancelled"})
        finished = completed + failed
        channels.append(UsageChannelStats(
            channel=name,
            sessions=len(values),
            completed=completed,
            failed=failed,
            duration_seconds=duration,
            average_duration_seconds=round(duration / finished) if finished else 0,
        ))

    daily: list[UsageDailyStats] = []
    first_day = datetime.utcnow().date() - timedelta(days=days - 1)
    for offset in range(days):
        date = (first_day + timedelta(days=offset)).isoformat()
        daily.append(UsageDailyStats(date=date, **daily_counts.get(date, {})))

    filtered = [row for row in rows if channel is None or row["channel"] == channel]
    total = len(filtered)
    pages = max(1, math.ceil(total / page_size))
    safe_page = min(page, pages)
    start = (safe_page - 1) * page_size
    with sqlite3.connect(DB_PATH) as conn:
        tenant_row = conn.execute("SELECT name FROM tenants WHERE id = ?", (tenant_id(),)).fetchone()
    return UsageReport(
        tenant_id=tenant_id(),
        tenant_name=tenant_row[0] if tenant_row else "Tenant",
        days=days,
        channels=channels,
        daily=daily,
        events=[row_to_usage_event(row) for row in filtered[start:start + page_size]],
        total=total,
        page=safe_page,
        page_size=page_size,
        pages=pages,
    )


def principal_tenant_id() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id FROM tenants WHERE slug = 'principale' COLLATE NOCASE AND is_active = 1"
        ).fetchone()
    if not row:
        raise HTTPException(status_code=503, detail="Tenant principale non disponibile")
    return int(row[0])


def commercial_request_from_row(row: sqlite3.Row) -> CommercialAccessRequest:
    return CommercialAccessRequest(
        id=row["id"],
        username=row["username"],
        status=row["status"],
        created_at=row["created_at"],
        reviewed_at=row["reviewed_at"],
        reviewed_by=row["reviewed_by_username"],
    )


@app.post("/api/commercial-access-requests", response_model=CommercialAccessRequestCreated)
def request_commercial_access(payload: CommercialAccessRequestIn) -> CommercialAccessRequestCreated:
    ensure_storage()
    username = normalize_username(payload.username)
    target_tenant_id = principal_tenant_id()
    status_token = secrets.token_urlsafe(32)
    status_token_hash = hashlib.sha256(status_token.encode("utf-8")).hexdigest()
    now = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        existing_user = conn.execute(
            "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE",
            (username,),
        ).fetchone()
        if existing_user:
            raise HTTPException(status_code=409, detail="Username gia in uso")
        pending = conn.execute(
            """
            SELECT 1 FROM commercial_access_requests
            WHERE username = ? COLLATE NOCASE AND tenant_id = ? AND status = 'pending'
            """,
            (username, target_tenant_id),
        ).fetchone()
        if pending:
            raise HTTPException(status_code=409, detail="Esiste gia una richiesta in attesa per questo username")
        cursor = conn.execute(
            """
            INSERT INTO commercial_access_requests (
                tenant_id, username, password_hash, status_token_hash, status, created_at
            ) VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (target_tenant_id, username, hash_password(payload.password), status_token_hash, now),
        )
        conn.commit()
    return CommercialAccessRequestCreated(
        id=int(cursor.lastrowid),
        username=username,
        status="pending",
        status_token=status_token,
        created_at=now,
    )


@app.get(
    "/api/commercial-access-requests/status/{status_token}",
    response_model=CommercialAccessRequestStatus,
)
def commercial_access_status(status_token: str) -> CommercialAccessRequestStatus:
    ensure_storage()
    token_hash = hashlib.sha256(status_token.encode("utf-8")).hexdigest()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT username, status, reviewed_at
            FROM commercial_access_requests WHERE status_token_hash = ?
            """,
            (token_hash,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Richiesta non trovata")
    return CommercialAccessRequestStatus(**dict(row))


@app.get("/api/commercial-access-requests", response_model=list[CommercialAccessRequest])
def list_commercial_access_requests(request: Request) -> list[CommercialAccessRequest]:
    ensure_superadmin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT r.*, u.username AS reviewed_by_username
            FROM commercial_access_requests r
            LEFT JOIN users u ON u.id = r.reviewed_by
            WHERE r.tenant_id = ?
            ORDER BY CASE r.status WHEN 'pending' THEN 0 ELSE 1 END, r.created_at DESC
            LIMIT 200
            """,
            (principal_tenant_id(),),
        ).fetchall()
    return [commercial_request_from_row(row) for row in rows]


@app.post(
    "/api/commercial-access-requests/{request_id}/approve",
    response_model=CommercialAccessRequest,
)
def approve_commercial_access(request_id: int, request: Request) -> CommercialAccessRequest:
    actor = request_user(request)
    ensure_superadmin(actor)
    target_tenant_id = principal_tenant_id()
    now = utc_now()
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            access_request = conn.execute(
                """
                SELECT * FROM commercial_access_requests
                WHERE id = ? AND tenant_id = ? AND status = 'pending'
                """,
                (request_id, target_tenant_id),
            ).fetchone()
            if not access_request:
                raise HTTPException(status_code=404, detail="Richiesta pendente non trovata")
            conn.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, can_inbound, can_outbound,
                    can_presentation, is_active, created_at, updated_at, tenant_id
                ) VALUES (?, ?, 'user', 0, 0, 1, 1, ?, ?, ?)
                """,
                (access_request["username"], access_request["password_hash"], now, now, target_tenant_id),
            )
            conn.execute(
                """
                UPDATE commercial_access_requests
                SET status = 'approved', reviewed_at = ?, reviewed_by = ? WHERE id = ?
                """,
                (now, actor.id, request_id),
            )
            row = conn.execute(
                """
                SELECT r.*, u.username AS reviewed_by_username
                FROM commercial_access_requests r
                LEFT JOIN users u ON u.id = r.reviewed_by WHERE r.id = ?
                """,
                (request_id,),
            ).fetchone()
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Username gia in uso") from exc
    return commercial_request_from_row(row)


@app.post(
    "/api/commercial-access-requests/{request_id}/reject",
    response_model=CommercialAccessRequest,
)
def reject_commercial_access(request_id: int, request: Request) -> CommercialAccessRequest:
    actor = request_user(request)
    ensure_superadmin(actor)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            UPDATE commercial_access_requests
            SET status = 'rejected', reviewed_at = ?, reviewed_by = ?
            WHERE id = ? AND tenant_id = ? AND status = 'pending'
            """,
            (utc_now(), actor.id, request_id, principal_tenant_id()),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Richiesta pendente non trovata")
        row = conn.execute(
            """
            SELECT r.*, u.username AS reviewed_by_username
            FROM commercial_access_requests r
            LEFT JOIN users u ON u.id = r.reviewed_by WHERE r.id = ?
            """,
            (request_id,),
        ).fetchone()
        conn.commit()
    return commercial_request_from_row(row)


@app.get("/api/users", response_model=list[AuthUser])
def list_users(request: Request) -> list[AuthUser]:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT u.*, t.name AS tenant_name FROM users u JOIN tenants t ON t.id = u.tenant_id WHERE u.tenant_id = ? AND u.is_superadmin = 0 ORDER BY role, username",
            (tenant_id(),),
        ).fetchall()
    return [row_to_auth_user(row) for row in rows]


@app.post("/api/users", response_model=AuthUser)
def create_user(payload: UserCreateIn, request: Request) -> AuthUser:
    ensure_admin(request_user(request))
    username = normalize_username(payload.username)
    if payload.role == "user" and not (
        payload.can_inbound or payload.can_outbound or payload.can_presentation
    ):
        raise HTTPException(status_code=400, detail="Assegna almeno un modulo all'utente")
    now = utc_now()
    permissions = (True, True, True) if payload.role == "admin" else (
        payload.can_inbound,
        payload.can_outbound,
        payload.can_presentation,
    )
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, can_inbound, can_outbound,
                    can_presentation, is_active, created_at, updated_at, tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    username,
                    hash_password(payload.password),
                    payload.role,
                    *permissions,
                    now,
                    now,
                    tenant_id(),
                ),
            )
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT u.*, t.name AS tenant_name FROM users u JOIN tenants t ON t.id = u.tenant_id WHERE u.id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Username già esistente") from exc
    return row_to_auth_user(row)


@app.put("/api/users/{user_id}", response_model=AuthUser)
def update_user(user_id: int, payload: UserUpdateIn, request: Request) -> AuthUser:
    actor = request_user(request)
    ensure_admin(actor)
    username = normalize_username(payload.username)
    if actor.id == user_id and (payload.role != "admin" or not payload.is_active):
        raise HTTPException(status_code=400, detail="Non puoi rimuovere il tuo accesso amministratore")
    if payload.role == "user" and not (
        payload.can_inbound or payload.can_outbound or payload.can_presentation
    ):
        raise HTTPException(status_code=400, detail="Assegna almeno un modulo all'utente")
    permissions = (True, True, True) if payload.role == "admin" else (
        payload.can_inbound,
        payload.can_outbound,
        payload.can_presentation,
    )
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                """
                UPDATE users
                SET username = ?, role = ?, can_inbound = ?, can_outbound = ?,
                    can_presentation = ?, is_active = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ? AND is_superadmin = 0
                """,
                (username, payload.role, *permissions, payload.is_active, utc_now(), user_id, tenant_id()),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Utente non trovato")
            if not payload.is_active:
                conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT u.*, t.name AS tenant_name FROM users u JOIN tenants t ON t.id = u.tenant_id WHERE u.id = ?",
                (user_id,),
            ).fetchone()
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Username già esistente") from exc
    return row_to_auth_user(row)


@app.put("/api/users/{user_id}/password")
def reset_user_password(
    user_id: int,
    payload: AdminPasswordResetIn,
    request: Request,
) -> dict[str, bool]:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ? AND tenant_id = ? AND is_superadmin = 0",
            (hash_password(payload.password), utc_now(), user_id, tenant_id()),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Utente non trovato")
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        conn.commit()
    return {"ok": True}


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int, request: Request) -> dict[str, bool]:
    actor = request_user(request)
    ensure_admin(actor)
    if actor.id == user_id:
        raise HTTPException(status_code=400, detail="Non puoi eliminare il tuo account")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        cursor = conn.execute(
            "DELETE FROM users WHERE id = ? AND tenant_id = ? AND is_superadmin = 0",
            (user_id, tenant_id()),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Utente non trovato")
        conn.commit()
    return {"ok": True}


def row_to_tenant(row: sqlite3.Row) -> Tenant:
    return Tenant(
        id=row["id"],
        name=row["name"],
        slug=row["slug"],
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


@app.get("/api/tenants", response_model=list[Tenant])
def list_tenants(request: Request) -> list[Tenant]:
    ensure_superadmin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tenants ORDER BY name COLLATE NOCASE").fetchall()
    return [row_to_tenant(row) for row in rows]


@app.post("/api/tenants", response_model=Tenant)
def create_tenant(payload: TenantIn, request: Request) -> Tenant:
    ensure_superadmin(request_user(request))
    name = payload.name.strip()
    slug = normalize_tenant_slug(payload.slug)
    now = utc_now()
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "INSERT INTO tenants (name, slug, is_active, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                (name, slug, now, now),
            )
            new_tenant_id = cursor.lastrowid
            conn.execute(
                """
                INSERT INTO tenant_configs (
                    tenant_id, public_base_url, tool_webhook_secret, behavior,
                    documentation, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    new_tenant_id,
                    PUBLIC_BASE_URL,
                    secrets.token_urlsafe(32),
                    "Rispondi in italiano, in modo naturale, breve e professionale.",
                    "",
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO bot_behaviors (name, content, is_active, created_at, updated_at, tenant_id)
                VALUES ('Predefinito', ?, 1, ?, ?, ?)
                """,
                ("Rispondi in italiano, in modo naturale, breve e professionale.", now, now, new_tenant_id),
            )
            row = conn.execute("SELECT * FROM tenants WHERE id = ?", (new_tenant_id,)).fetchone()
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Slug tenant gia esistente") from exc
    return row_to_tenant(row)


@app.put("/api/tenants/{target_tenant_id}", response_model=Tenant)
def update_tenant(target_tenant_id: int, payload: TenantIn, request: Request) -> Tenant:
    ensure_superadmin(request_user(request))
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "UPDATE tenants SET name = ?, slug = ?, updated_at = ? WHERE id = ?",
                (payload.name.strip(), normalize_tenant_slug(payload.slug), utc_now(), target_tenant_id),
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Tenant non trovato")
            row = conn.execute("SELECT * FROM tenants WHERE id = ?", (target_tenant_id,)).fetchone()
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Slug tenant gia esistente") from exc
    return row_to_tenant(row)


@app.delete("/api/tenants/{target_tenant_id}")
def deactivate_tenant(target_tenant_id: int, request: Request) -> dict[str, bool]:
    actor = request_user(request)
    ensure_superadmin(actor)
    if target_tenant_id == actor.tenant_id:
        raise HTTPException(status_code=400, detail="Non puoi disattivare il tenant del superadmin")
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "UPDATE tenants SET is_active = 0, updated_at = ? WHERE id = ?",
            (utc_now(), target_tenant_id),
        )
        conn.execute("DELETE FROM user_sessions WHERE user_id IN (SELECT id FROM users WHERE tenant_id = ?)", (target_tenant_id,))
        conn.commit()
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Tenant non trovato")
    return {"ok": True}


@app.on_event("startup")
def on_startup() -> None:
    ensure_storage()


@app.get("/api/health")
def health() -> dict[str, Any]:
    config = get_elevenlabs_config_payload()
    return {
        "ok": True,
        "agent_configured": bool(config.agents),
        "signed_url_available": config.configured,
    }


@app.get("/api/knowledge")
def get_knowledge() -> KnowledgePayload:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT behavior, documentation FROM tenant_configs WHERE tenant_id = ?",
            (tenant_id(),),
        ).fetchone()
    return KnowledgePayload(behavior=row[0] if row else "", documentation=row[1] if row else "")


@app.put("/api/knowledge")
def save_knowledge(payload: KnowledgePayload) -> KnowledgePayload:
    ensure_storage()
    behavior = payload.behavior.strip()
    documentation = payload.documentation.strip()
    update_active_bot_behavior(behavior)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE tenant_configs SET behavior = ?, documentation = ?, updated_at = ? WHERE tenant_id = ?",
            (behavior, documentation, utc_now(), tenant_id()),
        )
        conn.commit()
    return KnowledgePayload(behavior=behavior, documentation=documentation)


@app.put("/api/knowledge/documentation", response_model=KnowledgePayload)
def save_documentation(payload: DocumentationPayload) -> KnowledgePayload:
    ensure_storage()
    documentation = payload.documentation.strip()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE tenant_configs SET documentation = ?, updated_at = ? WHERE tenant_id = ?",
            (documentation, utc_now(), tenant_id()),
        )
        behavior = conn.execute(
            "SELECT behavior FROM tenant_configs WHERE tenant_id = ?", (tenant_id(),)
        ).fetchone()[0]
        conn.commit()
    return KnowledgePayload(behavior=behavior, documentation=documentation)


@app.get("/api/behaviors", response_model=list[BotBehavior])
def get_bot_behaviors() -> list[BotBehavior]:
    return list_bot_behaviors()


@app.post("/api/behaviors", response_model=BotBehavior)
def create_bot_behavior(payload: BotBehaviorIn) -> BotBehavior:
    ensure_storage()
    name = payload.name.strip()
    content = payload.content.strip()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE bot_behaviors SET is_active = 0 WHERE tenant_id = ?", (tenant_id(),))
        cursor = conn.execute(
            """
            INSERT INTO bot_behaviors (name, content, is_active, created_at, updated_at, tenant_id)
            VALUES (?, ?, 1, ?, ?, ?)
            """,
            (name, content, now, now, tenant_id()),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM bot_behaviors WHERE id = ? AND tenant_id = ?",
            (cursor.lastrowid, tenant_id()),
        ).fetchone()

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE tenant_configs SET behavior = ?, updated_at = ? WHERE tenant_id = ?", (content, now, tenant_id()))
        conn.commit()
    return row_to_bot_behavior(row)


@app.put("/api/behaviors/{behavior_id}", response_model=BotBehavior)
def update_bot_behavior(behavior_id: int, payload: BotBehaviorIn) -> BotBehavior:
    ensure_storage()
    name = payload.name.strip()
    content = payload.content.strip()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM bot_behaviors WHERE id = ? AND tenant_id = ?",
            (behavior_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Behavior not found")

        conn.execute(
            """
            UPDATE bot_behaviors
            SET name = ?, content = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, content, now, behavior_id),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM bot_behaviors WHERE id = ? AND tenant_id = ?",
            (behavior_id, tenant_id()),
        ).fetchone()

    if updated["is_active"]:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE tenant_configs SET behavior = ?, updated_at = ? WHERE tenant_id = ?", (content, now, tenant_id()))
            conn.commit()
    return row_to_bot_behavior(updated)


@app.post("/api/behaviors/{behavior_id}/activate", response_model=BotBehavior)
def activate_bot_behavior(behavior_id: int) -> BotBehavior:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM bot_behaviors WHERE id = ? AND tenant_id = ?",
            (behavior_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Behavior not found")

        now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
        conn.execute("UPDATE bot_behaviors SET is_active = 0 WHERE tenant_id = ?", (tenant_id(),))
        conn.execute(
            """
            UPDATE bot_behaviors
            SET is_active = 1, updated_at = ?
            WHERE id = ?
            """,
            (now, behavior_id),
        )
        conn.commit()
        active = conn.execute(
            "SELECT * FROM bot_behaviors WHERE id = ? AND tenant_id = ?",
            (behavior_id, tenant_id()),
        ).fetchone()

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE tenant_configs SET behavior = ?, updated_at = ? WHERE tenant_id = ?", (active["content"], utc_now(), tenant_id()))
        conn.commit()
    return row_to_bot_behavior(active)


@app.post("/api/knowledge/pdf", response_model=PdfKnowledgeResult)
async def upload_pdf_knowledge(
    file: UploadFile = File(...),
    mode: str = Query(default="append", pattern="^(append|replace)$"),
) -> PdfKnowledgeResult:
    ensure_storage()
    if file.content_type not in {"application/pdf", "application/octet-stream"}:
        raise HTTPException(status_code=400, detail="Upload must be a PDF")

    contents = await file.read()
    if len(contents) > 12 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF is too large")

    extracted_text, pages = extract_pdf_text(contents)
    current = get_knowledge()
    behavior = current.behavior.strip()
    current_documentation = current.documentation.strip()
    title = file.filename or "documento.pdf"
    pdf_block = f"DOCUMENTO PDF: {title}\n\n{extracted_text}".strip()

    if mode == "replace" or not current_documentation:
        documentation = pdf_block
    else:
        documentation = f"{current_documentation}\n\n---\n\n{pdf_block}".strip()

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE tenant_configs SET documentation = ?, updated_at = ? WHERE tenant_id = ?",
            (documentation, utc_now(), tenant_id()),
        )
        conn.commit()
    return PdfKnowledgeResult(
        behavior=behavior,
        documentation=documentation,
        extracted_text=extracted_text,
        extracted_chars=len(extracted_text),
        pages=pages,
    )


@app.get("/api/vector-store/stats", response_model=VectorStoreStats)
def vector_store_stats() -> VectorStoreStats:
    return get_vector_store_stats()


@app.get("/api/vector-store/sources", response_model=list[VectorStoreSource])
def vector_store_sources() -> list[VectorStoreSource]:
    return list_vector_sources()


@app.get("/api/knowledge-tree", response_model=KnowledgeTree)
def knowledge_tree(request: Request) -> KnowledgeTree:
    return paghe_knowledge_tree() if request.state.paghe_guest else get_knowledge_tree()


@app.post("/api/knowledge-tree/areas", response_model=KnowledgeTree)
def create_knowledge_area(payload: KnowledgeNameIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    now = utc_now()
    try:
        with sqlite3.connect(DB_PATH) as conn:
            position = conn.execute(
                "SELECT COALESCE(MAX(position) + 1, 0) FROM knowledge_areas WHERE tenant_id = ?",
                (tenant_id(),),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO knowledge_areas (tenant_id, name, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (tenant_id(), payload.name.strip(), position, now, now),
            )
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Esiste gia un'area con questo nome") from exc
    return get_knowledge_tree()


@app.put("/api/knowledge-tree/areas/{area_id}", response_model=KnowledgeTree)
def update_knowledge_area(area_id: int, payload: KnowledgeNameIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    try:
        with sqlite3.connect(DB_PATH) as conn:
            cursor = conn.execute(
                "UPDATE knowledge_areas SET name = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (payload.name.strip(), utc_now(), area_id, tenant_id()),
            )
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Esiste gia un'area con questo nome") from exc
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Area non trovata")
    return get_knowledge_tree()


@app.delete("/api/knowledge-tree/areas/{area_id}", response_model=KnowledgeTree)
def delete_knowledge_area(area_id: int, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        module_ids = [row[0] for row in conn.execute(
            "SELECT id FROM knowledge_modules WHERE area_id = ? AND tenant_id = ?", (area_id, tenant_id())
        ).fetchall()]
        if module_ids:
            placeholders = ",".join("?" for _ in module_ids)
            conn.execute(
                f"UPDATE knowledge_documents SET module_id = NULL, position = 0, updated_at = ? WHERE module_id IN ({placeholders}) AND tenant_id = ?",
                [utc_now(), *module_ids, tenant_id()],
            )
        scope = f"area:{area_id}"
        conn.execute(
            "UPDATE tenant_configs SET inbound_source = NULL WHERE tenant_id = ? AND inbound_source = ?",
            (tenant_id(), scope),
        )
        conn.execute(
            "UPDATE tenant_configs SET outbound_source = NULL WHERE tenant_id = ? AND outbound_source = ?",
            (tenant_id(), scope),
        )
        conn.execute(
            "UPDATE tenant_configs SET presentation_source = NULL WHERE tenant_id = ? AND presentation_source = ?",
            (tenant_id(), scope),
        )
        conn.execute("DELETE FROM knowledge_modules WHERE area_id = ? AND tenant_id = ?", (area_id, tenant_id()))
        cursor = conn.execute("DELETE FROM knowledge_areas WHERE id = ? AND tenant_id = ?", (area_id, tenant_id()))
        conn.commit()
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Area non trovata")
    return get_knowledge_tree()


@app.post("/api/knowledge-tree/modules", response_model=KnowledgeTree)
def create_knowledge_module(payload: KnowledgeModuleIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    now = utc_now()
    try:
        with sqlite3.connect(DB_PATH) as conn:
            if not conn.execute("SELECT 1 FROM knowledge_areas WHERE id = ? AND tenant_id = ?", (payload.area_id, tenant_id())).fetchone():
                raise HTTPException(status_code=404, detail="Area non trovata")
            position = conn.execute(
                "SELECT COALESCE(MAX(position) + 1, 0) FROM knowledge_modules WHERE area_id = ? AND tenant_id = ?",
                (payload.area_id, tenant_id()),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO knowledge_modules (tenant_id, area_id, name, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tenant_id(), payload.area_id, payload.name.strip(), position, now, now),
            )
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Esiste gia un modulo con questo nome nell'area") from exc
    return get_knowledge_tree()


@app.put("/api/knowledge-tree/modules/{module_id}", response_model=KnowledgeTree)
def update_knowledge_module(module_id: int, payload: KnowledgeModuleIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    try:
        with sqlite3.connect(DB_PATH) as conn:
            if not conn.execute("SELECT 1 FROM knowledge_areas WHERE id = ? AND tenant_id = ?", (payload.area_id, tenant_id())).fetchone():
                raise HTTPException(status_code=404, detail="Area non trovata")
            cursor = conn.execute(
                "UPDATE knowledge_modules SET name = ?, area_id = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (payload.name.strip(), payload.area_id, utc_now(), module_id, tenant_id()),
            )
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Esiste gia un modulo con questo nome nell'area") from exc
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Modulo non trovato")
    return get_knowledge_tree()


@app.delete("/api/knowledge-tree/modules/{module_id}", response_model=KnowledgeTree)
def delete_knowledge_module(module_id: int, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE knowledge_documents SET module_id = NULL, position = 0, updated_at = ? WHERE module_id = ? AND tenant_id = ?",
            (utc_now(), module_id, tenant_id()),
        )
        scope = f"module:{module_id}"
        conn.execute(
            "UPDATE tenant_configs SET inbound_source = NULL WHERE tenant_id = ? AND inbound_source = ?",
            (tenant_id(), scope),
        )
        conn.execute(
            "UPDATE tenant_configs SET outbound_source = NULL WHERE tenant_id = ? AND outbound_source = ?",
            (tenant_id(), scope),
        )
        conn.execute(
            "UPDATE tenant_configs SET presentation_source = NULL WHERE tenant_id = ? AND presentation_source = ?",
            (tenant_id(), scope),
        )
        cursor = conn.execute("DELETE FROM knowledge_modules WHERE id = ? AND tenant_id = ?", (module_id, tenant_id()))
        conn.commit()
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Modulo non trovato")
    return get_knowledge_tree()


@app.delete("/api/knowledge-tree/documents/{document_id}", response_model=KnowledgeTree)
def delete_knowledge_document(document_id: int, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "DELETE FROM knowledge_documents WHERE id = ? AND tenant_id = ? RETURNING source",
            (document_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Documento non trovato")
        conn.execute("DELETE FROM vector_chunks WHERE source = ? AND tenant_id = ?", (row[0], tenant_id()))
        for column in ("inbound_source", "outbound_source", "presentation_source"):
            conn.execute(
                f"UPDATE tenant_configs SET {column} = NULL WHERE tenant_id = ? AND {column} IN (?, ?)",
                (tenant_id(), f"document:{document_id}", row[0]),
            )
    return get_knowledge_tree()


def reorder_knowledge_rows(conn: sqlite3.Connection, table: str, row_id: int, parent_column: str | None, parent_id: int | None, position: int) -> None:
    allowed = {"knowledge_areas", "knowledge_modules", "knowledge_documents"}
    if table not in allowed:
        raise ValueError("Invalid knowledge table")
    parent_filter = "" if parent_column is None else f" AND {parent_column} IS ?"
    params: list[Any] = [tenant_id()]
    if parent_column is not None:
        params.append(parent_id)
    rows = [row[0] for row in conn.execute(
        f"SELECT id FROM {table} WHERE tenant_id = ?{parent_filter} AND id != ? ORDER BY position, id",
        [*params, row_id],
    ).fetchall()]
    rows.insert(min(position, len(rows)), row_id)
    for index, current_id in enumerate(rows):
        conn.execute(f"UPDATE {table} SET position = ?, updated_at = ? WHERE id = ? AND tenant_id = ?", (index, utc_now(), current_id, tenant_id()))


@app.put("/api/knowledge-tree/areas/{area_id}/move", response_model=KnowledgeTree)
def move_knowledge_area(area_id: int, payload: KnowledgeMoveIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        if not conn.execute("SELECT 1 FROM knowledge_areas WHERE id = ? AND tenant_id = ?", (area_id, tenant_id())).fetchone():
            raise HTTPException(status_code=404, detail="Area non trovata")
        reorder_knowledge_rows(conn, "knowledge_areas", area_id, None, None, payload.position)
        conn.commit()
    return get_knowledge_tree()


@app.put("/api/knowledge-tree/modules/{module_id}/move", response_model=KnowledgeTree)
def move_knowledge_module(module_id: int, payload: KnowledgeMoveIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    if payload.parent_id is None:
        raise HTTPException(status_code=400, detail="Area di destinazione mancante")
    with sqlite3.connect(DB_PATH) as conn:
        if not conn.execute("SELECT 1 FROM knowledge_areas WHERE id = ? AND tenant_id = ?", (payload.parent_id, tenant_id())).fetchone():
            raise HTTPException(status_code=404, detail="Area non trovata")
        cursor = conn.execute("UPDATE knowledge_modules SET area_id = ?, updated_at = ? WHERE id = ? AND tenant_id = ?", (payload.parent_id, utc_now(), module_id, tenant_id()))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Modulo non trovato")
        reorder_knowledge_rows(conn, "knowledge_modules", module_id, "area_id", payload.parent_id, payload.position)
        conn.commit()
    return get_knowledge_tree()


@app.put("/api/knowledge-tree/documents/{document_id}/move", response_model=KnowledgeTree)
def move_knowledge_document(document_id: int, payload: KnowledgeMoveIn, request: Request) -> KnowledgeTree:
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        if payload.parent_id is not None and not conn.execute("SELECT 1 FROM knowledge_modules WHERE id = ? AND tenant_id = ?", (payload.parent_id, tenant_id())).fetchone():
            raise HTTPException(status_code=404, detail="Modulo non trovato")
        cursor = conn.execute("UPDATE knowledge_documents SET module_id = ?, updated_at = ? WHERE id = ? AND tenant_id = ?", (payload.parent_id, utc_now(), document_id, tenant_id()))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Documento non trovato")
        reorder_knowledge_rows(conn, "knowledge_documents", document_id, "module_id", payload.parent_id, payload.position)
        conn.commit()
    return get_knowledge_tree()


@app.post("/api/vector-store/documentation", response_model=VectorStoreStats)
def index_documentation() -> VectorStoreStats:
    ensure_storage()
    documentation = get_knowledge().documentation
    index_vector_chunks("Documentazione manuale", documentation)
    return get_vector_store_stats()


@app.post("/api/vector-store/pdf", response_model=VectorStorePdfResult)
async def upload_pdf_vector_store(
    file: UploadFile = File(...),
    area_id: int | None = Form(default=None),
    module_id: int | None = Form(default=None),
    mode: str = Query(default="replace", pattern="^(append|replace)$"),
) -> VectorStorePdfResult:
    ensure_storage()
    if area_id is not None and module_id is not None:
        raise HTTPException(status_code=400, detail="Scegli un'area oppure un modulo di destinazione")
    if area_id is not None:
        with sqlite3.connect(DB_PATH) as conn:
            area_exists = conn.execute(
                "SELECT 1 FROM knowledge_areas WHERE id = ? AND tenant_id = ?",
                (area_id, tenant_id()),
            ).fetchone()
        if not area_exists:
            raise HTTPException(status_code=404, detail="Area di destinazione non trovata")
    if module_id is not None:
        with sqlite3.connect(DB_PATH) as conn:
            module_exists = conn.execute(
                "SELECT 1 FROM knowledge_modules WHERE id = ? AND tenant_id = ?",
                (module_id, tenant_id()),
            ).fetchone()
        if not module_exists:
            raise HTTPException(status_code=404, detail="Modulo di destinazione non trovato")
    if file.content_type not in {"application/pdf", "application/octet-stream"}:
        raise HTTPException(status_code=400, detail="Upload must be a PDF")

    contents = await file.read()
    if len(contents) > 24 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF is too large")

    extracted_text, pages = extract_pdf_text(contents)
    source = file.filename or "documento.pdf"
    chunks = index_vector_chunks(source, extracted_text, replace_source=mode == "replace")
    if area_id is not None:
        with sqlite3.connect(DB_PATH) as conn:
            module_row = conn.execute(
                """
                SELECT id FROM knowledge_modules
                WHERE area_id = ? AND tenant_id = ? AND name = 'Documenti' COLLATE NOCASE
                """,
                (area_id, tenant_id()),
            ).fetchone()
            if module_row:
                module_id = int(module_row[0])
            else:
                now = utc_now()
                position = conn.execute(
                    "SELECT COALESCE(MAX(position) + 1, 0) FROM knowledge_modules WHERE area_id = ? AND tenant_id = ?",
                    (area_id, tenant_id()),
                ).fetchone()[0]
                module_id = int(conn.execute(
                    """
                    INSERT INTO knowledge_modules (tenant_id, area_id, name, position, created_at, updated_at)
                    VALUES (?, ?, 'Documenti', ?, ?, ?)
                    """,
                    (tenant_id(), area_id, position, now, now),
                ).lastrowid)
                conn.commit()
    if module_id is not None:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                UPDATE knowledge_documents SET module_id = ?, updated_at = ?
                WHERE source = ? AND tenant_id = ?
                """,
                (module_id, utc_now(), source, tenant_id()),
            )
            conn.commit()
    stats = get_vector_store_stats()
    return VectorStorePdfResult(
        chunks=stats.chunks,
        sources=stats.sources,
        source=source,
        pages=pages,
        extracted_chars=len(extracted_text),
    )


@app.post("/api/create-vector-store", response_model=VectorStoreImportResult)
async def create_vector_store_api(
    file: UploadFile = File(...),
    tenant: str = Form(..., min_length=1, max_length=120),
    area: str = Form(..., min_length=1, max_length=120),
    module: str = Form(..., min_length=1, max_length=120),
    authorization: str | None = Header(default=None),
) -> VectorStoreImportResult:
    require_vector_store_api_token(authorization)
    target_tenant = resolve_external_tenant(tenant)
    source = Path((file.filename or "").replace("\\", "/")).name.strip()
    if not source or source in {".", ".."} or not source.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Il file deve avere un nome PDF valido")
    if file.content_type not in {"application/pdf", "application/octet-stream"}:
        raise HTTPException(status_code=400, detail="Upload must be a PDF")

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Il PDF e vuoto")
    if len(contents) > 24 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="PDF is too large")
    extracted_text, pages = extract_pdf_text(contents)

    area_name = area.strip()
    module_name = module.strip()
    tenant_context = CURRENT_TENANT_ID.set(target_tenant["id"])
    try:
        now = utc_now()
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            area_row = conn.execute(
                "SELECT id FROM knowledge_areas WHERE tenant_id = ? AND name = ? COLLATE NOCASE",
                (tenant_id(), area_name),
            ).fetchone()
            if area_row:
                area_id = area_row["id"]
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO knowledge_areas (tenant_id, name, position, created_at, updated_at)
                    VALUES (?, ?, COALESCE((SELECT MAX(position) + 1 FROM knowledge_areas WHERE tenant_id = ?), 0), ?, ?)
                    """,
                    (tenant_id(), area_name, tenant_id(), now, now),
                )
                area_id = int(cursor.lastrowid)

            module_row = conn.execute(
                """
                SELECT id FROM knowledge_modules
                WHERE tenant_id = ? AND area_id = ? AND name = ? COLLATE NOCASE
                """,
                (tenant_id(), area_id, module_name),
            ).fetchone()
            if module_row:
                module_id = module_row["id"]
            else:
                cursor = conn.execute(
                    """
                    INSERT INTO knowledge_modules (
                        tenant_id, area_id, name, position, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?,
                        COALESCE((SELECT MAX(position) + 1 FROM knowledge_modules WHERE tenant_id = ? AND area_id = ?), 0),
                        ?, ?
                    )
                    """,
                    (tenant_id(), area_id, module_name, tenant_id(), area_id, now, now),
                )
                module_id = int(cursor.lastrowid)

            existing = conn.execute(
                """
                SELECT d.id, d.module_id, m.area_id
                FROM knowledge_documents d
                LEFT JOIN knowledge_modules m ON m.id = d.module_id AND m.tenant_id = d.tenant_id
                WHERE d.tenant_id = ? AND d.source = ?
                """,
                (tenant_id(), source),
            ).fetchone()
            if existing and (
                existing["module_id"] != module_id or existing["area_id"] != area_id
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Un documento con lo stesso nome esiste gia in un'altra area o modulo",
                )
            conn.commit()

        indexed_chunks = index_vector_chunks(source, extracted_text, replace_source=True)
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            document = conn.execute(
                "SELECT id, module_id FROM knowledge_documents WHERE tenant_id = ? AND source = ?",
                (tenant_id(), source),
            ).fetchone()
            if not document:
                raise HTTPException(status_code=500, detail="Documento indicizzato ma non registrato")
            if document["module_id"] != module_id:
                next_position = conn.execute(
                    """
                    SELECT COALESCE(MAX(position) + 1, 0) FROM knowledge_documents
                    WHERE tenant_id = ? AND module_id = ?
                    """,
                    (tenant_id(), module_id),
                ).fetchone()[0]
                conn.execute(
                    """
                    UPDATE knowledge_documents
                    SET module_id = ?, position = ?, updated_at = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (module_id, next_position, utc_now(), document["id"], tenant_id()),
                )
            else:
                conn.execute(
                    "UPDATE knowledge_documents SET updated_at = ? WHERE id = ? AND tenant_id = ?",
                    (utc_now(), document["id"], tenant_id()),
                )
            conn.commit()

        return VectorStoreImportResult(
            status="updated" if existing else "created",
            tenant_id=target_tenant["id"],
            tenant=target_tenant["slug"],
            area=area_name,
            module=module_name,
            source=source,
            pages=pages,
            extracted_chars=len(extracted_text),
            indexed_chunks=indexed_chunks,
        )
    finally:
        CURRENT_TENANT_ID.reset(tenant_context)


@app.get("/api/vector-store/search", response_model=VectorSearchResponse)
def search_vector_store(
    q: str = Query(min_length=2, max_length=1000),
    limit: int = Query(default=4, ge=1, le=8),
    source: str | None = Query(default=None, min_length=1, max_length=260),
) -> VectorSearchResponse:
    ensure_storage()
    return VectorSearchResponse(results=search_vector_chunks(q, limit, source))


@app.get("/api/vector-store/overview", response_model=VectorSearchResponse)
def vector_store_overview(
    source: str = Query(min_length=1, max_length=260),
    limit: int = Query(default=24, ge=1, le=40),
) -> VectorSearchResponse:
    ensure_storage()
    if not source.startswith(("area:", "module:")):
        raise HTTPException(status_code=400, detail="La panoramica richiede un'area o un modulo")
    return VectorSearchResponse(results=scope_overview_chunks(source, limit))


def visible_elevenlabs_config(user: AuthUser) -> ElevenLabsConfig:
    config = get_elevenlabs_config_payload()
    if user.role not in {"admin", "superadmin"}:
        return config.model_copy(
            update={
                "api_key": "",
                "tool_webhook_secret": "",
                "post_call_webhook_secret": "",
            }
        )
    return config


@app.get("/api/elevenlabs/config", response_model=ElevenLabsConfig)
def get_elevenlabs_config(request: Request) -> ElevenLabsConfig:
    config = visible_elevenlabs_config(request_user(request))
    if not request.state.paghe_guest:
        return config
    agent_id = presentation_agent_id(config)
    agents = [agent for agent in config.agents if agent.agent_id == agent_id]
    return config.model_copy(update={
        "agents": agents, "active_agent_id": None, "presentation_agent_id": agent_id,
        "inbound_agent_id": None, "outbound_agent_id": None,
        "inbound_source": None, "outbound_source": None, "presentation_source": None,
        "configured": bool(agents and config.configured),
    })


@app.put("/api/elevenlabs/config", response_model=ElevenLabsConfig)
def save_elevenlabs_config(payload: ElevenLabsConfigIn) -> ElevenLabsConfig:
    ensure_storage()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE tenant_configs SET api_key = ?, updated_at = ? WHERE tenant_id = ?
            """,
            (payload.api_key.strip(), now, tenant_id()),
        )
        conn.commit()

    return get_elevenlabs_config_payload()


@app.put("/api/elevenlabs/config/defaults", response_model=ElevenLabsConfig)
def save_elevenlabs_defaults(payload: ElevenLabsDefaultsIn) -> ElevenLabsConfig:
    ensure_storage()
    defaults = {
        "inbound_agent_id": payload.inbound_agent_id.strip()
        if payload.inbound_agent_id
        else None,
        "outbound_agent_id": payload.outbound_agent_id.strip()
        if payload.outbound_agent_id
        else None,
        "presentation_agent_id": payload.presentation_agent_id.strip()
        if payload.presentation_agent_id
        else None,
    }

    configured_agent_ids = {agent.agent_id for agent in list_elevenlabs_agents()}
    unknown_ids = {
        agent_id
        for agent_id in defaults.values()
        if agent_id and agent_id not in configured_agent_ids
    }
    if unknown_ids:
        raise HTTPException(status_code=400, detail="Uno degli agenti predefiniti non esiste")

    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE tenant_configs
            SET inbound_agent_id = ?, outbound_agent_id = ?,
                presentation_agent_id = ?, updated_at = ?
            WHERE tenant_id = ?
            """,
            (
                defaults["inbound_agent_id"],
                defaults["outbound_agent_id"],
                defaults["presentation_agent_id"],
                now,
                tenant_id(),
            ),
        )
        conn.commit()

    return get_elevenlabs_config_payload()


@app.put("/api/elevenlabs/config/integration", response_model=ElevenLabsConfig)
def save_elevenlabs_integration(payload: ElevenLabsIntegrationIn) -> ElevenLabsConfig:
    ensure_storage()
    public_base_url = normalize_public_url(payload.public_base_url)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE tenant_configs
            SET public_base_url = ?, post_call_webhook_secret = ?, updated_at = ?
            WHERE tenant_id = ?
            """,
            (
                public_base_url,
                payload.post_call_webhook_secret.strip(),
                utc_now(),
                tenant_id(),
            ),
        )
        conn.commit()
    return get_elevenlabs_config_payload()


@app.put("/api/elevenlabs/config/source", response_model=ElevenLabsConfig)
def save_flow_source(payload: FlowSourceIn, request: Request) -> ElevenLabsConfig:
    ensure_storage()
    user = request_user(request)
    allowed = {
        "centralino-entrata": user.can_inbound,
        "centralino-uscita": user.can_outbound,
        "presentazione": user.can_presentation,
    }
    if not allowed[payload.flow]:
        raise HTTPException(status_code=403, detail="Modulo non autorizzato")
    source = ensure_known_source(payload.source)
    column_by_flow = {
        "centralino-entrata": "inbound_source",
        "centralino-uscita": "outbound_source",
        "presentazione": "presentation_source",
    }
    column_name = column_by_flow[payload.flow]
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            f"UPDATE tenant_configs SET {column_name} = ?, updated_at = ? WHERE tenant_id = ?",
            (source, utc_now(), tenant_id()),
        )
        conn.commit()
    return visible_elevenlabs_config(user)


@app.post("/api/elevenlabs/agents", response_model=ElevenLabsAgent)
def create_elevenlabs_agent(payload: ElevenLabsAgentIn) -> ElevenLabsAgent:
    ensure_storage()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        agents_count = conn.execute("SELECT COUNT(*) FROM elevenlabs_agents WHERE tenant_id = ?", (tenant_id(),)).fetchone()[0]
        cursor = conn.execute(
            """
            INSERT INTO elevenlabs_agents (name, agent_id, is_active, created_at, updated_at, tenant_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                payload.name.strip(),
                payload.agent_id.strip(),
                1 if agents_count == 0 else 0,
                now,
                now,
                tenant_id(),
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM elevenlabs_agents WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()

    return row_to_elevenlabs_agent(row)


@app.put("/api/elevenlabs/agents/{agent_row_id}", response_model=ElevenLabsAgent)
def update_elevenlabs_agent(
    agent_row_id: int,
    payload: ElevenLabsAgentIn,
) -> ElevenLabsAgent:
    ensure_storage()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM elevenlabs_agents WHERE id = ? AND tenant_id = ?",
            (agent_row_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Agent not found")

        conn.execute(
            """
            UPDATE elevenlabs_agents
            SET name = ?, agent_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (payload.name.strip(), payload.agent_id.strip(), now, agent_row_id),
        )
        old_agent_id = row["agent_id"]
        new_agent_id = payload.agent_id.strip()
        for column_name in (
            "inbound_agent_id",
            "outbound_agent_id",
            "presentation_agent_id",
        ):
            conn.execute(
                f"UPDATE tenant_configs SET {column_name} = ? WHERE {column_name} = ? AND tenant_id = ?",
                (new_agent_id, old_agent_id, tenant_id()),
            )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM elevenlabs_agents WHERE id = ? AND tenant_id = ?",
            (agent_row_id, tenant_id()),
        ).fetchone()

    return row_to_elevenlabs_agent(updated)


@app.post("/api/elevenlabs/agents/{agent_row_id}/activate", response_model=ElevenLabsAgent)
def activate_elevenlabs_agent(agent_row_id: int) -> ElevenLabsAgent:
    ensure_storage()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM elevenlabs_agents WHERE id = ? AND tenant_id = ?",
            (agent_row_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Agent not found")

        conn.execute("UPDATE elevenlabs_agents SET is_active = 0 WHERE tenant_id = ?", (tenant_id(),))
        conn.execute(
            """
            UPDATE elevenlabs_agents
            SET is_active = 1, updated_at = ?
            WHERE id = ?
            """,
            (now, agent_row_id),
        )
        conn.commit()
        active = conn.execute(
            "SELECT * FROM elevenlabs_agents WHERE id = ? AND tenant_id = ?",
            (agent_row_id, tenant_id()),
        ).fetchone()

    return row_to_elevenlabs_agent(active)


@app.delete("/api/elevenlabs/agents/{agent_row_id}", response_model=ElevenLabsConfig)
def delete_elevenlabs_agent(agent_row_id: int) -> ElevenLabsConfig:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM elevenlabs_agents WHERE id = ? AND tenant_id = ?",
            (agent_row_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Agent not found")

        was_active = bool(row["is_active"])
        deleted_agent_id = row["agent_id"]
        conn.execute("DELETE FROM elevenlabs_agents WHERE id = ? AND tenant_id = ?", (agent_row_id, tenant_id()))
        for column_name in (
            "inbound_agent_id",
            "outbound_agent_id",
            "presentation_agent_id",
        ):
            conn.execute(
                f"UPDATE tenant_configs SET {column_name} = NULL WHERE {column_name} = ? AND tenant_id = ?",
                (deleted_agent_id, tenant_id()),
            )
        if was_active:
            replacement = conn.execute(
                "SELECT id FROM elevenlabs_agents WHERE tenant_id = ? ORDER BY updated_at DESC, id DESC LIMIT 1",
                (tenant_id(),),
            ).fetchone()
            if replacement:
                conn.execute(
                    "UPDATE elevenlabs_agents SET is_active = 1 WHERE id = ?",
                    (replacement["id"],),
                )
        conn.commit()

    return get_elevenlabs_config_payload()


@app.get("/api/elevenlabs/signed-url")
async def get_signed_url(
    agent_id: str | None = Query(default=None, min_length=1, max_length=180),
) -> dict[str, str]:
    api_key, selected_agent_id = get_elevenlabs_credentials(agent_id)

    url = "https://api.elevenlabs.io/v1/convai/conversation/get-signed-url"
    headers = {"xi-api-key": api_key}
    params = {"agent_id": selected_agent_id}

    try:
        async with httpx.AsyncClient(timeout=15, verify=ELEVENLABS_VERIFY_SSL) as client:
            response = await client.get(url, headers=headers, params=params)
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Cannot reach ElevenLabs: {exc}",
        ) from exc

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"ElevenLabs signed URL error: {response.text}",
        )

    data = response.json()
    signed_url = data.get("signed_url")
    if not signed_url:
        raise HTTPException(status_code=502, detail="ElevenLabs response missing signed_url")

    return {"signed_url": signed_url}


@app.get("/api/elevenlabs/conversation-token")
async def get_conversation_token(
    agent_id: str | None = Query(default=None, min_length=1, max_length=180),
) -> dict[str, str]:
    api_key, selected_agent_id = get_elevenlabs_credentials(agent_id)

    url = "https://api.elevenlabs.io/v1/convai/conversation/token"
    headers = {"xi-api-key": api_key}
    params = {"agent_id": selected_agent_id}

    try:
        async with httpx.AsyncClient(timeout=15, verify=ELEVENLABS_VERIFY_SSL) as client:
            response = await client.get(url, headers=headers, params=params)
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Cannot reach ElevenLabs: {exc}",
        ) from exc

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"ElevenLabs conversation token error: {response.text}",
        )

    data = response.json()
    token = data.get("token")
    if not token:
        raise HTTPException(status_code=502, detail="ElevenLabs response missing token")

    return {"token": token}


@app.get(
    "/api/elevenlabs/phone-numbers",
    response_model=list[ElevenLabsPhoneNumber],
)
async def list_elevenlabs_phone_numbers() -> list[ElevenLabsPhoneNumber]:
    api_key, _ = get_elevenlabs_credentials()
    url = "https://api.elevenlabs.io/v1/convai/v2/phone-numbers"
    headers = {"xi-api-key": api_key}
    params = {"provider": "twilio", "supports_outbound": "true", "page_size": 100}
    try:
        async with httpx.AsyncClient(timeout=60, verify=ELEVENLABS_VERIFY_SSL) as client:
            response = await client.get(url, headers=headers, params=params)
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Cannot reach ElevenLabs: {exc}",
        ) from exc

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"ElevenLabs phone numbers error: {response.text}",
        )

    data = response.json()
    rows = data.get("phone_numbers", []) if isinstance(data, dict) else data
    return [
        ElevenLabsPhoneNumber(
            phone_number_id=row.get("phone_number_id", ""),
            label=row.get("label") or row.get("phone_number") or "Numero Twilio",
            phone_number=row.get("phone_number", ""),
            provider=row.get("provider", "twilio"),
            supports_outbound=bool(row.get("supports_outbound", True)),
        )
        for row in rows
        if isinstance(row, dict) and row.get("phone_number_id")
    ]


def normalize_phone_number(value: str) -> str:
    normalized = re.sub(r"[\s().-]", "", value.strip())
    if normalized.startswith("00"):
        normalized = "+" + normalized[2:]
    if not normalized.startswith("+") and re.fullmatch(r"\d{9,11}", normalized):
        normalized = "+39" + normalized
    if not re.fullmatch(r"\+[1-9]\d{7,14}", normalized):
        raise HTTPException(
            status_code=400,
            detail="Numero non valido. Usa il formato internazionale, ad esempio +393451234567.",
        )
    return normalized


async def initiate_outbound_call(
    payload: OutboundCallIn,
    campaign_id: int | None = None,
    campaign_item_id: int | None = None,
    operator_username: str | None = None,
) -> OutboundCall:
    api_key, agent_id = get_elevenlabs_credentials(payload.agent_id)
    source = ensure_known_source(payload.source)
    now = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        contact = conn.execute(
            "SELECT * FROM outbound_contacts WHERE id = ? AND tenant_id = ?",
            (payload.contact_id, tenant_id()),
        ).fetchone()
    if not contact:
        raise HTTPException(status_code=404, detail="Contatto non trovato")

    phone = normalize_phone_number(contact["phone"])
    request_payload = {
        "agent_id": agent_id,
        "agent_phone_number_id": payload.agent_phone_number_id.strip(),
        "to_number": phone,
        "conversation_initiation_client_data": {
            "dynamic_variables": {
                "knowledge_source": source or "",
            },
        },
    }
    url = "https://api.elevenlabs.io/v1/convai/twilio/outbound-call"
    headers = {"xi-api-key": api_key, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30, verify=ELEVENLABS_VERIFY_SSL) as client:
            response = await client.post(url, headers=headers, json=request_payload)
    except httpx.RequestError as exc:
        error = f"Cannot reach ElevenLabs: {exc}"
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO outbound_calls (
                    contact_id, reference, phone, agent_id, agent_phone_number_id,
                    source, operator_username, status, transcript_text, error, created_at, updated_at,
                    campaign_id, campaign_item_id
                    , tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'failed', '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.contact_id,
                    contact["reference"],
                    phone,
                    agent_id,
                    payload.agent_phone_number_id.strip(),
                    source,
                    operator_username,
                    error,
                    now,
                    now,
                    campaign_id,
                    campaign_item_id,
                    tenant_id(),
                ),
            )
            conn.commit()
        raise HTTPException(status_code=502, detail=error) from exc

    data = response.json() if response.content else {}
    if response.status_code >= 400 or not data.get("success"):
        error = data.get("detail") or data.get("message") or response.text
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO outbound_calls (
                    contact_id, reference, phone, agent_id, agent_phone_number_id,
                    source, operator_username, status, transcript_text, error, created_at, updated_at,
                    campaign_id, campaign_item_id
                    , tenant_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'failed', '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.contact_id,
                    contact["reference"],
                    phone,
                    agent_id,
                    payload.agent_phone_number_id.strip(),
                    source,
                    operator_username,
                    str(error),
                    now,
                    now,
                    campaign_id,
                    campaign_item_id,
                    tenant_id(),
                ),
            )
            conn.commit()
        raise HTTPException(status_code=502, detail=f"Chiamata ElevenLabs fallita: {error}")

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            INSERT INTO outbound_calls (
                contact_id, reference, phone, agent_id, agent_phone_number_id,
                source, operator_username, conversation_id, call_sid, status, transcript_text,
                created_at, updated_at, campaign_id, campaign_item_id
                , tenant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'initiated', '', ?, ?, ?, ?, ?)
            """,
            (
                payload.contact_id,
                contact["reference"],
                phone,
                agent_id,
                payload.agent_phone_number_id.strip(),
                source,
                operator_username,
                data.get("conversation_id"),
                data.get("callSid") or data.get("call_sid"),
                now,
                now,
                campaign_id,
                campaign_item_id,
                tenant_id(),
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM outbound_calls WHERE id = ? AND tenant_id = ?",
            (cursor.lastrowid, tenant_id()),
        ).fetchone()
    return row_to_outbound_call(row)


@app.post("/api/outbound-calls", response_model=OutboundCall)
async def start_outbound_call(payload: OutboundCallIn, request: Request) -> OutboundCall:
    return await initiate_outbound_call(payload, operator_username=request_user(request).username)


async def advance_outbound_campaign(campaign_id: int) -> None:
    while True:
        now = utc_now()
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            campaign = conn.execute(
                "SELECT * FROM outbound_campaigns WHERE id = ? AND tenant_id = ?", (campaign_id, tenant_id())
            ).fetchone()
            if not campaign or campaign["status"] not in {"queued", "running"}:
                return
            calling = conn.execute(
                """
                SELECT 1 FROM outbound_campaign_items
                WHERE campaign_id = ? AND status = 'calling' LIMIT 1
                """,
                (campaign_id,),
            ).fetchone()
            if calling:
                return
            item = conn.execute(
                """
                SELECT * FROM outbound_campaign_items
                WHERE campaign_id = ? AND status = 'pending'
                ORDER BY position ASC LIMIT 1
                """,
                (campaign_id,),
            ).fetchone()
            if not item:
                conn.execute(
                    """
                    UPDATE outbound_campaigns
                    SET status = 'completed', completed_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, campaign_id),
                )
                conn.commit()
                return
            claimed = conn.execute(
                """
                UPDATE outbound_campaign_items
                SET status = 'calling', started_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (now, item["id"]),
            )
            if claimed.rowcount != 1:
                conn.rollback()
                continue
            conn.execute(
                """
                UPDATE outbound_campaigns
                SET status = 'running', started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE id = ?
                """,
                (now, now, campaign_id),
            )
            conn.commit()

        try:
            call = await initiate_outbound_call(
                OutboundCallIn(
                    contact_id=item["contact_id"],
                    agent_id=campaign["agent_id"],
                    agent_phone_number_id=campaign["agent_phone_number_id"],
                    source=campaign["source"],
                ),
                campaign_id=campaign_id,
                campaign_item_id=item["id"],
                operator_username=campaign["operator_username"],
            )
        except HTTPException as exc:
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    """
                    UPDATE outbound_campaign_items
                    SET status = 'failed', error = ?, completed_at = ? WHERE id = ?
                    """,
                    (str(exc.detail), utc_now(), item["id"]),
                )
                conn.execute(
                    """
                    UPDATE outbound_campaigns
                    SET failed_count = failed_count + 1, updated_at = ? WHERE id = ?
                    """,
                    (utc_now(), campaign_id),
                )
                conn.commit()
            continue

        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                UPDATE outbound_campaign_items
                SET outbound_call_id = ?, conversation_id = ? WHERE id = ?
                """,
                (call.id, call.conversation_id, item["id"]),
            )
            conn.commit()
        return


async def reconcile_outbound_campaign(campaign_id: int) -> None:
    now_monotonic = time.monotonic()
    if now_monotonic - OUTBOUND_RECONCILE_CHECKS.get(campaign_id, 0) < 5:
        return
    OUTBOUND_RECONCILE_CHECKS[campaign_id] = now_monotonic
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        active = conn.execute(
            """
            SELECT i.id AS item_id, i.started_at, c.id AS call_id,
                   c.conversation_id, c.completed_at
            FROM outbound_campaign_items i
            JOIN outbound_calls c ON c.id = i.outbound_call_id
            WHERE i.campaign_id = ? AND i.status = 'calling'
            LIMIT 1
            """,
            (campaign_id,),
        ).fetchone()
    if not active or active["completed_at"] or not active["conversation_id"]:
        return

    config = get_elevenlabs_config_payload()
    if not config.api_key:
        return
    url = (
        "https://api.elevenlabs.io/v1/convai/conversations/"
        f"{active['conversation_id']}"
    )
    try:
        async with httpx.AsyncClient(timeout=10, verify=ELEVENLABS_VERIFY_SSL) as client:
            response = await client.get(url, headers={"xi-api-key": config.api_key})
    except httpx.RequestError:
        return
    if response.status_code >= 400:
        return

    details = response.json()
    remote_status = str(details.get("status") or "")
    metadata = details.get("metadata") if isinstance(details.get("metadata"), dict) else {}
    if remote_status not in {"done", "failed"}:
        return

    item_status = "failed" if remote_status == "failed" else "completed"
    error = None
    if item_status == "failed":
        error = (
            str(metadata.get("termination_reason") or metadata.get("error") or "")
            or "Chiamata non risposta o rifiutata"
        )
    transcript = details.get("transcript")
    transcript_text = transcript_to_text(transcript)
    now = utc_now()
    claimed = False
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            """
            UPDATE outbound_campaign_items
            SET status = ?, error = ?, completed_at = ?
            WHERE id = ? AND status = 'calling'
            """,
            (item_status, error, now, active["item_id"]),
        )
        claimed = cursor.rowcount == 1
        if claimed:
            conn.execute(
                """
                UPDATE outbound_calls
                SET status = ?, transcript_json = ?, transcript_text = ?, error = ?,
                    updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (
                    "failed" if item_status == "failed" else remote_status,
                    json.dumps(transcript, ensure_ascii=False) if transcript else None,
                    transcript_text,
                    error,
                    now,
                    now,
                    active["call_id"],
                ),
            )
            counter = "failed_count" if item_status == "failed" else "completed_count"
            conn.execute(
                f"""
                UPDATE outbound_campaigns
                SET {counter} = {counter} + 1, updated_at = ? WHERE id = ?
                """,
                (now, campaign_id),
            )
        conn.commit()
    if claimed:
        await advance_outbound_campaign(campaign_id)


@app.post("/api/outbound-campaigns", response_model=OutboundCampaign)
async def create_outbound_campaign(payload: OutboundCampaignIn, request: Request) -> OutboundCampaign:
    ensure_storage()
    user = request_user(request)
    if len(set(payload.contact_ids)) != len(payload.contact_ids):
        raise HTTPException(status_code=400, detail="La selezione contiene contatti duplicati")
    source = ensure_known_source(payload.source)
    now = utc_now()
    placeholders = ",".join("?" for _ in payload.contact_ids)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        active = conn.execute(
            """
            SELECT id FROM outbound_campaigns
            WHERE status IN ('queued', 'running') AND tenant_id = ? LIMIT 1
            """, (tenant_id(),)
        ).fetchone()
        if active:
            raise HTTPException(status_code=409, detail="Esiste gia una campagna in corso")
        rows = conn.execute(
            f"SELECT * FROM outbound_contacts WHERE id IN ({placeholders}) AND tenant_id = ?",
            [*payload.contact_ids, tenant_id()],
        ).fetchall()
        contacts_by_id = {row["id"]: row for row in rows}
        if len(contacts_by_id) != len(payload.contact_ids):
            raise HTTPException(status_code=404, detail="Uno o piu contatti non esistono")
        cursor = conn.execute(
            """
            INSERT INTO outbound_campaigns (
                status, total_count, agent_id, agent_phone_number_id, source, operator_username,
                created_at, updated_at
                , tenant_id
            ) VALUES ('queued', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                len(payload.contact_ids),
                payload.agent_id.strip(),
                payload.agent_phone_number_id.strip(),
                source,
                user.username,
                now,
                now,
                tenant_id(),
            ),
        )
        campaign_id = cursor.lastrowid
        for position, contact_id in enumerate(payload.contact_ids, start=1):
            contact = contacts_by_id[contact_id]
            conn.execute(
                """
                INSERT INTO outbound_campaign_items (
                    campaign_id, position, contact_id, reference, phone, status
                    , tenant_id
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    campaign_id,
                    position,
                    contact_id,
                    contact["reference"],
                    contact["phone"],
                    tenant_id(),
                ),
            )
        conn.commit()
    await advance_outbound_campaign(campaign_id)
    return get_outbound_campaign(campaign_id)


@app.get("/api/outbound-campaigns/latest", response_model=OutboundCampaign | None)
async def latest_outbound_campaign() -> OutboundCampaign | None:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id FROM outbound_campaigns WHERE tenant_id = ? ORDER BY id DESC LIMIT 1",
            (tenant_id(),),
        ).fetchone()
    if not row:
        return None
    campaign = get_outbound_campaign(row[0])
    if campaign.status in {"queued", "running"}:
        await reconcile_outbound_campaign(campaign.id)
        campaign = get_outbound_campaign(campaign.id)
    return campaign


@app.get("/api/outbound-campaigns", response_model=list[OutboundCampaign])
def list_outbound_campaigns() -> list[OutboundCampaign]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id FROM outbound_campaigns WHERE tenant_id = ? ORDER BY id DESC LIMIT 50",
            (tenant_id(),),
        ).fetchall()
    return [get_outbound_campaign(row[0]) for row in rows]


@app.get("/api/outbound-campaigns/history", response_model=OutboundCampaignPage)
def outbound_campaign_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=8, ge=5, le=25),
) -> OutboundCampaignPage:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM outbound_campaigns WHERE tenant_id = ?",
            (tenant_id(),),
        ).fetchone()[0]
        pages = max(1, math.ceil(total / page_size))
        selected_page = min(page, pages)
        rows = conn.execute(
            """
            SELECT id FROM outbound_campaigns
            WHERE tenant_id = ?
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (tenant_id(), page_size, (selected_page - 1) * page_size),
        ).fetchall()
    return OutboundCampaignPage(
        items=[get_outbound_campaign(row[0]) for row in rows],
        total=total,
        page=selected_page,
        page_size=page_size,
        pages=pages,
    )


@app.get("/api/outbound-campaigns/{campaign_id}/calls", response_model=list[OutboundCall])
def outbound_campaign_calls(campaign_id: int) -> list[OutboundCall]:
    get_outbound_campaign(campaign_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM outbound_calls
            WHERE campaign_id = ? AND tenant_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (campaign_id, tenant_id()),
        ).fetchall()
    return [row_to_outbound_call(row) for row in rows]


@app.post("/api/outbound-campaigns/{campaign_id}/cancel", response_model=OutboundCampaign)
def cancel_outbound_campaign(campaign_id: int) -> OutboundCampaign:
    now = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        found = conn.execute(
            "SELECT status FROM outbound_campaigns WHERE id = ? AND tenant_id = ?", (campaign_id, tenant_id())
        ).fetchone()
        if not found:
            raise HTTPException(status_code=404, detail="Campagna non trovata")
        if found[0] in {"queued", "running"}:
            conn.execute(
                """
                UPDATE outbound_campaigns
                SET status = 'cancelled', completed_at = ?, updated_at = ? WHERE id = ?
                """,
                (now, now, campaign_id),
            )
            conn.execute(
                """
                UPDATE outbound_campaign_items
                SET status = 'cancelled', completed_at = ?
                WHERE campaign_id = ? AND status = 'pending'
                """,
                (now, campaign_id),
            )
            conn.commit()
    return get_outbound_campaign(campaign_id)


@app.delete("/api/outbound-campaigns/{campaign_id}")
def delete_outbound_campaign(campaign_id: int) -> dict[str, int]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        found = conn.execute(
            "SELECT id FROM outbound_campaigns WHERE id = ? AND tenant_id = ?", (campaign_id, tenant_id())
        ).fetchone()
        if not found:
            raise HTTPException(status_code=404, detail="Campagna non trovata")
        conn.execute(
            """
            UPDATE outbound_calls
            SET campaign_id = NULL, campaign_item_id = NULL
            WHERE campaign_id = ?
            """,
            (campaign_id,),
        )
        conn.execute(
            "DELETE FROM outbound_campaign_items WHERE campaign_id = ?", (campaign_id,)
        )
        cursor = conn.execute(
            "DELETE FROM outbound_campaigns WHERE id = ?", (campaign_id,)
        )
        conn.commit()
    OUTBOUND_RECONCILE_CHECKS.pop(campaign_id, None)
    return {"deleted": cursor.rowcount}


@app.get("/api/outbound-calls", response_model=list[OutboundCall])
def list_outbound_calls() -> list[OutboundCall]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM outbound_calls WHERE tenant_id = ? ORDER BY created_at DESC, id DESC LIMIT 100",
            (tenant_id(),),
        ).fetchall()
    return [row_to_outbound_call(row) for row in rows]


@app.delete("/api/outbound-calls")
def delete_all_outbound_calls() -> dict[str, int]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute("DELETE FROM outbound_calls WHERE tenant_id = ?", (tenant_id(),))
        conn.commit()
    return {"deleted": cursor.rowcount}


def insert_appointment(payload: AppointmentIn) -> Appointment:
    ensure_storage()
    created_at = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            INSERT INTO appointments (customer_name, phone, date, time, notes, created_at, tenant_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.customer_name.strip(),
                payload.phone.strip() if payload.phone else None,
                payload.date.strip(),
                payload.time.strip(),
                payload.notes.strip() if payload.notes else None,
                created_at,
                tenant_id(),
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM appointments WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
    return row_to_appointment(row)


@app.post("/api/appointments", response_model=Appointment)
def create_appointment(payload: AppointmentIn) -> Appointment:
    return insert_appointment(payload)


@app.get("/api/appointments", response_model=list[Appointment])
def list_appointments() -> list[Appointment]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM appointments WHERE tenant_id = ? ORDER BY date ASC, time ASC, id DESC",
            (tenant_id(),),
        ).fetchall()
    return [row_to_appointment(row) for row in rows]


@app.delete("/api/appointments")
def delete_all_appointments() -> dict[str, int]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute("DELETE FROM appointments WHERE tenant_id = ?", (tenant_id(),))
        conn.commit()
    return {"deleted": cursor.rowcount}


@app.get("/api/outbound-contacts", response_model=list[OutboundContact])
def list_outbound_contacts() -> list[OutboundContact]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM outbound_contacts WHERE tenant_id = ? ORDER BY reference COLLATE NOCASE, id",
            (tenant_id(),),
        ).fetchall()
    return [row_to_outbound_contact(row) for row in rows]


@app.post("/api/outbound-contacts", response_model=OutboundContact)
def create_outbound_contact(payload: OutboundContactIn) -> OutboundContact:
    ensure_storage()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            INSERT INTO outbound_contacts (reference, phone, created_at, updated_at, tenant_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (payload.reference.strip(), normalize_phone_number(payload.phone), now, now, tenant_id()),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM outbound_contacts WHERE id = ?",
            (cursor.lastrowid,),
        ).fetchone()
    return row_to_outbound_contact(row)


@app.post("/api/outbound-contacts/import", response_model=ContactImportResult)
async def import_outbound_contacts(file: UploadFile = File(...)) -> ContactImportResult:
    ensure_storage()
    contents = await file.read()
    if len(contents) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="CSV troppo grande")
    try:
        decoded = contents.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            decoded = contents.decode("latin-1")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail="Codifica CSV non supportata") from exc
    try:
        dialect = csv.Sniffer().sniff(decoded[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(StringIO(decoded), dialect=dialect)
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="Il CSV non contiene intestazioni")
    aliases = {str(name).strip().lower(): name for name in reader.fieldnames}
    reference_key = next((aliases[key] for key in ("riferimento", "reference", "nome", "name", "ragione sociale") if key in aliases), None)
    phone_key = next((aliases[key] for key in ("telefono", "phone", "numero", "cellulare") if key in aliases), None)
    if not reference_key or not phone_key:
        raise HTTPException(
            status_code=400,
            detail="Servono le colonne riferimento (o nome) e telefono",
        )
    imported = 0
    skipped = 0
    errors: list[str] = []
    now = utc_now()
    with sqlite3.connect(DB_PATH) as conn:
        existing = {
            row[0] for row in conn.execute(
                "SELECT phone FROM outbound_contacts WHERE tenant_id = ?", (tenant_id(),)
            ).fetchall()
        }
        for line_number, row in enumerate(reader, start=2):
            reference = str(row.get(reference_key) or "").strip()
            raw_phone = str(row.get(phone_key) or "").strip()
            if not reference or not raw_phone:
                skipped += 1
                errors.append(f"Riga {line_number}: riferimento o telefono mancante")
                continue
            try:
                phone = normalize_phone_number(raw_phone)
            except HTTPException as exc:
                skipped += 1
                errors.append(f"Riga {line_number}: {exc.detail}")
                continue
            if phone in existing:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO outbound_contacts (reference, phone, created_at, updated_at, tenant_id) VALUES (?, ?, ?, ?, ?)",
                (reference[:160], phone, now, now, tenant_id()),
            )
            existing.add(phone)
            imported += 1
        conn.commit()
    return ContactImportResult(imported=imported, skipped=skipped, errors=errors[:50])


@app.put("/api/outbound-contacts/{contact_id}", response_model=OutboundContact)
def update_outbound_contact(
    contact_id: int,
    payload: OutboundContactIn,
) -> OutboundContact:
    ensure_storage()
    now = datetime.utcnow().isoformat(timespec="seconds") + "Z"
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id FROM outbound_contacts WHERE id = ? AND tenant_id = ?",
            (contact_id, tenant_id()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Contatto non trovato")

        conn.execute(
            """
            UPDATE outbound_contacts
            SET reference = ?, phone = ?, updated_at = ?
            WHERE id = ?
            """,
            (payload.reference.strip(), normalize_phone_number(payload.phone), now, contact_id),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM outbound_contacts WHERE id = ? AND tenant_id = ?",
            (contact_id, tenant_id()),
        ).fetchone()
    return row_to_outbound_contact(updated)


@app.delete("/api/outbound-contacts/{contact_id}")
def delete_outbound_contact(contact_id: int) -> dict[str, int]:
    ensure_storage()
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.execute(
            "DELETE FROM outbound_contacts WHERE id = ? AND tenant_id = ?",
            (contact_id, tenant_id()),
        )
        conn.commit()
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Contatto non trovato")
    return {"deleted": cursor.rowcount}


def inbound_demo_config() -> dict[str, Any] | None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM inbound_demo_configs WHERE tenant_id = ?", (tenant_id(),)).fetchone()
    return dict(row) if row else None


def ensure_demo_access(request: Request) -> None:
    if not request_user(request).can_inbound:
        raise HTTPException(status_code=403, detail="Demo inbound non autorizzata")


@app.get("/api/inbound-demo")
def get_inbound_demo(request: Request) -> dict[str, Any]:
    ensure_demo_access(request)
    config = inbound_demo_config()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        calls = conn.execute("""
            SELECT conversation_id, agent_id, caller, outcome, completed_at, callback_status,
                   simulated, history_hidden, transcript <> '' AS has_transcript
            FROM inbound_demo_calls WHERE tenant_id = ? AND (history_hidden = 0 OR callback_status = 'pending')
            ORDER BY (callback_status = 'pending') DESC, completed_at DESC, rowid DESC LIMIT 100
        """, (tenant_id(),)).fetchall()
        contacts = conn.execute(
            "SELECT name, phone FROM inbound_demo_contacts WHERE tenant_id = ? ORDER BY name, phone",
            (tenant_id(),),
        ).fetchall() if request_user(request).role in {"admin", "superadmin"} else []
    return {"config": config, "calls": [dict(row) for row in calls], "contacts": [dict(row) for row in contacts]}


@app.post("/api/inbound-demo/clear/{target}")
def clear_inbound_demo(target: str, request: Request) -> dict[str, Any]:
    ensure_demo_access(request)
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        if target == "history":
            conn.execute("UPDATE inbound_demo_calls SET history_hidden = 1 WHERE tenant_id = ?", (tenant_id(),))
        elif target == "callbacks":
            conn.execute(
                "UPDATE inbound_demo_calls SET callback_status = 'done' WHERE tenant_id = ? AND callback_status = 'pending'",
                (tenant_id(),),
            )
        else:
            raise HTTPException(status_code=404, detail="Sezione non trovata")
    return get_inbound_demo(request)


@app.put("/api/inbound-demo/contacts")
def save_inbound_demo_contact(payload: InboundDemoContact, request: Request) -> dict[str, Any]:
    ensure_demo_access(request)
    ensure_admin(request_user(request))
    name = " ".join(payload.name.split())
    if not name or not all(char.isalpha() or char in " .-'’" for char in name):
        raise HTTPException(status_code=400, detail="Nome del contatto non valido")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO inbound_demo_contacts (tenant_id, phone, name) VALUES (?, ?, ?)
            ON CONFLICT(tenant_id, phone) DO UPDATE SET name = excluded.name
        """, (tenant_id(), payload.phone, name))
    return get_inbound_demo(request)


@app.delete("/api/inbound-demo/contacts/{phone}")
def delete_inbound_demo_contact(phone: str, request: Request) -> dict[str, Any]:
    ensure_demo_access(request)
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM inbound_demo_contacts WHERE tenant_id = ? AND phone = ?", (tenant_id(), phone))
    return get_inbound_demo(request)


def normalize_demo_caller(value: str | None) -> str | None:
    phone = re.sub(r"[\s().-]", "", value or "")
    if phone.startswith("00"):
        phone = "+" + phone[2:]
    return phone if re.fullmatch(r"\+[1-9][0-9]{6,14}", phone) else None


def pin_inbound_demo_scope(conversation_id: str | None, config: dict[str, Any]) -> str:
    if not conversation_id:
        return config["source"]
    now = int(time.time())
    key = (tenant_id(), config["agent_id"], conversation_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM inbound_demo_scopes WHERE tenant_id = ? AND expires_at <= ?", (tenant_id(), now))
        conn.execute("""
            INSERT INTO inbound_demo_scopes (tenant_id, agent_id, conversation_id, source, expires_at)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(tenant_id, agent_id, conversation_id) DO NOTHING
        """, (*key, config["source"], now + 86400))
        return conn.execute(
            "SELECT source FROM inbound_demo_scopes WHERE tenant_id = ? AND agent_id = ? AND conversation_id = ?", key,
        ).fetchone()[0]


@app.post("/api/tools/inbound-demo/initiation")
def inbound_demo_initiation(
    payload: InboundDemoInitiation,
    x_jk_automa_key: str | None = Header(default=None, alias="X-JK-Automa-Key"),
) -> dict[str, Any]:
    require_tool_secret(x_jk_automa_key)
    config = inbound_demo_config()
    result: dict[str, Any] = {"type": "conversation_initiation_client_data", "dynamic_variables": {}}
    if not config or payload.agent_id != config["agent_id"]:
        return result
    if payload.called_number and normalize_demo_caller(payload.called_number) != config["number"]:
        return result
    pin_inbound_demo_scope(payload.conversation_id, config)
    phone = normalize_demo_caller(payload.caller_id)
    if not phone:
        return result
    with sqlite3.connect(DB_PATH) as conn:
        contact = conn.execute(
            "SELECT name FROM inbound_demo_contacts WHERE tenant_id = ? AND phone = ?", (tenant_id(), phone)
        ).fetchone()
    if contact:
        result["conversation_config_override"] = {
            "agent": {"first_message": f"Buongiorno, {contact[0]}. Al momento i nostri operatori sono impegnati. Nel frattempo posso rispondere alle sue domande su Aquafarma"}
        }
    return result


@app.get("/api/inbound-demo/calls/{conversation_id}/transcript")
def get_inbound_demo_transcript(conversation_id: str, request: Request) -> dict[str, str]:
    ensure_demo_access(request)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT transcript FROM inbound_demo_calls WHERE tenant_id = ? AND conversation_id = ?",
            (tenant_id(), conversation_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Chiamata non trovata")
    return {"transcript": row[0]}


@app.put("/api/inbound-demo/scenario")
def set_inbound_demo_scenario(request: Request, auto_callback: bool) -> dict[str, Any]:
    ensure_demo_access(request)
    ensure_admin(request_user(request))
    with sqlite3.connect(DB_PATH) as conn:
        if not conn.execute("UPDATE inbound_demo_configs SET auto_callback = ? WHERE tenant_id = ?",
                            (int(auto_callback), tenant_id())).rowcount:
            raise HTTPException(status_code=409, detail="Configura prima il numero demo")
    return get_inbound_demo(request)


@app.put("/api/inbound-demo")
def put_inbound_demo(payload: InboundDemoConfig, request: Request) -> dict[str, Any]:
    ensure_demo_access(request)
    ensure_admin(request_user(request))
    if payload.source != "all":
        if not re.fullmatch(r"(document|module|area):[1-9][0-9]{0,17}", payload.source):
            raise HTTPException(status_code=400, detail="Seleziona un documento, un modulo, un'area o tutte le fonti")
        ensure_known_source(payload.source)
    if payload.agent_id not in {agent.agent_id for agent in list_elevenlabs_agents()}:
        raise HTTPException(status_code=400, detail="Agente demo non configurato")
    config = get_elevenlabs_config_payload()
    if payload.agent_id in {config.inbound_agent_id, config.outbound_agent_id, config.presentation_agent_id}:
        raise HTTPException(status_code=400, detail="Usa un agente dedicato alla demo")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO inbound_demo_configs (tenant_id, number, agent_id, source, transport, authentication)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id) DO UPDATE SET number = excluded.number, agent_id = excluded.agent_id,
                source = excluded.source, transport = excluded.transport, authentication = excluded.authentication
        """, (tenant_id(), payload.number, payload.agent_id, payload.source, payload.transport, payload.authentication))
    return get_inbound_demo(request)


@app.put("/api/inbound-demo/calls/{conversation_id}/callback/{action}")
def update_inbound_demo_callback(conversation_id: str, action: str, request: Request) -> dict[str, Any]:
    ensure_demo_access(request)
    if action not in {"simulate", "complete"}:
        raise HTTPException(status_code=400, detail="Azione non valida")
    before, after = ("none", "pending") if action == "simulate" else ("pending", "done")
    with sqlite3.connect(DB_PATH) as conn:
        updated = conn.execute("""
            UPDATE inbound_demo_calls SET callback_status = ?, simulated = 1
            WHERE tenant_id = ? AND conversation_id = ? AND callback_status = ?
              AND caller IS NOT NULL AND outcome = 'completed'
        """, (after, tenant_id(), conversation_id, before)).rowcount
        if not updated:
            raise HTTPException(status_code=409, detail="Richiamata non disponibile")
    return get_inbound_demo(request)


def save_inbound_demo_call(conversation_id: str, data: dict[str, Any], event_type: str, now: str) -> None:
    metadata = data.get("metadata") or {}
    phone = metadata.get("phone_call") or {}
    variables = (data.get("conversation_initiation_client_data") or {}).get("dynamic_variables") or {}
    caller = phone.get("external_number") or phone.get("from_number") or variables.get("system__caller_id")
    caller = caller if isinstance(caller, str) and re.fullmatch(r"\+?[0-9]{7,15}", caller) else None
    failed = event_type == "call_initiation_failure" or data.get("status") in {"failed", "error"}
    transcript = transcript_to_text(data.get("transcript"))
    demo = inbound_demo_config()
    simulate = bool(demo and demo["auto_callback"] and caller and not failed and transcript)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO inbound_demo_calls (tenant_id, conversation_id, agent_id, caller, outcome,
                                            completed_at, transcript, callback_status, simulated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, conversation_id) DO UPDATE SET transcript = excluded.transcript
            WHERE inbound_demo_calls.transcript = '' AND excluded.transcript <> ''
        """, (tenant_id(), conversation_id, data["agent_id"], caller,
              "failed" if failed else "completed", now, transcript,
              "pending" if simulate else "none", int(simulate)))


@app.post("/api/tools/search-knowledge")
@app.post("/api/tools/inbound-demo/search-knowledge")
def tool_search_knowledge(
    payload: ToolKnowledgeIn,
    request: Request,
    x_jk_automa_key: str | None = Header(default=None, alias="X-JK-Automa-Key"),
) -> dict[str, Any]:
    require_tool_secret(x_jk_automa_key)
    demo = inbound_demo_config()
    if request.url.path == "/api/tools/inbound-demo/search-knowledge" and (
        not demo or payload.agent_id != demo["agent_id"]
    ):
        raise HTTPException(status_code=403, detail="Agente demo non autorizzato")
    if demo and payload.agent_id == demo["agent_id"]:
        stored_scope = pin_inbound_demo_scope(payload.conversation_id, demo)
        source = None if stored_scope == "all" else stored_scope
        if source is not None and not resolve_scope_sources(source):
            return {"success": True, "message": "Fonte della demo non disponibile.", "results": []}
    else:
        source = resolve_tool_source(
            payload.conversation_id,
            payload.agent_id,
            payload.knowledge_source,
        )
    results = search_vector_chunks(payload.query.strip(), payload.limit, source)
    if not results:
        return {
            "success": True,
            "source": source or "tutte le fonti",
            "message": "Nessuna informazione pertinente trovata nella documentazione.",
            "results": [],
        }
    return {
        "success": True,
        "source": source or "tutte le fonti",
        "message": f"Trovati {len(results)} passaggi pertinenti.",
        "results": [
            {
                "source": result.source,
                "chunk": result.chunk_index + 1,
                "score": result.score,
                "text": result.text,
            }
            for result in results
        ],
    }


@app.post("/api/tools/schedule-appointment")
def tool_schedule_appointment(
    payload: AppointmentIn,
    x_jk_automa_key: str | None = Header(default=None, alias="X-JK-Automa-Key"),
) -> dict[str, Any]:
    require_tool_secret(x_jk_automa_key)
    appointment = insert_appointment(payload)
    return {
        "success": True,
        "message": (
            f"Appuntamento registrato per {appointment.customer_name} "
            f"il {appointment.date} alle {appointment.time}."
        ),
        "appointment": {
            "customer_name": appointment.customer_name,
            "phone": appointment.phone,
            "date": appointment.date,
            "time": appointment.time,
            "notes": appointment.notes,
        },
    }


def webhook_phone_details(data: dict[str, Any]) -> tuple[str, str | None]:
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return "Numero non disponibile", None
    body = metadata.get("body")
    if not isinstance(body, dict):
        body = metadata

    phone = (
        body.get("to_number")
        or body.get("To")
        or body.get("called_number")
        or "Numero non disponibile"
    )
    call_sid = body.get("call_sid") or body.get("CallSid")
    return str(phone), str(call_sid) if call_sid else None


@app.post("/api/webhooks/elevenlabs/post-call")
async def receive_elevenlabs_post_call(request: Request) -> dict[str, str]:
    ensure_storage()
    raw_body = await request.body()
    signature = request.headers.get("ElevenLabs-Signature")
    matched_tenant_id: int | None = None
    with sqlite3.connect(DB_PATH) as conn:
        secrets_by_tenant = conn.execute(
            "SELECT tenant_id, post_call_webhook_secret FROM tenant_configs"
        ).fetchall()
    for configured_tenant_id, configured_secret in secrets_by_tenant:
        try:
            verify_elevenlabs_signature(raw_body, signature, configured_secret)
            matched_tenant_id = configured_tenant_id
            break
        except HTTPException:
            continue
    if matched_tenant_id is None:
        raise HTTPException(status_code=401, detail="Firma ElevenLabs non valida")
    CURRENT_TENANT_ID.set(matched_tenant_id)
    try:
        event = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Payload JSON non valido") from exc

    event_type = event.get("type")
    data = event.get("data")
    if not isinstance(data, dict) or event_type not in {
        "post_call_transcription",
        "call_initiation_failure",
    }:
        return {"status": "ignored"}

    conversation_id = data.get("conversation_id")
    if not conversation_id:
        return {"status": "ignored"}

    now = utc_now()
    phone, metadata_call_sid = webhook_phone_details(data)
    call_sid = data.get("call_sid") or metadata_call_sid
    agent_id = str(data.get("agent_id") or "unknown")
    demo = inbound_demo_config()
    if demo and agent_id == demo["agent_id"]:
        save_inbound_demo_call(str(conversation_id), data, event_type, now)
        return {"status": "ok"}
    agent_name = str(data.get("agent_name") or "Chiamata ElevenLabs")
    transcript = data.get("transcript")
    transcript_text = transcript_to_text(transcript)
    if event_type == "call_initiation_failure":
        status = "failed"
        error = str(data.get("failure_reason") or "Avvio chiamata fallito")
        completed_at = now
    else:
        status = str(data.get("status") or "completed")
        error = None
        completed_at = now

    campaign_to_advance: int | None = None
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        existing = conn.execute(
            """
            SELECT id, campaign_id, campaign_item_id, completed_at, created_at,
                   source, operator_username
            FROM outbound_calls WHERE conversation_id = ?
            """,
            (conversation_id,),
        ).fetchone()
        # Source resolution can initialize storage on a separate connection.
        usage_channel = "outbound" if existing else usage_channel_for_agent(agent_id)
        metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        metadata_started = metadata.get("start_time_unix_secs")
        if existing:
            usage_started_at = existing["created_at"]
            usage_source = existing["source"]
            usage_operator_username = existing["operator_username"]
        elif isinstance(metadata_started, (int, float)):
            usage_started_at = datetime.utcfromtimestamp(metadata_started).isoformat(timespec="seconds") + "Z"
            usage_source = resolve_tool_source(conversation_id, agent_id, None)
            usage_operator_username = None
        else:
            usage_started_at = now
            usage_source = resolve_tool_source(conversation_id, agent_id, None)
            usage_operator_username = None
        if existing:
            conn.execute(
                """
                UPDATE outbound_calls
                SET call_sid = COALESCE(?, call_sid), status = ?, transcript_json = ?,
                    transcript_text = ?, error = ?, updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (
                    call_sid,
                    status,
                    json.dumps(transcript, ensure_ascii=False) if transcript else None,
                    transcript_text,
                    error,
                    now,
                    completed_at,
                    existing["id"],
                ),
            )
            if existing["campaign_id"] and existing["campaign_item_id"] and not existing["completed_at"]:
                item_status = "failed" if status == "failed" else "completed"
                conn.execute(
                    """
                    UPDATE outbound_campaign_items
                    SET status = ?, conversation_id = ?, error = ?, completed_at = ?
                    WHERE id = ? AND status = 'calling'
                    """,
                    (
                        item_status,
                        conversation_id,
                        error,
                        now,
                        existing["campaign_item_id"],
                    ),
                )
                if conn.total_changes > 1:
                    counter = "failed_count" if item_status == "failed" else "completed_count"
                    conn.execute(
                        f"""
                        UPDATE outbound_campaigns
                        SET {counter} = {counter} + 1, updated_at = ? WHERE id = ?
                        """,
                        (now, existing["campaign_id"]),
                    )
                    campaign_to_advance = existing["campaign_id"]
        else:
            conn.execute(
                """
                INSERT INTO outbound_calls (
                    contact_id, reference, phone, agent_id, agent_phone_number_id,
                    source, conversation_id, call_sid, status, transcript_json,
                    transcript_text, error, created_at, updated_at, completed_at, tenant_id
                ) VALUES (NULL, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    agent_name,
                    phone,
                    agent_id,
                    conversation_id,
                    call_sid,
                    status,
                    json.dumps(transcript, ensure_ascii=False) if transcript else None,
                    transcript_text,
                    error,
                    now,
                    now,
                    completed_at,
                    tenant_id(),
                ),
            )
        upsert_usage_event(
            conn,
            channel=usage_channel,
            origin="phone",
            conversation_id=conversation_id,
            agent_id=agent_id,
            source=usage_source,
            operator_username=usage_operator_username,
            status="failed" if status == "failed" else "completed",
            started_at=usage_started_at,
            completed_at=completed_at,
            duration_seconds=webhook_duration_seconds(data, usage_started_at, completed_at),
            metadata=metadata,
        )
        conn.commit()
    if campaign_to_advance:
        await advance_outbound_campaign(campaign_to_advance)
    return {"status": "received"}
