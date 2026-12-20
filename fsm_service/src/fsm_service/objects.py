"""Готовые объекты и связи. Ссылки проверяются после загрузки всех объектов."""
from __future__ import annotations
from dataclasses import dataclass, field
from graphlib import TopologicalSorter, CycleError
from math import isfinite
from numbers import Real
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .validation import require, read_yaml
from .classes import ClassRegistry, ParameterDef, matches_type
from .errors import ConfigurationError

@dataclass
class ProcessObject:
    """Контекст предикатов объекта — класс, параметры, значения, состав и связи."""
    id: str
    class_id: str
    registry: ClassRegistry
    values: dict[str, Any] = field(default_factory=dict)
    store: "ObjectStore | None" = field(default=None, repr=False, compare=False)
    links: dict[str, list[str]] = field(default_factory=dict)  # имя связи -> id связанных объектов
    def parameter(self, name: str) -> ParameterDef | None:
        return self.registry.parameter(self.class_id, name)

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
        if not (p and p.is_composition):
            return None
        require(self.store is not None, f"объект {self.id!r} не связан с хранилищем объектов")
        return [self.store.get(i) for i in self.values.get(name) or []]

    def is_instance_of(self, class_id: str) -> bool:
        return class_id in self.registry and self.registry.is_subclass(self.class_id, class_id)

    def linked_ids(self, name: str) -> list[str]:
        """Идентификаторы объектов по связи name; пустой список, если связи нет."""
        return list(self.links.get(name, ()))

    def linked_processes(self, name: str) -> list[Any]:
        """Сохраняет порядок связи и None для незапущенных процессов."""
        lookup = self.store.process_lookup if self.store is not None else None
        return [lookup(i) if lookup is not None else None for i in self.links.get(name, ())]

class ObjectStore:
    """Все загруженные объекты в памяти: id → объект."""
    def __init__(self, registry: ClassRegistry) -> None:
        self.registry = registry
        self._objects: dict[str, ProcessObject] = {}
        self._derived: set[tuple[str, str]] = set()
        # Движок передаёт функцию поиска для предикатов связанных процессов.
        self.process_lookup: Callable[[str], Any] | None = None

    def add(self, object_id: str, class_id: str, values: Mapping[str, Any] | None = None,
            links: Mapping[str, Any] | None = None) -> ProcessObject:
        require(object_id, "у объекта нет id")
        require(object_id not in self._objects, f"объект {object_id!r} описан дважды")
        params = self.registry.parameters(class_id)
        given = dict(values or {})
        unknown = sorted(set(given) - params.keys())
        require(not unknown, f"объект {object_id!r}: у класса {class_id!r} нет параметров {unknown}")
        result: dict[str, Any] = {}
        for name, p in params.items():
            value = given.get(name, p.default if p.has_default else None)
            if p.is_composition:
                value = [] if value is None else value
                if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
                    raise ConfigurationError(f"объект {object_id!r}: состав {name!r} — список идентификаторов")
            elif not matches_type(value, p.type):
                raise ConfigurationError(f"объект {object_id!r}: {name!r} = {value!r} не соответствует типу {p.type}")
            result[name] = value
        obj = ProcessObject(object_id, class_id, self.registry, result, self,
                            _parse_links(object_id, links, params, result))
        self._objects[object_id] = obj
        return obj

    def check_references(self) -> None:
        """У состава проверяется и класс адресата, у связи — только его наличие."""
        owners, reverse = {}, {}
        for obj in self.objects:
            for link, targets in obj.links.items():
                for ref in targets:
                    require(ref in self, f"объект {obj.id!r}, связь {link!r}: нет объекта {ref!r}")
            for p in self.registry.parameters(obj.class_id).values():
                if not p.is_composition:
                    continue
                where = f"объект {obj.id!r}, состав {p.id!r}"
                for ref in obj.values[p.id]:
                    target = self.find(ref)
                    require(target is not None, f"{where}: нет объекта {ref!r}")
                    require(target.is_instance_of(p.type), f"{where}: {ref!r} класса {target.class_id!r}, а нужен {p.type!r}")
                    if not p.strict:
                        continue
                    require(ref not in owners, f"{where}: повторное включение {ref!r} в строгий состав")
                    owners[ref] = obj.id
                    if p.owner_link:
                        key = (ref, p.owner_link)
                        require(key in self._derived or p.owner_link not in target.links,
                                f"{where}: связь {p.owner_link!r} вычисляется автоматически")
                        reverse[key] = obj.id
        # Публикуем обратные связи только после проверки всего графа.
        try:
            TopologicalSorter({child: [parent] for child, parent in owners.items()}).prepare()
        except CycleError as exc:
            raise ConfigurationError(f"цикл строгой композиции: {exc.args[1]}") from None
        for child, link in self._derived - reverse.keys():
            self.get(child).links.pop(link, None)
        for (child, link), parent in reverse.items():
            self.get(child).links[link] = [parent]
        self._derived = set(reverse)

    def get(self, object_id: str) -> ProcessObject:
        require(object_id in self, f"неизвестный объект {object_id!r}")
        return self._objects[object_id]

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
    require(isinstance(links, Mapping), f"объект {object_id!r}: links должен быть словарём «имя связи → список id»")
    result: dict[str, list[str]] = {}
    for name, targets in links.items():
        require(isinstance(name, str) and name, f"объект {object_id!r}: имя связи должно быть непустой строкой")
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
        targets = [] if targets is None else targets
        if not isinstance(targets, list) or not all(isinstance(t, str) and t for t in targets):
            raise ConfigurationError(f"{where}: ожидается список идентификаторов объектов")
        result[name] = list(targets)
    return result

def load_objects(data: Mapping[str, Any] | Iterable[Mapping[str, Any]], registry: ClassRegistry) -> ObjectStore:
    items = list(data.get("objects") or []) if isinstance(data, Mapping) else list(data)
    store = ObjectStore(registry)
    for o in items:
        require('class' in o, f"у объекта не указан класс: {o}")
        store.add(o.get("id"), o["class"], o.get("values"), o.get("links"))
    store.check_references()
    return store

def load_objects_yaml(path: str | Path, registry: ClassRegistry) -> ObjectStore:
    return load_objects(read_yaml(path) or {}, registry)
