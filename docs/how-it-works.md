# How Warden works

## Processes and sessions

Claude Code sets `CLAUDE_PID` in the environment of every process it starts, which survives `nohup` and `setsid`. Warden reads it to tie each process to its session. Memory is physical footprint, so compressed and swapped pages count.

Every 30 s the agent logs a sample to `~/Library/Logs/warden/`, stops leftovers, lowers sessions to nice 10 when load exceeds the core count, and notifies on low memory or a session over 6 GB.

| Tier | Meaning | Stopped automatically |
| --- | --- | --- |
| dead | Its Claude process exited | Yes |
| gone | Detached, and its folder was deleted | Yes |
| archived | Its Desktop session is archived | Yes |
| idle | Session idle over 4 h | Under memory pressure |
| unowned | Dev tool with no Claude owner | No |

Never stopped: Claude itself, a live session's MCP servers, launchd jobs, processes with `WARDEN_KEEP=1`, and `protect` patterns.

## Claude usage

Claude Code passes plan usage (`rate_limits`) only to a status line command. `warden install` points the status line at `warden statusline`, which saves the usage to `~/Library/Logs/warden/usage.json` and then runs your original command, so your status line looks the same. `warden uninstall` (or `install --no-statusline`) leaves it as it was.

Claude Code provides the 5-hour and weekly limits only (Pro, Max and Ultra plans), not per-model limits, and only sessions with a status line (terminal `claude`) report them.

## Remote Control servers

A launchd agent, loaded when you add the first folder and unloaded when you remove the last, keeps one `claude remote-control` server running, in its own tmux session, for each folder in `~/.config/claude-rc/folders`. `warden rc start|stop` and the app edit that list. A server restarts 30 s after it exits, and a folder that leaves the list loses its server within a minute. To run the servers with your own agent instead, set `rc_agent` in the config to its launchd label.
