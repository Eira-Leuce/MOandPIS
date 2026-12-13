"""Загрузка конфигурации: шаблоны процессов и сборка системы целиком.

Формат шаблона — раздел 1.4 задания:

    process: document_approval
    title: Утверждение документа
    class: drawing                 # точный класс объектов; шаблоны не наследуются
    create_roles: [developer]      # кто может запускать процесс
    actions: [{id: submit, title: Передать на проверку}, ...]
    predicates:
      - {id: has_designation, parameter: designation, operator: filled}
      - {id: gearboxes_complete, parameter: gearboxes.gears, aggregate: all, operator: in_range}
    states:
      - {id: preparation, title: Подготовка, initial: true, roles: [developer]}
      - {id: approved, final: true}
    transitions:
      - from: preparation
        action: submit
        to: normcontrol
        condition:
          - [has_designation, sheets_in_range]   # группа «И»; между группами — «ИЛИ»
    handlers:                      # необязательно: действие -> имя хэндлера (код)
      submit: notify

Взаимодействие процессов (задание 3-1-2):

    predicates:
      - id: customer_verified      # проверка процессов объектов по связи customer
        process: customer          #   имя связи у текущего объекта (блок links в objects.yaml)
        field: state               #   state | last_action
        operator: '='              #   '=' | '!='
        value: verified
        aggregate: all             #   обязателен, даже для одного связанного объекта
    transitions:
      - from: verified             # источник: успешный переход порождает событие
        action: revise
        to: checking
        emit:
          - {event: customer_changed, to: orders}     # to — имя связи у объекта-источника
      - from: ready                # получатель: переход по событию, без команды пользователя
        on_event: customer_changed
        source: customer           #   связь получателя с допустимыми отправителями
        to: preparing
        condition: [...]           #   необязательно; вычисляется над объектом получателя

Каталог конфигурации (load_system_dir) содержит classes.yaml, objects.yaml,
users.yaml и файлы шаблонов (любой YAML с ключом process).

Вместо class можно задать classes — список точных классов с общим шаблоном.
Переход по действию может объявлять updates — список изменяемых скалярных
параметров объекта. Команда передаёт значения всех перечисленных параметров.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

from .classes import load_classes_yaml
from .conditions import compile_condition, parse_predicates
from .engine import ProcessEngine
from .errors import ConfigurationError
from .objects import load_objects_yaml
from .service import EVENT, Emit, Handler, ProcessTemplate
from .users import Directory, load_directory_yaml


def _initial_state(config: Mapping[str, Any], states: list[Mapping[str, Any]]) -> str:
    flagged = [s["id"] for s in states if s.get("initial")]
    top = config.get("initial")
    if len(flagged) > 1:
        raise ConfigurationError(f"начальных состояний несколько: {flagged}")
    if top is not None and flagged and flagged[0] != top:
        raise ConfigurationError(f"начальное состояние задано по-разному: {top!r} и {flagged[0]!r}")
    initial = top if top is not None else (flagged[0] if flagged else None)
    if initial is None:
        raise ConfigurationError("не задано начальное состояние (initial: true у состояния)")
    if initial not in {s["id"] for s in states}:
        raise ConfigurationError(f"начальное состояние {initial!r} не описано в states")
    return initial


def _parse_emit(data: Any, transition: Mapping[str, Any]) -> tuple[Emit, ...]:
    """emit: [{event: имя, to: имя связи}, ...] — какие события порождает успешный переход."""
    if data is None:
        return ()
    if not isinstance(data, list):
        raise ConfigurationError(f"emit должен быть списком {{event, to}}: {transition}")
    result = []
    for item in data:
        if not isinstance(item, Mapping) or not item.get("event") or not item.get("to"):
            raise ConfigurationError(f"у элемента emit должны быть event и to (имя связи): {item!r}")
        result.append(Emit(str(item["event"]), str(item["to"])))
    return tuple(result)


def load_template(
    config: Mapping[str, Any],
    handlers: Mapping[str, Handler] | None = None,
    directory: Directory | None = None,
) -> ProcessTemplate:
    handlers = handlers or {}
    if "states" not in config:
        raise ConfigurationError("в шаблоне нет обязательного ключа 'states'")
    states = list(config["states"])
    for s in states:
        if "id" not in s:
            raise ConfigurationError(f"у состояния нет id: {s}")
    initial = _initial_state(config, states)
    by_id = {s["id"]: s for s in states}

    def flags(state: Mapping[str, Any]) -> dict[str, Any]:
        return {"final": bool(state.get("final", False)), "roles": state.get("roles") or ()}

    actions = {}
    for a in config.get("actions") or []:
        if "id" not in a:
            raise ConfigurationError(f"у действия нет id: {a}")
        actions[a["id"]] = a.get("title", "")

    class_ids = config.get("classes", [])
    if "classes" in config:
        if "class" in config:
            raise ConfigurationError("укажите class или classes")
        if not isinstance(class_ids, list) or not class_ids:
            raise ConfigurationError("classes должен быть непустым списком идентификаторов")
    template = ProcessTemplate(
        initial,
        directory=directory,
        create_roles=config.get("create_roles") or (),
        id=config.get("process"),
        title=config.get("title", ""),
        class_id=config.get("class"),
        class_ids=class_ids,
        actions=actions,
        initial_title=by_id[initial].get("title", ""),
        **flags(by_id[initial]),
    )
    for s in states:
        if s["id"] != initial:
            template.add_state(s["id"], title=s.get("title", ""), **flags(s))

    predicates = parse_predicates(config.get("predicates") or [])
    template.predicates = dict(predicates)
    for t in config.get("transitions") or []:
        action, on_event = t.get("action", t.get("event")), t.get("on_event")
        if (action is None) == (on_event is None) or "from" not in t or "to" not in t:
            raise ConfigurationError(f"у перехода должны быть from, action и to (у перехода по событию вместо action — on_event, но не оба сразу): {t}")
        if on_event is None and "source" in t:
            raise ConfigurationError(f"переход по действию {action!r}: source допустим только у перехода по событию")
        condition = compile_condition(t.get("condition"), predicates)
        emit = _parse_emit(t.get("emit"), t)
        updates = t.get("updates", [])
        if not isinstance(updates, list):
            raise ConfigurationError(f"updates должен быть списком имён параметров: {t}")
        if "updates" in t and on_event is not None:
            raise ConfigurationError("updates допустим только у перехода по действию")
        if on_event is not None:
            template.add_transition(t["from"], on_event, t["to"], name=t.get("name"), condition=condition,
                                    emit=emit, trigger=EVENT, sender_link=t.get("source"))
        else:
            template.add_transition(t["from"], action, t["to"], name=t.get("name"), condition=condition,
                                    emit=emit, updates=updates)

    for event, handler_name in (config.get("handlers") or {}).items():
        if handler_name not in handlers:
            raise ConfigurationError(f"хэндлер {handler_name!r} для действия {event!r} не передан")
        template.register_handler(event, handlers[handler_name])
    return template


def load_template_yaml(
    path: str | Path,
    handlers: Mapping[str, Handler] | None = None,
    directory: Directory | None = None,
) -> ProcessTemplate:
    with open(path, encoding="utf-8") as f:
        return load_template(yaml.safe_load(f), handlers, directory)


def load_system(
    classes: str | Path,
    objects: str | Path,
    users: str | Path | None,
    templates: Iterable[str | Path],
    handlers: Mapping[str, Handler] | None = None,
) -> ProcessEngine:
    """Собрать систему из файлов: классы, готовые объекты, пользователи, шаблоны."""
    registry = load_classes_yaml(classes)
    store = load_objects_yaml(objects, registry)
    directory = load_directory_yaml(users) if users else None
    engine = ProcessEngine(registry, store, directory)
    for path in templates:
        engine.add_template(load_template_yaml(path, handlers, directory))
    return engine


def load_system_dir(path: str | Path, handlers: Mapping[str, Handler] | None = None) -> ProcessEngine:
    """Каталог: classes.yaml, objects.yaml, users.yaml + шаблоны (YAML с ключом process)."""
    root = Path(path)
    for name in ("classes.yaml", "objects.yaml"):
        if not (root / name).exists():
            raise ConfigurationError(f"в каталоге {root} нет {name}")
    templates = []
    for p in sorted(root.glob("*.yaml")):
        if p.name in ("classes.yaml", "objects.yaml", "users.yaml"):
            continue
        with open(p, encoding="utf-8") as f:
            if isinstance(data := yaml.safe_load(f), dict) and "process" in data:
                templates.append(p)
    if not templates:
        raise ConfigurationError(f"в каталоге {root} нет шаблонов процессов")
    users = root / "users.yaml"
    return load_system(root / "classes.yaml", root / "objects.yaml", users if users.exists() else None,
                       templates, handlers)
