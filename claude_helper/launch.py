"""Launching Claude on a profile, switching every open session to another one, and
restarting a session on its own profile (to load a new MCP server, say).

A `/login` inside a session is not enough to change account: the claude.ai MCP
servers stay bound to the account the process started with. Switching therefore
means stopping each session and resuming it (`--resume`) on the new profile.

Claude Code's own registry says what to relaunch and where: it writes
<config>/sessions/<pid>.json for each live session (pid, sessionId, cwd,
status busy|idle|waiting, kind).
"""
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import config, profiles
from .term import die, green, grey

LAUNCHER_VAR = "CLAUDE_HELPER_LAUNCHER_PID"
# Options of the original command line kept on relaunch. Everything else (initial
# prompt, --resume, --continue…) is dropped: a relaunch always resumes the same session.
OPTIONS_WITH_VALUE = ("--permission-mode", "--model", "--effort", "--add-dir", "--mcp-config",
                      "--agent", "--settings", "--append-system-prompt")
FLAGS = ("--dangerously-skip-permissions", "--verbose", "--chrome", "--no-chrome", "--ide",
         "--strict-mcp-config")
KEEP_NAME = "--keep-remote-name"  # ours, for `profile run`: the resumed session shows its own name in Remote Control
START_GRACE = 25  # seconds a session may take to come up before it counts as stuck
SWITCH_TIMEOUT = 1800


def relaunch_dir():
    return config.state_dir() / "relaunch"


def model_once_path(session_id):
    return config.state_dir() / "model-once" / session_id


def take_model_once(args):
    """`restart --model` leaves the model for the next launch of a session, taken here once: Claude Code then keeps
    it with the conversation. Left in the command line, it would undo a later /model at every relaunch."""
    if "--resume" not in args[:-1]:
        return args
    path = model_once_path(args[args.index("--resume") + 1])
    if not path.is_file():
        return args
    model = path.read_text().strip()
    path.unlink()
    if "--model" in args[:-1]:
        at = args.index("--model")
        args = args[:at] + args[at + 2:]
    return ["--model", model, *args]


def switch_log():
    return config.state_dir() / "switch.log"


def note_switch(name):
    """The last account change, for what reopens closed sessions later (the yah mod): those whose last turn
    is older than `at` (ms) follow it to `to`. Written by `switch` only: `use` and `restart --to` move no one else."""
    path = config.state_dir() / "switch.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_name(f"{path.name}.{os.getpid()}")
    draft.write_text(json.dumps({"to": name, "at": int(time.time() * 1000)}) + "\n")
    draft.replace(path)


def kept_options(args):
    kept, args = [], list(args)
    while args:
        arg = args.pop(0)
        if arg in FLAGS:
            kept.append(arg)
        elif arg in OPTIONS_WITH_VALUE:
            kept.append(arg)
            if args:
                kept.append(args.pop(0))
    return kept


def has_transcript(session_id):
    """A session with no exchange yet has no transcript: --resume would fail."""
    return any((config.main_dir() / "projects").glob(f"*/{session_id}.jsonl"))


def session_name(session_id):
    """The name given to a session (/rename): the last custom-title line of its transcript, or ""."""
    name = ""
    for path in (config.main_dir() / "projects").glob(f"*/{session_id}.jsonl"):
        with open(path, "rb") as lines:
            for line in lines:
                if line.startswith(b'{"type":"custom-title"'):
                    name = json.loads(line).get("customTitle")
    # Shown in Remote Control, passed as one argument: nothing but text.
    return "".join(c for c in name if c.isprintable()).strip() if isinstance(name, str) else ""


def remote_control_name(session_id):
    """On another account, Remote Control starts a new link under a default title (« Chat on <host> »)
    and /rename no longer changes it: the resumed session must be launched with its name."""
    if profiles.read_json(config.main_dir() / "settings.json").get("remoteControlAtStartup") is not True:
        return []
    name = session_name(session_id)
    return [f"--remote-control={name}"] if name else []


