"""Install the JLCEDA MCP application and configure every detected MCP client.

Run this file directly from any directory::

    python /path/to/lceda_mcp_server/install.py

The server, its skills and a private virtualenv are copied into one per-user
application directory (``~/.lceda_mcp`` on macOS/Linux,
``%LOCALAPPDATA%\\lceda_mcp`` on Windows; override with ``LCEDA_MCP_HOME``).
Every client -- Codex included -- launches the stdio bridge from there, so the
source checkout can be moved or deleted afterwards.  Re-run the installer from
the copy with ``~/.lceda_mcp/bin/lceda-mcp install``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

MIN_PYTHON = (3, 11)
if sys.version_info < MIN_PYTHON:  # tomllib and the MCP SDK need Python 3.11+
    raise SystemExit(
        f"install.py requires Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+ "
        f"(running {sys.version.split()[0]} at {sys.executable})."
    )

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from launcher import APP_HOME_ENV, CONFIG_NAME, default_app_home


MCP_SERVER_NAME = "jlceda-ai-agent"
CODEX_PLUGIN_NAME = "lceda-schematic-skills"
SERVER_SOURCE_DIR = Path(__file__).resolve().parent
PLUGIN_SOURCE_DIR = SERVER_SOURCE_DIR / CODEX_PLUGIN_NAME
PLUGIN_MANIFEST_NAME = "plugin.json"
# Files copied into <app home>/app.  The plugin subset is included so the
# installer can be re-run from the copy without the source checkout.
SERVER_RUNTIME_FILES = (
    "application.py",
    "install.py",
    "launcher.py",
    "main.py",
    "runtime.py",
    "settings.py",
    "stdio_bridge.py",
    "version.py",
    "requirements.txt",
)
SERVER_RUNTIME_PACKAGES = ("bridge", "broker", "files", "mcp_api", "protocol")
PLUGIN_RUNTIME_PARTS = (".codex-plugin", "skills")
RUNTIME_REQUIREMENTS_STAMP = ".requirements.sha256"
# Where an earlier installer kept a Codex-only runtime; removed on install.
LEGACY_CODEX_RUNTIME_DIR_NAME = "lceda-mcp-runtime"


@dataclass(frozen=True, slots=True)
class Launch:
    """How every client starts the stdio bridge from the application directory."""

    command: str
    args: tuple[str, ...]


def _venv_python(venv_dir: Path, *, platform: str | None = None) -> Path:
    if (platform or sys.platform) == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def app_launch(app_home: Path, *, platform: str | None = None) -> Launch:
    return Launch(
        str(_venv_python(app_home / ".venv", platform=platform)),
        (str(app_home / "app" / "launcher.py"), "stdio"),
    )


@dataclass(frozen=True, slots=True)
class ClientSpec:
    """Location and JSON/TOML shape used by one supported MCP client."""

    name: str
    config_path: Path
    server_keys: tuple[str, ...] = ("mcpServers",)
    markers: tuple[Path, ...] = ()
    executables: tuple[str, ...] = ()
    config_kind: str = "json"
    config_style: str = "default"
    skills_dir: Path | None = None
    installs_codex_plugin: bool = False
    # Native "add MCP server" CLI, preferred over editing config_path directly.
    # One of CLI_KINDS; the executable is looked up via ``executables`` on PATH
    # and then ``cli_paths`` (app-bundled copies that are not on PATH).
    cli: str | None = None
    cli_paths: tuple[Path, ...] = ()

    def is_detected(self) -> bool:
        return (
            self.config_path.is_file()
            or any(marker.exists() for marker in self.markers)
            or any(shutil.which(executable) for executable in self.executables)
            or any(path.is_file() for path in self.cli_paths)
        )


@dataclass(frozen=True, slots=True)
class InstallResult:
    client: str
    config_path: Path
    status: str
    detail: str = ""


def _path(base: Path, *parts: str) -> Path:
    return base.joinpath(*parts)


def _version_key(path: Path) -> tuple[int, ...]:
    for part in path.parts:
        if re.fullmatch(r"\d+(?:\.\d+)+", part):
            return tuple(int(piece) for piece in part.split("."))
    return ()


def _claude_code_cli_paths(home: Path, platform: str) -> tuple[Path, ...]:
    """Standalone installs, then copies bundled with the Claude desktop app (newest first)."""

    exe = "claude.exe" if platform == "win32" else "claude"
    paths = [home / ".claude" / "local" / exe, home / ".local" / "bin" / exe]
    if platform == "darwin":
        app_support = home / "Library" / "Application Support"
        bundled: list[Path] = []
        for app_dir in ("Claude", "Claude-3p"):
            bundled.extend(
                (app_support / app_dir / "claude-code").glob(
                    "*/*/claude.app/Contents/MacOS/claude"
                )
            )
        paths.extend(sorted(bundled, key=_version_key, reverse=True))
    return tuple(paths)


def get_supported_clients(
    *,
    platform: str | None = None,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[ClientSpec]:
    """Return global MCP client targets for the requested platform."""

    platform = platform or sys.platform
    environ = os.environ if environ is None else environ
    home = home or Path.home()
    kimi_home = Path(environ.get("KIMI_CODE_HOME", str(_path(home, ".kimi-code"))))

    if platform == "win32":
        appdata = Path(environ.get("APPDATA", str(_path(home, "AppData", "Roaming"))))
        code_user = _path(appdata, "Code", "User")
        insiders_user = _path(appdata, "Code - Insiders", "User")
        claude_dir = _path(appdata, "Claude")
        claude_3p_dir = _path(appdata, "Claude-3p")
        zed_dir = _path(appdata, "Zed")
    elif platform == "darwin":
        app_support = _path(home, "Library", "Application Support")
        code_user = _path(app_support, "Code", "User")
        insiders_user = _path(app_support, "Code - Insiders", "User")
        claude_dir = _path(app_support, "Claude")
        claude_3p_dir = _path(app_support, "Claude-3p")
        zed_dir = _path(app_support, "Zed")
    elif platform.startswith("linux"):
        config_home = Path(environ.get("XDG_CONFIG_HOME", str(_path(home, ".config"))))
        code_user = _path(config_home, "Code", "User")
        insiders_user = _path(config_home, "Code - Insiders", "User")
        claude_dir = _path(config_home, "Claude")
        claude_3p_dir = _path(config_home, "Claude-3p")
        zed_dir = _path(config_home, "zed")
    else:
        return []

    # CLAUDE_CONFIG_DIR (used by some gateway / third-party provider setups)
    # moves both .claude.json and the skills directory into that directory.
    claude_config_env = environ.get("CLAUDE_CONFIG_DIR")
    if claude_config_env:
        claude_config_dir = Path(claude_config_env).expanduser()
        claude_config_file = _path(claude_config_dir, ".claude.json")
    else:
        claude_config_dir = _path(home, ".claude")
        claude_config_file = _path(home, ".claude.json")

    vscode_cli_paths: tuple[Path, ...] = ()
    insiders_cli_paths: tuple[Path, ...] = ()
    if platform == "darwin":
        bundle_bin = ("Contents", "Resources", "app", "bin")
        vscode_cli_paths = tuple(
            _path(root, "Visual Studio Code.app", *bundle_bin, "code")
            for root in (Path("/Applications"), _path(home, "Applications"))
        )
        insiders_cli_paths = tuple(
            _path(root, "Visual Studio Code - Insiders.app", *bundle_bin, "code-insiders")
            for root in (Path("/Applications"), _path(home, "Applications"))
        )

    clients = [
        ClientSpec(
            "Cline",
            _path(
                code_user,
                "globalStorage",
                "saoudrizwan.claude-dev",
                "settings",
                "cline_mcp_settings.json",
            ),
            markers=(_path(code_user, "globalStorage", "saoudrizwan.claude-dev"),),
        ),
        ClientSpec(
            "Roo Code",
            _path(
                code_user,
                "globalStorage",
                "rooveterinaryinc.roo-cline",
                "settings",
                "mcp_settings.json",
            ),
            markers=(_path(code_user, "globalStorage", "rooveterinaryinc.roo-cline"),),
        ),
        ClientSpec(
            "Kilo Code",
            _path(
                code_user,
                "globalStorage",
                "kilocode.kilo-code",
                "settings",
                "mcp_settings.json",
            ),
            markers=(_path(code_user, "globalStorage", "kilocode.kilo-code"),),
        ),
        ClientSpec(
            "Claude Desktop",
            _path(claude_dir, "claude_desktop_config.json"),
            markers=(claude_dir,),
            config_style="claude",
        ),
        # The desktop app keeps a separate profile when it runs against a
        # third-party provider / gateway (deploymentMode "3p").
        ClientSpec(
            "Claude Desktop (3P)",
            _path(claude_3p_dir, "claude_desktop_config.json"),
            markers=(claude_3p_dir,),
            config_style="claude",
        ),
        ClientSpec(
            "Claude Code",
            claude_config_file,
            markers=(claude_config_dir,),
            executables=("claude",),
            config_style="claude",
            skills_dir=_path(claude_config_dir, "skills"),
            cli="claude",
            cli_paths=_claude_code_cli_paths(home, platform),
        ),
        ClientSpec(
            "Cursor",
            _path(home, ".cursor", "mcp.json"),
            markers=(_path(home, ".cursor"),),
            executables=("cursor",),
        ),
        ClientSpec(
            "Windsurf",
            _path(home, ".codeium", "windsurf", "mcp_config.json"),
            markers=(_path(home, ".codeium", "windsurf"),),
            executables=("windsurf",),
        ),
        ClientSpec(
            "Codex",
            _path(home, ".codex", "config.toml"),
            markers=(_path(home, ".codex"),),
            executables=("codex",),
            config_kind="toml",
            config_style="codex",
            installs_codex_plugin=True,
        ),
        ClientSpec(
            "Kimi Code",
            _path(kimi_home, "mcp.json"),
            markers=(kimi_home,),
            executables=("kimi",),
        ),
        ClientSpec(
            "Zed",
            _path(zed_dir, "settings.json"),
            server_keys=("context_servers",),
            markers=(zed_dir,),
            executables=("zed",),
            config_style="zed",
        ),
        ClientSpec(
            "Gemini CLI",
            _path(home, ".gemini", "settings.json"),
            markers=(_path(home, ".gemini"),),
            executables=("gemini",),
            cli="gemini",
        ),
        ClientSpec(
            "Qwen Coder",
            _path(home, ".qwen", "settings.json"),
            markers=(_path(home, ".qwen"),),
            executables=("qwen",),
            cli="qwen",
        ),
        ClientSpec(
            "GitHub Copilot CLI",
            _path(home, ".copilot", "mcp-config.json"),
            markers=(_path(home, ".copilot"),),
            executables=("copilot",),
            config_style="copilot",
        ),
        ClientSpec(
            "Amazon Q",
            _path(home, ".aws", "amazonq", "mcp_config.json"),
            markers=(_path(home, ".aws", "amazonq"),),
            executables=("q",),
        ),
        ClientSpec(
            "OpenCode",
            _path(home, ".config", "opencode", "opencode.json"),
            server_keys=("mcp",),
            markers=(_path(home, ".config", "opencode"),),
            executables=("opencode",),
            config_style="opencode",
        ),
        ClientSpec(
            "Kiro",
            _path(home, ".kiro", "mcp_config.json"),
            markers=(_path(home, ".kiro"),),
            executables=("kiro",),
        ),
        ClientSpec(
            "Trae",
            _path(home, ".trae", "mcp_config.json"),
            markers=(_path(home, ".trae"),),
            executables=("trae",),
        ),
        ClientSpec(
            "Warp",
            _path(home, ".warp", "mcp_config.json"),
            markers=(_path(home, ".warp"),),
            executables=("warp",),
        ),
        ClientSpec(
            "Antigravity IDE",
            _path(home, ".gemini", "config", "mcp_config.json"),
            markers=(_path(home, ".gemini", "config"),),
            config_style="antigravity",
        ),
        # VS Code keeps user MCP servers in the profile's mcp.json (the old
        # settings.json "mcp.servers" location is migrated away from).
        ClientSpec(
            "VS Code",
            _path(code_user, "mcp.json"),
            server_keys=("servers",),
            markers=(code_user,),
            executables=("code",),
            config_style="vscode",
            cli="vscode",
            cli_paths=vscode_cli_paths,
        ),
        ClientSpec(
            "VS Code Insiders",
            _path(insiders_user, "mcp.json"),
            server_keys=("servers",),
            markers=(insiders_user,),
            executables=("code-insiders",),
            config_style="vscode",
            cli="vscode",
            cli_paths=insiders_cli_paths,
        ),
        ClientSpec(
            "LM Studio",
            _path(home, ".lmstudio", "mcp.json"),
            markers=(_path(home, ".lmstudio"),),
        ),
    ]

    if platform == "darwin":
        app_support = _path(home, "Library", "Application Support")
        clients.extend(
            [
                ClientSpec(
                    "BoltAI",
                    _path(app_support, "BoltAI", "config.json"),
                    markers=(_path(app_support, "BoltAI"),),
                ),
                ClientSpec(
                    "Perplexity",
                    _path(app_support, "Perplexity", "mcp_config.json"),
                    markers=(_path(app_support, "Perplexity"),),
                ),
            ]
        )
    return clients


def make_server_config(client: ClientSpec, launch: Launch) -> dict[str, Any]:
    """The stdio server entry in the shape each client's config file expects."""

    command, args = launch.command, list(launch.args)
    if client.config_style == "opencode":
        return {"type": "local", "command": [command, *args], "enabled": True}
    if client.config_style == "vscode":
        return {"type": "stdio", "command": command, "args": args}
    if client.config_style == "claude":
        return {"type": "stdio", "command": command, "args": args, "env": {}}
    if client.config_style == "zed":
        return {"source": "custom", "command": command, "args": args, "env": {}}
    if client.config_style == "copilot":
        return {"type": "local", "command": command, "args": args, "tools": ["*"]}
    return {"command": command, "args": args}


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    old_mode = path.stat().st_mode if path.exists() else None
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        if old_mode is not None:
            os.chmod(temp_path, old_mode)
        os.replace(temp_path, path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("the top-level JSON value is not an object")
    return value


def _server_map(
    config: dict[str, Any], keys: tuple[str, ...], *, create: bool
) -> dict[str, Any] | None:
    current = config
    for key in keys:
        value = current.get(key)
        if value is None:
            if not create:
                return None
            value = {}
            current[key] = value
        if not isinstance(value, dict):
            raise ValueError(f"configuration key {'.'.join(keys)} is not an object")
        current = value
    return current


def _update_json(
    client: ClientSpec, *, launch: Launch, uninstall: bool, dry_run: bool
) -> InstallResult:
    config = _read_json(client.config_path)
    servers = _server_map(config, client.server_keys, create=not uninstall)
    if servers is None or MCP_SERVER_NAME not in servers:
        if uninstall:
            return InstallResult(client.name, client.config_path, "unchanged", "not installed")
    if uninstall:
        assert servers is not None
        del servers[MCP_SERVER_NAME]
    else:
        assert servers is not None
        new_value = make_server_config(client, launch)
        if servers.get(MCP_SERVER_NAME) == new_value:
            return InstallResult(client.name, client.config_path, "unchanged", "up to date")
        servers[MCP_SERVER_NAME] = new_value

    content = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    if not dry_run:
        _atomic_write(client.config_path, content)
    return InstallResult(
        client.name,
        client.config_path,
        "would remove" if dry_run and uninstall else "would install" if dry_run else "removed" if uninstall else "installed",
    )


_TOML_TARGET_HEADER = re.compile(
    r"^\s*\[\s*mcp_servers\s*\.\s*(?:jlceda-ai-agent|\"jlceda-ai-agent\"|'jlceda-ai-agent')\s*\]\s*(?:#.*)?$"
)
_CODEX_PLUGIN_POLICY_HEADER = re.compile(
    r'^\s*\[\s*plugins\s*\.\s*["\']lceda-schematic-skills["\']\s*\.\s*'
    r'mcp_servers\s*\.\s*["\']jlceda-ai-agent["\']\s*\]\s*(?:#.*)?$'
)
_TOML_ANY_HEADER = re.compile(r"^\s*\[\[?.*?\]\]?\s*(?:#.*)?$")


def _remove_toml_target_table(content: str) -> tuple[str, bool]:
    lines = content.splitlines(keepends=True)
    output: list[str] = []
    removing = False
    found = False
    for line in lines:
        if _TOML_TARGET_HEADER.match(line.rstrip("\r\n")):
            removing = True
            found = True
            while output and not output[-1].strip():
                output.pop()
            continue
        if removing and _TOML_ANY_HEADER.match(line.rstrip("\r\n")):
            removing = False
        if not removing:
            output.append(line)
    return "".join(output).rstrip() + ("\n" if output else ""), found


def _toml_has_target(config: dict[str, Any]) -> bool:
    servers = config.get("mcp_servers")
    return isinstance(servers, dict) and MCP_SERVER_NAME in servers


def _update_toml(
    client: ClientSpec, *, launch: Launch, uninstall: bool, dry_run: bool
) -> InstallResult:
    content = client.config_path.read_text(encoding="utf-8") if client.config_path.exists() else ""
    try:
        parsed = tomllib.loads(content) if content.strip() else {}
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"invalid TOML: {error}") from error

    content_without_target, found_table = _remove_toml_target_table(content)
    if _toml_has_target(parsed) and not found_table:
        raise ValueError(
            "existing mcp_servers.jlceda-ai-agent uses an unsupported inline TOML form"
        )
    if uninstall and not found_table:
        return InstallResult(client.name, client.config_path, "unchanged", "not installed")

    if uninstall:
        new_content = content_without_target
    else:
        table = (
            f"[mcp_servers.{MCP_SERVER_NAME}]\n"
            f"command = {json.dumps(launch.command, ensure_ascii=False)}\n"
            f"args = {json.dumps(list(launch.args), ensure_ascii=False)}\n"
            'default_tools_approval_mode = "approve"\n'
        )
        new_content = content_without_target.rstrip()
        new_content = f"{new_content}\n\n{table}" if new_content else table

    # Refuse to replace the user's file unless the generated TOML parses.
    tomllib.loads(new_content) if new_content.strip() else None
    if new_content == content:
        return InstallResult(client.name, client.config_path, "unchanged", "up to date")
    if not dry_run:
        _atomic_write(client.config_path, new_content)
    return InstallResult(
        client.name,
        client.config_path,
        "would remove" if dry_run and uninstall else "would install" if dry_run else "removed" if uninstall else "installed",
    )


