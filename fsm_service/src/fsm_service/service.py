"""Табличный автомат. Шаблон общий, очередь и состояние принадлежат экземпляру.
Действия проверяют роли, события — отправителя. Оба пути выбирают ровно один
разрешённый переход и проверяют адресатов до изменения состояния.
"""
from __future__ import annotations
from collections import deque
from operator import attrgetter
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping

from .conditions import Always, EvaluationContext, Expression
from .errors import ConfigurationError
from .validation import require
from .objects import ProcessObject
from .users import Directory, User

Guard = Callable[["ProcessInstance", "Message"], bool]
Handler = Callable[["ProcessInstance", "Message"], Any]

ACCEPTED, REJECTED, ERROR = "accepted", "rejected", "error"

@dataclass(frozen=True)
class Message:
    """Сообщение в очереди экземпляра: действие, данные, отправитель."""
    event: str
    payload: dict[str, Any] = field(default_factory=dict)
    sender: str | None = None
    updates: Mapping[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class State:
    name: str
    final: bool = False
    roles: frozenset[str] = frozenset()  # кто выполняет действия в этом состоянии
    title: str = ""

@dataclass(frozen=True)
class Emit:
    """Отправка события успешным переходом: имя события и имя связи с получателями."""
    event: str
    to: str  # имя связи у объекта-источника

ACTION, EVENT = "action", "event"

@dataclass(frozen=True)
class Transition:
    source: str  # исходное СОСТОЯНИЕ
    event: str  # имя действия (trigger = action) или имя принимаемого события (trigger = event)
    target: str
    guard: Guard | None = None  # условие-функция (из кода)
    name: str | None = None  # для диагностики: какой переход сработал / конфликтует
    condition: Expression = field(default_factory=Always)  # условие из конфигурации
    emit: tuple[Emit, ...] = ()  # какие события порождает успешный переход
    trigger: str = ACTION  # action — команда пользователя; event — событие другого процесса
    sender_link: str | None = None  # у перехода по событию: связь получателя с допустимыми отправителями
    updates: frozenset[str] = frozenset()  # точный набор полей, передаваемый действием
    def allows(self, service: "ProcessInstance", message: Message) -> bool:
        return self.condition.eval(service.context) and (self.guard is None or bool(self.guard(service, message)))

    def label(self) -> str:
        return self.name or f"{self.source}->{self.target}"

@dataclass(frozen=True)
class ProcessResult:
    """Итог обработки одного сообщения."""
    message: Message
    status: str  # accepted | rejected | error
    source: str
    target: str  # при отказе и ошибке совпадает с source
    reason: str | None = None
    result: Any = None  # то, что вернул хэндлер
    emitted: tuple[tuple[str, str], ...] = ()  # порождённые события: (имя события, id получателя)
    changes: dict[str, dict[str, Any]] = field(default_factory=dict)
    @property
    def accepted(self) -> bool:
        return self.status == ACCEPTED

    @property
    def changed_state(self) -> bool:
        return self.accepted and self.source != self.target

class ProcessTemplate:
    """Шаблон процесса — описание автомата. Пополняется динамически."""
    def __init__(self, initial_state: str, *, final: bool = False, roles: Iterable[str] = (),
                 directory: Directory | None = None, create_roles: Iterable[str] = (),
                 id: str | None = None, title: str = "", class_id: str | None = None,
                 class_ids: Iterable[str] = (), actions: Mapping[str, str] | None = None,
                 initial_title: str = "", applies_to_subclasses: bool = False) -> None:
        require(type(applies_to_subclasses) is bool, "applies_to_subclasses должен быть логическим")
        self.applies_to_subclasses = applies_to_subclasses
        self.id, self.title = id, title
        self.class_id, self._class_ids = class_id, tuple(class_ids)
        require(class_id is None or not self._class_ids, "укажите class или classes")
        require(all(isinstance(c, str) and c for c in self.class_ids), "идентификатор класса — непустая строка")
        require(len(set(self.class_ids)) == len(self.class_ids), "классы шаблона не должны повторяться")
        self.actions = dict(actions or {})
        self.directory = directory
        self.create_roles = frozenset(create_roles)
        if directory is not None:
            directory.check_roles(self.create_roles, "create_roles")
        self._states: dict[str, State] = {}
        self._transitions: dict[tuple[str, str], list[Transition]] = {}  # (состояние, действие)
        self._event_transitions: dict[tuple[str, str], list[Transition]] = {}  # (состояние, событие)
        self._handlers: dict[str, Handler] = {}
        self.predicates: dict[str, Expression] = {}
        self.add_state(initial_state, final=final, roles=roles, title=initial_title)
        self.initial = initial_state

    @property
    def class_ids(self) -> tuple[str, ...]:
        """Явные привязки шаблона до поиска по предкам."""
        return (self.class_id,) if self.class_id is not None else self._class_ids

    def add_state(self, name: str, *, final: bool = False, roles: Iterable[str] = (), title: str = "") -> State:
        require(name, "имя состояния не может быть пустым")
        require(name not in self._states, f"состояние {name!r} уже существует")
        roles = frozenset(roles)
        require(not (final and roles), f"в конечном состоянии {name!r} действий нет, роли не нужны")
        if self.directory is not None:
            self.directory.check_roles(roles, f"состояние {name!r}")
        state = State(name, final, roles, title)
        self._states[name] = state
        return state

    def add_transition(self, source: str, event: str, target: str, guard: Guard | None = None, *,
                       name: str | None = None, condition: Expression | None = None,
                       emit: Iterable[Emit] = (), trigger: str = ACTION, sender_link: str | None = None,
                       updates: Iterable[str] = ()) -> Transition:
        for state in (source, target):
            require(state in self._states, f"неизвестное состояние {state!r}")
        require(not self._states[source].final, f"из конечного состояния {source!r} переходов быть не может")
        require(trigger in (ACTION, EVENT), f"неизвестный тип перехода {trigger!r}")
        updates = tuple(updates)
        if trigger == ACTION:
            require(event, "имя действия не может быть пустым")
            require(sender_link is None, "source допустим только у перехода по событию")
            require(not self.actions or event in self.actions, f"действие {event!r} не объявлено в actions шаблона")
        else:
            require(event, "имя события не может быть пустым")
            require(sender_link, f"переход по событию {event!r}: не указан source — связь с отправителями")
            require(not updates, "updates допустим только у перехода по действию")
        require(all(isinstance(k, str) and k for k in updates), "updates должен содержать непустые имена параметров")
        require(len(set(updates)) == len(updates), "имена параметров в updates не должны повторяться")
        transition = Transition(source, event, target, guard, name, condition or Always(), tuple(emit),
                                trigger, sender_link, frozenset(updates))
        table = self._transitions if trigger == ACTION else self._event_transitions
        table.setdefault((source, event), []).append(transition)
        return transition

    def register_handler(self, event: str, handler: Handler, *, replace: bool = False) -> None:
        """Зарегистрировать логику для события. Один хэндлер на событие."""
        require(callable(handler), f"хэндлер события {event!r} не вызываемый")
        require(replace or event not in self._handlers, f"для события {event!r} хэндлер уже зарегистрирован")
        self._handlers[event] = handler

    def on(self, event: str, *, replace: bool = False) -> Callable[[Handler], Handler]:
        """Декоратор-синоним register_handler: @template.on("submit")."""

        def decorator(handler: Handler) -> Handler:
            self.register_handler(event, handler, replace=replace)
            return handler

        return decorator

    @property
    def states(self) -> tuple[State, ...]:
        return tuple(self._states.values())

    def state(self, name: str) -> State:
        return self._states[name]

    def transitions(self, state: str, event: str) -> list[Transition]:
        """Переходы-кандидаты по паре (состояние, действие) — строка таблицы автомата."""
        return list(self._transitions.get((state, event), []))

    def event_transitions(self, state: str, event: str) -> list[Transition]:
        """Переходы-кандидаты по паре (состояние, принятое событие)."""
        return list(self._event_transitions.get((state, event), []))

    def transitions_from(self, state: str) -> tuple[Transition, ...]:
        return tuple(t for (src, _), ts in self._transitions.items() if src == state for t in ts)

    @property
    def all_transitions(self) -> tuple[Transition, ...]:
        """Все переходы: по действиям пользователей и по событиям."""
        return tuple(t for table in (self._transitions, self._event_transitions)
                     for ts in table.values() for t in ts)

class ProcessInstance:
    """Автомат с очередью. При ручной сборке создаёт собственный шаблон."""
    def __init__(self, initial_state: str | None = None, *, template: ProcessTemplate | None = None,
                 final: bool = False, roles: Iterable[str] = (), context: EvaluationContext | None = None,
                 directory: Directory | None = None, object_id: str | None = None) -> None:
        require((template is None) != (initial_state is None), "нужно задать либо initial_state, либо template")
        if template is None:
            template = ProcessTemplate(initial_state, final=final, roles=roles, directory=directory)
        self.template, self.object_id, self.context = template, object_id, context
        self._queue: deque[Message] = deque()
        self._current = template.initial
        self._last_action: str | None = None  # последнее успешное пользовательское действие

    directory = property(attrgetter("template.directory"))
    state = property(attrgetter("_current"))
    last_action = property(attrgetter("_last_action"), doc="Последнее успешное действие пользователя.")

    def add_state(self, name: str, **kwargs: Any) -> State:
        return self.template.add_state(name, **kwargs)

    def add_transition(self, *args: Any, **kwargs: Any) -> Transition:
        return self.template.add_transition(*args, **kwargs)

    def register_handler(self, event: str, handler: Handler, *, replace: bool = False) -> None:
        self.template.register_handler(event, handler, replace=replace)

    def on(self, event: str, *, replace: bool = False) -> Callable[[Handler], Handler]:
        return self.template.on(event, replace=replace)

    def send(self, event: str, payload: dict[str, Any] | None = None, *, sender: str | None = None,
             updates: Mapping[str, Any] | None = None) -> Message:
        """Поставить сообщение в очередь (без обработки)."""
        message = Message(event, dict(payload or {}), sender, dict(updates or {}))
        self._queue.append(message)
        return message

    @property
    def pending(self) -> int:
        return len(self._queue)

    def process_next(self) -> ProcessResult | None:
        """Обработать первое сообщение очереди; None, если очередь пуста."""
        return self._dispatch(self._queue.popleft()) if self._queue else None

    def process_all(self) -> list[ProcessResult]:
        """Включая новые сообщения, поставленные обработчиками."""
        return list(iter(self.process_next, None))

    def handle(self, event: str, payload: dict[str, Any] | None = None, *, sender: str | None = None,
               updates: Mapping[str, Any] | None = None) -> ProcessResult:
        """Отправить и сразу обработать одно сообщение (очередь должна быть пуста)."""
        if self._queue:
            raise RuntimeError("в очереди есть необработанные сообщения; используйте process_all()")
        self.send(event, payload, sender=sender, updates=updates)
        return self._dispatch(self._queue.popleft())

    @property
    def is_final(self) -> bool:
        return self.template.state(self._current).final

    def available_events(self, user: str | None = None) -> tuple[str, ...]:
        """Действия по роли. Условия проверяются при выполнении."""
        if self.is_final or self._access_denied(user) is not None:
            return ()
        events = {t.event for t in self.template.transitions_from(self._current)} | set(self.template._handlers)
        return tuple(sorted(events))

    def receive(self, event: str, sender_id: str) -> ProcessResult:
        return self._dispatch(Message(event, sender=sender_id), incoming=True)

    def _dispatch(self, message: Message, incoming: bool = False) -> ProcessResult:
        source, event = self.state, message.event

        def fail(reason, status=REJECTED):
            return ProcessResult(message, status, source, source, reason)

        if self.is_final:
            return fail(f"процесс завершён: состояние {source!r} конечное")
        if incoming:
            options = self.template.event_transitions(source, event)
            if not options:
                return fail(f"в состоянии {source!r} нет перехода по событию {event!r}")
            valid = [t for t in options if message.sender in self._link_ids(t.sender_link)]
            if not valid:
                links = ", ".join(sorted({repr(t.sender_link) for t in options}))
                return fail(f"отправитель {message.sender!r} не входит в связь {links} получателя")
            return self._apply(message, valid, fail, incoming=True)

        denied = self._access_denied(message.sender)
        if denied is not None:
            return fail(denied)

        candidates = self.template.transitions(source, message.event)
        handler = self.template._handlers.get(message.event)
        if not candidates and handler is None:
            return fail(f"действие {message.event!r} не предусмотрено в состоянии {source!r}")

        updates = message.updates
        if updates or any(t.updates for t in candidates):
            compatible = [t for t in candidates if t.updates == updates.keys()]
            if not compatible:
                expected = sorted({tuple(sorted(t.updates)) for t in candidates}) or [()]
                return fail(f"неверный набор updates: допустимые наборы параметров {expected}", ERROR)
            candidates = compatible
        if not updates:
            return self._apply(message, candidates, fail, handler)
        if not isinstance(self.context, ProcessObject):
            return fail("updates требует объекта с параметрами", ERROR)
        try:
            self.context.validate_updates(updates)
        except ConfigurationError as exc:
            return fail(str(exc), ERROR)
        # При выборе перехода видны замеры. В исходный словарь они попадут только при успехе.
        obj = self.context
        previous = obj.values
        changes = {key: {"before": previous.get(key), "after": value}
                   for key, value in updates.items() if previous.get(key) != value}
        obj.values = previous | updates
        try:
            result = self._apply(message, candidates, fail, handler)
        finally:
            obj.values = previous
        if result.accepted:
            previous.update(updates)
            return replace(result, changes=changes)
        return result

    def _apply(self, message: Message, candidates: list[Transition], fail: Callable,
               handler: Handler | None = None, incoming: bool = False) -> ProcessResult:
        source = self.state
        transition: Transition | None = None
        if candidates:
            try:
                allowed = [t for t in candidates if t.allows(self, message)]
            except Exception as exc:  # ошибка вычисления условия
                return fail(f"ошибка вычисления условия: {exc}", ERROR)
            if not allowed:
                return fail(self._explain_failed(message.event, candidates, "событию" if incoming else "действию"))
            if len(allowed) > 1:
                names = ", ".join(t.label() for t in allowed)
                return fail(f"неоднозначный переход: выполнены условия нескольких переходов ({names})", ERROR)
            transition = allowed[0]
            for emit in transition.emit:
                if not self._link_ids(emit.to):
                    return fail(f"событие {emit.event!r} некому отправить: связь {emit.to!r} отсутствует или пуста")
        result = None
        if handler is not None:
            try:
                result = handler(self, message)
            except Exception as exc:
                return fail(f"ошибка в хэндлере события {message.event!r}: {exc}", ERROR)

        target = transition.target if transition else source
        outputs = transition.emit if transition else ()
        emitted = tuple((e.event, target_id) for e in outputs for target_id in self._link_ids(e.to))
        self._current = target
        if not incoming:
            self._last_action = message.event
        return ProcessResult(message, ACCEPTED, source, target, None, result, emitted)

    def _link_ids(self, name: str | None) -> list[str]:
        """Идентификаторы объектов по связи объекта этого процесса (пусто, если связи нет)."""
        linked = getattr(self.context, "linked_ids", None)
        return linked(name) if linked is not None and name else []

    def _access_denied(self, user_id: str | None) -> str | None:
        """Причина отказа по правам или None (доступ есть или проверка выключена)."""
        if self.directory is None:
            return None
        user: User | None = self.directory.user(user_id)
        if user is None:
            return f"неизвестный пользователь {user_id!r}"
        state = self.template.state(self._current)
        if not user.has_any_role(state.roles):
            need = ", ".join(sorted(state.roles)) or "—"
            return f"требуется роль {need} (у пользователя {user.id!r} её нет)"
        return None

    def _explain_failed(self, event: str, candidates: list[Transition], what: str = "действию") -> str:
        """Причина отказа по условию: какие предикаты оказались ложными."""
        reason = f"условие перехода по {what} {event!r} не выполнено"
        if self.context is None:
            return reason
        false = sorted({leaf for t in candidates for leaf in t.condition.false_leaves(self.context)})
        return f"{reason}: ложны {', '.join(false)}" if false else reason

def build_service(initial: str, states: Iterable[str | tuple[str, bool]] = (),
                  transitions: Iterable[tuple] = ()) -> ProcessInstance:
    """Состояния — имена или (имя, final), переходы — (source, event, target[, guard])."""
    service = ProcessInstance(initial)
    for item in states:
        name, final = (item, False) if isinstance(item, str) else item
        if name != initial:
            service.add_state(name, final=final)
    for t in transitions:
        service.add_transition(*t)
    return service
