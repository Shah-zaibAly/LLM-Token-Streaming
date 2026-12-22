"""Vercel Python Serverless Function entrypoint."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.server import AppHandler


class handler(AppHandler):
    """WSGI-free BaseHTTPRequestHandler exported for Vercel Python runtime."""
    pass
