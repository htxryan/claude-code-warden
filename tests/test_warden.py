#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Tests for warden. Run: python3 -m unittest discover -v tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import warden  # noqa: E402

ME = 502
NOW = 1_000_000.0
CLAUDE = "/Users/x/Library/Application Support/Claude/claude-code/2/claude.app/Contents/MacOS/claude"
SNAP = "/bin/zsh -c source /Users/x/.claude/shell-snapshots/snapshot-zsh-1.sh && eval 'x'"


def proc(pid, ppid, command, exe=None, env=None, cwd="/work", start=None, age=60, uid=ME, mem=100 << 20):
    argv = command.split()
    return warden.Proc(
        pid=pid, ppid=ppid, uid=uid, cpu=0.0, age=age, command=command, mem=mem,
        start=pid if start is None else start, exe=exe or argv[0], argv=argv, env=env or {}, cwd=cwd,
    )


def launchd():
    return proc(1, 0, "/sbin/launchd", uid=0, start=0)


def claude(pid, ppid=1, host="local_a", start=1, extra=""):
    return proc(pid, ppid, CLAUDE + " --output-format stream-json" + extra, exe=CLAUDE,
                env={"CLAUDE_CODE_HOST_SESSION_ID": host}, start=start)


def meta(table):
    return lambda host: table.get(host, {})


def model(procs, metas=None, launchd_pids=(), exists=lambda p: True, cfg=None):
    return warden.build_model(procs, NOW, cfg or dict(warden.DEFAULT_CONFIG), set(launchd_pids),
                              meta_lookup=meta(metas or {}), me=ME, path_exists=exists)


def tiers(m):
    return {l.root.pid: l.tier for l in m.leftovers}


ACTIVE = {"local_a": {"title": "A", "last_activity": NOW - 60, "archived": False}}
IDLE = {"local_a": {"title": "A", "last_activity": NOW - 10 * 3600, "archived": False}}
ARCHIVED = {"local_a": {"title": "A", "last_activity": NOW - 60, "archived": True}}


class Ownership(unittest.TestCase):
    def test_detached_child_of_exited_session_is_dead_with_its_subtree(self):
        env = {"CLAUDE_PID": "500"}
        m = model([launchd(), proc(10, 1, "bun run dev", env=env), proc(11, 10, "node vite", env=env)])
        self.assertEqual(tiers(m), {10: "dead"})
        self.assertEqual(sorted(p.pid for p in m.leftovers[0].procs), [10, 11])

    def test_detached_child_of_active_session_stays(self):
        m = model([launchd(), claude(500), proc(10, 1, "uv run uvicorn", env={"CLAUDE_PID": "500"})], ACTIVE)
        self.assertEqual(tiers(m), {})
        self.assertEqual(len(m.sessions[500].members), 2)

    def test_reused_pid_is_not_the_owner(self):
        # pid 500 is a claude again, but it started after the child did
        m = model([launchd(), claude(500, start=900), proc(10, 1, "node vite", env={"CLAUDE_PID": "500"}, start=100)], ACTIVE)
        self.assertEqual(tiers(m), {10: "dead"})

    def test_in_tree_children_are_owned_by_nearest_claude(self):
        m = model([launchd(), claude(500), proc(20, 500, SNAP), proc(21, 20, "pytest")], ACTIVE)
        self.assertEqual(m.owner[21], 500)
        self.assertTrue(m.in_tree[21])

    def test_chrome_native_host_is_not_a_session(self):
        host = proc(600, 1, "/Users/x/.local/bin/claude --chrome-native-host")
        m = model([launchd(), host])
        self.assertNotIn(600, m.sessions)

    def test_remote_control_server_is_not_a_session_but_its_sessions_are(self):
        rc = proc(700, 1, "/Users/x/.local/bin/claude remote-control --spawn same-dir --name mac-x", start=1)
        spawned = claude(701, ppid=700, host="")
        m = model([launchd(), rc, spawned, proc(30, 700, "node mcp/server.js")])
        self.assertNotIn(700, m.sessions)
        self.assertIn(701, m.sessions)
        self.assertEqual(warden.rc_totals(m), (1, 200 << 20))

    def test_versioned_binary_is_claude_and_owns_its_children(self):
        # the native installer runs sessions as ~/.local/share/claude/versions/<version>
        rc = proc(700, 1, "/Users/x/.local/bin/claude remote-control", start=1)
        spawned = proc(701, 700, "/Users/x/.local/share/claude/versions/2.1.341 --print --sdk-url x", start=1)
        build = proc(40, 1, "dotnet build", env={"CLAUDE_PID": "701"})
        m = model([launchd(), rc, spawned, build])
        self.assertIn(701, m.sessions)
        self.assertEqual(tiers(m), {})

    def test_other_versions_folders_are_not_claude(self):
        self.assertFalse(proc(10, 1, "/opt/python/versions/3.12").is_claude)

    def test_children_of_a_running_non_session_claude_are_not_dead(self):
        rc = proc(700, 1, "/Users/x/.local/bin/claude remote-control", start=1)
        host = proc(600, 1, "/Users/x/.local/bin/claude --chrome-native-host", start=1)
        procs = [launchd(), rc, host, proc(30, 700, "node helper.js"),
                 proc(40, 1, "node detached.js", env={"CLAUDE_PID": "600"})]
        self.assertEqual(tiers(model(procs)), {})

    def test_detached_child_of_remote_control_in_deleted_worktree_is_gone(self):
        rc = proc(700, 1, "/Users/x/.local/bin/claude remote-control", start=1)
        m = model([launchd(), rc, proc(40, 1, "node vite", env={"CLAUDE_PID": "700"}, cwd="/gone")],
                  exists=lambda p: p != "/gone")
        self.assertEqual(tiers(m), {40: "gone"})

    def test_child_of_exited_remote_control_is_dead(self):
        m = model([launchd(), proc(40, 1, "node vite", env={"CLAUDE_PID": "700"})])
        self.assertEqual(tiers(m), {40: "dead"})


