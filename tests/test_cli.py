# SPDX-FileCopyrightText: 2026 Ippocra S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Sentinel CLI argument parser."""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import types
from pathlib import Path

import pytest

# Ensure the source tree is on sys.path so the module can be imported.
SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from sentinel.cli import ServerURL, build_parser, cmd_probe_llm
from sentinel.config import DEFAULT_CONFIG_PATH, Config

# ── Parser construction ───────────────────────────────────────────


class TestParserConstruction:
    """Verify that the parser can be built and exposes expected subcommands."""

    def test_parser_has_expected_subcommands(self):
        parser = build_parser()
        # Find the SubParsersAction (the one with a dict of choices).
        sub_actions = [
            a
            for a in parser._actions
            if hasattr(a, "choices") and isinstance(a.choices, dict)
        ]
        assert len(sub_actions) == 1
        choices = sub_actions[0].choices
        expected = {
            "enroll",
            "run-once",
            "probe-llm",
            "collect-hardware",
            "backup-now",
            "restore",
            "daemon",
            "service",
            "updates",
            "status",
            "logs",
            "doctor",
        }
        assert set(choices.keys()) == expected

    def test_parser_has_global_options(self):
        parser = build_parser()
        option_strings = [
            flag for action in parser._actions for flag in action.option_strings
        ]
        assert "--config" in option_strings
        assert "--log-level" in option_strings
        assert "--version" in option_strings
        assert "-h" in option_strings or "--help" in option_strings


# ── ServerURL type ────────────────────────────────────────────────


class TestServerURL:
    def test_valid_http(self):
        result = ServerURL("http://example.com")
        assert str(result) == "http://example.com"

    def test_valid_https(self):
        result = ServerURL("https://mothership.example.com/api")
        assert str(result) == "https://mothership.example.com/api"

    def test_invalid_no_scheme(self):
        with pytest.raises(Exception) as exc_info:
            ServerURL("mothership.example.com")
        assert "must include a scheme" in str(exc_info.value)

    def test_invalid_ftp_scheme(self):
        with pytest.raises(Exception) as exc_info:
            ServerURL("ftp://example.com")
        assert "must include a scheme" in str(exc_info.value)


# ── Subcommand argument parsing ───────────────────────────────────


class TestSubcommandParsing:
    def test_enroll_requires_server_and_code(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["enroll", "--code", "ABCD"])
        assert exc.value.code == 2

    def test_enroll_server_validation(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["enroll", "--server", "badurl", "--code", "XYZ"])
        assert exc.value.code == 2

    def test_enroll_parsed(self):
        parser = build_parser()
        args = parser.parse_args(
            ["enroll", "--server", "https://example.com", "--code", "ABCD"]
        )
        assert args.command == "enroll"
        assert args.server == "https://example.com"
        assert args.code == "ABCD"

    def test_probe_llm_default_ports(self):
        parser = build_parser()
        args = parser.parse_args(["probe-llm"])
        assert args.ports is None

    def test_probe_llm_custom_ports(self):
        parser = build_parser()
        args = parser.parse_args(["probe-llm", "--ports", "8888", "8000"])
        assert args.ports == [8888, 8000]

    def test_probe_llm_urls(self):
        parser = build_parser()
        args = parser.parse_args(
            ["probe-llm", "--urls", "http://a", "http://b"]
        )
        assert args.urls == ["http://a", "http://b"]

    def test_service_requires_action(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["service"])
        assert exc.value.code == 2

    def test_service_invalid_action(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["service", "--action", "foo"])
        assert exc.value.code == 2

    def test_service_install_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["service", "--action", "install"])
        assert args.command == "service"
        assert args.action == "install"
        assert args.yes is False
        assert args.no_enable is False

    def test_service_install_yes_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["service", "--action", "install", "--yes"])
        assert args.yes is True
        assert args.no_enable is False

    def test_service_install_no_enable_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["service", "--action", "install", "--no-enable"])
        assert args.yes is False
        assert args.no_enable is True

    def test_updates_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["updates"])
        assert args.command == "updates"
        assert args.upgrade_command is None  # auto-detected from install layout
        assert args.skip_package_upgrade is False
        assert args.no_restart is False

    def test_updates_flags_parsed(self):
        parser = build_parser()
        args = parser.parse_args(
            [
                "updates",
                "--upgrade-command",
                "python -m pip install --upgrade ilai-sentinel",
                "--skip-package-upgrade",
                "--no-restart",
            ]
        )
        assert args.upgrade_command == "python -m pip install --upgrade ilai-sentinel"
        assert args.skip_package_upgrade is True
        assert args.no_restart is True

    def test_run_once_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["run-once"])
        assert args.command == "run-once"

    def test_collect_hardware_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["collect-hardware"])
        assert args.command == "collect-hardware"

    def test_daemon_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["daemon"])
        assert args.command == "daemon"

    def test_status_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["status"])
        assert args.command == "status"

    def test_logs_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["logs", "-n", "25", "--since", "1 hour ago"])
        assert args.command == "logs"
        assert args.lines == 25
        assert args.since == "1 hour ago"
        assert args.follow is False

    def test_logs_follow_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["logs", "--follow"])
        assert args.lines == 100
        assert args.follow is True

    def test_doctor_parsed(self):
        parser = build_parser()
        args = parser.parse_args(["doctor"])
        assert args.command == "doctor"

    def test_global_config_on_subcommand(self):
        # --config and --log-level are top-level options. They must be placed
        # before the subcommand name in argparse's positional-subparser model.
        parser = build_parser()
        args = parser.parse_args(
            ["--config", "/tmp/test.toml", "--log-level", "DEBUG", "daemon"]
        )
        assert args.command == "daemon"
        assert args.config == "/tmp/test.toml"
        assert args.log_level == "DEBUG"

    def test_no_command_shows_help(self):
        parser = build_parser()
        # argparse raises SystemExit(0) for --help, but for missing command
        # it also prints help and exits with 0 (since we handle it in main).
        # parse_args alone just sets dest=None; main() handles printing.
        args = parser.parse_args([])
        assert args.command is None

    def test_help_flag_exits_0(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["--help"])
        assert exc.value.code == 0

    def test_subcommand_help_exits_0(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["enroll", "--help"])
        assert exc.value.code == 0


