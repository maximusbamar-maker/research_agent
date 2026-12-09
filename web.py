"""Local HTTP API and static-file handler."""

from __future__ import annotations

import json
import time
from http.server import SimpleHTTPRequestHandler
from urllib.parse import urlparse

from database import DATA, ROOT, STATIC, connect, now
from research_agents import ResearchAgents
from repository import (
    clean_topic,
    get_topic,
    move_conversation_documents,
    save_research,
    state,
)

research_agents = ResearchAgents(ROOT, DATA)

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
        parsed_path = urlparse(self.path)
        if parsed_path.path == "/api/state":
            force_refresh = "refresh=1" in parsed_path.query.split("&")
            return self.send_json(200, state(research_agents, force_agent_refresh=force_refresh))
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
                return self.send_json(200, {"ok": True, "state": state(research_agents)})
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
                return self.send_json(200, {"ok": True, "state": state(research_agents)})
            if self.path == "/api/conversations/delete":
                conversation_id = str(body.get("id", ""))
                with connect() as db:
                    cursor = db.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
                    if not cursor.rowcount:
                        return self.send_json(404, {"error": "Conversation not found."})
                    db.commit()
                return self.send_json(200, {"ok": True, "state": state(research_agents)})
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
                return self.send_json(200, {"ok": True, "state": state(research_agents)})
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
                return self.send_json(200, {"ok": True, "state": state(research_agents)})
            if self.path == "/api/chat":
                request_started_at = time.perf_counter()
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
                    known_topics = [dict(row) for row in db.execute("""SELECT t.name,t.parent_id,t.agent_guidance,COUNT(c.id) conversation_count
                        FROM topics t LEFT JOIN conversations c ON c.topic_id=t.id
                        GROUP BY t.id ORDER BY t.parent_id,t.name""")]
                    # Load reusable memory for the current topic, or a bounded cross-topic
                    # candidate set for new conversations so prior useful documents can be matched.
                    topic_id = conv["topic_id"] if conv else None
                    if topic_id:
                        saved = [dict(row) for row in db.execute("""SELECT d.title,d.url,d.summary,d.last_seen,dt.usefulness,s.name source_name,s.overall_rating,t.name topic_name
                            FROM documents d JOIN document_topics dt ON dt.document_id=d.id JOIN sources s ON s.id=d.source_id
                            JOIN topics t ON t.id=dt.topic_id
                            WHERE dt.topic_id=? AND d.status='active' ORDER BY dt.usefulness DESC,d.last_seen DESC LIMIT 36""", (topic_id,))]
                    else:
                        saved = [dict(row) for row in db.execute("""SELECT d.title,d.url,d.summary,d.last_seen,dt.usefulness,s.name source_name,s.overall_rating,t.name topic_name
                            FROM documents d JOIN document_topics dt ON dt.document_id=d.id JOIN sources s ON s.id=d.source_id
                            JOIN topics t ON t.id=dt.topic_id
                            WHERE d.status='active' ORDER BY dt.usefulness DESC,d.last_seen DESC LIMIT 60""")]
                result = research_agents.research(question, history, saved, known_topics)
                if not conversation_id:
                    import uuid
                    conversation_id = str(uuid.uuid4())
                    with connect() as db:
                        db.execute("INSERT INTO conversations(id,title,created_at,updated_at) VALUES(?,?,?,?)", (conversation_id, "New conversation", now(), now()))
                result, assistant_message_id = save_research(conversation_id, question, result, research_agents)
                current_state = state(research_agents)
                result["timing"] = {"total": round(time.perf_counter() - request_started_at, 3)}
                with connect() as db:
                    db.execute("UPDATE messages SET content=? WHERE id=?", (json.dumps(result, ensure_ascii=False), assistant_message_id))
                    db.commit()
                return self.send_json(200, {"conversation_id": conversation_id, "result": result, "state": current_state})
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
                return self.send_json(200, {"ok": True, "feedback": {"usefulness": rating, "feedback_count": 1, "last_rating": rating}})
            return self.send_json(404, {"error": "Not found."})
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            return self.send_json(502, {"error": str(exc)})
        except Exception as exc:
            return self.send_json(500, {"error": f"Something went wrong: {exc}"})

