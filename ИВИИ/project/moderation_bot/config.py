"""Загрузка настроек из config/config.json и переменных окружения (.env)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ALLOWED_SEVERITIES = {"minor", "major"}
ALLOWED_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class ConfigError(ValueError):
    """Ошибка в файле конфигурации или в .env."""


@dataclass(frozen=True, slots=True)
class ViolationType:
    """Тип нарушения и его градация из config.json."""

    key: str
    title: str
    description: str
    severity: str

    @property
    def is_major(self) -> bool:
        return self.severity == "major"

    @property
    def severity_title(self) -> str:
        return "серьёзное" if self.is_major else "незначительное"


@dataclass(frozen=True, slots=True)
class BehaviorConfig:
    """Поведение модерации, задаваемое в config/config.json."""

    warnings_to_ban: int
    review_confidence_threshold: float
    ignore_admins: bool
    ban_in_channel: bool
    moderation_notice: str
    violation_types: Mapping[str, ViolationType]

    def get_violation(self, key: str | None) -> ViolationType | None:
        if not key:
            return None
        return self.violation_types.get(key)


@dataclass(frozen=True, slots=True)
class Settings:
    """Все настройки запущенного приложения."""

    base_dir: Path
    data_dir: Path
    config: BehaviorConfig
    bot_token: str
    admin_ids: tuple[int, ...]
    admin_chat_id: int | str | None
    channel_id: int | str | None
    discussion_chat_id: int | str | None
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_timeout: float
    llm_json_mode: bool
    timezone: str
    log_level: str


def _require_string(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"В config.json поле {key!r} должно быть непустой строкой")
    return value.strip()


def _optional_bool(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"В config.json поле {key!r} должно быть true или false")
    return value


def load_behavior_config(path: str | Path) -> BehaviorConfig:
    """Читает и валидирует config/config.json."""

    config_path = Path(path)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Не найден файл конфигурации: {config_path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Файл {config_path} содержит некорректный JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Корень config.json должен быть JSON-объектом")

    moderation = raw.get("moderation")
    if not isinstance(moderation, dict):
        raise ConfigError("В config.json отсутствует объект 'moderation'")

    warnings_to_ban = moderation.get("warnings_to_ban")
    if (
        not isinstance(warnings_to_ban, int)
        or isinstance(warnings_to_ban, bool)
        or not 1 <= warnings_to_ban <= 100
    ):
        raise ConfigError("moderation.warnings_to_ban должно быть целым числом от 1 до 100")

    threshold = moderation.get("review_confidence_threshold", 0.65)
    if (
        not isinstance(threshold, (int, float))
        or isinstance(threshold, bool)
        or not 0 < float(threshold) <= 1
    ):
        raise ConfigError(
            "moderation.review_confidence_threshold должно быть числом в интервале (0, 1]"
        )

    ignore_admins = _optional_bool(moderation, "ignore_admins", True)
    ban_in_channel = _optional_bool(moderation, "ban_in_channel", False)
    moderation_notice = _require_string(moderation, "moderation_notice")

    raw_types = raw.get("violation_types")
    if not isinstance(raw_types, dict) or not raw_types:
        raise ConfigError("violation_types должен быть непустым объектом")

    violation_types: dict[str, ViolationType] = {}
    for key, value in raw_types.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError("Ключи violation_types должны быть непустыми строками")
        if not isinstance(value, dict):
            raise ConfigError(f"Описание нарушения {key!r} должно быть объектом")
        title = _require_string(value, "title")
        description = _require_string(value, "description")
        severity = value.get("severity")
        if not isinstance(severity, str) or severity not in ALLOWED_SEVERITIES:
            raise ConfigError(
                f"У нарушения {key!r} поле severity должно быть 'minor' или 'major'"
            )
        violation_types[key] = ViolationType(
            key=key,
            title=title,
            description=description,
            severity=severity,
        )

    return BehaviorConfig(
        warnings_to_ban=warnings_to_ban,
        review_confidence_threshold=float(threshold),
        ignore_admins=ignore_admins,
        ban_in_channel=ban_in_channel,
        moderation_notice=moderation_notice,
        violation_types=MappingProxyType(violation_types),
    )


def _load_env(env_file: Path, environ: Mapping[str, str] | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_file.exists():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                # dotenv_values может вернуть и нестроковые значения при ручном
                # редактировании .env — приводим их к строке.
                values[key] = str(value)

    source = os.environ if environ is None else environ
    values.update({str(key): str(value) for key, value in source.items()})
    return values


def _required_env(values: Mapping[str, str], key: str) -> str:
    value = values.get(key, "").strip()
    if not value:
        raise ConfigError(f"Переменная окружения {key} обязательна и должна быть заполнена")
    return value


def _parse_bool(value: str, key: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Переменная {key} должна быть true или false, получено: {value!r}")


def _parse_chat_ref(value: str | None) -> int | str | None:
    """Преобразует ID чата или @username в int/str. Пустая строка -> None."""

    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        username = stripped if stripped.startswith("@") else f"@{stripped}"
        return username


def _parse_admin_ids(value: str) -> tuple[int, ...]:
    ids: set[int] = set()
    for chunk in value.replace(";", ",").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            ids.add(int(chunk))
        except ValueError as exc:
            raise ConfigError(
                f"ADMIN_IDS должен содержать числовые ID через запятую, ошибочное значение: {chunk!r}"
            ) from exc
    if not ids:
        raise ConfigError("ADMIN_IDS должен содержать хотя бы один ID администратора")
    return tuple(sorted(ids))


def load_settings(
    base_dir: str | Path | None = None,
    *,
    env_file: str | Path | None = None,
    config_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Settings:
    """Загружает настройки проекта.

    Аргументы нужны в основном для тестов: обычно достаточно вызвать
    ``load_settings()`` без параметров.
    """

    base = Path(base_dir).expanduser().resolve() if base_dir else PROJECT_ROOT
    env_path = Path(env_file).expanduser() if env_file else base / ".env"
    behavior_path = Path(config_path).expanduser() if config_path else base / "config" / "config.json"

    values = _load_env(env_path, environ)
    behavior = load_behavior_config(behavior_path)

    bot_token = _required_env(values, "TELEGRAM_BOT_TOKEN")
    llm_api_key = _required_env(values, "LLM_API_KEY")

    llm_base_url = values.get("LLM_BASE_URL", "").strip() or "https://api.deepseek.com/v1"
    llm_model = values.get("LLM_MODEL", "").strip() or "deepseek-chat"

    raw_timeout = values.get("LLM_TIMEOUT", "30").strip() or "30"
    try:
        llm_timeout = float(raw_timeout)
    except ValueError as exc:
        raise ConfigError("LLM_TIMEOUT должен быть числом секунд") from exc
    if llm_timeout <= 0:
        raise ConfigError("LLM_TIMEOUT должен быть больше нуля")

    llm_json_mode = _parse_bool(
        values.get("LLM_JSON_MODE", "true"),
        "LLM_JSON_MODE",
    )

    admin_ids = _parse_admin_ids(values.get("ADMIN_IDS", ""))
    admin_chat_id = _parse_chat_ref(values.get("ADMIN_CHAT_ID"))
    channel_id = _parse_chat_ref(values.get("CHANNEL_ID"))
    discussion_chat_id = _parse_chat_ref(values.get("DISCUSSION_CHAT_ID"))

    timezone_name = values.get("TIMEZONE", "").strip() or "Europe/Moscow"
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Неизвестный часовой пояс TIMEZONE={timezone_name!r}") from exc

    log_level = (values.get("LOG_LEVEL", "").strip() or "INFO").upper()
    if log_level not in ALLOWED_LOG_LEVELS:
        raise ConfigError(
            f"LOG_LEVEL должен быть одним из {sorted(ALLOWED_LOG_LEVELS)}, получено: {log_level!r}"
        )

    raw_data_dir = values.get("DATA_DIR", "").strip()
    if raw_data_dir:
        data_dir = Path(raw_data_dir).expanduser()
        if not data_dir.is_absolute():
            data_dir = base / data_dir
    else:
        data_dir = base / "data"

    return Settings(
        base_dir=base,
        data_dir=data_dir,
        config=behavior,
        bot_token=bot_token,
        admin_ids=admin_ids,
        admin_chat_id=admin_chat_id,
        channel_id=channel_id,
        discussion_chat_id=discussion_chat_id,
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url.rstrip("/"),
        llm_model=llm_model,
        llm_timeout=llm_timeout,
        llm_json_mode=llm_json_mode,
        timezone=timezone_name,
        log_level=log_level,
    )
