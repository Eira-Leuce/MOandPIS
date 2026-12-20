"""Справочник ролей и пользователей для запуска и выполнения действий."""
from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .validation import require, read_yaml, identified

@dataclass(frozen=True)
class Role:
    id: str
    title: str = ""

@dataclass(frozen=True)
class User:
    id: str
    name: str
    roles: frozenset[str]
    def has_any_role(self, roles: Iterable[str]) -> bool:
        return not self.roles.isdisjoint(roles)

class Directory:
    """Роли и пользователи. Пополняется динамически."""
    def __init__(self) -> None:
        self._roles: dict[str, Role] = {}
        self._users: dict[str, User] = {}

    def add_role(self, role_id: str, title: str = "") -> Role:
        require(role_id, "идентификатор роли не может быть пустым")
        require(role_id not in self._roles, f"роль {role_id!r} уже существует")
        role = Role(role_id, title)
        self._roles[role_id] = role
        return role

    def add_user(self, user_id: str, name: str, roles: Iterable[str]) -> User:
        require(user_id, "идентификатор пользователя не может быть пустым")
        require(user_id not in self._users, f"пользователь {user_id!r} уже существует")
        roles = frozenset(roles)
        require(roles, f"у пользователя {user_id!r} должна быть хотя бы одна роль")
        self.check_roles(roles, f"пользователь {user_id!r}")
        user = User(user_id, name, roles)
        self._users[user_id] = user
        return user

    def check_roles(self, roles: Iterable[str], where: str) -> None:
        unknown = sorted(set(roles) - self._roles.keys())
        require(not unknown, f"{where}: неизвестные роли {unknown}")

    def user(self, user_id: str | None) -> User | None:
        return self._users.get(user_id) if user_id is not None else None

    def role(self, role_id: str) -> Role | None:
        return self._roles.get(role_id)

    @property
    def roles(self) -> tuple[Role, ...]:
        return tuple(self._roles.values())

    @property
    def users(self) -> tuple[User, ...]:
        return tuple(self._users.values())

def load_directory(data: Mapping[str, Any]) -> Directory:
    directory = Directory()
    for r in identified(data.get("roles"), "роли"):
        directory.add_role(r["id"], r.get("title", ""))
    for u in identified(data.get("users"), "пользователя"):
        directory.add_user(u["id"], u.get("name", u["id"]), u.get("roles") or [])
    return directory

def load_directory_yaml(path: str | Path) -> Directory:
    return load_directory(read_yaml(path))
