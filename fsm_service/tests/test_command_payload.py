import io
import json

import pytest

from fsm_service import CommandError, JsonLinesLog, ProcessService, parse_command
from fsm_service.cli import main
from fsm_service.engine import CommandResult

from conftest import SPEC


SUBMIT = {"type": "action", "user": "ivanov", "object": "drw-1", "action": "submit"}


@pytest.mark.parametrize(("field", "payload"), [
    ("updates", None),
    ("updates", {"": 4}),
    ("updates", {"reading": [1]}),
    ("updates", {"reading": float("inf")}),
    ("metadata", []),
    ("metadata", {"doc": {"": 3}}),
    ("metadata", {"doc": [float("nan")]}),
])
def test_invalid_action_payload(field, payload):
    with pytest.raises(CommandError, match=field):
        parse_command({**SUBMIT, field: payload})


@pytest.mark.parametrize("field", ["updates", "metadata"])
def test_payload_is_only_for_actions(field):
    with pytest.raises(CommandError, match="лишние поля"):
        parse_command({"type": "start", "user": "ivanov", "object": "drw-1", field: {}})


def test_nonfinite_command_is_audited_as_valid_json(spec):
    raw = json.dumps({**SUBMIT, "updates": {"reading": float("inf")}})
    stream = io.StringIO()
    entry = ProcessService(spec.engine, JsonLinesLog(stream)).send(raw)
    assert entry["result"] == "error"
    assert json.loads(stream.getvalue()) == entry
    assert entry["command"] == raw
    assert "changes" not in entry


def test_only_committed_measurement_deltas_are_reported(spec, monkeypatch):
    received = []

    def apply(user, obj, action, *, updates):
        received.append(updates)
        return CommandResult("accepted", user, obj, "preparation", "normcontrol",
                             changes={"reading": {"before": None, "after": 2.5}})

    monkeypatch.setattr(spec.engine, "act", apply)
    payload = {**SUBMIT, "updates": {"reading": 2.5}, "metadata": {"source": ["журнал"]}}
    entry = spec.service.send(payload)
    assert received == [{"reading": 2.5}]
    assert entry["changes"] == {"reading": {"before": None, "after": 2.5}}
    assert entry["metadata"] == {"source": ["журнал"]}
    payload["metadata"]["source"].append("исправление")
    assert entry["metadata"] == {"source": ["журнал"]}
    assert entry["command"]["metadata"] == entry["metadata"]


def test_cli_runs_action_json_and_keeps_metadata(tmp_path, capsys):
    script = tmp_path / "commands.txt"
    path = tmp_path / "audit.jsonl"
    message = {**SUBMIT, "metadata": {"date": "2026-02-16", "notes": ["Осмотр", "Смазка"]}}
    script.write_text("start ivanov drw-1\n" + json.dumps(message, ensure_ascii=False) + "\n", encoding="utf-8")
    assert main([str(SPEC), "--script", str(script), "--log", str(path)]) == 0
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert entries[1]["result"] == "accepted"
    assert entries[1]["metadata"] == message["metadata"]
    assert entries[1]["command"] == message
    assert "changes" not in entries[1]
    assert "metadata" not in entries[0]
    assert "> act ivanov drw-1 submit  [метаданные]" in capsys.readouterr().out
