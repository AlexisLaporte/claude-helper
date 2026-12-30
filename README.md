# claude-helper

Several Claude Code accounts on one Linux machine, with **one** configuration and **one** session database — plus the small tools that make living with many sessions bearable.

```
claude                         Claude Code on the current profile
claude-helper profile …        accounts: list, use, switch, init, doctor
claude-helper sessions …       find past conversations
claude-helper recall …         wake a past session up and ask it something
claude-helper browser …        one browser window per account
```

`ch` is a short alias of `claude-helper`, `man claude-helper` the full reference. Python 3.11+, standard library only, Linux.

## Install

```bash
git clone https://github.com/AlexisLaporte/claude-helper
claude-helper/install.sh
```

Then put `claude-helper/bin` **last** in your `PATH` (end of `~/.bashrc`, and of `~/.profile` if it re-adds `~/.local/bin`):

```bash
export PATH="/path/to/claude-helper/bin:$PATH"
```

`bin/claude` is a wrapper that must come before the binary of the official installer (`~/.local/bin/claude`). The installer rewrites that one on every update, so it is left alone. If anything re-exports `~/.local/bin` afterwards, the plain binary wins again and nothing tells you: `claude` always runs the main profile and `use`/`switch` have no effect. `claude-helper profile doctor` checks for it.

## Profiles

A profile is a `CLAUDE_CONFIG_DIR` — the one thing Claude Code really partitions: the token in the system keyring is named after a hash of the config directory, so two profiles never log each other out.

- The **main profile** is `~/.claude` itself (named `main`, configurable).
- Every other profile is `~/.claude-<name>`. Its login, token and account are its own; **everything else is a symlink to the main profile**: `CLAUDE.md`, `settings*.json`, `agents/`, `hooks/`, `skills/`, `plugins/`, `commands/`… and `projects/`, which holds the transcripts and memory. `/resume` finds any conversation from any account.
- Never shared: `.credentials.json` and `.claude.json` (account, token, organization).

