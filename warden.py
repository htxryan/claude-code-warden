#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""warden: watch Claude Code sessions and clean up the processes they leave.

Every process that a Claude Code session starts inherits CLAUDE_PID (and the
Desktop session id) in its environment. That stays true after the process
detaches with nohup or setsid and launchd adopts it. warden reads those
variables, so it can tell which session owns each node, python, bun or uv
process, and whether that session still runs.

Commands (all read-only unless --yes):
  warden [top] [-w SECS]       sessions, leftovers, other big consumers
  warden leftovers [--json]    processes that a session left behind, by tier
  warden reap [--tier T,...] [--yes]
                               stop leftovers (default tiers: dead,gone,archived)
  warden kill-session ID [--with-claude] [--yes]
                               stop the tasks of one session (pid, local_ id,
                               session id or part of the title)
  warden tick                  one launchd step: sample, snapshot, auto-reap,
                               lower CPU priority under load, notify
  warden log [--hours N] [--snapshot]
                               summary of recent samples and reaps, or the
                               last process snapshot
  warden rc list | start PATH | stop PATH --yes | install | uninstall
                               Remote Control servers, one per listed folder
  warden install | uninstall   launchd agent and ~/.local/bin/warden link
  warden config                show the effective configuration

Python 3.9 standard library only, so /usr/bin/python3 can run it from launchd
even when memory is short. See README.md beside this file.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import glob
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

HOME = os.path.expanduser("~")
LOG_DIR = os.path.join(HOME, "Library", "Logs", "warden")
STATE_PATH = os.path.join(LOG_DIR, "state.json")
SAMPLES_PATH = os.path.join(LOG_DIR, "samples.jsonl")
REAPS_PATH = os.path.join(LOG_DIR, "reaps.log")
SNAPSHOTS_PATH = os.path.join(LOG_DIR, "snapshots.log")
# Plan usage (rate_limits) that a status line command saves; see `warden usage`.
USAGE_PATH = os.path.join(LOG_DIR, "usage.json")
USAGE_WINDOWS = (("five_hour", "Current session"), ("seven_day", "This week"))
CONFIG_PATH = os.path.join(HOME, ".config", "warden", "config.json")
# Claude Code passes plan usage only to a status line command, so `warden
# install` puts `warden statusline` in front of yours; it saves the usage and
# then runs your original command, whose output shows as before.
CLAUDE_SETTINGS = os.path.join(HOME, ".claude", "settings.json")
STATUSLINE_SAVED = os.path.join(HOME, ".config", "warden", "statusline.json")
DESKTOP_SESSIONS = os.path.join(HOME, "Library", "Application Support", "Claude", "claude-code-sessions")
LABEL = "io.github.htxryan.warden"
PLIST_PATH = os.path.join(HOME, "Library", "LaunchAgents", LABEL + ".plist")
LINK_PATH = os.path.join(HOME, ".local", "bin", "warden")
# Remote Control servers: rc/claude-rc-start.sh, run by the RC_AGENT launchd
# agent (set up by `warden install`), keeps one per folder listed in this file.
RC_FOLDERS_FILE = os.path.join(HOME, ".config", "claude-rc", "folders")
RC_AGENT = LABEL + ".rc"
RC_PLIST_PATH = os.path.join(HOME, "Library", "LaunchAgents", RC_AGENT + ".plist")
RC_SCRIPT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "rc", "claude-rc-start.sh")
TOOL_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

DEFAULT_CONFIG = {
    # Tiers that tick reaps on every run (after one grace tick).
    "auto_tiers": ["dead", "gone", "archived"],
    # Tiers that tick also reaps when memory is under pressure.
    "pressure_tiers": ["idle"],
    # A session with no activity for this many hours is idle.
    "idle_hours": 4,
    # Pressure: kernel level >= this (2 = warn, 4 = critical) or free % below this.
    "pressure_level": 2,
    "pressure_free_pct": 20,
    # A candidate must be seen this many seconds before tick reaps it.
    "grace_seconds": 50,
    # Notify when one session holds more than this (GB), or free memory is below this %.
    "runaway_session_gb": 6,
    "notify_free_pct": 12,
    "notify_gap_seconds": 900,
    # Command lines that warden never stops (regular expressions).
    "protect": [
        r"colima", r"limactl", r"docker", r"ollama", r"(^|/)tart ",
        r"ssh-agent", r"tailscale", r"mutagen", r"warden\.py",
    ],
    # Process names that count as developer tools for the "unowned" tier.
    "devtool_names": (
        r"^(node|bun|deno|python[0-9.]*|Python|uv|uvicorn|gunicorn|celery|vite|vitest|"
        r"esbuild|tsc|tsserver|jest|pytest|npm|npx|pnpm|yarn|task|make|java|ruby|cargo|"
        r"chrome-headless-shell|Google Chrome for Testing|Chromium|playwright.*|"
        r"postgres|redis-server|watchman)$"
    ),
    # Write a process snapshot when free % is below this or the kernel level >= 2,
    # at most once per snapshot_gap_seconds.
    "snapshot_free_pct": 15,
    "snapshot_gap_seconds": 300,
    # Other memory users to track in each sample (name -> pattern on the command line).
    "watch_groups": {
        "fseventsd": r"(^|/)fseventsd( |$)",
        # Colima and tart VMs both run as Virtualization.framework processes.
        "vms": r"com\.apple\.Virtualization\.VirtualMachine",
    },
    # When the 1-minute load is above renice_load_factor x cores, set every
    # process of every Claude session (claude itself, its tools, tests, dev
    # servers, leftovers) to this nice value, so the apps you use stay
    # responsive. Without root a nice value cannot go back down; it only
    # matters while the CPU is contended. New children inherit it.
    "renice": True,
    "renice_load_factor": 1.0,
    "renice_nice": 10,
    "max_log_lines": 20000,
    # Permission mode for sessions that Remote Control servers start (passed to
    # `claude remote-control --permission-mode`); empty = Claude Code's default.
    # Takes effect at `warden install`.
    "rc_permission_mode": "",
    # launchd label of the agent that runs Remote Control servers, if not ours.
    "rc_agent": "",
}

RUNTIMES = {
    "node": re.compile(r"^node$"),
    "bun": re.compile(r"^bun$"),
    "python": re.compile(r"^(python[0-9.]*|Python)$"),
    "uv": re.compile(r"^uv$"),
}

TIER_HELP = {
    "dead": "its Claude session process has exited",
    "gone": "detached, and its working directory was deleted",
    "archived": "its Desktop session is archived",
    "idle": "its session has been idle longer than idle_hours",
    "unowned": "detached developer tool that no Claude session started",
}
SHELLS = {"sh", "bash", "zsh", "dash", "fish"}
NOT_SESSION_ARGS = {"--chrome-native-host"}
RC_SUBCOMMANDS = {"remote-control", "rc"}
# The native installer runs Claude Code as ~/.local/share/claude/versions/<version>.
CLAUDE_VERSIONED_EXE = re.compile(r"/claude/versions/[^/]+$")

# --------------------------------------------------------------------------
# Reading processes (macOS libproc and sysctl through ctypes)
# --------------------------------------------------------------------------

_libc = None


def libc():
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    return _libc


def _rusage(pid: int) -> Optional[Tuple[int, int]]:
    """(phys_footprint bytes, start time in mach units) from proc_pid_rusage v2."""
    buf = ctypes.create_string_buffer(512)
    if libc().proc_pid_rusage(pid, 2, buf) != 0:
        return None
    vals = struct.unpack_from("<16x9Q", buf.raw)
    return vals[7], vals[8]


def _cwd(pid: int) -> Optional[str]:
    buf = ctypes.create_string_buffer(2352)  # struct proc_vnodepathinfo
    if libc().proc_pidinfo(pid, 9, ctypes.c_uint64(0), buf, 2352) <= 0:
        return None
    path = buf.raw[152:152 + 1024].split(b"\0", 1)[0]
    return path.decode("utf-8", "replace") or None


KEEP_ENV = ("CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_HOST_SESSION_ID", "WARDEN_KEEP")


def _procargs(pid: int) -> Optional[Tuple[str, List[str], Dict[str, str]]]:
    """(exe, argv, selected env) from sysctl KERN_PROCARGS2."""
    mib = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t(0)
    if libc().sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 8:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if libc().sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None
    raw = buf.raw[:size.value]
    argc = struct.unpack_from("<i", raw)[0]
    exe, _, rest = raw[4:].partition(b"\0")
    parts = rest.lstrip(b"\0").split(b"\0")
    argv = [a.decode("utf-8", "replace") for a in parts[:argc]]
    env: Dict[str, str] = {}
    for item in parts[argc:]:
        if not item:
            continue
        key, sep, val = item.partition(b"=")
        k = key.decode("utf-8", "replace")
        if sep and k in KEEP_ENV:
            env[k] = val.decode("utf-8", "replace")
    return exe.decode("utf-8", "replace"), argv, env


