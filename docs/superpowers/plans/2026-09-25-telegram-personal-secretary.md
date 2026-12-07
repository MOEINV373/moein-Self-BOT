# Telegram Personal Secretary Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a private AI Telegram secretary: a Pyrogram userbot on an Ubuntu VPS that answers incoming DMs, with a Cloudflare Worker holding the Gemini API key and per-user KV conversation history.

**Architecture:** Two deployable units joined by one authenticated HTTP endpoint. The Python side (`main.py`, `ai_client.py`, `state.py`, `config.py`) reads DMs, applies a pure decision predicate, and posts to the Worker. The Worker authenticates, rate-limits, loads KV history, calls Gemini with a fallback model chain, and stores history back. Python never holds a Gemini key; the Worker never holds Telegram credentials.

**Tech Stack:** Python 3.10+ with `pyrofork` (Pyrogram 2.0 fork), `httpx`, `python-dotenv`; Cloudflare Workers in plain JavaScript (modules format, no build step) with Wrangler v4, KV, and Google Gemini `generateContent`; systemd on Ubuntu 22.04+; `pytest` + `pytest-asyncio` for tests.

**Spec:** `docs/superpowers/specs/2026-09-25-telegram-personal-secretary-design.md`

---

## Global Constraints

These apply to every task. Copy these values verbatim.

- **Target platform for the bot:** Ubuntu 22.04+ VPS, Python 3.10+, run under systemd. Code is authored on any platform; it targets Linux.
- **Pyrogram package name is `pyrofork`**, but every import is `from pyrogram import ...` — pyrofork is a drop-in fork with an identical import name. Never write `import pyrofork`.
- **Gemini is the only LLM.** No OpenAI, no Anthropic, no provider abstraction, no runtime provider selection.
- **Module layout is fixed at four Python modules:** `config.py`, `state.py`, `ai_client.py`, `main.py`. Do not add a fifth.
- **`should_reply(message, state, now) -> Decision` is pure.** It takes no side effects, performs no I/O, and never mutates `state`. Tests must be able to call it with no Telegram session and no `API_ID`.
- **Cooldown is a two-call contract:** `allow_reply(user_id, now)` checks and has NO side effects; `record_reply(user_id, now)` commits. Never collapse them into one call.
- **`enabled` and `blacklist` persist to `state.json` via atomic write** (temp file in the same directory, then `os.replace`). Cooldowns are in-memory only and are never persisted.
- **The admin is never auto-replied to.** `ADMIN_USER_ID` is excluded by the decision predicate, and admin commands are handled by a separate earlier-registered handler that never calls the predicate.
- **Message text is never logged.** Neither on the Python side nor in the Worker.
- **`API_HASH` and `BEARER_TOKEN` are never logged and never echoed in error responses.** No exception anywhere may interpolate a secret into a message.
- **The LLM call and the typing delay run concurrently, never sequentially.** This is load-bearing for both latency and the illusion of typing.
- **Typing delay is `random.uniform(3, 7)` by default, refresh interval jittered `random.uniform(3.5, 4.5)`, default cooldown 30s, default concurrency cap 5.**
- **No `print()`.** Standard `logging` to stdout, which systemd captures into the journal.
- **Blocking HTTP in a Pyrogram handler is forbidden.** All outbound HTTP is `httpx.AsyncClient`.
- **Async test support:** any test touching `async def` needs `@pytest.mark.asyncio` and the pytest-asyncio plugin. The `asyncio_mode` setting is `auto` in `pyproject.toml`, so the marker is optional but harmless.
- **Commit message style:** Conventional Commits (`feat:`, `test:`, `docs:`, `chore:`, `fix:`). Every commit ends with the Co-Authored-By trailer.
- **Every commit ends with this exact trailer:**
  ```
  Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>
  ```

### Dependency versions (pin these exactly)

Runtime, `requirements.txt`:
```
pyrofork>=2.3.6
httpx>=0.27.0
python-dotenv>=1.0.1
```

Dev, `requirements-dev.txt`:
```
-r requirements.txt
pytest>=8.0.0
pytest-asyncio>=1.0,<2
```

Node, `worker/package.json`: `wrangler` `^4.118.0` as the only devDependency. No runtime dependencies — the Worker uses only built-in `fetch`.

---

## File Structure

Every file this plan creates, and its single responsibility:

| File | Responsibility |
|---|---|
| `pyproject.toml` | pytest + asyncio config only. No build system, no packaging. |
| `requirements.txt` | Runtime Python dependencies. |
| `requirements-dev.txt` | Dev dependencies, includes `-r requirements.txt`. |
| `.env.example` | Template for the VPS `.env`. Every variable, documented, no real values. |
| `.gitignore` | Excludes `.env`, `*.session`, `state.json`, `.venv`, `node_modules`, `.wrangler`, caches. |
| `config.py` | Load `.env`, validate, expose frozen `Config`. Aggregated error naming every bad variable. |
| `state.py` | `enabled` flag, blacklist, per-user cooldowns, in-flight counter. Atomic JSON persistence. |
| `ai_client.py` | Async HTTP to the Worker. Retry policy, `WorkerError` kinds. The only place a network call happens. |
| `main.py` | Pyrogram wiring: two handlers, `Decision`, `should_reply`, typing indicator, lifecycle. |
| `worker/src/worker.js` | Bearer auth, KV rate limit, KV history read/write, Gemini fallback chain. |
| `worker/wrangler.toml` | Worker name, entrypoint, KV binding, vars. |
| `worker/package.json` | `wrangler` devDependency, `deploy` and `dev` scripts. |
| `worker/README.md` | Wrangler deploy steps, secret setup, KV namespace creation. |
| `deploy/secretary.service` | systemd unit with hardening. |
| `deploy/install.sh` | Installs unit, sets `.env` perms, enables service. |
| `tests/conftest.py` | Shared fixtures: `state`, `cfg`, `make_message`. |
| `tests/test_state.py` | Persistence, corrupt-file fallback, blacklist idempotence, cooldown expiry and pruning. |
| `tests/test_decisions.py` | Full `should_reply` truth table. |
| `tests/test_ratelimit.py` | The two-call cooldown contract. |
| `tests/test_ai_client.py` | Retry counts, backoff, no-retry on 401, empty-reply handling, error kinds. |
| `tests/test_typing.py` | Typing indicator refresh cadence and termination. |
| `worker/smoke.py` | Manual tool: POST a sample payload to the deployed Worker, print the reply. Not part of the automated suite. |
| `README.md` | Ubuntu deploy guide, systemd management, SSH operations, troubleshooting. |

**Deliberately not created:** a package `__init__.py` (modules are imported as top-level files from the working directory, which is what systemd's `WorkingDirectory` gives us), a `Makefile` (not asked for, and the README's shell commands are the interface), a CI workflow (not asked for).

---

## Task Decomposition

Ten tasks. Each ends in a commit and an independently testable deliverable.

| # | Task | Gate |
|---|---|---|
| 1 | Project skeleton and dependencies | `pytest` runs (collects zero tests, exits cleanly) |
| 2 | `config.py` | All config tests pass, aggregated-error test passes |
| 3 | `state.py` | All state tests pass, no filesystem left dirty |
| 4 | Cooldown two-call contract | `test_ratelimit.py` passes |
| 5 | `ai_client.py` | All client tests pass against mock transport, no network |
| 6 | `main.py` decision predicate | Full truth table passes |
| 7 | `main.py` handlers and typing indicator | Typing tests pass, handlers importable |
| 8 | Cloudflare Worker | `smoke.py` exists; manual deploy verified by operator |
| 9 | systemd unit and install script | `systemd-analyze verify` passes |
| 10 | README and `.env.example` | Documented commands match the actual unit file |

Dependencies: Task 1 gates all. Task 2 gates 3, 5, 6. Task 3 gates 4, 6. Task 6 gates 7. Task 7 gates 9. Tasks 8 and 10 are independent of 4–7 and can be done in any order after 1.

---

## Task 1: Project Skeleton and Dependencies

**Files:**
- Create: `pyproject.toml`
- Create: `requirements.txt`
- Create: `requirements-dev.txt`
- Create: `.env.example`
- Create: `tests/conftest.py`
- Create: `.gitignore` (already exists; verify it matches the Global Constraints)

**Interfaces:**
- Consumes: nothing. This is the first task.
- Produces: A runnable `pytest` in the project root. Other tasks import fixtures from `tests/conftest.py`:
  - `cfg` — a `Config` instance with test-safe values, produced by the `config` fixture.
  - `state` — a `State` bound to a tmp path, produced by the `state` fixture.
  - `make_message` — a factory building a fake message object.

  The exact `Config`, `State`, and message-factory signatures are defined in Tasks 2, 3, and 6. This task writes `conftest.py` with those fixtures already referencing the planned APIs, and the tasks that implement those APIs fill them in. **If you are implementing tasks in order, Task 1's `conftest.py` will not import successfully until Tasks 2, 3, and 6 land.** That is expected; Task 1's gate is `pytest` collecting cleanly with zero tests, which it will do, because pytest does not import `conftest.py` fixtures until a test requests one.

**Simpler alternative, and the one to follow:** write `conftest.py` for real in Task 1 with only the `state` fixture, and add the `cfg` and `make_message` fixtures in the tasks that need them. This keeps every commit green. **Do this.**

- [ ] **Step 1: Create the directory structure and dependency files**

```bash
mkdir -p tests worker/src deploy
```

`requirements.txt`:
```
pyrofork>=2.3.6
httpx>=0.27.0
python-dotenv>=1.0.1
```

`requirements-dev.txt`:
```
-r requirements.txt
pytest>=8.0.0
pytest-asyncio>=1.0,<2
```

- [ ] **Step 2: Create `pyproject.toml`**

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
filterwarnings = ["ignore::DeprecationWarning"]
```

There is deliberately no `[project]` table and no build backend. These are scripts run from a working directory, not an installable package.

- [ ] **Step 3: Create `tests/conftest.py` with only the fixtures that exist yet**

```python
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def state(tmp_path):
    """A State bound to a tmp file, so tests never touch the real state.json."""
    from state import State

    return State(tmp_path / "state.json", cooldown_seconds=30)
```

- [ ] **Step 4: Create `.env.example`**

```
# ===== Telegram Personal Secretary — configuration =====
# Copy to .env on the VPS and fill in real values:  cp .env.example .env
# Then lock it down:                       chmod 600 .env
# .env is git-ignored. Never commit it.

# --- Telegram credentials (from https://my.telegram.org) ---
# These authorize the userbot. Treat them like a password.
API_ID=
API_HASH=

# --- Your own numeric Telegram user ID ---
# Gates .secretary / .blacklist / .status, and is excluded from auto-reply.
# Get it from @userinfobot. It is a number, not a @username.
ADMIN_USER_ID=

# --- Cloudflare Worker ---
# Full URL including the /chat path, e.g. https://secretary-bot.workers.dev/chat
WORKER_URL=
# Shared secret between this script and the Worker.
# Must be byte-for-byte identical to the Worker's BEARER_TOKEN secret.
# Generate with: openssl rand -hex 32
BEARER_TOKEN=

