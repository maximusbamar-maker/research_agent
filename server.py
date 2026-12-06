"""Local research companion: a small SQLite-backed chat and research server."""

from __future__ import annotations

import json
import errno
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from research_agents import ResearchAgents

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = Path(os.environ.get("RESEARCH_AGENT_DATA_DIR", ROOT / "data")).expanduser()
DB_PATH = DATA / "research.sqlite3"
VAULT = DATA / "Obsidian"
research_agents = ResearchAgents(ROOT, DATA)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init_db() -> None:
    with connect() as db:
        db.executescript("""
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
        """)
        topic_columns = {row["name"] for row in db.execute("PRAGMA table_info(topics)")}
        if "agent_guidance" not in topic_columns:
            db.execute("ALTER TABLE topics ADD COLUMN agent_guidance TEXT NOT NULL DEFAULT ''")
        feedback_columns = {row["name"] for row in db.execute("PRAGMA table_info(document_topics)")}
        if "last_rating" not in feedback_columns:
            db.execute("ALTER TABLE document_topics ADD COLUMN last_rating INTEGER")
        # Older versions counted repeated clicks as separate votes. Collapse clear
        # unanimous ratings into one saved response for this person and topic.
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
        for message in db.execute("SELECT conversation_id,content FROM messages WHERE role='assistant'"):
            try:
                answer = json.loads(message["content"])
            except (json.JSONDecodeError, TypeError):
                continue
            for source in answer.get("sources", []):
                document_id = source.get("document_id")
                if not document_id and source.get("url"):
                    found = db.execute("SELECT id FROM documents WHERE url=?", (source["url"],)).fetchone()
                    document_id = found["id"] if found else None
                if document_id:
                    db.execute("INSERT OR IGNORE INTO conversation_documents(conversation_id,document_id) VALUES(?,?)", (message["conversation_id"], document_id))


