"""Задание 3-1-2: связи объектов, условия по связанным процессам, события между процессами.

Обязательные проверки раздела 4 задания (на примере раздела 3 — examples/interaction_spec):
  1. отказ зависимого перехода по состоянию и последнему действию связанного процесса,
     затем успех после изменения связанного процесса и повторной команды;
  2. порождение события успешным переходом и изменение процесса получателя;
  3. отсутствие событий при отказе исходного действия;
  4. отказ доставки (получатель не запущен): источник не откатывается, причина в логе;
  5. по логу прослеживается команда и порождённое ею событие.
Остальное — правила на границах (пустая связь, неоднозначный переход, порядок очереди, зацикливание),
проверки конфигурации и сценарий варианта 3 (examples/variant3_interaction).
"""

import json

import pytest

from fsm_service import (
    ConfigurationError,
    MemoryLog,
    Not,
    ProcessEngine,
    ProcessPredicate,
    ProcessService,
    load_classes,
    load_objects,
    load_template,
    parse_predicates,
    register_aggregator,
)
from fsm_service.cli import main
from fsm_service.conditions import AGGREGATORS

from conftest import V3I


# ---------------------------------------------------------------------------
# Обязательные проверки 3-1-2 (пример из раздела 3 задания)
# ---------------------------------------------------------------------------


def test_dependent_transition_refused_then_passes_after_related_process_changes(ix):
    """Проверка 1: отказ по состоянию связанного процесса, затем успех после его изменения и повтора команды."""
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    refused = ix.act("smirnova", "order-1", "submit")  # заказчик ещё в checking
    assert refused["result"] == "rejected" and "customer_verified" in refused["reason"]
    assert refused["state_before"] == refused["state_after"] == ix.state("order-1") == "preparing"

    ix.act("kozlov", "company-1", "approve")
    # Автоматического ожидания и повторного исполнения нет: заказ остаётся в preparing.
    assert ix.state("order-1") == "preparing"
    ok = ix.act("smirnova", "order-1", "submit")  # менеджер повторяет команду
    assert ok["result"] == "accepted" and ix.state("order-1") == "ready"


def test_condition_checks_last_action_not_only_state(ix):
    """Проверка 1 (последнее действие): заказчик в verified, но последнее действие уже не approve."""
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")
    assert ix.last_action("company-1") == "approve"
    ix.act("kozlov", "company-1", "comment")  # состояние то же, последнее действие заменено
    assert ix.state("company-1") == "verified" and ix.last_action("company-1") == "comment"
    refused = ix.act("smirnova", "order-1", "submit")
    assert refused["result"] == "rejected"
    assert "customer_approved" in refused["reason"] and "customer_verified" not in refused["reason"]
    assert ix.state("order-1") == "preparing"


def test_event_from_successful_transition_changes_receiver(ix):
    """Проверка 2: revise порождает customer_changed, заказ возвращается без команды менеджера."""
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")
    ix.act("smirnova", "order-1", "submit")
    assert ix.state("order-1") == "ready"

    revise = ix.act("kozlov", "company-1", "revise")
    assert revise["result"] == "accepted" and ix.state("company-1") == "checking"
    assert ix.state("order-1") == "preparing"  # событие переключило получателя
    (event,) = ix.events()
    assert (event["event"], event["source"], event["target"]) == ("customer_changed", "company-1", "order-1")
    assert (event["state_before"], event["state_after"], event["result"]) == ("ready", "preparing", "accepted")
    # Событие — не пользовательское действие: last_action получателя не изменилось.
    assert ix.last_action("order-1") == "submit"


def test_after_event_the_whole_route_can_be_repeated(ix):
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")
    ix.act("smirnova", "order-1", "submit")
    ix.act("kozlov", "company-1", "revise")
    ix.act("kozlov", "company-1", "approve")
    assert ix.act("smirnova", "order-1", "submit")["result"] == "accepted"
    assert ix.act("smirnova", "order-1", "confirm")["result"] == "accepted"
    assert ix.state("order-1") == "confirmed"


