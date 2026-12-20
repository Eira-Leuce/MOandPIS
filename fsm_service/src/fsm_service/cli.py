"""Консоль процессов. В сценарии ## задаёт раздел, # — пояснение.
Команды: start <пользователь> <объект>, act <пользователь> <объект> <действие>,
JSON (включая updates и metadata), status <объект>, objects, users, log [json], help, quit.
"""
from __future__ import annotations
import argparse
import json
import os
from collections import Counter
from dataclasses import dataclass
from contextlib import closing, nullcontext
import sys
import time
from typing import TextIO

from .commands import _FIELDS, Action, CommandError, JsonLinesLog, MemoryLog, ProcessService, TeeLog, parse_command
from .config import load_system_dir
from .engine import ProcessEngine
from .errors import ConfigurationError

HELP = "\n".join(__doc__.splitlines()[1:])

def to_message(line: str) -> dict | str | None:
    """Строка консоли → сообщение для ProcessService (None — не команда процесса)."""
    if line.startswith("{"):
        return line
    kind, *args = line.split()
    kind = "action" if kind == "act" else kind
    if not (fields := _FIELDS.get(kind)):
        return None
    message = {"type": kind, **dict(zip(fields, args))}
    if len(args) > len(fields):
        message["extra"] = args[len(fields):]
    return message

def enable_windows_console() -> None:
    """UTF-8 и ANSI-цвета в консоли Windows (cmd, PowerShell)."""
    if os.name != "nt":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:
        pass

@dataclass
class Style:
    color: bool
    CODES = {"bold": "1", "dim": "2", "italic": "3", "red": "31", "green": "32", "yellow": "33",
             "blue": "34", "magenta": "35", "cyan": "36", "gray": "90"}

    def __call__(self, text: str, *styles: str) -> str:
        if not self.color or not styles:
            return text
        codes = ";".join(self.CODES[s] for s in styles)
        return f"\033[{codes}m{text}\033[0m"

RESULT_LOOK = {
    "accepted": ("✔", "ПРИНЯТО", "green"),
    "rejected": ("✘", "ОТКАЗ", "red"),
    "error": ("⚠", "ОШИБКА", "yellow"),
}

class Console:
    def __init__(self, engine, out, color, delay=0.0, step=False, typing=False):
        self.engine, self.out, self.s = engine, out, Style(color)
        self.delay, self.step, self.typing = delay, step, typing

    def print(self, text="", *styles, end="\n"):
        print(self.s(text, *styles), file=self.out, flush=True, end=end)

    def pause(self):
        if self.step and sys.stdin.isatty():
            self.print("  ⏎ Enter — дальше", "gray", end="")
            sys.stdin.readline()
        elif self.delay:
            time.sleep(self.delay)

    def state_title(self, obj, state):
        process = self.engine.process(obj)
        return process.template.state(state).title if process and state else ""

    def banner(self):
        e = self.engine
        for t in e.templates:
            self.print(f"{t.title or t.id}   шаблон {t.id}, классы {', '.join(t.class_ids)}", "bold")
        self.print(f"Классов {len(e.classes.classes)}, объектов {len(e.objects.objects)}, шаблонов {len(e.templates)}")

    def command(self, line: str) -> None:
        if line.startswith("{"):
            try:
                action = parse_command(line)
            except CommandError:
                action = None
            if isinstance(action, Action) and (action.updates is not None or action.metadata is not None):
                line = f"act {action.user} {action.object_id} {action.action}"
                line += "  [замеры]" if action.updates is not None else ""
                line += "  [метаданные]" if action.metadata is not None else ""
        if self.typing and self.s.color:
            for ch in "> " + line:
                self.print(ch, "cyan", end="")
                time.sleep(0.015)
            self.print()
        else:
            self.print("> " + line, "cyan")

    def result(self, entry):
        mark, word, color = RESULT_LOOK[entry["result"]]
        before, after = entry["state_before"], entry["state_after"]
        event = entry["kind"] == "event"
        obj = entry["target"] if event else entry["object"]
        prefix = (f"  ↳ событие #{entry['id']} (от #{entry['caused_by']}) "
                  f"{entry['event']}: {entry['source']} → {obj}  ") if event else ""
        head = prefix + self.s(f"{mark} {word}", color, "bold")
        if entry["result"] == "accepted":
            titles = [self.state_title(obj, state) for state in (before, after)]
            self.print(f"{head}  {before or '—'} → {after}   " + " → ".join(filter(None, titles)))
            for key, change in entry.get("changes", {}).items():
                values = (json.dumps(change[k], ensure_ascii=False) for k in ("before", "after"))
                self.print(f"    {key}: " + " → ".join(values), "gray")
            return
        self.print(f"{head}  {entry['reason']}")
        current = after or getattr(self.engine.process(obj), "state", None)
        title = self.state_title(obj, current)
        note = f"состояние не изменилось: {current}" if current else "процесс не запущен"
        self.print("    " + note + (f" ({title})" if title else ""), "gray")

    def objects(self):
        for obj in self.engine.objects.objects:
            default = "можно запустить" if self.engine.template_for(obj.class_id) else "без шаблона"
            self.print(f"{obj.id} ({obj.class_id})  {getattr(self.engine.process(obj.id), 'state', default)}")

    def users(self):
        if not self.engine.directory:
            return self.print("Справочник пользователей не задан")
        for user in self.engine.directory.users:
            self.print(f"{user.id}  {user.name}  {', '.join(sorted(user.roles))}")

    def status(self, object_id):
        obj = self.engine.objects.find(object_id)
        if not obj:
            return self.print(f"Неизвестный объект {object_id!r}", "red")
        cls = self.engine.classes.get(obj.class_id)
        self.print(f"{obj.id}  {cls.title} ({cls.id})", "bold")
        for name, value in obj.values.items():
            p = obj.parameter(name)
            bounds = [str(x) if x is not None else "" for x in p.bounds()]
            limits = f"[{'..'.join(bounds)}]" if any(bounds) else ""
            self.print(f"    {name} = {value if value is not None else '— не задано'}  {limits}  {p.title}")
        for link, targets in obj.links.items():
            self.print(f"    связь {link} → {', '.join(targets) or '— пусто'}")
        proc = self.engine.process(obj.id)
        if not proc:
            return self.print("Процесс не запущен")
        state = proc.template.state(proc.state)
        self.print(f"Состояние: {state.name} ({state.title})" + (" — конечное" if state.final else ""), "bold")
        self.print(f"Последнее действие: {proc.last_action or '— не было'}")
        for user in getattr(self.engine.directory, "users", ()):
            if actions := proc.available_events(user.id):
                self.print(f"    {user.id}: {', '.join(actions)}")

    def log(self, entries, as_json):
        for e in entries:
            if as_json:
                self.print(json.dumps(e, ensure_ascii=False))
                continue
            if e["kind"] == "event":
                label = f"{e['source']} → {e['target']}  событие {e['event']} от #{e['caused_by']}"
            else:
                cmd = e["command"]
                action = (cmd.get("action") or cmd.get("type")) if isinstance(cmd, dict) else cmd
                label = f"{e['user']}  {e['object']}  {action or cmd}"
            states = f"{e['state_before'] or '—'} → {e['state_after'] or '—'}"
            self.print(f"#{e['id']}  {label}  {e['result']}  {states}  {e['reason'] or ''}", RESULT_LOOK[e["result"]][2])

    def summary(self, entries, log_name):
        for kind, title in (("command", "Команд"), ("event", "Событий")):
            counts = Counter(e["result"] for e in entries if e["kind"] == kind)
            if counts or kind == "command":
                self.print(f"{title}: {counts.total()} (принято: {counts['accepted']}, "
                           f"отказов: {counts['rejected']}, ошибок: {counts['error']})")
        self.print(f"Журнал: {log_name}")