class Tiers(unittest.TestCase):
    def test_archived_session_leftovers(self):
        m = model([launchd(), claude(500), proc(10, 1, "node vite", env={"CLAUDE_PID": "500"})], ARCHIVED)
        self.assertEqual(tiers(m), {10: "archived"})

    def test_idle_session_detached_and_long_bash_tasks_but_not_mcp(self):
        long = 5 * 3600
        procs = [
            launchd(), claude(500),
            proc(10, 1, "node vite", env={"CLAUDE_PID": "500"}),            # detached
            proc(20, 500, SNAP, age=long), proc(21, 20, "node server.js", age=long),  # Bash tool task
            proc(30, 500, "node mcp/server.ts", age=long),                  # MCP server
            proc(40, 500, SNAP, age=60),                                    # short Bash task
        ]
        self.assertEqual(tiers(model(procs, IDLE)), {10: "idle", 20: "idle"})

    def test_deleted_worktree_detached(self):
        m = model([launchd(), claude(500), proc(10, 1, "node vite", env={"CLAUDE_PID": "500"}, cwd="/gone")],
                  ACTIVE, exists=lambda p: p != "/gone")
        self.assertEqual(tiers(m), {10: "gone"})

    def test_unowned_devtool_only(self):
        m = model([launchd(), proc(10, 1, "node vite"), proc(11, 1, "/Applications/Foo.app/Contents/MacOS/Foo")])
        self.assertEqual(tiers(m), {10: "unowned"})

    def test_other_users_are_ignored(self):
        m = model([launchd(), proc(10, 1, "node vite", uid=0, env={"CLAUDE_PID": "500"})])
        self.assertEqual(tiers(m), {})


class Protection(unittest.TestCase):
    def test_keep_env_pattern_and_launchd_job_protect_subtree(self):
        dead = {"CLAUDE_PID": "500"}
        procs = [
            launchd(),
            proc(10, 1, "node vite", env=dict(dead, WARDEN_KEEP="1")), proc(11, 10, "node worker", env=dead),
            proc(20, 1, "ollama serve", env=dead),
            proc(30, 1, "node job.js", env=dead),
        ]
        self.assertEqual(tiers(model(procs, launchd_pids=[30])), {})

    def test_launchd_app_does_not_protect_its_claude_sessions(self):
        app = proc(100, 1, "/Applications/Claude.app/Contents/MacOS/Claude")
        procs = [launchd(), app, claude(500, ppid=100), proc(10, 1, "node vite", env={"CLAUDE_PID": "500"})]
        m = model(procs, ARCHIVED, launchd_pids=[100])
        self.assertEqual(tiers(m), {10: "archived"})
        self.assertNotIn(500, m.protected)

    def test_pid_one_does_not_protect_everything(self):
        m = model([launchd(), proc(10, 1, "node vite", env={"CLAUDE_PID": "500"})])
        self.assertNotIn(10, m.protected)