def clean_topic(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip()[:80] or "General research"


def topic_slug(name: str) -> str:
    return re.sub(r"[^\w-]+", "-", name, flags=re.UNICODE).strip("-") or "topic"


def get_topic(db: sqlite3.Connection, name: str, parent_id: int | None = None) -> int:
    name = clean_topic(name)
    row = db.execute("SELECT id FROM topics WHERE name = ?", (name,)).fetchone()
    if row:
        if parent_id:
            db.execute("UPDATE topics SET parent_id = COALESCE(parent_id, ?) WHERE id = ?", (parent_id, row["id"]))
        return int(row["id"])
    cur = db.execute("INSERT INTO topics(name,parent_id,created_at) VALUES(?,?,?)", (name, parent_id, now()))
    return int(cur.lastrowid)


def topic_lineage(db: sqlite3.Connection, topic_id: int | None) -> set[int]:
    lineage: set[int] = set()
    current = topic_id
    while current is not None and current not in lineage:
        lineage.add(int(current))
        row = db.execute("SELECT parent_id FROM topics WHERE id=?", (current,)).fetchone()
        current = row["parent_id"] if row else None
    return lineage


def recalculate_source_ratings(db: sqlite3.Connection, source_ids: set[int], topic_ids: set[int]) -> None:
    for source_id in source_ids:
        for topic_id in topic_ids:
            aggregate = db.execute("""SELECT AVG(dt.usefulness) score,COUNT(*) n FROM document_topics dt
                JOIN documents d ON d.id=dt.document_id WHERE d.source_id=? AND dt.topic_id=? AND dt.last_rating IS NOT NULL""",
                (source_id, topic_id)).fetchone()
            db.execute("""INSERT INTO source_topics(source_id,topic_id,usefulness,feedback_count) VALUES(?,?,?,?)
                ON CONFLICT(source_id,topic_id) DO UPDATE SET usefulness=excluded.usefulness,feedback_count=excluded.feedback_count""",
                (source_id, topic_id, aggregate["score"] or 0, aggregate["n"]))
        overall = db.execute("SELECT AVG(usefulness) score FROM source_topics WHERE source_id=? AND feedback_count>0", (source_id,)).fetchone()["score"]
        db.execute("UPDATE sources SET overall_rating=? WHERE id=?", (overall or 0, source_id))


def move_conversation_documents(db: sqlite3.Connection, conversation_id: str, old_topic_id: int | None, new_topic_id: int | None) -> None:
    if not new_topic_id or new_topic_id == old_topic_id:
        return
    document_ids = {row["document_id"] for row in db.execute("SELECT document_id FROM conversation_documents WHERE conversation_id=?", (conversation_id,))}
    if not document_ids:
        # Older conversations may predate the conversation-to-document index.
        for message in db.execute("SELECT content FROM messages WHERE conversation_id=? AND role='assistant'", (conversation_id,)):
            try:
                answer = json.loads(message["content"])
            except (json.JSONDecodeError, TypeError):
                continue
            for source in answer.get("sources", []):
                document_id = source.get("document_id")
                if not document_id and source.get("url"):
                    found = db.execute("SELECT id FROM documents WHERE url=?", (source["url"],)).fetchone()
                    document_id = found["id"] if found else None
                if document_id:
                    document_ids.add(int(document_id))
                    db.execute("INSERT OR IGNORE INTO conversation_documents(conversation_id,document_id) VALUES(?,?)", (conversation_id, document_id))
    if not document_ids:
        return

    old_scope = topic_lineage(db, old_topic_id)
    new_scope = topic_lineage(db, new_topic_id)
    related_topics = {row["topic_id"] for row in db.execute("SELECT topic_id FROM conversation_topics WHERE conversation_id=?", (conversation_id,))}
    sources_to_recalculate: set[int] = set()

    for document_id in document_ids:
        document = db.execute("SELECT source_id FROM documents WHERE id=?", (document_id,)).fetchone()
        if not document:
            continue
        source_id = int(document["source_id"])
        sources_to_recalculate.add(source_id)
        old_feedback = None
        for topic_id in sorted(old_scope, key=lambda value: value != old_topic_id):
            old_feedback = db.execute("SELECT usefulness,feedback_count,last_rating FROM document_topics WHERE document_id=? AND topic_id=?", (document_id, topic_id)).fetchone()
            if old_feedback:
                break
        for topic_id in new_scope:
            db.execute("""INSERT OR IGNORE INTO document_topics(document_id,topic_id,usefulness,feedback_count,last_rating)
                VALUES(?,?,?,?,?)""", (document_id, topic_id,
                    old_feedback["usefulness"] if old_feedback else 0,
                    old_feedback["feedback_count"] if old_feedback else 0,
                    old_feedback["last_rating"] if old_feedback else None))

        for topic_id in old_scope - new_scope - related_topics:
            other_use = db.execute("""WITH RECURSIVE topic_tree(id) AS (
                    SELECT ? UNION ALL SELECT t.id FROM topics t JOIN topic_tree tree ON t.parent_id=tree.id
                )
                SELECT 1 FROM conversation_documents cd JOIN conversations c ON c.id=cd.conversation_id
                WHERE cd.document_id=? AND c.id<>? AND (
                    c.topic_id IN (SELECT id FROM topic_tree) OR EXISTS(
                        SELECT 1 FROM conversation_topics ct WHERE ct.conversation_id=c.id AND ct.topic_id=?
                    )
                ) LIMIT 1""", (topic_id, document_id, conversation_id, topic_id)).fetchone()
            if not other_use:
                db.execute("DELETE FROM document_topics WHERE document_id=? AND topic_id=?", (document_id, topic_id))

    affected_topics = old_scope | new_scope
    recalculate_source_ratings(db, sources_to_recalculate, affected_topics)

    # Keep feedback controls scoped to the new topic when the saved answer is reopened.
    for row in db.execute("SELECT id,content FROM messages WHERE conversation_id=? AND role='assistant'", (conversation_id,)):
        try:
            answer = json.loads(row["content"])
        except (json.JSONDecodeError, TypeError):
            continue
        changed = False
        for source in answer.get("sources", []):
            if source.get("document_id") in document_ids:
                source["topic_id"] = new_topic_id
                changed = True
        if changed:
            db.execute("UPDATE messages SET content=? WHERE id=?", (json.dumps(answer, ensure_ascii=False), row["id"]))
    destination_ids = sorted(new_scope)
    db.execute("DELETE FROM conversation_topics WHERE conversation_id=? AND topic_id IN (%s)" % ",".join("?" for _ in destination_ids), (conversation_id, *destination_ids))


def save_research(conversation_id: str, user_text: str, result: dict) -> dict:
    with connect() as db:
        conv = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if not conv:
            raise ValueError("Conversation was not found.")
        is_new_conversation = not conv["topic_id"]
        if is_new_conversation:
            main_topic_name = clean_topic(result.get("topic", "General research"))
            known_main = db.execute("SELECT id FROM topics WHERE name=? COLLATE NOCASE", (main_topic_name,)).fetchone()
            main_topic_id = get_topic(db, main_topic_name)
            if not known_main:
                guidance = str(result.get("topic_guidance", "")).strip()[:500] or f"Use this topic for questions and research about {main_topic_name}; exclude unrelated subjects."
                db.execute("UPDATE topics SET agent_guidance=? WHERE id=?", (guidance, main_topic_id))
            assigned_topic_id = main_topic_id
            prior_topic_conversations = db.execute("""SELECT COUNT(DISTINCT c.id) n FROM conversations c
                JOIN topics t ON t.id=c.topic_id WHERE c.topic_id=? OR t.parent_id=?""", (main_topic_id, main_topic_id)).fetchone()["n"]
            subtopics = [clean_topic(name) for name in result.get("subtopics", []) if clean_topic(name).casefold() != clean_topic(result.get("topic", "")).casefold()]
            if prior_topic_conversations >= 2 and subtopics:
                subtopic_name = subtopics[0]
                existing_subtopic = db.execute("SELECT id FROM topics WHERE name=? COLLATE NOCASE", (subtopic_name,)).fetchone()
                assigned_topic_id = get_topic(db, subtopic_name, parent_id=main_topic_id)
                if not existing_subtopic:
                    guidance = str(result.get("subtopic_guidance", "")).strip()[:500] or f"Use this subtopic for research about {subtopic_name} within {main_topic_name}."
                    db.execute("UPDATE topics SET agent_guidance=? WHERE id=?", (guidance, assigned_topic_id))
            result["subtopics"] = [subtopics[0]] if assigned_topic_id != main_topic_id else []
            db.execute("UPDATE conversations SET topic_id=? WHERE id=?", (assigned_topic_id, conversation_id))
        else:
            assigned_topic_id = int(conv["topic_id"])
            current_topic = db.execute("SELECT parent_id FROM topics WHERE id=?", (assigned_topic_id,)).fetchone()
            main_topic_id = int(current_topic["parent_id"] or assigned_topic_id)
            result["subtopics"] = []

        # Guidance belongs to the topic record; don't expose it in saved answers.
        result.pop("topic_guidance", None)
        result.pop("subtopic_guidance", None)

        # Related labels may link to topics already in memory, but never create new sidebar entries.
        related_topic_names = []
        topic_ids = {main_topic_id, assigned_topic_id}
        for related in result.get("related_topics", []):
            related = clean_topic(related)
            existing = db.execute("SELECT id FROM topics WHERE name=? COLLATE NOCASE", (related,)).fetchone()
            if existing and int(existing["id"]) not in topic_ids:
                related_id = int(existing["id"])
                related_topic_names.append(related)
                db.execute("INSERT OR IGNORE INTO conversation_topics VALUES(?,?)", (conversation_id, related_id))
                topic_ids.add(related_id)
        result["related_topics"] = related_topic_names
        db.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)", (conversation_id, "user", user_text, now()))
        db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now(), conversation_id))
        if conv["title"] == "New conversation":
            db.execute("UPDATE conversations SET title=? WHERE id=?", (result.get("title") or user_text[:64], conversation_id))
        for doc in result.get("sources", []):
            url = doc.get("url", "")
            if not research_agents.safe_public_url(url):
                continue
            source_name = doc.get("source_name") or urlparse(url).hostname or "Web source"
            source_url = f"https://{urlparse(url).hostname}/"
            db.execute("""INSERT INTO sources(name,url,source_type,created_at,last_seen) VALUES(?,?,?,?,?)
                ON CONFLICT(url) DO UPDATE SET name=excluded.name,last_seen=excluded.last_seen""", (source_name, source_url, doc.get("type", "web"), now(), now()))
            source_id = db.execute("SELECT id FROM sources WHERE url=?", (source_url,)).fetchone()["id"]
            db.execute("""INSERT INTO documents(source_id,title,url,summary,bias_note,access_note,last_seen,created_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET title=excluded.title,summary=excluded.summary,
                bias_note=excluded.bias_note,access_note=excluded.access_note,last_seen=excluded.last_seen,status='active'""",
                (source_id, doc.get("title", "Untitled"), url, doc.get("summary", ""), doc.get("bias", ""), doc.get("access", ""), now(), now()))
            document_id = db.execute("SELECT id FROM documents WHERE url=?", (url,)).fetchone()["id"]
            db.execute("INSERT OR IGNORE INTO conversation_documents(conversation_id,document_id) VALUES(?,?)", (conversation_id, document_id))
            doc["document_id"] = int(document_id)
            doc["topic_id"] = assigned_topic_id
            for linked_topic_id in topic_ids:
                db.execute("INSERT OR IGNORE INTO document_topics(document_id,topic_id) VALUES(?,?)", (document_id, linked_topic_id))
                db.execute("INSERT OR IGNORE INTO source_topics(source_id,topic_id) VALUES(?,?)", (source_id, linked_topic_id))
        db.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)", (conversation_id, "assistant", json.dumps(result, ensure_ascii=False), now()))
        db.commit()
    export_obsidian()
    return result


