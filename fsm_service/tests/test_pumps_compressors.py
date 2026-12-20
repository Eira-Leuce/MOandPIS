"""Вариант 3. Сверка пяти записей с учебным бланком приложения Ц."""
import json
from pathlib import Path

import pytest

from fsm_service import MemoryLog, ProcessService, load_system_dir
from fsm_service.cli import main

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "examples" / "pumps_compressors"


def journal(path):
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for entry in entries:
        del entry["time"]
    return entries


def test_five_cycles(tmp_path):
    log = tmp_path / "demo.jsonl"
    assert main([str(MODEL), "--script", str(MODEL / "demo.txt"), "--delay", "0", "--log", str(log)]) == 0
    rows = journal(log)
    assert rows == journal(ROOT / "docs" / "demo_pumps_compressors.jsonl")
    assert [r["id"] for r in rows] == list(range(1, 70))
    assert not any(r["result"] == "error" for r in rows)
    events = [r for r in rows if r["kind"] == "event"]
    assert len(events) == 30
    for event in events:
        cause = rows[event["caused_by"] - 1]
        assert cause["object"] == event["source"] and cause["id"] < event["id"]
        assert event["result"] == cause["result"] == "accepted"
    refused = [r for r in rows if r["result"] == "rejected"]
    assert [(r["object"], r["state_before"]) for r in refused] == [("К-2", "servicing"), ("Н-1", "checked")]
    assert "temperature_ok" in refused[1]["reason"]
    assert all(r["state_after"] == r["state_before"] and "changes" not in r for r in refused)

    def accepted(action):
        return [r for r in rows if r.get("command", {}).get("action") == action and r["result"] == "accepted"]

    starts = accepted("open")
    assert [(r["object"], r["changes"]["temperature"]["after"]) for r in starts] == [
        ("Н-1", 42), ("К-2", 64), ("Н-3", 38), ("Н-1", 64), ("К-2", 61)]
    assert [r["metadata"]["row"] for r in starts] == [1, 2, 3, 4, 5]
    assert starts[1]["metadata"]["planned"] == "2026-04-18"
    assert starts[1]["metadata"]["actual"] == "2026-04-19"
    assert [r["metadata"]["resolved"] for r in accepted("handover")] == [
        None, "2026-04-21", None, "2026-10-11", None]
    assert accepted("handover")[1]["metadata"]["executors"] == ["morozov", "ilyin"]
    assert [r["changes"] for r in accepted("repair") + accepted("recheck")] == [
        {"insulation": {"before": 2.1, "after": 18.5}},
        {"vibration": {"before": 6.4, "after": 2.1}},
        {"temperature": {"before": 64, "after": 44}}]
    assert [(r["object"], r["user"], r["state_after"]) for r in accepted("release")] == [
        (r["object"], "egorov", "operating") for r in starts]


@pytest.mark.parametrize("unit,limit", [("Н-1", 60), ("К-2", 80)])
def test_roles_limits_and_rollback(unit, limit):
    engine = load_system_dir(MODEL)
    service = ProcessService(engine, MemoryLog())
    motor, bearing = engine.objects.get(unit).linked_ids("components")
    for obj, user in [(unit, "morozov"), (motor, "ilyin"), (bearing, "morozov")]:
        assert engine.start(user, obj).accepted

    def act(obj, action, user="morozov", **updates):
        command = dict(type="action", object=obj, user=user, action=action)
        if updates:
            command["updates"] = updates
        return service.send(command)["result"]

    assert act(unit, "open", temperature=limit + 1) == "accepted"
    assert act(motor, "inspect", insulation=5) == "rejected"
    assert act(motor, "inspect", "ilyin", insulation=4.9) == "accepted"
    assert act(motor, "repair", "ilyin", insulation=4) == "rejected"
    assert engine.objects.get(motor).get_value("insulation") == 4.9
    assert act(motor, "repair", "ilyin", insulation=5) == "accepted"
    assert act(bearing, "inspect", vibration=4.5) == "accepted"
    assert act(unit, "handover") == "rejected"
    assert act(unit, "recheck", temperature=limit + 2) == "rejected"
    assert engine.objects.get(unit).get_value("temperature") == limit + 1
    assert act(unit, "recheck", temperature=limit) == "accepted"
    assert act(unit, "handover") == "accepted"
    assert act(unit, "release") == "rejected"
    assert act(unit, "release", "egorov") == "accepted"
    assert all(engine.process(node).state == "idle" for node in (motor, bearing))



def test_rework_demo(tmp_path):
    log = tmp_path / "rework.jsonl"
    assert main([str(MODEL), "--script", str(MODEL / "rework.txt"), "--delay", "0", "--log", str(log)]) == 0
    rows = journal(log)
    assert rows == journal(ROOT / "docs" / "demo_rework.jsonl")
    assert [r["id"] for r in rows if r["result"] != "accepted"] == [21, 22]
    assert [r["caused_by"] for r in rows[4:7]] == [4, 5, 5]
    assert rows[13]["metadata"]["reason"] == "Повторить измерения после центровки"
    assert [r["state_after"] for r in rows[14:16]] == ["inspection", "inspection"]
    assert rows[22]["changes"]["temperature"] == {"before": 44, "after": 43}
    assert [r["state_after"] for r in rows[-3:]] == ["operating", "idle", "idle"]


@pytest.mark.parametrize("node,actor,field,good,bad", [
    ("ЭД-41", "ilyin", "insulation", 5, 2.1), ("ПУ-01", "morozov", "vibration", 4.5, 6.4),
])
def test_fault_and_rework(node, actor, field, good, bad):
    engine = load_system_dir(MODEL)
    service = ProcessService(engine, MemoryLog())
    assert engine.template_for("pump") is engine.template_for("compressor") is engine.template_for("unit")
    assert engine.objects.get(node).linked_ids("owner") == ["Н-1"]

    def act(obj, user, action, **values):
        return service.send(dict(type="action", user=user, object=obj, action=action, updates=values))["result"]

    assert engine.start(actor, node).accepted
    assert act(node, actor, "report_fault", **{field: bad}) == "rejected"
    other, user, reading = ("ПУ-01", "morozov", {"vibration": 2}) if actor == "ilyin" else (
        "ЭД-41", "ilyin", {"insulation": 15})
    assert engine.start(user, other).accepted
    assert engine.start("morozov", "Н-1").accepted
    for value in (None, good):
        assert act(node, actor, "report_fault", **{field: value}) == "rejected"
        assert not service.last_events and engine.objects.get(node).get_value(field) is None
    assert act(node, actor, "report_fault", **{field: bad}) == "accepted"
    assert engine.process("Н-1").state == "revising"
    assert engine.process(other).state == "inspection"
    assert act(node, actor, "repair", **{field: bad}) == "rejected"
    assert engine.process(node).state == "repair_required"
    assert act(node, actor, "repair", **{field: good}) == "accepted"
    assert act(other, user, "inspect", **reading) == "accepted"
    assert act("Н-1", "morozov", "recheck", temperature=42) == "accepted"
    assert act("Н-1", "morozov", "handover") == "accepted"
    assert act("Н-1", "morozov", "return_for_rework") == "rejected"
    assert not service.last_events
    assert act("Н-1", "egorov", "return_for_rework") == "accepted"
    assert act("Н-1", "egorov", "release") == "rejected"
    assert all(engine.process(n).state == "inspection" for n in (node, other))
