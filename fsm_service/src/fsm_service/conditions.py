"""Интерпретатор ДНФ: [[a, b], [not c]] → Or(And(a, b), And(Not(c))).
Агрегаторы выбираются по имени. Для пустого состава all истинно, для пустой
связи любой предикат процесса ложен. Отрицание применяется после агрегации."""
from __future__ import annotations
import operator as op
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Protocol

from .classes import ParameterDef, _is_number
from .errors import ConfigurationError
from .validation import require

class EvaluationContext(Protocol):
    def parameter(self, name: str) -> ParameterDef | None: ...
    def get_value(self, name: str) -> Any: ...
    def members(self, name: str) -> list["EvaluationContext"] | None: ...
    def is_instance_of(self, class_id: str) -> bool: ...
    def linked_processes(self, name: str) -> list[Any]: ...

class ConditionError(Exception):
    """Условие нельзя вычислить: например, числовой оператор над строкой."""

Aggregator = Callable[[Iterable[bool]], bool]
AGGREGATORS: dict[str, Aggregator] = {"all": all, "any": any}

def register_aggregator(name: str, function: Aggregator) -> None:
    """Добавить агрегатор: «последовательность булевых значений → булево значение»."""
    require(callable(function), f"агрегатор {name!r} не вызываемый")
    AGGREGATORS[name] = function

def get_aggregator(name: str) -> Aggregator:
    try:
        return AGGREGATORS[name]
    except KeyError:
        known = ", ".join(sorted(AGGREGATORS))
        raise ConfigurationError(f"неподдерживаемый агрегатор {name!r} (есть: {known})") from None


class Expression(ABC):
    @abstractmethod
    def eval(self, ctx: EvaluationContext) -> bool: ...

    def false_leaves(self, ctx: EvaluationContext) -> list[str]:
        """Ложные листья (предикаты, в том числе с not) — для объяснения отказа."""
        return [] if self.eval(ctx) else [str(self)]

class Always(Expression):
    """Условие перехода без condition: разрешён всегда."""
    def eval(self, ctx: EvaluationContext) -> bool:
        return True

    def __str__(self) -> str:
        return "true"

@dataclass(frozen=True)
class Not(Expression):
    inner: Expression
    def eval(self, ctx: EvaluationContext) -> bool:
        return not self.inner.eval(ctx)

    def __str__(self) -> str:
        return f"not {self.inner}"

@dataclass(frozen=True)
class _Group(Expression):
    items: tuple[Expression, ...]
    def false_leaves(self, ctx: EvaluationContext) -> list[str]:
        return [leaf for item in self.items for leaf in item.false_leaves(ctx)]

@dataclass(frozen=True)
class And(_Group):
    def eval(self, ctx: EvaluationContext) -> bool:
        return all(item.eval(ctx) for item in self.items)

    def __str__(self) -> str:
        return "(" + " and ".join(map(str, self.items)) + ")"

@dataclass(frozen=True)
class Or(_Group):
    def eval(self, ctx: EvaluationContext) -> bool:
        return any(item.eval(ctx) for item in self.items)

    def satisfied(self, ctx: EvaluationContext) -> list[int]:
        """Номера истинных дизъюнктов (для тестов и демонстрации)."""
        return [i for i, item in enumerate(self.items) if item.eval(ctx)]

    def false_leaves(self, ctx: EvaluationContext) -> list[str]:
        return [] if self.eval(ctx) else sorted(set(super().false_leaves(ctx)))

    def __str__(self) -> str:
        return " or ".join(map(str, self.items))


_COMPARE = {"=": op.eq, "!=": op.ne, "<": op.lt, "<=": op.le, ">": op.gt, ">=": op.ge}
ORDER_OPERATORS = frozenset({"<", "<=", ">", ">="})
PARAMETER_OPERATORS = frozenset({"filled", "in_range", *_COMPARE})

@dataclass(frozen=True)
class _NamedPredicate(Expression):
    id: str
    def __str__(self) -> str:
        return self.id

@dataclass(frozen=True)
class ParamPredicate(_NamedPredicate):
    path: str  # «параметр» или «состав.параметр»
    operator: str
    value: Any = None
    aggregate: str | None = None
    def __post_init__(self) -> None:
        where = f"предикат {self.id!r}"
        require(self.operator in PARAMETER_OPERATORS, f"{where}: неизвестный оператор {self.operator!r}")
        if self.operator in _COMPARE:
            require(self.value is not None, f"{where}: для оператора {self.operator!r} нужно value")
        else:
            require(self.value is None, f"{where}: оператор {self.operator!r} не использует value")
        if self.operator in ORDER_OPERATORS:
            require(_is_number(self.value), f"{where}: оператор {self.operator!r} требует числового value")
        parts = self.path.split(".")
        require(len(parts) <= 2 and all(parts), f"{where}: неверный путь {self.path!r}")
        if len(parts) == 2:
            require(self.aggregate is not None, f"{where}: для пути {self.path!r} обязателен aggregate")
            get_aggregator(self.aggregate)
        else:
            require(self.aggregate is None, f"{where}: aggregate задаётся только для пути «состав.параметр»")

    def eval(self, ctx: EvaluationContext) -> bool:
        if "." not in self.path:
            return self._check(ctx, self.path)
        composition, name = self.path.split(".")
        members = ctx.members(composition)
        if members is None:  # у класса объекта нет такого состава
            return False
        return get_aggregator(self.aggregate)(self._check(m, name) for m in members)

    def _check(self, ctx: EvaluationContext, name: str) -> bool:
        param = ctx.parameter(name)
        if param is None:  # параметра нет у класса объекта
            return False
        value = ctx.get_value(name)
        if self.operator == "filled":
            return bool(value) if param.is_composition else value is not None
        if param.is_composition:
            value = len(value or [])
        if value is None:
            return False
        if (self.operator in ORDER_OPERATORS or self.operator == "in_range") and not _is_number(value):
            raise ConditionError(f"предикат {self.id!r}: {name} = {value!r} не число")
        if self.operator == "in_range":
            low, high = param.bounds()
            return (low is None or value >= low) and (high is None or value <= high)
        return _COMPARE[self.operator](value, self.value)