| Command | |
|---|---|
| `profile list [--offline]` | profiles, account, organization and role, quota used (5 hours / 7 days, asked to the API with each profile's token), current one marked `*`; a `≡` note when two profiles are the same account |
| `profile use <name>` | the current profile — the one `claude` launches |
| `profile switch <name> [--force]` | `use`, **and** relaunch every open session on that account with `--resume`. A profile not logged in on this machine is refused before anything changes; in a terminal, the login is offered first |
| `profile live` | open sessions: pid, profile, status, how they can be relaunched; `stuck`: opened but not started, a question waits on its screen (« Trust this folder? »). A switch or restart logs them too |
| `profile restart <session…> \| --all [--force] [--to <profile>] [--model <model>]` | relaunch open sessions on their **own** profile (or on `--to`, without changing the current one) with `--resume`, each one once idle (a new MCP server, say). `--model` resumes them on another model, once: it stays with each session, a later `/model` wins, and the default for new sessions is unchanged. `<session>`: its id, first characters or pid. Detached, so a session can restart itself. Exit 0 scheduled, 3 no such open session (or ambiguous), 4 neither launcher nor kitty window |
| `profile init <name>` | create `~/.claude-<name>` and link it to the main profile; then `/login` in it |
| `profile run <name> [args…]` | sync, launch Claude on that profile, sync again |
| `profile sync [<name>]` | lay the links again, reconcile the MCP servers |
| `profile doctor [<name>]` | check the setup without changing anything |

For a per-profile shortcut: `alias claude-work='claude-helper profile run work'`.

A process already attached to a profile stays on it: `claude` run from inside a session (`CLAUDE_PROFILE` or `CLAUDE_CONFIG_DIR` inherited) never changes account.

**Why `switch` relaunches sessions.** A `/login` inside a session is not enough: the claude.ai MCP servers stay bound to the account the process started with. `switch` reads Claude Code's own registry (`<config>/sessions/<pid>.json`: pid, sessionId, cwd, busy/idle) and, detached, waits for each session to be idle (unless `--force`), stops it (SIGTERM, clean exit) and resumes it on the new profile, in the same terminal, under its own name in Remote Control when `remoteControlAtStartup` is on (a new account means a new link, titled after the machine otherwise). The launcher replaces itself at each relaunch, so an update of claude-helper applies from the next one. Three ways, depending on how the session was started:

1. through the `claude` wrapper: its launcher loops on a marker and resumes by itself;
2. otherwise, in a [kitty](https://sw.kovidgoyal.net/kitty/) window with remote control on: the command is typed back into the window;
3. otherwise the session is left running and the resume command is written to `~/.local/state/claude-helper/switch.log`.

A session that has not exchanged anything yet has no transcript: it starts fresh.

**What is reconciled.** Trust given to a folder (« Do you trust this folder? ») lives in each profile's `.claude.json`: it is copied from a profile that already gave it before every launch, otherwise each switch would reopen the dialog in every window. Local MCP servers live there too: their union is kept on both sides, the main profile winning on a name clash. A file or folder found in a profile where a link should be is merged into the main profile (folders) or set aside as `<name>.replaced-<date>` (files that differ), then linked. Backups expire after 30 days.

**Editing shared files.** Claude Code writes settings through a symlink without trouble (`/config`, `/model`, permission grants). Its Edit/Write tools refuse a symlinked file — loudly, without breaking anything: an agent editing `CLAUDE.md` must target `~/.claude/CLAUDE.md`. A script that rewrites a settings file with `mv tmp file` replaces the link with a plain file: write to `~/.claude/settings.json` only.

## Sessions

```bash
claude-helper sessions                 # the 15 latest, every project — after a crash
claude-helper sessions datastore       # those where you typed that word
claude-helper sessions --here          # only the project of the current directory
claude-helper sessions --name review   # by session name (/rename) or project folder
claude-helper recall review "what did we decide about X?"   # on a fork
claude-helper recall review "go on" --write                  # moves the real conversation forward
```

Each entry prints its resume command. Names are read from the transcripts themselves (last `customTitle`): nothing to maintain. `recall` resumes the session headless (`claude -p --resume`): it reloads its whole history, answers, and exits — on a fork unless `--write`, which refuses a session active less than 15 minutes ago (two processes on one history collide).

## CLAUDE.md files

What a session actually loads (CLAUDE.md cascade, imports, memory) is shown by the `session` mod: `/role` ▸ consignes injectées, each file readable in full and editable.

## Browser

```bash
claude-helper browser [url…]               # the window of the current profile's account
claude-helper browser -p work https://…    # a given profile
claude-helper browser --list
```

One Chrome/Chromium window per account, each with its own cookies (`--user-data-dir` under `~/.local/share/claude-helper/browser/`). `profile run` exports `claude-browser` as `$BROWSER`, so the authentication URL of an MCP server opens by itself in the right account.

## Artifacts

An artifact belongs to the account whose session published it, and only that account's gallery lists it. To find every page from one master account, the artifacts of the secondary profiles are shared with it, automatically:

```toml
# ~/.config/claude-helper/config.toml
artifact_share_to = "me@example.com"      # the master account
artifact_share_from = ["team", "team-2"]  # profiles whose artifacts are shared
artifact_accept_profile = "main"          # a profile whose browser window is signed in as the master
```

```json
// settings.json, shared by every profile
"PostToolUse": [{"matcher": "Artifact|mcp__claude_ai_Claude_Docs__batch",
                 "hooks": [{"type": "command", "command": "/path/to/claude-helper artifact hook", "timeout": 15}]}]
```

After an `Artifact` publish or a Claude Docs creation on one of those profiles, the hook starts `artifact share` in the background (`systemd-run --user`). Neither Claude Code nor the artifact API can share, only the claude.ai page can, so it drives the browser windows of `browser`: the owner's window invites the master as editor, then the master's window accepts the invitation (an invitation nobody accepts expires after 30 days, and no e-mail announces it).

- `claude-helper artifact share <link or id>… [-p profile]`: the same by hand; without ids, retry the failures.
- `claude-helper artifact collect <ssh host>`: share from here what a machine without a screen could not (its browser cannot open there). It reads that machine's failures over ssh and writes nothing there.
- `claude-helper artifact list`: what was shared, and what failed with its reason.
- State: `~/.local/state/claude-helper/artifacts.json`; log: `artifacts.log` next to it.
- The master account gets the editor role: it is checked before the invitation leaves, and any other role shown on the page afterwards is a failure.
- The window opens minimized and stays so: the driver presses its buttons from the keyboard, since a mouse click would raise it. It still needs a screen.
- A window that is already open cannot be driven: the share fails, says so, and `artifact share` retries once it is closed.
- Chrome is the system binary on the window's own profile, reached over CDP, with a Patchright driver run by `uv run --script` (the only dependency, kept out of the package). Never let Playwright or Patchright launch the browser on that profile: their default switches cannot decrypt its cookies, and the window ends up signed out.
- The driver reads the claude.ai interface in French.

## Codex bridge

`codex/skills/claude-bridge` is a [Codex](https://github.com/openai/codex) skill: it talks to the open Claude Code sessions through their native socket and keeps a persistent inbox for their answers. `install.sh` links it into `~/.codex/skills/` when Codex is installed. See its [SKILL.md](codex/skills/claude-bridge/SKILL.md).

## Settings

`~/.config/claude-helper/config.toml`, every key optional:

```toml
main_profile = "main"                # name of the ~/.claude profile
claude_bin = "~/.local/bin/claude"   # the binary of the official installer
browser = ""                         # empty: google-chrome, then chromium
memory_slice = ""                    # systemd user slice for every session, e.g. "claude.slice"
session_env = {}                     # variables every session gets, recall included ("~" expanded)
artifact_share_to = ""               # master account the artifacts are shared with (see Artifacts)
artifact_share_from = []             # profiles whose artifacts are shared
artifact_accept_profile = ""         # profile whose window is signed in as the master
```

When `config.toml` is shared between machines, `machine.toml` beside it holds what one machine changes: same keys, it wins, and its tables are merged into those of `config.toml`. An invalid file is an error at start; a launcher already open keeps the settings it had read and says so.

With `memory_slice`, each session starts through `systemd-run --user --scope --slice=…`: the sessions and everything they spawn share the slice's memory cap, so a pile of tests and builds slows them down instead of freezing the desktop. The slice is yours to define, e.g. `~/.config/systemd/user/claude.slice`:

```ini
[Slice]
MemoryHigh=20G
MemoryMax=22G
```

State lives in `~/.local/state/claude-helper/` (current profile, relaunch markers, switch log, and `switch.json`: the last `switch`, `{"to": profile, "at": ms}`).

## Tests

```bash
python3 -m unittest discover -s tests
(cd codex/skills/claude-bridge/scripts && python3 -m unittest discover -p 'test_*.py')
```

Tests run in a throwaway `$HOME`. The man page is rendered from the argument parser; a test fails until it is rendered again after a change to the commands:

```bash
python3 -m claude_helper.manpage > man/man1/claude-helper.1
```

## License

MIT
