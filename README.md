# Research Companion

A local-first research chat app. It uses a locally installed coding-agent CLI for research and live web search, stores conversations and source memory in SQLite.

## Start it

1. Install and sign in to a supported CLI on this computer:
   - Codex CLI: `npm install -g @openai/codex`, then `codex login`.
   - Gemini CLI: `npm install -g @google/gemini-cli`, then run `gemini` and finish sign-in.
   - Claude Code: `winget install Anthropic.ClaudeCode`, then `claude auth login`.
2. Double-click `Start Research Companion.cmd` in this folder, or run `python server.py` from PowerShell opened in this folder.

3. Open the printed **Open:** address in the terminal. If an older server is still using port 8765, the app automatically starts on the next available local port and prints that exact address.

Choose the installed agent in **Settings → Research agent**. Codex and Claude sign-in are checked by the app; Gemini sign-in is checked when you send your first question. Research runs in read-only mode, and the app does not resume external CLI sessions. Each CLI may keep its own local logs according to its settings. The selected agent is stored in `data/settings.json`; its executable is rediscovered from the current computer each time, so no machine-specific path is expected from a fresh GitHub checkout.

## Local files

- `data/research.sqlite3` — conversations, topics, source and document records, and feedback.
- `data/settings.json` — selected research agent; it contains no executable path.

If `data/` does not exist, the first launch creates it and initializes the SQLite database. Both `data/` and the project-local `.agents/` folder are ignored by Git so personal memory and local agent instructions are not included in repository pushes. You can move the memory folder by setting `RESEARCH_AGENT_DATA_DIR` before starting the app. The server binds to `127.0.0.1` only.

Database changes use versioned migrations and run once when upgrading an existing memory database. SQLite is configured for write-ahead logging, a five-second lock wait, and indexes for frequent conversation and topic lookups. `server.py` starts the app, `web.py` handles HTTP requests, `repository.py` contains research and memory operations, and `database.py` owns connections, schema, and migrations.

## First version

This initial version includes topic-grouped conversations, coding-agent-powered web research, concise source cards, source feedback, and local source memory. It reuses previously saved sources as context, but asks the selected agent to check their current relevance. Automatic stale-document retirement, verified citation-chain expansion, and stronger site safety checks are not implemented yet; the model’s safety instructions and basic URL filtering are only an initial guard.

Use the `···` menus beside a topic or conversation to rename, move, or delete it. Topic editing also supports private agent guidance used when sorting future conversations. Deleting a conversation removes its chat history but keeps its source memory; deleting a top-level topic moves its direct conversations to Unsorted and promotes nested topics.