def export_obsidian() -> None:
    VAULT.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        topics = db.execute("SELECT * FROM topics ORDER BY name").fetchall()
        docs = db.execute("""SELECT d.*,s.name source_name,s.overall_rating,t.name topic_name,
                dt.usefulness,dt.feedback_count,dt.last_rating,st.usefulness source_topic_usefulness,st.feedback_count source_feedback_count
            FROM documents d JOIN sources s ON s.id=d.source_id
            JOIN document_topics dt ON dt.document_id=d.id JOIN topics t ON t.id=dt.topic_id
            LEFT JOIN source_topics st ON st.source_id=s.id AND st.topic_id=t.id
            WHERE d.status='active' ORDER BY t.name,d.title""").fetchall()
    topic_files = set()
    for topic in topics:
        slug = topic_slug(topic["name"])
        topic_files.add(f"{slug}.md")
        rows = [d for d in docs if d["topic_name"] == topic["name"]]
        alias = json.dumps(topic["name"], ensure_ascii=False)
        lines = ["---", f"aliases: [{alias}]", "---", "", f"# {topic['name']}", "", "Generated from the local research memory. This note is a read-only view.", "", "## Documents", ""]
        for doc in rows:
            lines += [f"### [{doc['title']}]({doc['url']})", f"- Source: {doc['source_name']}"]
            if doc["last_rating"] is not None:
                lines.append(f"- Your rating: {'Useful' if doc['last_rating'] == 1 else 'Not useful'}")
                lines.append(f"- Document usefulness score: {doc['usefulness']:+.1f}")
                lines.append(f"- Source usefulness for this topic: {doc['source_topic_usefulness']:+.1f} ({doc['source_feedback_count']} document rating(s))")
                lines.append(f"- Source overall usefulness: {doc['overall_rating']:+.1f}")
            else:
                lines.append("- Your rating: Not rated")
            lines.append(f"- Summary: {doc['summary']}")
            if doc["bias_note"]: lines.append(f"- Bias note: {doc['bias_note']}")
            if doc["access_note"]: lines.append(f"- Access: {doc['access_note']}")
            lines.append("")
        subtopics = [child for child in topics if child["parent_id"] == topic["id"]]
        if subtopics:
            lines += ["## Subtopics", ""]
            lines += [f"- [[{topic_slug(child['name'])}|{child['name']}]]" for child in subtopics]
        (VAULT / f"{slug}.md").write_text("\n".join(lines), encoding="utf-8")
    outline = []
    for topic in topics:
        if topic["parent_id"] is None:
            slug = topic_slug(topic["name"])
            outline.append(f"- [[{slug}|{topic['name']}]]")
            for child in topics:
                if child["parent_id"] == topic["id"]:
                    child_slug = topic_slug(child["name"])
                    outline.append(f"  - [[{child_slug}|{child['name']}]]")
    (VAULT / "Home.md").write_text("# Research Memory\n\n" + "\n".join(outline) + "\n", encoding="utf-8")
    manifest_path = VAULT / ".research-companion-manifest.json"
    expected_files = topic_files | {"Home.md"}
    try:
        previous_files = set(json.loads(manifest_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, TypeError):
        previous_files = set(expected_files)
    for stale_name in previous_files - expected_files:
        if Path(stale_name).name == stale_name and stale_name.endswith(".md"):
            (VAULT / stale_name).unlink(missing_ok=True)
    manifest_path.write_text(json.dumps(sorted(expected_files), indent=2), encoding="utf-8")


def state() -> dict:
    with connect() as db:
        topics = [dict(row) for row in db.execute("SELECT id,name,parent_id,agent_guidance FROM topics ORDER BY name")]
        conversations = [dict(row) for row in db.execute("""SELECT c.id,c.title,c.topic_id,c.created_at,c.updated_at,t.name topic_name
            FROM conversations c LEFT JOIN topics t ON t.id=c.topic_id ORDER BY c.updated_at DESC""")]
        feedback = {f"{row['document_id']}:{row['topic_id']}": {
            "usefulness": row["usefulness"], "feedback_count": row["feedback_count"], "last_rating": row["last_rating"]
        } for row in db.execute("SELECT document_id,topic_id,usefulness,feedback_count,last_rating FROM document_topics")}
    agent_status = research_agents.status()
    return {"api_version": 4, "topics": topics, "conversations": conversations, "feedback": feedback, **agent_status}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def log_message(self, fmt, *args):
        print(f"[{self.log_date_time_string()}] {fmt % args}")

    def send_json(self, code: int, data: dict):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        size = int(self.headers.get("Content-Length", "0"))
        if size > 200_000:
            raise ValueError("Request is too large.")
        return json.loads(self.rfile.read(size) or b"{}")

    def do_GET(self):
        if self.path == "/api/state":
            return self.send_json(200, state())
        if self.path.startswith("/api/conversations/"):
            conversation_id = self.path.rsplit("/", 1)[-1]
            with connect() as db:
                conv = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
                if not conv: return self.send_json(404, {"error": "Conversation not found."})
                messages = []
                for row in db.execute("SELECT role,content,created_at FROM messages WHERE conversation_id=? ORDER BY id", (conversation_id,)):
                    content = row["content"]
                    if row["role"] == "assistant":
                        try: content = json.loads(content)
                        except json.JSONDecodeError: pass
                    messages.append({"role": row["role"], "content": content, "created_at": row["created_at"]})
            return self.send_json(200, {"conversation": dict(conv), "messages": messages})
        return super().do_GET()

    def do_POST(self):
        try:
            body = self.read_json()
            if self.path == "/api/settings/agent":
                research_agents.choose_agent(str(body.get("agent_id", "")))
                return self.send_json(200, {"ok": True, "state": state()})
            if self.path == "/api/conversations":
                import uuid
                conversation_id = str(uuid.uuid4())
                title = str(body.get("title") or "New conversation")[:100]
                with connect() as db:
                    db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)", (conversation_id, title, now(), now()))
                return self.send_json(201, {"id": conversation_id})
            if self.path == "/api/conversations/update":
                conversation_id = str(body.get("id", ""))
                title = str(body.get("title", "")).strip()[:120]
                topic_value = body.get("topic_id")
                topic_id = int(topic_value) if topic_value not in (None, "", "unsorted") else None
                if not title:
                    return self.send_json(400, {"error": "Conversation names can’t be empty."})
                with connect() as db:
                    conversation = db.execute("SELECT id,title,topic_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
                    if not conversation:
                        return self.send_json(404, {"error": "Conversation not found."})
                    if topic_id is not None and not db.execute("SELECT 1 FROM topics WHERE id=?", (topic_id,)).fetchone():
                        return self.send_json(400, {"error": "Choose a topic that still exists."})
                    moved = topic_id != conversation["topic_id"]
                    if moved:
                        move_conversation_documents(db, conversation_id, conversation["topic_id"], topic_id)
                    db.execute("UPDATE conversations SET title=?,topic_id=?,updated_at=? WHERE id=?", (title, topic_id, now(), conversation_id))
                    db.commit()
                if moved:
                    export_obsidian()
                return self.send_json(200, {"ok": True, "state": state()})
            if self.path == "/api/conversations/delete":
                conversation_id = str(body.get("id", ""))
                with connect() as db:
                    cursor = db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
                    if not cursor.rowcount:
                        return self.send_json(404, {"error": "Conversation not found."})
                    db.commit()
                return self.send_json(200, {"ok": True, "state": state()})
            if self.path == "/api/topics/update":
                topic_id = int(body.get("id", 0))
                name = str(body.get("name", "")).strip()[:80]
                guidance = str(body.get("agent_guidance", "")).strip()[:2000]
                if not name:
                    return self.send_json(400, {"error": "Topic names can’t be empty."})
                with connect() as db:
                    if not db.execute("SELECT 1 FROM topics WHERE id=?", (topic_id,)).fetchone():
                        return self.send_json(404, {"error": "Topic not found."})
                    collision = db.execute("SELECT id FROM topics WHERE name=? COLLATE NOCASE AND id<>?", (name, topic_id)).fetchone()
                    if collision:
                        return self.send_json(409, {"error": "A topic with that name already exists."})
                    db.execute("UPDATE topics SET name=?,agent_guidance=? WHERE id=?", (name, guidance, topic_id))
                    db.commit()
                export_obsidian()
                return self.send_json(200, {"ok": True, "state": state()})
            if self.path == "/api/topics/delete":
                topic_id = int(body.get("id", 0))
                with connect() as db:
                    topic = db.execute("SELECT id,parent_id FROM topics WHERE id=?", (topic_id,)).fetchone()
                    if not topic:
                        return self.send_json(404, {"error": "Topic not found."})
                    parent_id = topic["parent_id"]
                    db.execute("UPDATE topics SET parent_id=? WHERE parent_id=?", (parent_id, topic_id))
                    if parent_id is not None:
                        db.execute("UPDATE conversations SET topic_id=?,updated_at=? WHERE topic_id=?", (parent_id, now(), topic_id))
                        db.execute("""INSERT OR IGNORE INTO document_topics(document_id,topic_id,usefulness,feedback_count)
                            SELECT document_id,?,usefulness,feedback_count FROM document_topics WHERE topic_id=?""", (parent_id, topic_id))
                        db.execute("""INSERT OR IGNORE INTO source_topics(source_id,topic_id,usefulness,feedback_count)
                            SELECT source_id,?,usefulness,feedback_count FROM source_topics WHERE topic_id=?""", (parent_id, topic_id))
                    else:
                        db.execute("UPDATE conversations SET topic_id=NULL,updated_at=? WHERE topic_id=?", (now(), topic_id))
                    db.execute("DELETE FROM topics WHERE id=?", (topic_id,))
                    db.commit()
                export_obsidian()
                return self.send_json(200, {"ok": True, "state": state()})
            if self.path == "/api/chat":
                question = str(body.get("message", "")).strip()
                conversation_id = str(body.get("conversation_id") or "")
                if not question: return self.send_json(400, {"error": "Write a question first."})
                with connect() as db:
                    conv = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone() if conversation_id else None
                    if conversation_id and not conv: return self.send_json(404, {"error": "Conversation not found."})
                    history = []
                    for row in db.execute("SELECT role,content FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 8", (conversation_id,)):
                        content = row["content"]
                        if row["role"] == "assistant":
                            try:
                                parsed = json.loads(content)
                                content = parsed.get("answer", "")
                            except json.JSONDecodeError: pass
                        history.insert(0, {"role": row["role"], "content": content})
                    saved = []
                    known_topics = [dict(row) for row in db.execute("""SELECT t.name,t.parent_id,t.agent_guidance,COUNT(c.id) conversation_count
                        FROM topics t LEFT JOIN conversations c ON c.topic_id=t.id
                        GROUP BY t.id ORDER BY t.parent_id,t.name""")]
                    if conv and conv["topic_id"]:
                        saved = [dict(row) for row in db.execute("""SELECT d.title,d.url,d.summary,d.last_seen,dt.usefulness,s.name source_name,s.overall_rating
                            FROM documents d JOIN document_topics dt ON dt.document_id=d.id JOIN sources s ON s.id=d.source_id
                            WHERE dt.topic_id=? AND d.status='active' ORDER BY dt.usefulness DESC,d.last_seen DESC LIMIT 12""", (conv["topic_id"],))]
                result = research_agents.research(question, history, saved, known_topics)
                if not conversation_id:
                    import uuid
                    conversation_id = str(uuid.uuid4())
                    with connect() as db:
                        db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)", (conversation_id, "New conversation", now(), now()))
                result = save_research(conversation_id, question, result)
                return self.send_json(200, {"conversation_id": conversation_id, "result": result, "state": state()})
            if self.path == "/api/feedback":
                doc_id = int(body.get("document_id", 0)); rating = int(body.get("rating", 0)); topic_id = int(body.get("topic_id", 0))
                if rating not in (-1, 1): return self.send_json(400, {"error": "Feedback must be useful or not useful."})
                with connect() as db:
                    if not db.execute("SELECT 1 FROM documents WHERE id=?", (doc_id,)).fetchone():
                        return self.send_json(404, {"error": "Document not found."})
                    if not db.execute("SELECT 1 FROM topics WHERE id=?", (topic_id,)).fetchone():
                        return self.send_json(404, {"error": "Topic not found."})
                    db.execute("INSERT OR IGNORE INTO document_topics(document_id,topic_id) VALUES(?,?)", (doc_id, topic_id))
                    db.execute("UPDATE document_topics SET usefulness=?,feedback_count=1,last_rating=? WHERE document_id=? AND topic_id=?", (rating, rating, doc_id, topic_id))
                    source = db.execute("SELECT source_id FROM documents WHERE id=?", (doc_id,)).fetchone()
                    if source:
                        sid = source["source_id"]
                        aggregate = db.execute("""SELECT AVG(dt.usefulness) score,COUNT(*) n FROM document_topics dt
                            JOIN documents d ON d.id=dt.document_id WHERE d.source_id=? AND dt.topic_id=? AND dt.last_rating IS NOT NULL""", (sid, topic_id)).fetchone()
                        db.execute("""INSERT INTO source_topics(source_id,topic_id,usefulness,feedback_count) VALUES(?,?,?,?)
                            ON CONFLICT(source_id,topic_id) DO UPDATE SET usefulness=excluded.usefulness,feedback_count=excluded.feedback_count""",
                            (sid, topic_id, aggregate["score"] or 0, aggregate["n"]))
                        overall = db.execute("SELECT AVG(usefulness) score FROM source_topics WHERE source_id=? AND feedback_count>0", (sid,)).fetchone()["score"]
                        db.execute("UPDATE sources SET overall_rating=? WHERE id=?", (overall or 0, sid))
                    db.commit()
                export_obsidian()
                return self.send_json(200, {"ok": True, "feedback": {"usefulness": rating, "feedback_count": 1, "last_rating": rating}})
            return self.send_json(404, {"error": "Not found."})
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            return self.send_json(502, {"error": str(exc)})
        except Exception as exc:
            return self.send_json(500, {"error": f"Something went wrong: {exc}"})


if __name__ == "__main__":
    # Create the user-local storage root before initializing SQLite and the vault.
    DATA.mkdir(parents=True, exist_ok=True)
    init_db()
    export_obsidian()
    requested_port = int(os.environ.get("PORT", "8765"))
    port = requested_port
    while True:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError as exc:
            address_in_use = exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048
            if not address_in_use or os.environ.get("PORT") or port >= requested_port + 20:
                raise
            port += 1
    url = f"http://127.0.0.1:{server.server_port}"
    print(f"Research Companion (API v4) is ready at {url}")
    # OSC 8 makes the label clickable in compatible terminals; keep the URL on
    # its own line as a fallback for terminals that display plain text only.
    print(f"\033]8;;{url}\aOpen Research Companion in your browser\033]8;;\a")
    print(f"Open: {url}")
    print(f"Using project: {ROOT}")
    print(f"Local memory: {DB_PATH}")
    server.serve_forever()
