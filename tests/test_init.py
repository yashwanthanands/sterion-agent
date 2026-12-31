"""Tests for library imports and CLI startup."""

import os
import site
import subprocess
import sys

import pytest

from sterion_agent import __version__
from sterion_agent.run.utilities import config


def _isolated_env(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.startswith("MSWEA_")}
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        PYTHONUSERBASE=site.USER_BASE,
        PYTHONIOENCODING="cp1252",
        STERION_SILENT_STARTUP="",
        STERION_GLOBAL_CONFIG_DIR=str(tmp_path / "sterion"),
        STERION_CONFIGURED="true",
        STERION_GLOBAL_COST_LIMIT="0",
        STERION_GLOBAL_CALL_LIMIT="0",
    )
    return env


def test_library_import_is_silent_even_with_legacy_config(tmp_path):
    """No banner or warning on library import, including non-UTF8 consoles."""
    env = _isolated_env(tmp_path) | {"MSWEA_MODEL_NAME": "legacy-model"}
    result = subprocess.run(
        [sys.executable, "-c", "import sterion_agent"], capture_output=True, text=True, encoding="cp1252", env=env
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    ("command",),  # noqa: PT006
    [
        (["sterion", "--help"],),
        (["sterion-extra", "--help"],),
        ([sys.executable, "-m", "sterion_agent", "--help"],),
    ],
)
def test_cli_banner_respects_silent_startup(tmp_path, command):
    env = _isolated_env(tmp_path)
    normal = subprocess.run(command, capture_output=True, text=True, encoding="cp1252", env=env, timeout=20)
    silent = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="cp1252",
        env=env | {"STERION_SILENT_STARTUP": "1"},
        timeout=20,
    )
    assert normal.returncode == silent.returncode == 0
    assert normal.stdout.count("S T E R I O N") == 1
    assert __version__ in normal.stdout
    assert "S T E R I O N" not in silent.stdout
    assert "Global cost/call limit" not in normal.stdout + silent.stdout
    assert "Legacy mini-SWE-agent configuration" not in normal.stderr + silent.stderr


@pytest.mark.parametrize(
    ("source",),  # noqa: PT006
    [("directory",), ("platform",), ("environment",), ("both",), ("all",)],
)
def test_legacy_config_warns_once_without_migrating(tmp_path, monkeypatch, capsys, source):
    monkeypatch.setattr(config, "_legacy_config_warned", False)
    monkeypatch.setattr(config.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("STERION_CONFIGURED", "true")
    for key in list(os.environ):
        if key.startswith("MSWEA_"):
            monkeypatch.delenv(key)
    legacy_dir = tmp_path / ".config" / "mini-swe-agent"
    platform_dir = tmp_path / "custom-platform-config" / "mini-swe-agent"

    def fake_user_config_dir(appname):
        assert appname == "mini-swe-agent"
        return str(platform_dir)

    monkeypatch.setattr(config, "user_config_dir", fake_user_config_dir)
    if source in ("directory", "both", "all"):
        legacy_dir.mkdir(parents=True)
        (legacy_dir / ".env").write_text("MSWEA_MODEL_NAME=legacy-file-model\n")
    if source in ("platform", "all"):
        platform_dir.mkdir(parents=True)
        (platform_dir / ".env").write_text("MSWEA_MODEL_NAME=platform-file-model\n")
    if source in ("environment", "both", "all"):
        monkeypatch.setenv("MSWEA_MODEL_NAME", "legacy-env-model")
    new_config = tmp_path / "sterion" / ".env"
    monkeypatch.setattr(config, "global_config_file", new_config)

    config.configure_if_first_time()
    config.configure_if_first_time()

    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.count("Legacy mini-SWE-agent configuration") == 1
    assert "v2_migration.md" in output.err
    assert "legacy-file-model" not in output.err and "legacy-env-model" not in output.err
    assert "platform-file-model" not in output.err
    assert str(platform_dir) not in output.err
    assert not new_config.exists()
    if source in ("directory", "both", "all"):
        assert (legacy_dir / ".env").read_text() == "MSWEA_MODEL_NAME=legacy-file-model\n"
    if source in ("platform", "all"):
        assert (platform_dir / ".env").read_text() == "MSWEA_MODEL_NAME=platform-file-model\n"


def test_no_legacy_config_stays_quiet_until_platform_dir_exists(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "_legacy_config_warned", False)
    monkeypatch.setattr(config.Path, "home", lambda: tmp_path)
    for key in list(os.environ):
        if key.startswith("MSWEA_"):
            monkeypatch.delenv(key)
    platform_dir = tmp_path / "platform-config"
    monkeypatch.setattr(config, "user_config_dir", lambda appname: str(platform_dir))

    config.warn_legacy_config()
    output = capsys.readouterr()
    assert output.out == output.err == ""
    assert not platform_dir.exists()

    platform_dir.mkdir()
    config.warn_legacy_config()
    config.warn_legacy_config()
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.count("Legacy mini-SWE-agent configuration") == 1


@pytest.mark.parametrize(("command",), [(["sterion", "--help"],), (["sterion-extra", "--help"],)])  # noqa: PT006
def test_cli_legacy_warning_with_silent_banner(tmp_path, command):
    env = _isolated_env(tmp_path) | {"MSWEA_MODEL_NAME": "legacy-model", "STERION_SILENT_STARTUP": "1"}
    result = subprocess.run(command, capture_output=True, text=True, encoding="cp1252", env=env, timeout=20)
    assert result.returncode == 0
    assert "S T E R I O N" not in result.stdout
    assert result.stderr.count("Legacy mini-SWE-agent configuration") == 1
    assert "v2_migration.md" in result.stderr
    assert "legacy-model" not in result.stderr


def test_model_import_is_silent_with_limits(tmp_path):
    env = _isolated_env(tmp_path) | {"STERION_GLOBAL_COST_LIMIT": "2.5", "STERION_GLOBAL_CALL_LIMIT": "5"}
    result = subprocess.run(
        [sys.executable, "-c", "import sterion_agent.models"],
        capture_output=True,
        text=True,
        encoding="cp1252",
        env=env,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    ("command",),  # noqa: PT006
    [
        (["sterion", "--help"],),
        ([sys.executable, "-m", "sterion_agent", "--help"],),
        (["sterion-extra", "swebench", "--help"],),
    ],
)
def test_cli_model_limits_follow_silent_startup(tmp_path, command):
    env = _isolated_env(tmp_path) | {"STERION_GLOBAL_COST_LIMIT": "2.5", "STERION_GLOBAL_CALL_LIMIT": "5"}
    normal = subprocess.run(command, capture_output=True, text=True, encoding="cp1252", env=env, timeout=20)
    silent = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="cp1252",
        env=env | {"STERION_SILENT_STARTUP": "1"},
        timeout=20,
    )
    assert normal.returncode == silent.returncode == 0
    assert normal.stdout.count("Global cost/call limit: $2.5000 / 5") == 1
    assert "Global cost/call limit" not in silent.stdout
    assert "Global cost/call limit" not in normal.stderr + silent.stderr


def test_extra_config_help_works_with_invalid_model_limits(tmp_path):
    env = _isolated_env(tmp_path) | {"STERION_GLOBAL_COST_LIMIT": "invalid"}
    result = subprocess.run(
        ["sterion-extra", "config", "--help"],
        capture_output=True,
        text=True,
        encoding="cp1252",
        env=env,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "Global cost/call limit" not in result.stdout
