"""Общие модели данных для workflow модерации."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class ModerationDecision:
    """Результат прохождения комментария через workflow.

    action:
        * ``none`` — нарушения нет, ничего не делаем;
        * ``delete`` — незначительное нарушение, удалить комментарий;
        * ``warn`` — серьёзное нарушение, удалить комментарий и выдать предупреждение;
        * ``review`` — спорная ситуация, отправить карточку администратору.
    """

    action: str
    reason: str
    violation_type: str | None = None
    violation_title: str | None = None
    severity: str | None = None
    confidence: float = 0.0
    ambiguous: bool = False
    raw: dict[str, Any] = field(default_factory=dict)
