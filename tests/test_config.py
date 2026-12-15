"""Configuração: validação, mensagens com o nome da variável e valores padrão."""

from pathlib import Path

import pytest

from app.config import DEFAULT_URGENT_WINDOW, Settings
from app.domain.exceptions import ConfigurationError, ValidationError
from app.domain.validation import ensure_finite_number


def test_defaults_when_environment_is_empty():
    s = Settings.from_env({})
    assert s.urgent_window_minutes == DEFAULT_URGENT_WINDOW == 30.0
    assert s.log_level == "INFO" and s.log_json is True
    assert s.db_path.name == "taskmind.db" and s.data_dir.name == "data"


def test_valid_values_are_applied():
    s = Settings.from_env(
        {
            "TASKMIND_URGENT_WINDOW": "45.5",
            "TASKMIND_LOG_LEVEL": "debug",
            "TASKMIND_LOG_JSON": "no",
            "TASKMIND_DB_PATH": "x/y.db",
            "TASKMIND_DATA_DIR": "dados",
        }
    )
    assert (s.urgent_window_minutes, s.log_level, s.log_json) == (45.5, "DEBUG", False)
    assert s.db_path == Path("x/y.db") and s.data_dir == Path("dados")


@pytest.mark.parametrize("raw", ["0", "0.0", "30", "1e3"])
def test_window_accepts_non_negative_finite_numbers(raw):
    assert Settings.from_env({"TASKMIND_URGENT_WINDOW": raw}).urgent_window_minutes >= 0


@pytest.mark.parametrize("raw", ["-5", "-0.1", "nan", "inf", "-inf", "abc", "", "  "])
def test_invalid_window_names_the_variable(raw):
    with pytest.raises(ConfigurationError, match="TASKMIND_URGENT_WINDOW"):
        Settings.from_env({"TASKMIND_URGENT_WINDOW": raw})


@pytest.mark.parametrize("raw", ["VERBOSE", "", "10", "warn"])
def test_invalid_log_level_lists_valid_ones(raw):
    with pytest.raises(ConfigurationError, match="TASKMIND_LOG_LEVEL.*CRITICAL"):
        Settings.from_env({"TASKMIND_LOG_LEVEL": raw})


@pytest.mark.parametrize(
    "raw,expected", [("1", True), ("TRUE", True), ("on", True), ("0", False), ("False", False), ("off", False)]
)
def test_log_json_flag_variants(raw, expected):
    assert Settings.from_env({"TASKMIND_LOG_JSON": raw}).log_json is expected


def test_invalid_log_json_flag_is_rejected_instead_of_silently_true():
    with pytest.raises(ConfigurationError, match="TASKMIND_LOG_JSON"):
        Settings.from_env({"TASKMIND_LOG_JSON": "talvez"})


def test_direct_construction_is_validated_too():
    ok = dict(db_path=Path("a.db"), data_dir=Path("d"), log_level="warning", log_json=False, urgent_window_minutes=10)
    assert Settings(**ok).log_level == "WARNING"
    for bad in (
        {"urgent_window_minutes": -1},
        {"urgent_window_minutes": float("nan")},
        {"urgent_window_minutes": True},
        {"log_level": "LOUD"},
        {"log_json": "yes"},
    ):
        with pytest.raises(ConfigurationError):
            Settings(**{**ok, **bad})


def test_configuration_error_is_a_validation_error():
    assert issubclass(ConfigurationError, ValidationError)


@pytest.mark.parametrize("bad", [None, "10", float("nan"), float("inf"), float("-inf"), True, [1]])
def test_ensure_finite_number_rejects_non_finite_and_non_numbers(bad):
    with pytest.raises(ValidationError, match="current_time"):
        ensure_finite_number(bad, "current_time")


def test_ensure_finite_number_minimum_and_passthrough():
    assert ensure_finite_number(0, "w", minimum=0) == 0
    assert ensure_finite_number(2.5, "w") == 2.5
    with pytest.raises(ValidationError, match=">= 0"):
        ensure_finite_number(-0.001, "w", minimum=0)


def test_retention_days():
    assert Settings.from_env({}).retention_days == 90
    assert Settings.from_env({"TASKMIND_RETENTION_DAYS": "0"}).retention_days == 0
    for bad in ("-1", "1.5", "x", "", "999999"):
        with pytest.raises(ConfigurationError, match="TASKMIND_RETENTION_DAYS"):
            Settings.from_env({"TASKMIND_RETENTION_DAYS": bad})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TASKMIND_DB_PATH", ""),
        ("TASKMIND_DATA_DIR", " "),
        ("TASKMIND_API_URL", "http://host:abc"),
        ("TASKMIND_API_URL", "http://[::1"),
        ("TASKMIND_API_URL", "http://a b"),
        ("TASKMIND_API_EPOCH", "0001-01-01T00:00:00+05:00"),
    ],
)
def test_values_that_would_only_fail_later_are_refused_at_startup(name, value):
    with pytest.raises(ConfigurationError, match="inválida"):
        Settings.from_env({name: value})
