"""Access control, rate limits and confined file paths for the local API and CLIs."""

import hmac
import logging
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path

from fastapi import HTTPException, Request

logger = logging.getLogger("server.security")

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
TOKEN_ENV = "APP_API_TOKEN"
TOKEN_FILE = DATA_DIR / ".secrets" / "api_token"
MIN_TOKEN_CHARS = 32
PUBLIC_PATHS = frozenset({"/health"})

_TOKEN_LOCK = threading.Lock()
_TOKEN: str | None = None


def _read_or_create_token_file() -> str:
    """Read the local token file, or create it with a random token (owner-only permissions)."""
    if TOKEN_FILE.is_symlink():
        raise RuntimeError("token file must not be a symlink")
    if TOKEN_FILE.is_file():
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = secrets.token_urlsafe(32)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    logger.info("created local API token file %s", TOKEN_FILE)
    return token


def _env_file_value(key: str) -> str:
    """One value from the repo's .env (the web proxy reads the same file), without loading the rest."""
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return ""
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        name, sep, value = raw_line.strip().partition("=")
        if sep and name.strip() == key:
            return value.strip().strip('"').strip("'")
    return ""


def api_token() -> str:
    """The shared API token: APP_API_TOKEN (environment, then .env), else the generated local token file."""
    global _TOKEN
    with _TOKEN_LOCK:
        if _TOKEN is None:
            token = (
                (os.environ.get(TOKEN_ENV) or "").strip()
                or _env_file_value(TOKEN_ENV)
                or _read_or_create_token_file()
            )
            if len(token) < MIN_TOKEN_CHARS:
                raise RuntimeError(f"{TOKEN_ENV} must be at least {MIN_TOKEN_CHARS} characters")
            _TOKEN = token
        return _TOKEN


async def require_api_token(request: Request) -> None:
    """Every route except /health needs `Authorization: Bearer <token>`; the web's Vite proxy adds it."""
    if request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
        return
    try:
        expected = api_token()
    except (RuntimeError, OSError) as exc:
        logger.error("api token unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="Server access is not configured.") from exc
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header[:7].lower() == "bearer " else ""
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


class RateLimiter:
    """Sliding-window counters per key, bounded in size."""

    def __init__(self, max_keys: int = 2048) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._max_keys = max_keys

    def allow(self, key: str, limit: int, window_s: float) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self._max_keys:
                    self._hits.pop(next(iter(self._hits)))
                hits = self._hits[key] = deque()
            while hits and now - hits[0] > window_s:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


LIMITER = RateLimiter()


def check_rate(group: str, client: str, limit: int, window_s: float) -> None:
    if not LIMITER.allow(f"{group}:{client}", limit, window_s):
        logger.warning("rate limit hit group=%s client=%s", group, client)
        raise HTTPException(
            status_code=429,
            detail="Too many requests; please wait and try again.",
            headers={"Retry-After": str(int(window_s))},
        )


def rate_limit(group: str, limit: int, window_s: float):
    """FastAPI dependency: at most `limit` requests per `window_s` seconds per client for this group."""

    async def _dependency(request: Request) -> None:
        client = request.client.host if request.client else "unknown"
        check_rate(group, client, limit, window_s)

    return _dependency


def confined_path(base: Path, candidate: str | Path) -> Path:
    """Absolute path for `candidate` that must stay inside `base` and must not pass through a symlink."""
    base_abs = base.resolve()
    raw = Path(candidate)
    normal = Path(os.path.normpath(raw if raw.is_absolute() else base_abs / raw))
    if normal != base_abs and base_abs not in normal.parents:
        raise ValueError(f"path is outside {base_abs.name}/")
    current = base_abs
    for part in normal.relative_to(base_abs).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlinked paths are not allowed")
    return normal


def write_bytes_no_follow(path: Path, data: bytes) -> None:
    """Write a file without following a symlink at the final path component."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
