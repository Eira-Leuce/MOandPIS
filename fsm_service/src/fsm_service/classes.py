"""Классы и наследование. Подкласс может менять ограничения параметра, сохраняя тип."""
from __future__ import annotations
from dataclasses import dataclass, fields
from numbers import Real
from pathlib import Path
from typing import Any, Iterable, Mapping

from .validation import require, read_yaml, identified
from .errors import ConfigurationError

_TYPES = {"integer": int, "decimal": Real, "string": str}
SCALAR_TYPES = frozenset(_TYPES)

class _Missing:
    """Маркер «значение по умолчанию не задано» (в отличие от default: null)."""
    def __repr__(self) -> str:
        return "MISSING"

MISSING: Any = _Missing()

def matches_type(value: Any, type_name: str) -> bool:
    """None (незаданное значение) допустим для любого скалярного типа."""
    if value is None:
        return True
    if isinstance(value, bool):  # bool в Python — подкласс int, но числом не считаем
        return False
    if type_name not in _TYPES:
        raise ValueError(f"неизвестный тип параметра {type_name!r}")
    return isinstance(value, _TYPES[type_name])

def _is_number(x: Any) -> bool:
    return isinstance(x, Real) and not isinstance(x, bool)

@dataclass(frozen=True)
class ParameterDef:
    id: str
    title: str
    type: str  # integer | decimal | string | <id класса> для состава
    min: Real | None = None
    max: Real | None = None
    default: Any = MISSING
    quantity_min: int | None = None
    quantity_max: int | None = None
    strict: bool = False
    owner_link: str | None = None

    @property
    def is_composition(self) -> bool:
        return self.type not in SCALAR_TYPES

    @property
    def has_default(self) -> bool:
        return self.default is not MISSING

    def bounds(self) -> tuple[Real | None, Real | None]:
        """Диапазон для in_range: min–max у числа, quantity_min–quantity_max у состава."""
        return (self.quantity_min, self.quantity_max) if self.is_composition else (self.min, self.max)

    def __post_init__(self) -> None:
        where = f"параметр {self.id!r}"
        require(type(self.strict) is bool, f"{where}: strict должен быть логическим")
        require(not self.strict or self.is_composition, f"{where}: strict допустим только для состава")
        if self.owner_link is not None:
            require(self.strict and isinstance(self.owner_link, str) and self.owner_link.strip(),
                    f"{where}: owner_link требует строгого состава и непустого имени")
        low, high = self.bounds()
        if self.is_composition:
            require(self.min is None and self.max is None, f"{where}: у состава границы — quantity_min/quantity_max")
            require(not self.has_default, f"{where}: у состава нет значения по умолчанию")
            for name, value in (("quantity_min", low), ("quantity_max", high)):
                if value is not None:
                    require(matches_type(value, "integer") and value >= 0, f"{where}: {name} должен быть неотрицательным целым")
        else:
            require(self.quantity_min is None and self.quantity_max is None, f"{where}: quantity_min/max только у состава")
            for name, value in (("min", low), ("max", high)):
                if value is not None:
                    require(self.type != "string", f"{where}: {name} допустим только у числового параметра")
                    require(_is_number(value), f"{where}: {name} должен быть числом")
            if self.has_default:
                require(matches_type(self.default, self.type), f"{where}: default не соответствует типу {self.type}")
        require(low is None or high is None or low <= high, f"{where}: нижняя граница больше верхней")

@dataclass(frozen=True)
class ObjectClass:
    id: str
    title: str = ""
    parent: str | None = None
    own_parameters: tuple[ParameterDef, ...] = ()