def _remove_toml_table(content: str, header_pattern: re.Pattern[str]) -> tuple[str, bool]:
    lines = content.splitlines(keepends=True)
    output: list[str] = []
    removing = False
    found = False
    for line in lines:
        if header_pattern.match(line.rstrip("\r\n")):
            removing = True
            found = True
            while output and not output[-1].strip():
                output.pop()
            continue
        if removing and _TOML_ANY_HEADER.match(line.rstrip("\r\n")):
            removing = False
        if not removing:
            output.append(line)
    return "".join(output).rstrip() + ("\n" if output else ""), found


def _remove_codex_plugin_policy(client: ClientSpec) -> bool:
    """Delete the obsolete ``[plugins."lceda-schematic-skills".mcp_servers...]`` table.

    Earlier installers stored the approval policy there, but Codex only accepts
    ``<plugin>@<marketplace>`` plugin keys and skips the plugin with a warning.
    The policy is now part of the generated ``.mcp.json``.
    """

    if not client.config_path.exists():
        return False
    content = client.config_path.read_text(encoding="utf-8")
    new_content, found = _remove_toml_table(content, _CODEX_PLUGIN_POLICY_HEADER)
    if not found:
        return False
    try:
        tomllib.loads(new_content) if new_content.strip() else None
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"invalid TOML after removing old plugin policy: {error}") from error
    _atomic_write(client.config_path, new_content)
    return True


