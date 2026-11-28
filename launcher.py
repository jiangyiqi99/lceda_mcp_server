"""Single entry point for the installed JLCEDA MCP application.

``install.py`` copies the server into a per-user application directory
(``~/.lceda_mcp`` on macOS/Linux, ``%LOCALAPPDATA%\\lceda_mcp`` on Windows)::

    ~/.lceda_mcp/
      app/          this file, the server code, install.py and the skills
      .venv/        private Python environment with the server dependencies
      config.json   {"env": {"JLCEDA_PORT": "8000", ...}} -- user settings
      logs/         background broker log
      bin/          lceda-mcp wrapper (``lceda-mcp stdio|broker|install``)

Every MCP client is configured to run ``<venv python> app/launcher.py stdio``,
so nothing depends on the source checkout or on the shell environment the
client was started from.  Values in ``config.json`` fill in ``JLCEDA_*``
settings; variables already present in the real environment still win.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Mapping, MutableMapping, Sequence

APP_DIR_NAME = "lceda_mcp"
APP_HOME_ENV = "LCEDA_MCP_HOME"
CONFIG_NAME = "config.json"
COMMANDS = ("stdio", "broker", "install")


def default_app_home(
    *,
    platform: str | None = None,
    home: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    environ = os.environ if environ is None else environ
    override = environ.get(APP_HOME_ENV)
    if override:
        return Path(override).expanduser()
    platform = platform or sys.platform
    home = home or Path.home()
    if platform == "win32":
        local = environ.get("LOCALAPPDATA")
        return (Path(local) if local else home / "AppData" / "Local") / APP_DIR_NAME
    return home / f".{APP_DIR_NAME}"


def installed_app_home() -> Path:
    """The application directory this launcher was installed into."""

    here = Path(__file__).resolve().parent
    if here.name == "app" and (here.parent / CONFIG_NAME).is_file():
        return here.parent
    return default_app_home()


def apply_config(app_home: Path, environ: MutableMapping[str, str] | None = None) -> None:
    environ = os.environ if environ is None else environ
    path = app_home / CONFIG_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except ValueError as error:
        raise SystemExit(f"{path} is not valid JSON: {error}") from error
    env = data.get("env", {}) if isinstance(data, dict) else None
    if not isinstance(env, dict):
        raise SystemExit(f'{path}: "env" must be a JSON object')
    for key, value in env.items():
        environ.setdefault(str(key), str(value))
    environ.setdefault("JLCEDA_BROKER_LOG", str(app_home / "logs" / "broker.log"))


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args.pop(0) if args else "stdio"
    if command not in COMMANDS:
        print(f"usage: lceda-mcp [{'|'.join(COMMANDS)}] [args...]", file=sys.stderr)
        return 2
    apply_config(installed_app_home())

    if command == "stdio":
        import contextlib

        import stdio_bridge

        with contextlib.suppress(KeyboardInterrupt):
            stdio_bridge.main()
        return 0
    if command == "broker":
        import main as broker

        broker.main()
        return 0
    import install

    return install.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
