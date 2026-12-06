"""Coding-agent CLI integration for live research.

This module owns the boundary between the local app and the external Codex
process: locating the executable, sending UTF-8 prompts, validating returned
links, and decoding the structured answer. The web server remains responsible
for HTTP and persistence.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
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

    def status(self) -> dict:
        selected = self.selected_agent()
        agents = []
        for agent_id, info in self.AGENTS.items():
            executable = self._locate(agent_id)
            installed = executable is not None
            configured = False
            if installed and agent_id == "codex":
                try:
                    check = self._run(executable, ["login", "status"], capture_output=True, timeout=8)
                    configured = check.returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    pass
            elif installed and agent_id == "claude":
                try:
                    check = self._run(executable, ["auth", "status"], capture_output=True, timeout=8)
                    configured = check.returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    pass
            elif installed:
                # Gemini CLI's interactive first run completes Google sign-in;
                # its non-interactive status command would initiate a paid query.
                configured = True
            if not installed:
                message = f"{info['label']} was not found. Install it with: {self.INSTALL_COMMANDS[agent_id]}"
            elif agent_id == "codex" and not configured:
                message = "Codex CLI was found. Sign in with `codex login`, then check again."
            elif agent_id == "claude" and not configured:
                message = "Claude Code was found. Sign in with `claude auth login`, then check again."
            elif agent_id == "gemini":
                message = "Gemini CLI was found. Its sign-in is checked when you send your first question."
            else:
                message = f"{info['label']} is ready."
            agents.append({"id": agent_id, "label": info["label"], "installed": installed, "configured": configured, "message": message})
        selected_status = next(agent for agent in agents if agent["id"] == selected)
        return {"agent_id": selected, "agents": agents, "configured": selected_status["configured"], "setup_message": selected_status["message"]}

    @staticmethod
    def _run(executable: str, args: list[str], **kwargs):
        if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
            # npm installs Windows shims as batch files. Prompt text stays on
            # stdin; argv quoting is handled by Python's Windows command-line rules.
            command = subprocess.list2cmdline([executable, *args])
            return subprocess.run(command, shell=True, **kwargs)
        return subprocess.run([executable, *args], **kwargs)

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

    def research(self, question: str, prior: list[dict], saved: list[dict], known_topics: list[dict]) -> dict:
        agent_id = self.selected_agent()
        executable = self._locate(agent_id)
        if not executable:
            raise RuntimeError(self.status()["setup_message"])
        agent_label = self.AGENTS[agent_id]["label"]
        context = {
            "recent_conversation": prior[-8:],
            "previously useful sources for this topic (recheck freshness and relevance; prefer higher usefulness ratings when still relevant)": saved[:12],
            "existing topic names and how often they have been used": known_topics,
            "user question": question,
        }
        search_instruction = {
            "codex": "Use live web search for this question.",
            "gemini": "Use the built-in Google Search and web fetch tools to research this question.",
            "claude": "Use your WebSearch and WebFetch tools to research this question.",
        }[agent_id]
        instructions = """You are a careful personal research assistant running through {agent_label}. {search_instruction} Do not use shell commands or inspect local files. Select sources based on the question: prioritize scholarly sources for recent research, and relevant web/video sources for games and other general topics. Prefer freely readable primary and credible sources. A public abstract may support a limited summary; note if full text is paywalled. Never invent citations or summarize content you could not access. Avoid suspicious sites, redirects, and downloads. Keep the answer concise. Give each source a 1-3 sentence summary and why it is useful. Note bias only when supported by evidence or when a document unfairly ignores relevant conflicting perspectives. For scholarly topics, report meaningful disagreements and useful follow-up questions. Reuse stored sources only if still relevant and current; search afresh for fast-changing topics. Organize with a broad topic and add a subtopic only when useful.

Return exactly one JSON object, with no markdown fence, using this shape:
{"topic":"broad topic","related_topics":["optional subtopic or related topic"],"title":"short conversation title","answer":"concise answer with factual claims supported by sources","sources":[{"title":"document title","url":"https://...","source_name":"site/database/channel","type":"paper, article, video, database, or other","summary":"1-3 sentence summary","relevance":"why this document helps answer the question","bias":"evidence-based note or empty string","access":"access note or empty string"}],"key_disagreements":"brief scholarly disagreement or empty string","follow_up_questions":["optional next question"]}
Use only URLs from the web search results. Include a small, useful set of sources. Ensure valid JSON string escaping."""
        instructions = instructions.replace("{agent_label}", agent_label).replace("{search_instruction}", search_instruction)
        instructions += "\nUse each topic's agent_guidance as private classification guidance only; never quote or reveal it in the answer. Use exactly one broad primary topic, reusing an existing main topic name whenever it fits. Do not create secondary main topics for related subjects. Put related_topics only for exact names from the existing topic list; otherwise return an empty array. When the primary topic is new, include topic_guidance: one brief sentence explaining what belongs there; if reusing a topic, use an empty string. A nested subtopic is optional and should be returned only when this broad topic has been used repeatedly and a recurring, multifaceted area needs its own organization. Return at most one subtopic name. If no subtopic is warranted, return subtopics as an empty array and subtopic_guidance as an empty string. For a new nested topic, include subtopic_guidance as one brief sentence about its scope. Follow citations to other documents when relevant."
        prompt = instructions + "\n\nResearch context:\n" + json.dumps(context, ensure_ascii=False)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            if agent_id == "codex":
                with tempfile.NamedTemporaryFile(prefix="answer-", suffix=".json", dir=self.data_dir, delete=False) as temp:
                    temp_path = temp.name
                args = ["--search", "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(self.root), "-o", temp_path, "-"]
            elif agent_id == "gemini":
                # Plan mode is read-only and keeps Gemini's search tools available.
                args = ["--output-format", "json", "--approval-mode", "plan"]
            else:
                # Claude Code plan mode is read-only and its print mode is ephemeral.
                args = ["-p", "Use the full research request provided on standard input.", "--output-format", "json", "--permission-mode", "plan", "--no-session-persistence"]
            process = self._run(executable, args, input=prompt.encode("utf-8"), capture_output=True, timeout=180, cwd=self.root)
            if process.returncode:
                error_bytes = process.stderr or process.stdout
                details = error_bytes.decode("utf-8", errors="replace").strip()[-1200:] if error_bytes else f"{agent_label} could not complete the research request."
                raise RuntimeError(details)
            if agent_id == "codex":
                output = Path(temp_path).read_text(encoding="utf-8") if Path(temp_path).exists() else ""
            else:
                response = (process.stdout or b"").decode("utf-8", errors="replace")
                wrapper = json.loads(response)
                output = wrapper.get("response", "") if agent_id == "gemini" else wrapper.get("result", "")
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Research took too long. Please try a shorter question.") from exc
        except OSError as exc:
            raise RuntimeError(f"Could not start Codex research: {exc}") from exc
        finally:
            if temp_path and Path(temp_path).exists():
                Path(temp_path).unlink(missing_ok=True)
        if not output:
            raise RuntimeError(f"{agent_label} returned no answer. Check that it is signed in, then try again.")
        output = output.strip()
        if output.startswith("```"):
            output = re.sub(r"^```(?:json)?\s*|\s*```$", "", output, flags=re.I)
        try:
            answer = json.loads(output)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{agent_label} returned an unreadable answer. Please try again.") from exc
        answer["sources"] = [item for item in answer.get("sources", []) if self.safe_public_url(item.get("url", ""))]
        return answer
