# -*- coding: utf-8 -*-
"""Production WSGI entrypoint for Waitress / Gunicorn."""
from pathlib import Path
import sys

_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app_new import app  # noqa: E402,F401