def _etime_seconds(text: str) -> int:
    days = 0
    if "-" in text:
        d, text = text.split("-", 1)
        days = int(d)
    nums = [int(x) for x in text.split(":")]
    while len(nums) < 3:
        nums.insert(0, 0)
    h, m, s = nums
    return days * 86400 + h * 3600 + m * 60 + s


@dataclass
class Proc:
    pid: int
    ppid: int
    uid: int
    cpu: float
    age: int  # seconds
    command: str
    mem: int  # bytes: phys footprint for own processes, else RSS
    start: Optional[int] = None
    exe: str = ""
    argv: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    nice: int = 0

    @property
    def name(self) -> str:
        if self.exe:
            return os.path.basename(self.exe)
        first = self.command.split(" ", 1)[0]
        return os.path.basename(first)

    @property
    def is_claude(self) -> bool:
        if self.name == "claude":
            return True
        return bool(CLAUDE_VERSIONED_EXE.search(self.exe or self.command.split(" ", 1)[0]))

    @property
    def is_rc_server(self) -> bool:
        """A `claude remote-control` server (Remote Control for one folder)."""
        return self.is_claude and len(self.argv) > 1 and self.argv[1] in RC_SUBCOMMANDS

    @property
    def is_session(self) -> bool:
        """A Claude Code session, not a helper such as the Chrome native host or a Remote Control server."""
        return self.is_claude and not self.is_rc_server and not any(a in NOT_SESSION_ARGS for a in self.argv)

    @property
    def claude_pid(self) -> Optional[int]:
        v = self.env.get("CLAUDE_PID", "")
        return int(v) if v.isdigit() else None

    @property
    def key(self) -> str:
        return "%d:%s" % (self.pid, self.start if self.start is not None else "?")

    @property
    def is_bash_tool_shell(self) -> bool:
        return self.name in SHELLS and "shell-snapshots" in self.command


def read_processes() -> List[Proc]:
    out = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,ppid=,uid=,rss=,%cpu=,etime=,command="],
        capture_output=True, text=True, check=True,
    ).stdout
    me = os.getuid()
    procs = []
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        pid, ppid, uid, rss, cpu, etime, command = parts
        p = Proc(int(pid), int(ppid), int(uid), float(cpu), _etime_seconds(etime), command, int(rss) * 1024)
        if p.uid == me and p.pid > 1:
            ru = _rusage(p.pid)
            if ru:
                p.mem, p.start = ru
            pa = _procargs(p.pid)
            if pa:
                p.exe, p.argv, p.env = pa
            p.cwd = _cwd(p.pid)
            try:
                p.nice = os.getpriority(os.PRIO_PROCESS, p.pid)
            except OSError:
                pass
        procs.append(p)
    return procs


