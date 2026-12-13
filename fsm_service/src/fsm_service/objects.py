"""Готовые объекты предметной области (objects.yaml).

Объекты описаны заранее и загружаются в память при каждом запуске программы;
создавать и редактировать их во время работы не требуется.

Правила загрузки значений:
  * поле указано — берётся как есть, в том числе явный null (значение не задано);
  * скалярное поле пропущено — подставляется default параметра, если он есть,
    иначе значение не задано (None);
  * состав пропущен — пустой список.
Границы min/max и quantity_min/quantity_max при загрузке не проверяются:
их проверяют предикаты переходов (in_range).

Связи объектов (задание 3-1-2). Именованная связь — запись у конкретного объекта:
«имя связи → список идентификаторов связанных объектов» (блок links рядом с values).
Связи направленные: ссылка от заказа к заказчику обратной не создаёт. Связи не являются
параметрами классов, а их имена используют шаблоны процессов (предикаты по процессам
связанных объектов, отправка и приём событий).
Связь можно собрать из нескольких параметров состава: {from_composition: [имя, ...]}.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from numbers import Real
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import yaml

from .classes import ClassRegistry, ParameterDef, matches_type
from .errors import ConfigurationError


@dataclass
class ProcessObject:
    """Объект: класс и фактические значения параметров.

    Реализует контекст вычисления предикатов (conditions.EvaluationContext):
    значения, описание параметра (для диапазона), объекты состава, класс.
    """

    id: str
    class_id: str
    registry: ClassRegistry
    values: dict[str, Any] = field(default_factory=dict)
    store: "ObjectStore | None" = field(default=None, repr=False, compare=False)
    links: dict[str, list[str]] = field(default_factory=dict)  # имя связи -> id связанных объектов

    def parameter(self, name: str) -> ParameterDef | None:
        return self.registry.parameters(self.class_id).get(name)

    def get_value(self, name: str) -> Any:
        return self.values.get(name)

    def validate_updates(self, updates: Mapping[str, Any]) -> None:
        """Проверить тип замеров. Рабочие допуски проверяют условия переходов."""
        for name, value in updates.items():
            parameter = self.parameter(name)
            if parameter is None or parameter.is_composition:
                raise ConfigurationError(f"объект {self.id!r}: {name!r} не является скалярным параметром")
            if not matches_type(value, parameter.type):
                raise ConfigurationError(f"значение {name!r} должно соответствовать типу {parameter.type}")
            if isinstance(value, float) and not isfinite(value):
                raise ConfigurationError(f"значение {name!r} должно быть конечным числом")

    def get_range(self, name: str) -> tuple[Real | None, Real | None]:
        p = self.parameter(name)
        return p.bounds() if p else (None, None)

    def members(self, name: str) -> list["ProcessObject"] | None:
        """Объекты состава name или None, если такого состава у класса нет."""
        p = self.parameter(name)
        if p is None or not p.is_composition:
            return None
        if self.store is None:
            raise ConfigurationError(f"объект {self.id!r} не связан с хранилищем объектов")
        return [self.store.get(i) for i in self.values.get(name) or []]

    def is_instance_of(self, class_id: str) -> bool:
        return class_id in self.registry and self.registry.is_subclass(self.class_id, class_id)

    def linked_ids(self, name: str) -> list[str]:
        """Идентификаторы объектов по связи name; пустой список, если связи нет."""
        return list(self.links.get(name, ()))

    def linked_processes(self, name: str) -> list[Any]:
        """Экземпляры процессов связанных объектов (по порядку связи).

        Элемент — None, если над связанным объектом процесс не запущен. Связь отсутствует
        или пуста — пустой список."""
        lookup = self.store.process_lookup if self.store is not None else None
        return [lookup(i) if lookup is not None else None for i in self.links.get(name, ())]


class ObjectStore:
    """Все загруженные объекты в памяти: id → объект."""

    def __init__(self, registry: ClassRegistry) -> None:
        self.registry = registry
        self._objects: dict[str, ProcessObject] = {}
        # Как найти запущенный процесс по id объекта; задаёт ProcessEngine. Хранилище о процессах
        # ничего не знает: оно только отвечает на вопрос предикатов «что у связанных процессов».
        self.process_lookup: Callable[[str], Any] | None = None

    def add(
        self,
        object_id: str,
        class_id: str,
        values: Mapping[str, Any] | None = None,
        links: Mapping[str, Any] | None = None,
    ) -> ProcessObject:
        if not object_id:
            raise ConfigurationError("у объекта нет id")
        if object_id in self._objects:
            raise ConfigurationError(f"объект {object_id!r} описан дважды")
        params = self.registry.parameters(self.registry.get(class_id).id)
        given = dict(values or {})
        unknown = sorted(set(given) - params.keys())
        if unknown:
            raise ConfigurationError(f"объект {object_id!r}: у класса {class_id!r} нет параметров {unknown}")
        result: dict[str, Any] = {}
        for name, p in params.items():
            if name in given:
                value = given[name]  # явный null остаётся незаданным
            elif p.is_composition:
                value = []
            else:
                value = p.default if p.has_default else None
            if p.is_composition:
                value = [] if value is None else value
                if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
                    raise ConfigurationError(f"объект {object_id!r}: состав {name!r} — список идентификаторов")
            elif not matches_type(value, p.type):
                raise ConfigurationError(
                    f"объект {object_id!r}: значение {value!r} не соответствует типу {p.type} параметра {name!r}"
                )
            result[name] = value
        obj = ProcessObject(object_id, class_id, self.registry, result, self,
                            _parse_links(object_id, links, params, result))
        self._objects[object_id] = obj
        return obj

    def check_references(self) -> None:
        """Ссылки составов указывают на существующие объекты подходящего класса;
        связи — на существующие объекты (класс связанных объектов не ограничен)."""
        for obj in self._objects.values():
            for link, targets in obj.links.items():
                for ref in targets:
                    if ref not in self._objects:
                        raise ConfigurationError(f"объект {obj.id!r}, связь {link!r}: нет объекта {ref!r}")
            for name, p in self.registry.parameters(obj.class_id).items():
                if not p.is_composition:
                    continue
                for ref in obj.values[name]:
                    target = self._objects.get(ref)
                    if target is None:
                        raise ConfigurationError(f"объект {obj.id!r}, состав {name!r}: нет объекта {ref!r}")
                    if not self.registry.is_subclass(target.class_id, p.type):
                        raise ConfigurationError(
                            f"объект {obj.id!r}, состав {name!r}: {ref!r} класса {target.class_id!r}, "
                            f"а нужен {p.type!r}"
                        )

    def get(self, object_id: str) -> ProcessObject:
        try:
            return self._objects[object_id]
        except KeyError:
            raise ConfigurationError(f"неизвестный объект {object_id!r}") from None

    def find(self, object_id: str) -> ProcessObject | None:
        return self._objects.get(object_id)

    def __contains__(self, object_id: object) -> bool:
        return object_id in self._objects

    @property
    def objects(self) -> tuple[ProcessObject, ...]:
        return tuple(self._objects.values())


def _parse_links(object_id: str, links: Mapping[str, Any] | None, parameters: Mapping[str, ParameterDef],
                 values: Mapping[str, Any]) -> dict[str, list[str]]:
    """Разрешить явные адресаты и ссылки на параметры состава объекта."""
    if links is None:
        return {}
    if not isinstance(links, Mapping):
        raise ConfigurationError(f"объект {object_id!r}: links должен быть словарём «имя связи → список id»")
    result: dict[str, list[str]] = {}
    for name, targets in links.items():
        if not isinstance(name, str) or not name:
            raise ConfigurationError(f"объект {object_id!r}: имя связи должно быть непустой строкой")
        where = f"объект {object_id!r}, связь {name!r}"
        if isinstance(targets, Mapping):
            parts = targets.get("from_composition")
            if (set(targets) != {"from_composition"} or not isinstance(parts, list) or not parts
                    or not all(isinstance(part, str) and part for part in parts)):
                raise ConfigurationError(f"{where}: ожидается from_composition со списком имён состава")
            for part in parts:
                if part not in parameters or not parameters[part].is_composition:
                    raise ConfigurationError(f"{where}: {part!r} не является параметром состава")
            result[name] = list(dict.fromkeys(target for part in parts for target in values[part]))
            continue
        if targets is None:
            targets = []
        if not isinstance(targets, list) or not all(isinstance(t, str) and t for t in targets):
            raise ConfigurationError(f"{where}: ожидается список идентификаторов объектов")
        result[name] = list(targets)
    return result


def load_objects(data: Mapping[str, Any] | Iterable[Mapping[str, Any]], registry: ClassRegistry) -> ObjectStore:
    items = list(data.get("objects") or []) if isinstance(data, Mapping) else list(data)
    store = ObjectStore(registry)
    for o in items:
        if "class" not in o:
            raise ConfigurationError(f"у объекта не указан класс: {o}")
        store.add(o.get("id"), o["class"], o.get("values"), o.get("links"))
    store.check_references()
    return store


def load_objects_yaml(path: str | Path, registry: ClassRegistry) -> ObjectStore:
    with open(path, encoding="utf-8") as f:
        return load_objects(yaml.safe_load(f) or {}, registry)
