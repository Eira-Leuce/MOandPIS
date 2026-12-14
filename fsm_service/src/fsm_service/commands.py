"""Команды и журнал (разделы 2.3, 2.4, 5.5, 5.6 задания).

Команда — запрос с параметрами (паттерн Command): Start запускает процесс над
объектом, Action выполняет действие. Названия действий — данные Action, а не
отдельные классы. ProcessService разбирает сообщение, исполняет команду через
ProcessEngine и в одной точке пишет результат каждой команды в журнал —
успех, отказ и ошибку, включая некорректную команду.

Журнал — интерфейс AuditLog; JsonLinesLog пишет JSONL (одна запись — одна
строка JSON), MemoryLog хранит записи в памяти для тестов. Журнал передаётся
сервису через конструктор (внедрение зависимости).

Запись журнала команды:
    {"id": 1, "kind": "command", "time": ..., "command": {...}, "user": ..., "object": ...,
     "state_before": ..., "state_after": ..., "result": "accepted|rejected|error",
     "reason": ...}

Действие может передать новые измерения в updates и данные для журнала в metadata.
Запись содержит metadata, когда они переданы, и changes с фактически изменёнными
значениями, когда действие применило замеры.

Запись журнала об обработке события (задание 3-1-2) — отдельная от команды, по одной на
каждую попытку доставки, включая отказ и ошибку:
    {"id": 2, "kind": "event", "caused_by": 1, "time": ..., "event": "customer_changed",
     "source": "company-1", "target": "order-1", "state_before": ..., "state_after": ...,
     "result": "accepted|rejected|error", "reason": ...}
id — сквозной номер записи; caused_by — id записи команды или события, породившей это
событие, поэтому по журналу видна вся цепочка. Успех источника и отказ получателя — две
разные записи.
"""

from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, TextIO

from .engine import CommandResult, EventResult, ProcessEngine
from .service import ERROR


class CommandError(Exception):
    """Сообщение нельзя превратить в команду: неверный формат, нет обязательных полей."""


class Command(ABC):
    @abstractmethod
    def execute(self, engine: ProcessEngine) -> CommandResult: ...


@dataclass(frozen=True)
class Start(Command):
    user: str
    object_id: str

    def execute(self, engine: ProcessEngine) -> CommandResult:
        return engine.start(self.user, self.object_id)


@dataclass(frozen=True)
class Action(Command):
    user: str
    object_id: str
    action: str
    updates: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None

    def execute(self, engine: ProcessEngine) -> CommandResult:
        if self.updates is not None:
            return engine.act(self.user, self.object_id, self.action, updates=self.updates)
        return engine.act(self.user, self.object_id, self.action)


_FIELDS = {"start": ("user", "object"), "action": ("user", "object", "action")}


def _json_scalar(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, (str, int))


def _json_value(value: Any) -> bool:
    if isinstance(value, dict):
        return all(isinstance(key, str) and key and _json_value(item) for key, item in value.items())
    if isinstance(value, list):
        return all(_json_value(item) for item in value)
    return _json_scalar(value)


def _action_payload(message: dict[str, Any], field: str) -> dict[str, Any] | None:
    if field not in message:
        return None
    value = message[field]
    valid_value = _json_scalar if field == "updates" else _json_value
    try:
        valid = isinstance(value, dict) and all(
            isinstance(key, str) and key and valid_value(item)
            for key, item in value.items()
        )
    except RecursionError:
        valid = False
    if not valid:
        expected = "скалярными значениями JSON" if field == "updates" else "значениями JSON"
        raise CommandError(f"{field}: ожидается объект с непустыми строковыми ключами и {expected}")
    return value


def parse_command(message: Any) -> Command:
    """Сообщение (dict или JSON-строка) → команда. Ошибка формата — CommandError."""
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except (ValueError, RecursionError) as exc:
            raise CommandError(f"сообщение — не JSON: {exc}") from None
    if not isinstance(message, dict):
        raise CommandError("сообщение должно быть JSON-объектом")
    kind = message.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise CommandError(f"неизвестный тип команды {kind!r} (есть: start, action)")
    missing = [f for f in _FIELDS[kind] if not isinstance(message.get(f), str) or not message.get(f)]
    if missing:
        raise CommandError(f"в команде {kind} нет полей {missing}")
    allowed = {"type", *_FIELDS[kind]}
    if kind == "action":
        allowed.update(("updates", "metadata"))
    extra = sorted(set(message) - allowed, key=str)
    if extra:
        raise CommandError(f"в команде {kind} лишние поля {extra}")
    if kind == "start":
        return Start(message["user"], message["object"])
    return Action(message["user"], message["object"], message["action"],
                  _action_payload(message, "updates"), _action_payload(message, "metadata"))


# --- журнал -------------------------------------------------------------------------------


class AuditLog(Protocol):
    def write(self, entry: dict[str, Any]) -> None: ...


class MemoryLog:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def write(self, entry: dict[str, Any]) -> None:
        self.entries.append(entry)


