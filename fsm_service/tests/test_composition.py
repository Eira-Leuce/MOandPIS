"""Границы строгой композиции и приоритет привязок шаблонов."""
import pytest

from fsm_service import ConfigurationError, ProcessEngine, load_classes, load_objects, load_template


def tree(parts, strict=True, manual=False):
    field = dict(id="parts", type="node", strict=strict)
    if strict:
        field["owner_link"] = "parent"
    registry = load_classes([dict(id="node", parameters=[field])])
    items = [dict(id=k, **{"class": "node"}, values={"parts": v}) for k, v in parts.items()]
    if manual:
        items[-1]["links"] = {"parent": ["a"]}
    return load_objects(items, registry)


@pytest.mark.parametrize("parts", [
    {"a": ["b", "b"], "b": []}, {"a": ["c"], "b": ["c"], "c": []},
    {"a": ["a"]}, {"a": ["b"], "b": ["c"], "c": ["a"]},
])
def test_strict_graph_rejects_reuse_and_cycles(parts):
    with pytest.raises(ConfigurationError, match="повторное|цикл"):
        tree(parts)


def test_nested_owners_and_plain_composition():
    store = tree({"a": ["b"], "b": ["c"], "c": []})
    store.check_references()
    assert [o.linked_ids("parent") for o in store.objects] == [[], ["a"], ["b"]]
    assert not tree({"a": ["c"], "b": ["c"], "c": []}, False).get("c").links
    with pytest.raises(ConfigurationError, match="автоматически"):
        tree({"a": ["b"], "b": []}, manual=True)


@pytest.mark.parametrize("options", [
    {"strict": "yes"}, {"type": "integer", "strict": True}, {"owner_link": "parent"},
    {"strict": True, "owner_link": " "}, {"strict": True, "owner_link": 1},
])
def test_invalid_composition_options(options):
    field = {"id": "parts", "type": "node", **options}
    with pytest.raises(ConfigurationError, match="strict|owner_link"):
        load_classes([dict(id="node", parameters=[field])])


def test_nearest_binding_and_explicit_opt_in():
    registry = load_classes([dict(id="a"), dict(id="b", parent="a"), dict(id="c", parent="b")])
    engine = ProcessEngine(registry, load_objects([], registry))

    def bind(name, **options):
        return engine.add_template(load_template({"class": name, "states": [{"id": "ok", "initial": True}], **options}))

    with pytest.raises(ConfigurationError, match="applies_to_subclasses"):
        bind("a", applies_to_subclasses="true")
    base = bind("a", applies_to_subclasses=True)
    assert engine.template_for("c") is base
    middle = bind("b")
    assert engine.template_for("b") is middle
    assert engine.template_for("c") is None
    exact = bind("c")
    assert engine.template_for("c") is exact
