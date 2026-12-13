"""Исполнитель процессов: запуск процесса над готовым объектом и выполнение действий.

Три понятия (раздел «Объём работы» задания):
  * объект (ProcessObject) — параметры предметной области, загружен из конфигурации;
  * шаблон процесса (ProcessTemplate) — общие правила, привязан к точному классу;
  * экземпляр процесса (ProcessInstance) — связывает объект с шаблоном и хранит текущее
    состояние. Загруженный объект ещё не означает запущенный процесс.

Правила:
  * у класса не более одного шаблона; привязка class или classes перечисляет точные
    классы объектов. Шаблоны не наследуются вместе с параметрами;
  * start: пользователь и объект существуют, для класса объекта есть шаблон,
    у пользователя есть роль запуска (create_roles), процесс ещё не запущен;
  * action: пользователь и объект существуют, процесс запущен и не завершён;
    дальше — проверки экземпляра (роль состояния, переход, условие).
Отказ не меняет состояние. Рабочие данные — только в памяти.

События между процессами (задание 3-1-2). Успешный переход, у которого в шаблоне есть emit,
порождает по одному сообщению каждому объекту из связи; сообщения встают в ОДНУ общую очередь
в памяти. Доставляет их ProcessService после завершения исходного шага и до следующей
пользовательской команды, строго в порядке создания; события, порождённые получателем,
идут в конец очереди. Отказ или ошибка получателя не отменяет переход источника и не мешает
другим получателям; отклонённые и ошибочные шаги новых событий не порождают; повторной
доставки нет. Внешний ввод принимает только start и action — события создаёт сам сервис.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from .classes import ClassRegistry
from .errors import ConfigurationError
from .objects import ObjectStore
from .service import ACCEPTED, REJECTED, ProcessInstance, ProcessTemplate
from .users import Directory


@dataclass(frozen=True)
class CommandResult:
    """Результат команды start или action — то, что попадает в лог."""

    status: str  # accepted | rejected | error
    user: str | None
    object: str | None
    state_before: str | None
    state_after: str | None
    reason: str | None = None
    result: Any = None  # то, что вернул хэндлер действия
    changes: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def accepted(self) -> bool:
        return self.status == ACCEPTED


@dataclass(frozen=True)
class EventMessage:
    """Сообщение в очереди: имя события, объект-источник и объект-получатель."""

    event: str
    source: str  # id объекта, чей переход породил событие
    target: str  # id объекта-получателя
    caused_by: int | None = None  # id записи журнала (команды или события), породившей сообщение
    depth: int = 1  # число событий в причинной цепочке от команды


@dataclass(frozen=True)
class EventResult:
    """Итог одной попытки обработки события — то, что попадает в журнал."""

    status: str  # accepted | rejected | error
    event: str
    source: str
    target: str
    state_before: str | None
    state_after: str | None
    reason: str | None = None

    @property
    def accepted(self) -> bool:
        return self.status == ACCEPTED


class ProcessEngine:
    def __init__(self, classes: ClassRegistry, objects: ObjectStore, directory: Directory | None = None) -> None:
        self.classes = classes
        self.objects = objects
        self.directory = directory
        self._templates: dict[str, ProcessTemplate] = {}  # класс -> шаблон
        self._processes: dict[str, ProcessInstance] = {}  # id объекта -> экземпляр процесса
        self._events: deque[EventMessage] = deque()  # единая очередь событий между процессами
        # Предикаты по связанным процессам находят чужие процессы через хранилище объектов.
        self.objects.process_lookup = self.process

    # --- шаблоны ----------------------------------------------------------------------
    def add_template(self, template: ProcessTemplate) -> ProcessTemplate:
        if not template.class_ids:
            raise ConfigurationError(f"шаблон {template.id!r} не привязан к классу (class или classes)")
        for class_id in template.class_ids:
            self.classes.get(class_id)
            if class_id in self._templates:
                raise ConfigurationError(
                    f"у класса {class_id!r} уже есть шаблон {self._templates[class_id].id!r}"
                )
            parameters = self.classes.parameters(class_id)
            for transition in template.all_transitions:
                invalid = sorted(name for name in transition.updates
                                 if name not in parameters or parameters[name].is_composition)
                if invalid:
                    raise ConfigurationError(f"класс {class_id!r}, действие {transition.event!r}: "
                                             f"updates требует скалярные параметры, неверные имена {invalid}")
        if self.directory is not None:
            if template.directory is not None and template.directory is not self.directory:
                raise ConfigurationError(f"шаблон {template.id!r} загружен с другим справочником пользователей")
            self.directory.check_roles(template.create_roles, f"шаблон {template.id!r}, create_roles")
            for state in template.states:
                self.directory.check_roles(state.roles, f"шаблон {template.id!r}, состояние {state.name!r}")
            template.directory = self.directory
        self._templates.update(dict.fromkeys(template.class_ids, template))
        return template

    def template_for(self, class_id: str) -> ProcessTemplate | None:
        """Шаблон, непосредственно привязанный к классу (без поиска у предков)."""
        return self._templates.get(class_id)

    @property
    def templates(self) -> tuple[ProcessTemplate, ...]:
        return tuple(dict.fromkeys(self._templates.values()))

    # --- процессы ---------------------------------------------------------------------
    def process(self, object_id: str) -> ProcessInstance | None:
        return self._processes.get(object_id)

    @property
    def processes(self) -> tuple[ProcessInstance, ...]:
        return tuple(self._processes.values())

    def _unknown_user(self, user: str | None) -> bool:
        return self.directory is not None and self.directory.user(user) is None

    def start(self, user: str | None, object_id: str | None) -> CommandResult:
        def reject(reason: str, state: str | None = None) -> CommandResult:
            return CommandResult(REJECTED, user, object_id, state, state, reason)

        if self._unknown_user(user):
            return reject(f"неизвестный пользователь {user!r}")
        obj = self.objects.find(object_id) if object_id is not None else None
        if obj is None:
            return reject(f"неизвестный объект {object_id!r}")
        running = self._processes.get(object_id)
        if running is not None:
            return reject(f"процесс над объектом {object_id!r} уже запущен", running.state)
        template = self.template_for(obj.class_id)
        if template is None:
            return reject(f"для класса {obj.class_id!r} нет шаблона процесса")
        if self.directory is not None:
            u = self.directory.user(user)
            if not u.has_any_role(template.create_roles):
                need = ", ".join(sorted(template.create_roles)) or "—"
                return reject(f"для запуска требуется роль {need}")
        instance = ProcessInstance(template=template, context=obj, object_id=object_id)
        self._processes[object_id] = instance
        return CommandResult(ACCEPTED, user, object_id, None, instance.state, None)

    def act(self, user: str | None, object_id: str | None, action: str, *,
            updates: Mapping[str, Any] | None = None) -> CommandResult:
        def reject(reason: str, state: str | None = None) -> CommandResult:
            return CommandResult(REJECTED, user, object_id, state, state, reason)

        if self._unknown_user(user):
            return reject(f"неизвестный пользователь {user!r}")
        if object_id is None or object_id not in self.objects:
            return reject(f"неизвестный объект {object_id!r}")
        instance = self._processes.get(object_id)
        if instance is None:
            return reject(f"процесс над объектом {object_id!r} не запущен")
        r = instance.handle(action, sender=user, updates=updates)
        if r.accepted:
            self._enqueue(object_id, r.emitted)
        return CommandResult(r.status, user, object_id, r.source, r.target, r.reason, r.result, r.changes)

    # --- события между процессами -----------------------------------------------------
    def _enqueue(self, source_id: str, emitted: tuple[tuple[str, str], ...],
                 caused_by: int | None = None, depth: int = 1) -> None:
        for event, target in emitted:
            self._events.append(EventMessage(event, source_id, target, caused_by, depth))

    @property
    def pending_events(self) -> tuple[EventMessage, ...]:
        return tuple(self._events)

    def tag_new_events(self, cause: int) -> None:
        """Сообщениям без причины (их породила только что выполненная команда) указать id её записи в журнале."""
        self._events = deque(replace(m, caused_by=cause) if m.caused_by is None else m for m in self._events)

    def next_event(self) -> EventMessage | None:
        """Взять следующее сообщение в порядке создания; None, если очередь пуста."""
        return self._events.popleft() if self._events else None

    def deliver(self, message: EventMessage, cause: int) -> EventResult:
        """Доставить одно сообщение получателю. cause — id записи журнала об этой доставке:
        события, порождённые получателем, получают его как причину и встают в конец очереди."""

        def result(status: str, before: str | None, after: str | None, reason: str | None = None) -> EventResult:
            return EventResult(status, message.event, message.source, message.target, before, after, reason)

        if self.objects.find(message.target) is None:
            return result(REJECTED, None, None, f"неизвестный объект-получатель {message.target!r}")
        instance = self._processes.get(message.target)
        if instance is None:
            return result(REJECTED, None, None, f"процесс над объектом {message.target!r} не запущен")
        r = instance.receive(message.event, message.source)
        if r.accepted:
            self._enqueue(message.target, r.emitted, cause, message.depth + 1)
        return result(r.status, r.source, r.target, r.reason)
