"""Coding-agent CLI integration for live research.

This module owns the boundary between the local app and the external Codex
process: locating the executable, sending UTF-8 prompts, validating returned
links, and decoding the structured answer. The web server remains responsible
for HTTP and persistence.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse


class ResearchAgents:
    """Select and run supported coding-agent CLIs for read-only research."""

    AGENTS = {
        "codex": {"label": "Codex CLI", "command": "codex"},
        "gemini": {"label": "Gemini CLI", "command": "gemini"},
        "claude": {"label": "Claude Code", "command": "claude"},
    }
    INSTALL_COMMANDS = {
        "codex": "npm install -g @openai/codex",
        "gemini": "npm install -g @google/gemini-cli",
        "claude": "winget install Anthropic.ClaudeCode",
    }

    def __init__(self, root: Path, data_dir: Path):
        self.root = root
        self.data_dir = data_dir
        self.settings_file = data_dir / "settings.json"
        self._status_lock = threading.Lock()
        self._status_cache: dict | None = None
        self._status_cache_agent: str | None = None
        self._status_cache_at = 0.0

    def selected_agent(self) -> str:
        try:
            settings = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            settings = {}
        selected = settings.get("research_agent", "codex")
        return selected if selected in self.AGENTS else "codex"

    def choose_agent(self, agent_id: str) -> str:
        if agent_id not in self.AGENTS:
            raise ValueError("Choose Codex CLI, Gemini CLI, or Claude Code.")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            settings = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            settings = {}
        settings["research_agent"] = agent_id
        self.settings_file.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        with self._status_lock:
            self._status_cache = None
            self._status_cache_agent = None
        return agent_id

    def _locate(self, agent_id: str) -> str | None:
        command = self.AGENTS[agent_id]["command"]
        env_name = f"{agent_id.upper()}_BIN"
        configured = os.environ.get(env_name, "").strip()
        if configured:
            candidate = Path(configured).expanduser()
            if candidate.is_file():
                return str(candidate)
            located = shutil.which(configured)
            if located:
                return located
        located = shutil.which(command)
        if located:
            return located
        if os.name == "nt":
            if agent_id == "codex":
                packaged_cli = self._find_codex_package()
                if packaged_cli:
                    return packaged_cli
            npm_bin = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "npm"
            for suffix in (".cmd", ".exe", ".bat"):
                candidate = npm_bin / f"{command}{suffix}"
                if candidate.is_file():
                    return str(candidate)
            local_bin = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
            candidates = [local_bin / "Programs" / command / f"{command}.exe"]
            if agent_id == "codex":
                program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
                try:
                    candidates.extend(program_files.glob("WindowsApps/OpenAI.Codex_*_x64__*/app/resources/codex.exe"))
                except (OSError, PermissionError):
                    pass
            for candidate in candidates:
                if candidate.is_file():
                    return str(candidate)
        return None

    @staticmethod
    def _find_codex_package() -> str | None:
        """Find the Codex desktop CLI from Windows' per-user app registration.

        The desktop app adds its bundled CLI directory to its own PATH. A
        server launched from Explorer may not inherit that PATH, while the
        package registration remains available in the current user's registry.
        """
        try:
            import winreg

            package_key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, package_key) as packages:
                names = [winreg.EnumKey(packages, index) for index in range(winreg.QueryInfoKey(packages)[0])]
            for package_name in sorted((name for name in names if name.startswith("OpenAI.Codex_")), reverse=True):
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, package_key + "\\" + package_name) as package:
                    install_root = Path(winreg.QueryValueEx(package, "PackageRootFolder")[0])
                executable = install_root / "app" / "resources" / "codex.exe"
                if executable.is_file():
                    return str(executable)
        except (OSError, ImportError, PermissionError):
            pass
        return None

    def status(self, force_refresh: bool = False) -> dict:
        selected = self.selected_agent()
        checked_at = time.monotonic()
        with self._status_lock:
            if (not force_refresh and self._status_cache is not None
                    and self._status_cache_agent == selected
                    and checked_at - self._status_cache_at < 300):
                return self._status_cache

            agents = []
            for agent_id, info in self.AGENTS.items():
                executable = self._locate(agent_id)
                installed = executable is not None
                configured = False
                message = ""
                if not installed:
                    message = f"{info['label']} was not found. Install it with: {self.INSTALL_COMMANDS[agent_id]}"
                elif agent_id != selected:
                    # Authentication checks can launch slow CLI processes. Defer them
                    # until this agent is selected instead of checking every agent.
                    configured = None
                    message = "Select this agent and check connection to verify sign-in."
                elif agent_id == "codex":
                    try:
                        check = self._run(executable, ["login", "status"], capture_output=True, timeout=8)
                        configured = check.returncode == 0
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    message = "Codex CLI is ready." if configured else "Codex CLI was found. Sign in with `codex login`, then check again."
                elif agent_id == "claude":
                    try:
                        check = self._run(executable, ["auth", "status"], capture_output=True, timeout=8)
                        configured = check.returncode == 0
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                    message = "Claude Code is ready." if configured else "Claude Code was found. Sign in with `claude auth login`, then check again."
                else:
                    # Gemini's non-interactive status command can initiate a paid query.
                    configured = True
                    message = "Gemini CLI was found. Its sign-in is checked when you send your first question."
                agents.append({"id": agent_id, "label": info["label"], "installed": installed, "configured": configured, "message": message})

            selected_status = next(agent for agent in agents if agent["id"] == selected)
            result = {"agent_id": selected, "agents": agents,
                      "configured": selected_status["configured"],
                      "setup_message": selected_status["message"]}
            self._status_cache = result
            self._status_cache_agent = selected
            self._status_cache_at = time.monotonic()
            return result

    @staticmethod
    def _run(executable: str, args: list[str], **kwargs):
        if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
            # npm installs Windows shims as batch files. Prompt text stays on
            # stdin; argv quoting is handled by Python's Windows command-line rules.
            command = subprocess.list2cmdline([executable, *args])
            return subprocess.run(command, shell=True, **kwargs)
        return subprocess.run([executable, *args], **kwargs)

    @staticmethod
    def _stream_run(executable: str, args: list[str], input_bytes: bytes, cwd: Path,
                    timeout: int = 180, return_on_turn_complete: bool = False):
        """Run a CLI while recording JSONL events, optionally leaving final cleanup in background."""
        command = (subprocess.list2cmdline([executable, *args])
                   if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}
                   else [executable, *args])
        process = subprocess.Popen(command, shell=isinstance(command, str), cwd=cwd,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        started = time.perf_counter()
        chunks: queue.Queue = queue.Queue()
        collect_output = threading.Event()
        collect_output.set()

        def read_stream(stream_name, stream):
            try:
                for line in iter(stream.readline, b""):
                    if collect_output.is_set():
                        chunks.put((stream_name, line, time.perf_counter()))
            finally:
                if collect_output.is_set():
                    chunks.put((stream_name, None, time.perf_counter()))

        def write_input():
            try:
                process.stdin.write(input_bytes)
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                process.stdin.close()

        readers = [threading.Thread(target=read_stream, args=(name, pipe), daemon=True)
                   for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr))]
        for reader in readers:
            reader.start()
        writer = threading.Thread(target=write_input, daemon=True)
        writer.start()

        stdout_parts, stderr_parts, events = [], [], []
        ended = set()
        turn_completed = False
        deadline = started + timeout
        while len(ended) < 2:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                process.kill()
                process.wait()
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                name, line, arrived = chunks.get(timeout=min(0.1, remaining))
            except queue.Empty:
                if process.poll() is not None and all(not thread.is_alive() for thread in readers):
                    break
                continue
            if line is None:
                ended.add(name)
                continue
            (stdout_parts if name == "stdout" else stderr_parts).append(line)
            if name == "stdout":
                try:
                    payload = json.loads(line.decode("utf-8", errors="replace"))
                    if isinstance(payload, dict):
                        events.append((arrived - started, payload))
                        if return_on_turn_complete and payload.get("type") == "turn.completed":
                            turn_completed = True
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
            if turn_completed:
                break
        if turn_completed:
            # The answer is complete. Keep draining the child pipes and reap the
            # CLI asynchronously instead of holding the HTTP response for shutdown.
            collect_output.clear()

            def reap_process():
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                writer.join(timeout=1)
                for reader in readers:
                    reader.join(timeout=1)

            threading.Thread(target=reap_process, name="codex-cli-reaper", daemon=True).start()
            return subprocess.CompletedProcess(args=command, returncode=0,
                                                stdout=b"".join(stdout_parts), stderr=b"".join(stderr_parts)), events, started, True
        returncode = process.wait(timeout=max(0.1, deadline - time.perf_counter()))
        writer.join(timeout=1)
        for reader in readers:
            reader.join(timeout=1)
        return subprocess.CompletedProcess(args=command, returncode=returncode,
                                           stdout=b"".join(stdout_parts), stderr=b"".join(stderr_parts)), events, started, False

    @staticmethod
    def _stream_metrics(agent_id: str, events: list[tuple[float, dict]], elapsed: float) -> dict:
        """Estimate startup and search-tool wall time from streamed CLI events."""
        first_event = None
        intervals = []
        pending = {}

        def pair(key, when, is_start):
            if not key:
                return
            if is_start:
                pending[key] = when
            elif key in pending:
                start = pending.pop(key)
                if when >= start:
                    intervals.append((start, when))

        for when, event in events:
            kind = str(event.get("type", "")).lower()
            if first_event is None and kind in {"thread.started", "init", "system", "assistant", "message"}:
                first_event = when
            if agent_id == "codex" and kind in {"item.started", "item.completed"}:
                item = event.get("item") or {}
                item_type = str(item.get("type", "")).lower()
                if any(tag in item_type for tag in ("search", "tool", "fetch", "mcp", "browser")):
                    pair(str(item.get("id", "")), when, kind.endswith("started"))
            elif agent_id == "gemini" and kind in {"tool_use", "tool_result"}:
                pair(str(event.get("tool_id", event.get("tool_name", ""))), when, kind == "tool_use")
            elif agent_id == "claude":
                message = event.get("message") or {}
                for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
                    block_type = block.get("type")
                    if block_type == "tool_use":
                        pair(str(block.get("id", "")), when, True)
                    elif block_type == "tool_result":
                        pair(str(block.get("tool_use_id", "")), when, False)

        # Merge overlapping calls so parallel tools count as wall time only once.
        merged = []
        for start, end in sorted(intervals):
            start, end = max(0.0, start), min(elapsed, end)
            if end <= start:
                continue
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        startup = min(elapsed, first_event if first_event is not None else 0.0)
        tool_time = sum(end - start for start, end in merged)
        # Startup and tools can overlap in some CLI event sequences; don't subtract twice.
        agent_intervals = [(max(start, startup), end) for start, end in merged if end > startup]
        tool_time_after_startup = sum(end - start for start, end in agent_intervals)
        before_tools = max(0.0, agent_intervals[0][0] - startup) if agent_intervals else 0.0
        between_tools = sum(max(0.0, current[0] - previous[1])
                            for previous, current in zip(agent_intervals, agent_intervals[1:]))
        after_tools = max(0.0, elapsed - agent_intervals[-1][1]) if agent_intervals else 0.0
        agent_other = max(0.0, elapsed - startup - tool_time_after_startup)
        final_response_completed_at = None
        if agent_id == "codex" and agent_intervals:
            last_tool_end = agent_intervals[-1][1]
            final_phase_events, fallback_message_events = [], []
            for when, event in events:
                if when < last_tool_end or event.get("type") != "item.completed":
                    continue
                item = event.get("item") or {}
                if str(item.get("type", "")).lower() != "agent_message":
                    continue
                phase = str(item.get("phase", "")).lower()
                if phase == "final_answer":
                    final_phase_events.append(when)
                elif item.get("text"):
                    # Some CLI/model combinations omit the phase; use the first
                    # completed agent message after the final search as a fallback.
                    fallback_message_events.append(when)
            candidates = final_phase_events or fallback_message_events
            if candidates:
                final_response_completed_at = min(candidates)
        response_event_detected = final_response_completed_at is not None
        after_tools_to_response_complete = (
            max(0.0, final_response_completed_at - agent_intervals[-1][1])
            if response_event_detected else 0.0
        )
        response_complete_to_cli_exit = (
            max(0.0, elapsed - final_response_completed_at)
            if response_event_detected else 0.0
        )
        return {"cli_startup": round(startup, 3), "tools": round(tool_time, 3),
                "tool_calls": len(intervals),
                "model_coordination": round(agent_other, 3),
                "before_tools": round(before_tools, 3),
                "between_tools": round(between_tools, 3),
                "after_tools": round(after_tools, 3),
                "response_event_detected": response_event_detected,
                "after_tools_to_response_complete": round(after_tools_to_response_complete, 3),
                "response_complete_to_turn_complete": round(response_complete_to_cli_exit, 3)}

    def find_codex(self) -> str | None:
        return self._locate("codex")

    @staticmethod
    def safe_public_url(value: str) -> bool:
        try:
            parsed = urlparse(value.strip())
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not host or parsed.username or parsed.password:
                return False
            if any(part in host for part in ("redirect", "download", "filehost", "malware")):
                return False
            if parsed.path.lower().endswith((".exe", ".msi", ".bat", ".cmd", ".scr", ".iso", ".dmg", ".apk")):
                return False
            return True
        except ValueError:
            return False

    @staticmethod
    def requested_document_count(question: str) -> int:
        """Default to three documents, honoring an explicit count in the question."""
        match = re.search(
            r"\b(\d{1,3})\s+(?:articles?|papers?|sources?|documents?|studies|videos?|reports?)\b",
            question,
            flags=re.IGNORECASE,
        )
        return max(1, int(match.group(1))) if match else 3

    def research(self, question: str, prior: list[dict], saved: list[dict], known_topics: list[dict]) -> dict:
        request_started = time.perf_counter()
        agent_id = self.selected_agent()
        executable = self._locate(agent_id)
        if not executable:
            raise RuntimeError(self.status()["setup_message"])
        agent_label = self.AGENTS[agent_id]["label"]
        document_limit = self.requested_document_count(question)
        # Rank memory and topic guidance against the question so the prompt stays compact.
        stop_words = {"about", "after", "again", "also", "and", "are", "can", "could", "does", "for", "from", "how", "into", "its", "latest", "more", "new", "recent", "research", "that", "the", "their", "these", "this", "what", "when", "where", "which", "with", "would"}
        def keywords(text: str) -> set[str]:
            return set(re.findall(r"[a-z0-9]{2,}", text.casefold())) - stop_words
        terms = keywords(question)
        if "ai" in terms:
            terms.update(("artificial", "intelligence"))
        if {"artificial", "intelligence"}.issubset(terms):
            terms.add("ai")

        memory_ranking = []
        for item in saved:
            text = " ".join(str(item.get(key, "")) for key in ("topic_name", "title", "summary", "source_name"))
            item_terms = keywords(text)
            overlap = len(terms & item_terms) / max(1, len(terms))
            score = overlap + float(item.get("usefulness") or 0) * 0.08 + float(item.get("overall_rating") or 0) * 0.03
            memory_ranking.append((score, str(item.get("last_seen", "")), item))
        memory_ranking.sort(key=lambda item: (item[0], item[1]), reverse=True)
        relevant_memory = []
        seen_memory_urls = set()
        for score, _, item in memory_ranking:
            url_key = str(item.get("url", "")).rstrip("/").casefold()
            if url_key in seen_memory_urls or (terms and score <= 0):
                continue
            seen_memory_urls.add(url_key)
            relevant_memory.append(item)
            if len(relevant_memory) == 12:
                break

        topic_ranking = []
        for topic in known_topics:
            topic_terms = keywords(f"{topic.get('name', '')} {topic.get('agent_guidance', '')}")
            overlap = len(terms & topic_terms) / max(1, len(terms))
            frequency = min(int(topic.get("conversation_count") or 0), 10) * 0.01
            topic_ranking.append((overlap + frequency, str(topic.get("name", "")).casefold(), topic))
        topic_ranking.sort(key=lambda item: (item[0], item[1]), reverse=True)
        relevant_topics = [
            {**topic, "agent_guidance": str(topic.get("agent_guidance", ""))[:300]}
            for _, _, topic in topic_ranking[:10]
        ]
        context = {
            "recent_conversation": prior[-8:],
            "relevant saved documents and sources (topic-specific user ratings are most important; these are memory candidates, not a requirement to cite)": relevant_memory,
            "most relevant existing topics and short private guidance (ranked candidates)": relevant_topics,
            "user question": question,
        }
        search_instruction = {
            "codex": "Use live web search for this question.",
            "gemini": "Use the built-in Google Search and web fetch tools to research this question.",
            "claude": "Use your WebSearch and WebFetch tools to research this question.",
        }[agent_id]
        instructions = """You are a careful personal research assistant running through {agent_label}. {search_instruction} Do not use shell commands or inspect local files. Select sources based on the question: prioritize scholarly sources for recent research, and relevant web/video sources for games and other general topics. Prefer freely readable primary and credible sources. A public abstract may support a limited summary; note if full text is paywalled. Never invent citations or summarize content you could not access. Avoid suspicious sites, redirects, and downloads. Keep the answer concise. Give each source a 1-3 sentence summary and why it is useful. Note bias only when supported by evidence or when a document unfairly ignores relevant conflicting perspectives. For scholarly topics, report meaningful disagreements and useful follow-up questions.