def test_no_events_when_source_action_is_rejected(ix):
    """Проверка 3: отказ исходного действия не порождает событий."""
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")
    ix.act("smirnova", "order-1", "submit")
    wrong_role = ix.act("smirnova", "company-1", "revise")  # менеджер не ведёт процесс заказчика
    assert wrong_role["result"] == "rejected" and "verifier" in wrong_role["reason"]
    assert ix.state("company-1") == "verified"
    assert ix.events() == [] and ix.state("order-1") == "ready"
    # и ошибочная команда тоже не порождает событий
    assert ix.service.send({"type": "action", "user": "kozlov", "object": "company-1"})["result"] == "error"
    assert ix.events() == []


def test_delivery_refusal_does_not_roll_back_source(ix):
    """Проверка 4: получатель указан, но его процесс не запущен — источник выполняется, отказ при доставке."""
    ix.start("kozlov", "company-2")  # order-2 не запускаем
    ix.act("kozlov", "company-2", "approve")
    revise = ix.act("kozlov", "company-2", "revise")
    assert revise["result"] == "accepted" and ix.state("company-2") == "checking"
    (event,) = ix.events()
    assert event["result"] == "rejected" and "order-2" in event["reason"] and "не запущен" in event["reason"]
    assert (event["state_before"], event["state_after"]) == (None, None)
    assert ix.state("order-2") is None  # получатель не создан доставкой


def test_log_traces_command_and_the_event_it_caused(ix):
    """Проверка 5: по журналу видна команда и порождённое ею событие."""
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")
    ix.act("smirnova", "order-1", "submit")
    command = ix.act("kozlov", "company-1", "revise")
    entries = ix.log.entries
    assert [e["id"] for e in entries] == sorted({e["id"] for e in entries}) and len(entries) == 6
    event = ix.events()[0]
    assert event["kind"] == "event" and command["kind"] == "command"
    assert event["caused_by"] == command["id"]
    assert {e["id"]: e for e in entries}[event["caused_by"]]["command"]["action"] == "revise"
    # запись события отличается от записи команды и содержит всё, что требует задание
    assert set(event) == {"id", "kind", "caused_by", "time", "event", "source", "target",
                          "state_before", "state_after", "result", "reason"}
    assert "command" not in event and "user" not in event
    # журнал остаётся корректным JSONL
    assert all(json.loads(json.dumps(e, ensure_ascii=False)) == e for e in entries)


# ---------------------------------------------------------------------------
# Правила 3-1-2 на границах
# ---------------------------------------------------------------------------


def test_missing_or_empty_link_rejects_emitting_transition(ix):
    """Нет связи или она пуста: исходный переход отклоняется, состояние не меняется, событий нет."""
    for company in ("company-lonely", "company-empty"):
        ix.start("kozlov", company)
        ix.act("kozlov", company, "approve")
        entry = ix.act("kozlov", company, "revise")
        assert entry["result"] == "rejected" and "связь 'orders' отсутствует или пуста" in entry["reason"]
        assert entry["state_before"] == entry["state_after"] == ix.state(company) == "verified"
        assert ix.last_action(company) == "approve"  # отказ не меняет и последнее действие
    assert ix.events() == []


def test_order_without_customer_link_never_passes_condition_even_with_all(ix):
    ix.start("smirnova", "order-nolink")
    entry = ix.act("smirnova", "order-nolink", "submit")
    assert entry["result"] == "rejected" and "customer_verified" in entry["reason"]


def test_related_process_not_started_makes_check_false(ix):
    ix.start("smirnova", "order-2")  # у company-2 процесса нет
    entry = ix.act("smirnova", "order-2", "submit")
    assert entry["result"] == "rejected" and "customer_verified" in entry["reason"]


def test_amount_condition_still_works_next_to_process_predicates(ix):
    """Новые предикаты входят в ту же ДНФ, что и проверки параметров."""
    ix.start("smirnova", "order-big")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")
    entry = ix.act("smirnova", "order-big", "submit")  # сумма 200000 > 100000
    assert entry["result"] == "rejected"
    assert "amount_valid" in entry["reason"] and "customer_verified" not in entry["reason"]


