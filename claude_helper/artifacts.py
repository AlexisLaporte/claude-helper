"""Share every artifact a secondary account publishes with the master account.

An artifact belongs to the account whose session published it. With several
accounts, the pages scatter: each lives in a gallery only its account sees.
Neither Claude Code nor the artifact API can share one, only the claude.ai web
page can, so this drives the account's browser window (see browser.py):

1. the window of the publishing profile invites `artifact_share_to` as editor;
2. the window of `artifact_accept_profile`, signed in as that address, accepts
   the invitation (an invitation nobody accepts expires after 30 days, and no
   e-mail announces it).

`artifact hook` is a PostToolUse hook: after an Artifact publish or a Claude
Docs creation on one of `artifact_share_from`, it starts `artifact share` in the
background. Done ids are kept in <state>/artifacts.json, so a republish costs
nothing; failures stay there too and `artifact share` without ids retries them.
Everything is logged to <state>/artifacts.log.

Chrome is the system binary on the window's own --user-data-dir, reached over
CDP. Never a browser launched by Playwright/Patchright on that directory: their
default switches (--password-store=basic…) cannot decrypt the cookies, and the
window is signed out.
"""
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import browser, config, profiles
from .term import die

URL = re.compile(r"https://claude\.ai/(?:code/)?artifacts?/([A-Za-z0-9-]{16,})")
DRIVER = Path(__file__).resolve().parent / "artifact_driver.py"


def state_file():
    return config.state_dir() / "artifacts.json"


def log_file():
    return config.state_dir() / "artifacts.log"


def log(message):
    config.state_dir().mkdir(parents=True, exist_ok=True)
    with log_file().open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")


def load_state():
    path = state_file()
    return json.loads(path.read_text()) if path.exists() else {}


def save_state(state):
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.replace(path)


def artifact_id(text):
    """The id of a claude.ai artifact link (or of a bare id)."""
    match = URL.search(text)
    if match:
        return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9-]{16,}", text):
        return text
    die(f"not an artifact link or id: {text}")


# --- the hook -----------------------------------------------------------------

def published_id(event):
    """The artifact a PostToolUse event created or republished, else None.

    Only the first link of the answer counts: a creation from a type also lists
    the links of its design systems, which belong to someone else."""
    tool, given = event.get("tool_name", ""), event.get("tool_input") or {}
    if tool == "Artifact":
        if given.get("action", "publish") != "publish" or given.get("asset"):
            return None
    elif tool.endswith("Claude_Docs__batch"):
        if not (given.get("container") or {}).get("create"):
            return None
    else:
        return None
    match = URL.search(json.dumps(event.get("tool_response", ""), ensure_ascii=False))
    return match.group(1) if match else None


def hook(stream=None):
    """Read the hook event, start the share in the background, return at once.
    It never fails the tool call: a problem goes to the log."""
    try:
        event = json.load(stream or sys.stdin)
        name = profiles.of_this_process()
        if name not in config.setting("artifact_share_from"):
            return 0
        slug = published_id(event)
        if not slug or slug in done_ids():
            return 0
        background(["artifact", "share", "--profile", name, slug])
        log(f"hook {name}: share of {slug} started")
    except Exception as error:  # the hook must not break the session
        log(f"hook error: {error!r}")
    return 0


def done_ids():
    return {k for k, v in load_state().items() if v.get("status") == "done"}


