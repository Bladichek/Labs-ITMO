"""Хранение истории модерации, текущих данных пользователей и спорных карточек.

Файлы:
    data/history.json  — история удалений, предупреждений, банов и амнистий;
    data/users.json    — текущее количество предупреждений и статус бана;
    data/reviews.json  — карточки спорных комментариев для администраторов.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StorageError(RuntimeError):
    """Ошибка чтения/изменения файлов данных."""


@dataclass(slots=True)
class WarningResult:
    event: dict[str, Any]
    warnings: int
    ban_due: bool


@dataclass(slots=True)
class AmnestyResult:
    warning: dict[str, Any]
    event: dict[str, Any]
    warnings: int
    should_unban: bool
    user_id: int
    username: str | None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_username(username: str | None) -> str | None:
    if username is None:
        return None
    cleaned = username.strip().lstrip("@")
    return cleaned or None


class JsonStorage:
    """Атомарные операции с JSON-файлами под asyncio-блокировкой."""

    def __init__(self, data_dir: Path, warnings_to_ban: int) -> None:
        self.data_dir = Path(data_dir)
        self.history_path = self.data_dir / "history.json"
        self.users_path = self.data_dir / "users.json"
        self.reviews_path = self.data_dir / "reviews.json"
        self.warnings_to_ban = warnings_to_ban
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Инициализация и работа с файлами
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            if not self.history_path.exists():
                self._write_json(self.history_path, {"next_id": 1, "records": []})
            if not self.users_path.exists():
                self._write_json(self.users_path, {"users": {}})
            if not self.reviews_path.exists():
                self._write_json(self.reviews_path, {"next_id": 1, "items": {}})

    def _read_json(self, path: Path, default: dict[str, Any]) -> dict[str, Any]:
        if not path.exists():
            return default
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise StorageError(f"Не удалось прочитать {path.name}: {exc}") from exc
        if not isinstance(data, dict):
            raise StorageError(f"Файл {path.name} должен содержать JSON-объект")
        return data

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f"{path.name}.tmp")
        temp_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temp_path, path)

    def _load_history(self) -> dict[str, Any]:
        data = self._read_json(self.history_path, {"next_id": 1, "records": []})
        data.setdefault("next_id", 1)
        data.setdefault("records", [])
        if not isinstance(data["records"], list):
            raise StorageError("history.json: поле records должно быть списком")
        return data

    def _load_users(self) -> dict[str, Any]:
        data = self._read_json(self.users_path, {"users": {}})
        data.setdefault("users", {})
        if not isinstance(data["users"], dict):
            raise StorageError("users.json: поле users должно быть объектом")
        return data

    def _load_reviews(self) -> dict[str, Any]:
        data = self._read_json(self.reviews_path, {"next_id": 1, "items": {}})
        data.setdefault("next_id", 1)
        data.setdefault("items", {})
        if not isinstance(data["items"], dict):
            raise StorageError("reviews.json: поле items должно быть объектом")
        return data

    # ------------------------------------------------------------------
    # Пользователи и события
    # ------------------------------------------------------------------

    def _touch_user(
        self,
        users: dict[str, Any],
        user_id: int,
        username: str | None,
        display_name: str | None,
    ) -> dict[str, Any]:
        key = str(user_id)
        now = _utc_now()
        cleaned_username = _clean_username(username)
        user = users["users"].get(key)
        if user is None:
            user = {
                "user_id": int(user_id),
                "username": cleaned_username,
                "display_name": display_name,
                "warnings": 0,
                "banned": False,
                "banned_at": None,
                "total_deletions": 0,
                "total_warnings": 0,
                "total_bans": 0,
                "total_unbans": 0,
                "created_at": now,
                "updated_at": now,
            }
            users["users"][key] = user
            return user

        if cleaned_username is not None:
            user["username"] = cleaned_username
        if display_name is not None:
            user["display_name"] = display_name
        # Поддержка файлов, созданных более ранней версией.
        user.setdefault("warnings", 0)
        user.setdefault("banned", False)
        user.setdefault("banned_at", None)
        user.setdefault("total_deletions", 0)
        user.setdefault("total_warnings", 0)
        user.setdefault("total_bans", 0)
        user.setdefault("total_unbans", 0)
        user.setdefault("created_at", now)
        user["updated_at"] = now
        return user

    def _make_event(
        self,
        history: dict[str, Any],
        *,
        action: str,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        reason: str,
        source: str,
        violation_type: str | None = None,
        violation_title: str | None = None,
        severity: str | None = None,
        warning_number: int | None = None,
        deleted: bool = False,
        active: bool = False,
        amnestied: bool = False,
        amnestied_at: str | None = None,
        amnestied_by: int | None = None,
        amnestied_by_username: str | None = None,
        amnesty_note: str | None = None,
        chat_id: int | str | None = None,
        comment_message_id: int | None = None,
        review_id: int | None = None,
        related_record_id: int | None = None,
    ) -> dict[str, Any]:
        event_id = int(history.get("next_id", 1))
        history["next_id"] = event_id + 1
        event = {
            "id": event_id,
            "created_at": _utc_now(),
            "action": action,
            "user_id": int(user_id),
            "username": _clean_username(username),
            "display_name": display_name,
            "comment_text": comment_text,
            "reason": reason,
            "violation_type": violation_type,
            "violation_title": violation_title,
            "severity": severity,
            "warning_number": warning_number,
            "deleted": deleted,
            "active": active,
            "amnestied": amnestied,
            "amnestied_at": amnestied_at,
            "amnestied_by": amnestied_by,
            "amnestied_by_username": amnestied_by_username,
            "amnesty_note": amnesty_note,
            "source": source,
            "chat_id": chat_id,
            "comment_message_id": comment_message_id,
            "review_id": review_id,
            "related_record_id": related_record_id,
        }
        history["records"].append(event)
        return event

    async def record_delete(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        reason: str,
        violation_type: str | None,
        violation_title: str | None,
        severity: str | None,
        chat_id: int | str | None,
        comment_message_id: int | None,
        source: str = "llm",
        review_id: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            history = self._load_history()
            users = self._load_users()
            user = self._touch_user(users, user_id, username, display_name)
            user["total_deletions"] = int(user.get("total_deletions", 0)) + 1
            event = self._make_event(
                history,
                action="delete",
                user_id=user_id,
                username=username,
                display_name=display_name,
                comment_text=comment_text,
                reason=reason,
                violation_type=violation_type,
                violation_title=violation_title,
                severity=severity,
                deleted=True,
                active=False,
                source=source,
                chat_id=chat_id,
                comment_message_id=comment_message_id,
                review_id=review_id,
            )
            self._write_json(self.history_path, history)
            self._write_json(self.users_path, users)
            return event

    async def add_warning(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        reason: str,
        violation_type: str | None,
        violation_title: str | None,
        severity: str | None,
        chat_id: int | str | None,
        comment_message_id: int | None,
        source: str = "llm",
        review_id: int | None = None,
    ) -> WarningResult:
        async with self._lock:
            history = self._load_history()
            users = self._load_users()
            user = self._touch_user(users, user_id, username, display_name)
            user["warnings"] = int(user.get("warnings", 0)) + 1
            user["total_warnings"] = int(user.get("total_warnings", 0)) + 1
            # Предупреждение всегда выдаётся вместе с удалением комментария.
            user["total_deletions"] = int(user.get("total_deletions", 0)) + 1
            warning_number = int(user["warnings"])
            event = self._make_event(
                history,
                action="warning",
                user_id=user_id,
                username=username,
                display_name=display_name,
                comment_text=comment_text,
                reason=reason,
                violation_type=violation_type,
                violation_title=violation_title,
                severity=severity,
                warning_number=warning_number,
                deleted=True,
                active=True,
                source=source,
                chat_id=chat_id,
                comment_message_id=comment_message_id,
                review_id=review_id,
            )
            ban_due = warning_number >= self.warnings_to_ban and not bool(user.get("banned"))
            self._write_json(self.history_path, history)
            self._write_json(self.users_path, users)
            return WarningResult(event=event, warnings=warning_number, ban_due=ban_due)

    async def record_ban(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        reason: str,
        violation_type: str | None = None,
        violation_title: str | None = None,
        severity: str | None = None,
        chat_id: int | str | None = None,
        source: str = "system",
        review_id: int | None = None,
        related_record_id: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            history = self._load_history()
            users = self._load_users()
            user = self._touch_user(users, user_id, username, display_name)
            if not bool(user.get("banned")):
                user["banned"] = True
                user["banned_at"] = _utc_now()
                user["total_bans"] = int(user.get("total_bans", 0)) + 1
            event = self._make_event(
                history,
                action="ban",
                user_id=user_id,
                username=username,
                display_name=display_name,
                comment_text=comment_text,
                reason=reason,
                violation_type=violation_type,
                violation_title=violation_title,
                severity=severity,
                active=False,
                source=source,
                chat_id=chat_id,
                review_id=review_id,
                related_record_id=related_record_id,
            )
            self._write_json(self.history_path, history)
            self._write_json(self.users_path, users)
            return event

    async def record_unban(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str = "",
        reason: str,
        violation_type: str | None = None,
        violation_title: str | None = None,
        severity: str | None = None,
        chat_id: int | str | None = None,
        source: str = "admin",
        review_id: int | None = None,
        related_record_id: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            history = self._load_history()
            users = self._load_users()
            user = self._touch_user(users, user_id, username, display_name)
            if bool(user.get("banned")):
                user["total_unbans"] = int(user.get("total_unbans", 0)) + 1
            user["banned"] = False
            user["banned_at"] = None
            event = self._make_event(
                history,
                action="unban",
                user_id=user_id,
                username=username,
                display_name=display_name,
                comment_text=comment_text,
                reason=reason,
                violation_type=violation_type,
                violation_title=violation_title,
                severity=severity,
                active=False,
                source=source,
                chat_id=chat_id,
                review_id=review_id,
                related_record_id=related_record_id,
            )
            self._write_json(self.history_path, history)
            self._write_json(self.users_path, users)
            return event

    async def record_skip(
        self,
        *,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        reason: str,
        violation_type: str | None,
        violation_title: str | None,
        severity: str | None,
        chat_id: int | str | None,
        comment_message_id: int | None,
        source: str = "admin",
        review_id: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            history = self._load_history()
            users = self._load_users()
            self._touch_user(users, user_id, username, display_name)
            event = self._make_event(
                history,
                action="skipped",
                user_id=user_id,
                username=username,
                display_name=display_name,
                comment_text=comment_text,
                reason=reason,
                violation_type=violation_type,
                violation_title=violation_title,
                severity=severity,
                deleted=False,
                active=False,
                source=source,
                chat_id=chat_id,
                comment_message_id=comment_message_id,
                review_id=review_id,
            )
            self._write_json(self.history_path, history)
            self._write_json(self.users_path, users)
            return event

    # ------------------------------------------------------------------
    # Чтение
    # ------------------------------------------------------------------

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        async with self._lock:
            users = self._load_users()
            user = users["users"].get(str(user_id))
            return dict(user) if isinstance(user, dict) else None

    async def find_user(
        self,
        *,
        username: str | None = None,
        user_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Ищет пользователя в текущих данных, затем в истории по юзернейму."""

        cleaned = _clean_username(username)
        async with self._lock:
            users = self._load_users()
            history = self._load_history()

            if user_id is not None:
                entry = users["users"].get(str(user_id))
                if isinstance(entry, dict):
                    return dict(entry)
            if cleaned is not None:
                lowered = cleaned.lower()
                for entry in users["users"].values():
                    if isinstance(entry, dict) and str(entry.get("username") or "").lower() == lowered:
                        return dict(entry)

            # Пользователь мог сменить username: ищем последнее упоминание в истории.
            for record in reversed(history["records"]):
                if not isinstance(record, dict):
                    continue
                match = False
                if user_id is not None and record.get("user_id") == user_id:
                    match = True
                if cleaned is not None and str(record.get("username") or "").lower() == cleaned.lower():
                    match = True
                if not match:
                    continue
                current = users["users"].get(str(record.get("user_id")))
                result = dict(current) if isinstance(current, dict) else {
                    "user_id": record.get("user_id"),
                    "username": record.get("username"),
                    "display_name": record.get("display_name"),
                    "warnings": 0,
                    "banned": False,
                    "total_deletions": 0,
                    "total_warnings": 0,
                    "total_bans": 0,
                    "total_unbans": 0,
                }
                result.setdefault("username", record.get("username"))
                result.setdefault("display_name", record.get("display_name"))
                return result
            return None

    async def get_history(
        self,
        *,
        username: str | None = None,
        user_id: int | None = None,
        action: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        cleaned = _clean_username(username)
        async with self._lock:
            history = self._load_history()
            records = [record for record in history["records"] if isinstance(record, dict)]

        if user_id is not None:
            records = [record for record in records if record.get("user_id") == user_id]
        if cleaned is not None:
            lowered = cleaned.lower()
            records = [
                record
                for record in records
                if str(record.get("username") or "").lower() == lowered
            ]
        if action is not None:
            records = [record for record in records if record.get("action") == action]
        records.sort(key=lambda record: int(record.get("id", 0)), reverse=True)
        if limit is not None:
            records = records[:limit]
        return records

    async def get_active_warnings(
        self,
        *,
        username: str | None = None,
        user_id: int | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        cleaned = _clean_username(username)
        async with self._lock:
            history = self._load_history()
            records = [
                record
                for record in history["records"]
                if isinstance(record, dict)
                and record.get("action") == "warning"
                and bool(record.get("active"))
                and not bool(record.get("amnestied"))
            ]

        if user_id is not None:
            records = [record for record in records if record.get("user_id") == user_id]
        if cleaned is not None:
            lowered = cleaned.lower()
            records = [
                record
                for record in records
                if str(record.get("username") or "").lower() == lowered
            ]
        records.sort(key=lambda record: int(record.get("id", 0)), reverse=True)
        if limit is not None:
            records = records[:limit]
        return records

    # ------------------------------------------------------------------
    # Амнистия
    # ------------------------------------------------------------------

    async def amnesty_warning(
        self,
        record_id: int,
        *,
        admin_id: int,
        admin_username: str | None,
        note: str | None = None,
    ) -> AmnestyResult:
        async with self._lock:
            history = self._load_history()
            users = self._load_users()
            record = next(
                (
                    item
                    for item in history["records"]
                    if isinstance(item, dict) and item.get("id") == record_id
                ),
                None,
            )
            if record is None:
                raise StorageError(f"Запись #{record_id} не найдена в истории")
            if record.get("action") != "warning":
                raise StorageError(f"Запись #{record_id} не является предупреждением")
            if record.get("amnestied") or not record.get("active"):
                raise StorageError(f"Предупреждение #{record_id} уже аннулировано")

            now = _utc_now()
            record["active"] = False
            record["amnestied"] = True
            record["amnestied_at"] = now
            record["amnestied_by"] = int(admin_id)
            record["amnestied_by_username"] = _clean_username(admin_username)
            record["amnesty_note"] = note

            user_id = int(record["user_id"])
            user = self._touch_user(
                users,
                user_id,
                record.get("username"),
                record.get("display_name"),
            )
            user["warnings"] = max(0, int(user.get("warnings", 0)) - 1)

            event = self._make_event(
                history,
                action="amnesty",
                user_id=user_id,
                username=record.get("username"),
                display_name=record.get("display_name"),
                comment_text=str(record.get("comment_text") or ""),
                reason=note or "Предупреждение аннулировано администратором",
                violation_type=record.get("violation_type"),
                violation_title=record.get("violation_title"),
                severity=record.get("severity"),
                warning_number=record.get("warning_number"),
                deleted=False,
                active=False,
                amnestied=True,
                amnestied_at=now,
                amnestied_by=int(admin_id),
                amnestied_by_username=_clean_username(admin_username),
                amnesty_note=note,
                source="admin",
                chat_id=record.get("chat_id"),
                comment_message_id=record.get("comment_message_id"),
                review_id=record.get("review_id"),
                related_record_id=record_id,
            )
            should_unban = bool(user.get("banned")) and int(user["warnings"]) < self.warnings_to_ban
            self._write_json(self.history_path, history)
            self._write_json(self.users_path, users)
            return AmnestyResult(
                warning=record,
                event=event,
                warnings=int(user["warnings"]),
                should_unban=should_unban,
                user_id=user_id,
                username=record.get("username"),
            )

    # ------------------------------------------------------------------
    # Карточки спорных комментариев
    # ------------------------------------------------------------------

    async def create_review(
        self,
        *,
        chat_id: int | str,
        comment_message_id: int,
        thread_root_id: int | None,
        user_id: int,
        username: str | None,
        display_name: str | None,
        comment_text: str,
        sent_at: str | None,
        reason: str,
        violation_type: str | None,
        violation_title: str | None,
        severity: str | None,
        confidence: float,
        warnings_at_creation: int,
    ) -> dict[str, Any]:
        async with self._lock:
            reviews = self._load_reviews()
            review_id = int(reviews.get("next_id", 1))
            reviews["next_id"] = review_id + 1
            review = {
                "id": review_id,
                "created_at": _utc_now(),
                "status": "pending",
                "chat_id": chat_id,
                "comment_message_id": int(comment_message_id),
                "thread_root_id": thread_root_id,
                "user_id": int(user_id),
                "username": _clean_username(username),
                "display_name": display_name,
                "comment_text": comment_text,
                "sent_at": sent_at,
                "reason": reason,
                "violation_type": violation_type,
                "violation_title": violation_title,
                "severity": severity,
                "confidence": float(confidence),
                "warnings_at_creation": int(warnings_at_creation),
                "cards": [],
                "resolved_action": None,
                "resolved_by": None,
                "resolved_by_username": None,
                "resolved_at": None,
                "resolution_note": None,
            }
            reviews["items"][str(review_id)] = review
            self._write_json(self.reviews_path, reviews)
            return review

    async def get_review(self, review_id: int) -> dict[str, Any] | None:
        async with self._lock:
            reviews = self._load_reviews()
            review = reviews["items"].get(str(review_id))
            return dict(review) if isinstance(review, dict) else None

    async def add_review_card(
        self,
        review_id: int,
        *,
        chat_id: int | str,
        message_id: int,
    ) -> None:
        async with self._lock:
            reviews = self._load_reviews()
            review = reviews["items"].get(str(review_id))
            if not isinstance(review, dict):
                raise StorageError(f"Карточка #{review_id} не найдена")
            cards = review.setdefault("cards", [])
            card = {"chat_id": chat_id, "message_id": int(message_id)}
            if card not in cards:
                cards.append(card)
            self._write_json(self.reviews_path, reviews)

    async def resolve_review(
        self,
        review_id: int,
        *,
        action: str,
        admin_id: int,
        admin_username: str | None,
        note: str,
    ) -> dict[str, Any]:
        async with self._lock:
            reviews = self._load_reviews()
            review = reviews["items"].get(str(review_id))
            if not isinstance(review, dict):
                raise StorageError(f"Карточка #{review_id} не найдена")
            if review.get("status") != "pending":
                raise StorageError(f"Карточка #{review_id} уже обработана")
            review["status"] = "resolved"
            review["resolved_action"] = action
            review["resolved_by"] = int(admin_id)
            review["resolved_by_username"] = _clean_username(admin_username)
            review["resolved_at"] = _utc_now()
            review["resolution_note"] = note
            self._write_json(self.reviews_path, reviews)
            return review
