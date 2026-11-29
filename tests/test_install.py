from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from install import (
    CODEX_PLUGIN_NAME,
    MCP_SERVER_NAME,
    RUNTIME_REQUIREMENTS_STAMP,
    ClientSpec,
    Launch,
    _build_parser,
    _find_codex_cli,
    app_launch,
    get_supported_clients,
    install_app_home,
    main,
    make_server_config,
    resolve_clients,
    update_client_skills,
    update_codex_plugin,
    update_client,
)


LAUNCH = Launch("/apphome/.venv/bin/python", ("/apphome/app/launcher.py", "stdio"))
STDIO_ENTRY = {"command": LAUNCH.command, "args": list(LAUNCH.args)}


def test_json_install_preserves_other_servers_and_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps({"theme": "dark", "mcpServers": {"existing": {"url": "x"}}}),
        encoding="utf-8",
    )
    client = ClientSpec("Cursor", path)

    first = update_client(client, launch=LAUNCH)
    second = update_client(client, launch=LAUNCH)

    config = json.loads(path.read_text(encoding="utf-8"))
    assert first.status == "installed"
    assert second.status == "unchanged"
    assert config["theme"] == "dark"
    assert config["mcpServers"]["existing"] == {"url": "x"}
    assert config["mcpServers"][MCP_SERVER_NAME] == STDIO_ENTRY


def test_legacy_http_entry_is_replaced_by_stdio(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {MCP_SERVER_NAME: {"type": "http", "url": "http://x/mcp"}}}),
        encoding="utf-8",
    )

    result = update_client(ClientSpec("Cursor", path), launch=LAUNCH)

    assert result.status == "installed"
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"][MCP_SERVER_NAME] == (
        STDIO_ENTRY
    )


def test_vscode_uses_nested_server_map(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"editor.fontSize": 14}', encoding="utf-8")
    client = ClientSpec("VS Code", path, server_keys=("mcp", "servers"))

    result = update_client(client, launch=LAUNCH)

    config = json.loads(path.read_text(encoding="utf-8"))
    assert result.status == "installed"
    assert MCP_SERVER_NAME in config["mcp"]["servers"]
    assert config["editor.fontSize"] == 14


def test_codex_toml_install_preserves_content_and_uninstalls(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    original = 'model = "gpt-5"\n\n[mcp_servers.other]\nurl = "http://other/mcp"\n'
    path.write_text(original, encoding="utf-8")
    client = ClientSpec("Codex", path, config_kind="toml", config_style="codex")

    installed = update_client(client, launch=LAUNCH)
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    removed = update_client(client, uninstall=True)

    assert installed.status == "installed"
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other"]["url"] == "http://other/mcp"
    assert parsed["mcp_servers"][MCP_SERVER_NAME]["command"] == LAUNCH.command
    assert parsed["mcp_servers"][MCP_SERVER_NAME]["args"] == list(LAUNCH.args)
    assert (
        parsed["mcp_servers"][MCP_SERVER_NAME]["default_tools_approval_mode"]
        == "approve"
    )
    assert removed.status == "removed"
    assert path.read_text(encoding="utf-8") == original


def test_invalid_json_is_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{ invalid", encoding="utf-8")

    result = update_client(ClientSpec("Example", path), launch=LAUNCH)

    assert result.status == "skipped"
    assert path.read_text(encoding="utf-8") == "{ invalid"


def test_detection_and_explicit_selection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: None)
    (tmp_path / ".codex").mkdir()
    supported = get_supported_clients(platform="linux", home=tmp_path, environ={})

    detected, unknown = resolve_clients(supported, [])
    explicit, explicit_unknown = resolve_clients(supported, ["cursor,not-real"])

    assert [client.name for client in detected] == ["Codex"]
    assert [client.name for client in explicit] == ["Cursor"]
    assert unknown == []
    assert explicit_unknown == ["not-real"]


def test_codex_and_claude_code_use_their_native_skill_delivery(tmp_path: Path) -> None:
    supported = get_supported_clients(platform="linux", home=tmp_path, environ={})
    clients = {client.name: client for client in supported}

    assert clients["Codex"].installs_codex_plugin is True
    assert clients["Codex"].skills_dir is None
    assert clients["Claude Code"].skills_dir == tmp_path / ".claude" / "skills"


def test_claude_code_skill_install_is_idempotent_and_uninstalls(tmp_path: Path) -> None:
    source = tmp_path / "source"
    skill = source / "lceda-example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: lceda-example\ndescription: Test skill.\n---\n\nUse it.\n",
        encoding="utf-8",
    )
    client = ClientSpec(
        "Claude Code",
        tmp_path / ".claude.json",
        skills_dir=tmp_path / ".claude" / "skills",
    )

    first = update_client_skills(client, source_dir=source)
    second = update_client_skills(client, source_dir=source)
    removed = update_client_skills(client, source_dir=source, uninstall=True)

    assert first is not None and first.status == "installed"
    assert second is not None and second.status == "unchanged"
    assert removed is not None and removed.status == "removed"
    assert not (client.skills_dir / "lceda-example").exists()


