# Claude Code Warden

A macOS watchdog for Claude Code sessions. It tracks the memory and CPU of each session and every process it starts, stops the processes sessions leave behind, and shows it all in a window or the menu bar.

![Warden window](docs/screenshot.png)

## Install

Requires macOS 14+ and `/usr/bin/python3` (Xcode Command Line Tools). Remote Control servers also need `tmux`.

```bash
git clone https://github.com/htxryan/claude-code-warden ~/src/claude-code-warden
cd ~/src/claude-code-warden
python3 warden.py install        # agents, status line hook, ~/.local/bin/warden
scripts/build-app.sh --install   # window + menu bar app (optional)
```

Signed releases are coming: a `Warden.dmg` on [Releases](https://github.com/htxryan/claude-code-warden/releases) that you drag to Applications and open; on first launch it sets up everything above.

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

How sessions are tracked, leftover tiers, and where the usage figures come from: [docs/how-it-works.md](docs/how-it-works.md).

## Configuration

`~/.config/warden/config.json` overrides any key shown by `warden config`:

```json
{ "idle_hours": 8, "protect_extra": ["my-job\\.py"], "rc_permission_mode": "acceptEdits" }
```

A process meant to outlive its session, such as a watcher started with `nohup`, is stopped once its session ends. Start it with `WARDEN_KEEP=1` in its environment, or add a pattern for it to `protect_extra`.

## Development

```bash
python3 -m unittest discover -v tests
scripts/build-app.sh
dist/Warden.app/Contents/MacOS/Warden --render out.png tests/fixtures/status.json --window
```

CI runs the tests and a universal app build on every push. A `v*` tag runs `scripts/release.sh` with the `mac-signing` environment's Developer ID and notary key, and publishes the signed, notarized `Warden.dmg`.

## License

[MIT](LICENSE)
