"""Research Companion server entry point."""

from __future__ import annotations

import errno
import os
from http.server import ThreadingHTTPServer

from database import DATA, DB_PATH, ROOT, init_db
from web import Handler

if __name__ == "__main__":
    # Create the user-local storage root before initializing SQLite.
    DATA.mkdir(parents=True, exist_ok=True)
    init_db()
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
