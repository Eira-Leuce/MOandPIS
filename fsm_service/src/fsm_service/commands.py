"""Команды Start и Action исполняются через ProcessEngine.
Сервис записывает каждую попытку, включая ошибки разбора и доставки.
Сквозные id и caused_by связывают команду со всей цепочкой событий.
"""
from __future__ import annotations
import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from itertools import count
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
    check = _json_scalar if field == "updates" else _json_value
    try:
        valid = isinstance(value, dict) and all(isinstance(k, str) and k and check(v) for k, v in value.items())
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
    optional = {"updates", "metadata"} if kind == "action" else set()
    extra = sorted(message.keys() - {"type", *_FIELDS[kind]} - optional, key=str)
    if extra:
        raise CommandError(f"в команде {kind} лишние поля {extra}")
    if kind == "start":
        return Start(message["user"], message["object"])
    return Action(message["user"], message["object"], message["action"],
                  _action_payload(message, "updates"), _action_payload(message, "metadata"))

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

MAX_EVENT_DEPTH = 1000  # предел длины причинной цепочки, независимо от числа получателей

class ProcessService:
    """Перед следующей командой доставляет всю очередь. Итоги доставок доступны в last_events."""
    def __init__(self, engine: ProcessEngine, audit: AuditLog, *, last_id: int = 0) -> None:
        self.engine, self.audit = engine, audit
        self.last_events: list[dict[str, Any]] = []
        self._ids = count(last_id + 1)

    def send(self, message: Any) -> dict[str, Any]:
        """Обработать сообщение и вернуть запись журнала команды (она же — ответ вызывающему)."""
        command_id = next(self._ids)
        logged_command, user, obj = _snapshot(message)
        command = None
        try:
            command = parse_command(message)
            result = command.execute(self.engine)
        except Exception as exc:
            reason = str(exc) if command is None and isinstance(exc, CommandError) else f"внутренняя ошибка: {exc}"
            result = CommandResult(ERROR, user, obj, None, None, reason)
        entry = self._entry(command_id, "command", result, command=logged_command,
                            user=result.user, object=result.object)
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
            event_id = next(self._ids)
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
            entry = self._entry(event_id, "event", result, caused_by=event.caused_by,
                                event=result.event or None, source=result.source or None, target=result.target or None)
            self.audit.write(entry)
            entries.append(entry)
        return entries

    @staticmethod
    def _entry(number, kind, outcome, **fields):
        return dict(id=number, kind=kind, time=datetime.now().isoformat(timespec="seconds"), **fields,
                    state_before=outcome.state_before, state_after=outcome.state_after,
                    result=outcome.status, reason=outcome.reason)

def _snapshot(message):
    """Фиксируем вход до выполнения. Даже при ошибке сохраняем доступные идентификаторы."""
    try:
        decoded = json.loads(message) if isinstance(message, str) else message
    except (ValueError, RecursionError):
        return message, None, None
    data = decoded if isinstance(decoded, dict) else {}
    user, obj = data.get("user"), data.get("object")
    try:
        logged = json.loads(json.dumps(decoded, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        logged = message if isinstance(message, str) else repr(message)
    return logged, user if isinstance(user, str) else None, obj if isinstance(obj, str) else None
