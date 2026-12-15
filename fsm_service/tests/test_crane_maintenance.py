import json
from pathlib import Path

import pytest

from fsm_service import MemoryLog, ProcessService, load_system_dir
from fsm_service.cli import main


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "crane_maintenance"

# Наработка, канат, тормоз, ОНК и подпись сдавшего — из пяти строк журнала.
JOURNAL = [
    ("2026-02-16", "ТО-1", "3104", 6120, 1, 22, 2.1, "sokolov"),
    ("2026-05-08", "Сезонное обслуживание (СО)", "4189", 2940, 1, 58, 2.8, "sokolov"),
    ("2026-07-24", "ТО-2", "3104", 6510, 2, 34, 7.2, "sokolov"),
    ("2026-09-15", "Неплановый ремонт", "1052", 8300, 6, 25, 3.1, "kuzmin"),
    ("2026-11-19", "ТО-2", "4189", 3380, 1, 15, 3.0, "kuzmin"),
]
NODES = {
    "3104": ("brake-t14", "limiter-on07"),
    "4189": ("brake-t29", "limiter-on12"),
    "1052": ("brake-t09", "limiter-on03"),
}


def action(entry):
    return entry.get("command", {}).get("action")


def test_five_journal_rows_and_causal_events_through_cli(tmp_path, capsys):
    journal = tmp_path / "cranes.jsonl"
    assert main([str(EXAMPLE), "--script", str(EXAMPLE / "demo.txt"), "--log", str(journal), "--delay", "0"]) == 0
    capsys.readouterr()
    entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert [entry["id"] for entry in entries] == list(range(1, 70))
    assert not [entry for entry in entries if entry["result"] == "error"]
    rejected = [entry for entry in entries if entry["result"] == "rejected"]
    assert [(entry["object"], action(entry)) for entry in rejected] == [
        ("crane-4189", "release"),
        ("crane-1052", "handover"),
    ]
    assert all(entry["state_before"] == entry["state_after"] and "changes" not in entry for entry in rejected)
    assert "rope_ok" in rejected[-1]["reason"]

    events = [entry for entry in entries if entry["kind"] == "event"]
    assert len(events) == 30
    assert all(entry["result"] == "accepted" for entry in events)
    records = {entry["id"]: entry for entry in entries}
    for event in events:
        cause = records[event["caused_by"]]
        assert cause["kind"] == "command" and cause["result"] == "accepted"
        assert cause["id"] < event["id"] and cause["object"] == event["source"]
    assert all(not any(event["caused_by"] == entry["id"] for event in events) for entry in rejected)

    opens = [i for i, entry in enumerate(entries) if action(entry) == "open"]
    assert len(opens) == len(JOURNAL)
    for begin, end, row in zip(opens, opens[1:] + [len(entries)], JOURNAL):
        date, work_type, serial, hours, rope, wear, trigger_error, mechanic = row
        cycle = entries[begin:end]
        opening = cycle[0]
        crane = f"crane-{serial}"
        brake, limiter = NODES[serial]
        assert (opening["object"], opening["user"]) == (crane, mechanic)
        assert opening["metadata"] == {"journal_date": date, "work_type": work_type}
        assert opening["command"]["updates"] == {"operating_hours": hours, "rope_breaks": rope}
        assert opening["changes"]["operating_hours"]["after"] == hours
        assert (opening["state_before"], opening["state_after"]) == ("operating", "servicing")
        for node, name, measurement in [(brake, "lining_wear", wear), (limiter, "trigger_error", trigger_error)]:
            inspect, = [entry for entry in cycle if action(entry) == "inspect" and entry["object"] == node]
            assert inspect["user"] == mechanic and inspect["command"]["updates"] == {name: measurement}
            assert inspect["changes"][name]["after"] == measurement

        handover, = [entry for entry in cycle if action(entry) == "handover" and entry["result"] == "accepted"]
        release, = [entry for entry in cycle if action(entry) == "release" and entry["result"] == "accepted"]
        assert handover["user"] == mechanic
        assert all(handover["metadata"][key] for key in ("findings", "measures"))
        assert (release["user"], release["state_before"], release["state_after"]) == (
            "volkov", "awaiting_acceptance", "operating"
        )
        cycle_events = [entry for entry in cycle if entry["kind"] == "event"]
        opened, ready, closed = [[event for event in cycle_events if event["event"] == kind]
                                for kind in ("maintenance_opened", "component_ready", "maintenance_closed")]
        assert [(e["target"], e["state_before"], e["state_after"], e["caused_by"]) for e in opened] == [
            (brake, "idle", "inspection", opening["id"]),
            (limiter, "idle", "inspection", opening["id"]),
        ]
        assert [(e["target"], e["state_before"], e["state_after"], e["caused_by"]) for e in closed] == [
            (brake, "ready", "idle", release["id"]),
            (limiter, "ready", "idle", release["id"]),
        ]
        assert {e["source"] for e in ready} == {brake, limiter}
        assert [e["state_after"] for e in ready] == ["servicing", "ready_for_handover"]

    repairs = [entry for entry in entries if action(entry) in ("repair", "repair_rope")]
    assert [(r["object"], r["user"], r["changes"]) for r in repairs] == [
        ("brake-t29", "sokolov", {"lining_wear": {"before": 58, "after": 0}}),
        ("limiter-on07", "calibrator", {"trigger_error": {"before": 7.2, "after": 2.4}}),
        ("crane-1052", "kuzmin", {"rope_breaks": {"before": 6, "after": 0}}),
    ]


