"""Демонстрационный прогон workflow без Telegram.

Офлайн-режим использует зафиксированные ответы LLM из demo/cases.json.
Live-режим вызывает настоящую модель из .env. В обоих режимах Telegram
подменяется локальным эмулятором, а данные пишутся во временную папку.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from telegram.error import BadRequest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from moderation_bot.admins import AdminRegistry
from moderation_bot.config import ConfigError, Settings, load_settings
from moderation_bot.llm import LLMClassifier, LLMError, parse_classification
from moderation_bot.moderation import ModerationWorkflow
from moderation_bot.runtime import RuntimeState
from moderation_bot.service import ModerationService
from moderation_bot.storage import JsonStorage

DEFAULT_CASES = ROOT / "demo" / "cases.json"
ADMIN_ID = 999
CHANNEL_ID = -1000
DISCUSSION_CHAT_ID = -2000


class FixtureClassifier:
    """Подставляет заранее записанный ответ LLM для повторяемого прогона."""

    def __init__(self, spec: dict[str, Any] | None) -> None:
        self.spec = spec or {}

    async def classify(self, text: str) -> dict[str, Any]:
        spec = self.spec
        if "error" in spec:
            raise LLMError(str(spec["error"]))
        if "raw" in spec:
            return parse_classification(str(spec["raw"]))
        if "result" in spec:
            return parse_classification(
                json.dumps(spec["result"], ensure_ascii=False)
            )
        raise LLMError("Для этого входа ответ LLM не предусмотрен")


class RecordingClassifier:
    """Обёртка, запоминающая последний ответ/ошибку классификатора."""

    def __init__(self, base: Any) -> None:
        self.base = base
        self.calls = 0
        self.last_result: dict[str, Any] | None = None
        self.last_error: str | None = None

    async def classify(self, text: str) -> dict[str, Any]:
        self.calls += 1
        self.last_result = None
        self.last_error = None
        try:
            result = await self.base.classify(text)
        except LLMError as exc:
            self.last_error = str(exc)
            raise
        self.last_result = result
        return result


class DemoBot:
    """Минимальный эмулятор Telegram Bot API для демонстрации."""

    id = 42

    def __init__(self, fail_delete_ids: set[int] | None = None) -> None:
        self.fail_delete_ids = fail_delete_ids or set()
        self.deleted: list[tuple[Any, int]] = []
        self.bans: list[tuple[Any, int]] = []
        self.unbans: list[tuple[Any, int]] = []
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self._next_message_id = 5000

    async def get_chat_administrators(self, chat_id: Any) -> list[Any]:
        return []

    async def send_message(self, **kwargs: Any) -> Any:
        self._next_message_id += 1
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=self._next_message_id)

    async def delete_message(self, chat_id: Any, message_id: int) -> bool:
        if message_id in self.fail_delete_ids:
            raise BadRequest("Message can't be deleted (демонстрационный сбой)")
        self.deleted.append((chat_id, message_id))
        return True

    async def ban_chat_member(
        self,
        chat_id: Any,
        user_id: int,
        **kwargs: Any,
    ) -> bool:
        self.bans.append((chat_id, user_id))
        return True

    async def unban_chat_member(
        self,
        chat_id: Any,
        user_id: int,
        **kwargs: Any,
    ) -> bool:
        self.unbans.append((chat_id, user_id))
        return True

    async def edit_message_text(self, **kwargs: Any) -> bool:
        self.edits.append(kwargs)
        return True


def _offline_settings() -> Settings:
    environ = {
        "TELEGRAM_BOT_TOKEN": "123456:OFFLINE-DEMO",
        "LLM_API_KEY": "offline-demo",
        "LLM_BASE_URL": "https://offline.invalid/v1",
        "LLM_MODEL": "offline-fixture",
        "LLM_TIMEOUT": "30",
        "LLM_JSON_MODE": "true",
        "ADMIN_IDS": str(ADMIN_ID),
        "ADMIN_CHAT_ID": "",
        "CHANNEL_ID": str(CHANNEL_ID),
        "DISCUSSION_CHAT_ID": str(DISCUSSION_CHAT_ID),
        "TIMEZONE": "Europe/Moscow",
        "LOG_LEVEL": "WARNING",
        "DATA_DIR": "",
    }
    return load_settings(base_dir=ROOT, environ=environ)


def _make_message(case: dict[str, Any], message_id: int) -> Any:
    user = case["user"]
    from_user = SimpleNamespace(
        id=int(user["id"]),
        is_bot=False,
        username=user.get("username"),
        full_name=user.get("display_name") or "Пользователь",
    )
    return SimpleNamespace(
        is_automatic_forward=False,
        chat=SimpleNamespace(id=DISCUSSION_CHAT_ID),
        from_user=from_user,
        sender_chat=None,
        text=case.get("text") or "",
        caption=None,
        message_id=message_id,
        date=datetime.now(timezone.utc),
        reply_to_message=SimpleNamespace(message_id=50),
        message_thread_id=None,
    )


def _read_review_ids(storage: JsonStorage) -> set[str]:
    data = json.loads(storage.reviews_path.read_text(encoding="utf-8"))
    return set((data.get("items") or {}).keys())


def _read_users(storage: JsonStorage) -> dict[str, Any]:
    data = json.loads(storage.users_path.read_text(encoding="utf-8"))
    return data.get("users") or {}


def _md_cell(value: Any, limit: int | None = None) -> str:
    text = " ".join(str(value).split())
    if limit is not None and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text.replace("|", "\\|")


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)].rstrip() + "…"


def _user_label(case: dict[str, Any]) -> str:
    user = case["user"]
    username = user.get("username")
    label = f"@{username}" if username else user.get("display_name") or "—"
    return f"{label} (ID {user['id']})"


def _describe_classification(
    classifier: RecordingClassifier,
    settings: Settings,
) -> str:
    if classifier.calls == 0:
        return "LLM не вызывалась"
    if classifier.last_error:
        return f"ошибка: {_truncate(classifier.last_error, 90)}"
    result = classifier.last_result or {}
    confidence = float(result.get("confidence", 0.0))
    if not result.get("violation"):
        return f"нет нарушения (conf {confidence:.2f})"

    violation_type = result.get("violation_type")
    info = settings.config.get_violation(violation_type)
    type_part = str(violation_type or "—")
    if info is None:
        type_part += " (неизвестный тип)"
    else:
        type_part += f" / {info.severity}"
    parts = [type_part, f"conf {confidence:.2f}"]
    if result.get("ambiguous"):
        parts.append("ambiguous")
    return ", ".join(parts)


def _describe_reason(classifier: RecordingClassifier) -> str:
    if classifier.last_result:
        return str(classifier.last_result.get("reason") or "")
    if classifier.last_error:
        return classifier.last_error
    return ""


def _format_outcome(
    *,
    actual: str,
    new_events: list[dict[str, Any]],
    new_review_ids: list[str],
    actual_ban: bool,
    threshold: int,
) -> str:
    if actual == "review" and new_review_ids:
        return f"карточка администратору #{new_review_ids[0]} (ожидает решения)"
    if actual == "warn":
        warnings = [event for event in new_events if event.get("action") == "warning"]
        number = warnings[0].get("warning_number", "?") if warnings else "?"
        text = f"комментарий удалён + предупреждение {number} из {threshold}"
        if actual_ban:
            text += " + бан"
        return text
    if actual == "delete":
        return "комментарий удалён"
    return "без действий"


async def _run_cases(
    settings: Settings,
    cases: list[dict[str, Any]],
    *,
    live: bool,
    live_classifier: LLMClassifier | None,
) -> tuple[str, int, int]:
    with tempfile.TemporaryDirectory(prefix="moderation-demo-") as tmp:
        storage = JsonStorage(Path(tmp), settings.config.warnings_to_ban)
        await storage.initialize()
        bot = DemoBot()
        state = RuntimeState(
            channel_id=CHANNEL_ID,
            discussion_chat_id=DISCUSSION_CHAT_ID,
        )
        admins = AdminRegistry(settings)

        results: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for index, case in enumerate(cases, start=1):
            if live and case.get("offline_only"):
                skipped.append(case)
                continue

            message_id = 1000 + index
            if case.get("fail_delete"):
                bot.fail_delete_ids.add(message_id)

            before_event_ids = {
                int(event["id"]) for event in await storage.get_history()
            }
            before_review_ids = _read_review_ids(storage)
            before_bans = len(bot.bans)

            if live:
                if live_classifier is None:
                    raise RuntimeError("Live-классификатор не передан")
                base: Any = live_classifier
            else:
                base = FixtureClassifier(case.get("llm"))
            classifier = RecordingClassifier(base)
            workflow = ModerationWorkflow(settings.config, classifier)
            service = ModerationService(settings, storage, workflow, state, admins)
            message = _make_message(case, message_id)

            await service.handle_comment(bot, message)

            after_events = await storage.get_history()
            new_events = [
                event
                for event in after_events
                if int(event["id"]) not in before_event_ids
            ]
            after_review_ids = _read_review_ids(storage)
            new_review_ids = sorted(after_review_ids - before_review_ids)
            actual_ban = len(bot.bans) > before_bans

            if new_review_ids:
                actual = "review"
            elif any(event.get("action") == "warning" for event in new_events):
                actual = "warn"
            elif any(event.get("action") == "delete" for event in new_events):
                actual = "delete"
            else:
                actual = "none"

            expected = str(case.get("expect", "none"))
            expected_ban = bool(case.get("expect_ban", False))
            matched = actual == expected and actual_ban == expected_ban
            user_state = await storage.get_user(int(case["user"]["id"]))

            results.append(
                {
                    "case": case,
                    "message_id": message_id,
                    "classification": classifier,
                    "actual": actual,
                    "actual_ban": actual_ban,
                    "new_events": new_events,
                    "new_review_ids": new_review_ids,
                    "user_state": user_state,
                    "matched": matched,
                    "expected": expected,
                    "expected_ban": expected_ban,
                }
            )

        total = len(results)
        matched = sum(1 for result in results if result["matched"])
        report = await _render_report(
            settings=settings,
            results=results,
            bot=bot,
            storage=storage,
            live=live,
            skipped=skipped,
            total=total,
            matched=matched,
        )
        return report, total, matched


async def _render_report(
    *,
    settings: Settings,
    results: list[dict[str, Any]],
    bot: DemoBot,
    storage: JsonStorage,
    live: bool,
    skipped: list[dict[str, Any]],
    total: int,
    matched: int,
) -> str:
    mode_note = (
        "**Режим:** офлайн (зафиксированные ответы LLM из `demo/cases.json`). "
        "Реальные API не вызывались."
        if not live
        else "**Режим:** live (использована реальная LLM из `.env`)."
    )
    lines: list[str] = [
        "# Демонстрационный прогон workflow",
        "",
        f"Дата прогона: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "",
        mode_note,
        "",
        (
            "Telegram в демо заменён локальным эмулятором: сообщения не отправляются "
            "в реальный чат, но проходят через настоящие `ModerationWorkflow` и "
            "`ModerationService`. История и пользователи пишутся во временные файлы."
        ),
        "",
        "## Сводка",
        "",
        "| № | Тип | Сценарий | Пользователь | Вход | Ответ LLM | Итог | Проверка |",
        "|---:|---|---|---|---|---|---|---|",
    ]

    for index, result in enumerate(results, start=1):
        case = result["case"]
        expected = result["expected"]
        expected_text = expected
        if result["expected_ban"]:
            expected_text += " + бан"
        check = "✅" if result["matched"] else f"❌ (ожидалось: {expected_text})"
        lines.append(
            "| {index} | {kind} | {title} | {user} | {text} | {llm} | {outcome} | {check} |".format(
                index=index,
                kind=_md_cell(case.get("kind", "")),
                title=_md_cell(case.get("title", "")),
                user=_md_cell(_user_label(case), 60),
                text=_md_cell(case.get("text", ""), 70) or "*(пусто)*",
                llm=_md_cell(
                    _describe_classification(result["classification"], settings),
                    80,
                ),
                outcome=_md_cell(
                    _format_outcome(
                        actual=result["actual"],
                        new_events=result["new_events"],
                        new_review_ids=result["new_review_ids"],
                        actual_ban=result["actual_ban"],
                        threshold=settings.config.warnings_to_ban,
                    ),
                    90,
                ),
                check=check,
            )
        )

    lines.extend(
        [
            "",
            f"Совпало с ожидаемым результатом: **{matched} из {total}**.",
            "",
        ]
    )
    if skipped:
        skipped_titles = ", ".join(f"`{case['id']}`" for case in skipped)
        lines.extend(
            [
                (
                    "В live-режиме пропущены сценарии, требующие искусственно "
                    f"зафиксированного ответа LLM: {skipped_titles}."
                ),
                "",
            ]
        )

    lines.extend(["## Детали запусков", ""])
    for index, result in enumerate(results, start=1):
        case = result["case"]
        classifier = result["classification"]
        lines.extend(
            [
                f"### {index}. {case.get('title', case.get('id'))}",
                "",
                f"- **Пользователь:** {_user_label(case)}",
                f"- **Вход:** {case.get('text', '')!r}",
                f"- **LLM:** {_describe_classification(classifier, settings)}",
            ]
        )
        reason = _describe_reason(classifier)
        if reason:
            lines.append(f"- **Пояснение LLM:** {reason}")
        lines.append(
            "- **Действие:** "
            + _format_outcome(
                actual=result["actual"],
                new_events=result["new_events"],
                new_review_ids=result["new_review_ids"],
                actual_ban=result["actual_ban"],
                threshold=settings.config.warnings_to_ban,
            )
        )
        if result["new_events"]:
            event_actions = ", ".join(
                f"{event.get('action')} #{event.get('id')}"
                for event in sorted(
                    result["new_events"], key=lambda item: int(item["id"])
                )
            )
            lines.append(f"- **Записи истории:** {event_actions}")
        if result["actual_ban"]:
            lines.append("- **Бан:** пользователь забанен в обсуждении.")
        if result["new_review_ids"]:
            lines.append(
                "- **Карточки:** "
                + ", ".join(f"#{review_id}" for review_id in result["new_review_ids"])
            )
        user_state = result["user_state"]
        if user_state:
            warnings = int(user_state.get("warnings", 0))
            banned = "да" if user_state.get("banned") else "нет"
            lines.append(
                f"- **Состояние пользователя:** предупреждений {warnings} "
                f"из {settings.config.warnings_to_ban}, бан: {banned}"
            )
        else:
            lines.append("- **Состояние пользователя:** запись в `users.json` не создавалась")
        lines.append("")

    history = await storage.get_history()
    action_counts = Counter(event.get("action") for event in history)
    users = _read_users(storage)
    review_data = json.loads(storage.reviews_path.read_text(encoding="utf-8"))
    reviews = review_data.get("items") or {}
    pending_reviews = sum(
        1 for review in reviews.values() if review.get("status") == "pending"
    )

    lines.extend(
        [
            "## Итоги",
            "",
            f"- Выполнено сценариев: **{total}**",
            f"- Совпало с ожиданием: **{matched}**",
            f"- Событий в истории: **{len(history)}**",
            f"- Действия: `{dict(sorted(action_counts.items()))}`",
            f"- Пользователей в `users.json`: **{len(users)}**",
            f"- Карточек, ожидающих решения: **{pending_reviews}**",
            "",
            "### Пользователи с предупреждениями",
            "",
        ]
    )
    warned_users = [
        user for user in users.values() if int(user.get("warnings", 0)) > 0
    ]
    if warned_users:
        lines.extend(
            [
                "| Пользователь | Предупреждений | Бан |",
                "|---|---:|---|",
            ]
        )
        for user in sorted(warned_users, key=lambda item: int(item["user_id"])):
            username = user.get("username")
            label = f"@{username}" if username else user.get("display_name") or "—"
            lines.append(
                f"| {label} (ID {user['user_id']}) | "
                f"{user.get('warnings', 0)} из {settings.config.warnings_to_ban} | "
                f"{'да' if user.get('banned') else 'нет'} |"
            )
    else:
        lines.append("Нет пользователей с предупреждениями.")
    lines.append("")

    problem_results = [
        result for result in results if result["case"].get("kind") == "проблемный"
    ]
    if problem_results:
        lines.extend(["## Проблемные сценарии", ""])
        for result in problem_results:
            case = result["case"]
            lines.append(
                f"- **{case.get('title')}** — {_format_outcome(actual=result['actual'], new_events=result['new_events'], new_review_ids=result['new_review_ids'], actual_ban=result['actual_ban'], threshold=settings.config.warnings_to_ban)}. "
                f"LLM: {_describe_classification(result['classification'], settings)}."
            )
        lines.append("")

    lines.extend(
        [
            "## Как воспроизвести",
            "",
            "```bash",
            "python scripts/run_demo.py --offline",
            "python scripts/run_demo.py --live  # нужен заполненный .env с LLM_API_KEY",
            "```",
            "",
            (
                "Офлайн-режим проверяет детерминированную логику и не требует ключей. "
                "Live-режим вызывает выбранную модель и подходит для записи видео-демо."
            ),
            "",
        ]
    )
    return "\n".join(lines)


async def async_main(args: argparse.Namespace) -> int:
    cases_path: Path = args.cases
    cases_data = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = cases_data.get("cases")
    if not isinstance(cases, list) or not cases:
        print(f"В {cases_path} не найден непустой список cases", file=sys.stderr)
        return 2

    if args.live:
        try:
            settings = load_settings()
        except ConfigError as exc:
            print(f"Не удалось загрузить настройки для live-режима: {exc}", file=sys.stderr)
            return 2
        classifier = LLMClassifier(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_model,
            behavior=settings.config,
            timeout=settings.llm_timeout,
            json_mode=settings.llm_json_mode,
        )
        try:
            report, total, matched = await _run_cases(
                settings,
                cases,
                live=True,
                live_classifier=classifier,
            )
        finally:
            await classifier.close()
    else:
        try:
            settings = _offline_settings()
        except ConfigError as exc:
            print(f"Не удалось загрузить офлайн-настройки: {exc}", file=sys.stderr)
            return 2
        report, total, matched = await _run_cases(
            settings,
            cases,
            live=False,
            live_classifier=None,
        )

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report + "\n", encoding="utf-8")
        print(f"Отчёт сохранён: {args.output}")
        print(f"Сценариев: {total}, совпало с ожиданием: {matched}")
    else:
        print(report)
    return 0


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser(
        description="Демонстрационный прогон workflow модерации комментариев."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--offline",
        action="store_true",
        help="использовать зафиксированные ответы LLM (режим по умолчанию)",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="вызывать настоящую LLM из .env вместо зафиксированных ответов",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=DEFAULT_CASES,
        help="путь к JSON с демонстрационными входами",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="сохранить Markdown-отчёт в файл",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(async_main(args)))


if __name__ == "__main__":
    main()