class Renice(unittest.TestCase):
    def procs(self):
        return [
            launchd(), claude(500), proc(20, 500, SNAP), proc(21, 20, "node vitest"),
            proc(30, 1, "node vite", env={"CLAUDE_PID": "400"}),            # leftover (dead owner)
            proc(40, 1, "ollama serve", env={"CLAUDE_PID": "500"}),     # protected
            proc(50, 1, "/Applications/Teams.app/Contents/MacOS/Teams"),    # not Claude's
        ]

    def test_targets_sessions_and_leftovers_above_load_limit(self):
        m = model(self.procs(), ACTIVE)
        got = [p.pid for p in warden.renice_targets(m, dict(warden.DEFAULT_CONFIG), load1=20, ncpu=14)]
        self.assertEqual(got, [20, 21, 30, 500])

    def test_nothing_below_limit_or_when_off_or_already_niced(self):
        cfg = dict(warden.DEFAULT_CONFIG)
        m = model(self.procs(), ACTIVE)
        self.assertEqual(warden.renice_targets(m, cfg, load1=10, ncpu=14), [])
        self.assertEqual(warden.renice_targets(m, dict(cfg, renice=False), load1=20, ncpu=14), [])
        for p in m.procs:
            p.nice = 10
        self.assertEqual(warden.renice_targets(m, cfg, load1=20, ncpu=14), [])


class RemoteControl(unittest.TestCase):
    def test_tag_matches_the_start_script(self):
        self.assertEqual(warden.rc_tag("/Users/x/src/example.dev/"), "example-dev")
        self.assertEqual(warden.rc_tag("/Users/x/My Project"), "My-Project")

    def test_folders_file_add_remove_keeps_comments(self):
        import os, tempfile
        d = tempfile.mkdtemp()
        f = os.path.join(d, "folders")
        with open(f, "w") as fh:
            fh.write("# header\n~/src/a\n/abs/b  # note\n")
        self.assertEqual(warden.rc_read_folders(f), [warden.HOME + "/src/a", "/abs/b"])
        self.assertFalse(warden.rc_edit_folders(add=warden.HOME + "/src/a", path=f))
        self.assertTrue(warden.rc_edit_folders(add=warden.HOME + "/src/c", path=f))
        self.assertTrue(warden.rc_edit_folders(remove="/abs/b", path=f))
        with open(f) as fh:
            self.assertEqual(fh.read(), "# header\n~/src/a\n~/src/c\n")

    def test_list_merges_configured_and_running(self):
        rc = proc(700, 1, "/Users/x/.local/bin/claude remote-control --name mac-a", start=1, cwd="/w/a")
        sess = claude(701, ppid=700, host="")
        m = model([launchd(), rc, sess])
        rows = {r["path"]: r for r in warden.rc_list(m, ["/w/a", "/w/b"])}
        self.assertEqual(rows["/w/a"]["pid"], 700)
        self.assertEqual(rows["/w/a"]["name"], "mac-a")
        self.assertEqual(rows["/w/a"]["sessions"], 1)
        self.assertIsNone(rows["/w/b"]["pid"])
        self.assertTrue(rows["/w/b"]["configured"])


