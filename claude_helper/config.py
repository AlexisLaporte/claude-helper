"""Paths and user settings.

Everything is computed at call time from $HOME and the XDG variables, so a test
(or a throwaway environment) only has to change the environment.

Settings live in $XDG_CONFIG_HOME/claude-helper/config.toml, all optional. When that file is
shared between machines, machine.toml beside it holds what this machine changes: same keys, it
wins, and its tables are merged into those of config.toml.

    main_profile = "main"                  # name of the ~/.claude profile
    claude_bin = "~/.local/bin/claude"     # the binary the official installer manages
    browser = ""                           # empty: google-chrome, then chromium
    memory_slice = ""                      # systemd user slice every session runs in (e.g.
                                           # "claude.slice"): one memory cap for all of them
    session_env = {}                       # variables set for every session, recall included,
                                           # "~" expanded, e.g. { CLAUDE_CODE_PLUGIN_DIRS =
                                           # "~/mods/fiche-role" }
    artifact_share_to = ""                 # the master account: every artifact of the
                                           # profiles below is shared with it (artifacts.py)
    artifact_share_from = []               # profiles whose artifacts are shared, e.g. ["team"]
    artifact_accept_profile = ""           # a profile whose browser window is signed in
                                           # as artifact_share_to: it accepts the invitations
"""
import os
import sys
import tomllib
from pathlib import Path

DEFAULTS = {
    "main_profile": "main",
    "claude_bin": "~/.local/bin/claude",
    "browser": "",
    "memory_slice": "",
    "session_env": {},
    "artifact_share_to": "",
    "artifact_share_from": [],
    "artifact_accept_profile": "",
}

REPO = Path(__file__).resolve().parent.parent
ENTRY = REPO / "bin" / "claude-helper"


def _xdg(variable, fallback):
    return Path(os.environ.get(variable) or Path.home() / fallback)


def config_file():
    return _xdg("XDG_CONFIG_HOME", ".config") / "claude-helper" / "config.toml"


def machine_file():
    return config_file().with_name("machine.toml")


def state_dir():
    """Current profile, relaunch markers, switch log."""
    return _xdg("XDG_STATE_HOME", ".local/state") / "claude-helper"


def data_dir():
    """One browser user-data-dir per account."""
    return _xdg("XDG_DATA_HOME", ".local/share") / "claude-helper"


def main_dir():
    """The main profile: owns the shared config and the session database."""
    return Path.home() / ".claude"


_loaded = {}  # path -> (stamp, values): the last valid content this process read


def _parse(path):
    with path.open("rb") as f:
        values = tomllib.load(f)
    unknown = set(values) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"unknown setting(s): {', '.join(sorted(unknown))}")
    return values


def _load(path):
    """The file's settings, read again when it changes. An invalid file is an error at start. A
    launcher already open keeps what it had read, and says so: the file may be written for a
    newer version than the code it holds, and dying there would lose its session."""
    if not path.exists():
        return {}
    stamp = path.stat().st_mtime_ns
    known = _loaded.get(path)
    if known and known[0] == stamp:
        return known[1]
    try:
        values = _parse(path)
    except ValueError as error:  # TOMLDecodeError included
        if not known:
            raise SystemExit(f"{path}: {error}") from None
        print(f"{path}: {error} (settings read at start kept)", file=sys.stderr)
        values = known[1]
    _loaded[path] = (stamp, values)
    return values


def setting(key):
    shared, own = _load(config_file()), _load(machine_file())
    value = shared.get(key, DEFAULTS[key])
    if key not in own:
        return value
    if isinstance(value, dict) and isinstance(own[key], dict):
        return {**value, **own[key]}
    return own[key]


def claude_bin():
    return Path(setting("claude_bin")).expanduser()