# ── Function dispatch ─────────────────────────────────────────────


class TestFunctionDispatch:
    """Verify that each subparser is wired to the correct command function."""

    def _get_func(self, subcommand: str):
        parser = build_parser()
        # Find the SubParsersAction.
        sub_actions = [
            a
            for a in parser._actions
            if hasattr(a, "choices") and isinstance(a.choices, dict)
        ]
        return sub_actions[0].choices[subcommand]._defaults["func"]

    def test_enroll_func(self):
        from sentinel.cli import cmd_enroll

        assert self._get_func("enroll") is cmd_enroll

    def test_run_once_func(self):
        from sentinel.cli import cmd_run_once

        assert self._get_func("run-once") is cmd_run_once

    def test_probe_llm_func(self):
        assert self._get_func("probe-llm") is cmd_probe_llm

    def test_collect_hardware_func(self):
        from sentinel.cli import cmd_collect_hardware

        assert self._get_func("collect-hardware") is cmd_collect_hardware

    def test_daemon_func(self):
        from sentinel.cli import cmd_daemon

        assert self._get_func("daemon") is cmd_daemon

    def test_service_func(self):
        from sentinel.cli import cmd_service

        assert self._get_func("service") is cmd_service

    def test_updates_func(self):
        from sentinel.cli import cmd_updates

        assert self._get_func("updates") is cmd_updates

    def test_status_func(self):
        from sentinel.cli import cmd_status

        assert self._get_func("status") is cmd_status

    def test_logs_func(self):
        from sentinel.cli import cmd_logs

        assert self._get_func("logs") is cmd_logs

    def test_doctor_func(self):
        from sentinel.cli import cmd_doctor

        assert self._get_func("doctor") is cmd_doctor


# ── Config path consistency ───────────────────────────────────────