def run(engine: ProcessEngine, source: TextIO, out: TextIO, log: JsonLinesLog, echo: bool,
        console: Console | None = None) -> int:
    con = console or Console(engine, out, color=False)
    memory = MemoryLog()
    service = ProcessService(engine, TeeLog(log, memory), last_id=log.last_id)
    interactive = source is sys.stdin and sys.stdin.isatty()
    while True:
        if interactive:
            con.print("> ", "cyan", "bold", end="")
        raw = source.readline()
        if not raw:
            break
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            title = line.lstrip("#").strip()
            if line.startswith("##"):
                con.print("━━ " + title, "bold", "blue")
            elif echo:
                con.print("» " + title, "gray")
            continue
        if echo:
            con.command(line)
        words = line.split()
        if line in ("quit", "exit"):
            break
        message = to_message(line)
        if message is not None:
            command = service.send(message)
            for entry in (command, *service.last_events):
                con.result(entry)
        elif words[0] == "log":
            con.log(memory.entries, as_json=words[1:2] == ["json"])
        elif words[0] in ("objects", "users"):
            getattr(con, words[0])()
        elif words[0] == "status" and len(words) == 2:
            con.status(words[1])
        else:
            con.print(HELP)
            continue
        if echo:
            con.pause()
    con.summary(memory.entries, log.stream.name)
    return 0

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fsm_service", description="Исполнение процессов по конфигурации")
    parser.add_argument("config", help="каталог конфигурации: classes.yaml, objects.yaml, users.yaml, шаблон")
    parser.add_argument("--script", help="файл с командами (иначе — ввод с клавиатуры)")
    parser.add_argument("--log", default="log.jsonl", help="файл журнала JSONL (по умолчанию log.jsonl)")
    parser.add_argument("--append", action="store_true", help="дописывать журнал, а не перезаписывать")
    parser.add_argument("--delay", type=float, help="пауза в секундах (1.2 в консоли, 0 при выводе в файл)")
    parser.add_argument("--step", action="store_true", help="сценарий по шагам: следующая команда — по Enter")
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto", help="цветной вывод")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    enable_windows_console()
    tty = sys.stdout.isatty()
    color = args.color == "always" or (args.color == "auto" and tty and "NO_COLOR" not in os.environ)
    delay = args.delay if args.delay is not None else (1.2 if args.script and tty else 0.0)

    try:
        engine = load_system_dir(args.config)
    except ConfigurationError as exc:
        print(f"ошибка конфигурации: {exc}", file=sys.stderr)
        return 2
    console = Console(engine, sys.stdout, color=color, delay=delay, step=args.step,
                      typing=bool(args.script) and (delay > 0 or args.step))
    console.banner()
    try:
        source = open(args.script, encoding="utf-8") if args.script else nullcontext(sys.stdin)
        with source as src, closing(JsonLinesLog.open(args.log, append=args.append)) as log:
            return run(engine, src, sys.stdout, log, echo=bool(args.script) or not src.isatty(), console=console)
    except (OSError, ValueError) as exc:
        print(f"ошибка сценария или журнала: {exc}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