def claude_command(real, args):
    """One session's command line. With `memory_slice` set, the session runs in that systemd
    user slice: every session and all it spawns (tests, builds, installs) share its memory cap,
    which the kernel enforces whatever the session runs."""
    slice_name = config.setting("memory_slice")
    if not slice_name:
        return [str(real), *args]
    if not shutil.which("systemd-run"):
        die(f"memory_slice = {slice_name!r} needs systemd-run, missing here")
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--slice={slice_name}",
            "--", str(real), *args]


def session_env():
    """The `session_env` table: variables every session gets, `~` expanded in each value."""
    table = config.setting("session_env")
    if not isinstance(table, dict) or not all(isinstance(v, str) for v in table.values()):
        die(f"session_env must be a table of strings, not {table!r}")
    return {key: os.path.expanduser(value) for key, value in table.items()}


def run(name, args):
    """Sync, launch Claude, sync again — and start over on another profile when `switch`
    left a marker <state>/relaunch/<pid of this launcher>."""
    path = profiles.require(name)
    real = config.claude_bin()
    if real.resolve() == config.ENTRY.resolve():
        die(f"{real} is the claude-helper wrapper itself: the Claude Code install is gone?")
    relaunch_dir().mkdir(parents=True, exist_ok=True)
    marker = relaunch_dir() / str(os.getpid())
    # Ctrl+C belongs to Claude: the launcher must survive it to sync and relaunch.
    signal.signal(signal.SIGINT, lambda *_: None)
    if KEEP_NAME in args:
        args = [arg for arg in args if arg != KEEP_NAME]
        if "--resume" in args[:-1]:
            args += remote_control_name(args[args.index("--resume") + 1])
    marker.unlink(missing_ok=True)
    profiles.sync(name, quiet=True)
    for cwd in {os.getcwd(), os.environ.get("PWD") or os.getcwd()}:
        profiles.propagate_trust(path, cwd)
    env = dict(os.environ, CLAUDE_PROFILE=name, BROWSER=str(config.ENTRY.parent / "claude-browser"))
    env.update(session_env())
    env[LAUNCHER_VAR] = str(os.getpid())
    if name == profiles.main_name():
        env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        env["CLAUDE_CONFIG_DIR"] = str(path)
    code = subprocess.call(claude_command(real, take_model_once(args)), env=env)
    profiles.sync(name, quiet=True)  # what the session changed goes up to the main profile
    if not marker.exists():
        return exit_code(code)
    target, session_id = marker.read_text().split()[:2]
    marker.unlink()
    if not profiles.exists(target):
        return exit_code(code)
    args = kept_options(args)
    if has_transcript(session_id):
        args += ["--resume", session_id, KEEP_NAME]
        grey(f"↻ resuming the session on profile {target}")
    else:
        grey(f"↻ empty session: new session on profile {target}")
    # Same process, code read again: a launcher lives for days, and would relaunch with the code it started with.
    sys.stdout.flush()
    os.execv(config.ENTRY, [str(config.ENTRY), "profile", "run", target, *args])


def exit_code(code):
    return code if code >= 0 else 128 - code  # killed by a signal: the shell convention


def is_logged_in(name):
    """What Claude Code itself says of this profile's login; an unreadable answer is an error, not a no."""
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "CLAUDE_PROFILE")}
    if name != profiles.main_name():
        env["CLAUDE_CONFIG_DIR"] = str(profiles.directory(name))
    out = subprocess.run([str(config.claude_bin()), "auth", "status"], env=env, stdin=subprocess.DEVNULL,
                         capture_output=True, text=True, timeout=60)
    try:
        return json.loads(out.stdout)["loggedIn"] is True
    except (ValueError, KeyError, TypeError):
        die(f"cannot read the login of profile {name} (claude auth status, code {out.returncode})")