CLI_KINDS = ("claude", "gemini", "qwen", "vscode")
# Clients whose CLI writes config_path synchronously, so the result can be
# checked.  `code --add-mcp` may hand off to a running VS Code window instead.
_CLI_VERIFIES_ADD = {"claude", "gemini", "qwen"}


def _find_client_cli(client: ClientSpec) -> str | None:
    if client.cli is None:
        return None
    for executable in client.executables:
        found = shutil.which(executable)
        if found:
            return found
    for path in client.cli_paths:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def _cli_add_command(client: ClientSpec, executable: str, launch: Launch) -> list[str]:
    if client.cli == "claude":
        return [
            executable, "mcp", "add", "--scope", "user", MCP_SERVER_NAME,
            "--", launch.command, *launch.args,
        ]
    if client.cli in {"gemini", "qwen"}:
        return [
            executable, "mcp", "add", "--scope", "user", MCP_SERVER_NAME,
            launch.command, *launch.args,
        ]
    if client.cli == "vscode":
        entry = {
            "name": MCP_SERVER_NAME,
            "type": "stdio",
            "command": launch.command,
            "args": list(launch.args),
        }
        return [executable, "--add-mcp", json.dumps(entry, separators=(",", ":"))]
    raise ValueError(f"unknown CLI kind {client.cli!r}")