class ClassRegistry:
    """Описания классов объектов; объединяет параметры с учётом родителей."""
    def __init__(self) -> None:
        self._classes: dict[str, ObjectClass] = {}
        self._parameters: dict[str, dict[str, ParameterDef]] = {}

    def add_class(self, class_id: str, title: str = "", parent: str | None = None,
                  parameters: Iterable[ParameterDef] = ()) -> ObjectClass:
        require(class_id, "идентификатор класса не может быть пустым")
        require(class_id not in SCALAR_TYPES, f"имя класса {class_id!r} совпадает с именем скалярного типа")
        require(class_id not in self._classes, f"класс {class_id!r} уже существует")
        if parent is not None and parent not in self._classes:
            raise ConfigurationError(f"класс {class_id!r}: неизвестный родитель {parent!r}")
        parameters = tuple(parameters)
        own = {}
        inherited = self._parameters[parent] if parent else {}
        for p in parameters:
            require('.' not in p.id, f"класс {class_id!r}: точка в имени параметра {p.id!r} зарезервирована для путей")
            require(p.id not in own, f"класс {class_id!r}: параметр {p.id!r} описан дважды")
            own[p.id] = p
            base = inherited.get(p.id)
            if base is not None and base.type != p.type:
                raise ConfigurationError(f"класс {class_id!r}: параметр {p.id!r} меняет тип {base.type} → {p.type}")
        cls = ObjectClass(class_id, title, parent, parameters)
        self._classes[class_id] = cls
        self._parameters[class_id] = inherited | own
        return cls

    def check_composition_types(self) -> None:
        """Тип каждого состава — существующий класс. Вызывается после загрузки всех классов."""
        for cls in self._classes.values():
            for p in cls.own_parameters:
                if p.is_composition and p.type not in self._classes:
                    raise ConfigurationError(f"класс {cls.id!r}, {p.id!r}: тип {p.type!r} — не скалярный тип и не класс")

    def get(self, class_id: str) -> ObjectClass:
        require(class_id in self, f"неизвестный класс {class_id!r}")
        return self._classes[class_id]

    def __contains__(self, class_id: object) -> bool:
        return class_id in self._classes

    @property
    def classes(self) -> tuple[ObjectClass, ...]:
        return tuple(self._classes.values())

    def lineage(self, class_id: str) -> list[str]:
        """Класс и его предки, от самого класса к корню."""
        result = []
        while class_id is not None:
            result.append(class_id)
            class_id = self.get(class_id).parent
        return result

    def is_subclass(self, class_id: str, ancestor: str) -> bool:
        """class_id совпадает с ancestor или является его потомком."""
        return ancestor in self.lineage(class_id)

    def parameter(self, class_id: str, name: str) -> ParameterDef | None:
        return self._parameters[self.get(class_id).id].get(name)

    def parameters(self, class_id: str) -> dict[str, ParameterDef]:
        """Параметры класса с учётом наследования: подкласс заменяет одноимённые."""
        return self._parameters[self.get(class_id).id].copy()

def parse_parameter(data: Mapping[str, Any]) -> ParameterDef:
    if "id" not in data or "type" not in data:
        raise ConfigurationError(f"у параметра должны быть id и type: {dict(data)}")
    values = {"title": data["id"], **data}
    return ParameterDef(**{f.name: values[f.name] for f in fields(ParameterDef) if f.name in values})

def load_classes(data: Mapping[str, Any] | Iterable[Mapping[str, Any]]) -> ClassRegistry:
    """Принимает {"classes": [...]} или сам список. Порядок в списке не важен:
    родители добавляются раньше потомков автоматически."""
    items = list(data.get("classes") or []) if isinstance(data, Mapping) else list(data)
    pending = {c["id"]: c for c in identified(items, "класса")}
    require(len(pending) == len(items), "в списке классов есть повторяющиеся id")
    registry = ClassRegistry()
    while pending:
        ready = [c for c in pending.values() if c.get("parent") is None or c["parent"] in registry]
        if not ready:
            raise ConfigurationError(f"неизвестный родитель или цикл наследования: {sorted(pending)}")
        for c in ready:
            params = [parse_parameter(p) for p in c.get("parameters") or []]
            registry.add_class(c["id"], c.get("title", ""), c.get("parent"), params)
            del pending[c["id"]]
    registry.check_composition_types()
    return registry

def load_classes_yaml(path: str | Path) -> ClassRegistry:
    return load_classes(read_yaml(path))