# --- Optional tuning (defaults shown) ---
# Randomized typing-indicator delay, in seconds.
MIN_TYPING_DELAY=3
MAX_TYPING_DELAY=7
# Per-user minimum seconds between automated replies.
COOLDOWN_SECONDS=30
# Maximum simultaneous in-flight replies.
MAX_CONCURRENT=5
# Pyrogram session file basename. The .session file is created on first run.
SESSION_NAME=secretary
```

- [ ] **Step 5: Verify `.gitignore` covers the required exclusions**

`cat .gitignore` and confirm these are all present. If any are missing, add them:

```
.env
*.session
*.session-journal
state.json
__pycache__/
*.py[cod]
.venv/
venv/
.pytest_cache/
node_modules/
.wrangler/
```

- [ ] **Step 6: Install dependencies and verify pytest runs**

```bash
python -m venv .venv
. .venv/bin/activate        # Windows Git Bash: .venv/Scripts/activate
pip install -r requirements-dev.txt
pytest
```

Expected: `no tests ran` and exit code 5. That is success for this task.

If `python` is not 3.10+, check with `python --version` and use `python3.10` explicitly.

- [ ] **Step 7: Commit**

```bash
git add pyproject.toml requirements.txt requirements-dev.txt .env.example tests/conftest.py .gitignore
git commit -m "chore: add project skeleton and dependencies

Pin pyrofork (maintained Pyrogram fork), httpx, python-dotenv, and the
pytest/pytest-asyncio dev pair. asyncio_mode is auto so async tests need
no per-test marker. No build backend: these are scripts run from a
working directory, not an installable package.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 2: `config.py`

**Files:**
- Create: `config.py`
- Create: `tests/test_config.py`
- Modify: `tests/conftest.py` (add the `cfg` fixture)

**Interfaces:**
- Consumes: `python-dotenv`; the `.env` keys defined in Task 1's `.env.example`.
- Produces:
  ```python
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

  class ConfigError(Exception): ...

  def load_config(dotenv_path: str | Path = ".env") -> Config: ...
  ```
  Later tasks consume `Config` by attribute. Nothing mutates it — it is frozen.

- [ ] **Step 1: Write the failing tests**

`tests/test_config.py`:

```python
import pytest

from config import ConfigError, load_config

VALID = {
    "API_ID": "12345",
    "API_HASH": "0123456789abcdef0123456789abcdef",
    "ADMIN_USER_ID": "999",
    "WORKER_URL": "https://example.workers.dev/chat",
    "BEARER_TOKEN": "s3cret",
}


def write_env(tmp_path, **overrides):
    values = {**VALID, **overrides}
    path = tmp_path / ".env"
    path.write_text("\n".join(f"{k}={v}" for k, v in values.items()), encoding="utf-8")
    return path


def test_loads_required_values(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.api_id == 12345
    assert cfg.admin_user_id == 999
    assert cfg.worker_url == "https://example.workers.dev/chat"
    assert cfg.bearer_token == "s3cret"


def test_applies_defaults_for_optional_values(tmp_path):
    cfg = load_config(write_env(tmp_path))
    assert cfg.min_typing_delay == 3
    assert cfg.max_typing_delay == 7
    assert cfg.cooldown_seconds == 30
    assert cfg.max_concurrent == 5
    assert cfg.session_name == "secretary"


def test_parses_optional_overrides(tmp_path):
    cfg = load_config(write_env(tmp_path, COOLDOWN_SECONDS="90", MAX_CONCURRENT="12"))
    assert cfg.cooldown_seconds == 90
    assert cfg.max_concurrent == 12


def test_reports_every_missing_variable_at_once(tmp_path):
    path = tmp_path / ".env"
    path.write_text("API_ID=1", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    message = str(exc.value)
    for name in ("API_HASH", "ADMIN_USER_ID", "WORKER_URL", "BEARER_TOKEN"):
        assert name in message


def test_reports_empty_string_as_missing(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, API_HASH=""))
    assert "API_HASH" in str(exc.value)


def test_rejects_non_numeric_api_id(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, API_ID="not-a-number"))
    assert "API_ID" in str(exc.value)


def test_rejects_min_delay_greater_than_max(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, MIN_TYPING_DELAY="9", MAX_TYPING_DELAY="4"))
    assert "MIN_TYPING_DELAY" in str(exc.value)


def test_rejects_non_positive_cooldown(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, COOLDOWN_SECONDS="0"))
    assert "COOLDOWN_SECONDS" in str(exc.value)


def test_rejects_non_positive_max_concurrent(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, MAX_CONCURRENT="-1"))
    assert "MAX_CONCURRENT" in str(exc.value)


def test_error_message_never_contains_a_value(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, API_ID="not-a-number"))
    assert "not-a-number" not in str(exc.value)
    assert VALID["API_HASH"] not in str(exc.value)


def test_config_is_frozen(tmp_path):
    cfg = load_config(write_env(tmp_path))
    with pytest.raises(Exception):
        cfg.cooldown_seconds = 1
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
pytest tests/test_config.py -v
```

Expected: collection error — `ModuleNotFoundError: No module named 'config'`.

- [ ] **Step 3: Write the implementation**

`config.py`:

```python
"""Load and validate configuration from a .env file.

Validation is aggregated: one call reports every problem, so a misconfigured
deployment is fixed in one pass rather than one restart per mistake.
"""

from __future__ import annotations

import logging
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


def _clean(raw: str | None) -> str:
    return raw.strip() if raw else ""


def load_config(dotenv_path: str | Path = ".env") -> Config:
    """Load configuration from the .env file, raising ConfigError on any problem.

    The file is authoritative and is read exclusively, with no fallback to
    os.environ. systemd supplies the same values via EnvironmentFile, so the
    two paths cannot disagree. Reading the file directly also keeps this
    function pure: a stale variable left in the shell from an earlier
    deployment cannot silently fill in a value the file is missing, which
    would make the aggregated error report a variable as present when it is not.
    """
    path = Path(dotenv_path)
    if not path.exists():
        raise ConfigError(
            "Invalid configuration:\n  - "
            f"{path} does not exist. Copy .env.example to {path} and fill it in."
        )
    file_values = dotenv_values(dotenv_path=path)

    problems: list[str] = []
    values: dict[str, str] = {}

    for name in REQUIRED_STRING_FIELDS:
        value = _clean(file_values.get(name))
        if not value:
            problems.append(f"{name} is missing or empty")
        values[name] = value

    numbers: dict[str, int] = {}
    for name, default in OPTIONAL_INT_FIELDS.items():
        raw = _clean(file_values.get(name))
        if not raw:
            numbers[name] = default
            continue
        try:
            numbers[name] = int(raw)
        except ValueError:
            problems.append(f"{name} must be an integer")
            numbers[name] = default

    for name in ("API_ID", "ADMIN_USER_ID"):
        if values[name]:
            try:
                int(values[name])
            except ValueError:
                problems.append(f"{name} must be an integer")

    if numbers["MIN_TYPING_DELAY"] > numbers["MAX_TYPING_DELAY"]:
        problems.append("MIN_TYPING_DELAY must not exceed MAX_TYPING_DELAY")

    for name in ("COOLDOWN_SECONDS", "MAX_CONCURRENT"):
        if numbers[name] <= 0:
            problems.append(f"{name} must be greater than zero")

    if problems:
        raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(problems))

    log.debug("configuration loaded from %s", path)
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
        session_name=_clean(file_values.get("SESSION_NAME")) or "secretary",
    )
```

Add one more test alongside the others in Step 1, which the exclusive-read
behavior exists to guarantee:

```python
def test_shell_environment_does_not_fill_in_a_missing_value(tmp_path, monkeypatch):
    """A stale export must not make a missing variable look configured."""
    monkeypatch.setenv("API_HASH", "from-the-shell")
    path = tmp_path / ".env"
    path.write_text("API_ID=1", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_config(path)
    assert "API_HASH" in str(exc.value)


def test_missing_file_is_reported_clearly(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "nope.env")
    assert "does not exist" in str(exc.value)
```

That makes 13 tests in `tests/test_config.py`, and the totals in later steps
become 27 after Task 3 and 65 at the end.

- [ ] **Step 4: Run the tests to verify they pass**

```bash
pytest tests/test_config.py -v
```

Expected: all 13 pass.

- [ ] **Step 5: Add the `cfg` fixture to `conftest.py`**

Append to `tests/conftest.py`:

```python
@pytest.fixture
def cfg():
    """A Config with test-safe values. No .env file is read."""
    from config import Config

    return Config(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        admin_user_id=999,
        worker_url="https://example.workers.dev/chat",
        bearer_token="s3cret",
        min_typing_delay=3,
        max_typing_delay=7,
        cooldown_seconds=30,
        max_concurrent=5,
        session_name="secretary",
    )
```

- [ ] **Step 6: Run the whole suite to confirm nothing regressed**

```bash
pytest -v
```

Expected: 13 passed.

- [ ] **Step 7: Commit**

```bash
git add config.py tests/test_config.py tests/conftest.py
git commit -m "feat: add config loader with aggregated validation

One load_config call reports every missing or invalid variable at once,
so a misconfigured deploy is fixed in a single pass instead of one
restart per mistake. Error messages name variables but never interpolate
their values, so a bad API_HASH cannot leak into a log or a journal.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 3: `state.py`

**Files:**
- Create: `state.py`
- Create: `tests/test_state.py`

**Interfaces:**
- Consumes: nothing from earlier tasks. Takes `cooldown_seconds` as a constructor argument, not from `Config`, so it is independently testable.
- Produces:
  ```python
  class State:
      def __init__(self, path: str | Path, cooldown_seconds: int = 30) -> None: ...
      def is_enabled(self) -> bool: ...
      def set_enabled(self, flag: bool) -> None: ...          # persists
      def is_blacklisted(self, user_id: int) -> bool: ...
      def add_to_blacklist(self, user_id: int) -> bool: ...  # False if already present
      def remove_from_blacklist(self, user_id: int) -> bool: ...  # False if absent
      def blacklist_ids(self) -> list[int]: ...
      def allow_reply(self, user_id: int, now: float) -> bool: ...   # no side effects
      def record_reply(self, user_id: int, now: float) -> None: ...
      def in_flight(self) -> int: ...
      def begin_in_flight(self) -> None: ...
      def end_in_flight(self) -> None: ...
      def prune(self, now: float) -> int: ...  # count pruned
  ```

  `begin_in_flight` and `end_in_flight` are public because `main.py` is a
  different module and must not reach for a private attribute.

  `allow_reply` and `record_reply` are fully specified in Task 4. Task 3 implements the storage and blacklist halves plus the cooldown machinery those tests need.

- [ ] **Step 1: Add the `flooded` fixture to `conftest.py`**

Append. `flooded` yields `(State, current_time)` so a test can advance time
explicitly rather than sleeping.

```python
@pytest.fixture
def flooded(tmp_path):
    """A State plus a mutable clock, for cooldown tests."""
    from state import State

    s = State(tmp_path / "state.json", cooldown_seconds=30)
    clock = {"now": 0.0}
    yield s, clock
```

- [ ] **Step 2: Write the failing tests**

`tests/test_state.py`:

```python
import json

from state import State


def test_defaults_when_file_absent(state):
    assert state.is_enabled() is True
    assert state.blacklist_ids() == []


def test_persists_and_reloads(tmp_path):
    path = tmp_path / "state.json"
    first = State(path)
    first.set_enabled(False)
    first.add_to_blacklist(42)

    second = State(path)
    assert second.is_enabled() is False
    assert second.is_blacklisted(42) is True


def test_write_is_atomic_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "state.json"
    s = State(path)
    s.set_enabled(False)
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != "state.json"]
    assert leftovers == []


def test_saved_file_is_readable_json(tmp_path):
    path = tmp_path / "state.json"
    s = State(path)
    s.add_to_blacklist(7)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"enabled": True, "blacklist": [7]}