def test_one_source_several_receivers_each_delivery_is_separate(ix):
    """Один отправитель — два получателя: order-3 принимает событие, order-4 (не запущен) отказывает."""
    ix.start("kozlov", "company-5")
    ix.act("kozlov", "company-5", "approve")
    ix.start("smirnova", "order-3")
    ix.act("smirnova", "order-3", "submit")
    assert ix.state("order-3") == "ready"
    ix.act("kozlov", "company-5", "revise")
    first, second = ix.events()  # порядок — как в связи orders
    assert (first["target"], first["result"]) == ("order-3", "accepted")
    assert (second["target"], second["result"]) == ("order-4", "rejected")
    assert ix.state("order-3") == "preparing" and ix.state("company-5") == "checking"


def test_event_is_refused_when_receiver_has_no_transition_in_its_state(ix):
    """Нет подходящего перехода по событию: отказ с записью в лог, получатель не меняется."""
    ix.start("smirnova", "order-1")
    ix.start("kozlov", "company-1")
    ix.act("kozlov", "company-1", "approve")  # заказ остаётся в preparing
    ix.act("kozlov", "company-1", "revise")
    (event,) = ix.events()
    assert event["result"] == "rejected" and "нет перехода по событию" in event["reason"]
    assert ix.state("order-1") == "preparing"


# --- сети из нескольких процессов, собранные в тесте --------------------------------------------


class Net:
    """Небольшая система без справочника пользователей: классы a, b, c, d..., по шаблону на класс."""

    def __init__(self, objects, templates, classes=None):
        ids = sorted({o["class"] for o in objects})
        registry = load_classes(classes or {"classes": [{"id": i, "parameters": [{"id": "n", "type": "integer", "default": 0}]}
                                                      for i in ids]})
        store = load_objects({"objects": objects}, registry)
        self.engine = ProcessEngine(registry, store)
        for t in templates:
            self.engine.add_template(load_template(t))
        self.log = MemoryLog()
        self.service = ProcessService(self.engine, self.log)

    def start(self, obj):
        return self.service.send({"type": "start", "user": "u", "object": obj})

    def act(self, obj, action):
        return self.service.send({"type": "action", "user": "u", "object": obj, "action": action})

    def events(self):
        return [e for e in self.log.entries if e["kind"] == "event"]

    def state(self, obj):
        return self.engine.process(obj).state


def obj(oid, cls, **links):
    return {"id": oid, "class": cls, "links": links}


def machine(process, cls, states, transitions, predicates=()):
    return {"process": process, "class": cls, "predicates": list(predicates),
            "states": [{"id": s, **({"initial": True} if i == 0 else {})} for i, s in enumerate(states)],
            "transitions": transitions}


def test_events_are_delivered_in_creation_order_and_new_ones_go_to_the_end():
    objects = [obj("a1", "a", to=["b1", "c1"]), obj("b1", "b", **{"from": ["a1"], "out": ["d1"]}),
               obj("c1", "c", **{"from": ["a1"]}), obj("d1", "d", **{"from": ["b1"]})]
    net = Net(objects, [
        machine("pa", "a", ["s0", "s1"], [{"from": "s0", "action": "go", "to": "s1",
                                           "emit": [{"event": "ping", "to": "to"}]}]),
        machine("pb", "b", ["b0", "b1"], [{"from": "b0", "on_event": "ping", "source": "from", "to": "b1",
                                           "emit": [{"event": "pong", "to": "out"}]}]),
        machine("pc", "c", ["c0", "c1"], [{"from": "c0", "on_event": "ping", "source": "from", "to": "c1"}]),
        machine("pd", "d", ["d0", "d1"], [{"from": "d0", "on_event": "pong", "source": "from", "to": "d1"}]),
    ])
    for o in ("a1", "b1", "c1", "d1"):
        net.start(o)
    command = net.act("a1", "go")
    order = [(e["event"], e["source"], e["target"]) for e in net.events()]
    # b1 принял ping и поставил pong в КОНЕЦ очереди — после ping для c1
    assert order == [("ping", "a1", "b1"), ("ping", "a1", "c1"), ("pong", "b1", "d1")]
    first, second, third = net.events()
    assert first["caused_by"] == second["caused_by"] == command["id"]
    assert third["caused_by"] == first["id"]  # цепочку видно: команда → событие → событие
    assert [net.state(o) for o in ("b1", "c1", "d1")] == ["b1", "c1", "d1"]
    assert net.engine.pending_events == ()


