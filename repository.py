"""Database-backed research, topic, and feedback operations."""

from __future__ import annotations

import json
import re
import sqlite3
from urllib.parse import urlparse

from database import connect, now
from research_agents import ResearchAgents

def clean_topic(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip()[:80] or "General research"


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


def save_research(conversation_id: str, user_text: str, result: dict, research_agents: ResearchAgents) -> tuple[dict, int]:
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
        assistant_message = db.execute("INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)", (conversation_id, "assistant", json.dumps(result, ensure_ascii=False), now()))
        db.commit()
    return result, int(assistant_message.lastrowid)


def state(research_agents: ResearchAgents, force_agent_refresh: bool = False) -> dict:
    with connect() as db:
        topics = [dict(row) for row in db.execute("SELECT id,name,parent_id,agent_guidance FROM topics ORDER BY name")]
        conversations = [dict(row) for row in db.execute("""SELECT c.id,c.title,c.topic_id,c.created_at,c.updated_at,t.name topic_name
            FROM conversations c LEFT JOIN topics t ON t.id=c.topic_id ORDER BY c.updated_at DESC""")]
        feedback = {f"{row['document_id']}:{row['topic_id']}": {
            "usefulness": row["usefulness"], "feedback_count": row["feedback_count"], "last_rating": row["last_rating"]
        } for row in db.execute("SELECT document_id,topic_id,usefulness,feedback_count,last_rating FROM document_topics")}
    agent_status = research_agents.status(force_refresh=force_agent_refresh)
    return {"api_version": 4, "topics": topics, "conversations": conversations, "feedback": feedback, **agent_status}