def test_corrupt_file_falls_back_to_defaults(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not valid json", encoding="utf-8")
    s = State(path)
    assert s.is_enabled() is True
    assert s.blacklist_ids() == []


def test_add_blacklist_is_idempotent(state):
    assert state.add_to_blacklist(5) is True
    assert state.add_to_blacklist(5) is False
    assert state.blacklist_ids() == [5]


def test_remove_blacklist_reports_absence(state):
    state.add_to_blacklist(5)
    assert state.remove_from_blacklist(5) is True
    assert state.remove_from_blacklist(5) is False


def test_cooldown_blocks_second_call_inside_window(flooded):
    s, clock = flooded
    assert s.allow_reply(1, now=clock["now"]) is True
    s.record_reply(1, now=clock["now"])
    clock["now"] = 29.9
    assert s.allow_reply(1, now=clock["now"]) is False


def test_cooldown_expires_after_window(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 30.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_cooldown_is_per_user(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 1.0
    assert s.allow_reply(2, now=clock["now"]) is True


def test_stale_cooldowns_are_pruned(flooded):
    s, clock = flooded
    for uid in range(100):
        s.record_reply(uid, now=clock["now"])
    clock["now"] = 1000.0
    assert s.prune(now=clock["now"]) == 100
    assert s.prune(now=clock["now"]) == 0


def test_allow_reply_does_not_consume_the_slot(flooded):
    s, clock = flooded
    for _ in range(50):
        assert s.allow_reply(1, now=clock["now"]) is True
    s.record_reply(1, now=clock["now"])
    assert s.allow_reply(1, now=clock["now"]) is False


def test_in_flight_counter_tracks_begin_and_end(state):
    assert state.in_flight() == 0
    state.begin_in_flight()
    state.begin_in_flight()
    assert state.in_flight() == 2
    state.end_in_flight()
    assert state.in_flight() == 1
    state.end_in_flight()
    assert state.in_flight() == 0


def test_in_flight_never_goes_negative(state):
    state.end_in_flight()
    assert state.in_flight() == 0
```

- [ ] **Step 3: Run the tests to verify they fail**

```bash
pytest tests/test_state.py -v
```

Expected: collection error — `ModuleNotFoundError: No module named 'state'`.

- [ ] **Step 4: Write the implementation**

`state.py`:

```python
"""Mutable application state: enabled flag, blacklist, per-user cooldowns.

`enabled` and `blacklist` persist to disk so admin commands survive a restart.
Cooldowns are deliberately in-memory only: a restart clearing them is harmless,
and persisting them would add a failure mode for no benefit.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger(__name__)


class State:
    def __init__(self, path: str | Path, cooldown_seconds: int = 30) -> None:
        self._path = Path(path)
        self._cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._enabled = True
        self._blacklist: set[int] = set()
        self._last_reply: dict[int, float] = {}
        self._in_flight = 0
        self._load()

    # ---------- persistence ----------

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.error("state file unreadable, using defaults: %s", exc)
            return
        self._enabled = bool(data.get("enabled", True))
        raw = data.get("blacklist", [])
        if isinstance(raw, list):
            self._blacklist = {int(x) for x in raw}
        else:
            log.error("state file blacklist malformed, using empty set")

    def _save(self) -> None:
        payload = {"enabled": self._enabled, "blacklist": sorted(self._blacklist)}
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            log.error("could not persist state: %s", exc)
            tmp.unlink(missing_ok=True)

    # ---------- toggle ----------

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, flag: bool) -> None:
        with self._lock:
            self._enabled = bool(flag)
            self._save()

    # ---------- blacklist ----------

    def is_blacklisted(self, user_id: int) -> bool:
        with self._lock:
            return user_id in self._blacklist

    def add_to_blacklist(self, user_id: int) -> bool:
        with self._lock:
            if user_id in self._blacklist:
                return False
            self._blacklist.add(user_id)
            self._save()
            return True

    def remove_from_blacklist(self, user_id: int) -> bool:
        with self._lock:
            if user_id not in self._blacklist:
                return False
            self._blacklist.discard(user_id)
            self._save()
            return True

    def blacklist_ids(self) -> list[int]:
        with self._lock:
            return sorted(self._blacklist)

    # ---------- cooldown ----------

    def allow_reply(self, user_id: int, now: float) -> bool:
        """Return whether a reply is permitted. Has NO side effects."""
        with self._lock:
            last = self._last_reply.get(user_id)
            if last is None:
                return True
            return (now - last) >= self._cooldown_seconds

    def record_reply(self, user_id: int, now: float) -> None:
        """Commit the cooldown slot. Call only when a reply is actually being sent."""
        with self._lock:
            self._last_reply[user_id] = now

    def prune(self, now: float) -> int:
        """Drop cooldown entries older than the window. Returns how many were removed."""
        with self._lock:
            stale = [uid for uid, last in self._last_reply.items() if now - last >= self._cooldown_seconds]
            for uid in stale:
                del self._last_reply[uid]
            return len(stale)

    # ---------- metrics ----------

    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def begin_in_flight(self) -> None:
        with self._lock:
            self._in_flight += 1

    def end_in_flight(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
```

- [ ] **Step 5: Run the tests to verify they pass**

```bash
pytest tests/test_state.py -v
```

Expected: all 14 pass.

- [ ] **Step 6: Run the full suite**

```bash
pytest -v
```

Expected: 28 passed.

- [ ] **Step 6: Commit**

```bash
git add state.py tests/test_state.py
git commit -m "feat: add state store with atomic persistence

enabled and blacklist survive a restart, so .secretary off and
.blacklist add keep working across systemctl restart. Writes go to a
temp file in the same directory then os.replace, so a crash mid-write
cannot leave a half-written state.json. A corrupt file logs and falls
back to defaults rather than refusing to start.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 4: Cooldown Two-Call Contract

**Files:**
- Create: `tests/test_ratelimit.py`
- Modify: `state.py` only if the tests reveal a gap

**Interfaces:**
- Consumes: `State.allow_reply`, `State.record_reply` from Task 3.
- Produces: nothing new. This task proves the contract that `main.py` depends on in Task 6. The tests are the deliverable.

**Why this is its own task:** the two-call split is the subtlest part of the design. A future refactor that merges `allow_reply` and `record_reply` into one call would silently let a failed downstream send burn a user's cooldown, and nothing else in the suite would catch it. These tests exist to make that regression loud.

- [ ] **Step 1: Write the tests**

`tests/test_ratelimit.py`:

```python
def test_record_after_allow_is_the_only_ordering_that_burns_a_slot(flooded):
    s, clock = flooded
    assert s.allow_reply(1, now=clock["now"]) is True
    assert s.allow_reply(1, now=clock["now"]) is True  # checking twice is free
    s.record_reply(1, now=clock["now"])
    assert s.allow_reply(1, now=clock["now"]) is False  # now it is spent


def test_failed_send_does_not_burn_the_slot(flooded):
    """The property that motivates splitting the call: if record_reply is never
    reached because the reply failed, the user is not penalized."""
    s, clock = flooded
    assert s.allow_reply(1, now=clock["now"]) is True
    # ... suppose the LLM call raises and the pipeline never calls record_reply ...
    assert s.allow_reply(1, now=clock["now"]) is True


def test_rechecking_just_before_expiry_still_blocks(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 29.999
    assert s.allow_reply(1, now=clock["now"]) is False
    clock["now"] = 30.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_record_reply_overwrites_a_stale_timestamp(flooded):
    s, clock = flooded
    s.record_reply(1, now=clock["now"])
    clock["now"] = 100.0
    s.record_reply(1, now=clock["now"])
    clock["now"] = 110.0
    assert s.allow_reply(1, now=clock["now"]) is False
    clock["now"] = 130.0
    assert s.allow_reply(1, now=clock["now"]) is True


def test_cooldown_does_not_survive_a_restart(tmp_path):
    """Cooldowns are in-memory, so a restart clears them. This test pins that
    intentional behavior so nobody 'fixes' it into persistence by accident."""
    from state import State

    path = tmp_path / "state.json"
    first = State(path, cooldown_seconds=30)
    first.record_reply(1, now=0.0)
    second = State(path, cooldown_seconds=30)
    assert second.allow_reply(1, now=1.0) is True
```

- [ ] **Step 2: Run the tests**

```bash
pytest tests/test_ratelimit.py -v
```

Expected: all 5 pass on the first run. This task's code was already correct; the tests are the artifact. That is expected and fine — the gate is that they pass and that a future merge of the two methods turns `test_record_after_allow_is_the_only_ordering_that_burns_a_slot` red.

- [ ] **Step 3: Prove the tests actually catch a regression**

Temporarily break `allow_reply` so it has the side effect, confirm red, then revert:

```python
# TEMPORARY — do not commit
def allow_reply(self, user_id: int, now: float) -> bool:
    with self._lock:
        last = self._last_reply.get(user_id)
        if last is None:
            self._last_reply[user_id] = now   # <-- the bug: burns the slot on a check
            return True
        return (now - last) >= self._cooldown_seconds
```

```bash
pytest tests/test_ratelimit.py -v
```

Expected: `test_record_after_allow_is_the_only_ordering_that_burns_a_slot` and `test_failed_send_does_not_burn_the_slot` FAIL.

Then restore the correct implementation from Task 3 and confirm green again:

```bash
pytest tests/test_ratelimit.py -v
```

Expected: all 5 pass.

- [ ] **Step 4: Run the full suite**

```bash
pytest -v
```

Expected: 31 passed.

- [ ] **Step 5: Commit**

```bash
git add tests/test_ratelimit.py
git commit -m "test: pin the two-call cooldown contract

allow_reply must stay side-effect free. If a future refactor merges it
with record_reply, a failed downstream send would burn the user's
cooldown even though no reply was delivered, and these tests are what
makes that regression loud.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 5: `ai_client.py`

**Files:**
- Create: `ai_client.py`
- Create: `tests/test_ai_client.py`

**Interfaces:**
- Consumes: `Config.worker_url` and `Config.bearer_token` (Task 2).
- Produces:
  ```python
  @dataclass(frozen=True)
  class Reply:
      text: str
      model: str
      tokens: int

  class WorkerError(Exception):
      kind: str  # "auth" | "throttled" | "upstream" | "network"

  class AIClient:
      def __init__(self, worker_url: str, bearer_token: str,
                   timeout: float = 30.0, max_attempts: int = 3) -> None: ...
      async def __aenter__(self) -> "AIClient": ...
      async def __aexit__(self, *exc) -> None: ...
      async def ask(self, user_id: int, username: str | None, text: str) -> Reply: ...
  ```
  `main.py` (Task 7) consumes `AIClient.ask` and catches `WorkerError`, reading `.kind` to decide whether to apologize or stay silent. **It must not** catch any HTTP or JSON exception directly — everything is already wrapped.

- [ ] **Step 1: Write the failing tests**

`tests/test_ai_client.py`:

```python
import httpx
import pytest

from ai_client import AIClient, WorkerError

BASE = "https://example.workers.dev/chat"


def make_client(handler, **kwargs):
    return AIClient(BASE, "tok", transport=httpx.MockTransport(handler), **kwargs)


def ok_handler(request):
    return httpx.Response(200, json={"reply": "hello", "model": "m", "tokens": 12})


async def test_ask_returns_reply():
    async with make_client(ok_handler) as client:
        reply = await client.ask(1, "moein", "hi")
    assert reply.text == "hello"
    assert reply.model == "m"
    assert reply.tokens == 12


async def test_ask_sends_bearer_and_body():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.read()
        return httpx.Response(200, json={"reply": "ok", "model": "m", "tokens": 0})

    async with make_client(handler) as client:
        await client.ask(42, "moein", "hello there")

    assert seen["auth"] == "Bearer tok"
    assert b'"user_id":42' in seen["body"]
    assert b'"text":"hello there"' in seen["body"]


async def test_401_raises_auth_and_does_not_retry():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, json={"error": "unauthorized"})

    async with make_client(handler) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "auth"
    assert len(calls) == 1


async def test_429_raises_throttled_and_does_not_retry():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, json={"error": "rate limited"})

    async with make_client(handler) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "throttled"
    assert len(calls) == 1


async def test_500_retries_three_times_then_raises_upstream():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500, json={"error": "boom"})

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"
    assert len(calls) == 3


async def test_retry_succeeds_after_transient_failure():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"reply": "recovered", "model": "m", "tokens": 1})

    async with make_client(handler, backoff=0.0) as client:
        reply = await client.ask(1, None, "hi")

    assert reply.text == "recovered"
    assert len(calls) == 3


async def test_timeout_raises_network_and_retries():
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ConnectTimeout("timed out")

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "network"
    assert len(calls) == 3


async def test_empty_reply_is_an_error_not_an_answer():
    def handler(request):
        return httpx.Response(200, json={"reply": "   ", "model": "m", "tokens": 0})

    async with make_client(handler, backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"


async def test_malformed_json_raises_upstream():
    async with make_client(lambda r: httpx.Response(200, text="not json"), backoff=0.0) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert exc.value.kind == "upstream"


async def test_error_message_never_contains_the_token():
    async with make_client(lambda r: httpx.Response(401, json={"error": "x"})) as client:
        with pytest.raises(WorkerError) as exc:
            await client.ask(1, None, "hi")

    assert "tok" not in str(exc.value)
    assert "token" not in str(exc.value)


async def test_context_manager_closes_client():
    async with make_client(ok_handler) as client:
        await client.ask(1, None, "hi")
    assert client._client.is_closed
```

The two constructor kwargs `transport` and `backoff` exist **only** for tests. The production call in `main.py` passes neither.

- [ ] **Step 2: Run the tests to verify they fail**

```bash
pytest tests/test_ai_client.py -v
```

Expected: collection error — `ModuleNotFoundError: No module named 'ai_client'`.

- [ ] **Step 3: Write the implementation**

`ai_client.py`:

```python
"""The only place in this project that makes a network request.

Talks to the Cloudflare Worker, never directly to Gemini. The Worker holds
the LLM key; this process never does. Every failure is normalized into a
WorkerError so callers never handle raw httpx or JSON exceptions.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger(__name__)

RETRYABLE = {"upstream", "network"}


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    tokens: int


class WorkerError(Exception):
    """Normalized failure from the Worker.

    kind is one of:
      auth      401, shared secret mismatch. Never retried.
      throttled 429, the Worker's own rate limiter. Never retried.
      upstream  5xx, malformed body, or an empty reply. Retried.
      network   timeout or connection failure. Retried.
    """

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


class AIClient:
    def __init__(
        self,
        worker_url: str,
        bearer_token: str,
        timeout: float = 30.0,
        max_attempts: int = 3,
        backoff: float = 1.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = worker_url
        self._token = bearer_token
        self._max_attempts = max_attempts
        self._backoff = backoff
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)

    async def __aenter__(self) -> "AIClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def ask(self, user_id: int, username: str | None, text: str) -> Reply:
        payload = {"user_id": user_id, "username": username, "text": text}
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

        last: WorkerError | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                response = await self._client.post(self._url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                last = WorkerError("network", type(exc).__name__)
            else:
                if response.status_code == 401:
                    raise WorkerError("auth", "bearer credential rejected by the Worker")
                if response.status_code == 429:
                    raise WorkerError("throttled", "Worker rate limit reached")
                if response.status_code >= 500:
                    last = WorkerError("upstream", f"HTTP {response.status_code}")
                else:
                    try:
                        body = response.json()
                        reply_text = (body.get("reply") or "").strip()
                    except ValueError:
                        last = WorkerError("upstream", "response was not valid JSON")
                    else:
                        if reply_text:
                            return Reply(
                                text=reply_text,
                                model=str(body.get("model", "")),
                                tokens=int(body.get("tokens") or 0),
                            )
                        last = WorkerError("upstream", "empty reply")

            if last is not None and last.kind in RETRYABLE and attempt < self._max_attempts:
                delay = self._backoff * (2 ** (attempt - 1))
                log.warning("worker call failed (attempt %d/%d), retrying in %.1fs: %s",
                            attempt, self._max_attempts, delay, last)
                await asyncio.sleep(delay)

        raise last or WorkerError("upstream", "unknown failure")
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
pytest tests/test_ai_client.py -v
```

Expected: all 12 pass.

- [ ] **Step 5: Run the full suite**

```bash
pytest -v
```

Expected: 43 passed.

- [ ] **Step 6: Commit**

```bash
git add ai_client.py tests/test_ai_client.py
git commit -m "feat: add async Worker client with kind-tagged failures

A blocking requests.post inside a Pyrogram handler would stall the shared
asyncio event loop, so one slow Gemini call would freeze every other DM.
httpx.AsyncClient keeps the event loop free.

Every failure collapses into WorkerError with a kind, so main.py never
handles a raw httpx or JSON error. 401 and 429 are never retried: a bad
shared secret or an exhausted quota does not improve on a second attempt.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 6: `main.py` Decision Predicate

**Files:**
- Create: `main.py` (this task creates only the predicate section)
- Create: `tests/test_decisions.py`
- Modify: `tests/conftest.py` (add the `make_message` fixture)

**Interfaces:**
- Consumes: `Config` (Task 2), `State` (Task 3).
- Produces:
  ```python
  @dataclass(frozen=True)
  class Decision:
      reply: bool
      reason: str

  def should_reply(message, state: State, admin_user_id: int, now: float) -> Decision: ...
  ```
  `message` is duck-typed — it needs only `.chat.type`, `.from_user`, `.text`, `.outgoing`. The fixture in `conftest.py` builds a stand-in with exactly those attributes, so tests need no Telegram objects. Task 7 adds the handlers that call this.

  The real `ChatType.PRIVATE` comparison in production is against `pyrogram.enums.ChatType.PRIVATE`, whose value is the string `"private"`. The fixture uses the same literal.

- [ ] **Step 1: Add the `make_message` fixture to `conftest.py`**

Append:

```python
@pytest.fixture
def make_message():
    """Build a duck-typed message. Only the attributes should_reply touches.

    `_sender_set` exists because `from_user=None` is ambiguous: it could mean
    "not supplied, use the default" or "supplied as None, i.e. no sender at
    all". Tests for the channel-post branch need the second meaning.
    """
    from types import SimpleNamespace

    def _make(
        *,
        user_id=1,
        chat_type="private",
        is_bot=False,
        text="hello",
        outgoing=False,
        from_user=None,
        _sender_set=True,
    ):
        if _sender_set:
            if from_user is None:
                from_user = SimpleNamespace(id=user_id, is_bot=is_bot)
        else:
            from_user = None
        message = SimpleNamespace()
        message.chat = SimpleNamespace(type=chat_type)
        message.from_user = from_user
        message.text = text
        message.outgoing = outgoing
        return message

    return _make
```

- [ ] **Step 2: Write the failing tests**

`tests/test_decisions.py`:

```python
import pytest
from types import SimpleNamespace

from main import should_reply
from state import State

ADMIN = 999


@pytest.fixture
def s(tmp_path):
    return State(tmp_path / "state.json", cooldown_seconds=30)


def test_plain_dm_is_answered(s, make_message):
    assert should_reply(make_message(), s, ADMIN, 0.0).reply is True


def test_group_is_rejected(s, make_message):
    assert should_reply(make_message(chat_type="group"), s, ADMIN, 0.0).reply is False


def test_supergroup_is_rejected(s, make_message):
    assert should_reply(make_message(chat_type="supergroup"), s, ADMIN, 0.0).reply is False


def test_channel_is_rejected(s, make_message):
    assert should_reply(make_message(chat_type="channel"), s, ADMIN, 0.0).reply is False


def test_bot_sender_is_rejected(s, make_message):
    assert should_reply(make_message(is_bot=True), s, ADMIN, 0.0).reply is False


def test_admin_is_rejected(s, make_message):
    assert should_reply(make_message(user_id=ADMIN), s, ADMIN, 0.0).reply is False


def test_blacklisted_user_is_rejected(s, make_message):
    s.add_to_blacklist(7)
    assert should_reply(make_message(user_id=7), s, ADMIN, 0.0).reply is False


def test_missing_from_user_is_rejected(s, make_message):
    assert should_reply(make_message(_sender_set=False), s, ADMIN, 0.0).reply is False


def test_empty_text_is_rejected(s, make_message):
    assert should_reply(make_message(text=""), s, ADMIN, 0.0).reply is False


def test_none_text_is_rejected(s, make_message):
    assert should_reply(make_message(text=None), s, ADMIN, 0.0).reply is False


def test_outgoing_is_rejected(s, make_message):
    assert should_reply(make_message(outgoing=True), s, ADMIN, 0.0).reply is False


def test_disabled_secretary_rejects_everything(s, make_message):
    s.set_enabled(False)
    assert should_reply(make_message(), s, ADMIN, 0.0).reply is False


def test_cooldown_exhausted_is_rejected(s, make_message):
    s.record_reply(1, now=0.0)
    assert should_reply(make_message(user_id=1), s, ADMIN, 1.0).reply is False


def test_decision_always_carries_a_reason(s, make_message):
    for msg in (
        make_message(chat_type="group"),
        make_message(is_bot=True),
        make_message(user_id=ADMIN),
        make_message(outgoing=True),
        make_message(),
    ):
        assert should_reply(msg, s, ADMIN, 0.0).reason


def test_should_reply_has_no_side_effects(s, make_message):
    s.record_reply(1, now=0.0)
    before = s.blacklist_ids()
    for _ in range(20):
        should_reply(make_message(user_id=5), s, ADMIN, 0.0)
    assert s.blacklist_ids() == before
    assert s.allow_reply(1, now=1.0) is False
```

- [ ] **Step 3: Run the tests to verify they fail**

```bash
pytest tests/test_decisions.py -v
```

Expected: collection error — `ModuleNotFoundError: No module named 'main'`.

- [ ] **Step 4: Write the predicate into `main.py`**

Create `main.py` with this content **only** — the handlers arrive in Task 7:

```python
"""Pyrogram wiring: filters, typing indicator, admin commands, lifecycle.

The decision predicate is deliberately pure and separated from the handlers so
the entire filter rule set is testable with no Telegram session and no API_ID.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from state import State

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Decision:
    reply: bool
    reason: str


def should_reply(message, state: State, admin_user_id: int, now: float) -> Decision:
    """Decide whether to auto-reply. Pure: no I/O, no mutation of state.

    `message` is duck-typed and needs only .chat.type, .from_user, .text,
    and .outgoing.
    """
    chat_type = getattr(message.chat, "type", None)
    if chat_type != "private":
        return Decision(False, "not a private chat")

    sender = getattr(message, "from_user", None)
    if sender is None:
        return Decision(False, "no sender (channel post or anonymous admin)")

    if getattr(sender, "is_bot", False):
        return Decision(False, "sender is a bot")

    if sender.id == admin_user_id:
        return Decision(False, "sender is the admin")

    if state.is_blacklisted(sender.id):
        return Decision(False, "sender is blacklisted")

    text = getattr(message, "text", None)
    if not text or not text.strip():
        return Decision(False, "no text content")

    if getattr(message, "outgoing", False):
        return Decision(False, "outgoing message")

    if not state.is_enabled():
        return Decision(False, "secretary is disabled")

    if not state.allow_reply(sender.id, now):
        return Decision(False, "per-user cooldown")

    return Decision(True, "eligible")
```

- [ ] **Step 5: Run the tests to verify they pass**

```bash
pytest tests/test_decisions.py -v
```

Expected: all 15 pass.

- [ ] **Step 6: Run the full suite**

```bash
pytest -v
```

Expected: 58 passed.

- [ ] **Step 7: Commit**

```bash
git add main.py tests/test_decisions.py tests/conftest.py
git commit -m "feat: add pure should_reply decision predicate

All nine eligibility rules in one pure function, so the filter chain is
testable with no Telegram session and no API_ID. The admin is excluded
here, which is what stops the operator from being answered by the
assistant running inside the operator's own account.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 7: `main.py` Handlers and Typing Indicator

**Files:**
- Modify: `main.py` (append the handlers, typing indicator, and lifecycle)
- Create: `tests/test_typing.py`

**Interfaces:**
- Consumes: `should_reply`, `Decision` (Task 6), `AIClient` (Task 5), `State` (Task 3), `Config` (Task 2).
- Produces the module-level entrypoint `main() -> None`, and these testable helpers:
  ```python
  def typing_delay(cfg: Config) -> float: ...
  async def run_typing(client, chat_id: int, delay: float, refresh: float) -> None: ...
  async def deliver(cfg, state, ai, telegram_client, message, semaphore) -> None: ...
  ```
  `deliver` is the whole reply pipeline in one function, so a future change to
  the ordering of the typing delay and the LLM call is visible in one place.

- [ ] **Step 1: Write the failing typing tests**

`tests/test_typing.py`:

```python
import asyncio

import pytest

from main import run_typing, typing_delay


@pytest.fixture
def fake_monotonic(monkeypatch):
    """Pin main.time.monotonic to the same clock the fake client advances."""
    import main

    def install(clock):
        monkeypatch.setattr(main.time, "monotonic", clock)

    return install


def test_delay_is_within_configured_bounds(cfg):
    for _ in range(200):
        delay = typing_delay(cfg)
        assert cfg.min_typing_delay <= delay <= cfg.max_typing_delay


def test_delay_varies_between_calls(cfg):
    values = {typing_delay(cfg) for _ in range(50)}
    assert len(values) > 1


class InstantClock:
    """Fake monotonic clock advanced only by run_typing's own sleeps.

    Real time never passes inside the loop, so a 3-second typing delay costs
    the test no wall-clock time while still proving the refresh count.
    """

    def __init__(self):
        self.value = 0.0
        self.sleeps = []

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds

        async def _done():
            return None

        return _done()


class FakeActionClient:
    def __init__(self, clock=None):
        self.actions = []
        self.clock = clock or InstantClock()
        self.sleep = self.clock.sleep

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, str(action)))


async def test_typing_sends_at_least_one_action(fake_monotonic):
    client = FakeActionClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=0.0, refresh=4.0)
    assert client.actions


async def test_typing_refreshes_during_a_long_delay(fake_monotonic):
    client = FakeActionClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=3.0, refresh=0.5)
    # 3.0s at 0.5s refresh, plus the final call at the deadline
    assert len(client.actions) >= 6