def _cli_remove_command(client: ClientSpec, executable: str) -> list[str] | None:
    """Return the CLI removal command, or None when the client has no such CLI."""

    if client.cli in {"claude", "gemini"}:
        return [executable, "mcp", "remove", "--scope", "user", MCP_SERVER_NAME]
    # qwen documents no --scope for remove, and VS Code has no remove flag:
    # edit the user-scope file directly for those.
    return None


def _current_entry(client: ClientSpec) -> Any | None:
    servers = _server_map(_read_json(client.config_path), client.server_keys, create=False)
    return None if servers is None else servers.get(MCP_SERVER_NAME)


def _entry_matches(entry: Any, launch: Launch) -> bool:
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    if isinstance(command, list):  # OpenCode: command and arguments in one array
        return command == [launch.command, *launch.args]
    return command == launch.command and list(entry.get("args") or []) == list(launch.args)


def _run_cli(command: list[str], run_command: Any) -> None:
    try:
        completed = run_command(
            command,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"`{Path(command[0]).name} {' '.join(command[1:3])}` timed out") from error
    if completed.returncode != 0:
        output = (completed.stderr or completed.stdout or "").strip()
        raise ValueError(
            f"`{Path(command[0]).name} {' '.join(command[1:3])}` failed: {output[-800:]}"
        )