def require_login(name):
    """Before any session is stopped: on a profile without a login, each one would come back to a
    login screen. In a terminal, the login is offered on the spot."""
    profiles.require(name)
    if is_logged_in(name):
        return
    if sys.stdin.isatty():
        print(f"Profile {name} is not logged in on this machine: log in first, the sessions follow.")
        run(name, ["auth", "login"])
        if is_logged_in(name):
            return
    die(f"profile {name} is not logged in on this machine, nothing changed. "
        f"In a terminal here: claude-helper profile run {name} auth login")


def use(name):
    profiles.set_current(name)
    green(f"current profile: {name} — `claude` now launches it")


# --- live sessions -------------------------------------------------------------

def env_of(pid, key):
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return ""
    prefix = key.encode() + b"="
    return next((e[len(prefix):].decode() for e in entries if e.startswith(prefix)), "")


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def live_sessions():
    """Interactive sessions whose process is alive, one dict per pid."""
    seen = {}
    for path in profiles.all_dirs():
        for file in (path / "sessions").glob("*.json"):
            entry = profiles.read_json(file)
            pid = entry.get("pid")
            if entry.get("kind") != "interactive" or pid in seen or not alive(pid):
                continue
            seen[pid] = dict(entry, file=file, profile=profiles.name_of(path))
    return list(seen.values())


def launched_by(pid):
    if alive(env_of(pid, LAUNCHER_VAR)):
        return "launcher"
    if kitty_window(pid):
        return "kitty"
    return "manual"


def not_started(live_pids):
    """Sessions this launcher opened that never came up: Claude Code runs but waits on a question asked
    before the session starts (« Trust this folder? »…). One dict per pid."""
    found = []
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            pid, args = int(proc.name), (proc / "cmdline").read_bytes().decode(errors="replace").split("\0")
            stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            ppid, age = stat[1], uptime - int(stat[19]) / os.sysconf("SC_CLK_TCK")
            if (pid in live_pids or age < START_GRACE
                    or ppid != env_of(pid, LAUNCHER_VAR) or args[0] != str(config.claude_bin())
                    or "-p" in args or "--print" in args):
                continue
            found.append({"pid": pid, "profile": env_of(pid, "CLAUDE_PROFILE"), "cwd": os.readlink(proc / "cwd"),
                          "launcher": ppid, "sessionId": args[args.index("--resume") + 1] if "--resume" in args else ""})
        except (OSError, ValueError, IndexError):
            continue  # gone meanwhile, or not ours
    return found


def live():
    row = "%-8s %-10s %-8s %-9s %-38s %s"
    print(row % ("PID", "PROFILE", "STATUS", "RELAUNCH", "SESSION", "CWD"))
    sessions = live_sessions()
    for s in sessions:
        print(row % (s["pid"], s["profile"], s.get("status", "?"), launched_by(s["pid"]),
                     s.get("sessionId", ""), s.get("cwd", "")))
    stuck = not_started({s["pid"] for s in sessions})
    for s in stuck:
        print(row % (s["pid"], s["profile"], "stuck", "-", s["sessionId"], s["cwd"]))
    if stuck:
        grey(f"stuck: {len(stuck)} session(s) not started, a question waits on their screen")


# --- switch --------------------------------------------------------------------

def switch(name, force=False):
    require_login(name)
    use(name)
    note_switch(name)
    sessions = live_sessions()
    todo = [s for s in sessions if s["profile"] != name]
    if not todo:
        grey(f"no open session to relaunch ({len(sessions)} already on {name})")
        return
    print(f"{len(todo)} session(s) to relaunch on {name}, {len(sessions) - len(todo)} already on it. "
          "Each one resumes with --resume as soon as it is idle"
          + (" (--force: without waiting)." if force else "."))
    grey(f"log: {switch_log()}")
    config.state_dir().mkdir(parents=True, exist_ok=True)
    detach(["profile", "_switch-worker", name, str(int(force))])