def started_crane(serial, *, start_limiter=True):
    engine, audit = load_system_dir(EXAMPLE), MemoryLog()
    service = ProcessService(engine, audit)
    brake, limiter = NODES[serial]
    ids = [f"crane-{serial}", brake]
    if start_limiter:
        ids.append(limiter)
    for oid in ids:
        assert service.send({"type": "start", "user": "sokolov", "object": oid})["result"] == "accepted"
    return engine, service


def perform(service, object_id, name, updates=None, user="sokolov"):
    command = {"type": "action", "object": object_id, "action": name, "user": user}
    if updates is not None:
        command["updates"] = updates
    return service.send(command)


@pytest.mark.parametrize(("serial", "verdict"), [("3104", "accepted"), ("4189", "rejected")])
def test_shared_template_applies_each_subtype_own_rope_limit(serial, verdict):
    engine, service = started_crane(serial)
    assert engine.template_for("rail_crane") is engine.template_for("mobile_crane")
    assert engine.template_for("crane") is None
    oid = f"crane-{serial}"
    brake, limiter = NODES[serial]
    assert engine.objects.get(oid).get_value("brake") == [brake]
    assert engine.objects.get(oid).get_value("limiter") == [limiter]
    assert perform(service, oid, "open", {"operating_hours": 100, "rope_breaks": 4})["result"] == "accepted"
    assert perform(service, brake, "inspect", {"lining_wear": 50})["result"] == "accepted"
    assert perform(service, limiter, "inspect", {"trigger_error": 5})["result"] == "accepted"
    assert perform(service, oid, "handover")["result"] == verdict


def test_open_requires_both_node_processes_before_committing_readings():
    engine, service = started_crane("3104", start_limiter=False)
    result = perform(service, "crane-3104", "open", {"operating_hours": 6120, "rope_breaks": 1})
    assert result["result"] == "rejected" and "components_idle" in result["reason"]
    assert result["state_before"] == result["state_after"] == "operating"
    assert engine.objects.get("crane-3104").get_value("operating_hours") is None
    assert engine.process("brake-t14").state == "idle"
    assert service.last_events == []


def test_missing_numeric_readings_do_not_count_as_inspection_or_defect():
    engine, service = started_crane("3104")
    crane, brake, limiter = "crane-3104", "brake-t14", "limiter-on07"
    denied = perform(service, crane, "open", {"operating_hours": 6120, "rope_breaks": None})
    assert denied["result"] == "rejected" and "rope_measured" in denied["reason"]
    assert engine.objects.get(crane).get_value("operating_hours") is None
    assert service.last_events == []

    assert perform(service, crane, "open", {"operating_hours": 6120, "rope_breaks": 0})["result"] == "accepted"
    for node, name in [(brake, "lining_wear"), (limiter, "trigger_error")]:
        denied = perform(service, node, "inspect", {name: None})
        assert denied["result"] == "rejected" and "reading_present" in denied["reason"]
        assert denied["state_before"] == denied["state_after"] == "inspection"
        assert service.last_events == []


def test_limiter_repair_requires_calibrator_and_a_passing_measurement():
    engine, service = started_crane("3104")
    crane, limiter = "crane-3104", "limiter-on07"
    assert perform(service, crane, "open", {"operating_hours": 6510, "rope_breaks": 2})["result"] == "accepted"
    assert perform(service, "brake-t14", "inspect", {"lining_wear": 34})["result"] == "accepted"
    assert perform(service, limiter, "inspect", {"trigger_error": 7.2})["state_after"] == "repair_required"

    for user, value in [("sokolov", 2.4), ("calibrator", 5.1)]:
        denied = perform(service, limiter, "repair", {"trigger_error": value}, user=user)
        assert denied["result"] == "rejected" and "changes" not in denied
        assert engine.process(limiter).state == "repair_required"
        assert engine.objects.get(limiter).get_value("trigger_error") == 7.2
        assert service.last_events == []
        assert engine.process(crane).state == "servicing"

    repaired = perform(service, limiter, "repair", {"trigger_error": 2.4}, user="calibrator")
    assert repaired["changes"] == {"trigger_error": {"before": 7.2, "after": 2.4}}
    assert engine.process(crane).state == "ready_for_handover"
