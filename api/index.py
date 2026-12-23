"""Vercel Python Serverless Function entrypoint for Zingy Web App."""

import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBAPP_DIR = os.path.join(ROOT_DIR, "webapp")

for path in (WEBAPP_DIR, ROOT_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

# Ensure serverless mode is active when invoked via Vercel entrypoint.
os.environ.setdefault("ZINGY_SERVERLESS", "1")

from webapp.app import app  # noqa: E402, F401