async def test_typing_sleep_never_exceeds_the_deadline(fake_monotonic):
    client = FakeActionClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=1.0, refresh=5.0)
    assert sum(client.clock.sleeps) <= 1.0


async def test_typing_swallows_floodwait_and_keeps_going(fake_monotonic):
    from pyrogram.errors import FloodWait

    class FloodingClient(FakeActionClient):
        def __init__(self):
            super().__init__()
            self.raised = False

        async def send_chat_action(self, chat_id, action):
            await super().send_chat_action(chat_id, action)
            if not self.raised:
                self.raised = True
                raise FloodWait(2)

    client = FloodingClient()
    fake_monotonic(client.clock)
    await run_typing(client, chat_id=5, delay=0.0, refresh=4.0)
    assert client.raised is True
    assert len(client.actions) >= 2


async def test_typing_stops_when_the_coroutine_is_cancelled(fake_monotonic):
    class BlockingClient:
        """Sleeps for an hour, so only cancellation can end the loop."""

        def __init__(self):
            self.actions = 0

        async def send_chat_action(self, chat_id, action):
            self.actions += 1

        async def sleep(self, seconds):
            await asyncio.sleep(3600)

    client = BlockingClient()
    task = asyncio.create_task(run_typing(client, chat_id=5, delay=100.0, refresh=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.actions == 1
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
pytest tests/test_typing.py -v
```

Expected: collection error — `ImportError: cannot import name 'run_typing' from 'main'`.

- [ ] **Step 3: Rewrite `main.py` with the handlers, typing indicator, and lifecycle**

Replace the whole file with the version below. It keeps the `Decision`
dataclass and `should_reply` from Task 6 verbatim and adds everything the
running process needs.

```python
"""Pyrogram wiring: filters, typing indicator, admin commands, lifecycle.

The decision predicate is deliberately pure and separated from the handlers so
the entire filter rule set is testable with no Telegram session and no API_ID.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ChatAction
from pyrogram.errors import FloodWait
from pyrogram.handlers import MessageHandler

from ai_client import AIClient, WorkerError
from config import Config, ConfigError, load_config
from state import State

log = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
STATE_PATH = APP_DIR / "state.json"
APOLOGY = "Sorry, I couldn't get an answer just now. Try again in a moment."
ADMIN_COMMAND_RE = re.compile(r"^\.(secretary|blacklist|status)\b")

START_TIME = time.time()
REPLY_COUNT = 0


@dataclass(frozen=True)
class Decision:
    reply: bool
    reason: str


def should_reply(message, state: State, admin_user_id: int, now: float) -> Decision:
    """Decide whether to auto-reply. Pure: no I/O, no mutation of state.

    `message` is duck-typed and needs only .chat.type, .from_user, .text,
    and .outgoing.
    """
    chat_type = getattr(message.chat, "type", None)
    if chat_type != "private":
        return Decision(False, "not a private chat")

    sender = getattr(message, "from_user", None)
    if sender is None:
        return Decision(False, "no sender (channel post or anonymous admin)")

    if getattr(sender, "is_bot", False):
        return Decision(False, "sender is a bot")

    if sender.id == admin_user_id:
        return Decision(False, "sender is the admin")

    if state.is_blacklisted(sender.id):
        return Decision(False, "sender is blacklisted")

    text = getattr(message, "text", None)
    if not text or not text.strip():
        return Decision(False, "no text content")

    if getattr(message, "outgoing", False):
        return Decision(False, "outgoing message")

    if not state.is_enabled():
        return Decision(False, "secretary is disabled")

    if not state.allow_reply(sender.id, now):
        return Decision(False, "per-user cooldown")

    return Decision(True, "eligible")


def typing_delay(cfg: Config) -> float:
    return random.uniform(cfg.min_typing_delay, cfg.max_typing_delay)


async def run_typing(client, chat_id: int, delay: float, refresh: float) -> None:
    """Hold the typing indicator up for `delay` seconds, refreshing as it lapses.

    Telegram's indicator expires after about 5 seconds, so a single call would
    visibly lapse during a 7-second wait. The refresh interval is jittered so
    the cadence is not perfectly periodic.

    An injected `sleeper` replaces asyncio.sleep in tests, so the suite never
    spends real seconds proving the loop terminates.
    """
    sleeper = getattr(client, "sleep", asyncio.sleep)
    deadline = time.monotonic() + delay
    while True:
        try:
            await client.send_chat_action(chat_id, ChatAction.TYPING)
        except FloodWait as exc:
            log.warning("typing action hit FloodWait for %d s, waiting", exc.value)
            await sleeper(exc.value)
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        await sleeper(min(refresh, remaining))


async def _safe_send(tg, chat_id: int, text: str) -> None:
    """Send, absorbing FloodWait rather than letting it kill the process."""
    try:
        await tg.send_message(chat_id, text)
    except FloodWait as exc:
        log.warning("FloodWait for %d s on send, waiting", exc.value)
        try:
            await asyncio.sleep(exc.value)
            await tg.send_message(chat_id, text)
        except Exception:
            log.exception("send failed after FloodWait")
    except Exception:
        log.exception("send failed")


async def deliver(cfg: Config, state: State, ai: AIClient, tg, message, semaphore) -> None:
    """The full reply pipeline for one eligible message.

    The LLM call and the typing delay run concurrently. Running them in
    sequence would make a fast reply wait out the delay and then a slow one
    arrive after the typing indicator had already lapsed.
    """
    global REPLY_COUNT

    sender = message.from_user
    chat_id = message.chat.id
    delay = typing_delay(cfg)
    refresh = random.uniform(3.5, 4.5)

    async with semaphore:
        state.begin_in_flight()
        try:
            typing_task = asyncio.create_task(run_typing(tg, chat_id, delay, refresh))
            try:
                reply = await ai.ask(sender.id, sender.username, message.text)
            except WorkerError as exc:
                # auth and throttled are deployment problems, not the sender's
                # fault, so the sender is not told about them.
                if exc.kind in ("auth", "throttled"):
                    log.error("worker %s error, not replying to %d: %s", exc.kind, sender.id, exc)
                else:
                    log.warning("worker %s error for %d: %s", exc.kind, sender.id, exc)
                    await _safe_send(tg, chat_id, APOLOGY)
                return
            finally:
                # The indicator is cosmetic. Once the reply text exists, stop
                # it rather than making the user wait out the remaining delay.
                typing_task.cancel()
                with suppress(asyncio.CancelledError):
                    await typing_task

            state.record_reply(sender.id, time.time())
            REPLY_COUNT += 1
            log.info("replying to %d after %.1fs delay", sender.id, delay)
            await _safe_send(tg, chat_id, reply.text)
        finally:
            state.end_in_flight()


async def handle_admin(cfg: Config, state: State, tg, message) -> None:
    """Dispatch .secretary / .blacklist / .status. Never touches the AI path."""
    if message.from_user.id != cfg.admin_user_id:
        return

    parts = (message.text or "").strip().split()
    if not parts:
        return
    command, args, chat_id = parts[0], parts[1:], message.chat.id

    if command == ".status":
        uptime = int(time.time() - START_TIME)
        lines = [
            f"Secretary is {'ON' if state.is_enabled() else 'OFF'}",
            f"Uptime: {uptime // 3600}h {(uptime % 3600) // 60}m {uptime % 60}s",
            f"Typing delay: {cfg.min_typing_delay}-{cfg.max_typing_delay}s",
            f"Per-user cooldown: {cfg.cooldown_seconds}s",
            f"Max concurrent replies: {cfg.max_concurrent}",
            f"In flight right now: {state.in_flight()}",
            f"Blacklisted users: {len(state.blacklist_ids())}",
            f"Replies sent this run: {REPLY_COUNT}",
        ]
        await _safe_send(tg, chat_id, "\n".join(lines))
        return

    if command == ".secretary":
        if not args or args[0] not in ("on", "off"):
            await _safe_send(tg, chat_id, "Usage: .secretary on | .secretary off")
            return
        flag = args[0] == "on"
        state.set_enabled(flag)
        await _safe_send(tg, chat_id, f"Auto-reply is now {'ON' if flag else 'OFF'}.")
        return

    if command == ".blacklist":
        if not args or args[0] not in ("add", "remove", "list"):
            await _safe_send(
                tg,
                chat_id,
                "Usage: .blacklist add <user_id> | .blacklist remove <user_id> | .blacklist list",
            )
            return
        action = args[0]
        if action == "list":
            ids = state.blacklist_ids()
            body = "\n".join(map(str, ids)) if ids else "(empty)"
            await _safe_send(tg, chat_id, f"Blacklisted:\n{body}")
            return
        if len(args) < 2 or not args[1].lstrip("-").isdigit():
            await _safe_send(tg, chat_id, "user_id must be a number, e.g. .blacklist add 123456789")
            return
        user_id = int(args[1])
        if user_id == cfg.admin_user_id:
            await _safe_send(tg, chat_id, "Refusing to blacklist the admin account.")
            return
        if action == "add":
            added = state.add_to_blacklist(user_id)
            await _safe_send(tg, chat_id, f"{'Added' if added else 'Already blacklisted'}: {user_id}")
        else:
            removed = state.remove_from_blacklist(user_id)
            await _safe_send(tg, chat_id, f"{'Removed' if removed else 'Not blacklisted'}: {user_id}")
        return

    await _safe_send(tg, chat_id, "Unknown command.")


def _admin_group(cfg: Config, _, __, message) -> bool:
    """Match only the admin's own command messages.

    Returning False lets the message fall through to the auto-reply handler
    group, so a stranger typing .status is never dispatched to a command
    handler. This is what keeps admin commands working while the secretary is
    off, and what stops them reaching the AI path.
    """
    if message.from_user.id != cfg.admin_user_id:
        return False
    return bool(ADMIN_COMMAND_RE.match((message.text or "").strip()))


def _auto_group(_, __, ___, message) -> bool:
    """Accept every private text message; should_reply decides eligibility."""
    return True


async def run(cfg: Config) -> None:
    state = State(STATE_PATH, cooldown_seconds=cfg.cooldown_seconds)
    state.prune(time.time())

    log.info(
        "admin=%d enabled=%s blacklisted=%d cooldown=%ds delay=%d-%ds max_concurrent=%d",
        cfg.admin_user_id,
        state.is_enabled(),
        len(state.blacklist_ids()),
        cfg.cooldown_seconds,
        cfg.min_typing_delay,
        cfg.max_typing_delay,
        cfg.max_concurrent,
    )

    async with AIClient(cfg.worker_url, cfg.bearer_token) as ai:
        tg = Client(
            name=cfg.session_name,
            api_id=cfg.api_id,
            api_hash=cfg.api_hash,
            workdir=str(APP_DIR),
        )
        semaphore = asyncio.Semaphore(cfg.max_concurrent)

        async def on_admin(client, message):
            await handle_admin(cfg, state, client, message)

        async def on_auto(client, message):
            decision = should_reply(message, state, cfg.admin_user_id, time.time())
            if not decision.reply:
                log.debug("skipping %d: %s", getattr(message.from_user, "id", 0), decision.reason)
                return
            await deliver(cfg, state, ai, client, message, semaphore)

        # Group 0 first, group 1 second. Pyrogram stops at the first group
        # whose filter matches, so an admin command is consumed by the command
        # handler and can never reach the AI path.
        tg.add_handler(MessageHandler(on_admin, filters.create(_admin_group, "AdminCommand")), group=0)
        tg.add_handler(MessageHandler(on_auto, filters.create(_auto_group, "AutoReply")), group=1)

        log.info("secretary started")
        await tg.start()
        await tg.idle()
        log.info("secretary stopped")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    try:
        cfg = load_config()
    except ConfigError as exc:
        log.error("%s", exc)
        sys.exit(1)
    try:
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        log.info("interrupted")


if __name__ == "__main__":
    main()
```

Three details in that block are load-bearing:

- `on_admin` and `on_auto` are nested closures so they can reach `cfg`,
  `state`, and `ai`. Pyrogram passes only `(client, message)` to a handler, so
  without the closure there is no way to hand the config down.
- `filters.create(...)` wraps the plain callables. Pyrogram's builtin filter
  DSL has no operator that means "fall through when false", so a callable
  filter is the only way to express "this group declines, let the next one
  try".
- `REPLY_COUNT` and `START_TIME` are module-level, and `deliver` declares
  `global REPLY_COUNT` so the increment survives.

- [ ] **Step 4: Run the typing tests to verify they pass**

```bash
pytest tests/test_typing.py -v
```

Expected: all 6 pass.

- [ ] **Step 5: Run the full suite**

```bash
pytest -v
```

Expected: 66 passed.

- [ ] **Step 6: Verify the module imports cleanly**

```bash
python -c "import main; print(main.should_reply.__doc__.splitlines()[0])"
```

Expected: `Decide whether to auto-reply. Pure: no I/O, no mutation of state.`

This catches the three-scope corrections above without needing Telegram credentials.

- [ ] **Step 7: Commit**

```bash
git add main.py tests/test_typing.py
git commit -m "feat: add handlers, typing indicator, and lifecycle

The admin command handler is registered first and never calls
should_reply, so .secretary off and .blacklist add keep working while the
secretary is disabled, and the admin's own messages never reach the AI
path. The two-handler split is what makes that structural rather than a
check inside one handler.

The LLM call and the typing delay run concurrently via create_task, so a
fast reply waits out the remainder of the delay and a slow one arrives
while the indicator is still up. The indicator refreshes with jittered
intervals because Telegram's expires after about 5 seconds.

FloodWait is caught on both the send path and the cosmetic typing path;
no code path lets it escape to kill the process.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 8: Cloudflare Worker

**Files:**
- Create: `worker/src/worker.js`
- Create: `worker/wrangler.toml`
- Create: `worker/package.json`
- Create: `worker/README.md`
- Create: `worker/smoke.py`

**Interfaces:**
- Consumes: nothing from the Python side. The contract is the HTTP shape defined in Task 5's payload and in the spec: `POST /chat` with `Authorization: Bearer <token>`, body `{user_id, username, text}`, response `{reply, model, tokens}`.
- Produces: a deployable Worker. `smoke.py` is the operator's manual verification tool and is run against the deployed URL, not in CI.

**The operator must perform the deploy.** This task produces the files; deployment requires the user's Cloudflare account, a real `GEMINI_API_KEY`, and a real KV namespace ID. Do not fabricate a namespace ID — the README's step 3 has the operator read it from `wrangler kv namespace create` output and paste it into `wrangler.toml`.

- [ ] **Step 1: Create `worker/wrangler.toml`**

```toml
name = "telegram-secretary"
main = "src/worker.js"
compatibility_date = "2025-01-01"

# Create the namespace first, then paste the printed id below.
#   npx wrangler kv namespace create CHAT_HISTORY
[[kv_namespaces]]
binding = "CHAT_HISTORY"
id = "REPLACE_WITH_YOUR_KV_NAMESPACE_ID"

[vars]
# Persona for the assistant. Editable without redeploying; keep it short.
SYSTEM_PROMPT = "You are a warm, concise personal assistant replying in Telegram direct messages. Match the language the person writes in. Keep replies under 150 words unless asked for more. No markdown formatting, no headers, no bullet lists - Telegram renders them as plain text."

# Comma-separated fallback chain. The Worker advances down it on 429/404/403
# or an empty response, so a quota-exhausted model never fails the user.
GEMINI_MODELS = "gemini-flash-lite-latest,gemini-flash-latest,gemini-2.5-flash,gemini-2.5-flash-lite,gemini-2.0-flash,gemini-2.0-flash-lite,gemini-pro-latest"

# Fixed-window cap per user, per minute, applied before any LLM call.
RATE_LIMIT_PER_MINUTE = "30"

# Secrets are NOT here. Set them with:
#   npx wrangler secret put BEARER_TOKEN
#   npx wrangler secret put GEMINI_API_KEY
```

- [ ] **Step 2: Create `worker/package.json`**

```json
{
  "name": "telegram-secretary-worker",
  "version": "1.0.0",
  "private": true,
  "type": "module",
  "scripts": {
    "dev": "wrangler dev",
    "deploy": "wrangler deploy"
  },
  "devDependencies": {
    "wrangler": "^4.118.0"
  }
}
```

- [ ] **Step 3: Create `worker/src/worker.js`**

```javascript
// Telegram secretary AI gateway.
//
// Holds the Gemini API key, rate-limits per user, keeps per-user conversation
// history in KV, and returns a single reply string. It never holds Telegram
// credentials and never logs message text.

const MAX_TEXT_LENGTH = 4000;
const HISTORY_TURNS = 20;
const DEFAULT_MODELS =
  'gemini-flash-lite-latest,gemini-flash-latest,gemini-2.5-flash,' +
  'gemini-2.5-flash-lite,gemini-2.0-flash,gemini-2.0-flash-lite,gemini-pro-latest';

// Per-user promise chains, so two concurrent requests for the same user do
// not each read the same history and overwrite one another. Best-effort: two
// requests landing on different isolates can still race, which costs at most
// one turn of history. A Durable Object would be required to close that fully.
const userQueues = new Map();

function enqueue(userId, task) {
  const previous = userQueues.get(userId) || Promise.resolve();
  const next = previous.then(task, task);
  userQueues.set(
    userId,
    next.catch(() => {}).then(() => {
      if (userQueues.get(userId) === next) userQueues.delete(userId);
    }),
  );
  return next;
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

// Length-safe comparison, so a wrong-length token does not return early and
// leak its length through response timing.
function tokenMatches(expected, presented) {
  if (typeof presented !== 'string' || presented.length !== expected.length) return false;
  let diff = 0;
  for (let i = 0; i < expected.length; i += 1) {
    diff |= expected.charCodeAt(i) ^ presented.charCodeAt(i);
  }
  return diff === 0;
}

function extractToken(request) {
  const header = request.headers.get('Authorization') || '';
  return header.startsWith('Bearer ') ? header.slice(7).trim() : null;
}

async function checkRateLimit(env, userId) {
  const limit = parseInt(env.RATE_LIMIT_PER_MINUTE || '30', 10);
  const window = Math.floor(Date.now() / 60000);
  const key = `rl:${userId}:${window}`;
  const current = parseInt((await env.CHAT_HISTORY.get(key)) || '0', 10);
  if (current >= limit) return false;
  await env.CHAT_HISTORY.put(key, String(current + 1), { expirationTtl: 120 });
  return true;
}

async function readHistory(env, userId) {
  try {
    const raw = await env.CHAT_HISTORY.get(`hist:${userId}`);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

async function writeHistory(env, userId, history) {
  const trimmed = history.slice(-HISTORY_TURNS * 2);
  try {
    await env.CHAT_HISTORY.put(`hist:${userId}`, JSON.stringify(trimmed));
  } catch (err) {
    console.error('KV write failed:', err && err.message);
  }
}

function toContents(history, text) {
  const contents = history
    .filter((turn) => turn && (turn.role === 'user' || turn.role === 'model') && typeof turn.text === 'string')
    .map((turn) => ({
      role: turn.role,
      parts: [{ text: turn.text.slice(0, MAX_TEXT_LENGTH) }],
    }));
  contents.push({ role: 'user', parts: [{ text }] });
  return contents;
}

async function askGemini(env, contents) {
  const models = String(env.GEMINI_MODELS || DEFAULT_MODELS)
    .split(',')
    .map((m) => m.trim())
    .filter(Boolean);

  let lastError = 'no models configured';
  for (const model of models) {
    try {
      const response = await fetch(
        `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'x-goog-api-key': env.GEMINI_API_KEY },
          body: JSON.stringify({
            systemInstruction: { parts: [{ text: env.SYSTEM_PROMPT || 'You are a helpful assistant.' }] },
            contents,
            generationConfig: { maxOutputTokens: 800, temperature: 0.7 },
          }),
        },
      );

      if (!response.ok) {
        // 429 quota, 404 retired model, 403 disabled: advance to the next one.
        lastError = `${model} unavailable (${response.status})`;
        if (response.status === 429 || response.status === 404 || response.status === 403) continue;
        lastError = `${model} error (${response.status})`;
        continue;
      }

      const data = await response.json();
      const parts = data?.candidates?.[0]?.content?.parts || [];
      const text = parts.map((p) => p.text || '').join('').trim();
      if (text) {
        return { text, model, tokens: data.usageMetadata?.totalTokenCount || 0 };
      }
      lastError = `${model} returned empty`;
    } catch (err) {
      lastError = err && err.message ? err.message : 'fetch failed';
    }
  }
  throw new Error(lastError);
}

async function handleChat(request, env) {
  const token = extractToken(request);
  if (!env.BEARER_TOKEN || !tokenMatches(env.BEARER_TOKEN, token)) {
    return json({ error: 'unauthorized' }, 401);
  }

  let body;
  try {
    body = await request.json();
  } catch {
    return json({ error: 'invalid JSON body' }, 400);
  }

  const userId = body?.user_id;
  const text = typeof body?.text === 'string' ? body.text.trim() : '';
  if (typeof userId !== 'number' || !Number.isFinite(userId)) {
    return json({ error: 'user_id must be a number' }, 400);
  }
  if (!text) {
    return json({ error: 'text must be a non-empty string' }, 400);
  }
  if (text.length > MAX_TEXT_LENGTH) {
    return json({ error: `text exceeds ${MAX_TEXT_LENGTH} characters` }, 400);
  }
  if (!env.GEMINI_API_KEY) {
    console.error('GEMINI_API_KEY is not set');
    return json({ error: 'server misconfigured' }, 500);
  }

  if (!(await checkRateLimit(env, userId))) {
    return json({ error: 'rate limit exceeded' }, 429);
  }

  return enqueue(userId, async () => {
    const history = await readHistory(env, userId);
    try {
      const result = await askGemini(env, toContents(history, text));
      history.push({ role: 'user', text: text.slice(0, MAX_TEXT_LENGTH) });
      history.push({ role: 'model', text: result.text });
      await writeHistory(env, userId, history);
      console.log(`user=${userId} model=${result.model} tokens=${result.tokens}`);
      return json({ reply: result.text, model: result.model, tokens: result.tokens });
    } catch (err) {
      // Never echo the API key or the message text.
      console.error('gemini failed:', err && err.message);
      return json({ error: 'upstream unavailable' }, 502);
    }
  });
}

export default {
  async fetch(request, env) {
    if (request.method === 'GET' && new URL(request.url).pathname === '/health') {
      return json({ ok: true, hasKey: Boolean(env.GEMINI_API_KEY) });
    }
    if (request.method !== 'POST') {
      return json({ error: 'method not allowed' }, 405);
    }
    if (new URL(request.url).pathname !== '/chat') {
      return json({ error: 'not found' }, 404);
    }
    try {
      return await handleChat(request, env);
    } catch (err) {
      console.error('unhandled worker error:', err && err.message);
      return json({ error: 'internal error' }, 500);
    }
  },
};
```

- [ ] **Step 4: Create `worker/README.md`**

````markdown
# Worker deploy

Prerequisites: Node 18+, a Cloudflare account, and a Google AI Studio API key.

```bash
npm install
npx wrangler login
```

## 1. Create the KV namespace

```bash
npx wrangler kv namespace create CHAT_HISTORY
```

The output includes an `id`. Paste it into `wrangler.toml` in place of
`REPLACE_WITH_YOUR_KV_NAMESPACE_ID`.

## 2. Set the secrets

```bash
npx wrangler secret put GEMINI_API_KEY   # paste the Google AI Studio key
npx wrangler secret put BEARER_TOKEN     # must equal the bot's .env value
```

Generate the token with:

```bash
openssl rand -hex 32
```

`BEARER_TOKEN` is the only thing standing between a public `workers.dev` URL
and your Gemini quota. A 32-byte hex string is 64 characters of entropy.

## 3. Deploy

```bash
npm run deploy
```

Wrangler prints the deployed URL, something like
`https://telegram-secretary.<subdomain>.workers.dev`.

## 4. Verify

```bash
python smoke.py https://telegram-secretary.<subdomain>.workers.dev/chat
```

Expected: a reply from Gemini, printed to stdout. If this fails, the Worker or
the Gemini key is wrong and there is no point debugging the Telegram side yet.

`GET /health` returns `{"ok":true,"hasKey":true}` and is safe to curl.
````

- [ ] **Step 5: Create `worker/smoke.py`**

```python
#!/usr/bin/env python3
"""Manual smoke test against a deployed Worker.

    python smoke.py https://your-worker.workers.dev/chat
    python smoke.py https://your-worker.workers.dev/chat --token abc123

Reads BEARER_TOKEN from the environment or from ../.env. Prints the reply.
Not part of the automated suite: it needs a real Worker and a real Gemini key.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

try:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Send one test message to the Worker.")
    parser.add_argument("url", help="Full Worker URL including the /chat path")
    parser.add_argument("--token", default=os.getenv("BEARER_TOKEN", ""))
    parser.add_argument("--user-id", type=int, default=1)
    parser.add_argument("--text", default="Say hello in one short sentence.")
    args = parser.parse_args()

    if not args.token:
        print("No bearer token. Pass --token or set BEARER_TOKEN.", file=sys.stderr)
        return 2

    try:
        response = httpx.post(
            args.url,
            json={"user_id": args.user_id, "username": "smoke", "text": args.text},
            headers={"Authorization": f"Bearer {args.token}"},
            timeout=60.0,
        )
    except httpx.HTTPError as exc:
        print(f"Could not reach the Worker: {type(exc).__name__}", file=sys.stderr)
        return 1

    if response.status_code != 200:
        print(f"HTTP {response.status_code}: {response.text[:400]}", file=sys.stderr)
        return 1

    body = response.json()
    print(f"model:  {body.get('model', '?')}")
    print(f"tokens: {body.get('tokens', '?')}")
    print(f"reply:  {body.get('reply', '')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 6: Syntax-check the Worker**

```bash
cd worker
node --check src/worker.js
```

Expected: no output, exit 0. This catches syntax errors without deploying.

- [ ] **Step 7: Sanity-check the JSON config**

```bash
node -e "JSON.parse(require('fs').readFileSync('package.json','utf8')); console.log('package.json ok')"
```

Expected: `package.json ok`.

- [ ] **Step 8: Commit**

```bash
git add worker/
git commit -m "feat: add Cloudflare Worker gateway

Holds the Gemini key, applies a per-user fixed-window rate limit before any
LLM call, keeps a 20-turn history per user in KV, and falls back down a
model chain on 429/404/403 so a quota-exhausted model never fails the user.

Per-user promise chains serialize the KV read-modify-write, so two
concurrent messages from the same person do not overwrite each other's
history. This is best-effort across isolates and can cost one turn in a
narrow race; a Durable Object would be needed to close it fully.

smoke.py lets the operator verify Gemini and the Worker without touching
Telegram, which is the first thing to check when a reply never arrives.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 9: systemd Unit and Install Script

**Files:**
- Create: `deploy/secretary.service`
- Create: `deploy/install.sh`

**Interfaces:**
- Consumes: the runtime layout from the spec — project at `/opt/telegram-secretary`, venv at `.venv`, state at `state.json`.
- Produces: `/etc/systemd/system/secretary.service` and a one-command installer. The README in Task 10 documents the same paths, so these two must agree exactly.

- [ ] **Step 1: Create `deploy/secretary.service`**

```ini
[Unit]
Description=Telegram Personal Secretary (Pyrogram self-bot)
Documentation=https://github.com/your-org/telegram-secretary
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=secretary
Group=secretary
WorkingDirectory=/opt/telegram-secretary
EnvironmentFile=/opt/telegram-secretary/.env
ExecStart=/opt/telegram-secretary/.venv/bin/python /opt/telegram-secretary/main.py

# Restart=always, not on-failure: a bug that exits cleanly would otherwise
# strand the bot with the service reporting "inactive" and no obvious reason.
Restart=always
RestartSec=10

# Slow start on the first run, when Pyrogram prompts for the login code.
TimeoutStartSec=300
KillSignal=SIGINT
TimeoutStopSec=30

StandardOutput=journal
StandardError=journal
SyslogIdentifier=secretary

# Hardening.
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
MemoryDenyWriteExecute=true

# The only writable paths: the MTProto session file and state.json.
ReadWritePaths=/opt/telegram-secretary

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 2: Create `deploy/install.sh`**

```bash
#!/usr/bin/env bash
# Install and enable the secretary systemd unit. Run as root:
#   sudo bash deploy/install.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/telegram-secretary}"
SERVICE_USER="${SERVICE_USER:-secretary}"
UNIT_PATH="/etc/systemd/system/secretary.service"

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo bash $0" >&2
  exit 1
fi

if [[ ! -f "${APP_DIR}/main.py" ]]; then
  echo "No main.py in ${APP_DIR}. Clone the repo there first." >&2
  exit 1
fi

if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
  echo "Creating system user ${SERVICE_USER}"
  useradd --system --no-create-home --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

if [[ ! -f "${APP_DIR}/.env" ]]; then
  echo "No .env in ${APP_DIR}. Copy .env.example and fill it in first:" >&2
  echo "  cp ${APP_DIR}/.env.example ${APP_DIR}/.env && chmod 600 ${APP_DIR}/.env" >&2
  exit 1
fi

echo "Installing ${UNIT_PATH}"
install -m 0644 "$(dirname "$0")/secretary.service" "${UNIT_PATH}"

# The service user must own the writable paths and read the secrets.
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"
chmod 600 "${APP_DIR}/.env"

systemctl daemon-reload
systemctl enable --now secretary

echo
echo "Installed and started. Follow the logs with:"
echo "  journalctl -fu secretary"
```

- [ ] **Step 3: Make the script executable**

```bash
chmod +x deploy/install.sh
```

- [ ] **Step 4: Verify the unit file**

On the VPS, after copying the files:

```bash
sudo systemd-analyze verify /etc/systemd/system/secretary.service
```

Expected: no output, exit 0. Any warning about an unknown directive means a typo in the file above.

Locally, on a machine without systemd, at minimum:

```bash
grep -c '=' deploy/secretary.service
```

Expected: a count greater than zero, and the three section headers `[Unit]`, `[Service]`, `[Install]` each present:

```bash
grep -E '^\[(Unit|Service|Install)\]$' deploy/secretary.service
```

Expected: exactly three lines.

- [ ] **Step 5: Verify the install script's shell syntax**

```bash
bash -n deploy/install.sh
```

Expected: no output, exit 0.

- [ ] **Step 6: Commit**

```bash
git add deploy/
git commit -m "feat: add hardened systemd unit and installer

Runs as a dedicated unprivileged user, not root. ProtectSystem=strict with
ReadWritePaths limited to the app directory means a code-execution bug in
message handling cannot rewrite the service definition or the .env.

Restart=always rather than on-failure, because a clean sys.exit from a bug
would otherwise leave the bot down with the service merely reporting
inactive and no useful reason in the journal.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Task 10: README and Final Verification

**Files:**
- Create: `README.md`
- Modify: `.env.example` only if the README reveals a missing variable

**Interfaces:**
- Consumes: every file from Tasks 1–9. The README is the operator's contract with the system, so its commands must match the actual unit file and the actual config keys exactly.
- Produces: the operator-facing documentation. This is the last task and the one the user actually reads first.

- [ ] **Step 1: Create `README.md`**

````markdown
# Telegram Personal Secretary

A private AI assistant for your Telegram direct messages. Your personal
account runs as a userbot, reads incoming DMs, forwards the text to a Cloudflare
Worker, and posts the Worker's reply back to the sender.

The LLM key lives only in the Worker. The VPS only ever holds Telegram
credentials and the shared secret.

> **Telegram's Terms of Service prohibit userbots.** Operating one on a
> personal account carries a real risk of the account being restricted or
> banned. The randomized delays, per-user cooldowns, and rate limits below
> reduce heuristic detection; they do not make the approach sanctioned or
> risk-free. Use a real bot account through the Bot API if that trade-off is
> not acceptable for you.

## Architecture

```
Telegram DM  ->  Pyrogram (main.py)  ->  Cloudflare Worker  ->  Gemini
                   |                        |
                   |                        +-- KV: per-user history
                   +-- state.json: enabled flag, blacklist
                   +-- in-memory: per-user cooldowns
```

| File | Role |
|---|---|
| `main.py` | Pyrogram handlers, the decision predicate, typing indicator, lifecycle |
| `ai_client.py` | The only place that makes a network request. Talks to the Worker. |
| `state.py` | Enabled flag, blacklist, cooldowns, atomic persistence |
| `config.py` | Loads and validates `.env` |
| `worker/` | The Cloudflare Worker gateway |
| `deploy/` | systemd unit and installer |
| `tests/` | Unit tests. No Telegram credentials, no network. |

---

# Deploying the Worker

Do this first. There is no point deploying the bot before the Worker answers.

See [`worker/README.md`](worker/README.md) for the full sequence. In short:

```bash
cd worker
npm install
npx wrangler login
npx wrangler kv namespace create CHAT_HISTORY
# paste the printed id into wrangler.toml
npx wrangler secret put GEMINI_API_KEY
npx wrangler secret put BEARER_TOKEN
npm run deploy
```

Keep the `BEARER_TOKEN` value. It goes in the bot's `.env` too.

Verify the Worker before touching Telegram:

```bash
python worker/smoke.py https://<your-worker>.workers.dev/chat
```

---

# Deploying the bot on Ubuntu

Target: Ubuntu 22.04 or newer. Any VPS works; a 512 MB instance is plenty.

## 1. Connect

```bash
ssh root@your-server-ip
```

Work as a normal user afterwards rather than root; only the install step needs sudo.

## 2. Install prerequisites

Ubuntu 22.04 ships Python 3.10. Confirm and install what is missing:

```bash
sudo apt update
sudo apt install -y git python3.10 python3.10-venv ca-certificates
python3 --version      # must be 3.10 or newer
```

## 3. Clone

```bash
sudo mkdir -p /opt
sudo chown "$USER":"$USER" /opt
git clone <your-repo-url> /opt/telegram-secretary
cd /opt/telegram-secretary
```

## 4. Virtualenv and dependencies

```bash
cd /opt/telegram-secretary
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
deactivate
```

## 5. Configuration

```bash
cp .env.example .env
nano .env
chmod 600 .env
```

Fill in `API_ID`, `API_HASH`, `ADMIN_USER_ID`, `WORKER_URL`, and `BEARER_TOKEN`.
Get `API_ID` and `API_HASH` from <https://my.telegram.org>. Get
`ADMIN_USER_ID` from [@userinfobot](https://t.me/userinfobot); it is a number,
not a @username.

`WORKER_URL` is the full URL including the path, for example
`https://telegram-secretary.subdomain.workers.dev/chat`.

## 6. Install the service

```bash
cd /opt/telegram-secretary
sudo bash deploy/install.sh
```

The installer creates the unprivileged `secretary` user, copies the unit into
`/etc/systemd/system/`, sets `.env` to mode 600, and starts the service.

## 7. First run: authorize Telegram

Pyrogram needs your phone number and Telegram login code exactly once. This
creates `secretary.session`. Watch for the prompt:

```bash
sudo journalctl -fu secretary
```

Enter the phone number in international format, then the code Telegram sends
you. After this, startup is fully non-interactive.

If you delete `secretary.session`, the next start asks again.

---

# Managing it over SSH

## Follow the logs

```bash
journalctl -fu secretary              # live, follow
journalctl -u secretary -n 200        # last 200 lines
journalctl -u secretary --since "1 hour ago"
journalctl -u secretary -p err        # errors only
```

## Restart

```bash
sudo systemctl restart secretary
sudo systemctl status secretary
```

## Stop, start, disable

```bash
sudo systemctl stop secretary
sudo systemctl start secretary
sudo systemctl disable --now secretary   # stop and do not start on boot
```

## Update the code

One command, run from anywhere:

```bash
ssh your-server 'cd /opt/telegram-secretary && git pull && .venv/bin/pip install -r requirements.txt -q && sudo systemctl restart secretary'
```

The `systemd` unit is not reinstalled by an update, because it rarely changes.
If `deploy/secretary.service` did change in the update, apply it:

```bash
cd /opt/telegram-secretary
sudo cp deploy/secretary.service /etc/systemd/system/secretary.service
sudo systemctl daemon-reload
sudo systemctl restart secretary
```

## Change the configuration without a redeploy

```bash
scp .env your-server:/tmp/secretary.env
ssh your-server 'sudo install -m 600 -o secretary -g secretary /tmp/secretary.env /opt/telegram-secretary/.env && rm /tmp/secretary.env && sudo systemctl restart secretary'
```

`install -m 600` sets the mode in the same step, so the file is never briefly
world-readable on the server.

---

# Using it

## Admin commands

These work from your own account only, and they keep working while the
secretary is off.

| Command | Effect |
|---|---|
| `.secretary on` | Enable auto-reply. Persists across restarts. |
| `.secretary off` | Disable auto-reply. Persists across restarts. |
| `.blacklist add <user_id>` | Stop replying to a user. |
| `.blacklist remove <user_id>` | Start replying to them again. |
| `.blacklist list` | Show the current blacklist. |
| `.status` | Uptime, toggle state, delays, in-flight count, reply count. |

## How it behaves

- Only private DMs. Groups, supergroups, and channels are ignored.
- Bots and messages with no text are ignored.
- Your own messages never get an auto-reply, so the secretary cannot answer
  itself into a loop.
- Each person gets at most one reply per 30 seconds.
- Before every reply, the typing indicator runs for a random 3 to 7 seconds,
  refreshing roughly every 4. Telegram's indicator lapses after about 5
  seconds, so the refresh is what keeps it visible.
- At most 5 replies are in flight at once. A sixth sender waits.
- `FloodWait` is always absorbed. The process waits and retries rather than
  dying.

---

# Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Service will not start | `.env` missing or invalid | `journalctl -u secretary -n 50` prints the exact variable |
| No replies at all | Secretary is off | `.secretary on` |
| No replies, secretary is on | Worker URL or bearer token mismatch | `python worker/smoke.py <url>` — if that fails, the Worker is the problem |
| Replies but they are wrong or off-persona | `SYSTEM_PROMPT` var in the Worker | Edit it, `cd worker && npm run deploy` |
| Account restricted or warned | Userbot use, inherent risk | See the warning at the top. There is no technical fix. |
| `WorkerError: auth` in the logs | `BEARER_TOKEN` differs between `.env` and the Worker secret | Set both again; they must match exactly |
| Repeated `FloodWait` | Too many replies too fast | Raise `COOLDOWN_SECONDS` in `.env`, restart |
| History is not remembered | KV namespace id is a placeholder | Create the real namespace, paste the id, redeploy |

## Running the tests

```bash
pip install -r requirements-dev.txt
pytest -v
```

No Telegram credentials and no network access required.

## Logs and secrets

The bot logs event names, model names, token counts, and errors. It never logs
message text, your API hash, or the bearer token. `journalctl` output is safe
to paste into an issue.
````

- [ ] **Step 2: Cross-check the README against the real files**

Every command, path, and variable name in the README must exist. Verify mechanically:

```bash
grep -oE '`[A-Z_]{3,}`' README.md | tr -d '`' | sort -u
```

Compare that list against `.env.example` and the unit file. Every uppercase token the README mentions must be either an `.env` key or a systemd directive.

Confirm the paths match `deploy/secretary.service` exactly:

```bash
grep -E '^(WorkingDirectory|EnvironmentFile|ExecStart|ReadWritePaths)=' deploy/secretary.service
```

Expected, matching the README's claims:

```
WorkingDirectory=/opt/telegram-secretary
EnvironmentFile=/opt/telegram-secretary/.env
ExecStart=/opt/telegram-secretary/.venv/bin/python /opt/telegram-secretary/main.py
ReadWritePaths=/opt/telegram-secretary
```

- [ ] **Step 3: Run the full test suite one final time**

```bash
pytest -v
```

Expected: 66 passed, 0 failed, 0 errors.

- [ ] **Step 4: Verify every file the design promised exists**

```bash
ls -1 config.py state.py ai_client.py main.py requirements.txt .env.example README.md \
      worker/src/worker.js worker/wrangler.toml worker/package.json worker/README.md worker/smoke.py \
      deploy/secretary.service deploy/install.sh \
      tests/test_config.py tests/test_state.py tests/test_ratelimit.py \
      tests/test_ai_client.py tests/test_decisions.py tests/test_typing.py
```

Expected: all 20 files listed, no "No such file" errors.

- [ ] **Step 5: Commit**

```bash
git add README.md .env.example
git commit -m "docs: add deployment and operations guide

Leads with the Worker deploy, because there is no point deploying the bot
before the Worker answers. Covers Ubuntu setup, first-run Telegram
authorization, live logs, restarts, and the git-pull update one-liner.

The userbot ToS risk is stated at the top rather than buried, including
the fact that a restriction is not something a delay setting can fix.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Post-Implementation Verification

Run after all ten tasks, before declaring the work done. None of these can be
run from a machine without Telegram credentials, a Cloudflare account, or an
Ubuntu host — say so rather than claiming they passed.

| Check | How | Passes when |
|---|---|---|
| Worker answers | `python worker/smoke.py <url>` | A Gemini reply prints |
| Unauthorized requests rejected | `curl -s -X POST <url> -d '{}'` | `401` |
| Malformed body rejected | `curl -s -X POST <url> -H 'Authorization: Bearer <tok>' -d '{"text":"hi"}'` | `400` |
| Config errors are aggregated | Delete a var from `.env`, run `python main.py` | One error lists every missing name |
| Auth prompt appears once | `sudo systemctl restart secretary` | Prompts for phone and code; second restart does not |
| Auto-reply arrives | Message a second account | Typing indicator, then a reply after 3 to 7s |
| Toggle persists | `.secretary off`, then `sudo systemctl restart secretary` | Still off after restart |
| Blacklist persists | `.blacklist add <id>`, restart | That user still gets no reply |
| Rate limit holds | Send 3 DMs in 10s from one account | One reply, not three |
| Concurrency cap holds | Message from 7 accounts at once | At most 5 typing indicators |
| Unit survives a crash | `sudo kill -9 <pid>`, wait 10s | Back up, no manual action |
| No secrets in logs | `journalctl -u secretary --since today \| grep -iE 'apikey\|api_hash\|bearer'` | Empty |