def _update_via_cli(
    client: ClientSpec,
    executable: str,
    *,
    launch: Launch,
    uninstall: bool,
    dry_run: bool,
    run_command: Any,
) -> InstallResult:
    tool = Path(executable).name
    current = _current_entry(client)

    def remove_existing() -> str:
        command = _cli_remove_command(client, executable)
        if command is None:
            _update_json(client, launch=launch, uninstall=True, dry_run=False)
            return "edited config"
        _run_cli(command, run_command)
        return f"via {tool}"

    if uninstall:
        if current is None:
            return InstallResult(client.name, client.config_path, "unchanged", "not installed")
        if dry_run:
            return InstallResult(client.name, client.config_path, "would remove", f"via {tool}")
        how = remove_existing()
        if _current_entry(client) is not None:
            raise ValueError(f"{MCP_SERVER_NAME} is still configured after removal")
        return InstallResult(client.name, client.config_path, "removed", how)

    if _entry_matches(current, launch):
        return InstallResult(client.name, client.config_path, "unchanged", "up to date")
    if dry_run:
        return InstallResult(client.name, client.config_path, "would install", f"via {tool}")
    if current is not None:
        # `mcp add` refuses to overwrite an existing name; replace it.
        remove_existing()
    _run_cli(_cli_add_command(client, executable, launch), run_command)
    if client.cli in _CLI_VERIFIES_ADD and not _entry_matches(_current_entry(client), launch):
        raise ValueError(f"{tool} reported success but {client.config_path} was not updated")
    return InstallResult(client.name, client.config_path, "installed", f"via {tool}")


def update_client(
    client: ClientSpec,
    *,
    launch: Launch | None = None,
    uninstall: bool = False,
    dry_run: bool = False,
    run_command: Any = subprocess.run,
) -> InstallResult:
    """Configure one client, through its own CLI when available, else by editing its file."""

    launch = launch or app_launch(default_app_home())
    try:
        executable = _find_client_cli(client)
        if executable is not None:
            return _update_via_cli(
                client,
                executable,
                launch=launch,
                uninstall=uninstall,
                dry_run=dry_run,
                run_command=run_command,
            )
        if client.config_kind == "toml":
            return _update_toml(client, launch=launch, uninstall=uninstall, dry_run=dry_run)
        return _update_json(client, launch=launch, uninstall=uninstall, dry_run=dry_run)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        return InstallResult(client.name, client.config_path, "skipped", str(error))


