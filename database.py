"""SQLite connection management, schema, and one-time data migrations."""

from __future__ import annotations

import os
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = Path(os.environ.get("RESEARCH_AGENT_DATA_DIR", ROOT / "data")).expanduser()
DB_PATH = DATA / "research.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    parent_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    agent_guidance TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL DEFAULT 'web',
    overall_rating REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    summary TEXT NOT NULL DEFAULT '',
    bias_note TEXT NOT NULL DEFAULT '',
    access_note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    last_seen TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_documents (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    PRIMARY KEY(conversation_id,document_id)
);
CREATE TABLE IF NOT EXISTS document_topics (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    usefulness REAL NOT NULL DEFAULT 0,
    feedback_count INTEGER NOT NULL DEFAULT 0,
    last_rating INTEGER,
    PRIMARY KEY(document_id, topic_id)
);
CREATE TABLE IF NOT EXISTS source_topics (
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    usefulness REAL NOT NULL DEFAULT 0,
    feedback_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(source_id, topic_id)
);
CREATE TABLE IF NOT EXISTS conversation_topics (
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    PRIMARY KEY(conversation_id, topic_id)
);
"""

SCHEMA_VERSION = 2


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    """Open a configured connection and always commit/rollback and close it."""
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=5.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 5000")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _migrate_legacy_data(db: sqlite3.Connection) -> None:
    """Upgrade databases created before versioned migrations were introduced."""
    topic_columns = {row["name"] for row in db.execute("PRAGMA table_info(topics)")}
    if "agent_guidance" not in topic_columns:
        db.execute("ALTER TABLE topics ADD COLUMN agent_guidance TEXT NOT NULL DEFAULT ''")
    feedback_columns = {row["name"] for row in db.execute("PRAGMA table_info(document_topics)")}
    if "last_rating" not in feedback_columns:
        db.execute("ALTER TABLE document_topics ADD COLUMN last_rating INTEGER")

    # Older versions counted repeated clicks as separate votes. Preserve their
    # direction while normalizing them to the current one-response-per-user model.
    db.execute("""UPDATE document_topics SET last_rating=CASE WHEN usefulness>0 THEN 1 ELSE -1 END,
        usefulness=CASE WHEN usefulness>0 THEN 1 ELSE -1 END,feedback_count=1
        WHERE feedback_count>0 AND last_rating IS NULL AND usefulness<>0""")
    db.execute("""UPDATE source_topics SET
        usefulness=COALESCE((SELECT AVG(dt.usefulness) FROM document_topics dt JOIN documents d ON d.id=dt.document_id
            WHERE d.source_id=source_topics.source_id AND dt.topic_id=source_topics.topic_id AND dt.last_rating IS NOT NULL),0),
        feedback_count=(SELECT COUNT(*) FROM document_topics dt JOIN documents d ON d.id=dt.document_id
            WHERE d.source_id=source_topics.source_id AND dt.topic_id=source_topics.topic_id AND dt.last_rating IS NOT NULL)""")
    db.execute("""UPDATE sources SET overall_rating=COALESCE((SELECT AVG(st.usefulness) FROM source_topics st
        WHERE st.source_id=sources.id AND st.feedback_count>0),0)""")

    # Older versions did not always record document links on conversations.
    for message in db.execute("SELECT conversation_id,content FROM messages WHERE role='assistant'"):
        try:
            answer = json.loads(message["content"])
        except (ValueError, TypeError):
            continue
        if not isinstance(answer, dict):
            continue
        for source in answer.get("sources", []):
            if not isinstance(source, dict):
                continue
            document_id = source.get("document_id")
            if not document_id and source.get("url"):
                found = db.execute("SELECT id FROM documents WHERE url=?", (source["url"],)).fetchone()
                document_id = found["id"] if found else None
            if document_id:
                db.execute("INSERT OR IGNORE INTO conversation_documents(conversation_id,document_id) VALUES(?,?)",
                           (message["conversation_id"], document_id))


def _create_indexes(db: sqlite3.Connection) -> None:
    """Add indexes for frequent history, topic, and relationship lookups."""
    statements = (
        "CREATE INDEX IF NOT EXISTS idx_messages_conversation_id_id ON messages(conversation_id,id)",
        "CREATE INDEX IF NOT EXISTS idx_conversations_topic_updated ON conversations(topic_id,updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_topics_parent ON topics(parent_id)",
        "CREATE INDEX IF NOT EXISTS idx_document_topics_topic_usefulness ON document_topics(topic_id,usefulness DESC,document_id)",
        "CREATE INDEX IF NOT EXISTS idx_source_topics_topic_source ON source_topics(topic_id,source_id)",
        "CREATE INDEX IF NOT EXISTS idx_conversation_topics_topic_conversation ON conversation_topics(topic_id,conversation_id)",
        "CREATE INDEX IF NOT EXISTS idx_conversation_documents_document_conversation ON conversation_documents(document_id,conversation_id)",
        "CREATE INDEX IF NOT EXISTS idx_documents_source_status ON documents(source_id,status)",
    )
    for statement in statements:
        db.execute(statement)


def init_db() -> None:
    """Create the schema and apply each data/index migration once."""
    DATA.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        # WAL lets readers proceed while a write is in flight. This is persistent
        # database configuration, so set it outside the schema transaction.
        db.execute("PRAGMA journal_mode = WAL")
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Research memory database version {version} is newer than this app supports ({SCHEMA_VERSION})."
            )
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        if version < 1:
            _migrate_legacy_data(db)
        if version < 2:
            _create_indexes(db)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
