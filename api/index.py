"""Vercel file-based function (api/index.py). vercel.json rewrites every
route to /api/index.py/<original-path>; app.application/H strip that prefix.
Both entrypoints are exported: `app`/`application` (WSGI) for the current
Python runtime, `handler` (BaseHTTPRequestHandler) for the legacy builder.
DB lives in /tmp on Vercel (ephemeral) unless AUTOEVOLVE_DB is set."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import H, app, application, conn, init_db  # noqa: E402,F401

_c = conn(); init_db(_c); _c.close()
handler = H
