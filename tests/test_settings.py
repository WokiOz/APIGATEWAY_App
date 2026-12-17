from pathlib import Path

import pytest

from apigw.settings import Settings, SettingsError


def test_defaults():
    settings = Settings.from_env({})
    assert settings.port == 18007
    assert settings.host == "127.0.0.1"
    assert settings.config_dir == Path("config")
    assert settings.log_level == "INFO"
    assert settings.watch_polling is False
    assert settings.cache_dir == Path("cache")
    assert settings.cache_max_mb == 500


def test_the_cache_settings_come_from_the_environment():
    settings = Settings.from_env({"CACHE_DIR": "/code/cache", "CACHE_MAX_MB": "2000"})
    assert settings.cache_dir == Path("/code/cache")
    assert settings.cache_max_mb == 2000
    assert Settings.from_env({"CACHE_DIR": "  "}).cache_dir == Path("cache")  # vide : le défaut


def test_values_come_from_the_environment():
    settings = Settings.from_env(
        {
            "PORT": "9000",
            "HOST": "0.0.0.0",
            "CONFIG_DIR": "/code/config",
            "LOG_LEVEL": "debug",
            "WATCH_POLLING": "true",
            "MAX_BODY_MB": "2",
        }
    )
    assert settings.port == 9000
    assert settings.host == "0.0.0.0"
    assert settings.config_dir == Path("/code/config")
    assert settings.log_level == "DEBUG"
    assert settings.watch_polling is True
    assert settings.max_body_mb == 2


@pytest.mark.parametrize(
    ("env", "variable"),
    [
        ({"PORT": "abc"}, "PORT"),
        ({"PORT": "0"}, "PORT"),
        ({"PORT": "70000"}, "PORT"),
        ({"LOG_LEVEL": "LOUD"}, "LOG_LEVEL"),
        ({"WATCH_POLLING": "maybe"}, "WATCH_POLLING"),
        ({"RELOAD_INTERVAL_S": "1"}, "RELOAD_INTERVAL_S"),
        ({"CACHE_MAX_MB": "0"}, "CACHE_MAX_MB"),
        ({"CACHE_MAX_MB": "lots"}, "CACHE_MAX_MB"),
    ],
)
def test_invalid_values_name_the_variable(env, variable):
    with pytest.raises(SettingsError, match=variable):
        Settings.from_env(env)