def launchd_pids() -> Set[int]:
    try:
        out = subprocess.run(["/bin/launchctl", "list"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return set()
    pids = set()
    for line in out.splitlines()[1:]:
        first = line.split("\t", 1)[0].strip()
        if first.isdigit():
            pids.add(int(first))
    return pids


@dataclass
class System:
    mem_total: int
    free_pct: int
    level: int
    swap_used: int
    load: Tuple[float, float, float]
    ncpu: int
    compressed: int = 0
    used: int = 0    # what Activity Monitor calls Memory Used: app memory + wired + compressed
    cached: int = 0  # file cache and purgeable memory, which macOS frees when it needs room


def read_system() -> System:
    def sysctl(name: str) -> str:
        return subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True).stdout.strip()

    free = 0
    try:
        mp = subprocess.run(["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"percentage:\s*(\d+)%", mp)
        free = int(m.group(1)) if m else 0
    except Exception:
        pass
    swap = 0
    m = re.search(r"used = ([0-9.]+)M", sysctl("vm.swapusage"))
    if m:
        swap = int(float(m.group(1)) * 1024 * 1024)
    level = sysctl("kern.memorystatus_vm_pressure_level")
    compressed = used = cached = 0
    try:
        vm = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, text=True, timeout=10).stdout
        page = re.search(r"page size of (\d+) bytes", vm)
        pages = {k.strip().strip('"'): int(v) for k, v in re.findall(r"^([^:\n]+):\s+(\d+)\.", vm, re.M)}
        if page:
            size = int(page.group(1))
            compressed = pages.get("Pages occupied by compressor", 0) * size
            purgeable = pages.get("Pages purgeable", 0)
            app = max(pages.get("Anonymous pages", 0) - purgeable, 0) * size
            used = app + pages.get("Pages wired down", 0) * size + compressed
            cached = (pages.get("File-backed pages", 0) + purgeable) * size
    except Exception:
        pass
    return System(
        compressed=compressed,
        used=used,
        cached=cached,
        mem_total=int(sysctl("hw.memsize") or 0),
        free_pct=free,
        level=int(level) if level.isdigit() else 0,
        swap_used=swap,
        load=os.getloadavg(),
        ncpu=os.cpu_count() or 1,
    )


# --------------------------------------------------------------------------
# Desktop session metadata
# --------------------------------------------------------------------------


def desktop_meta(host_id: str) -> Dict:
    if not host_id:
        return {}
    for path in glob.glob(os.path.join(DESKTOP_SESSIONS, "*", "*", host_id + ".json")):
        try:
            with open(path) as f:
                d = json.load(f)
            return {
                "title": d.get("title") or "",
                "last_activity": (d.get("lastActivityAt") or 0) / 1000.0,
                "archived": bool(d.get("isArchived")),
            }
        except Exception:
            return {}
    return {}


# --------------------------------------------------------------------------
# Model: sessions, ownership and leftover tiers (pure, so tests can drive it)
# --------------------------------------------------------------------------


@dataclass
class Session:
    proc: Proc
    host_id: str = ""
    cli_id: str = ""
    title: str = ""
    last_activity: float = 0.0
    archived: bool = False
    members: List[Proc] = field(default_factory=list)  # every process it owns, itself included

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def mem(self) -> int:
        return sum(p.mem for p in self.members)

    @property
    def cpu(self) -> float:
        return sum(p.cpu for p in self.members)

    def idle_seconds(self, now: float) -> Optional[float]:
        return (now - self.last_activity) if self.last_activity else None

    @property
    def label(self) -> str:
        if self.title:
            return self.title
        return os.path.basename(self.proc.cwd or "") or "pid %d" % self.pid


@dataclass
class Leftover:
    root: Proc
    tier: str
    procs: List[Proc]
    owner_pid: Optional[int]
    owner: Optional[Session]

    @property
    def mem(self) -> int:
        return sum(p.mem for p in self.procs)

    @property
    def cpu(self) -> float:
        return sum(p.cpu for p in self.procs)


@dataclass
class Model:
    procs: List[Proc]
    by_pid: Dict[int, Proc]
    children: Dict[int, List[Proc]]
    sessions: Dict[int, Session]
    owner: Dict[int, Optional[int]]  # pid -> owning claude pid (alive or dead)
    in_tree: Dict[int, bool]  # pid -> has a claude ancestor
    leftovers: List[Leftover]
    protected: Set[int]


def build_model(
    procs: List[Proc],
    now: float,
    cfg: Dict,
    launchd: Set[int],
    meta_lookup=desktop_meta,
    me: Optional[int] = None,
    path_exists=os.path.isdir,
) -> Model:
    me = os.getuid() if me is None else me
    by_pid = {p.pid: p for p in procs}
    children: Dict[int, List[Proc]] = {}
    for p in procs:
        children.setdefault(p.ppid, []).append(p)

    def claude_ancestor(p: Proc) -> Optional[Proc]:
        seen = set()
        cur = by_pid.get(p.ppid)
        while cur and cur.pid > 1 and cur.pid not in seen:
            if cur.is_claude:
                return cur
            seen.add(cur.pid)
            cur = by_pid.get(cur.ppid)
        return None

    # Sessions
    sessions: Dict[int, Session] = {}
    for p in procs:
        if p.is_session and p.uid == me:
            s = Session(proc=p, host_id=p.env.get("CLAUDE_CODE_HOST_SESSION_ID", ""))
            for a in p.argv:
                if a.startswith("--resume="):
                    s.cli_id = a.split("=", 1)[1]
            sessions[p.pid] = s

    # Ownership
    owner: Dict[int, Optional[int]] = {}
    in_tree: Dict[int, bool] = {}
    for p in procs:
        if p.uid != me:
            continue
        anc = claude_ancestor(p)
        in_tree[p.pid] = anc is not None
        if p.is_claude:
            owner[p.pid] = p.pid
        elif anc is not None:
            owner[p.pid] = anc.pid
        elif p.claude_pid:
            owner[p.pid] = p.claude_pid
        else:
            owner[p.pid] = None
        o = owner[p.pid]
        if o in sessions and not p.is_claude:
            s = sessions[o]
            if not s.cli_id and p.env.get("CLAUDE_CODE_SESSION_ID"):
                s.cli_id = p.env["CLAUDE_CODE_SESSION_ID"]
            if not s.host_id and p.env.get("CLAUDE_CODE_HOST_SESSION_ID"):
                s.host_id = p.env["CLAUDE_CODE_HOST_SESSION_ID"]
    for s in sessions.values():
        meta = meta_lookup(s.host_id) if s.host_id else {}
        s.title = meta.get("title", "")
        s.last_activity = meta.get("last_activity", 0.0)
        s.archived = meta.get("archived", False)
    for p in procs:
        o = owner.get(p.pid)
        if o in sessions:
            sessions[o].members.append(p)

    def owner_alive(p: Proc) -> Optional[Session]:
        o = owner.get(p.pid)
        s = sessions.get(o) if o else None
        if s is None:
            return None
        # A reused pid is not the owner: the owner must have started first.
        if p.start is not None and s.proc.start is not None and s.proc.start > p.start:
            return None
        return s

    # Protection: launchd jobs, WARDEN_KEEP, protect patterns, and their descendants.
    protect_re = re.compile("|".join(cfg.get("protect") or ["$^"]))
    protected: Set[int] = set()

    def mark_protected(p: Proc):
        # A claude subtree is never protected through an ancestor: the Desktop
        # app is a launchd job, and its sessions must stay manageable.
        stack = [p]
        while stack:
            q = stack.pop()
            if q.pid in protected or (q.is_claude and q is not p):
                continue
            protected.add(q.pid)
            stack.extend(children.get(q.pid, []))

    for p in procs:
        if p.pid <= 1 or p.uid != me:
            continue  # tier_of skips these; their subtrees are not protected
        if p.pid in launchd or p.env.get("WARDEN_KEEP") or protect_re.search(p.command):
            mark_protected(p)

    devtool_re = re.compile(cfg["devtool_names"])
    idle_limit = float(cfg["idle_hours"]) * 3600

    def is_mcp_like(p: Proc) -> bool:
        """In a live session's tree but not under a Bash tool shell: MCP or LSP servers."""
        cur = p
        while cur and cur.pid > 1:
            parent = by_pid.get(cur.ppid)
            if parent is None:
                return False
            if parent.is_claude:
                return not cur.is_bash_tool_shell
            cur = parent
        return False

    def owner_running(p: Proc) -> bool:
        """The owning claude process still runs, even if it is not a session
        (a Remote Control server or the Chrome native host)."""
        o = owner.get(p.pid)
        q = by_pid.get(o) if o else None
        if q is None or not q.is_claude:
            return False
        return p.start is None or q.start is None or q.start <= p.start

    def tier_of(p: Proc) -> Optional[str]:
        if p.pid in protected or p.is_claude or p.uid != me:
            return None
        detached = not in_tree.get(p.pid, False)
        alive = owner_alive(p)
        if owner.get(p.pid) and alive is None and not owner_running(p):
            return "dead"
        if detached and p.cwd and not path_exists(p.cwd):
            return "gone"
        if alive is not None:
            if is_mcp_like(p):
                return None
            if alive.archived:
                return "archived"
            idle = alive.idle_seconds(now)
            if idle is not None and idle > idle_limit and (detached or p.age > idle_limit):
                return "idle"
            return None
        if owner.get(p.pid):
            return None  # owned by a running claude that is not a session
        if detached and p.ppid == 1 and (devtool_re.search(p.name) or devtool_re.search(os.path.basename(p.argv[0]) if p.argv else "")):
            return "unowned"
        return None

    tiers = {p.pid: tier_of(p) for p in procs}

    # Group: a root is a candidate whose parent is not a candidate. The group
    # holds the root's whole subtree, minus protected and claude subtrees.
    leftovers: List[Leftover] = []
    for p in procs:
        t = tiers.get(p.pid)
        if not t or tiers.get(p.ppid):
            continue
        group = []
        stack = [p]
        while stack:
            q = stack.pop()
            if q.pid in protected or q.is_claude:
                continue
            group.append(q)
            stack.extend(children.get(q.pid, []))
        o = owner.get(p.pid)
        leftovers.append(Leftover(root=p, tier=t, procs=group, owner_pid=o, owner=owner_alive(p)))
    leftovers.sort(key=lambda l: -l.mem)
    return Model(procs, by_pid, children, sessions, owner, in_tree, leftovers, protected)


def snapshot(cfg: Dict) -> Tuple[Model, System]:
    return build_model(read_processes(), time.time(), cfg, launchd_pids()), read_system()


def rc_totals(model: Model) -> Tuple[int, int]:
    """(server count, bytes) for Remote Control servers and the non-session processes they own."""
    rc = {p.pid for p in model.procs if p.is_rc_server and p.pid in model.owner}  # owner holds own processes only
    mem = sum(p.mem for p in model.procs if model.owner.get(p.pid) in rc)
    return len(rc), mem


def usage_record(payload: Dict, now: float, path: str = USAGE_PATH) -> bool:
    """Save rate_limits from a status line payload. False when it has none."""
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    if not isinstance(limits, dict) or not limits:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump({"ts": int(now), "rate_limits": limits}, f)
    os.replace(tmp, path)
    return True


def usage_read(now: float, path: str = USAGE_PATH) -> Optional[Dict]:
    """The last saved usage: each window's used %, reset time, and whether it reset since."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    limits = data.get("rate_limits") or {}
    windows = []
    for key, label in USAGE_WINDOWS:
        w = limits.get(key)
        if not isinstance(w, dict) or w.get("used_percentage") is None:
            continue
        resets = w.get("resets_at")
        expired = bool(resets) and resets <= now
        windows.append({"id": key, "label": label, "used": 0.0 if expired else float(w["used_percentage"]),
                        "resets_at": resets, "expired": expired})
    if not windows:
        return None
    return {"ts": data.get("ts", 0), "age_s": int(now - data.get("ts", now)), "windows": windows}


def rc_tag(path: str) -> str:
    """The tmux socket tag claude-rc-start.sh uses for a folder: its name, dots and spaces as dashes."""
    return os.path.basename(path.rstrip("/")).replace(".", "-").replace(" ", "-")


def rc_expand(path: str) -> str:
    path = path.strip()
    return HOME + path[1:] if path.startswith("~") else path


def rc_read_folders(path: str = RC_FOLDERS_FILE) -> List[str]:
    """Absolute folder paths from the folders file, in order."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(os.path.normpath(rc_expand(line)))
    return out


def rc_edit_folders(add: Optional[str] = None, remove: Optional[str] = None, path: str = RC_FOLDERS_FILE) -> bool:
    """Add or remove one folder, keeping comments and the other lines. True if the file changed."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    def same(line: str, target: str) -> bool:
        entry = line.split("#", 1)[0].strip()
        return bool(entry) and os.path.normpath(rc_expand(entry)) == os.path.normpath(target)
    changed = False
    if remove:
        kept = [l for l in lines if not same(l, remove)]
        changed = len(kept) != len(lines)
        lines = kept
    if add and not any(same(l, add) for l in lines):
        lines.append(add.replace(HOME, "~", 1) if add.startswith(HOME + "/") else add)
        changed = True
    if changed:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(path + ".tmp", path)
    return changed


def rc_list(model: Model, folders: List[str]) -> List[Dict]:
    """Configured folders and running servers, one entry per folder."""
    running: Dict[str, Proc] = {}
    for p in model.procs:
        if p.is_rc_server and p.pid in model.owner and p.cwd:
            running[os.path.normpath(p.cwd)] = p
    out = []
    for path in list(dict.fromkeys(folders + sorted(running))):
        p = running.get(path)
        entry = {"path": path, "tag": rc_tag(path), "configured": path in folders, "pid": None,
                 "mem_mb": 0, "age_s": 0, "sessions": 0, "name": None}
        if p:
            name = next((p.argv[i + 1] for i, a in enumerate(p.argv[:-1]) if a == "--name"), None)
            entry.update(pid=p.pid, age_s=p.age, name=name,
                         mem_mb=sum(q.mem for q in model.procs if model.owner.get(q.pid) == p.pid) // 2 ** 20,
                         sessions=sum(1 for s in model.sessions.values() if s.proc.ppid == p.pid))
        out.append(entry)
    return out


def runtime_totals(procs: Iterable[Proc]) -> Dict[str, List[int]]:
    """{runtime: [count, MB]} for node, bun, python and uv."""
    out = {k: [0, 0] for k in RUNTIMES}
    for p in procs:
        for k, rx in RUNTIMES.items():
            if rx.search(p.name):
                out[k][0] += 1
                out[k][1] += p.mem // 2 ** 20
                break
    return out


def watch_totals(procs: Iterable[Proc], groups: Dict[str, str]) -> Dict[str, int]:
    """{group: MB} for the configured watch_groups."""
    compiled = {k: re.compile(v) for k, v in groups.items()}
    out = {k: 0 for k in groups}
    for p in procs:
        for k, rx in compiled.items():
            if rx.search(p.command):
                out[k] += p.mem // 2 ** 20
    return out


def spawn_rate(pid_now: int, now: float, last_pid: int, last_t: float) -> Optional[int]:
    """Process starts per minute from the PID counter; None after PID wrap-around or on the first run."""
    if last_t <= 0 or last_pid <= 0 or pid_now <= last_pid or now <= last_t:
        return None
    return int((pid_now - last_pid) * 60 / (now - last_t))


def renice_targets(model: Model, cfg: Dict, load1: float, ncpu: int) -> List[Proc]:
    """Session and leftover processes to lower, when the load is above the limit."""
    if not cfg.get("renice") or load1 <= cfg["renice_load_factor"] * ncpu:
        return []
    want = int(cfg["renice_nice"])
    pids: Set[int] = set()
    for s in model.sessions.values():
        pids.update(p.pid for p in s.members)
    for l in model.leftovers:
        pids.update(p.pid for p in l.procs)
    return [model.by_pid[pid] for pid in sorted(pids)
            if pid not in model.protected and model.by_pid[pid].nice < want]


def renice(procs: Iterable[Proc], nice: int) -> int:
    done = 0
    for p in procs:
        if not _same_process(p):
            continue
        try:
            os.setpriority(os.PRIO_PROCESS, p.pid, nice)
            p.nice = nice
            done += 1
        except OSError:
            pass
    return done


def render_snapshot(model: Model, system: System, now: float) -> str:
    owner_label = {}
    for s in model.sessions.values():
        for p in s.members:
            owner_label[p.pid] = s.label
    for l in model.leftovers:
        for p in l.procs:
            owner_label[p.pid] = "LEFTOVER %s" % l.tier
    out = ["=== %s free=%d%% level=%d swap=%s compressed=%s load=%.1f" % (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), system.free_pct, system.level,
        gb(system.swap_used), gb(system.compressed), system.load[0])]
    out.append("--- top 30 by memory (MB, pid, ppid, cpu%, owner, command)")
    for p in sorted(model.procs, key=lambda q: -q.mem)[:30]:
        out.append("%6d %6d %6d %5.0f  %-28s %s" % (
            p.mem // 2 ** 20, p.pid, p.ppid, p.cpu, short(owner_label.get(p.pid, "-"), 28), short(p.command, 160)))
    out.append("--- node/bun/python/uv by working directory (count, MB, cwd)")
    by_cwd: Dict[str, List[int]] = {}
    for p in model.procs:
        if any(rx.search(p.name) for rx in RUNTIMES.values()):
            e = by_cwd.setdefault(p.cwd or "?", [0, 0])
            e[0] += 1
            e[1] += p.mem // 2 ** 20
    for cwd, (n, mb) in sorted(by_cwd.items(), key=lambda kv: -kv[1][1])[:25]:
        out.append("%4d %7d %s" % (n, mb, cwd.replace(HOME, "~")))
    return "\n".join(out)


# --------------------------------------------------------------------------
# Stopping processes
# --------------------------------------------------------------------------


def _is_zombie(pid: int) -> bool:
    """For an own process that proc_pid_rusage still finds. libproc gives no
    proc_bsdinfo for a zombie, so a failed call means zombie (or just exited)."""
    buf = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
    if libc().proc_pidinfo(pid, 3, ctypes.c_uint64(0), buf, 136) <= 0:
        return True
    return struct.unpack_from("<I", buf.raw, 4)[0] == 5  # SZOMB


def _same_process(p: Proc) -> bool:
    """True while the process still runs: same pid and start time, and not a zombie."""
    ru = _rusage(p.pid)
    if ru is None or (p.start is not None and ru[1] != p.start):
        return False
    return not _is_zombie(p.pid)


def terminate(procs: Iterable[Proc], grace: float = 5.0) -> Tuple[List[Proc], List[Proc]]:
    """SIGTERM, wait, then SIGKILL survivors. Checks start time so a reused pid is never hit."""
    me = os.getpid()
    mine = set()
    cur = me
    while cur > 1:  # never stop warden or its own ancestors
        mine.add(cur)
        try:
            cur = int(subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(cur)], capture_output=True, text=True).stdout.strip() or 0)
        except ValueError:
            break
    targets = [p for p in procs if p.pid not in mine and _same_process(p)]
    for p in targets:
        try:
            os.kill(p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + grace
    while time.time() < deadline and any(_same_process(p) for p in targets):
        time.sleep(0.25)
    killed = []
    for p in targets:
        if _same_process(p):
            try:
                os.kill(p.pid, signal.SIGKILL)
                killed.append(p)
            except (ProcessLookupError, PermissionError):
                pass
    return targets, killed


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(text: str, code: str) -> str:
    return "\033[%sm%s\033[0m" % (code, text) if USE_COLOR else text


def gb(n: int) -> str:
    return "%.1f GB" % (n / 2 ** 30) if n >= 2 ** 30 * 0.95 else "%d MB" % (n / 2 ** 20)


def dur(sec: Optional[float]) -> str:
    if sec is None:
        return "?"
    sec = int(sec)
    if sec < 3600:
        return "%dm" % (sec // 60)
    if sec < 86400:
        return "%dh%02dm" % (sec // 3600, sec % 3600 // 60)
    return "%dd%02dh" % (sec // 86400, sec % 86400 // 3600)


def short(text: str, width: int) -> str:
    text = text.replace(HOME, "~")
    return text if len(text) <= width else text[: width - 1] + "…"


def describe(p: Proc) -> str:
    args = p.argv[1:] if p.argv else p.command.split()[1:]
    words = [os.path.basename(p.argv[0]) if p.argv else p.name]
    for a in args:
        if len(" ".join(words)) > 60:
            break
        words.append(os.path.basename(a) if a.startswith("/") else a)
    return " ".join(words)


LEVEL_NAME = {1: "normal", 2: "WARN", 4: "CRITICAL"}


def other_consumers(model: Model, n: int) -> List[Tuple[str, List[Proc]]]:
    """Top non-Claude consumers, grouped by app bundle or process name."""
    groups: Dict[str, List[Proc]] = {}
    for p in model.procs:
        if model.owner.get(p.pid):
            continue  # owned by a session or by an exited one (a leftover)
        m = re.search(r"/([^/]+)\.app/", p.exe or p.command)
        key = m.group(1) if m else p.name
        groups.setdefault(key, []).append(p)
    return sorted(groups.items(), key=lambda kv: -sum(p.mem for p in kv[1]))[:n]


def render_top(model: Model, system: System, now: float, cfg: Dict) -> str:
    out = []
    lvl = LEVEL_NAME.get(system.level, str(system.level))
    lvl_s = c(lvl, "31;1" if system.level >= 4 else "33;1" if system.level >= 2 else "32")
    out.append("%s  %s  RAM %s used of %s  cached %s  pressure %s  swap %s  compressed %s" % (
        c("warden", "1"), time.strftime("%H:%M:%S"), gb(system.used), gb(system.mem_total), gb(system.cached),
        lvl_s, gb(system.swap_used), gb(system.compressed)))

    sess = sorted(model.sessions.values(), key=lambda s: -s.mem)
    tot_mem = sum(s.mem for s in sess)
    tot_cpu = sum(s.cpu for s in sess)
    out.append("")
    out.append(c("CLAUDE SESSIONS  %d sessions, %s, %d%% CPU" % (len(sess), gb(tot_mem), tot_cpu), "1"))
    out.append("  %-6s %-38s %-26s %7s %5s %5s %8s %6s %4s" % ("PID", "TITLE", "CWD", "IDLE", "PROCS", "DETCH", "MEM", "CPU%", "NICE"))
    for s in sess:
        idle = s.idle_seconds(now)
        detached = sum(1 for p in s.members if not model.in_tree.get(p.pid) and not p.is_claude)
        flag = ""
        if s.archived:
            flag = c(" [archived]", "35")
        elif idle is not None and idle > cfg["idle_hours"] * 3600:
            flag = c(" [idle]", "33")
        mem_s = gb(s.mem)
        if s.mem > cfg["runaway_session_gb"] * 2 ** 30:
            mem_s = c(mem_s, "31;1")
        niced = sum(1 for p in s.members if p.nice > 0)
        nice_s = "%d" % s.proc.nice if niced == len(s.members) else "%d/%d" % (niced, len(s.members)) if niced else "0"
        out.append("  %-6d %-38s %-26s %7s %5d %5s %8s %6.0f %4s%s" % (
            s.pid, short(s.label, 38), short(os.path.basename(s.proc.cwd or "?"), 26), dur(idle),
            len(s.members), detached or "", mem_s, s.cpu, nice_s, flag))
    rc_n, rc_mem = rc_totals(model)
    if rc_n:
        out.append("  %s" % c("+ %d Remote Control servers (claude remote-control), %s" % (rc_n, gb(rc_mem)), "2"))

    out.append("")
    lo = model.leftovers
    lo_mem = sum(l.mem for l in lo)
    out.append(c("LEFTOVERS  %d groups, %d processes, %s, %d%% CPU" % (
        len(lo), sum(len(l.procs) for l in lo), gb(lo_mem), sum(l.cpu for l in lo)), "1"))
    if not lo:
        out.append("  none")
    else:
        out.append("  %-8s %-6s %5s %8s %6s %7s  %-28s %s" % ("TIER", "PID", "PROCS", "MEM", "CPU%", "AGE", "OWNER", "COMMAND / CWD"))
        for l in lo[:25]:
            owner = l.owner.label if l.owner else ("pid %s (exited)" % l.owner_pid if l.owner_pid else "-")
            tier_s = c("%-8s" % l.tier, "31" if l.tier in ("dead", "gone", "archived") else "33")
            out.append("  %s %-6d %5d %8s %6.0f %7s  %-28s %s" % (
                tier_s, l.root.pid, len(l.procs), gb(l.mem), l.cpu, dur(l.root.age), short(owner, 28), short(describe(l.root), 60)))
            out.append("  %s%s" % (" " * 76, c(short(l.root.cwd or "?", 70), "2")))
        if len(lo) > 25:
            out.append("  … %d more" % (len(lo) - 25))

    top = other_consumers(model, 8)
    out.append("")
    out.append(c("OTHER TOP CONSUMERS", "1"))
    for name, ps in top:
        out.append("  %-40s %4d procs %8s %6.0f%% CPU" % (short(name, 40), len(ps), gb(sum(p.mem for p in ps)), sum(p.cpu for p in ps)))

    if lo:
        tiers = sorted({l.tier for l in lo})
        out.append("")
        out.append("Stop leftovers:  warden reap --tier %s --yes" % ",".join(tiers))
    return "\n".join(out)


def leftovers_json(model: Model) -> List[Dict]:
    res = []
    for l in model.leftovers:
        res.append({
            "tier": l.tier, "reason": TIER_HELP[l.tier], "root_pid": l.root.pid,
            "pids": [p.pid for p in l.procs], "mem_mb": l.mem // 2 ** 20, "cpu": round(l.cpu, 1),
            "age_s": l.root.age, "owner_pid": l.owner_pid, "owner_title": l.owner.label if l.owner else None,
            "cwd": l.root.cwd, "command": l.root.command[:300],
        })
    return res


def proc_kind(model: Model, p: Proc, session_pid: int) -> str:
    """claude, server (MCP/LSP), task (Bash tool) or detached, for one session member."""
    if p.is_claude:
        return "claude"
    if not model.in_tree.get(p.pid):
        return "detached"
    cur = p
    while cur:
        parent = model.by_pid.get(cur.ppid)
        if parent is None:
            break
        if parent.is_claude:
            return "task" if cur.is_bash_tool_shell else "server"
        cur = parent
    return "task"


def proc_json(p: Proc, **extra) -> Dict:
    d = {"pid": p.pid, "ppid": p.ppid, "name": p.name, "desc": describe(p), "mem_mb": p.mem // 2 ** 20,
         "cpu": round(p.cpu, 1), "age_s": p.age, "nice": p.nice, "cwd": p.cwd}
    d.update(extra)
    return d


def status_json(model: Model, system: System, now: float, cfg: Dict) -> Dict:
    """Everything the dashboard shows, for the menu bar app."""
    idle_limit = cfg["idle_hours"] * 3600
    sessions = []
    for s in sorted(model.sessions.values(), key=lambda s: -s.mem):
        idle = s.idle_seconds(now)
        sessions.append({
            "pid": s.pid, "title": s.label, "host_id": s.host_id, "cli_id": s.cli_id, "cwd": s.proc.cwd,
            "idle_s": idle, "archived": s.archived, "idle": bool(idle is not None and idle > idle_limit),
            "runaway": s.mem > cfg["runaway_session_gb"] * 2 ** 30,
            "mem_mb": s.mem // 2 ** 20, "cpu": round(s.cpu, 1),
            "procs": [proc_json(p, kind=proc_kind(model, p, s.pid))
                      for p in sorted(s.members, key=lambda q: -q.mem)],
        })
    rc_n, rc_mem = rc_totals(model)
    return {
        "ts": int(now),
        "system": {"mem_total_mb": system.mem_total // 2 ** 20, "free_pct": system.free_pct, "level": system.level,
                   "used_mb": system.used // 2 ** 20, "cached_mb": system.cached // 2 ** 20,
                   "swap_mb": system.swap_used // 2 ** 20, "compressed_mb": system.compressed // 2 ** 20,
                   "load": [round(x, 2) for x in system.load], "ncpu": system.ncpu,
                   # Sum of every process's %cpu (100 = one core), the same measure as the sessions'.
                   "cpu_sum": round(sum(p.cpu for p in model.procs), 1)},
        "sessions": sessions,
        "rc_servers": {"count": rc_n, "mem_mb": rc_mem // 2 ** 20},
        "rc_list": rc_list(model, rc_read_folders()),
        "usage": usage_read(now),
        "leftovers": [dict(l, procs=[proc_json(model.by_pid[pid]) for pid in l["pids"]])
                      for l in leftovers_json(model)],
        "others": [{"name": name, "procs": len(ps), "mem_mb": sum(p.mem for p in ps) // 2 ** 20,
                    "cpu": round(sum(p.cpu for p in ps), 1)} for name, ps in other_consumers(model, 10)],
        "config": {"idle_hours": cfg["idle_hours"], "runaway_session_gb": cfg["runaway_session_gb"]},
    }


# --------------------------------------------------------------------------
# Config, state and logs
# --------------------------------------------------------------------------


def load_config() -> Dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH) as f:
            user = json.load(f)
        cfg.update(user)
        if "protect_extra" in user:
            cfg["protect"] = list(cfg["protect"]) + list(user["protect_extra"])
    except FileNotFoundError:
        pass
    except Exception as e:
        print("warden: cannot read %s: %s" % (CONFIG_PATH, e), file=sys.stderr)
    return cfg


def load_state() -> Dict:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state: Dict):
    os.makedirs(LOG_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def append_line(path: str, line: str, max_lines: int):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(path, "a") as f:
        f.write(line.rstrip("\n") + "\n")
    try:
        if os.path.getsize(path) > max_lines * 400:
            with open(path) as f:
                lines = f.readlines()
            if len(lines) > max_lines:
                with open(path + ".tmp", "w") as f:
                    f.writelines(lines[-max_lines // 2:])
                os.replace(path + ".tmp", path)
    except OSError:
        pass


def notify(title: str, text: str):
    text = text.replace("\\", "").replace('"', "'")
    subprocess.run(["/usr/bin/osascript", "-e", 'display notification "%s" with title "%s" sound name "Basso"' % (text, title)],
                   capture_output=True, timeout=10)


def log_reap(groups: List[Leftover], killed: List[Proc], how: str, cfg: Dict):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    killed_pids = {p.pid for p in killed}
    for l in groups:
        owner = l.owner.label if l.owner else ("pid %s" % l.owner_pid if l.owner_pid else "-")
        append_line(REAPS_PATH, "%s %s tier=%s root=%d procs=%d mem=%dMB killed9=%d owner=%r cwd=%r cmd=%r" % (
            stamp, how, l.tier, l.root.pid, len(l.procs), l.mem // 2 ** 20,
            sum(1 for p in l.procs if p.pid in killed_pids), owner, l.root.cwd, l.root.command[:200]), cfg["max_log_lines"])


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def cmd_top(args, cfg):
    if args.json:
        model, system = snapshot(cfg)
        print(json.dumps(status_json(model, system, time.time(), cfg), separators=(",", ":")))
        return 0
    while True:
        model, system = snapshot(cfg)
        text = render_top(model, system, time.time(), cfg)
        if args.watch:
            sys.stdout.write("\033[H\033[2J" + text + "\n\n(every %ss, Ctrl-C to stop)\n" % args.watch)
            sys.stdout.flush()
            try:
                time.sleep(args.watch)
            except KeyboardInterrupt:
                return 0
        else:
            print(text)
            return 0


def cmd_leftovers(args, cfg):
    model, _ = snapshot(cfg)
    if args.json:
        print(json.dumps(leftovers_json(model), indent=2))
        return 0
    if not model.leftovers:
        print("No leftovers.")
        return 0
    for l in model.leftovers:
        owner = l.owner.label if l.owner else ("pid %s (exited)" % l.owner_pid if l.owner_pid else "no Claude session")
        print("%-8s root %-6d %3d procs %8s  %s" % (l.tier, l.root.pid, len(l.procs), gb(l.mem), TIER_HELP[l.tier]))
        print("         owner: %s" % owner)
        print("         cwd:   %s" % (l.root.cwd or "?").replace(HOME, "~"))
        for p in sorted(l.procs, key=lambda q: -q.mem)[:6]:
            print("         %6d %8s %5.0f%%  %s" % (p.pid, gb(p.mem), p.cpu, short(describe(p), 80)))
        if len(l.procs) > 6:
            print("         … %d more" % (len(l.procs) - 6))
    return 0


def parse_tiers(text: str) -> List[str]:
    tiers = [t.strip() for t in text.split(",") if t.strip()]
    if tiers == ["all"]:
        return list(TIER_HELP)
    bad = [t for t in tiers if t not in TIER_HELP]
    if bad:
        raise SystemExit("unknown tier: %s (known: %s)" % (", ".join(bad), ", ".join(TIER_HELP)))
    return tiers


def cmd_reap(args, cfg):
    tiers = parse_tiers(args.tier)
    model, _ = snapshot(cfg)
    groups = [l for l in model.leftovers if l.tier in tiers and (not args.root or l.root.pid in args.root)]
    if not groups:
        print("Nothing to stop in tiers: %s" % ", ".join(tiers))
        return 0
    total = sum(l.mem for l in groups)
    for l in groups:
        print("%-8s root %-6d %3d procs %8s  %s" % (l.tier, l.root.pid, len(l.procs), gb(l.mem), short(describe(l.root), 70)))
    if not args.yes:
        print("\nDry run: %d groups, %d processes, %s. Add --yes to stop them." % (
            len(groups), sum(len(l.procs) for l in groups), gb(total)))
        return 0
    targets, killed = terminate([p for l in groups for p in l.procs])
    log_reap(groups, killed, "manual", cfg)
    print("\nStopped %d processes (%d needed SIGKILL), about %s." % (len(targets), len(killed), gb(total)))
    return 0


def _tool(name: str) -> str:
    for d in TOOL_PATH.split(":"):
        if os.access(os.path.join(d, name), os.X_OK):
            return os.path.join(d, name)
    return name


RC_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>{script}</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>CLAUDE_RC_PERMISSION_MODE</key>
        <string>{mode}</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{logs}/rc.out</string>
    <key>StandardErrorPath</key>
    <string>{logs}/rc.err</string>
</dict>
</plist>
"""


def rc_agent_install(cfg) -> Optional[str]:
    """Load the Remote Control launchd agent. None if loaded, else why not."""
    if (cfg.get("rc_agent") or RC_AGENT) != RC_AGENT:
        return None  # another launchd agent runs the servers (config rc_agent)
    domain = "gui/%d" % os.getuid()
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(RC_PLIST_PATH, "w") as f:
        f.write(RC_PLIST.format(label=RC_AGENT, script=RC_SCRIPT, logs=LOG_DIR,
                                mode=cfg.get("rc_permission_mode") or ""))
    subprocess.run([_tool("launchctl"), "bootout", domain + "/" + RC_AGENT], capture_output=True)
    r = subprocess.run([_tool("launchctl"), "bootstrap", domain, RC_PLIST_PATH], capture_output=True, text=True)
    return None if r.returncode == 0 else "launchctl bootstrap failed: %s" % (r.stderr.strip() or r.returncode)


def rc_agent_uninstall() -> bool:
    """Unload warden's Remote Control agent. Running servers stay until stopped."""
    subprocess.run([_tool("launchctl"), "bootout", "gui/%d/%s" % (os.getuid(), RC_AGENT)], capture_output=True)
    if os.path.exists(RC_PLIST_PATH):
        os.remove(RC_PLIST_PATH)
        return True
    return False


def cmd_rc(args, cfg):
    domain = "gui/%d" % os.getuid()
    agent = cfg.get("rc_agent") or RC_AGENT
    if args.action == "list":
        model, _ = snapshot(cfg)
        rows = rc_list(model, rc_read_folders())
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0
        for r in rows:
            state = "running pid %d, %s, %d sessions" % (r["pid"], gb(r["mem_mb"] * 2 ** 20), r["sessions"]) if r["pid"] else "not running"
            print("%-20s %-42s %s%s" % (r["tag"], short(r["path"], 42), state, "" if r["configured"] else "  (not listed: stops soon)"))
        print("\nFolders file: %s" % RC_FOLDERS_FILE)
        return 0
    if not args.path:
        print("warden rc %s needs a folder path (or, for stop, a tag)" % args.action, file=sys.stderr)
        return 2
    if args.action == "start":
        path = os.path.normpath(os.path.abspath(rc_expand(args.path)))
        if not os.path.isdir(path):
            print("Not a folder: %s" % path, file=sys.stderr)
            return 1
        clash = [f for f in rc_read_folders() if rc_tag(f) == rc_tag(path) and f != path]
        if clash:
            print("%s has the same name as %s, which already has a server." % (path, clash[0]), file=sys.stderr)
            return 1
        if not shutil.which("tmux", path=TOOL_PATH):
            print("Remote Control servers run in tmux, which is not installed: brew install tmux", file=sys.stderr)
            return 1
        rc_edit_folders(add=path)
        r = subprocess.run([_tool("launchctl"), "kickstart", "-k", domain + "/" + agent], capture_output=True)
        if r.returncode != 0:
            err = rc_agent_install(cfg)  # loading it starts the servers
            if err:
                print("Added %s to %s, but could not load the Remote Control agent: %s" % (
                    path, RC_FOLDERS_FILE, err), file=sys.stderr)
                return 1
        print("Starting a Remote Control server for %s (mac-%s); it shows on your phone in a few seconds." % (path, rc_tag(path)))
        return 0
    # stop: a path or a tag
    folders = rc_read_folders()
    target = os.path.normpath(os.path.abspath(rc_expand(args.path))) if "/" in args.path or args.path.startswith("~") else None
    matches = [f for f in folders if f == target or rc_tag(f) == args.path]
    tag = rc_tag(matches[0]) if matches else (rc_tag(target) if target else args.path)
    if not args.yes:
        print("Would remove %s from %s and stop tmux server rc-%s. Add --yes." % (
            matches[0] if matches else args.path, RC_FOLDERS_FILE, tag))
        return 0
    for f in matches:
        rc_edit_folders(remove=f)
    r = subprocess.run([_tool("tmux"), "-L", "rc-" + tag, "kill-server"], capture_output=True, text=True)
    append_line(REAPS_PATH, "%s rc-stop tag=%s path=%r" % (time.strftime("%Y-%m-%d %H:%M:%S"), tag,
                                                          matches[0] if matches else None), cfg["max_log_lines"])
    print("Stopped the Remote Control server for %s%s." % (matches[0] if matches else tag,
                                                         "" if r.returncode == 0 else " (no tmux server was running)"))
    if not rc_read_folders() and agent == RC_AGENT and rc_agent_uninstall():
        print("No folders left: unloaded the Remote Control agent.")
    return 0


def find_session(model: Model, ident: str) -> List[Session]:
    hits = []
    for s in model.sessions.values():
        if ident.isdigit() and s.pid == int(ident):
            return [s]
        if ident in (s.host_id, s.cli_id) or (ident.lower() in s.label.lower()):
            hits.append(s)
    return hits


def cmd_kill_session(args, cfg):
    model, _ = snapshot(cfg)
    hits = find_session(model, args.session)
    if not hits:
        print("No session matches %r." % args.session)
        return 1
    if len(hits) > 1:
        print("More than one session matches %r:" % args.session)
        for s in hits:
            print("  %d  %s" % (s.pid, s.label))
        return 1
    s = hits[0]
    if args.with_claude:
        targets = [p for p in s.members if p.pid not in model.protected or p.is_claude]
    else:
        targets = []
        for p in s.members:
            if p.is_claude or p.pid in model.protected:
                continue
            # keep MCP and language servers, which the session needs
            cur, mcp = p, False
            while cur:
                parent = model.by_pid.get(cur.ppid)
                if parent is None:
                    break
                if parent.pid == s.pid:
                    mcp = not cur.is_bash_tool_shell
                    break
                cur = parent
            if not mcp:
                targets.append(p)
    print("Session %d: %s (%s)" % (s.pid, s.label, (s.proc.cwd or "?").replace(HOME, "~")))
    for p in sorted(targets, key=lambda q: -q.mem):
        print("  %6d %8s %5.0f%%  %s" % (p.pid, gb(p.mem), p.cpu, short(describe(p), 80)))
    if not targets:
        print("  nothing to stop")
        return 0
    if not args.yes:
        print("\nDry run: %d processes, %s. Add --yes to stop them." % (len(targets), gb(sum(p.mem for p in targets))))
        return 0
    stopped, killed = terminate(targets)
    append_line(REAPS_PATH, "%s kill-session pid=%d title=%r procs=%d killed9=%d with_claude=%s" % (
        time.strftime("%Y-%m-%d %H:%M:%S"), s.pid, s.label, len(stopped), len(killed), args.with_claude), cfg["max_log_lines"])
    print("\nStopped %d processes (%d needed SIGKILL)." % (len(stopped), len(killed)))
    return 0


def cmd_tick(args, cfg):
    now = time.time()
    model, system = snapshot(cfg)
    state = load_state()
    seen: Dict[str, float] = state.get("seen", {})

    pressure = system.level >= cfg["pressure_level"] or (0 < system.free_pct < cfg["pressure_free_pct"])
    tiers = set(cfg["auto_tiers"]) | (set(cfg["pressure_tiers"]) if pressure else set())

    # A candidate is reaped only if the previous tick also saw it (grace).
    new_seen: Dict[str, float] = {}
    due: List[Leftover] = []
    for l in model.leftovers:
        if l.tier not in tiers:
            continue
        first = seen.get(l.root.key, now)
        new_seen[l.root.key] = first
        if now - first >= cfg["grace_seconds"]:
            due.append(l)

    reaped_mem = 0
    if due and not args.dry_run:
        _, killed = terminate([p for l in due for p in l.procs])
        log_reap(due, killed, "auto", cfg)
        reaped_mem = sum(l.mem for l in due)
        for l in due:
            new_seen.pop(l.root.key, None)

    # Lower CPU priority of session processes under load
    to_renice = renice_targets(model, cfg, system.load[0], system.ncpu)
    reniced = renice(to_renice, int(cfg["renice_nice"])) if to_renice and not args.dry_run else 0

    # Sample line
    rc_n, rc_mem = rc_totals(model)
    sess = sorted(model.sessions.values(), key=lambda s: -s.mem)
    sample = {
        "ts": int(now), "free": system.free_pct, "level": system.level,
        "swap_mb": system.swap_used // 2 ** 20, "load": round(system.load[0], 1),
        "sessions": len(sess), "sessions_mb": sum(s.mem for s in sess) // 2 ** 20,
        "sessions_cpu": round(sum(s.cpu for s in sess)),
        "rc_servers": rc_n, "rc_mb": rc_mem // 2 ** 20,
        "top_sessions": [{"pid": s.pid, "title": s.label[:60], "mb": s.mem // 2 ** 20, "cpu": round(s.cpu), "procs": len(s.members)} for s in sess[:5]],
        "leftovers": len(model.leftovers), "leftovers_mb": sum(l.mem for l in model.leftovers) // 2 ** 20,
        "reaped": sum(len(l.procs) for l in due) if not args.dry_run else 0, "reaped_mb": reaped_mem // 2 ** 20,
        "pressure": pressure,
        "compressed_mb": system.compressed // 2 ** 20,
        "spawns_min": spawn_rate(os.getpid(), now, state.get("last_pid", 0), state.get("last_tick", 0)),
        "procs": len(model.procs),
        "runtimes": runtime_totals(model.procs),
        "watch": watch_totals(model.procs, cfg["watch_groups"]),
        "reniced": reniced,
    }
    append_line(SAMPLES_PATH, json.dumps(sample, separators=(",", ":")), cfg["max_log_lines"])

    # Process snapshot when memory is low, rate limited
    last_snapshot = state.get("last_snapshot", 0)
    if (system.free_pct < cfg["snapshot_free_pct"] or system.level >= 2) and now - last_snapshot >= cfg["snapshot_gap_seconds"]:
        if not args.dry_run:
            append_line(SNAPSHOTS_PATH, render_snapshot(model, system, now), cfg["max_log_lines"])
        last_snapshot = now

    # Notifications, rate limited
    last = state.get("last_notify", {})
    msgs = []
    if due and not args.dry_run:
        msgs.append(("reap", "Stopped %d leftover processes (%s) from %d groups." % (
            sum(len(l.procs) for l in due), gb(reaped_mem), len(due))))
    if 0 < system.free_pct < cfg["notify_free_pct"] or system.level >= 4:
        top = ", ".join("%s %s" % (short(s.label, 24), gb(s.mem)) for s in sess[:3])
        msgs.append(("pressure", "Free memory %d%%, swap %s. Biggest sessions: %s. Run: warden" % (
            system.free_pct, gb(system.swap_used), top)))
    for s in sess:
        if s.mem > cfg["runaway_session_gb"] * 2 ** 30:
            msgs.append(("runaway:%d" % s.pid, "Session '%s' holds %s in %d processes. Run: warden kill-session %d" % (
                short(s.label, 40), gb(s.mem), len(s.members), s.pid)))
    for key, text in msgs:
        if key == "reap" or now - last.get(key, 0) >= cfg["notify_gap_seconds"]:
            if not args.dry_run:
                notify("warden", text)
            last[key] = now
    last = {k: v for k, v in last.items() if now - v < 86400}

    if not args.dry_run:
        save_state({"seen": new_seen, "last_notify": last, "last_tick": now,
                    "last_pid": os.getpid(), "last_snapshot": last_snapshot})
    if args.verbose or args.dry_run:
        print(json.dumps(sample, indent=1))
        if args.dry_run and to_renice:
            print("would renice %d processes to %d" % (len(to_renice), cfg["renice_nice"]))
        for l in due:
            print("due: %s root=%d procs=%d %s" % (l.tier, l.root.pid, len(l.procs), gb(l.mem)))
    return 0


def last_snapshot_text() -> Optional[str]:
    try:
        with open(SNAPSHOTS_PATH) as f:
            text = f.read()
    except FileNotFoundError:
        return None
    i = text.rfind("=== ")
    return text[i:].rstrip() if i >= 0 else None


def cmd_log(args, cfg):
    if args.snapshot:
        text = last_snapshot_text()
        print(text or "No snapshots yet (%s). warden writes one when memory is low." % SNAPSHOTS_PATH)
        return 0
    since = time.time() - args.hours * 3600
    rows = []
    try:
        with open(SAMPLES_PATH) as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("ts", 0) >= since:
                    rows.append(d)
    except FileNotFoundError:
        pass
    if not rows:
        print("No samples in the last %s hours (%s)." % (args.hours, SAMPLES_PATH))
    else:
        print("Last %s hours: %d samples" % (args.hours, len(rows)))
        print("  free memory  min %d%%   now %d%%" % (min(r["free"] for r in rows), rows[-1]["free"]))
        print("  swap         max %s   now %s" % (gb(max(r["swap_mb"] for r in rows) * 2 ** 20), gb(rows[-1]["swap_mb"] * 2 ** 20)))
        comp = [r["compressed_mb"] for r in rows if "compressed_mb" in r]
        if comp:
            print("  compressed   max %s   now %s" % (gb(max(comp) * 2 ** 20), gb(comp[-1] * 2 ** 20)))
        spawns = [r["spawns_min"] for r in rows if r.get("spawns_min") is not None]
        if spawns:
            print("  spawns/min   max %d   now %d" % (max(spawns), spawns[-1]))
        print("  load         max %.1f   now %.1f" % (max(r["load"] for r in rows), rows[-1]["load"]))
        print("  sessions     max %d   now %d" % (max(r["sessions"] for r in rows), rows[-1]["sessions"]))
        print("  session mem  max %s   now %s" % (gb(max(r["sessions_mb"] for r in rows) * 2 ** 20), gb(rows[-1]["sessions_mb"] * 2 ** 20)))
        print("  pressure     %d of %d samples" % (sum(1 for r in rows if r.get("pressure")), len(rows)))
        print("  auto-reaped  %d processes, %s" % (sum(r.get("reaped", 0) for r in rows), gb(sum(r.get("reaped_mb", 0) for r in rows) * 2 ** 20)))
        print("  reniced      %d processes in %d samples with load above %.0f" % (
            sum(r.get("reniced", 0) for r in rows), sum(1 for r in rows if r.get("reniced")),
            cfg["renice_load_factor"] * (os.cpu_count() or 1)))
        last_row = next((r for r in reversed(rows) if "runtimes" in r), None)
        if last_row:
            print("  runtimes now " + "  ".join("%s %d/%s" % (k, v[0], gb(v[1] * 2 ** 20)) for k, v in last_row["runtimes"].items()))
            for k in last_row.get("watch", {}):
                vals = [r["watch"].get(k, 0) for r in rows if "watch" in r]
                print("  %-12s max %s   now %s" % (k, gb(max(vals) * 2 ** 20), gb(vals[-1] * 2 ** 20)))
    try:
        with open(REAPS_PATH) as f:
            reaps = f.readlines()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since))
        recent = [r for r in reaps if r[:19] >= stamp]
        if recent:
            print("\nReaps:")
            for r in recent[-20:]:
                print("  " + r.rstrip()[:220])
    except FileNotFoundError:
        pass
    return 0


PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{label}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>{script}</string>
        <string>tick</string>
    </array>
    <key>StartInterval</key>
    <integer>{interval}</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>LowPriorityIO</key>
    <true/>
    <key>Nice</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>{logs}/launchd.out</string>
    <key>StandardErrorPath</key>
    <string>{logs}/launchd.err</string>
</dict>
</plist>
"""


def cmd_install(args, cfg):
    script = os.path.realpath(__file__)
    if "/.claude/worktrees/" in script and not args.force:
        print("Refusing to install from a worktree, which is deleted when its session ends:\n  %s\n"
              "Install from a checkout that stays, or add --force." % script, file=sys.stderr)
        return 1
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(LINK_PATH), exist_ok=True)
    if os.path.islink(LINK_PATH) or os.path.exists(LINK_PATH):
        os.remove(LINK_PATH)
    os.symlink(script, LINK_PATH)
    with open(PLIST_PATH, "w") as f:
        f.write(PLIST.format(label=LABEL, script=script, interval=args.interval, logs=LOG_DIR))
    domain = "gui/%d" % os.getuid()
    subprocess.run(["/bin/launchctl", "bootout", domain + "/" + LABEL], capture_output=True)
    r = subprocess.run(["/bin/launchctl", "bootstrap", domain, PLIST_PATH], capture_output=True, text=True)
    if r.returncode != 0:
        print("launchctl bootstrap failed: %s" % (r.stderr.strip() or r.returncode), file=sys.stderr)
        return 1
    print("Linked %s -> %s" % (LINK_PATH, script))
    print("Loaded %s (every %ds). Logs: %s" % (PLIST_PATH, args.interval, LOG_DIR))
    if not args.no_statusline:
        what = statusline_wire()
        target = os.path.realpath(CLAUDE_SETTINGS)
        where = CLAUDE_SETTINGS + ("" if target == CLAUDE_SETTINGS else " -> " + target)
        print({"already": "Claude Code status line already reports usage to warden (%s).",
               "wrapped": "Claude Code status line in %s now reports usage to warden, then runs yours as before.",
               "added": "Added a status line to %s that reports usage to warden (it shows nothing)."}[what] % where)
    # The Remote Control agent loads with the first folder (warden rc start).
    if rc_read_folders():
        err = rc_agent_install(cfg)
        if err:
            print("Remote Control: " + err, file=sys.stderr)
    return 0


def cmd_uninstall(args, cfg):
    if statusline_unwire():
        print("Restored your Claude Code status line")
    if rc_agent_uninstall():
        print("Removed %s. Running Remote Control servers stay until stopped (warden rc stop PATH --yes)." % RC_PLIST_PATH)
    subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LABEL)], capture_output=True)
    for path in (PLIST_PATH, LINK_PATH):
        if os.path.islink(path) or os.path.exists(path):
            os.remove(path)
            print("Removed %s" % path)
    return 0


def cmd_usage(args, cfg):
    now = time.time()
    if args.record:
        try:
            payload = json.load(sys.stdin)
        except ValueError:
            return 0  # a status line must never fail because of us
        usage_record(payload, now)
        return 0
    u = usage_read(now)
    if args.json:
        print(json.dumps(u))
        return 0
    if not u:
        print("No usage saved yet. It arrives with the next status line update of a Claude Code\n"
              "session in a terminal (`warden install` hooks the status line).")
        return 0
    for w in u["windows"]:
        when = "reset" if w["expired"] else time.strftime("resets %a %H:%M", time.localtime(w["resets_at"])) if w["resets_at"] else ""
        print("%-16s %5.1f%% used  %s" % (w["label"], w["used"], when))
    print("as of %s ago" % dur(u["age_s"]))
    return 0


def statusline_command(link: str = LINK_PATH) -> str:
    return '"%s" statusline' % link


def _load_json(path: str, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _save_json(path: str, data):
    # Write through a symlink (settings.json is often linked into a dotfiles
    # repository): replace the file it points to, not the link, and keep its mode.
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    if os.path.exists(path):
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def statusline_wire(settings_path: str = CLAUDE_SETTINGS, saved_path: str = STATUSLINE_SAVED,
                    command: Optional[str] = None) -> str:
    """Put warden in front of the Claude Code status line. Returns what happened."""
    command = command or statusline_command()
    settings = _load_json(settings_path, {})
    cur = settings.get("statusLine")
    if isinstance(cur, dict) and cur.get("command") == command:
        return "already"
    _save_json(saved_path, {"statusLine": cur})
    new = dict(cur) if isinstance(cur, dict) else {"type": "command"}
    new["type"] = "command"
    new["command"] = command
    settings["statusLine"] = new
    _save_json(settings_path, settings)
    return "wrapped" if cur else "added"


def statusline_unwire(settings_path: str = CLAUDE_SETTINGS, saved_path: str = STATUSLINE_SAVED,
                      command: Optional[str] = None) -> bool:
    """Give the status line back. True if warden had it."""
    command = command or statusline_command()
    settings = _load_json(settings_path, {})
    cur = settings.get("statusLine")
    if not (isinstance(cur, dict) and cur.get("command") == command):
        return False
    orig = _load_json(saved_path, {}).get("statusLine")
    if orig:
        settings["statusLine"] = orig
    else:
        settings.pop("statusLine", None)
    _save_json(settings_path, settings)
    if os.path.exists(saved_path):
        os.remove(saved_path)
    return True


def cmd_statusline(args, cfg):
    """Claude Code's status line: save plan usage, then run the original command."""
    data = sys.stdin.buffer.read()
    try:
        usage_record(json.loads(data.decode("utf-8", "replace")), time.time())
    except Exception:
        pass  # never break the status line
    orig = (_load_json(STATUSLINE_SAVED, {}).get("statusLine") or {}).get("command")
    if not orig:
        return 0
    sys.stdout.flush()
    return subprocess.run(orig, shell=True, input=data).returncode


def cmd_config(args, cfg):
    print("# %s (%s)" % (CONFIG_PATH, "present" if os.path.exists(CONFIG_PATH) else "absent: defaults"))
    print(json.dumps(cfg, indent=2))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="warden", description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    t = sub.add_parser("top", help="sessions, leftovers and other big consumers")
    t.add_argument("-w", "--watch", type=float, default=0, help="refresh every SECS")
    t.add_argument("--json", action="store_true", help="one snapshot as JSON (used by the menu bar app)")
    lo = sub.add_parser("leftovers", help="processes that sessions left behind")
    lo.add_argument("--json", action="store_true")
    r = sub.add_parser("reap", help="stop leftovers (dry run unless --yes)")
    r.add_argument("--tier", default="dead,gone,archived", help="comma list of %s, or all" % ",".join(TIER_HELP))
    r.add_argument("--root", type=int, action="append", help="only the group with this root pid (repeatable)")
    r.add_argument("--yes", action="store_true")
    k = sub.add_parser("kill-session", help="stop the tasks of one session (dry run unless --yes)")
    k.add_argument("session", help="claude pid, local_ id, session id, or part of the title")
    k.add_argument("--with-claude", action="store_true", help="also stop the claude process and its MCP servers")
    k.add_argument("--yes", action="store_true")
    tk = sub.add_parser("tick", help="one launchd step")
    tk.add_argument("--dry-run", action="store_true")
    tk.add_argument("-v", "--verbose", action="store_true")
    lg = sub.add_parser("log", help="summary of recent samples and reaps")
    lg.add_argument("--hours", type=float, default=6)
    lg.add_argument("--snapshot", action="store_true", help="print the last process snapshot")
    ins = sub.add_parser("install", help="install the launchd agent and the ~/.local/bin link")
    ins.add_argument("--interval", type=int, default=30)
    ins.add_argument("--force", action="store_true", help="install even from a git worktree")
    ins.add_argument("--no-statusline", action="store_true",
                     help="leave the Claude Code status line alone (no usage panel)")
    sub.add_parser("uninstall", help="remove the launchd agent and the link")
    sub.add_parser("config", help="show the effective configuration")
    us = sub.add_parser("usage", help="Claude plan usage (5-hour and weekly) saved by your status line")
    us.add_argument("--record", action="store_true", help="read a status line payload on stdin and save its rate_limits")
    us.add_argument("--json", action="store_true")
    sub.add_parser("statusline", help="Claude Code status line hook (set up by install): saves usage, runs yours")
    rc = sub.add_parser("rc", help="Remote Control servers: list, start or stop one (folder list: %s)" % RC_FOLDERS_FILE)
    rc.add_argument("action", choices=["list", "start", "stop"])
    rc.add_argument("path", nargs="?", help="folder (start, stop) or server tag (stop)")
    rc.add_argument("--json", action="store_true")
    rc.add_argument("--yes", action="store_true", help="stop: really stop it")
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.cmd is None:
        args.cmd, args.watch, args.json = "top", 0, False
    handler = {
        "top": cmd_top, "leftovers": cmd_leftovers, "reap": cmd_reap, "kill-session": cmd_kill_session,
        "tick": cmd_tick, "log": cmd_log, "install": cmd_install, "uninstall": cmd_uninstall, "config": cmd_config,
        "rc": cmd_rc, "usage": cmd_usage, "statusline": cmd_statusline,
    }[args.cmd]
    return handler(args, cfg) or 0


if __name__ == "__main__":
    sys.exit(main())
