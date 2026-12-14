"""Vercel serverless entrypoint.

Vercel's Python runtime looks for a WSGI `app` inside `api/`.
The Flask app itself lives in the repository root (app.py).
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import app  # noqa: E402,F401
