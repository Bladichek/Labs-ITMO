"""Inline-клавиатуры."""

from __future__ import annotations

from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def review_keyboard(review_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Пропустить", callback_data=f"review:skip:{review_id}"),
                InlineKeyboardButton("🗑 Удалить", callback_data=f"review:delete:{review_id}"),
                InlineKeyboardButton(
                    "⚠️ Предупреждение",
                    callback_data=f"review:warn:{review_id}",
                ),
            ]
        ]
    )


def amnesty_keyboard(records: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                f"♻️ Аннулировать #{record.get('id')}",
                callback_data=f"amnesty:{record.get('id')}",
            )
        ]
        for record in records
    ]
    return InlineKeyboardMarkup(rows)
