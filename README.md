# Claude Code Warden

A macOS watchdog for Claude Code sessions. It tracks the memory and CPU of each session and every process it starts, stops the processes sessions leave behind, and shows it all in a window or the menu bar.

![Warden window](docs/screenshot.png)

## Install

Requires macOS 14+, `/usr/bin/python3` (3.9+), and Xcode Command Line Tools for the app.

```bash
git clone https://github.com/htxryan/claude-code-warden ~/src/claude-code-warden
cd ~/src/claude-code-warden
python3 warden.py install        # background agent + ~/.local/bin/warden
scripts/build-app.sh --install   # window + menu bar app (optional)
```

Or download `Warden.app.zip` from [Releases](https://github.com/htxryan/claude-code-warden/releases). It is ad-hoc signed, so run `xattr -dr com.apple.quarantine Warden.app` before first launch.

## Commands

| Command | What it does |
| --- | --- |
| `warden` | Dashboard: sessions, leftovers, other big apps (`top -w 3` for live) |
| `warden leftovers` | Processes sessions left behind, by tier |
| `warden reap [--tier all] --yes` | Stop leftovers (dry run without `--yes`) |
| `warden kill-session ID --yes` | Stop a session's tasks (`--with-claude` for all of it) |
| `warden log --hours 12` | Memory, swap and CPU history; what was stopped |
| `warden usage` | Claude plan usage: current session and this week |
| `warden rc list \| start PATH \| stop PATH --yes` | Remote Control servers |

## How it works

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

Claude Code passes plan usage (`rate_limits`) to your status line command. Add one line to that command so Warden can show it:

```bash
printf '%s' "$input" | ~/.local/bin/warden usage --record   # $input = the JSON on stdin
```

Claude Code provides the 5-hour and weekly limits only (Pro, Max and Ultra plans), not per-model limits.

## Remote Control servers

`warden rc install` keeps one `claude remote-control` server running for each folder in `~/.config/claude-rc/folders` (requires `tmux`). Add or remove folders with `warden rc start|stop` or in the app.

## Configuration

`~/.config/warden/config.json` overrides any key shown by `warden config`:

```json
{ "idle_hours": 8, "protect_extra": ["my-job\\.py"], "rc_permission_mode": "acceptEdits" }
```

## Development

```bash
python3 -m unittest -v test_warden
scripts/build-app.sh
dist/Warden.app/Contents/MacOS/Warden --render out.png tests/fixtures/status.json --window
```

CI runs the tests and a universal app build on every push. A `v*` tag publishes `Warden.app.zip` to Releases.

## License

[MIT](LICENSE)