def detach(args):
    """Run claude-helper <args> detached, logging to the switch log: the session that gave the
    order can be relaunched too."""
    config.state_dir().mkdir(parents=True, exist_ok=True)
    with switch_log().open("a") as log:
        subprocess.Popen([str(config.ENTRY), *args],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


# --- restart -------------------------------------------------------------------

# Exit codes of `restart`, relied upon by the collab mod's /redemarrer.
RESTART_UNKNOWN = 3   # no open session matches, or the prefix is ambiguous
RESTART_MANUAL = 4    # open, but neither a launcher nor a kitty window can relaunch it


def restart(targets, every=False, force=False, to=None, model=None):
    """Relaunch open sessions on their own profile, or on `to`, with --resume, each one as soon as
    it is idle (a session asking for its own restart is busy until its turn ends). Returns at once,
    0 once the restart is scheduled: the waiting happens in a detached worker. The current profile
    is left as it is: `to` moves these sessions only. `model` changes their model, not the default."""
    if to:
        require_login(to)
    sessions = live_sessions()
    if every:
        todo = sessions
    else:
        todo = []
        for target in targets:
            found = [s for s in sessions if s.get("sessionId", "").startswith(target) or str(s["pid"]) == target]
            if len(found) != 1:
                print(f"{target}: " + ("no open session" if not found else
                                       f"ambiguous ({' '.join(s['sessionId'][:8] for s in found)})"))
                return RESTART_UNKNOWN
            todo += found
    manual = [s for s in todo if launched_by(s["pid"]) == "manual"]
    if manual and not every:
        for s in manual:
            print(f"{s['sessionId'][:8]}: neither launcher nor kitty window, cannot be relaunched")
        return RESTART_MANUAL
    todo = [s for s in todo if s not in manual]
    if not todo:
        grey("no open session to restart")
        return RESTART_UNKNOWN
    if model:
        for s in todo:
            path = model_once_path(s["sessionId"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(model + "\n")
    print(f"{len(todo)} session(s) to restart on " + (to or "their profile") + (f", model {model}" if model else "")
          + (f", {len(manual)} left running (no launcher, no kitty window)" if manual else "")
          + (". --force: without waiting." if force else ", each one as soon as it is idle."))
    grey(f"log: {switch_log()}")
    detach(["profile", "_restart-worker", str(int(force)), to or "-", *(s["sessionId"] for s in todo)])
    return 0


def log(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


def stop(pid):
    """SIGTERM (clean exit), then SIGKILL after 10 s."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        for _ in range(20):
            if not alive(pid):
                return
            time.sleep(0.5)


def kitty_foreground(listen_on, window_id):
    """Names of the foreground processes of a kitty window."""
    out = subprocess.run(["kitty", "@", "--to", listen_on, "ls"], capture_output=True, text=True)
    if out.returncode:
        return None
    for os_window in json.loads(out.stdout):
        for tab in os_window["tabs"]:
            for window in tab["windows"]:
                if window["id"] == int(window_id):
                    return [Path(p["cmdline"][0]).name for p in window["foreground_processes"]]
    return None


def kitty_window(pid):
    """(listen_on, window_id) of the kitty window the session runs in, if that window still
    answers. The variables alone are not enough: a process started from a kitty that has
    since closed (Claude Desktop launched from a terminal) inherits them all the same."""
    listen_on, window_id = env_of(pid, "KITTY_LISTEN_ON"), env_of(pid, "KITTY_WINDOW_ID")
    if listen_on and window_id and shutil.which("kitty") and kitty_foreground(listen_on, window_id):
        return listen_on, window_id
    return None


SHELLS = ("bash", "zsh", "fish", "sh", "-bash", "-zsh")


def back_to_shell(listen_on, window_id):
    """The window is back to its shell once the shell is its ONLY foreground process
    (a launcher script running bash would otherwise pass for it)."""
    for _ in range(30):
        foreground = kitty_foreground(listen_on, window_id) or []
        if len(foreground) == 1 and foreground[0] in SHELLS:
            return True
        time.sleep(0.5)
    return False


def relaunch(session, target):
    pid, sid, cwd = session["pid"], session["sessionId"], session["cwd"]
    # Absolute path: the shell of the window may predate the PATH that has claude-helper.
    command = f"cd {shlex.quote(cwd)} && {shlex.quote(str(config.ENTRY))} profile run {target} --resume {sid} {KEEP_NAME}"
    # KEEP_NAME, never the name itself: this line is typed in a shell.
    launcher = env_of(pid, LAUNCHER_VAR)
    window = kitty_window(pid)
    if alive(launcher):
        (relaunch_dir() / launcher).write_text(f"{target}\n{sid}\n")
        stop(pid)
        log(f"  {pid} relaunched by its launcher ({sid})")
    elif window and (not command.isprintable() or "\\" in command):
        # Typed in a terminal, control characters act; and shells disagree on a quoted backslash.
        log(f"  ✗ {pid}: unusual characters in its directory, left running: relaunch it by hand ({sid})")
    elif window:
        listen_on, window_id = window
        stop(pid)
        if back_to_shell(listen_on, window_id):
            # --stdin: sent as is. As an argument, kitty would decode backslash escapes, which undoes the quoting.
            subprocess.run(["kitty", "@", "--to", listen_on, "send-text", "--match", f"id:{window_id}",
                            "--stdin"], input=(command + "\r").encode())
            log(f"  {pid} relaunched in its kitty window ({sid})")
        else:
            log(f"  ✗ {pid}: kitty window {window_id} did not come back to its shell. By hand:\n      {command}")
    else:
        log(f"  ✗ {pid}: neither launcher nor kitty window, left running. To relaunch it:\n      {command}")


def switch_worker(target, force):
    log(f"=== switch to {target} (force={int(force)})")
    done = relaunch_when_idle({s["pid"]: (s, target) for s in live_sessions() if s["profile"] != target}, force)
    log(f"=== done: {done} session(s) relaunched on {target}")
    notify(f"Claude → {target}", f"{done} session(s) relaunched")


def restart_worker(force, to, session_ids):
    log(f"=== restart {' '.join(sid[:8] for sid in session_ids)} on {to or 'their profile'} (force={int(force)})")
    done = relaunch_when_idle({s["pid"]: (s, to or s["profile"]) for s in live_sessions()
                               if s.get("sessionId") in session_ids}, force)
    log(f"=== done: {done} session(s) restarted")
    notify("Claude", f"{done} session(s) restarted")


def notify(title, text):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", title, text])


def log_unanswered(launchers):
    """Once relaunched, a session may stop on a question (trust, account): say which in the log."""
    time.sleep(START_GRACE + 5)
    sessions = live_sessions()
    waiting = [s for s in sessions if s.get("status") == "waiting" and env_of(s["pid"], LAUNCHER_VAR) in launchers]
    stuck = [s for s in not_started({s["pid"] for s in sessions}) if s["launcher"] in launchers]
    for s in waiting + stuck:
        log(f"  ⚠ {s['pid']} waits on a question on its screen ({s.get('sessionId') or 'new session'}, {s.get('cwd', '')})")
    return len(waiting) + len(stuck)


def relaunch_when_idle(waiting, force):
    """Relaunch each {pid: (session, profile)} as soon as it is not busy; the number relaunched."""
    launchers = {env_of(pid, LAUNCHER_VAR) for pid in waiting} - {""}
    start = time.time()
    relaunch_dir().mkdir(parents=True, exist_ok=True)
    done = 0
    while waiting:
        for pid, (session, target) in list(waiting.items()):
            if not alive(pid):
                log(f"  {pid} ended by itself")
                del waiting[pid]
                continue
            status = profiles.read_json(session["file"]).get("status", "?")
            if force or status != "busy":
                relaunch(session, target)
                done += 1
                del waiting[pid]
        if not waiting:
            break
        if time.time() - start > SWITCH_TIMEOUT:
            log(f"  ✗ giving up after {SWITCH_TIMEOUT // 60} min, still busy: {' '.join(map(str, waiting))}")
            break
        time.sleep(3)
    if done and launchers:
        log_unanswered(launchers)
    return done
