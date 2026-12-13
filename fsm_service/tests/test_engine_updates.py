import pytest

from fsm_service import ConfigurationError, ProcessEngine, load_classes, load_objects, load_template


@pytest.fixture
def engine():
    registry = load_classes({"classes": [
        {"id": "sensor", "parameters": [
            {"id": "reading", "type": "decimal", "min": 0, "max": 10},
            {"id": "revision", "type": "integer"},
            {"id": "components", "type": "module"},
        ]},
        {"id": "alpha", "parent": "sensor"},
        {"id": "beta", "parent": "sensor"},
        {"id": "gamma", "parent": "beta"},
        {"id": "module"},
    ]})
    objects = load_objects({"objects": [
        {"id": "a", "class": "alpha", "values": {"reading": 5, "revision": 1}},
        {"id": "b", "class": "beta", "values": {"reading": 2, "revision": 1}},
        {"id": "c", "class": "gamma"},
    ]}, registry)
    return ProcessEngine(registry, objects)


def spec(classes=None, transitions=None):
    return {
        "process": "calibration",
        "classes": ["alpha", "beta"] if classes is None else classes,
        "states": [{"id": "open", "initial": True}, {"id": "calibrated"}, {"id": "flagged"}],
        "predicates": [{"id": "valid", "parameter": "reading", "operator": "in_range"}],
        "transitions": transitions if transitions is not None else [
            {"from": "open", "action": "adjust", "to": "calibrated",
             "updates": ["reading", "revision"], "condition": [["valid"]]},
            {"from": "open", "action": "observe", "to": "flagged",
             "updates": ["reading"], "condition": [["not valid"]]},
        ],
    }


def test_shared_template_validates_proposed_values_and_commits_them_per_object(engine):
    template = engine.add_template(load_template(spec()))
    assert engine.template_for("alpha") is engine.template_for("beta") is template
    assert engine.templates == (template,)
    assert engine.start("u", "a").accepted
    assert engine.start("u", "b").accepted
    assert not engine.start("u", "c").accepted  # совпадают только явно перечисленные классы

    result = engine.act("u", "a", "adjust", updates={"reading": 0, "revision": 2})
    assert result.accepted
    assert result.changes == {"reading": {"before": 5, "after": 0}, "revision": {"before": 1, "after": 2}}
    assert engine.objects.get("a").get_value("reading") == 0
    assert engine.objects.get("b").get_value("reading") == 2
    assert engine.process("b").state == "open"


def test_out_of_range_value_can_be_recorded_as_an_observation(engine):
    engine.add_template(load_template(spec()))
    engine.start("u", "a")
    result = engine.act("u", "a", "observe", updates={"reading": 12.5})
    assert result.accepted and result.state_after == "flagged"
    assert engine.objects.get("a").get_value("reading") == 12.5


@pytest.mark.parametrize(("updates", "status"), [
    ({}, "error"),
    ({"reading": 7}, "error"),
    ({"reading": 7, "revision": 2, "unexpected": 0}, "error"),
    ({"reading": 7, "revision": "two"}, "error"),
    ({"reading": True, "revision": 2}, "error"),
    ({"reading": float("inf"), "revision": 2}, "error"),
    ({"reading": 11, "revision": 2}, "rejected"),
])
def test_failed_measurement_command_does_not_change_any_field(engine, updates, status):
    engine.add_template(load_template(spec()))
    engine.start("u", "a")
    result = engine.act("u", "a", "adjust", updates=updates)
    assert result.status == status
    assert result.state_before == result.state_after == "open"
    assert result.changes == {}
    obj = engine.objects.get("a")
    assert obj.get_value("reading") == 5 and obj.get_value("revision") == 1
    assert engine.process("a").last_action is None
    assert engine.pending_events == ()


def test_updates_rollback_if_transition_cannot_emit(engine):
    config = spec(transitions=[
        {"from": "open", "action": "adjust", "to": "calibrated",
         "updates": ["reading"], "emit": [{"event": "notice", "to": "peers"}]},
    ])
    engine.add_template(load_template(config))
    engine.start("u", "a")
    result = engine.act("u", "a", "adjust", updates={"reading": 7})
    assert result.status == "rejected" and "peers" in result.reason
    assert engine.objects.get("a").get_value("reading") == 5
    assert engine.process("a").state == "open"
    assert engine.pending_events == ()


def test_handler_failure_rolls_back_prepared_values(engine):
    def broken(instance, message):
        assert instance.context.get_value("reading") == 7
        raise RuntimeError("handler failed")

    template = load_template(spec())
    template.register_handler("adjust", broken)
    engine.add_template(template)
    engine.start("u", "a")
    result = engine.act("u", "a", "adjust", updates={"reading": 7, "revision": 2})
    assert result.status == "error" and "handler failed" in result.reason
    assert engine.objects.get("a").get_value("reading") == 5
    assert engine.process("a").state == "open"


@pytest.mark.parametrize(("updates", "message"), [
    ("reading", "списком"),
    (["reading", "reading"], "повторяться"),
    (["no_field"], "скалярные параметры"),
    (["components"], "скалярные параметры"),
])
def test_invalid_update_declarations_fail_at_load(engine, updates, message):
    with pytest.raises(ConfigurationError, match=message):
        engine.add_template(load_template(spec(transitions=[
            {"from": "open", "action": "adjust", "to": "calibrated", "updates": updates},
        ])))
    assert engine.templates == ()


@pytest.mark.parametrize("classes", [[], "alpha", ["alpha", "alpha"], ["alpha", "unknown"]])
def test_invalid_template_bindings_are_rejected_without_partial_registration(engine, classes):
    with pytest.raises(ConfigurationError):
        engine.add_template(load_template(spec(classes=classes)))
    assert engine.template_for("alpha") is None


def test_overlapping_registration_keeps_existing_template(engine):
    config = spec()
    del config["classes"]
    config["class"] = "beta"
    original = engine.add_template(load_template(config))
    with pytest.raises(ConfigurationError, match="уже есть шаблон"):
        engine.add_template(load_template(spec()))
    assert engine.template_for("alpha") is None
    assert engine.template_for("beta") is original


def test_event_transitions_cannot_declare_updates():
    with pytest.raises(ConfigurationError, match="только у перехода по действию"):
        load_template(spec(transitions=[
            {"from": "open", "on_event": "notice", "source": "peers", "to": "calibrated",
             "updates": ["reading"]},
        ]))


def test_link_derived_from_composition_preserves_address_order_and_uniqueness(engine):
    child = {"id": "m", "class": "module"}
    source = {"id": "a", "class": "alpha", "values": {"components": ["n", "m", "n"]},
              "links": {"peers": {"from_composition": ["components"]}}}
    store = load_objects({"objects": [source, child, {"id": "n", "class": "module"}]}, engine.classes)
    assert store.get("a").linked_ids("peers") == ["n", "m"]


@pytest.mark.parametrize("declaration", [
    {"from_composition": []},
    {"from_composition": ["unknown"]},
    {"from_composition": ["reading"]},
    {"from_composition": ["components"], "extra": True},
])
def test_invalid_derived_link_fails_at_load(engine, declaration):
    with pytest.raises(ConfigurationError, match="peers"):
        load_objects({"objects": [{"id": "a", "class": "alpha", "links": {"peers": declaration}}]}, engine.classes)