class JsonLinesLog:
    """JSONL: одна запись — одна строка. Поток открывает и закрывает вызывающий код."""

    def __init__(self, stream: TextIO) -> None:
        self.stream = stream
        self.last_id = 0

    @classmethod
    def open(cls, path: str | Path, *, append: bool = True) -> "JsonLinesLog":
        stream = open(path, "a+" if append else "w", encoding="utf-8")
        log = cls(stream)
        if not append:
            return log
        try:
            stream.seek(0)
            last_line = ""
            for line in stream:
                last_line = line
                if not line.strip():
                    continue
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    raise ValueError("запись журнала должна быть JSON-объектом")
                if "id" in entry:
                    entry_id = entry["id"]
                    if type(entry_id) is not int or entry_id < 1:
                        raise ValueError("id записи журнала должен быть положительным целым")
                    log.last_id = max(log.last_id, entry_id)
            if last_line and not last_line.endswith("\n"):
                stream.write("\n")
        except (OSError, ValueError):
            stream.close()
            raise
        return log

    def write(self, entry: dict[str, Any]) -> None:
        self.stream.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        self.stream.flush()

    def close(self) -> None:
        self.stream.close()


class TeeLog:
    """Писать в несколько журналов сразу (например, файл и память)."""

    def __init__(self, *logs: AuditLog) -> None:
        self.logs = logs

    def write(self, entry: dict[str, Any]) -> None:
        for log in self.logs:
            log.write(entry)


# --- сервис -------------------------------------------------------------------------------


MAX_EVENT_DEPTH = 1000  # предел длины причинной цепочки, независимо от числа получателей


class ProcessService:
    """Принимает сообщения, исполняет команды и журналирует каждую.

    После каждой команды, порождённой ею очереди событий доставляются до конца, до следующей
    команды. Записи журнала об этих доставках — в last_events."""

    def __init__(self, engine: ProcessEngine, audit: AuditLog, *, last_id: int = 0) -> None:
        self.engine = engine
        self.audit = audit
        self.last_events: list[dict[str, Any]] = []  # записи об обработке событий после последней команды
        self._last_id = last_id

    def _new_id(self) -> int:
        self._last_id += 1
        return self._last_id

    def send(self, message: Any) -> dict[str, Any]:
        """Обработать сообщение и вернуть запись журнала команды (она же — ответ вызывающему)."""
        command_id = self._new_id()
        logged_command = _as_logged(message)
        command = None
        try:
            command = parse_command(message)
        except CommandError as exc:
            result = CommandResult(ERROR, *_who(message), None, None, str(exc))
        else:
            try:
                result = command.execute(self.engine)
            except Exception as exc:  # непредвиденная ошибка — тоже в журнал
                result = CommandResult(ERROR, *_who(message), None, None, f"внутренняя ошибка: {exc}")
        entry = {
            "id": command_id,
            "kind": "command",
            "time": datetime.now().isoformat(timespec="seconds"),
            "command": logged_command,
            "user": result.user,
            "object": result.object,
            "state_before": result.state_before,
            "state_after": result.state_after,
            "result": result.status,
            "reason": result.reason,
        }
        if isinstance(command, Action) and command.metadata is not None:
            entry["metadata"] = logged_command["metadata"]
        if result.changes:
            entry["changes"] = result.changes
        self.audit.write(entry)
        self.engine.tag_new_events(command_id)
        self.last_events = self._deliver_events()
        return entry

    def _deliver_events(self) -> list[dict[str, Any]]:
        """Доставить очередь событий в порядке создания; каждая попытка — своя запись журнала."""
        entries: list[dict[str, Any]] = []
        while (event := self.engine.next_event()) is not None:
            event_id = self._new_id()
            if event.depth > MAX_EVENT_DEPTH:
                receiver = self.engine.process(event.target)
                state = receiver.state if receiver is not None else None
                result = EventResult(ERROR, event.event, event.source, event.target, state, state,
                                     f"превышен предел глубины цепочки событий ({MAX_EVENT_DEPTH})")
            else:
                try:
                    result = self.engine.deliver(event, event_id)
                except Exception as exc:
                    result = EventResult(ERROR, event.event, event.source, event.target, None, None,
                                         f"внутренняя ошибка: {exc}")
            entries.append(self._write_event(event_id, event.caused_by, result))
        return entries

    def _write_event(self, event_id: int, caused_by: int | None, result: EventResult) -> dict[str, Any]:
        entry = {
            "id": event_id,
            "kind": "event",
            "caused_by": caused_by,
            "time": datetime.now().isoformat(timespec="seconds"),
            "event": result.event or None,
            "source": result.source or None,
            "target": result.target or None,
            "state_before": result.state_before,
            "state_after": result.state_after,
            "result": result.status,
            "reason": result.reason,
        }
        self.audit.write(entry)
        return entry


def _as_logged(message: Any) -> Any:
    """Снимок входа. Некорректный для JSON ввод сохраняется текстом."""
    try:
        decoded = json.loads(message) if isinstance(message, str) else message
        return json.loads(json.dumps(decoded, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        return message if isinstance(message, str) else repr(message)


def _who(message: Any) -> tuple[str | None, str | None]:
    """Пользователь и объект из сообщения — если их удаётся определить."""
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except (ValueError, RecursionError):
            return None, None
    if not isinstance(message, dict):
        return None, None
    user, obj = message.get("user"), message.get("object")
    return (user if isinstance(user, str) else None), (obj if isinstance(obj, str) else None)
