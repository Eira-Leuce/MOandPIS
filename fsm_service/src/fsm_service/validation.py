"""Общие проверки и чтение конфигурации."""
from pathlib import Path
import yaml
from .errors import ConfigurationError

def require(condition, message: str) -> None:
    if not condition:
        raise ConfigurationError(message)

def read_yaml(path):
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))

def identified(items, kind):
    for item in items or ():
        require("id" in item, f"у {kind} нет id: {item}")
        yield item
