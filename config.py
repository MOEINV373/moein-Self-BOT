"""Load and validate configuration from the environment or a .env file.

Validation is aggregated: one call reports every problem, so a misconfigured
deployment is fixed in one pass rather than one restart per mistake.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

log = logging.getLogger(__name__)

REQUIRED_STRING_FIELDS = ("API_ID", "API_HASH", "ADMIN_USER_ID", "WORKER_URL", "BEARER_TOKEN")

OPTIONAL_INT_FIELDS = {
    "MIN_TYPING_DELAY": 3,
    "MAX_TYPING_DELAY": 7,
    "COOLDOWN_SECONDS": 30,
    "MAX_CONCURRENT": 5,
}

# Precedence: the environment first, the .env file second. The ordering is a
# security property, not a convenience. Under systemd, EnvironmentFile= fills
# the environment before main() runs, and the app directory is the unit's one
# writable path, so a .env sitting there is writable by the very process it
# configures. File-first would let that process rewrite the credentials it runs
# on and have them take effect at the next restart.
#
# Environment-first therefore means a .env in the writable tree cannot influence
# a service whose environment supplies every key. That is deliberately narrower
# than "cannot influence a running service at all": _clean below treats a blank
# or whitespace-only environment value as unset, so a key that is blank in
# EnvironmentFile= still falls through to the file. A deployment in that state
# is not one the installer will start -- it refuses to start a seeded, unedited
# file -- so the gap is not reachable in practice, but the code does not close
# it and this comment will not pretend otherwise.
#
# interpolate=False stays, and its guarantee is deliberately narrower than "the
# environment can never win", which is now false by design. What it guarantees
# is that a dollar-brace reference does not resolve *from the file*:
# python-dotenv otherwise seeds its expansion table from os.environ, so a
# BEARER_TOKEN line holding a shell-style reference would quietly become
# whatever the shell happened to export. If the same key is also exported, the
# export wins on precedence, not through interpolation.
ALL_CONFIG_KEYS = (
    REQUIRED_STRING_FIELDS
    + tuple(OPTIONAL_INT_FIELDS)
    + ("SESSION_NAME", "TELEGRAM_STRING_SESSION")
)


def _missing_file_hint(dotenv_path: str | Path) -> str:
    """The one bullet that explains an absent .env.

    A missing file used to be its own error. That stopped being true once the
    environment became a source: on a systemd host the file is absent by design
    and every value arrives through EnvironmentFile= instead. So the hint is
    worth a bullet only when the file's absence actually costs a value, and it
    is emitted once rather than per key.
    """
    return (
        f"{dotenv_path} does not exist. Copy .env.example to {dotenv_path} "
        "and fill it in, or set the variables in the environment."
    )


class ConfigError(Exception):
    """Raised when configuration is missing or invalid. Never carries a secret value."""


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    admin_user_id: int
    worker_url: str
    bearer_token: str
    min_typing_delay: int = 3
    max_typing_delay: int = 7
    cooldown_seconds: int = 30
    max_concurrent: int = 5
    session_name: str = "secretary"
    # A serialized Pyrogram session, used instead of a .session file on disk.
    # Empty means "use the file", which is the only option on a host with
    # persistent storage. See main.run for how the two are chosen.
    telegram_string_session: str = ""


def _clean(raw: str | None) -> str:
    return raw.strip() if raw else ""


def _resolved_values(dotenv_path: str | Path) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """Return (file values, environment values) for every key load_config reads.

    The file is optional. A systemd deployment supplies every key through
    EnvironmentFile= and need not have a .env beside main.py at all, so its
    absence is not by itself an error.

    The two sources are returned separately rather than merged here because the
    precedence rule is applied per key in load_config, and the environment must
    win wherever the two disagree. Merging eagerly is exactly how that rule
    gets lost.
    """
    path = Path(dotenv_path)
    file_values: dict[str, str | None] = {}
    if path.exists():
        file_values = dict(dotenv_values(dotenv_path=path, interpolate=False))

    env_values = {name: os.environ.get(name) for name in ALL_CONFIG_KEYS}
    return file_values, env_values


def load_config(dotenv_path: str | Path = ".env") -> Config:
    """Load configuration, raising ConfigError on any problem.

    Precedence: a key exported in the environment wins; a key the environment
    does not define is taken from the .env file; a key in neither is reported
    missing. Under systemd the environment is complete and authoritative, so
    the file is consulted only for a key the environment leaves blank; locally
    the environment is empty and the file supplies everything.

    The file is still read with interpolate=False, which guarantees a shell
    reference in the file stays literal rather than resolving against the
    process environment. A literal reference is not a valid value for any
    numeric key, so validation rejects it instead of the config silently
    carrying one.
    """
    file_values, env_values = _resolved_values(dotenv_path)
    file_absent = not file_values

    def pick(name: str) -> str:
        from_env = _clean(env_values.get(name))
        if from_env:
            return from_env
        return _clean(file_values.get(name))

    problems: list[str] = []
    values: dict[str, str] = {}

    for name in REQUIRED_STRING_FIELDS:
        value = pick(name)
        if not value:
            problems.append(f"{name} is missing or empty")
        values[name] = value

    # A missing file only explains the bullets above if the environment did not
    # cover them. An env-only deployment is the supported systemd case and has
    # nothing to explain, so appending the hint here unconditionally would fail
    # a perfectly complete configuration with a complaint about a file that is
    # not supposed to exist.
    if file_absent and any(not values[name] for name in REQUIRED_STRING_FIELDS):
        problems.append(_missing_file_hint(dotenv_path))

    numbers: dict[str, int] = {}
    unparsed: set[str] = set()
    for name, default in OPTIONAL_INT_FIELDS.items():
        raw = pick(name)
        if not raw:
            numbers[name] = default
            continue
        try:
            numbers[name] = int(raw)
        except ValueError:
            problems.append(f"{name} must be an integer")
            numbers[name] = default
            unparsed.add(name)

    for name in ("API_ID", "ADMIN_USER_ID"):
        if values[name]:
            try:
                int(values[name])
            except ValueError:
                problems.append(f"{name} must be an integer")

    # Only compare the delays when both actually parsed. A field that failed
    # to parse is sitting on its default here, and comparing a default against
    # a real value manufactures a second, misleading bullet about a deployment
    # that only has one real fault.
    if not unparsed & {"MIN_TYPING_DELAY", "MAX_TYPING_DELAY"}:
        if numbers["MIN_TYPING_DELAY"] > numbers["MAX_TYPING_DELAY"]:
            problems.append("MIN_TYPING_DELAY must not exceed MAX_TYPING_DELAY")

    for name in ("COOLDOWN_SECONDS", "MAX_CONCURRENT"):
        if numbers[name] <= 0:
            problems.append(f"{name} must be greater than zero")

    if problems:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(problems))

    log.debug("configuration loaded (file present: %s)", not file_absent)
    return Config(
        api_id=int(values["API_ID"]),
        api_hash=values["API_HASH"],
        admin_user_id=int(values["ADMIN_USER_ID"]),
        worker_url=values["WORKER_URL"],
        bearer_token=values["BEARER_TOKEN"],
        min_typing_delay=numbers["MIN_TYPING_DELAY"],
        max_typing_delay=numbers["MAX_TYPING_DELAY"],
        cooldown_seconds=numbers["COOLDOWN_SECONDS"],
        max_concurrent=numbers["MAX_CONCURRENT"],
        session_name=pick("SESSION_NAME") or "secretary",
        telegram_string_session=pick("TELEGRAM_STRING_SESSION"),
    )