def test_sender_must_be_in_receiver_link():
    objects = [obj("a1", "a", to=["b1"]), obj("b1", "b", **{"from": ["x1"]}), obj("x1", "x")]
    net = Net(objects, [
        machine("pa", "a", ["s0", "s1"], [{"from": "s0", "action": "go", "to": "s1",
                                           "emit": [{"event": "ping", "to": "to"}]}]),
        machine("pb", "b", ["b0", "b1"], [{"from": "b0", "on_event": "ping", "source": "from", "to": "b1"}]),
    ])
    net.start("a1"), net.start("b1")
    assert net.act("a1", "go")["result"] == "accepted"
    (event,) = net.events()
    assert event["result"] == "rejected" and "не входит в связь" in event["reason"] and "'from'" in event["reason"]
    assert net.state("b1") == "b0" and net.state("a1") == "s1"


def test_ambiguous_event_transition_is_error_and_does_not_block_other_receivers():
    objects = [obj("a1", "a", to=["b1", "c1"]), obj("b1", "b", **{"from": ["a1"]}), obj("c1", "c", **{"from": ["a1"]})]
    net = Net(objects, [
        machine("pa", "a", ["s0", "s1"], [{"from": "s0", "action": "go", "to": "s1",
                                           "emit": [{"event": "ping", "to": "to"}]}]),
        machine("pb", "b", ["b0", "b1", "b2"], [  # два перехода по одному событию без условий
            {"from": "b0", "on_event": "ping", "source": "from", "to": "b1"},
            {"from": "b0", "on_event": "ping", "source": "from", "to": "b2"}]),
        machine("pc", "c", ["c0", "c1"], [{"from": "c0", "on_event": "ping", "source": "from", "to": "c1"}]),
    ])
    for o in ("a1", "b1", "c1"):
        net.start(o)
    assert net.act("a1", "go")["result"] == "accepted"
    first, second = net.events()
    assert first["result"] == "error" and "неоднозначный" in first["reason"]
    assert first["state_before"] == first["state_after"] == "b0" == net.state("b1")
    assert second["result"] == "accepted" and net.state("c1") == "c1"  # доставка другому получателю не сорвана
    assert net.state("a1") == "s1"  # источник не откатывается


def test_rejected_event_step_does_not_emit_new_events():
    predicates = [{"id": "five", "parameter": "n", "operator": "=", "value": 5}]  # n по умолчанию 0 — условие ложно
    objects = [obj("a1", "a", to=["b1"]), obj("b1", "b", **{"from": ["a1"], "out": ["c1"]}), obj("c1", "c", **{"from": ["b1"]})]
    net = Net(objects, [
        machine("pa", "a", ["s0", "s1"], [{"from": "s0", "action": "go", "to": "s1",
                                           "emit": [{"event": "ping", "to": "to"}]}]),
        machine("pb", "b", ["b0", "b1"], [{"from": "b0", "on_event": "ping", "source": "from", "to": "b1",
                                           "condition": [["five"]], "emit": [{"event": "pong", "to": "out"}]}], predicates),
        machine("pc", "c", ["c0", "c1"], [{"from": "c0", "on_event": "pong", "source": "from", "to": "c1"}]),
    ])
    for o in ("a1", "b1", "c1"):
        net.start(o)
    net.act("a1", "go")
    (event,) = net.events()  # pong не создан: отклонённый шаг новых событий не порождает
    assert event["result"] == "rejected" and "five" in event["reason"]
    assert net.state("b1") == "b0" and net.state("c1") == "c0"


