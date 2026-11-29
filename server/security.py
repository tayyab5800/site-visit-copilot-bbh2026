"""Access control, rate limits and safe file handling for the local API and CLIs."""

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
SECRETS_DIR = DATA_DIR / ".secrets"
TOKEN_ENV = "APP_API_TOKEN"
TOKEN_FILE = SECRETS_DIR / "api_token"
LOGIN_ENV = "APP_LOGIN_PASSWORD"
LOGIN_FILE = SECRETS_DIR / "login_password"
CACHE_KEY_FILE = SECRETS_DIR / "cache_key"
MIN_TOKEN_CHARS = 32
MIN_PASSWORD_CHARS = 12
SESSION_COOKIE = "svc_session"
SESSION_TTL_S = 12 * 3600
MAX_SESSIONS = 100
PUBLIC_PATHS = frozenset({"/health", "/auth/login"})

_SECRET_LOCK = threading.Lock()
_SECRETS: dict[str, str] = {}
_SESSIONS: dict[str, float] = {}
_SESSIONS_LOCK = threading.Lock()


def _env_file_value(key: str) -> str:
    """One value from the repo's .env, without loading the rest."""
    env_path = REPO_ROOT / ".env"
    if not env_path.is_file():
        return ""
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        name, sep, value = raw_line.strip().partition("=")
        if sep and name.strip() == key:
            return value.strip().strip('"').strip("'")
    return ""


def _read_or_create_secret_file(path: Path, make) -> str:
    """Read a local secret file, or create it with a fresh random value (owner-only permissions)."""
    if path.is_symlink():
        raise RuntimeError(f"{path.name} must not be a symlink")
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    value = make()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    logger.info("created local secret file %s", path)
    return value


def _secret(env_key: str | None, path: Path, make, min_chars: int) -> str:
    """Environment, then .env, then a generated local file; cached for the process."""
    with _SECRET_LOCK:
        cached = _SECRETS.get(str(path))
        if cached is None:
            value = ""
            if env_key:
                value = (os.environ.get(env_key) or "").strip() or _env_file_value(env_key)
            value = value or _read_or_create_secret_file(path, make)
            if len(value) < min_chars:
                raise RuntimeError(f"{env_key or path.name} must be at least {min_chars} characters")
            _SECRETS[str(path)] = cached = value
        return cached


def api_token() -> str:
    """Service token for scripts (`Authorization: Bearer`); the browser never gets it."""
    return _secret(TOKEN_ENV, TOKEN_FILE, lambda: secrets.token_urlsafe(32), MIN_TOKEN_CHARS)


def login_password() -> str:
    """The installer password: APP_LOGIN_PASSWORD, else the generated data/.secrets/login_password."""
    return _secret(LOGIN_ENV, LOGIN_FILE, lambda: secrets.token_urlsafe(12), MIN_PASSWORD_CHARS)


def cache_mac_key() -> bytes:
    """Server-only key that signs cache files, so a file the server didn't write is never trusted."""
    return _secret(None, CACHE_KEY_FILE, lambda: secrets.token_hex(32), 32).encode("utf-8")


def check_login_password(supplied: str) -> bool:
    return hmac.compare_digest(supplied.encode("utf-8"), login_password().encode("utf-8"))


def create_session() -> str:
    now = time.time()
    session_id = secrets.token_urlsafe(32)
    with _SESSIONS_LOCK:
        for sid in [sid for sid, exp in _SESSIONS.items() if exp <= now]:
            del _SESSIONS[sid]
        while len(_SESSIONS) >= MAX_SESSIONS:
            _SESSIONS.pop(next(iter(_SESSIONS)))
        _SESSIONS[session_id] = now + SESSION_TTL_S
    return session_id


def session_valid(session_id: str | None) -> bool:
    if not session_id:
        return False
    with _SESSIONS_LOCK:
        expires = _SESSIONS.get(session_id)
        if expires is None:
            return False
        if expires <= time.time():
            del _SESSIONS[session_id]
            return False
        return True


def end_session(session_id: str | None) -> None:
    if session_id:
        with _SESSIONS_LOCK:
            _SESSIONS.pop(session_id, None)


async def require_auth(request: Request) -> None:
    """A signed-in installer (session cookie) or a script with the service token; nothing else."""
    if request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
        return
    if session_valid(request.cookies.get(SESSION_COOKIE)):
        return
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip() if header[:7].lower() == "bearer " else ""
    if supplied:
        try:
            expected = api_token()
        except (RuntimeError, OSError) as exc:
            logger.error("api token unavailable: %s", exc)
            raise HTTPException(status_code=503, detail="Server access is not configured.") from exc
        if hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            return
    raise HTTPException(status_code=401, detail="Please sign in.", headers={"WWW-Authenticate": "Bearer"})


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
        logger.warning("rate limit hit group=%s", group)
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


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def read_file_under(base: Path, relative: str | Path, max_bytes: int = 16 * 1024 * 1024) -> bytes | None:
    """Read base/relative through directory handles (no symlinks anywhere); None when it doesn't exist."""
    target = confined_path(base, relative)
    parts = target.relative_to(base.resolve()).parts
    if not parts:
        raise ValueError("a file name is required")
    try:
        dir_fd = os.open(base.resolve(), _DIR_FLAGS)
    except FileNotFoundError:
        return None
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, _DIR_FLAGS, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        fd = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
    except FileNotFoundError:
        os.close(dir_fd)
        return None
    except BaseException:
        os.close(dir_fd)
        raise
    os.close(dir_fd)
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{parts[-1]} is larger than {max_bytes} bytes")
    return data


def write_file_under(base: Path, relative: str | Path, data: bytes) -> Path:
    """Write base/relative through directory handles, so no path component can be swapped for a symlink.

    Each directory is opened relative to its parent's handle with O_NOFOLLOW, and the file goes to a
    temporary name in that directory and is then renamed, so checking and writing can't be split.
    """
    target = confined_path(base, relative)
    parts = target.relative_to(base.resolve()).parts
    if not parts:
        raise ValueError("a file name is required")
    dir_fd = os.open(base.resolve(), _DIR_FLAGS)
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o755, dir_fd=dir_fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, _DIR_FLAGS, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        name = parts[-1]
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        if os.replace not in os.supports_dir_fd:
            # No renameat here (macOS): write the final name through the pinned directory handle.
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | no_follow, 0o644, dir_fd=dir_fd)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            return target
        tmp_name = f".{name}.{secrets.token_hex(6)}.tmp"
        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | no_follow, 0o644, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(dir_fd)
    return target
