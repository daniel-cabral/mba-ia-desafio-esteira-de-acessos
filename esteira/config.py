"""Paths, URLs, model and limits."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash"

POLICY_PATH = ROOT / "dados" / "politica.json"
VAR_DIR = ROOT / "var"
VAR_DIR.mkdir(exist_ok=True)
STORE_DB_PATH = VAR_DIR / "esteira.db"
SESSIONS_DB_URL = f"sqlite+aiosqlite:///{(VAR_DIR / 'sessoes.db').as_posix()}"

SYSTEMS_URL = "http://127.0.0.1:8100"
DIRECTORY_URL = "http://127.0.0.1:8765/mcp"
API_HOST = "127.0.0.1"
API_PORT = 8000

ADMISSION_MAX_ATTEMPTS = 10
OFFBOARDING_MAX_SECONDS = 600
RETRY_INITIAL_S = 0.5
RETRY_CAP_S = 5
HTTP_TIMEOUT_S = 30