class TestConfigPathConsistency:
    """Commands should agree on the same implicit config file."""

    def test_enroll_persists_to_explicit_config_path(self, tmp_path, monkeypatch):
        from sentinel import cli

        token_file = tmp_path / "device.token"
        queue_file = tmp_path / "queue.db"
        backup_dir = tmp_path / "backups"
        explicit_config = tmp_path / "custom.toml"
        saved_paths = []

        config = Config()
        config.auth.token_file = str(token_file)
        config.queue.path = str(queue_file)
        config.backup.workdir = str(backup_dir)

        class FakeClient:
            def __init__(self, server_url, token):
                self.server_url = server_url
                self.token = token

            def enroll(self, **kwargs):
                return {"device_token": "secret-token", "device_id": "device-123"}

        def fake_save_config(config, path=None):
            saved_paths.append(path)
            return path

        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        monkeypatch.setattr(cli, "collect_raw", lambda: {"raw": {"hermes_version": "test"}})
        monkeypatch.setattr(cli, "SentinelClient", FakeClient)
        monkeypatch.setattr(cli, "save_config", fake_save_config)

        args = argparse.Namespace(
            config=str(explicit_config), server="https://example.com", code="ABCD"
        )

        cli.cmd_enroll(args)

        assert saved_paths == [explicit_config]

    def test_status_reports_same_default_config_path_used_by_loader(
        self, tmp_path, monkeypatch, capsys
    ):
        from sentinel import cli

        config = Config()
        config.auth.token_file = str(tmp_path / "device.token")
        config.queue.path = str(tmp_path / "queue.db")

        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)

        cli.cmd_status(argparse.Namespace(config=None))

        assert f"Config: {DEFAULT_CONFIG_PATH}" in capsys.readouterr().out

    def test_service_install_uses_same_default_config_path(
        self, tmp_path, monkeypatch, capsys
    ):
        from sentinel import cli

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "input", lambda prompt: "n", raising=False)
        monkeypatch.setattr(cli.subprocess, "run", lambda command, *args, **kwargs: types.SimpleNamespace(stdout="", returncode=0))

        cli.cmd_service(
            argparse.Namespace(config=None, action="install", yes=False, no_enable=False)
        )

        unit = (tmp_path / ".config" / "systemd" / "user" / "ilai-sentinel.service").read_text()
        # ExecStart must point at the sentinel binary next to the running
        # interpreter (install-style independent) and use the default config.
        assert f"--config {DEFAULT_CONFIG_PATH} daemon" in unit
        assert "ExecStart=" in unit
        assert "Installed user service" in capsys.readouterr().out

    def test_service_install_generates_user_service(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        commands = []

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "input", lambda prompt: "n", raising=False)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_service(
            argparse.Namespace(config=None, action="install", yes=False, no_enable=False)
        )
        output = capsys.readouterr().out
        unit_path = tmp_path / ".config" / "systemd" / "user" / "ilai-sentinel.service"
        unit = unit_path.read_text()

        assert "User=root" not in output
        assert "User=root" not in unit
        assert "WantedBy=default.target" in unit
        assert "Installed user service" in output
        assert "systemctl --user enable --now ilai-sentinel" in output
        assert commands == [["systemctl", "--user", "daemon-reload"]]

    def test_service_install_execstart_argument_order_is_parseable(
        self, tmp_path, monkeypatch
    ):
        from sentinel import cli

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "input", lambda prompt: "n", raising=False)
        monkeypatch.setattr(cli.subprocess, "run", lambda command, *args, **kwargs: types.SimpleNamespace(stdout="", returncode=0))

        cli.cmd_service(
            argparse.Namespace(config=None, action="install", yes=False, no_enable=False)
        )

        unit_path = tmp_path / ".config" / "systemd" / "user" / "ilai-sentinel.service"
        unit = unit_path.read_text()
        execstart = next(line for line in unit.splitlines() if line.startswith("ExecStart="))
        command = shlex.split(execstart.removeprefix("ExecStart="))
        parsed = build_parser().parse_args(command[1:])

        assert parsed.config == str(DEFAULT_CONFIG_PATH)
        assert parsed.command == "daemon"

    def test_service_install_can_enable_user_service(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        commands = []

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "input", lambda prompt: "yes", raising=False)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_service(
            argparse.Namespace(config=None, action="install", yes=False, no_enable=False)
        )

        assert commands == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "ilai-sentinel"],
        ]
        assert "Enabled and started ilai-sentinel" in capsys.readouterr().out

    def test_service_install_yes_skips_prompt(self, tmp_path, monkeypatch):
        from sentinel import cli

        commands = []

        def fake_input(prompt):
            raise AssertionError("--yes should not prompt")

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "input", fake_input, raising=False)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_service(
            argparse.Namespace(config=None, action="install", yes=True, no_enable=False)
        )

        assert commands == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "ilai-sentinel"],
        ]

    def test_service_install_no_enable_skips_prompt(self, tmp_path, monkeypatch):
        from sentinel import cli

        commands = []

        def fake_input(prompt):
            raise AssertionError("--no-enable should not prompt")

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "input", fake_input, raising=False)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_service(
            argparse.Namespace(config=None, action="install", yes=False, no_enable=True)
        )

        assert commands == [["systemctl", "--user", "daemon-reload"]]

    def test_updates_runs_upgrade_refresh_and_restart(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        commands = []
        sentinel_bin = tmp_path / ".local" / "bin" / "sentinel"
        sentinel_bin.parent.mkdir(parents=True)
        sentinel_bin.write_text("#!/bin/sh\n")

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)
        # Not running under the service -> it does the explicit restart itself.
        monkeypatch.setattr(cli, "_is_managed_by_systemd", lambda: False)

        cli.cmd_updates(
            argparse.Namespace(
                config=None,
                upgrade_command="uv tool upgrade ilai-sentinel",
                skip_package_upgrade=False,
                no_restart=False,
            )
        )

        assert commands == [
            ["uv", "tool", "upgrade", "ilai-sentinel"],
            [
                str(sentinel_bin),
                "--config",
                str(DEFAULT_CONFIG_PATH),
                "service",
                "--action",
                "install",
                "--no-enable",
            ],
            ["systemctl", "--user", "restart", "ilai-sentinel"],
        ]
        output = capsys.readouterr().out
        assert "Updating package: uv tool upgrade ilai-sentinel" in output
        assert "Refreshing user service:" in output
        assert "Restarted ilai-sentinel user service" in output

    def test_updates_under_service_does_not_self_kill(self, tmp_path, monkeypatch, capsys):
        """When `updates` runs inside the ilai-sentinel service (the normal box
        case), it must NOT call `systemctl restart` — that would SIGTERM its
        own ancestor. It upgrades + refreshes the unit and returns."""
        from sentinel import cli

        commands = []

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)
        monkeypatch.setattr(cli, "_is_managed_by_systemd", lambda: True)

        cli.cmd_updates(
            argparse.Namespace(
                config=None,
                upgrade_command="uv pip install -U --python /v/bin/python /home/ilai/src/ilai-sentinel",
                skip_package_upgrade=False,
                no_restart=False,
            )
        )

        # upgrade + unit refresh, but NO systemctl restart.
        assert commands == [
            ["uv", "pip", "install", "-U", "--python", "/v/bin/python", "/home/ilai/src/ilai-sentinel"],
            [
                "sentinel",
                "--config",
                str(DEFAULT_CONFIG_PATH),
                "service",
                "--action",
                "install",
                "--no-enable",
            ],
        ]
        out = capsys.readouterr().out
        assert not any(c[0] == "systemctl" or c[0].endswith("systemctl") for c in commands)
        assert "leaving the restart to systemd" in out

    def test_updates_can_skip_upgrade_and_restart(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        commands = []

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_updates(
            argparse.Namespace(
                config="/tmp/custom.toml",
                upgrade_command="uv tool upgrade ilai-sentinel",
                skip_package_upgrade=True,
                no_restart=True,
            )
        )

        assert commands == [
            [
                "sentinel",
                "--config",
                "/tmp/custom.toml",
                "service",
                "--action",
                "install",
                "--no-enable",
            ]
        ]
        output = capsys.readouterr().out
        assert "Updating package:" not in output
        assert "Skipped service restart" in output

    def test_logs_reads_user_journal(self, monkeypatch):
        from sentinel import cli

        commands = []

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_logs(argparse.Namespace(lines=42, follow=False, since="2 hours ago"))

        assert commands == [
            [
                "journalctl",
                "--user",
                "-u",
                "ilai-sentinel",
                "--no-pager",
                "-n",
                "42",
                "--since",
                "2 hours ago",
            ]
        ]

    def test_logs_follow_appends_follow_flag(self, monkeypatch):
        from sentinel import cli

        commands = []

        def fake_run(command, *args, **kwargs):
            # _user_systemctl_env() probes `loginctl` (capture_output/text
            # kwargs) when the user bus env is absent, e.g. on CI runners.
            # Record only the commands the test asserts on, and return a
            # CompletedProcess-like stub so the probe degrades to {}.
            if command and command[0] != "loginctl":
                commands.append(command)
            return types.SimpleNamespace(stdout="", returncode=0)

        monkeypatch.setattr(cli.subprocess, "run", fake_run)

        cli.cmd_logs(argparse.Namespace(lines=100, follow=True, since=None))

        assert commands[0][-1] == "-f"

    def test_doctor_reports_healthy_setup(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        config = Config()
        config.server_url = "https://mothership.example.com"
        config.device_id = "device-123"
        config.auth.token_file = str(tmp_path / "device.token")
        config.queue.path = str(tmp_path / "queue.db")
        Path(config.auth.token_file).write_text("secret-token")
        config_path = tmp_path / "sentinel.toml"
        config_path.write_text("server_url = 'https://mothership.example.com'\n")
        sentinel_bin = tmp_path / "bin" / "sentinel"
        sentinel_bin.parent.mkdir()
        sentinel_bin.write_text("#!/bin/sh\n")
        unit_path = tmp_path / ".config" / "systemd" / "user" / "ilai-sentinel.service"
        unit_path.parent.mkdir(parents=True)
        unit_path.write_text("[Service]\n")

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        monkeypatch.setattr(cli.shutil, "which", lambda name: str(sentinel_bin))
        monkeypatch.setattr(
            cli,
            "_systemctl_user_show",
            lambda unit: {
                "LoadState": "loaded",
                "UnitFileState": "enabled",
                "ActiveState": "active",
                "SubState": "running",
            },
        )

        with pytest.raises(SystemExit) as exc:
            cli.cmd_doctor(argparse.Namespace(config=str(config_path)))

        assert exc.value.code == 0
        output = capsys.readouterr().out
        assert "Sentinel setup check:" in output
        assert "systemd active state: active (running)" in output

    def test_doctor_flags_disabled_inactive_service(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        config = Config()
        config.server_url = "https://mothership.example.com"
        config.device_id = "device-123"
        config.auth.token_file = str(tmp_path / "device.token")
        config.queue.path = str(tmp_path / "queue.db")
        Path(config.auth.token_file).write_text("secret-token")
        config_path = tmp_path / "sentinel.toml"
        config_path.write_text("server_url = 'https://mothership.example.com'\n")
        sentinel_bin = tmp_path / "bin" / "sentinel"
        sentinel_bin.parent.mkdir()
        sentinel_bin.write_text("#!/bin/sh\n")
        unit_path = tmp_path / ".config" / "systemd" / "user" / "ilai-sentinel.service"
        unit_path.parent.mkdir(parents=True)
        unit_path.write_text("[Service]\n")

        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        monkeypatch.setattr(cli.shutil, "which", lambda name: str(sentinel_bin))
        monkeypatch.setattr(
            cli,
            "_systemctl_user_show",
            lambda unit: {
                "LoadState": "loaded",
                "UnitFileState": "disabled",
                "ActiveState": "inactive",
                "SubState": "dead",
            },
        )

        with pytest.raises(SystemExit) as exc:
            cli.cmd_doctor(argparse.Namespace(config=str(config_path)))

        assert exc.value.code == 1
        output = capsys.readouterr().out
        assert "systemd enable state: disabled" in output
        assert "systemd active state: inactive (dead)" in output
        assert "systemctl --user enable --now ilai-sentinel" in output


# ── Restore (claim + legacy) ──────────────────────────────────────


class TestRestoreParser:
    def test_claim_only_parses(self):
        parser = build_parser()
        args = parser.parse_args(
            ["restore", "--claim", "abc.def.ghi", "--server", "https://m.example"]
        )
        assert args.command == "restore"
        assert args.claim == "abc.def.ghi"
        assert args.server == "https://m.example"
        assert args.backup_id is None
        assert args.object_key is None

    def test_legacy_positionals_parse(self):
        parser = build_parser()
        args = parser.parse_args(["restore", "bk-123", "obj/key.tar.enc"])
        assert args.claim is None
        assert args.backup_id == "bk-123"
        assert args.object_key == "obj/key.tar.enc"

    def test_bad_server_scheme_rejected(self):
        parser = build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["restore", "--claim", "x", "--server", "m.example"])
        assert exc.value.code == 2


class TestRedeemRestoreClaim:
    """The redeem helper posts the claim and returns / raises on the response."""

    def test_success_returns_payload(self, monkeypatch):
        from sentinel import cli

        captured = {}

        class FakeResp:
            status_code = 200

            def json(self):
                return {
                    "data_key": "ZGVr",
                    "dek_nonce": "aa",
                    "object_key": "obj/x.enc",
                    "checksum_sha256": "cc",
                }

        class FakeRequests:
            class RequestException(Exception):
                pass

            @staticmethod
            def post(url, json=None, timeout=None):
                captured["url"] = url
                captured["body"] = json
                return FakeResp()

        monkeypatch.setattr(cli, "requests", FakeRequests)
        out = cli._redeem_restore_claim("https://m.example", "CLAIM")
        assert out["object_key"] == "obj/x.enc"
        assert captured["body"] == {"claim": "CLAIM"}
        assert captured["url"] == "https://m.example/api/backup/restore-claim/redeem/"

    def test_non_200_raises_backup_error(self, monkeypatch):
        from sentinel import cli
        from sentinel.backup import BackupError

        class FakeResp:
            status_code = 400

            def json(self):
                return {"detail": "already redeemed"}

        class FakeRequests:
            class RequestException(Exception):
                pass

            @staticmethod
            def post(url, json=None, timeout=None):
                return FakeResp()

        monkeypatch.setattr(cli, "requests", FakeRequests)
        with pytest.raises(BackupError) as exc:
            cli._redeem_restore_claim("https://m.example", "CLAIM")
        assert "already redeemed" in str(exc.value)
        assert "HTTP 400" in str(exc.value)

    def test_network_error_raises_backup_error(self, monkeypatch):
        from sentinel import cli
        from sentinel.backup import BackupError

        class FakeRequests:
            class RequestException(Exception):
                pass

            @staticmethod
            def post(url, json=None, timeout=None):
                raise FakeRequests.RequestException("conn reset")

        monkeypatch.setattr(cli, "requests", FakeRequests)
        with pytest.raises(BackupError) as exc:
            cli._redeem_restore_claim("https://m.example", "CLAIM")
        assert "conn reset" in str(exc.value)


class TestCmdRestoreClaimPath:
    """cmd_restore claim path: redeem → download → verify → decrypt, no token."""

    def _make_config(self, tmp_path):
        from sentinel.config import Config

        config = Config()
        config.server_url = "https://m.example"
        config.auth.token_file = str(tmp_path / "device.token")
        config.backup.workdir = str(tmp_path / "backups")
        return config

    def test_requires_server(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        config = self._make_config(tmp_path)
        config.server_url = ""
        monkeypatch.delenv("SENTINEL_SERVER_URL", raising=False)
        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        with pytest.raises(SystemExit) as exc:
            cli.cmd_restore(
                argparse.Namespace(
                    config=None, log_level=None, claim="x", server=None,
                    backup_id=None, object_key=None, out=None,
                )
            )
        assert exc.value.code == 1
        assert "no mothership URL" in capsys.readouterr().err

    def test_requires_claim_or_positionals(self, tmp_path, monkeypatch, capsys):
        from sentinel import cli

        config = self._make_config(tmp_path)
        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        with pytest.raises(SystemExit) as exc:
            cli.cmd_restore(
                argparse.Namespace(
                    config=None, log_level=None, claim=None, server=None,
                    backup_id=None, object_key=None, out=None,
                )
            )
        assert exc.value.code == 1
        assert "--claim" in capsys.readouterr().err

    def test_claim_path_end_to_end(self, tmp_path, monkeypatch, capsys):
        """Full claim path with everything faked: redeem, S3 download,
        checksum verify, decrypt. Proves no device token is required and the
        checksum is verified before decryption."""
        import base64

        from sentinel import cli
        from sentinel.backup import SIV_NONCE_SIZE, _sha256, encrypt_stream

        config = self._make_config(tmp_path)
        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        monkeypatch.delenv("SENTINEL_SERVER_URL", raising=False)

        # Build a real encrypted object so the checksum/decrypt path is genuine.
        dek = base64.b64encode(b"0" * 32)
        workdir = Path(config.backup.workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        plain = workdir / "plain.tar.gz"
        plain.write_bytes(b"hermes-state-bytes" * 100)
        ct = workdir / "obj.enc"
        nonce = encrypt_stream(plain, ct, dek.decode())
        expected_checksum = _sha256(ct)

        # Fake the redeem call (self-authenticating, no token).
        monkeypatch.setattr(
            cli,
            "_redeem_restore_claim",
            lambda url, claim: {
                "data_key": dek.decode(),
                "dek_nonce": nonce,
                "object_key": "bucket/obj.enc",
                "checksum_sha256": expected_checksum,
            },
        )

        # Fake the S3 download: "download" copies the local ciphertext to the workdir.
        downloaded = {}

        def fake_download(cfg, object_key, download_url=""):
            downloaded["key"] = object_key
            workdir.mkdir(parents=True, exist_ok=True)
            dest = workdir / (Path(object_key).name)
            dest.write_bytes(ct.read_bytes())
            return dest

        monkeypatch.setattr(cli, "_download_backup_object", fake_download)

        cli.cmd_restore(
            argparse.Namespace(
                config=None, log_level=None, claim="CLAIM-JWT", server=None,
                backup_id=None, object_key=None, out=str(tmp_path / "restored.tar.gz"),
            )
        )

        # Download used the object key from the redeem response.
        assert downloaded["key"] == "bucket/obj.enc"
        # Output decrypts to the original bytes.
        out = (tmp_path / "restored.tar.gz").read_bytes()
        assert out == b"hermes-state-bytes" * 100
        # Ciphertext cleaned up.
        assert not (workdir / "obj.enc").exists()
        assert "✅ Restored to" in capsys.readouterr().out

    def test_claim_path_checksum_mismatch_fails(self, tmp_path, monkeypatch, capsys):
        import base64

        from sentinel import cli
        from sentinel.backup import _sha256, encrypt_stream

        config = self._make_config(tmp_path)
        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        monkeypatch.delenv("SENTINEL_SERVER_URL", raising=False)

        dek = base64.b64encode(b"1" * 32)
        workdir = Path(config.backup.workdir)
        workdir.mkdir(parents=True, exist_ok=True)
        plain = workdir / "plain.tar.gz"
        plain.write_bytes(b"data" * 50)
        ct = workdir / "obj.enc"
        nonce = encrypt_stream(plain, ct, dek.decode())

        # Redeem reports a WRONG checksum.
        monkeypatch.setattr(
            cli,
            "_redeem_restore_claim",
            lambda url, claim: {
                "data_key": dek.decode(),
                "dek_nonce": nonce,
                "object_key": "bucket/obj.enc",
                "checksum_sha256": "deadbeef",  # wrong on purpose
            },
        )

        def fake_download(cfg, object_key, download_url=""):
            workdir.mkdir(parents=True, exist_ok=True)
            dest = workdir / (Path(object_key).name)
            dest.write_bytes(ct.read_bytes())
            return dest

        monkeypatch.setattr(cli, "_download_backup_object", fake_download)

        with pytest.raises(SystemExit) as exc:
            cli.cmd_restore(
                argparse.Namespace(
                    config=None, log_level=None, claim="CLAIM-JWT", server=None,
                    backup_id=None, object_key=None, out=str(tmp_path / "restored.tar.gz"),
                )
            )
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "checksum mismatch" in err
        # No partial output left behind.
        assert not (tmp_path / "restored.tar.gz").exists()


class TestDownloadBackupObjectPresigned:
    """The restore download uses ONLY a mothership-issued presigned GET URL —
    the box holds no storage creds and no boto3. Unit-test the real
    _download_backup_object (not the monkeypatched seam used by the e2e tests)."""

    def _config(self, tmp_path):
        from sentinel.config import Config, BackupConfig

        cfg = Config()
        cfg.backup = BackupConfig(workdir=str(tmp_path / "wd"))
        return cfg

    def test_no_download_url_exits(self, tmp_path, capsys):
        from sentinel import cli

        cfg = self._config(tmp_path)
        with pytest.raises(SystemExit) as exc:
            cli._download_backup_object(cfg, "bucket/obj.enc", "")
        assert exc.value.code == 1
        assert "did not provide a download URL" in capsys.readouterr().err

    def test_downloads_via_presigned_get(self, tmp_path, monkeypatch, capsys):
        import types

        from sentinel import cli

        cfg = self._config(tmp_path)
        payload = b"encrypted-bytes" * 10
        calls = {}

        class _Resp:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size=1024):
                for i in range(0, len(self._data), chunk_size):
                    yield self._data[i : i + chunk_size]

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_get(url, stream=True, timeout=None):
            calls["url"] = url
            calls["stream"] = stream
            return _Resp(payload)

        fake_requests = types.SimpleNamespace(get=fake_get)
        monkeypatch.setitem(sys.modules, "requests", fake_requests)

        dest = cli._download_backup_object(
            cfg, "ilai-backups/a/obj.enc", "https://s3.example/presigned?sig=x"
        )
        # Fetched the exact presigned URL, streamed to disk.
        assert calls["url"] == "https://s3.example/presigned?sig=x"
        assert calls["stream"] is True
        assert dest.read_bytes() == payload


# ── Daemon behavior ───────────────────────────────────────────────


class TestDaemonJobPollCadence:
    """The backup-job poll must run on job_poll_interval_seconds, not on
    every metrics cycle. Regression: the poll previously hit
    /api/jobs/next/ once per 60s metrics cycle — 24x more often than the
    6h default requires."""

    def _run_daemon_cycles(self, cycles, monkeypatch, tmp_path, poll_interval):
        """Run cmd_daemon for exactly `cycles` metrics cycles.

        Every collaborator is faked; the sleep on the final cycle raises
        KeyboardInterrupt to end the loop. Returns the claim_backup_job call
        count.
        """
        import argparse
        import time as _time

        from sentinel import cli
        from sentinel.config import Config

        config = Config()
        config.server_url = "https://mothership.example.com"
        config.metrics_interval_seconds = 0
        config.job_poll_interval_seconds = poll_interval
        config.auth.token_file = str(tmp_path / "device.token")
        config.queue.path = str(tmp_path / "queue.db")
        Path(config.auth.token_file).write_text("device-token")

        monkeypatch.setattr(cli, "load_config", lambda config_path=None: config)
        monkeypatch.setattr(
            cli, "hardware_collect", lambda: {"timestamp": "now", "hardware": {}}
        )
        monkeypatch.setattr(
            cli, "probe_llm", lambda ports, urls, remote_url="", remote_api_key="", remote_model="", auto_detect_remote=False: {}
        )
        monkeypatch.setattr(
            cli, "OfflineQueue",
            lambda path, max_days: type("Q", (), {
                "size": lambda self: 0,
                "add": lambda self, p: None,
                "drain_with_ids": lambda self: [],
            })(),
        )
        monkeypatch.setattr(
            cli, "TokenCounter",
            lambda: type("T", (), {"sample": lambda self, p: None})(),
        )

        calls = []

        class FakeClient:
            def __init__(self, server_url, token):
                pass

            def submit_metrics(self, snapshots):
                return {"created": 1}

            def claim_backup_job(self, tier_names=None):
                calls.append(_time.monotonic())
                return {"job": None}

        monkeypatch.setattr(cli, "SentinelClient", FakeClient)

        counter = {"n": 0}

        def fake_sleep(seconds):
            counter["n"] += 1
            if counter["n"] >= cycles:
                raise KeyboardInterrupt

        monkeypatch.setattr(cli.time, "sleep", fake_sleep)
        try:
            cli.cmd_daemon(argparse.Namespace(config=None, log_level=None))
        except KeyboardInterrupt:
            pass
        return calls

    def test_job_poll_not_every_cycle(self, monkeypatch, tmp_path):
        """With a 1h poll interval and 120 fast metrics cycles, the job poll
        must fire only on the first cycle — not on every cycle."""
        calls = self._run_daemon_cycles(120, monkeypatch, tmp_path, 3600)
        assert len(calls) == 1, f"expected 1 poll in 120 cycles, got {len(calls)}"




class TestCLIIntegration:
    """End-to-end tests using subprocess — no network calls expected."""

    @pytest.fixture(autouse=True)
    def _set_path(self):
        env = {"PYTHONPATH": str(SRC)}
        # Use the venv if available
        venv = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "python"
        if venv.exists():
            self._python = str(venv)
        else:
            self._python = sys.executable
        self._env = env

    def test_cli_help(self):
        result = subprocess.run(
            [self._python, "-m", "sentinel.cli", "--help"],
            capture_output=True,
            text=True,
            env=self._env,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        assert result.returncode == 0
        assert "Ippocra ILAI Sentinel" in result.stdout
        assert "--config" in result.stdout
        assert "--log-level" in result.stdout

    def test_cli_enroll_help(self):
        result = subprocess.run(
            [self._python, "-m", "sentinel.cli", "enroll", "--help"],
            capture_output=True,
            text=True,
            env=self._env,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        assert result.returncode == 0
        assert "--server" in result.stdout
        assert "--code" in result.stdout

    def test_cli_collect_hardware_json(self):
        result = subprocess.run(
            [self._python, "-m", "sentinel.cli", "collect-hardware"],
            capture_output=True,
            text=True,
            env=self._env,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        assert result.returncode == 0
        import json

        data = json.loads(result.stdout)
        assert "timestamp" in data
        assert "hostname" in data
        assert "hardware" in data

    def test_cli_bad_server_rejected(self):
        result = subprocess.run(
            [
                self._python,
                "-m",
                "sentinel.cli",
                "enroll",
                "--server",
                "not-a-url",
                "--code",
                "ABC",
            ],
            capture_output=True,
            text=True,
            env=self._env,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        assert result.returncode != 0
        assert "must include a scheme" in result.stderr

    def test_cli_no_command_shows_help(self):
        result = subprocess.run(
            [self._python, "-m", "sentinel.cli"],
            capture_output=True,
            text=True,
            env=self._env,
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        assert result.returncode == 0
        assert "Available commands" in result.stdout

class TestUpdatesHelpers:
    """Auto-detection of the upgrade mechanism + systemd-managed detection."""

    def test_default_upgrade_command_venv_with_uv(self, tmp_path, monkeypatch):
        """A box (venv install + uv present) upgrades via `uv pip install -U`
        against the venv python and the local repo clone."""
        from sentinel import cli

        venv = tmp_path / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
        venv_py = str(venv / "bin" / "python")
        repo = tmp_path / "src" / "ilai-sentinel"
        repo.mkdir(parents=True)
        uv = tmp_path / ".local" / "bin" / "uv"
        uv.parent.mkdir(parents=True)
        uv.write_text("#!/bin/sh\n")

        monkeypatch.setattr(cli.sys, "executable", venv_py, raising=False)
        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)

        cmd = cli._default_upgrade_command()
        assert cmd is not None
        assert cmd[0] == str(uv)
        assert "pip" in cmd and "-U" in cmd
        assert venv_py in cmd
        assert str(repo) in cmd

    def test_default_upgrade_command_venv_without_uv(self, tmp_path, monkeypatch):
        """A venv with NO uv anywhere falls back to the venv's own pip.

        Simulates a uv-less host: point HOME at an empty dir (so ~/.local/bin/uv
        doesn't resolve) and make `uv` absent from PATH. On the real box uv IS
        present (bootstrap installs it under ~/.local/bin), so this is the
        degenerate case, not the common one.
        """
        from sentinel import cli

        venv = tmp_path / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
        venv_py = str(venv / "bin" / "python")

        no_uv_home = tmp_path / "empty_home"
        no_uv_home.mkdir()
        monkeypatch.setattr(cli.sys, "executable", venv_py, raising=False)
        monkeypatch.setattr(cli.Path, "home", lambda: no_uv_home)
        monkeypatch.setattr(cli.shutil, "which", lambda name: None)  # uv/pip not on PATH

        cmd = cli._default_upgrade_command()
        assert cmd is not None
        # <venvpy> -m pip install -U <target>
        assert cmd[:3] == [venv_py, "-m", "pip"]
        assert "-U" in cmd

    def test_default_upgrade_command_non_venv(self, tmp_path, monkeypatch):
        """A dev / pip --user install (not a venv) upgrades via `pip install -U`."""
        from sentinel import cli

        plain = tmp_path / "usr" / "bin"
        plain.mkdir(parents=True)
        monkeypatch.setattr(cli.sys, "executable", str(plain / "python3"), raising=False)
        pip_path = tmp_path / "pip3"
        pip_path.write_text("#!/bin/sh\n")
        monkeypatch.setattr(
            cli.shutil,
            "which",
            lambda name: str(pip_path) if name in ("pip3", "pip") else None,
        )

        cmd = cli._default_upgrade_command()
        assert cmd == [str(pip_path), "install", "-U", "ilai-sentinel"]

    def _fake_git(self, monkeypatch, repo, behaviour):
        """Route cli.subprocess.run by git subcommand; record calls."""
        from sentinel import cli

        calls = []

        def fake_run(command, capture_output=False, text=False, check=False, **kwargs):
            calls.append(list(command))
            action = behaviour.get(command[3])
            if callable(action):
                result = action(command)
            else:
                result = action
            if check and result.returncode != 0:
                raise subprocess.CalledProcessError(result.returncode, command)
            return result

        monkeypatch.setattr(cli.subprocess, "run", fake_run)
        return calls

    def test_refresh_repo_moves_shallow_clone_to_latest_tag(self, tmp_path, monkeypatch):
        """Regression: bootstrap's `--depth 1 --branch v0.3.6` clone has
        nothing to upgrade to until `updates` fetches tags and checks out
        the newest one."""
        from sentinel import cli

        repo = tmp_path / "src" / "ilai-sentinel"
        repo.mkdir(parents=True)
        ok = lambda out="": subprocess.CompletedProcess([], 0, stdout=out)  # noqa: E731
        behaviour = {
            "fetch": ok(),
            "tag": ok("v0.3.7\nv0.3.6\n"),
            "describe": subprocess.CompletedProcess([], 1, stdout=""),  # HEAD is not a tag
            "status": ok(""),
            "checkout": ok(),
        }
        calls = self._fake_git(monkeypatch, repo, behaviour)
        assert cli._refresh_repo_to_latest_tag(repo) is True
        subcommands = [c[3] for c in calls]
        assert subcommands == ["fetch", "tag", "describe", "status", "checkout"]
        assert calls[-1][-1] == "v0.3.7"

    def test_refresh_repo_noop_when_already_at_latest(self, tmp_path, monkeypatch):
        from sentinel import cli

        repo = tmp_path / "src" / "ilai-sentinel"
        repo.mkdir(parents=True)
        ok = lambda out="": subprocess.CompletedProcess([], 0, stdout=out)  # noqa: E731
        behaviour = {
            "fetch": ok(),
            "tag": ok("v0.3.7\n"),
            "describe": ok("v0.3.7\n"),
        }
        calls = self._fake_git(monkeypatch, repo, behaviour)
        assert cli._refresh_repo_to_latest_tag(repo) is True
        assert [c[3] for c in calls] == ["fetch", "tag", "describe"]  # no checkout

    def test_refresh_repo_fetch_failure_warns_and_keeps_checkout(self, tmp_path, monkeypatch):
        from sentinel import cli

        repo = tmp_path / "src" / "ilai-sentinel"
        repo.mkdir(parents=True)
        behaviour = {"fetch": subprocess.CompletedProcess([], 128, stdout="")}
        calls = self._fake_git(monkeypatch, repo, behaviour)
        assert cli._refresh_repo_to_latest_tag(repo) is False
        assert [c[3] for c in calls] == ["fetch"]

    def test_refresh_repo_refuses_dirty_tree(self, tmp_path, monkeypatch):
        from sentinel import cli

        repo = tmp_path / "src" / "ilai-sentinel"
        repo.mkdir(parents=True)
        ok = lambda out="": subprocess.CompletedProcess([], 0, stdout=out)  # noqa: E731
        behaviour = {
            "fetch": ok(),
            "tag": ok("v0.3.7\n"),
            "describe": subprocess.CompletedProcess([], 1, stdout=""),
            "status": ok(" M src/sentinel/cli.py\n"),
        }
        self._fake_git(monkeypatch, repo, behaviour)
        with pytest.raises(SystemExit):
            cli._refresh_repo_to_latest_tag(repo)

    def test_manual_restart_command_rehydrates_bus_env(self):
        from sentinel import cli

        cmd = cli._manual_restart_command()
        assert "loginctl show-user" in cmd
        assert "RuntimePath" in cmd
        assert 'DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"' in cmd
        assert cmd.rstrip().endswith("systemctl --user restart ilai-sentinel")

    def test_is_managed_by_systemd_cgroup(self, monkeypatch):
        """The unit's own cgroup path is the precise signal."""
        from sentinel import cli

        monkeypatch.setattr(
            cli,
            "_read_self_cgroup",
            lambda: "0::/user.slice/user-1001.slice/ilai-sentinel.service",
        )
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        assert cli._is_managed_by_systemd() is True

    def test_is_managed_by_systemd_negative(self, monkeypatch):
        """No signal -> False (the safe direction: do the explicit restart)."""
        from sentinel import cli

        monkeypatch.setattr(cli, "_read_self_cgroup", lambda: "0::/init.scope")
        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        assert cli._is_managed_by_systemd() is False

    def test_user_systemctl_env_rehydrates_from_loginctl(self, monkeypatch):
        """A bare shell (no XDG_RUNTIME_DIR / bus) gets both rehydrated from
        `loginctl show-user`, so `systemctl --user daemon-reload` can reach the
        user bus. This is the regression behind 'Failed to connect to bus' when
        running `sentinel updates` over SSH."""
        from sentinel import cli

        monkeypatch.setenv("USER", "ilai")
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

        def fake_run(command, check=False, **kwargs):
            # The loginctl probe is the only subprocess call we make here.
            assert command[0] == "loginctl"
            assert "RuntimePath" in command
            return subprocess.CompletedProcess(command, 0, stdout="/run/user/1001\n")

        monkeypatch.setattr(cli.subprocess, "run", fake_run)
        env = cli._user_systemctl_env()
        assert env == {
            "XDG_RUNTIME_DIR": "/run/user/1001",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1001/bus",
        }

    def test_user_systemctl_env_noop_when_already_in_session(self, monkeypatch):
        """If the shell already has the user bus, no lookup is needed."""
        from sentinel import cli

        monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1001")
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1001/bus")
        assert cli._user_systemctl_env() == {}

    def test_user_systemctl_env_noop_when_loginctl_fails(self, monkeypatch):
        """If loginctl can't find a runtime dir (no linger / no session), we
        fall back to the inherited env rather than inventing one."""
        from sentinel import cli

        monkeypatch.setenv("USER", "ilai")
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

        def fake_run(command, check=False, **kwargs):
            return subprocess.CompletedProcess(command, 1, stdout="")

        monkeypatch.setattr(cli.subprocess, "run", fake_run)
        assert cli._user_systemctl_env() == {}