def test_receiver_transition_with_empty_emit_link_is_rejected():
    objects = [obj("a1", "a", to=["b1"]), obj("b1", "b", **{"from": ["a1"]})]  # у b1 нет связи out
    net = Net(objects, [
        machine("pa", "a", ["s0", "s1"], [{"from": "s0", "action": "go", "to": "s1",
                                           "emit": [{"event": "ping", "to": "to"}]}]),
        machine("pb", "b", ["b0", "b1"], [{"from": "b0", "on_event": "ping", "source": "from", "to": "b1",
                                           "emit": [{"event": "pong", "to": "out"}]}]),
    ])
    net.start("a1"), net.start("b1")
    net.act("a1", "go")
    (event,) = net.events()
    assert event["result"] == "rejected" and "некому отправить" in event["reason"] and net.state("b1") == "b0"


def test_endless_event_chain_is_stopped_and_logged(monkeypatch):
    """Демонстрационная цепочка должна завершаться; зацикленная конфигурация упирается в предел."""
    monkeypatch.setattr("fsm_service.commands.MAX_EVENT_DEPTH", 10)
    objects = [obj("a1", "a", peer=["b1"]), obj("b1", "b", peer=["a1"])]
    net = Net(objects, [
        machine("pa", "a", ["s0"], [{"from": "s0", "action": "go", "to": "s0", "emit": [{"event": "ping", "to": "peer"}]},
                                    {"from": "s0", "on_event": "pong", "source": "peer", "to": "s0",
                                     "emit": [{"event": "ping", "to": "peer"}]}]),
        machine("pb", "b", ["t0"], [{"from": "t0", "on_event": "ping", "source": "peer", "to": "t0",
                                     "emit": [{"event": "pong", "to": "peer"}]}]),
    ])
    net.start("a1"), net.start("b1")
    command = net.act("a1", "go")
    assert command["result"] == "accepted"  # команда выполнена, зацикливание не отменяет её
    events = net.events()
    assert len(events) == 11 and events[-1]["result"] == "error" and "предел" in events[-1]["reason"]
    assert all(e["result"] == "accepted" for e in events[:-1])
    assert events[-1]["caused_by"] == events[-2]["id"]
    assert (events[-1]["event"], events[-1]["source"], events[-1]["target"]) == ("ping", "a1", "b1")
    assert events[-1]["state_before"] == events[-1]["state_after"] == "t0"
    assert net.engine.pending_events == ()


def test_finite_fanout_is_not_limited_by_chain_depth():
    recipients = [f"b{i}" for i in range(1001)]
    net = Net([obj("a1", "a", out=recipients), *(obj(r, "b", incoming=["a1"]) for r in recipients)], [
        machine("pa", "a", ["s0", "s1"], [
            {"from": "s0", "action": "go", "to": "s1", "emit": [{"event": "ping", "to": "out"}]},
        ]),
        machine("pb", "b", ["s0", "s1"], [
            {"from": "s0", "on_event": "ping", "source": "incoming", "to": "s1"},
        ]),
    ])
    for recipient in ["a1", *recipients]:
        net.start(recipient)
    command = net.act("a1", "go")
    assert command["result"] == "accepted"
    assert [entry["target"] for entry in net.events()] == recipients
    assert all(entry["result"] == "accepted" and entry["caused_by"] == command["id"] for entry in net.events())
    assert all(net.state(recipient) == "s1" for recipient in recipients)


@pytest.mark.parametrize("kind", [[], {}])
def test_unhashable_command_type_is_logged(ix, kind):
    message = json.dumps({"type": kind})
    entry = ix.service.send(message)
    assert entry["result"] == "error"
    assert entry["command"] == {"type": kind}
    assert ix.log.entries == [entry]
    assert ix.service.last_events == []


def test_last_action_only_changed_by_successful_user_actions():
    objects = [obj("a1", "a")]
    net = Net(objects, [machine("pa", "a", ["s0", "s1"], [{"from": "s0", "action": "go", "to": "s1"}])])
    net.start("a1")
    process = net.engine.process("a1")
    assert process.last_action is None  # после запуска не задано
    assert net.act("a1", "fly")["result"] == "rejected" and process.last_action is None  # отказ не меняет
    assert net.service.send({"type": "action", "user": "u", "object": "a1"})["result"] == "error"
    assert process.last_action is None  # ошибка не меняет
    net.act("a1", "go")
    assert process.last_action == "go"
    net.act("a1", "go")  # из s1 перехода нет — отказ
    assert process.last_action == "go"


