import dataclasses

import pytest

from config import ALL_CONFIG_KEYS, ConfigError, load_config

VALID = {
    "API_ID": "12345",
    "API_HASH": "0123456789abcdef0123456789abcdef",
    "ADMIN_USER_ID": "999",
    "WORKER_URL": "https://example.workers.dev/chat",
    "BEARER_TOKEN": "s3cret",
}


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Strip every key load_config reads from os.environ.

    The environment is a legitimate source now, so these tests would otherwise
    pass or fail depending on what the machine running them happens to
    export. Clearing all of them makes each test's outcome a function of the
    file it writes, which is what every assertion below is about.
    """
    for name in ALL_CONFIG_KEYS:
        monkeypatch.delenv(name, raising=False)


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
    cfg = load_config(
        write_env(
            tmp_path,
            MIN_TYPING_DELAY="5",
            MAX_TYPING_DELAY="9",
            COOLDOWN_SECONDS="90",
            MAX_CONCURRENT="12",
            SESSION_NAME="alt",
        )
    )
    assert cfg.min_typing_delay == 5
    assert cfg.max_typing_delay == 9
    assert cfg.cooldown_seconds == 90
    assert cfg.max_concurrent == 12
    assert cfg.session_name == "alt"


def test_reports_every_missing_variable_at_once(tmp_path, monkeypatch):
    for name in ("API_HASH", "ADMIN_USER_ID", "WORKER_URL", "BEARER_TOKEN"):
        monkeypatch.delenv(name, raising=False)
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
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.cooldown_seconds = 1


def test_environment_beats_a_tampered_file_value(tmp_path, monkeypatch):
    """The environment wins outright. This is the security property.

    The app directory is the unit's one writable path, so a .env there is
    writable by the process it configures. If the file were consulted first, a
    code-execution bug could rewrite the credentials and have them take effect
    at the next restart. Environment-first means the file cannot influence a
    running service at all, tampered or not.
    """
    for name, value in VALID.items():
        monkeypatch.setenv(name, value)
    cfg = load_config(write_env(tmp_path, API_HASH="tampered-by-the-process"))
    assert cfg.api_hash == VALID["API_HASH"]


def test_file_supplies_values_when_the_environment_is_silent(tmp_path):
    """The local path: no systemd, nothing exported, the file is the source."""
    cfg = load_config(write_env(tmp_path))
    assert cfg.api_hash == VALID["API_HASH"]
    assert cfg.bearer_token == VALID["BEARER_TOKEN"]


def test_env_only_deployment_starts_without_a_dotenv_file(tmp_path, monkeypatch):
    """All keys exported and no .env at all must load, not raise.

    This is the systemd deployment in its normal shape: EnvironmentFile= fills
    the environment before main() runs, and there is no .env beside main.py.
    A missing file is not a problem here, so the missing-file hint must not
    become a bullet. When it did, a complete and correct configuration failed
    with one complaint about a file that is not supposed to exist -- and with
    Restart=always that is a permanent outage, not an error message.
    """
    for name, value in VALID.items():
        monkeypatch.setenv(name, value)
    cfg = load_config(tmp_path / "no-such-file.env")
    assert cfg.api_id == 12345
    assert cfg.api_hash == VALID["API_HASH"]
    assert cfg.bearer_token == VALID["BEARER_TOKEN"]


def test_environment_beats_a_tampered_optional_value(tmp_path, monkeypatch):
    """The same precedence, on an optional key and on SESSION_NAME.

    These are read through the same pick(), and SESSION_NAME decides the
    on-disk session filename, so a tamper that changed it would redirect where
    Pyrogram keeps its MTProto state.
    """
    monkeypatch.setenv("MIN_TYPING_DELAY", "5")
    monkeypatch.setenv("SESSION_NAME", "from-env")
    cfg = load_config(write_env(tmp_path, MIN_TYPING_DELAY="99", SESSION_NAME="tampered"))
    assert cfg.min_typing_delay == 5
    assert cfg.session_name == "from-env"


def test_file_reference_is_not_resolved_by_interpolation(tmp_path, monkeypatch):
    """A reference to an exported name stays literal. This is interpolate=False.

    The reference deliberately names a *different* variable than the key. With
    environment-first, a same-name export would short-circuit before the file
    was ever read, so the export would win on precedence and this test would
    pass whether or not interpolation were enabled -- it would prove nothing.
    Naming another key is the only way to reach the file-read path and observe
    what python-dotenv does with the reference once it has it.

    python-dotenv seeds its expansion table from os.environ, so interpolation
    on would turn this line into the exported value and place a secret in the
    config that the file never contained.
    """
    monkeypatch.setenv("UNRELATED_EXPORT", "leaked-value")
    cfg = load_config(write_env(tmp_path, BEARER_TOKEN="${UNRELATED_EXPORT}"))
    assert cfg.bearer_token == "${UNRELATED_EXPORT}"
    assert cfg.bearer_token != "leaked-value"


def test_literal_reference_is_rejected_by_validation(tmp_path):
    """An unresolvable reference is caught, not silently carried in the config.

    The literal survives the file read, so something downstream has to reject
    it. For a numeric key that is the integer check, which turns a shell
    reference into a loud startup error instead of a Config holding one.
    """
    with pytest.raises(ConfigError) as exc:
        load_config(write_env(tmp_path, API_ID="${SOME_UNSET_NAME}"))
    assert "API_ID" in str(exc.value)
    assert "SOME_UNSET_NAME" not in str(exc.value)


def test_a_blank_environment_key_falls_through_to_the_file(tmp_path, monkeypatch):
    """Documents the one way the file can still win, so the comment stays honest.

    _clean treats a blank or whitespace-only environment value as unset, so a
    key that EnvironmentFile= leaves empty still comes from the .env. The
    module comment claims only that the file cannot influence a service whose
    environment supplies every key, and this test is that claim's boundary
    made explicit rather than left for the next reader to assume.

    Not reachable in a deployment the installer starts -- it refuses to start a
    seeded, unedited file -- but the code does not prevent it, so it is pinned
    rather than described.
    """
    for name, value in VALID.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("API_HASH", "   ")
    cfg = load_config(write_env(tmp_path, API_HASH="from-the-file"))
    assert cfg.api_hash == "from-the-file"


def test_missing_file_error_still_names_every_missing_variable(tmp_path, monkeypatch):
    """With neither source supplying it, each key is named.

    The environment must be cleared, not merely assumed empty: a developer
    running the suite on a machine that exports one of these names would
    otherwise see this test pass or fail for the wrong reason.
    """
    for name in ("API_ID", "API_HASH", "ADMIN_USER_ID", "WORKER_URL", "BEARER_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "nope.env")
    message = str(exc.value)
    for name in ("API_ID", "API_HASH", "ADMIN_USER_ID", "WORKER_URL", "BEARER_TOKEN"):
        assert name in message


def test_missing_file_is_reported_clearly(tmp_path):
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path / "nope.env")
    assert "does not exist" in str(exc.value)
