"""Vercel serverless entrypoint. All routes are rewritten here (vercel.json);
the stdlib handler in ../app.py serves pages, assets and APIs unchanged.
DB lives in /tmp on Vercel (ephemeral) unless AUTOEVOLVE_DB is set."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import H, init_db, conn  # noqa: E402

init_db(conn())
handler = H