# ---------------------------------------------------------------------------
# Предикат по процессам: чистая логика (с подставным контекстом)
# ---------------------------------------------------------------------------


class FakeProcess:
    def __init__(self, state, last_action=None):
        self.state, self.last_action = state, last_action


class FakeContext:
    def __init__(self, **links):
        self.links = links

    def linked_processes(self, name):
        return self.links.get(name, [])


def predicate(field="state", operator="=", value="verified", aggregate="all", link="customer"):
    return ProcessPredicate("p", link, field, operator, value, aggregate)


@pytest.mark.parametrize("aggregate", ["all", "any"])
def test_no_link_or_empty_link_is_false_even_with_all(aggregate):
    p = predicate(aggregate=aggregate)
    assert p.eval(FakeContext()) is False  # связи нет
    assert p.eval(FakeContext(customer=[])) is False  # связь пуста
    assert Not(p).eval(FakeContext(customer=[])) is True  # not применяется к итоговому результату


def test_not_started_process_and_missing_last_action_are_false_for_both_operators():
    ctx_not_started = FakeContext(customer=[None])
    assert predicate().eval(ctx_not_started) is False
    assert predicate(operator="!=").eval(ctx_not_started) is False  # правило действует и для !=
    ctx_no_actions = FakeContext(customer=[FakeProcess("checking", None)])
    assert predicate("last_action", "=", "approve").eval(ctx_no_actions) is False
    assert predicate("last_action", "!=", "approve").eval(ctx_no_actions) is False  # и для !=
    assert predicate("state", "=", "checking").eval(ctx_no_actions) is True  # состояние проверять можно
    assert predicate("state", "!=", "verified").eval(ctx_no_actions) is True


def test_all_and_any_aggregate_over_each_linked_process_separately():
    ctx = FakeContext(customer=[FakeProcess("verified", "approve"), FakeProcess("checking"), None])
    assert predicate(aggregate="all").eval(ctx) is False
    assert predicate(aggregate="any").eval(ctx) is True
    only_good = FakeContext(customer=[FakeProcess("verified"), FakeProcess("verified", "approve")])
    assert predicate(aggregate="all").eval(only_good) is True


def test_aggregator_for_process_predicate_is_chosen_by_name_and_replaceable():
    register_aggregator("none", lambda results: not any(results))
    try:
        p = predicate(aggregate="none")
        assert p.eval(FakeContext(customer=[FakeProcess("checking")])) is True
        assert p.eval(FakeContext(customer=[FakeProcess("verified")])) is False
    finally:
        del AGGREGATORS["none"]


# ---------------------------------------------------------------------------
# Ошибки конфигурации
# ---------------------------------------------------------------------------

GOOD = {"id": "p", "process": "customer", "field": "state", "operator": "=", "value": "verified", "aggregate": "all"}


def test_process_predicate_parsed_from_config():
    (p,) = parse_predicates([GOOD]).values()
    assert isinstance(p, ProcessPredicate) and (p.link, p.field_name, p.value, p.aggregate) == ("customer", "state", "verified", "all")


@pytest.mark.parametrize("change, message", [
    ({"aggregate": None}, "aggregate обязателен"),
    ({"aggregate": "most"}, "неподдерживаемый агрегатор"),
    ({"field": "mass"}, "field должно быть"),
    ({"operator": "<"}, "только «=» и «!=»"),
    ({"value": 5}, "идентификатор состояния или действия"),
    ({"parameter": "x"}, "ровно одно из parameter / class / process"),
])
def test_bad_process_predicate(change, message):
    data = {**GOOD, **change}
    if change.get("aggregate", 1) is None:
        del data["aggregate"]
    with pytest.raises(ConfigurationError, match=message):
        parse_predicates([data])


@pytest.mark.parametrize("missing", ["field", "operator", "value"])
def test_process_predicate_missing_keys(missing):
    data = {k: v for k, v in GOOD.items() if k != missing}
    with pytest.raises(ConfigurationError, match=f"нет {missing}"):
        parse_predicates([data])


BASE = {"process": "pa", "class": "a", "states": [{"id": "s0", "initial": True}, {"id": "s1"}]}


