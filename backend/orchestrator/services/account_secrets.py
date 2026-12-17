"""Local sign-in accounts. Passwords come from the environment or a generated file, never from source."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from ..config import BASE_DIR

CREDENTIALS_FILE = BASE_DIR / ".vcloudheal_credentials"

ROLE_META = {
    "admin": {"full_name": "Cloud Admin", "email": "admin@localhost"},
    "operator": {"full_name": "NOC Operator", "email": "operator@localhost"},
    "viewer": {"full_name": "Lab Evaluator", "email": "viewer@localhost"},
}

CURRENT_ACCOUNTS: list[dict[str, str]] = []


def _parse(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        found[key.strip().lower()] = val.strip()
    return found


def _write(passwords: dict[str, str]) -> None:
    body = "\n".join(f"{role}={passwords[role]}" for role in ROLE_META) + "\n"
    CREDENTIALS_FILE.write_text(body, encoding="utf-8")


def _publish(passwords: dict[str, str]) -> None:
    CURRENT_ACCOUNTS.clear()
    CURRENT_ACCOUNTS.extend(
        {
            "username": role,
            "password": passwords[role],
            "role": role,
            "full_name": meta["full_name"],
            "email": meta["email"],
        }
        for role, meta in ROLE_META.items()
    )


def resolve_account_passwords() -> dict[str, str]:
    """Environment variables win. Otherwise reuse or create `.vcloudheal_credentials`."""
    env_map = {
        "admin": os.getenv("VCLOUDHEAL_ADMIN_PASSWORD", "").strip(),
        "operator": os.getenv("VCLOUDHEAL_OPERATOR_PASSWORD", "").strip(),
        "viewer": os.getenv("VCLOUDHEAL_VIEWER_PASSWORD", "").strip(),
    }
    if all(env_map.values()):
        _publish(env_map)
        return env_map

    if CREDENTIALS_FILE.exists():
        loaded = _parse(CREDENTIALS_FILE)
        if all(loaded.get(role) for role in ROLE_META):
            _publish(loaded)
            return {role: loaded[role] for role in ROLE_META}

    generated = {role: secrets.token_urlsafe(12) for role in ROLE_META}
    _write(generated)
    _publish(generated)
    return generated
