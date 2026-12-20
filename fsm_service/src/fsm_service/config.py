"""Сборка шаблонов из YAML. Переход задаёт action или on_event со связью source."""
from __future__ import annotations
from pathlib import Path
from typing import Any, Iterable, Mapping

from .validation import require, read_yaml, identified
from .classes import load_classes_yaml
from .conditions import compile_condition, parse_predicates
from .engine import ProcessEngine
from .errors import ConfigurationError
from .objects import load_objects_yaml
from .service import ACTION, EVENT, Emit, Handler, ProcessTemplate
from .users import Directory, load_directory_yaml

def _initial_state(config: Mapping[str, Any], states: list[Mapping[str, Any]]) -> str:
    flagged = [s["id"] for s in states if s.get("initial")]
    top = config.get("initial")
    require(len(flagged) <= 1, f"начальных состояний несколько: {flagged}")
    require(top is None or not flagged or top in flagged, "начальное состояние задано по-разному")
    initial = top if top is not None else (flagged[0] if flagged else None)
    require(initial is not None, "не задано начальное состояние (initial: true у состояния)")
    require(initial in {s['id'] for s in states}, f"начальное состояние {initial!r} не описано в states")
    return initial

def _parse_emit(data: Any) -> tuple[Emit, ...]:
    """emit: [{event: имя, to: имя связи}, ...] — какие события порождает успешный переход."""
    data = [] if data is None else data
    require(isinstance(data, list), "emit должен быть списком {event, to}")
    result = []
    for item in data:
        if not isinstance(item, Mapping) or not item.get("event") or not item.get("to"):
            raise ConfigurationError(f"у элемента emit должны быть event и to (имя связи): {item!r}")
        result.append(Emit(str(item["event"]), str(item["to"])))
    return tuple(result)

def load_template(config: Mapping[str, Any], handlers: Mapping[str, Handler] | None = None,
                  directory: Directory | None = None) -> ProcessTemplate:
    handlers = handlers or {}
    require('states' in config, "в шаблоне нет обязательного ключа 'states'")
    states = list(identified(config["states"], "состояния"))
    initial = _initial_state(config, states)
    first = next(s for s in reversed(states) if s["id"] == initial)

    actions = {a["id"]: a.get("title", "") for a in identified(config.get("actions"), "действия")}
    class_ids = config.get("classes", [])
    if "classes" in config:
        require('class' not in config, "укажите class или classes")
        require(isinstance(class_ids, list) and class_ids, "classes должен быть непустым списком идентификаторов")
    template = ProcessTemplate(initial, directory=directory, create_roles=config.get("create_roles") or (),
                               id=config.get("process"), title=config.get("title", ""), class_id=config.get("class"),
                               class_ids=class_ids, actions=actions, initial_title=first.get("title", ""),
                               applies_to_subclasses=config.get("applies_to_subclasses", False),
                               final=bool(first.get("final")), roles=first.get("roles") or ())
    for s in states:
        if s["id"] != initial:
            template.add_state(s["id"], title=s.get("title", ""), final=bool(s.get("final")), roles=s.get("roles") or ())

    template.predicates = parse_predicates(config.get("predicates") or [])
    for t in config.get("transitions") or []:
        action, on_event = t.get("action", t.get("event")), t.get("on_event")
        if (action is None) == (on_event is None) or "from" not in t or "to" not in t:
            raise ConfigurationError(f"у перехода должны быть from, action и to (у перехода по событию вместо action — on_event, но не оба сразу): {t}")
        incoming = on_event is not None
        require(incoming or "source" not in t, "source допустим только у перехода по событию")
        require(not incoming or "updates" not in t, "updates допустим только у перехода по действию")
        updates = t.get("updates", [])
        require(isinstance(updates, list), "updates должен быть списком имён параметров")
        condition = compile_condition(t.get("condition"), template.predicates)
        emit = _parse_emit(t.get("emit"))
        template.add_transition(t["from"], on_event if incoming else action, t["to"], name=t.get("name"),
                                condition=condition, emit=emit, trigger=EVENT if incoming else ACTION,
                                sender_link=t.get("source"), updates=updates)
    for event, handler_name in (config.get("handlers") or {}).items():
        require(handler_name in handlers, f"хэндлер {handler_name!r} для действия {event!r} не передан")
        template.register_handler(event, handlers[handler_name])
    return template

def load_template_yaml(path: str | Path, handlers: Mapping[str, Handler] | None = None,
                  directory: Directory | None = None) -> ProcessTemplate:
    return load_template(read_yaml(path), handlers, directory)

def load_system(classes: str | Path, objects: str | Path, users: str | Path | None,
                templates: Iterable[str | Path | Mapping[str, Any]],
                handlers: Mapping[str, Handler] | None = None) -> ProcessEngine:
    """Собрать систему из файлов. Шаблоны можно передать уже прочитанными."""
    registry = load_classes_yaml(classes)
    store = load_objects_yaml(objects, registry)
    directory = load_directory_yaml(users) if users else None
    engine = ProcessEngine(registry, store, directory)
    for template in templates:
        data = template if isinstance(template, Mapping) else read_yaml(template)
        engine.add_template(load_template(data, handlers, directory))
    return engine

def load_system_dir(path: str | Path, handlers: Mapping[str, Handler] | None = None) -> ProcessEngine:
    """Каталог: classes.yaml, objects.yaml, users.yaml + шаблоны (YAML с ключом process)."""
    root = Path(path)
    for name in ("classes.yaml", "objects.yaml"):
        require((root / name).exists(), f"в каталоге {root} нет {name}")
    reserved = {"classes.yaml", "objects.yaml", "users.yaml"}
    documents = (read_yaml(p) for p in sorted(root.glob("*.yaml")) if p.name not in reserved)
    templates = [data for data in documents if isinstance(data, dict) and "process" in data]
    require(templates, f"в каталоге {root} нет шаблонов процессов")
    users = root / "users.yaml"
    return load_system(root / "classes.yaml", root / "objects.yaml", users if users.exists() else None,
                       templates, handlers)