Search efficiently using a few independent search threads in parallel, choosing query angles and source types suited to this question. Use a target of {document_limit} distinct, strongly relevant documents for this request (three by default; an explicit count requested by the user takes precedence). Merge results across threads, deduplicate by document/URL, and stop when the target is reached (or sooner if the topic has fewer credible results). Do not wait for low-value extra searches after that. First inspect the relevant saved documents in the research context: reuse highly rated sources when they still answer the question, and use them as leads to find newer work. For fast-changing topics, prioritize fresh sources and treat memory as leads; for stable topics, reuse still-current memory to avoid redundant searching. Do not include unrelated saved sources just to reuse them. Organize with a broad topic and add a subtopic only when useful.

Return exactly one JSON object, with no markdown fence, using this shape:
{"topic":"broad topic","related_topics":["optional subtopic or related topic"],"title":"short conversation title","answer":"concise answer with factual claims supported by sources","sources":[{"title":"document title","url":"https://...","source_name":"site/database/channel","type":"paper, article, video, database, or other","summary":"1-3 sentence summary","relevance":"why this document helps answer the question","bias":"evidence-based note or empty string","access":"access note or empty string"}],"key_disagreements":"brief scholarly disagreement or empty string","follow_up_questions":["optional next question"]}
Use URLs found through your searches or in relevant saved memory. Include no more than {document_limit} distinct useful documents. Ensure valid JSON string escaping."""
        instructions = instructions.replace("{agent_label}", agent_label).replace("{search_instruction}", search_instruction).replace("{document_limit}", str(document_limit))
        instructions += "\nUse the provided topics and their agent_guidance only as private classification guidance; never quote or reveal guidance in the answer. Use exactly one broad primary topic, reusing an existing main topic name whenever it fits. Do not create secondary main topics for related subjects. Put related_topics only for exact names from the provided topic candidates; otherwise return an empty array. When the primary topic is new, include topic_guidance: one brief sentence explaining what belongs there; if reusing a topic, use an empty string. A nested subtopic is optional and should be returned only when this broad topic has been used repeatedly and a recurring, multifaceted area needs its own organization. Return at most one subtopic name. If no subtopic is warranted, return subtopics as an empty array and subtopic_guidance as an empty string. For a new nested topic, include subtopic_guidance as one brief sentence about its scope. Follow citations to other documents when relevant."
        prompt = instructions + "\n\nResearch context:\n" + json.dumps(context, ensure_ascii=False)
        prompt_ready_at = time.perf_counter()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            if agent_id == "codex":
                # Luna is optimized for focused, repeatable tasks such as concise
                # extraction and summaries, which fits this research response flow.
                args = ["--search", "exec", "--json", "-m", "gpt-6-luna", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(self.root), "-"]
            elif agent_id == "gemini":
                # Plan mode is read-only and keeps Gemini's search tools available.
                args = ["--output-format", "stream-json", "--approval-mode", "plan"]
            else:
                # Claude Code plan mode is read-only and its print mode is ephemeral.
                args = ["-p", "Use the full research request provided on standard input.", "--output-format", "stream-json", "--verbose", "--include-partial-messages", "--permission-mode", "plan", "--no-session-persistence"]
            cli_started_at = time.perf_counter()
            process, stream_events, _, cli_exit_deferred = self._stream_run(
                executable, args, prompt.encode("utf-8"), self.root, timeout=180,
                return_on_turn_complete=(agent_id == "codex"),
            )
            cli_elapsed = time.perf_counter() - cli_started_at
            stream_timing = self._stream_metrics(agent_id, stream_events, cli_elapsed)
            stream_timing["cli_exit_deferred"] = cli_exit_deferred
            if process.returncode:
                error_bytes = process.stderr or process.stdout
                details = error_bytes.decode("utf-8", errors="replace").strip()[-1200:] if error_bytes else f"{agent_label} could not complete the research request."
                raise RuntimeError(details)
            if agent_id == "codex":
                final_messages = [
                    event.get("item", {}) for _, event in stream_events
                    if event.get("type") == "item.completed"
                    and (event.get("item") or {}).get("type") == "agent_message"
                ]
                final_answer_messages = [item for item in final_messages if item.get("phase") == "final_answer"]
                output = str((final_answer_messages or final_messages)[-1].get("text", "")) if final_messages else ""
            elif agent_id == "gemini":
                messages = []
                for _, event in stream_events:
                    if event.get("type") == "message" and event.get("role") == "assistant":
                        content = event.get("content", "")
                        if isinstance(content, str) and content:
                            messages.append(content)
                    elif event.get("type") == "result":
                        result_value = event.get("response") or event.get("result")
                        if isinstance(result_value, str) and result_value:
                            messages = [result_value]
                output = "".join(messages)
            else:
                final_events = [event for _, event in stream_events if event.get("type") == "result"]
                output = str(final_events[-1].get("result", "")) if final_events else ""
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Research took too long. Please try a shorter question.") from exc
        except OSError as exc:
            raise RuntimeError(f"Could not start Codex research: {exc}") from exc
        processing_started_at = time.perf_counter()
        if not output:
            raise RuntimeError(f"{agent_label} returned no answer. Check that it is signed in, then try again.")
        output = output.strip()
        if output.startswith("```"):
            output = re.sub(r"^```(?:json)?\s*|\s*```$", "", output, flags=re.I)
        try:
            answer = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{agent_label} returned an unreadable answer. Please try again.") from exc
        # Enforce a compact, distinct result set even if the agent returns duplicates
        # from multiple search threads.
        distinct_sources = []
        seen_urls = set()
        for item in answer.get("sources", []):
            url = str(item.get("url", "")).strip()
            normalized = url.rstrip("/").casefold()
            if not self.safe_public_url(url) or normalized in seen_urls:
                continue
            seen_urls.add(normalized)
            distinct_sources.append(item)
            if len(distinct_sources) >= document_limit:
                break
        answer["sources"] = distinct_sources
        answer["timing"] = {
            "prepare": round(prompt_ready_at - request_started, 3),
            "agent": round(cli_elapsed, 3),
            **stream_timing,
            "processing": round(time.perf_counter() - processing_started_at, 3),
        }
        return answer