@dataclass(frozen=True)
class ClassPredicate(_NamedPredicate):
    class_id: str
    def eval(self, ctx: EvaluationContext) -> bool:
        return ctx.is_instance_of(self.class_id)

PROCESS_FIELDS = frozenset({"state", "last_action"})
PROCESS_OPERATORS = frozenset({"=", "!="})

@dataclass(frozen=True)
class ProcessPredicate(_NamedPredicate):
    """Проверка состояния или последнего действия процессов объектов по связи."""
    link: str  # имя связи у текущего объекта (в конфигурации — ключ process)
    field_name: str  # state | last_action (в конфигурации — ключ field)
    operator: str  # = | !=
    value: str
    aggregate: str
    def __post_init__(self) -> None:
        where = f"предикат {self.id!r}"
        require(isinstance(self.link, str) and self.link, f"{where}: process — непустое имя связи")
        require(self.field_name in PROCESS_FIELDS, f"{where}: field должно быть state или last_action")
        require(self.operator in PROCESS_OPERATORS, f"{where}: для процессов допустимы только «=» и «!=»")
        require(isinstance(self.value, str) and self.value, f"{where}: value — идентификатор состояния или действия")
        require(self.aggregate is not None, f"{where}: aggregate обязателен, даже для одного связанного объекта")
        get_aggregator(self.aggregate)  # неизвестное имя — понятная ошибка при загрузке

    def eval(self, ctx: EvaluationContext) -> bool:
        processes = ctx.linked_processes(self.link)
        return bool(processes) and get_aggregator(self.aggregate)(self._check(p) for p in processes)

    def _check(self, process: Any) -> bool:
        # Без действия даже сравнение last_action != value ложно.
        actual = getattr(process, self.field_name, None)
        return actual is not None and _COMPARE[self.operator](actual, self.value)

Predicate = ParamPredicate | ClassPredicate | ProcessPredicate


def parse_predicate(data: Mapping[str, Any]) -> Predicate:
    pid = data.get("id")
    if not pid:
        raise ConfigurationError(f"у предиката нет id: {dict(data)}")
    kinds = [k for k in ("parameter", "class", "process") if k in data]
    require(len(kinds) == 1, f"предикат {pid!r}: нужно ровно одно из parameter / class / process")
    if kinds[0] == "class":
        return ClassPredicate(pid, data["class"])
    if kinds[0] == "process":
        for key in ("field", "operator", "value"):
            require(key in data, f"предикат {pid!r}: у предиката по процессу нет {key}")
        return ProcessPredicate(pid, data["process"], str(data["field"]), str(data["operator"]),
                                data["value"], data.get("aggregate"))
    require('operator' in data, f"предикат {pid!r}: нет operator")
    return ParamPredicate(pid, data["parameter"], str(data["operator"]), data.get("value"), data.get("aggregate"))

def parse_predicates(items: Iterable[Mapping[str, Any]]) -> dict[str, Predicate]:
    result: dict[str, Predicate] = {}
    for item in items or ():
        predicate = parse_predicate(item)
        require(predicate.id not in result, f"предикат {predicate.id!r} описан дважды")
        result[predicate.id] = predicate
    return result

def _literal(text: str, predicates: Mapping[str, Predicate]) -> Expression:
    tokens = str(text).split()
    negated = bool(tokens) and tokens[0] == "not"
    if len(tokens) != (2 if negated else 1):
        raise ConfigurationError(f"не могу разобрать литерал {text!r}: ожидается 'id' или 'not id'")
    pid = tokens[-1]
    require(pid in predicates, f"в условии использован неизвестный предикат {pid!r}")
    return Not(predicates[pid]) if negated else predicates[pid]

def compile_condition(data: Any, predicates: Mapping[str, Predicate]) -> Expression:
    """Список дизъюнктов (ИЛИ), дизъюнкт — список литералов (И) → дерево выражений."""
    if data is None:
        return Always()
    if not isinstance(data, list) or not data:
        raise ConfigurationError(f"условие должно быть непустым списком дизъюнктов, получено {data!r}")
    disjuncts = []
    for conj in data:
        items = [conj] if isinstance(conj, str) else conj
        if not isinstance(items, list) or not items:
            raise ConfigurationError(f"дизъюнкт должен быть непустым списком литералов: {conj!r}")
        disjuncts.append(And(tuple(_literal(x, predicates) for x in items)))
    return Or(tuple(disjuncts))