@pytest.mark.parametrize("transition, message", [
    ({"from": "s0", "on_event": "ping", "to": "s1"}, "не указан source"),
    ({"from": "s0", "action": "go", "source": "customer", "to": "s1"}, "source допустим только"),
    ({"from": "s0", "action": "go", "on_event": "ping", "source": "c", "to": "s1"}, "on_event, но не оба"),
    ({"from": "s0", "to": "s1"}, "from, action и to"),
    ({"from": "s0", "action": "go", "to": "s1", "emit": [{"event": "x"}]}, "event и to"),
    ({"from": "s0", "action": "go", "to": "s1", "emit": {"event": "x", "to": "y"}}, "emit должен быть списком"),
])
def test_bad_transitions(transition, message):
    with pytest.raises(ConfigurationError, match=message):
        load_template({**BASE, "transitions": [transition]})


def test_good_event_transition_is_loaded_into_event_table():
    template = load_template({**BASE, "transitions": [
        {"from": "s0", "action": "go", "to": "s1", "emit": [{"event": "x", "to": "orders"}]},
        {"from": "s0", "on_event": "ping", "source": "customer", "to": "s1"}]})
    assert len(template.all_transitions) == 2
    assert [t.event for t in template.transitions("s0", "go")] == ["go"]
    assert template.transitions("s0", "ping") == []  # события не доступны как пользовательские действия
    (t,) = template.event_transitions("s0", "ping")
    assert t.sender_link == "customer" and t.trigger == "event"
    assert template.transitions("s0", "go")[0].emit[0].to == "orders"


def test_event_transitions_are_not_listed_as_user_actions(ix):
    ix.start("smirnova", "order-1")
    process = ix.engine.process("order-1")
    assert "customer_changed" not in process.available_events("smirnova")


@pytest.mark.parametrize("links, message", [
    ({"customer": "company-1"}, "список идентификаторов"),
    ({"customer": [1]}, "список идентификаторов"),
    ({"customer": ["ghost"]}, "нет объекта 'ghost'"),
    (["company-1"], "links должен быть словарём"),
])
def test_bad_links(links, message):
    registry = load_classes({"classes": [{"id": "a"}]})
    with pytest.raises(ConfigurationError, match=message):
        load_objects([{"id": "x", "class": "a", "links": links}], registry)


def test_links_are_directed_and_kept_apart_from_values(ix):
    order, company = ix.engine.objects.get("order-1"), ix.engine.objects.get("company-1")
    assert order.links == {"customer": ["company-1"]} and company.links == {"orders": ["order-1"]}
    assert "customer" not in order.values  # связь — не параметр класса
    assert ix.engine.objects.get("company-lonely").links == {} and company.linked_ids("nothing") == []


def test_template_without_links_still_works_as_in_3_1_1():
    """Связи необязательны: шаблон и объекты 3.1.1 работают без изменений."""
    registry = load_classes({"classes": [{"id": "a"}]})
    store = load_objects([{"id": "a1", "class": "a"}], registry)
    engine = ProcessEngine(registry, store)
    engine.add_template(load_template({**BASE, "transitions": [{"from": "s0", "action": "go", "to": "s1"}]}))
    service = ProcessService(engine, MemoryLog())
    service.send({"type": "start", "user": "u", "object": "a1"})
    assert service.send({"type": "action", "user": "u", "object": "a1", "action": "go"})["state_after"] == "s1"
    assert service.last_events == []


# ---------------------------------------------------------------------------
# Вариант 3 + проверка заказчика (examples/variant3_interaction)
# ---------------------------------------------------------------------------


def to_decision(v3i):
    v3i.start("smirnova", "ord-1")
    v3i.start("sidorova", "company-romashka")
    for user, action in [("smirnova", "complete"), ("smirnova", "approve"), ("kozlov", "approve"),
                         ("popova", "approve"), ("volkov", "approve")]:
        assert v3i.act(user, "ord-1", action)["result"] == "accepted"
    assert v3i.state("ord-1") == "decision"


