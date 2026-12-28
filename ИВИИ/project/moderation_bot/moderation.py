"""Workflow принятия решения по комментарию.

Шаги:
    1. нормализация текста;
    2. классификация через LLM;
    3. применение политики из config.json (градация нарушения, порог уверенности);
    4. получение действия для бота: none / delete / warn / review.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from .config import BehaviorConfig, ViolationType
from .llm import LLMClassifier, LLMError
from .models import ModerationDecision

logger = logging.getLogger(__name__)


def normalize_comment(text: str) -> str:
    """Аккуратно нормализует текст перед отправкой в LLM."""

    value = unicodedata.normalize("NFKC", text).strip()
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value


class ModerationWorkflow:
    """Оркестратор шагов модерации."""

    def __init__(self, behavior: BehaviorConfig, classifier: LLMClassifier) -> None:
        self._behavior = behavior
        self._classifier = classifier

    def _find_violation(self, key: str | None) -> ViolationType | None:
        if not key:
            return None
        direct = self._behavior.get_violation(key)
        if direct is not None:
            return direct
        normalized = key.strip().lower()
        for violation in self._behavior.violation_types.values():
            if violation.key.lower() == normalized or violation.title.lower() == normalized:
                return violation
        return None

    def _review(
        self,
        reason: str,
        classification: dict[str, Any],
        violation: ViolationType | None = None,
    ) -> ModerationDecision:
        return ModerationDecision(
            action="review",
            reason=reason,
            violation_type=violation.key if violation else classification.get("violation_type"),
            violation_title=violation.title if violation else None,
            severity=violation.severity if violation else None,
            confidence=float(classification.get("confidence", 0.0)),
            ambiguous=True,
            raw=classification,
        )

    async def run_workflow(self, text: str) -> ModerationDecision:
        normalized = normalize_comment(text)
        if not normalized:
            return ModerationDecision(
                action="none",
                reason="Пустой комментарий",
                confidence=1.0,
            )

        try:
            classification = await self._classifier.classify(normalized)
        except LLMError as exc:
            logger.warning("LLM classification failed: %s", exc)
            return ModerationDecision(
                action="review",
                reason=f"Не удалось получить оценку LLM: {exc}",
                ambiguous=True,
            )
        except Exception:  # pragma: no cover - защита от неожиданных ошибок клиента
            logger.exception("Unexpected error while calling LLM")
            return ModerationDecision(
                action="review",
                reason="Внутренняя ошибка при обращении к LLM",
                ambiguous=True,
            )

        violation = self._find_violation(classification.get("violation_type"))
        reason = classification.get("reason", "Причина не указана моделью")
        confidence = float(classification.get("confidence", 0.0))

        # Спорная ситуация: сомневается модель или уверенность ниже порога.
        if classification.get("ambiguous") or confidence < self._behavior.review_confidence_threshold:
            return self._review(reason, classification, violation)

        if not classification.get("violation"):
            return ModerationDecision(
                action="none",
                reason=reason,
                confidence=confidence,
                raw=classification,
            )

        if violation is None:
            unknown_key = classification.get("violation_type")
            detail = f"Неизвестный тип нарушения: {unknown_key!r}" if unknown_key else "Тип нарушения не указан"
            return ModerationDecision(
                action="review",
                reason=f"{reason}. {detail}",
                violation_type=classification.get("violation_type"),
                confidence=confidence,
                ambiguous=True,
                raw=classification,
            )

        action = "warn" if violation.is_major else "delete"
        return ModerationDecision(
            action=action,
            reason=reason,
            violation_type=violation.key,
            violation_title=violation.title,
            severity=violation.severity,
            confidence=confidence,
            ambiguous=False,
            raw=classification,
        )