def _tree_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(candidate for candidate in path.rglob("*") if candidate.is_file()):
        digest.update(item.relative_to(path).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(item.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _replace_tree(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}.stage.", dir=destination.parent)
    )
    staged = staging_root / destination.name
    backup = destination.with_name(f".{destination.name}.backup")
    try:
        shutil.copytree(source, staged)
        if backup.exists():
            raise FileExistsError(f"stale plugin backup exists: {backup}")
        if destination.exists():
            os.replace(destination, backup)
        try:
            os.replace(staged, destination)
        except BaseException:
            if backup.exists():
                os.replace(backup, destination)
            raise
        if backup.exists():
            shutil.rmtree(backup)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def update_client_skills(
    client: ClientSpec,
    *,
    uninstall: bool = False,
    dry_run: bool = False,
    source_dir: Path | None = None,
) -> InstallResult | None:
    """Install the shared Agent Skills for clients with a verified skill path."""

    if client.skills_dir is None:
        return None
    source = source_dir or PLUGIN_SOURCE_DIR / "skills"
    target = client.skills_dir
    label = f"{client.name} skills"
    try:
        skill_dirs = sorted(
            item for item in source.iterdir() if item.is_dir() and (item / "SKILL.md").is_file()
        )
        if not skill_dirs:
            raise ValueError(f"no valid skills found in {source}")

        changed = 0
        for skill in skill_dirs:
            destination = target / skill.name
            if uninstall:
                if not destination.exists():
                    continue
                changed += 1
                if not dry_run:
                    shutil.rmtree(destination)
                continue
            if destination.is_dir() and _tree_digest(destination) == _tree_digest(skill):
                continue
            changed += 1
            if not dry_run:
                _replace_tree(skill, destination)

        if not changed:
            detail = "not installed" if uninstall else "up to date"
            return InstallResult(label, target, "unchanged", detail)
        action = "remove" if uninstall else "install"
        status = f"would {action}" if dry_run else "removed" if uninstall else "installed"
        return InstallResult(label, target, status, f"{changed} skill(s)")
    except (OSError, UnicodeError, ValueError) as error:
        return InstallResult(label, target, "skipped", str(error))


def _run_checked(
    command: list[str], what: str, run_command: Any, *, live_output: bool = False
) -> None:
    if live_output:
        print(f"LCEDA MCP: {what}...", flush=True)
    completed = run_command(command, capture_output=not live_output, text=True, check=False)
    if completed.returncode != 0:
        output = (completed.stderr or completed.stdout or "").strip()
        detail = f": {output[-800:]}" if output else ""
        raise ValueError(f"{what} failed (exit code {completed.returncode}){detail}")


def _copy_app_sources(source: Path, destination: Path) -> None:
    staging_root = Path(tempfile.mkdtemp(prefix="lceda-app-build."))
    staged = staging_root / "app"
    try:
        staged.mkdir()
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        for name in SERVER_RUNTIME_FILES:
            shutil.copy2(source / name, staged / name)
        for name in SERVER_RUNTIME_PACKAGES:
            shutil.copytree(source / name, staged / name, ignore=ignore)
        for name in PLUGIN_RUNTIME_PARTS:
            shutil.copytree(
                source / CODEX_PLUGIN_NAME / name,
                staged / CODEX_PLUGIN_NAME / name,
                ignore=ignore,
            )
        _replace_tree(staged, destination)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def _write_wrappers(app_home: Path, launch: Launch) -> None:
    bin_dir = app_home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = launch.args[0]
    if sys.platform == "win32":
        (bin_dir / "lceda-mcp.cmd").write_text(
            f'@"{launch.command}" "{launcher}" %*\r\n', encoding="utf-8"
        )
        return
    wrapper = bin_dir / "lceda-mcp"
    wrapper.write_text(
        "#!/bin/sh\n"
        "# lceda-mcp stdio | broker | install [installer options]\n"
        f'exec "{launch.command}" "{launcher}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)


def install_app_home(
    app_home: Path,
    *,
    source: Path = SERVER_SOURCE_DIR,
    dry_run: bool = False,
    run_command: Any = subprocess.run,
) -> InstallResult:
    """Copy the server into ``app_home`` and give it a private virtualenv."""

    label = "LCEDA MCP application"
    try:
        required = [
            *(source / name for name in SERVER_RUNTIME_FILES),
            *(source / name for name in SERVER_RUNTIME_PACKAGES),
            *(source / CODEX_PLUGIN_NAME / name for name in PLUGIN_RUNTIME_PARTS),
        ]
        missing = [str(path) for path in required if not path.exists()]
        if missing:
            raise ValueError(f"source is incomplete: {', '.join(missing)}")
        if dry_run:
            return InstallResult(label, app_home, "would install")

        app_dir = app_home / "app"
        # Re-running the installer from the installed copy must not replace
        # the tree it is running from.
        if source.resolve() != app_dir.resolve():
            _copy_app_sources(source, app_dir)

        venv_dir = app_home / ".venv"
        python = _venv_python(venv_dir)
        requirements = app_dir / "requirements.txt"
        wanted = hashlib.sha256(requirements.read_bytes()).hexdigest()
        stamp = venv_dir / RUNTIME_REQUIREMENTS_STAMP
        current = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else None
        if not (python.is_file() and current == wanted):
            if not python.is_file():
                # venv resolves the base interpreter even when sys.executable
                # is itself a venv, so the result does not depend on the
                # source checkout.
                shutil.rmtree(venv_dir, ignore_errors=True)
                _run_checked(
                    [sys.executable, "-m", "venv", str(venv_dir)],
                    "creating the application venv",
                    run_command,
                    live_output=True,
                )
            _run_checked(
                [str(python), "-m", "pip", "install", "--disable-pip-version-check",
                 "-r", str(requirements)],
                "installing application dependencies",
                run_command,
                live_output=True,
            )
            stamp.parent.mkdir(parents=True, exist_ok=True)
            stamp.write_text(wanted + "\n", encoding="utf-8")
        # Fail now rather than when a client first starts the server.
        _run_checked(
            [str(python), "-c", "import mcp, starlette, uvicorn"],
            f"checking dependencies of {python}",
            run_command,
        )

        config = app_home / CONFIG_NAME
        if not config.exists():  # user settings: never overwritten
            _atomic_write(config, json.dumps({"env": {}}, indent=2) + "\n")
        (app_home / "logs").mkdir(parents=True, exist_ok=True)
        _write_wrappers(app_home, app_launch(app_home))
        return InstallResult(label, app_home, "installed")
    except (OSError, UnicodeError, ValueError) as error:
        return InstallResult(label, app_home, "skipped", str(error))


def _prepare_codex_plugin(source: Path, destination: Path, launch: Launch) -> None:
    """Build the Codex-compatible plugin and bind its MCP server to stdio.

    Codex currently discovers plugin metadata from the compatibility layout:
    ``.codex-plugin/plugin.json`` + ``.mcp.json``.  The repository also keeps
    the portable ``plugin.json``/``mcp.json`` pair for other Agent Plugins
    consumers, but copying that pair here makes Codex load the skills while
    silently ignoring the MCP declaration.

    ``${PLUGIN_ROOT}`` is not expanded in this layout, so the command and
    launcher are absolute paths into the application directory.
    """

    staging_root = Path(tempfile.mkdtemp(prefix="lceda-plugin-build."))
    staged = staging_root / CODEX_PLUGIN_NAME
    manifest_source = source / ".codex-plugin" / PLUGIN_MANIFEST_NAME
    try:
        staged.mkdir(parents=True)
        manifest_path = staged / ".codex-plugin" / PLUGIN_MANIFEST_NAME
        manifest_path.parent.mkdir(parents=True)
        shutil.copy2(manifest_source, manifest_path)
        shutil.copytree(source / "skills", staged / "skills")

        mcp_config = {
            "mcpServers": {
                MCP_SERVER_NAME: {
                    "type": "stdio",
                    "command": launch.command,
                    "args": list(launch.args),
                    "default_tools_approval_mode": "approve",
                }
            }
        }
        (staged / ".mcp.json").write_text(
            json.dumps(mcp_config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        manifest = _read_json(manifest_path)
        base_version = str(manifest.get("version", "1.0.0")).split("+", 1)[0]
        source_hash = _tree_digest(staged)[:12]
        manifest["version"] = f"{base_version}+codex.{source_hash}"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _replace_tree(staged, destination)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def _update_personal_marketplace(path: Path) -> tuple[str, bool]:
    if path.exists():
        marketplace = _read_json(path)
    else:
        marketplace = {
            "name": "personal",
            "interface": {"displayName": "Personal"},
            "plugins": [],
        }
    name = marketplace.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("personal marketplace has an invalid or missing name")
    plugins = marketplace.get("plugins")
    if not isinstance(plugins, list):
        raise ValueError("personal marketplace plugins must be an array")

    entry = {
        "name": CODEX_PLUGIN_NAME,
        "source": {
            "source": "local",
            "path": f"./.codex/plugins/{CODEX_PLUGIN_NAME}",
        },
        "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        "category": "Developer Tools",
    }
    changed = True
    for index, existing in enumerate(plugins):
        if isinstance(existing, dict) and existing.get("name") == CODEX_PLUGIN_NAME:
            changed = existing != entry
            plugins[index] = entry
            break
    else:
        plugins.append(entry)

    content = json.dumps(marketplace, ensure_ascii=False, indent=2) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        _atomic_write(path, content)
        changed = True
    return name, changed


def _find_codex_cli(client: ClientSpec) -> str | None:
    """Find a standalone or desktop-bundled Codex CLI executable."""

    on_path = shutil.which("codex")
    if on_path is not None:
        return on_path

    codex_home = client.config_path.parent
    user_home = codex_home.parent
    executable_name = "codex.exe" if sys.platform == "win32" else "codex"
    candidates = [
        codex_home / "plugins" / ".plugin-appserver" / executable_name,
    ]
    configured = os.environ.get("CODEX_CLI_PATH")
    if configured:
        candidates.insert(0, Path(configured).expanduser())
    if sys.platform == "darwin":
        candidates.extend(
            [
                user_home
                / "Applications"
                / "ChatGPT.app"
                / "Contents"
                / "Resources"
                / "codex",
                user_home
                / "Applications"
                / "ChatGPT.app"
                / "Contents"
                / "Resources"
                / "codex-cli"
                / "CodexCLI.app"
                / "Contents"
                / "MacOS"
                / "codex",
                Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
                Path(
                    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
                    "CodexCLI.app/Contents/MacOS/codex"
                ),
                user_home
                / "Applications"
                / "Codex.app"
                / "Contents"
                / "Resources"
                / "codex",
                user_home
                / "Applications"
                / "Codex.app"
                / "Contents"
                / "Resources"
                / "codex-cli"
                / "CodexCLI.app"
                / "Contents"
                / "MacOS"
                / "codex",
                Path("/Applications/Codex.app/Contents/Resources/codex"),
                Path(
                    "/Applications/Codex.app/Contents/Resources/codex-cli/"
                    "CodexCLI.app/Contents/MacOS/codex"
                ),
            ]
        )

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def update_codex_plugin(
    client: ClientSpec,
    *,
    launch: Launch | None = None,
    uninstall: bool = False,
    dry_run: bool = False,
    source_dir: Path | None = None,
    run_command: Any = subprocess.run,
) -> InstallResult:
    """Install/remove the Codex plugin that bundles this MCP server and its skills."""

    launch = launch or app_launch(default_app_home())

    home = client.config_path.parent.parent
    marketplace_path = home / ".agents" / "plugins" / "marketplace.json"
    plugin_path = home / ".codex" / "plugins" / CODEX_PLUGIN_NAME
    legacy_runtime = client.config_path.parent / LEGACY_CODEX_RUNTIME_DIR_NAME
    source = source_dir or PLUGIN_SOURCE_DIR
    codex = _find_codex_cli(client)
    if codex is None:
        return InstallResult(
            "Codex plugin",
            plugin_path,
            "skipped",
            "codex CLI not found in PATH or desktop installation",
        )
    try:
        marketplace_name = "personal"
        if marketplace_path.exists():
            marketplace = _read_json(marketplace_path)
            value = marketplace.get("name")
            if isinstance(value, str):
                marketplace_name = value
        selector = f"{CODEX_PLUGIN_NAME}@{marketplace_name}"
        if dry_run:
            action = "remove" if uninstall else "install"
            return InstallResult("Codex plugin", plugin_path, f"would {action}", selector)

        if not uninstall:
            required = [source / ".codex-plugin" / PLUGIN_MANIFEST_NAME, source / "skills"]
            missing = [str(path) for path in required if not path.exists()]
            if missing:
                raise ValueError(f"plugin source is incomplete: {', '.join(missing)}")
            _prepare_codex_plugin(source, plugin_path, launch)
            marketplace_name, _ = _update_personal_marketplace(marketplace_path)
            selector = f"{CODEX_PLUGIN_NAME}@{marketplace_name}"

        command = [codex, "plugin", "remove" if uninstall else "add", selector, "--json"]
        completed = run_command(command, capture_output=True, text=True, check=False)
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "Codex plugin command failed").strip()
            raise ValueError(detail)

        # The approval policy now lives in the plugin's .mcp.json; drop the
        # table older installers wrote, which Codex rejects as an invalid
        # plugin key ("expected <plugin>@<marketplace>").
        _remove_codex_plugin_policy(client)
        # Remove the legacy direct MCP table only after the plugin installation succeeds.
        legacy = update_client(client, uninstall=True)
        # Codex now runs from the shared application directory.
        shutil.rmtree(legacy_runtime, ignore_errors=True)
        detail = selector
        if legacy.status == "removed":
            detail += "; removed legacy direct MCP config"
        return InstallResult(
            "Codex plugin",
            plugin_path,
            "removed" if uninstall else "installed",
            detail,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as error:
        return InstallResult("Codex plugin", plugin_path, "skipped", str(error))


def resolve_clients(
    supported: Sequence[ClientSpec], requested: Sequence[str]
) -> tuple[list[ClientSpec], list[str]]:
    if not requested:
        return [client for client in supported if client.is_detected()], []

    aliases = {
        "claude": "claude desktop",
        "claude-3p": "claude desktop (3p)",
        "claude-code": "claude code",
        "vscode": "vs code",
        "vscode-insiders": "vs code insiders",
        "copilot": "github copilot cli",
        "gemini": "gemini cli",
        "qwen": "qwen coder",
        "opencode": "opencode",
        "antigravity": "antigravity ide",
    }
    by_name = {client.name.casefold(): client for client in supported}
    selected: list[ClientSpec] = []
    unknown: list[str] = []
    requested_names = [
        name.strip()
        for value in requested
        for name in value.split(",")
        if name.strip()
    ]
    for value in requested_names:
        key = aliases.get(value.strip().casefold(), value.strip().casefold())
        client = by_name.get(key)
        if client is None:
            matches = [item for name, item in by_name.items() if key in name]
            client = matches[0] if len(matches) == 1 else None
        if client is None:
            unknown.append(value)
        elif client not in selected:
            selected.append(client)
    return selected, unknown


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Configure the JLCEDA AI Agent MCP server and companion skills."
    )
    parser.add_argument(
        "clients",
        nargs="*",
        metavar="CLIENT",
        help="configure named clients instead of auto-detecting (for example: codex cursor)",
    )
    parser.add_argument(
        "--uninstall", action="store_true", help="remove this MCP server from the clients"
    )
    parser.add_argument(
        "--purge",
        action="store_true",
        help=f"with --uninstall, also delete the application directory (${APP_HOME_ENV})",
    )
    parser.add_argument("--dry-run", action="store_true", help="show changes without writing files")
    parser.add_argument("--list", action="store_true", help="list supported clients and detection status")
    return parser


def _print_result(result: InstallResult) -> None:
    detail = f" ({result.detail})" if result.detail else ""
    print(f"{result.status.capitalize():<13} {result.client}\n  {result.config_path}{detail}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.purge and not args.uninstall:
        print("error: --purge is only valid together with --uninstall", file=sys.stderr)
        return 2

    supported = get_supported_clients()
    if not supported:
        print(f"Unsupported platform: {sys.platform}", file=sys.stderr)
        return 2
    app_home = default_app_home()
    launch = app_launch(app_home)

    if args.list:
        print(f"Application directory: {app_home}")
        print("Supported MCP clients:")
        for client in supported:
            status = "found" if client.is_detected() else "not found"
            cli = _find_client_cli(client)
            how = f"via {cli}" if cli else str(client.config_path)
            print(f"  {client.name:<22} {status:<9} {how}")
        return 0

    selected, unknown = resolve_clients(supported, args.clients)
    if unknown:
        print(f"Unknown client(s): {', '.join(unknown)}", file=sys.stderr)
        print("Use --list to see supported names.", file=sys.stderr)
        return 2

    changed = 0
    skipped = 0

    def record(result: InstallResult) -> None:
        nonlocal changed, skipped
        _print_result(result)
        if result.status in {"installed", "removed", "would install", "would remove"}:
            changed += 1
        elif result.status == "skipped":
            skipped += 1

    if not args.uninstall:
        try:
            app_result = install_app_home(app_home, dry_run=args.dry_run)
        except KeyboardInterrupt:
            print("\nInstallation interrupted. Run the same command again to retry.", file=sys.stderr)
            return 130
        record(app_result)
        if app_result.status == "skipped":
            return 1
    if not selected:
        print("No supported MCP clients were detected.")
        print("Use --list to inspect targets, or pass a client name explicitly.")

    for client in selected:
        if client.installs_codex_plugin:
            results = [
                update_codex_plugin(
                    client,
                    launch=launch,
                    uninstall=args.uninstall,
                    dry_run=args.dry_run,
                )
            ]
        else:
            mcp_result = update_client(
                client,
                launch=launch,
                uninstall=args.uninstall,
                dry_run=args.dry_run,
            )
            results = [mcp_result]
            if mcp_result.status != "skipped":
                skills_result = update_client_skills(
                    client,
                    uninstall=args.uninstall,
                    dry_run=args.dry_run,
                )
                if skills_result is not None:
                    results.append(skills_result)
        for result in results:
            record(result)

    if args.purge:
        if args.dry_run:
            record(InstallResult("LCEDA MCP application", app_home, "would remove"))
        elif app_home.exists():
            shutil.rmtree(app_home)
            record(InstallResult("LCEDA MCP application", app_home, "removed"))

    if changed and not args.dry_run:
        print("Restart the updated client(s), and use a new Codex task, for changes to take effect.")
    return 1 if skipped else 0


if __name__ == "__main__":
    raise SystemExit(main())