def background(args):
    """Detached from the session: it must outlive it, and a session's sandbox
    kills what it spawns. The graphical variables go along, Chrome needs them."""
    if not shutil.which("systemd-run"):
        raise RuntimeError("systemd-run missing: cannot start the share in the background")
    keep = ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "PATH", "HOME")
    env = [f"--setenv={k}={os.environ[k]}" for k in keep if os.environ.get(k)]
    out = log_file()
    subprocess.run(["systemd-run", "--user", "--quiet", "--collect", *env,
                    f"--property=StandardOutput=append:{out}", f"--property=StandardError=append:{out}",
                    "--", sys.executable, str(config.ENTRY), *args], check=True,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


# --- the share ----------------------------------------------------------------

@contextmanager
def lock():
    config.state_dir().mkdir(parents=True, exist_ok=True)
    with (config.state_dir() / "artifacts.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def window_running(directory):
    flag = f"--user-data-dir={directory}".encode()
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if flag in cmdline.read_bytes().split(b"\0"):
                return True
        except OSError:
            continue
    return False


# Under Wayland, Chrome was seen not drawing its window, and no click landed in it: through X11, and
# told not to rest when covered, Chrome keeps drawing.
DRAWN_BEHIND = ("--ozone-platform=x11", "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding")


def has_screen():
    return bool(os.environ.get("DISPLAY"))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def window(name):
    """The profile's browser, started with a debugging port and no window: the driver opens it, minimized."""
    if not has_screen():
        raise RuntimeError("no screen on this machine: share it from one that has a screen, "
                           "with `claude-helper artifact share --profile <profile> <id>`")
    directory = browser.windows_dir() / browser.window_of(name)
    if window_running(directory):
        raise RuntimeError(f"the browser window of {name} is already open ({directory.name}): "
                           "close it, then `claude-helper artifact share` retries")
    port = free_port()
    proc = subprocess.Popen([browser.binary(), f"--user-data-dir={directory}", f"--remote-debugging-port={port}",
                             "--no-first-run", "--no-default-browser-check", "--window-size=1600,1000",
                             *DRAWN_BEHIND, "--no-startup-window"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError(f"the browser of {name} did not open its debugging port")
        yield port
    finally:
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.terminate()


def drive(port, *args):
    """Run the Patchright driver; it prints one JSON object per artifact."""
    if not shutil.which("uv"):
        raise RuntimeError("uv missing: the browser driver runs with `uv run --script`")
    out = subprocess.run(["uv", "run", "--quiet", "--script", str(DRIVER), str(port), *args],
                         capture_output=True, text=True, timeout=60 * 20)
    results = [json.loads(line) for line in out.stdout.splitlines() if line.startswith("{")]
    if out.returncode and not results:
        raise RuntimeError(f"driver failed: {out.stderr.strip()[-400:]}")
    return results


def share(ids, name=None):
    to, acceptor = config.setting("artifact_share_to"), config.setting("artifact_accept_profile")
    if not to or not acceptor:
        die("set artifact_share_to and artifact_accept_profile in config.toml")
    with lock():
        state = load_state()
        if not ids:  # retry what failed
            ids = [k for k, v in state.items() if v.get("status") != "done"]
            if not ids:
                print("nothing to retry")
                return 0
        jobs = {}
        for slug in map(artifact_id, ids):
            owner = name or state.get(slug, {}).get("profile") or profiles.of_this_process()
            if state.get(slug, {}).get("status") != "done":
                jobs.setdefault(owner, []).append(slug)
        failed = 0
        for owner, slugs in jobs.items():
            try:
                with window(owner) as port:
                    invited = drive(port, "invite", to, *slugs)
                ok = [r["id"] for r in invited if r["status"] in ("ok", "already")]
                accepted = []
                if ok:
                    with window(acceptor) as port:
                        accepted = drive(port, "accept", to, *ok)
                results = {r["id"]: r for r in invited if r["id"] not in ok}
                results.update({r["id"]: r for r in accepted})
            except RuntimeError as error:
                results = {s: {"id": s, "status": "failed", "detail": str(error)} for s in slugs}
            for slug in slugs:
                r = results.get(slug, {"status": "failed", "detail": "no answer from the driver"})
                good = r["status"] in ("ok", "already")
                failed += not good
                state[slug] = {"profile": owner, "status": "done" if good else "failed",
                               "title": r.get("title", ""), "detail": r.get("detail", ""),
                               "at": f"{datetime.now():%Y-%m-%d %H:%M}"}
                line = f"{owner} {slug} {'done' if good else 'FAILED'} {r.get('title', '')} {r.get('detail', '')}"
                print(line)
                log(line)
            save_state(state)
    return 1 if failed else 0


def collect(host):
    """Share from here what a machine without a screen could not: its failures, read over ssh, never written back.
    What is done here stays done, whatever that machine still lists."""
    out = subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "--", host,
                          "cat ~/.local/state/claude-helper/artifacts.json"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    if out.returncode:
        die(f"{host}: {out.stderr.strip()[-300:] or 'its list cannot be read'}")
    done, allowed, waiting = done_ids(), config.setting("artifact_share_from"), {}
    for slug, v in json.loads(out.stdout).items():
        if v.get("status") != "done" and slug not in done:
            if v.get("profile") not in allowed:
                die(f"{host}: {slug} belongs to {v.get('profile')}, not in artifact_share_from")
            waiting.setdefault(v["profile"], []).append(artifact_id(slug))
    if not waiting:
        print(f"{host}: nothing to share")
        return 0
    return max(share(slugs, name) for name, slugs in waiting.items())


def listing():
    for slug, v in load_state().items():
        print(f"  {v['status']:<6} {v['at']}  {v['profile']:<10} {slug}  {v.get('title', '')}"
              + (f"  — {v['detail']}" if v["status"] != "done" else ""))