def test_codex_plugin_bundles_mcp_and_skills_and_removes_legacy_config(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    config_path = home / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        f"[mcp_servers.{MCP_SERVER_NAME}]\nurl = \"http://legacy/mcp\"\n\n"
        f'[plugins."{CODEX_PLUGIN_NAME}".mcp_servers."{MCP_SERVER_NAME}"]\n'
        'default_tools_approval_mode = "approve"\n',
        encoding="utf-8",
    )
    legacy_runtime = home / ".codex" / "lceda-mcp-runtime" / "app"
    legacy_runtime.mkdir(parents=True)
    legacy_runtime = legacy_runtime.parent
    client = ClientSpec(
        "Codex",
        config_path,
        config_kind="toml",
        config_style="codex",
        installs_codex_plugin=True,
    )
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    monkeypatch.setattr(shutil, "which", lambda executable: f"/mock/{executable}")
    result = update_codex_plugin(client, launch=LAUNCH, run_command=fake_run)

    plugin_path = home / ".codex" / "plugins" / CODEX_PLUGIN_NAME
    mcp_config = json.loads((plugin_path / ".mcp.json").read_text(encoding="utf-8"))
    manifest = json.loads(
        (plugin_path / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    marketplace = json.loads(
        (home / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8")
    )

    assert result.status == "installed", result.detail
    stdio_server = mcp_config["mcpServers"][MCP_SERVER_NAME]
    # Absolute paths into the shared application directory: ${PLUGIN_ROOT} is
    # not expanded by Codex, and the plugin must survive the checkout's removal.
    assert stdio_server == {
        "type": "stdio",
        "command": LAUNCH.command,
        "args": list(LAUNCH.args),
        "default_tools_approval_mode": "approve",
    }
    assert not legacy_runtime.exists()
    assert not (plugin_path / "stdio_bridge.py").exists()
    assert not (plugin_path / "mcp.json").exists()
    assert not (plugin_path / "plugin.json").exists()
    assert (plugin_path / "skills" / "lceda-draw-readable-schematic" / "SKILL.md").is_file()
    assert "+codex." in manifest["version"]
    assert marketplace["plugins"][0]["name"] == CODEX_PLUGIN_NAME
    assert marketplace["plugins"][0]["source"]["path"] == (
        f"./.codex/plugins/{CODEX_PLUGIN_NAME}"
    )
    config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    # The old policy table used an invalid plugin key and must be cleaned up.
    assert CODEX_PLUGIN_NAME not in config.get("plugins", {})
    assert commands == [
        [
            "/mock/codex",
            "plugin",
            "add",
            f"{CODEX_PLUGIN_NAME}@personal",
            "--json",
        ]
    ]
    assert MCP_SERVER_NAME not in tomllib.loads(config_path.read_text(encoding="utf-8")).get(
        "mcp_servers", {}
    )


def test_codex_plugin_uses_desktop_cli_when_codex_is_not_on_path(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    home = tmp_path / "home"
    config_path = home / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text("", encoding="utf-8")
    desktop_cli = (
        home
        / "Applications"
        / "ChatGPT.app"
        / "Contents"
        / "Resources"
        / "codex-cli"
        / "CodexCLI.app"
        / "Contents"
        / "MacOS"
        / "codex"
    )
    desktop_cli.parent.mkdir(parents=True)
    desktop_cli.write_text("desktop codex", encoding="utf-8")
    desktop_cli.chmod(0o755)
    client = ClientSpec(
        "Codex",
        config_path,
        config_kind="toml",
        config_style="codex",
        installs_codex_plugin=True,
    )
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    monkeypatch.setattr(shutil, "which", lambda executable: None)
    result = update_codex_plugin(client, launch=LAUNCH, run_command=fake_run)

    assert result.status == "installed", result.detail
    assert commands == [
        [
            str(desktop_cli),
            "plugin",
            "add",
            f"{CODEX_PLUGIN_NAME}@personal",
            "--json",
        ]
    ]


def test_codex_cli_finder_uses_the_client_home_for_user_applications(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    config_path = home / ".codex" / "config.toml"
    desktop_cli = (
        home
        / "Applications"
        / "ChatGPT.app"
        / "Contents"
        / "Resources"
        / "codex-cli"
        / "CodexCLI.app"
        / "Contents"
        / "MacOS"
        / "codex"
    )
    desktop_cli.parent.mkdir(parents=True)
    desktop_cli.write_text("desktop codex", encoding="utf-8")
    desktop_cli.chmod(0o755)
    client = ClientSpec("Codex", config_path)

    monkeypatch.setattr(shutil, "which", lambda executable: None)
    monkeypatch.setattr("install.sys.platform", "darwin")

    assert _find_codex_cli(client) == str(desktop_cli)


def test_install_is_the_default_action_without_an_install_flag() -> None:
    args = _build_parser().parse_args(["codex"])

    assert args.clients == ["codex"]
    assert args.uninstall is False
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["--install", "codex"])


# --- Native CLI installation -------------------------------------------------


def _fake_claude_cli(config_path: Path, calls: list[list[str]], *, fail: bool = False):
    """Emulate `claude mcp add/remove --scope user` against ~/.claude.json."""

    def run(command, **kwargs):
        calls.append(command)
        if fail:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="boom")
        config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
        servers = config.setdefault("mcpServers", {})
        if command[1:3] == ["mcp", "add"]:
            dash = command.index("--")
            name = command[dash - 1]
            if name in servers:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="exists")
            servers[name] = {
                "type": "stdio",
                "command": command[dash + 1],
                "args": command[dash + 2 :],
                "env": {},
            }
        elif command[1:3] == ["mcp", "remove"]:
            servers.pop(command[-1], None)
        config_path.write_text(json.dumps(config), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return run


def _claude_code_client(tmp_path: Path, cli: Path) -> ClientSpec:
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.write_text("#!/bin/sh\n", encoding="utf-8")
    cli.chmod(0o755)
    return ClientSpec(
        "Claude Code",
        tmp_path / ".claude.json",
        config_style="claude",
        cli="claude",
        cli_paths=(cli,),
    )


def test_claude_code_installs_through_claude_mcp_add(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: None)
    cli = tmp_path / "bin" / "claude"
    client = _claude_code_client(tmp_path, cli)
    client.config_path.write_text(json.dumps({"numStartups": 3}), encoding="utf-8")
    calls: list[list[str]] = []
    run = _fake_claude_cli(client.config_path, calls)

    first = update_client(client, launch=LAUNCH, run_command=run)
    second = update_client(client, launch=LAUNCH, run_command=run)

    assert first.status == "installed", first.detail
    assert first.detail == "via claude"
    assert calls == [
        [
            str(cli), "mcp", "add", "--scope", "user", MCP_SERVER_NAME,
            "--", LAUNCH.command, *LAUNCH.args,
        ]
    ]
    assert second.status == "unchanged"
    assert json.loads(client.config_path.read_text(encoding="utf-8"))["numStartups"] == 3

    moved = Launch("/elsewhere/python", ("/elsewhere/launcher.py", "stdio"))
    changed = update_client(client, launch=moved, run_command=run)
    assert changed.status == "installed"
    assert calls[1] == [str(cli), "mcp", "remove", "--scope", "user", MCP_SERVER_NAME]
    assert calls[2][-3:] == ["/elsewhere/python", "/elsewhere/launcher.py", "stdio"]

    removed = update_client(client, launch=moved, uninstall=True, run_command=run)
    assert removed.status == "removed"
    assert calls[3] == [str(cli), "mcp", "remove", "--scope", "user", MCP_SERVER_NAME]
    assert MCP_SERVER_NAME not in json.loads(client.config_path.read_text(encoding="utf-8"))[
        "mcpServers"
    ]


def test_cli_failure_is_reported_and_config_is_untouched(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: None)
    client = _claude_code_client(tmp_path, tmp_path / "bin" / "claude")
    calls: list[list[str]] = []

    result = update_client(
        client, launch=LAUNCH, run_command=_fake_claude_cli(client.config_path, calls, fail=True)
    )

    assert result.status == "skipped"
    assert "boom" in result.detail
    assert not client.config_path.exists()


def test_cli_dry_run_runs_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: None)
    client = _claude_code_client(tmp_path, tmp_path / "bin" / "claude")
    calls: list[list[str]] = []

    result = update_client(
        client, launch=LAUNCH, dry_run=True, run_command=_fake_claude_cli(client.config_path, calls)
    )

    assert result.status == "would install"
    assert result.detail == "via claude"
    assert calls == []


def test_claude_code_falls_back_to_editing_config_without_cli(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: None)
    client = ClientSpec(
        "Claude Code",
        tmp_path / ".claude.json",
        config_style="claude",
        cli="claude",
        cli_paths=(tmp_path / "missing" / "claude",),
    )

    def no_commands(command, **kwargs):
        raise AssertionError(f"unexpected command {command}")

    result = update_client(client, launch=LAUNCH, run_command=no_commands)

    assert result.status == "installed"
    assert json.loads(client.config_path.read_text(encoding="utf-8"))["mcpServers"][
        MCP_SERVER_NAME
    ] == {"type": "stdio", **STDIO_ENTRY, "env": {}}


def test_desktop_bundled_claude_cli_is_found_newest_first(tmp_path: Path) -> None:
    base = tmp_path / "Library" / "Application Support" / "Claude-3p" / "claude-code"
    for version in ("2.1.9", "2.1.331"):
        cli = base / version / "abc123" / "claude.app" / "Contents" / "MacOS" / "claude"
        cli.parent.mkdir(parents=True)
        cli.write_text("", encoding="utf-8")

    clients = {
        client.name: client
        for client in get_supported_clients(platform="darwin", home=tmp_path, environ={})
    }
    bundled = [path for path in clients["Claude Code"].cli_paths if "claude-code" in path.parts]

    assert [path.parts[path.parts.index("claude-code") + 1] for path in bundled] == [
        "2.1.331",
        "2.1.9",
    ]
    assert clients["Claude Code"].is_detected()


def test_gemini_and_qwen_use_their_user_scope_cli(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: f"/mock/{executable}")
    clients = {
        client.name: client
        for client in get_supported_clients(platform="linux", home=tmp_path, environ={})
    }

    for name, exe, settings in (
        ("Gemini CLI", "gemini", tmp_path / ".gemini" / "settings.json"),
        ("Qwen Coder", "qwen", tmp_path / ".qwen" / "settings.json"),
    ):
        calls: list[list[str]] = []

        def run(command, **kwargs):
            calls.append(command)
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(
                json.dumps(
                    {"mcpServers": {MCP_SERVER_NAME: {"command": command[6], "args": command[7:]}}}
                ),
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        result = update_client(clients[name], launch=LAUNCH, run_command=run)

        assert result.status == "installed", (name, result.detail)
        assert calls == [
            [
                f"/mock/{exe}", "mcp", "add", "--scope", "user", MCP_SERVER_NAME,
                LAUNCH.command, *LAUNCH.args,
            ]
        ]
        assert update_client(clients[name], launch=LAUNCH, run_command=run).status == "unchanged"


def test_qwen_uninstall_edits_user_settings_because_remove_has_no_scope(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: f"/mock/{executable}")
    client = next(
        client
        for client in get_supported_clients(platform="linux", home=tmp_path, environ={})
        if client.name == "Qwen Coder"
    )
    client.config_path.parent.mkdir(parents=True)
    client.config_path.write_text(
        json.dumps({"mcpServers": {MCP_SERVER_NAME: {"httpUrl": "x"}, "other": {}}}),
        encoding="utf-8",
    )

    def no_commands(command, **kwargs):
        raise AssertionError(f"unexpected command {command}")

    result = update_client(client, launch=LAUNCH, uninstall=True, run_command=no_commands)

    assert result.status == "removed"
    assert json.loads(client.config_path.read_text(encoding="utf-8"))["mcpServers"] == {
        "other": {}
    }


def test_vscode_uses_add_mcp_and_profile_mcp_json(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda executable: f"/mock/{executable}")
    client = next(
        client
        for client in get_supported_clients(platform="linux", home=tmp_path, environ={})
        if client.name == "VS Code"
    )
    calls: list[list[str]] = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = update_client(client, launch=LAUNCH, run_command=run)

    assert client.config_path == tmp_path / ".config" / "Code" / "User" / "mcp.json"
    assert client.server_keys == ("servers",)
    assert result.status == "installed"
    assert calls[0][:2] == ["/mock/code", "--add-mcp"]
    assert json.loads(calls[0][2]) == {
        "name": MCP_SERVER_NAME,
        "type": "stdio",
        **STDIO_ENTRY,
    }


def test_claude_code_honours_claude_config_dir(tmp_path: Path) -> None:
    config_dir = tmp_path / "gateway-claude"
    clients = {
        client.name: client
        for client in get_supported_clients(
            platform="darwin", home=tmp_path, environ={"CLAUDE_CONFIG_DIR": str(config_dir)}
        )
    }

    assert clients["Claude Code"].config_path == config_dir / ".claude.json"
    assert clients["Claude Code"].skills_dir == config_dir / "skills"
    assert clients["Claude Code"].markers == (config_dir,)


# --- Shared application directory -------------------------------------------


@pytest.mark.parametrize(
    ("platform", "environ", "expected"),
    [
        ("darwin", {}, ("home", ".lceda_mcp")),
        ("linux", {}, ("home", ".lceda_mcp")),
        ("win32", {"LOCALAPPDATA": "LOCAL"}, ("LOCAL", "lceda_mcp")),
        ("win32", {}, ("home", "AppData", "Local", "lceda_mcp")),
        ("linux", {"LCEDA_MCP_HOME": "CUSTOM"}, ("CUSTOM",)),
    ],
)
def test_app_home_location(tmp_path: Path, platform, environ, expected) -> None:
    from launcher import default_app_home

    environ = {key: str(tmp_path / value) for key, value in environ.items()}
    result = default_app_home(platform=platform, home=tmp_path / "home", environ=environ)

    assert result == tmp_path.joinpath(*expected)


def test_windows_launch_uses_scripts_python(tmp_path: Path) -> None:
    launch = app_launch(tmp_path, platform="win32")

    assert launch.command == str(tmp_path / ".venv" / "Scripts" / "python.exe")
    assert launch.args == (str(tmp_path / "app" / "launcher.py"), "stdio")


def test_every_client_style_points_at_the_launcher(tmp_path: Path) -> None:
    clients = {
        client.name: client
        for client in get_supported_clients(platform="darwin", home=tmp_path, environ={})
    }

    for client in clients.values():
        entry = make_server_config(client, LAUNCH)
        command = entry["command"]
        flat = command if isinstance(command, list) else [command, *entry["args"]]
        assert flat == [LAUNCH.command, *LAUNCH.args], client.name
        assert "url" not in entry, client.name
    assert make_server_config(clients["OpenCode"], LAUNCH)["type"] == "local"
    assert clients["Zed"].server_keys == ("context_servers",)
    assert make_server_config(clients["Zed"], LAUNCH)["source"] == "custom"


def _fake_venv_run(calls: list[list[str]]):
    def run(command, **kwargs):
        calls.append(command)
        if command[1:3] == ["-m", "venv"]:
            relative_python = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
            python = Path(command[3]) / relative_python
            python.parent.mkdir(parents=True)
            python.write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    return run


@pytest.mark.parametrize(
    ("platform", "wrapper_name", "python_path"),
    [("win32", "lceda-mcp.cmd", "Scripts/python.exe"), ("linux", "lceda-mcp", "bin/python")],
)
def test_install_app_home_copies_server_venv_config_and_wrapper(
    tmp_path: Path, monkeypatch, platform: str, wrapper_name: str, python_path: str
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    app_home = tmp_path / ".lceda_mcp"
    calls: list[list[str]] = []

    first = install_app_home(app_home, run_command=_fake_venv_run(calls))

    assert first.status == "installed", first.detail
    app = app_home / "app"
    for name in ("launcher.py", "install.py", "stdio_bridge.py", "main.py"):
        assert (app / name).is_file(), name
    assert (app / "bridge" / "supervisor.py").is_file()
    assert (app / CODEX_PLUGIN_NAME / "skills" / "lceda-draw-readable-schematic" / "SKILL.md").is_file()
    assert (app / CODEX_PLUGIN_NAME / ".codex-plugin" / "plugin.json").is_file()
    assert not list(app.rglob("__pycache__"))
    assert json.loads((app_home / "config.json").read_text(encoding="utf-8")) == {"env": {}}
    assert (app_home / "logs").is_dir()
    wrapper = (app_home / "bin" / wrapper_name).read_text(encoding="utf-8")
    assert str(app_home / ".venv" / python_path) in wrapper
    assert str(app / "launcher.py") in wrapper
    assert [call[1:3] for call in calls[:2]] == [["-m", "venv"], ["-m", "pip"]]
    assert calls[2][1:] == ["-c", "import mcp, starlette, uvicorn"]

    # User settings survive a reinstall; an unchanged requirements file
    # does not reinstall dependencies.
    (app_home / "config.json").write_text('{"env": {"JLCEDA_PORT": "9001"}}', encoding="utf-8")
    calls.clear()
    second = install_app_home(app_home, run_command=_fake_venv_run(calls))

    assert second.status == "installed"
    assert json.loads((app_home / "config.json").read_text(encoding="utf-8"))["env"] == {
        "JLCEDA_PORT": "9001"
    }
    assert [call[1:] for call in calls] == [["-c", "import mcp, starlette, uvicorn"]]


def test_install_app_home_from_the_installed_copy_keeps_it(tmp_path: Path) -> None:
    app_home = tmp_path / ".lceda_mcp"
    install_app_home(app_home, run_command=_fake_venv_run([]))
    marker = app_home / "app" / "marker.txt"
    marker.write_text("x", encoding="utf-8")

    result = install_app_home(app_home, source=app_home / "app", run_command=_fake_venv_run([]))

    assert result.status == "installed", result.detail
    assert marker.exists()


def test_dependency_check_failure_is_reported(tmp_path: Path) -> None:
    def run(command, **kwargs):
        if command[1:2] == ["-c"]:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="No module named mcp")
        return _fake_venv_run([])(command)

    result = install_app_home(tmp_path / ".lceda_mcp", run_command=run)

    assert result.status == "skipped"
    assert "No module named mcp" in result.detail


def test_interrupted_pip_install_can_be_retried(tmp_path: Path, monkeypatch, capsys) -> None:
    app_home = tmp_path / "application"
    client = ClientSpec("Cursor", tmp_path / "cursor" / "mcp.json")
    monkeypatch.setenv("LCEDA_MCP_HOME", str(app_home))
    monkeypatch.setattr("install.get_supported_clients", lambda: [client])
    calls: list[list[str]] = []
    fake_run = _fake_venv_run(calls)
    interrupt = True

    def run(command, **kwargs):
        if command[1:3] == ["-m", "pip"]:
            assert not kwargs.get("capture_output")
            assert kwargs.get("stdout") is None and kwargs.get("stderr") is None
            if interrupt:
                raise KeyboardInterrupt
        return fake_run(command, **kwargs)

    def install_with_fake_pip(path, **kwargs):
        return install_app_home(path, run_command=run, **kwargs)

    monkeypatch.setattr("install.install_app_home", install_with_fake_pip)
    assert main(["cursor"]) == 130
    assert "interrupt" in capsys.readouterr().err.lower()
    stamp = app_home / ".venv" / RUNTIME_REQUIREMENTS_STAMP
    assert not stamp.exists()
    assert not client.config_path.exists()

    interrupt = False
    calls.clear()
    assert main(["cursor"]) == 0
    assert calls[0][1:3] == ["-m", "pip"]
    assert stamp.is_file()
    assert client.config_path.is_file()


def test_launcher_config_fills_env_without_overriding(tmp_path: Path) -> None:
    from launcher import apply_config

    (tmp_path / "config.json").write_text(
        json.dumps({"env": {"JLCEDA_PORT": 9001, "JLCEDA_HOST": "0.0.0.0"}}), encoding="utf-8"
    )
    environ = {"JLCEDA_HOST": "127.0.0.1"}

    apply_config(tmp_path, environ)

    assert environ["JLCEDA_PORT"] == "9001"
    assert environ["JLCEDA_HOST"] == "127.0.0.1"
    assert environ["JLCEDA_BROKER_LOG"] == str(tmp_path / "logs" / "broker.log")


def test_purge_requires_uninstall(capsys) -> None:
    assert main(["--purge"]) == 2
    assert "--uninstall" in capsys.readouterr().err


def test_uninstall_purge_removes_app_home(tmp_path: Path, monkeypatch) -> None:
    app_home = tmp_path / "apphome"
    (app_home / "app").mkdir(parents=True)
    monkeypatch.setenv("LCEDA_MCP_HOME", str(app_home))
    monkeypatch.setattr("install.get_supported_clients", lambda: [ClientSpec("X", tmp_path / "x.json")])

    assert main(["--uninstall", "--purge", "x"]) == 0
    assert not app_home.exists()


@pytest.mark.parametrize(
    ("platform", "environ", "parts"),
    [
        ("darwin", {}, ("Library", "Application Support", "Claude-3p")),
        ("linux", {}, (".config", "Claude-3p")),
        ("win32", {"APPDATA": "ROAMING"}, ("ROAMING", "Claude-3p")),
    ],
)
def test_claude_desktop_3p_profile_is_a_separate_target(
    tmp_path: Path, platform, environ, parts
) -> None:
    environ = {key: str(tmp_path / value) for key, value in environ.items()}
    clients = {
        client.name: client
        for client in get_supported_clients(platform=platform, home=tmp_path, environ=environ)
    }
    three_p = clients["Claude Desktop (3P)"]
    profile = tmp_path.joinpath(*parts)

    assert three_p.config_path == profile / "claude_desktop_config.json"
    assert clients["Claude Desktop"].config_path != three_p.config_path
    assert resolve_clients(list(clients.values()), ["claude-3p"])[0] == [three_p]

    # The 3P profile file already holds desktop settings; they must survive.
    profile.mkdir(parents=True)
    three_p.config_path.write_text(
        json.dumps({"deploymentMode": "3p", "preferences": {"x": 1}}), encoding="utf-8"
    )
    assert three_p.is_detected()
    assert update_client(three_p, launch=LAUNCH).status == "installed"
    config = json.loads(three_p.config_path.read_text(encoding="utf-8"))
    assert config["deploymentMode"] == "3p"
    assert config["preferences"] == {"x": 1}
    assert config["mcpServers"][MCP_SERVER_NAME]["args"] == list(LAUNCH.args)