class Usage(unittest.TestCase):
    def test_record_and_read(self):
        import os, tempfile
        f = os.path.join(tempfile.mkdtemp(), "usage.json")
        self.assertFalse(warden.usage_record({"cwd": "/x"}, NOW, f))
        payload = {"rate_limits": {"five_hour": {"used_percentage": 23.5, "resets_at": NOW - 10},
                                   "seven_day": {"used_percentage": 96, "resets_at": NOW + 3600}}}
        self.assertTrue(warden.usage_record(payload, NOW, f))
        u = warden.usage_read(NOW + 60, f)
        self.assertEqual(u["age_s"], 60)
        five, week = u["windows"]
        self.assertEqual((five["label"], five["used"], five["expired"]), ("Current session", 0.0, True))
        self.assertEqual((week["label"], week["used"], week["expired"]), ("This week", 96.0, False))

    def test_statusline_wire_keeps_and_restores_the_original(self):
        import json, os, tempfile
        d = tempfile.mkdtemp()
        settings, saved = os.path.join(d, "settings.json"), os.path.join(d, "saved.json")
        orig = {"type": "command", "command": "~/.claude/statusline.sh", "padding": 0}
        with open(settings, "w") as f:
            json.dump({"model": "x", "statusLine": orig}, f)
        self.assertEqual(warden.statusline_wire(settings, saved, "W"), "wrapped")
        self.assertEqual(warden.statusline_wire(settings, saved, "W"), "already")
        with open(settings) as f:
            s = json.load(f)
        self.assertEqual(s["statusLine"], {"type": "command", "command": "W", "padding": 0})
        self.assertEqual(s["model"], "x")
        self.assertTrue(warden.statusline_unwire(settings, saved, "W"))
        with open(settings) as f:
            self.assertEqual(json.load(f)["statusLine"], orig)

    def test_statusline_wire_writes_through_a_symlink(self):
        import json, os, stat, tempfile
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "repo"))
        real, link, saved = os.path.join(d, "repo", "settings.json"), os.path.join(d, "settings.json"), os.path.join(d, "saved.json")
        orig = {"type": "command", "command": "~/.claude/statusline.sh"}
        with open(real, "w") as f:
            json.dump({"statusLine": orig}, f)
        os.chmod(real, 0o600)
        os.symlink(real, link)
        warden.statusline_wire(link, saved, "W")
        self.assertTrue(os.path.islink(link))
        with open(real) as f:
            self.assertEqual(json.load(f)["statusLine"]["command"], "W")
        self.assertEqual(stat.S_IMODE(os.stat(real).st_mode), 0o600)
        self.assertTrue(warden.statusline_unwire(link, saved, "W"))
        self.assertTrue(os.path.islink(link))
        with open(real) as f:
            self.assertEqual(json.load(f)["statusLine"], orig)

    def test_statusline_wire_without_one(self):
        import json, os, tempfile
        d = tempfile.mkdtemp()
        settings, saved = os.path.join(d, "settings.json"), os.path.join(d, "saved.json")
        self.assertEqual(warden.statusline_wire(settings, saved, "W"), "added")
        self.assertTrue(warden.statusline_unwire(settings, saved, "W"))
        with open(settings) as f:
            self.assertNotIn("statusLine", json.load(f))

    def test_rc_agent_left_to_another_launchd_agent(self):
        self.assertIsNone(warden.rc_agent_install({"rc_agent": "com.example.other"}))

    def test_nothing_saved(self):
        self.assertIsNone(warden.usage_read(NOW, "/nonexistent/usage.json"))


class Helpers(unittest.TestCase):
    def test_etime(self):
        self.assertEqual(warden._etime_seconds("05"), 5)
        self.assertEqual(warden._etime_seconds("01:02"), 62)
        self.assertEqual(warden._etime_seconds("2-03:04:05"), 2 * 86400 + 3 * 3600 + 4 * 60 + 5)

    def test_spawn_rate(self):
        self.assertEqual(warden.spawn_rate(1300, 160.0, 1000, 100.0), 300)
        self.assertIsNone(warden.spawn_rate(500, 160.0, 1000, 100.0))  # PID wrap-around
        self.assertIsNone(warden.spawn_rate(1300, 160.0, 0, 0))  # first run

    def test_runtime_and_watch_totals(self):
        procs = [
            proc(10, 1, "node vite", mem=100 << 20),
            proc(11, 1, "/x/Python -m pytest", mem=50 << 20),
            proc(12, 1, "python3.12 -c x", mem=25 << 20),
            proc(13, 1, "/usr/sbin/fseventsd", mem=300 << 20),
        ]
        rt = warden.runtime_totals(procs)
        self.assertEqual(rt["node"], [1, 100])
        self.assertEqual(rt["python"], [2, 75])
        self.assertEqual(rt["bun"], [0, 0])
        self.assertEqual(warden.watch_totals(procs, warden.DEFAULT_CONFIG["watch_groups"]), {"fseventsd": 300, "vms": 0})

    def test_snapshot_names_owner_and_leftovers(self):
        procs = [launchd(), claude(500), proc(20, 500, SNAP), proc(10, 1, "node vite", env={"CLAUDE_PID": "400"})]
        m = model(procs, ACTIVE)
        sysinfo = warden.System(mem_total=1, free_pct=10, level=2, swap_used=0, load=(1, 1, 1), ncpu=1)
        text = warden.render_snapshot(m, sysinfo, NOW)
        self.assertIn("free=10%", text)
        self.assertIn("LEFTOVER dead", text)
        self.assertRegex(text, r"\b500 .* A ")

    def test_parse_tiers(self):
        self.assertEqual(warden.parse_tiers("all"), list(warden.TIER_HELP))
        with self.assertRaises(SystemExit):
            warden.parse_tiers("dead,bogus")


if __name__ == "__main__":
    unittest.main()
