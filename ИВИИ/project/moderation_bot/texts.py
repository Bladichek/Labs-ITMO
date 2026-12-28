"""Формирование HTML-сообщений бота."""

from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

from .config import BehaviorConfig

SEVERITY_LABELS = {
    "minor": "незначительное",
    "major": "серьёзное",
}

ACTION_LABELS = {
    "delete": "Удаление комментария",
    "warning": "Предупреждение",
    "ban": "Бан",
    "amnesty": "Амнистия предупреждения",
    "unban": "Разбан",
    "skipped": "Пропуск комментария",
}

ACTION_ICONS = {
    "delete": "🗑",
    "warning": "⚠️",
    "ban": "🚫",
    "amnesty": "♻️",
    "unban": "✅",
    "skipped": "👌",
}

REVIEW_ACTION_LABELS = {
    "skip": "пропустить",
    "delete": "удалить",
    "warn": "выдать предупреждение",
}

SOURCE_LABELS = {
    "llm": "LLM",
    "admin": "администратор",
    "system": "система",
}


def mention(user_id: int, username: str | None, display_name: str | None) -> str:
    if username:
        label = f"@{username}"
    else:
        label = display_name or "пользователь"
    return f'<a href="tg://user?id={int(user_id)}">{escape(label)}</a>'


def user_line(user_id: int, username: str | None, display_name: str | None) -> str:
    details: list[str] = []
    if username and display_name:
        details.append(escape(display_name))
    details.append(f"ID <code>{int(user_id)}</code>")
    return f"{mention(user_id, username, display_name)} ({', '.join(details)})"


def truncate(text: str | None, limit: int) -> str:
    value = text or ""
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def format_time(value: str | datetime | None, timezone_name: str) -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return value
    elif isinstance(value, datetime):
        moment = value
    else:
        return "—"

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        local = moment.astimezone(ZoneInfo(timezone_name))
    except (KeyError, ValueError):  # pragma: no cover - timezone проверяется при загрузке
        local = moment
    return local.strftime("%d.%m.%Y %H:%M")


def warning_text(
    *,
    user_id: int,
    username: str | None,
    display_name: str | None,
    reason: str,
    violation_title: str | None,
    severity: str | None,
    warnings: int,
    threshold: int,
    banned: bool,
) -> str:
    lines = [
        f"⚠️ {mention(user_id, username, display_name)}, ваш комментарий удалён.",
        "",
        f"<b>Причина:</b> {escape(truncate(reason, 400))}",
    ]
    if violation_title:
        lines.append(
            f"<b>Нарушение:</b> {escape(violation_title)} "
            f"({SEVERITY_LABELS.get(severity, 'не определена')})"
        )
    lines.append(f"<b>Выдано предупреждение:</b> {warnings} из {threshold}")
    if banned:
        lines.append(
            "\n🚫 Достигнут лимит предупреждений — вы заблокированы в обсуждениях канала."
        )
    return "\n".join(lines)


def review_card_text(
    review: dict[str, Any],
    behavior: BehaviorConfig,
    timezone_name: str,
) -> str:
    title = review.get("violation_title") or "Не определён"
    severity = SEVERITY_LABELS.get(review.get("severity"), "не определена")
    reason = truncate(review.get("reason") or "Причина не указана", 500)
    comment = truncate(review.get("comment_text") or "", 1500)
    warnings = review.get("warnings_at_creation", 0)
    confidence = float(review.get("confidence", 0.0))
    sent_at = format_time(review.get("sent_at") or review.get("created_at"), timezone_name)

    return "\n".join(
        [
            f"🟡 <b>Комментарий требует решения администратора</b> (#{review.get('id')})",
            "",
            f"👤 <b>Пользователь:</b> {user_line(int(review['user_id']), review.get('username'), review.get('display_name'))}",
            f"🕒 <b>Время отправки:</b> {sent_at}",
            f"⚠️ <b>Предполагаемый тип нарушения:</b> {escape(str(title))} ({severity})",
            f"📝 <b>Предполагаемая причина:</b> {escape(reason)}",
            f"📊 <b>Уверенность модели:</b> {confidence:.0%}",
            f"🔢 <b>Предупреждений у пользователя:</b> {warnings} из {behavior.warnings_to_ban}",
            "",
            "💬 <b>Текст комментария:</b>",
            f"<blockquote>{escape(comment)}</blockquote>",
        ]
    )


def review_resolved_text(review: dict[str, Any], timezone_name: str) -> str:
    if review.get("resolved_by_username"):
        admin = f"@{escape(str(review['resolved_by_username']))}"
    else:
        admin = f"ID <code>{review.get('resolved_by')}</code>"
    note = review.get("resolution_note") or REVIEW_ACTION_LABELS.get(
        str(review.get("resolved_action")), "решение принято"
    )
    comment = truncate(review.get("comment_text") or "", 600)
    return "\n".join(
        [
            "✅ <b>Решение по комментарию принято</b>",
            "",
            f"👤 <b>Пользователь:</b> {user_line(int(review['user_id']), review.get('username'), review.get('display_name'))}",
            f"📌 <b>Действие:</b> {escape(str(note))}",
            f"👮 <b>Администратор:</b> {admin}",
            f"🕒 <b>Время:</b> {format_time(review.get('resolved_at'), timezone_name)}",
            "",
            f"💬 {escape(comment)}",
        ]
    )