def test_v3_execute_requires_customer_verified_and_last_action_approve(v3i):
    to_decision(v3i)
    assert v3i.act("morozov", "ord-1", "execute")["result"] == "rejected"  # заказчик в checking
    v3i.act("sidorova", "company-romashka", "approve")
    v3i.act("sidorova", "company-romashka", "comment")
    refused = v3i.act("morozov", "ord-1", "execute")  # verified, но последнее действие — comment
    assert refused["result"] == "rejected" and "customer_approved" in refused["reason"]
    assert v3i.state("ord-1") == "decision"


def test_v3_customer_revise_returns_order_from_decision_by_event(v3i):
    to_decision(v3i)
    v3i.act("sidorova", "company-romashka", "approve")
    revise = v3i.act("sidorova", "company-romashka", "revise")
    (event,) = v3i.events()
    assert event["caused_by"] == revise["id"] and event["result"] == "accepted"
    assert (event["state_before"], event["state_after"]) == ("decision", "composition")
    assert v3i.state("ord-1") == "composition"
    # заказ снова проходит этапы и после повторного одобрения уходит в производство
    for user, action in [("smirnova", "approve"), ("kozlov", "approve"), ("popova", "approve"), ("volkov", "approve")]:
        v3i.act(user, "ord-1", action)
    v3i.act("sidorova", "company-romashka", "approve")
    assert v3i.act("morozov", "ord-1", "execute")["result"] == "accepted"
    assert v3i.act("lebedev", "ord-1", "complete")["state_after"] == "done"


def test_v3_event_to_finished_process_is_refused_and_source_stays(v3i):
    to_decision(v3i)
    v3i.act("sidorova", "company-romashka", "approve")
    v3i.act("morozov", "ord-1", "execute")
    v3i.act("lebedev", "ord-1", "complete")
    revise = v3i.act("sidorova", "company-romashka", "revise")
    (event,) = v3i.events()
    assert revise["result"] == "accepted" and v3i.state("company-romashka") == "checking"
    assert event["result"] == "rejected" and "конечное" in event["reason"] and v3i.state("ord-1") == "done"


def test_v3_unlinked_company_cannot_revise(v3i):
    v3i.start("sidorova", "company-lonely")
    v3i.act("sidorova", "company-lonely", "approve")
    entry = v3i.act("sidorova", "company-lonely", "revise")
    assert entry["result"] == "rejected" and v3i.events() == []


def test_v3_interaction_template_keeps_the_3_1_1_route_and_adds_one_event_transition(v3i):
    template = v3i.engine.template_for("standard_order")
    assert len(template.states) == 10 and len(template.all_transitions) == 20  # 19 из 3.1.1 + переход по событию
    assert len(template.event_transitions("decision", "customer_changed")) == 1


def test_v3_interaction_demo_script(tmp_path, capsys):
    log = tmp_path / "demo.jsonl"
    assert main([str(V3I), "--script", str(V3I / "demo.txt"), "--log", str(log)]) == 0
    out = capsys.readouterr().out
    assert "↳ событие" in out and "Событий: 3 (принято: 1, отказов: 2, ошибок: 0)" in out
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    commands = [e for e in entries if e["kind"] == "command"]
    events = [e for e in entries if e["kind"] == "event"]
    assert (len(commands), len(events)) == (26, 3)
    assert [e["result"] for e in commands].count("rejected") == 3
    ids = {e["id"] for e in entries}
    assert len(ids) == len(entries) and all(e["caused_by"] in ids for e in events)
    assert [e["id"] for e in entries] == sorted(ids)


def test_append_keeps_event_causes_unique_across_runs(tmp_path, capsys):
    log = tmp_path / "demo.jsonl"
    log.write_text('{"kind":"command","id":100}', encoding="utf-8")
    args = [str(V3I), "--script", str(V3I / "demo.txt"), "--log", str(log), "--append"]
    assert main(args) == 0
    assert main(args) == 0
    capsys.readouterr()
    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [entry["id"] for entry in entries] == list(range(100, 159))
    for offset in (101, 130):
        run = {entry["id"]: entry for entry in entries if offset <= entry["id"] < offset + 29}
        events = [entry for entry in run.values() if entry["kind"] == "event"]
        assert len(events) == 3
        assert all(run[event["caused_by"]]["command"]["action"] == "revise" for event in events)
