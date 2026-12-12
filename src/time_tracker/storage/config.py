"""Настраиваемый runtime и подключения; секреты сюда не сериализуются."""

from __future__ import annotations

import json
import os
import shlex
import sys
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

CONFIG_FILE = "connection.json"
CONFIG_VERSION = 1
LOCAL_MODE = "local"
REMOTE_MODE = "remote"
SQLITE = "sqlite"
POSTGRESQL = "postgresql"
DATABASE_MODES = frozenset({SQLITE, POSTGRESQL})


def _legacy_runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        executable_dir = Path(sys.executable).resolve().parent
        if executable_dir.name in {"backend", "ui"} and executable_dir.parent.name == "dist":
            return executable_dir.parent
        return executable_dir
    return Path(__file__).resolve().parents[3]


def default_installation_root() -> Path:
    """Documents для новой установки; прежний runtime не перемещается."""
    explicit = os.environ.get("TIME_TRACKER_HOME")
    if explicit:
        return Path(explicit).expanduser().resolve()
    legacy_root = _legacy_runtime_root()
    if (legacy_root / "data").is_dir():
        return legacy_root
    return Path.home() / "Documents" / "TimeTracker"


def config_path() -> Path:
    return default_installation_root() / "data" / CONFIG_FILE


def validate_backend_url(value: str, *, mode: str) -> str:
    url = value.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL API должен содержать http(s) и имя хоста")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("URL API не должен содержать учётные данные, query или fragment")
    loopback = parsed.hostname.lower() in {"127.0.0.1", "localhost", "::1"}
    if mode == LOCAL_MODE and not loopback:
        raise ValueError("Локальный backend должен использовать loopback; удалённый выбирается отдельно")
    if mode == REMOTE_MODE and parsed.scheme != "https" and not loopback:
        raise ValueError("Удалённый backend требует HTTPS; HTTP разрешён только для localhost")
    path = parsed.path.rstrip("/")
    if path != "/api/v1":
        raise ValueError("URL API должен заканчиваться на /api/v1")
    return url


@dataclass(frozen=True, slots=True)
class ConnectionSettings:
    runtime_directory: Path
    mode: str = LOCAL_MODE
    backend_url: str = "http://127.0.0.1:8765/api/v1"
    database_backend: str = SQLITE

    def to_dict(self) -> dict:
        return {
            "version": CONFIG_VERSION,
            "runtime_directory": str(self.runtime_directory),
            "mode": self.mode,
            "backend_url": self.backend_url,
            "database_backend": self.database_backend,
        }


def make_settings(
    runtime_directory: Path | str,
    *,
    mode: str = LOCAL_MODE,
    backend_url: str = "http://127.0.0.1:8765/api/v1",
    database_backend: str = SQLITE,
) -> ConnectionSettings:
    if mode not in {LOCAL_MODE, REMOTE_MODE}:
        raise ValueError("Неизвестный режим подключения")
    if database_backend not in DATABASE_MODES:
        raise ValueError("Поддерживаются SQLite и PostgreSQL")
    directory = Path(runtime_directory).expanduser().resolve()
    if directory.exists() and not directory.is_dir():
        raise ValueError("Каталог runtime должен быть папкой, а не файлом")
    return ConnectionSettings(
        runtime_directory=directory,
        mode=mode,
        backend_url=validate_backend_url(backend_url, mode=mode),
        database_backend=database_backend,
    )


def load_connection(path: Path | None = None) -> ConnectionSettings:
    file_path = path or config_path()
    values: dict = {}
    try:
        loaded = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            values = loaded
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"Не удалось прочитать {file_path}: {exc}") from exc
    runtime_override = os.environ.get("TIME_TRACKER_HOME")
    runtime = runtime_override or values.get("runtime_directory") or default_installation_root()
    kwargs = {}
    for field in ("mode", "backend_url", "database_backend"):
        if field in values:
            kwargs[field] = values[field]
    return make_settings(runtime, **kwargs)


def runtime_directory() -> Path:
    return load_connection().runtime_directory


def apply_environment(settings: ConnectionSettings) -> None:
    """Явно передать текущее состояние дочернему backend; DB-секреты не входят."""
    os.environ["TIME_TRACKER_HOME"] = str(settings.runtime_directory)
    os.environ["TIME_TRACKER_DATABASE_BACKEND"] = settings.database_backend


def write_connection(settings: ConnectionSettings, path: Path | None = None) -> None:
    file_path = path or config_path()
    file_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = file_path.with_suffix(".json.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(settings.to_dict(), handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, file_path)
    finally:
        temporary.unlink(missing_ok=True)


def configured_api_url() -> str:
    return os.environ.get("TIME_TRACKER_API_URL") or load_connection().backend_url


def postgres_dsn_from_environment(environment: Mapping[str, str] | None = None) -> str:
    """DSN только из окружения сервера; наружу требуется проверка TLS/hostname."""
    env = os.environ if environment is None else environment
    dsn = env.get("TIME_TRACKER_PG_DSN", "").strip()
    if not dsn:
        raise ValueError("Для PostgreSQL задайте TIME_TRACKER_PG_DSN в окружении backend")
    parsed = urllib.parse.urlsplit(dsn)
    if parsed.scheme:
        if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
            raise ValueError("TIME_TRACKER_PG_DSN не является PostgreSQL DSN")
        host = parsed.hostname
        query = urllib.parse.parse_qs(parsed.query)
        sslmode = (query.get("sslmode") or [env.get("PGSSLMODE", "prefer")])[-1]
    else:
        options = dict(
            token.split("=", 1)
            for token in shlex.split(dsn)
            if "=" in token
        )
        host = options.get("host") or "localhost"
        sslmode = options.get("sslmode") or env.get("PGSSLMODE", "prefer")
    local = host in {"localhost", "127.0.0.1", "::1"} or host.startswith("/")
    if not local and sslmode != "verify-full":
        raise ValueError("Для удалённого PostgreSQL требуется sslmode=verify-full")
    return dsn