def history_text(records: list[dict[str, Any]], timezone_name: str) -> str:
    if not records:
        return "История пуста."

    blocks: list[str] = []
    for record in records:
        action = str(record.get("action"))
        icon = ACTION_ICONS.get(action, "•")
        label = ACTION_LABELS.get(action, action)
        user = mention(
            int(record.get("user_id", 0)),
            record.get("username"),
            record.get("display_name"),
        )
        lines = [
            f"{icon} <b>#{record.get('id')} — {label}</b>",
            f"👤 {user} (<code>{record.get('user_id')}</code>)",
            f"🕒 {format_time(record.get('created_at'), timezone_name)}",
        ]
        if record.get("violation_title"):
            severity = SEVERITY_LABELS.get(record.get("severity"), "не определена")
            lines.append(
                f"⚠️ {escape(str(record['violation_title']))} ({severity})"
            )
        if action == "warning" and record.get("warning_number") is not None:
            lines.append(f"🔢 Предупреждение №{record['warning_number']}")
        if record.get("amnestied") and action == "warning":
            lines.append("♻️ Аннулировано")
        if record.get("related_record_id") is not None and action in {"amnesty", "ban", "unban"}:
            lines.append(f"↪️ Связано с записью #{record['related_record_id']}")
        lines.append(f"📄 {escape(truncate(record.get('reason'), 200))}")
        comment = truncate(record.get("comment_text"), 120)
        if comment:
            lines.append(f"💬 {escape(comment)}")
        source = SOURCE_LABELS.get(str(record.get("source")), str(record.get("source")))
        lines.append(f"<i>Источник: {escape(source)}</i>")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def active_warnings_text(
    records: list[dict[str, Any]],
    *,
    username: str | None,
    timezone_name: str,
) -> str:
    if not records:
        return "Активных предупреждений не найдено."

    who = f"@{escape(username)}" if username else "пользователя"
    lines = [f"♻️ <b>Активные предупреждения {who}</b>", ""]
    for record in records:
        comment = truncate(record.get("comment_text"), 100)
        reason = truncate(record.get("reason"), 140)
        lines.append(
            f"<b>#{record.get('id')}</b> — "
            f"{format_time(record.get('created_at'), timezone_name)} — "
            f"{escape(reason)}"
        )
        if comment:
            lines.append(f"   💬 {escape(comment)}")
    lines.append("")
    lines.append("Нажмите кнопку под сообщением, чтобы аннулировать предупреждение.")
    return "\n".join(lines)


def status_text(user: dict[str, Any], threshold: int) -> str:
    banned = "да" if user.get("banned") else "нет"
    warnings = int(user.get("warnings", 0))
    lines = [
        f"👤 {user_line(int(user['user_id']), user.get('username'), user.get('display_name'))}",
        f"⚠️ <b>Активных предупреждений:</b> {warnings} из {threshold}",
        f"🚫 <b>Забанен:</b> {banned}",
        f"🗑 <b>Всего удалений:</b> {user.get('total_deletions', 0)}",
        f"⚠️ <b>Всего предупреждений:</b> {user.get('total_warnings', 0)}",
        f"🚫 <b>Всего банов:</b> {user.get('total_bans', 0)}",
    ]
    return "\n".join(lines)


def help_text() -> str:
    return """🤖 <b>Бот модерации комментариев</b>

Он следит за комментариями в связанной с каналом группе обсуждения:
• незначительные нарушения — удаляет комментарий;
• серьёзные нарушения — удаляет комментарий и выдаёт предупреждение;
• после лимита предупреждений — банит пользователя;
• спорные случаи — присылает карточку администратору с кнопками.

<b>Команды администратора</b>
/history [@username | ID] — последние записи истории
/amnesty @username — активные предупреждения и кнопки амнистии
/amnesty &lt;id&gt; — аннулировать предупреждение по номеру записи
/status @username — предупреждения и статус пользователя
/unban @username — снять бан вручную
/help — это сообщение"""


def amnesty_usage() -> str:
    return (
        "Использование:\n"
        "/amnesty @username — показать активные предупреждения пользователя\n"
        "/amnesty <id> — аннулировать предупреждение по номеру записи\n"
        "/amnesty user:<id> — показать активные предупреждения по ID пользователя"
    )


def history_usage() -> str:
    return (
        "Использование:\n"
        "/history — последние записи\n"
        "/history @username — записи пользователя\n"
        "/history 123456789 — записи по ID пользователя\n"
        "/history @username warning — только предупреждения "
        "(delete, warning, ban, amnesty, unban, skipped)"
    )
