#!/usr/bin/env bash
#
# Keep a Claude Code Remote Control server running for each folder listed in
# ~/.config/claude-rc/folders (one path per line, # comments, ~ allowed), so a
# session can be started there from the Claude app or claude.ai/code. A server
# for a folder that is no longer listed is stopped on the next check (60 s).
#
# Run by a launchd agent that `warden install` sets up; `warden rc start|stop PATH` and
# the Warden app edit the list and restart the agent so a change applies now.
#
# Remote Control wants a terminal, so each server runs in its own detached tmux
# server, rc-<folder name> (dots and spaces become dashes): watch one with
# `tmux -L rc-<name> attach`. The loop inside tmux restarts a server 30 s after
# it exits (it quits after ~10 minutes offline, e.g. while the Mac sleeps).
#
# Servers start with --no-create-session-in-dir: by default each pre-creates an
# idle session (~380 MB). Sessions start on demand instead.
#
# Remote Control asks to trust each folder and nobody is at the terminal, so
# this loop answers yes for the folders you listed.
#
# CLAUDE_RC_PERMISSION_MODE (warden's rc_permission_mode) sets the permission
# mode of the sessions servers start; empty = Claude Code's default.

set -uo pipefail

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export LANG="${LANG:-en_US.UTF-8}"

FOLDERS_FILE="${CLAUDE_RC_FOLDERS_FILE:-$HOME/.config/claude-rc/folders}"
PREFIX="${CLAUDE_RC_PREFIX:-mac}"
INTERVAL="${CLAUDE_RC_CHECK_INTERVAL:-60}"
SOCKETS="${TMUX_TMPDIR:-/tmp}/tmux-$(id -u)"
LOG="$HOME/Library/Logs/claude-remote-control.log"

log() { printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*" >>"$LOG"; }

mkdir -p "$(dirname "$LOG")"

if [ ! -f "$FOLDERS_FILE" ]; then
  mkdir -p "$(dirname "$FOLDERS_FILE")"
  {
    echo "# Folders that get a Claude Code Remote Control server (claude-rc-start.sh)."
    echo "# One path per line; ~ is your home folder. Edit here, with warden rc, or in the Warden app."
  } >"$FOLDERS_FILE"
fi

folders() {  # one absolute path per line
  sed -e 's/#.*//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e '/^$/d' -e "s|^~|$HOME|" "$FOLDERS_FILE"
}

tag_for() { local t=${1//./-}; printf '%s' "${t// /-}"; }  # tmux socket and session names can't contain dots

start() {  # folder path
  local path=$1 tag name server
  tag=$(tag_for "$(basename "$path")")
  name="$PREFIX-$tag"
  local mode=""
  [ -n "${CLAUDE_RC_PERMISSION_MODE:-}" ] && mode=" --permission-mode $(printf %q "$CLAUDE_RC_PERMISSION_MODE")"
  server="while true; do claude remote-control$mode --spawn same-dir --no-create-session-in-dir"
  server+=" --remote-control-session-name-prefix $(printf %q "$name") --name $(printf %q "$name"); sleep 30; done"
  if tmux -L "rc-$tag" new-session -d -s "rc-$tag" -x 200 -y 50 -c "$path" "$server" </dev/null; then
    log "started $name in $path"
  else
    log "could not start $name; retrying next check"
  fi
}

while true; do
  want=" "  # space-separated tags (bash 3.2 has no associative arrays)
  while IFS= read -r path <&3; do
    [ -d "$path" ] || continue
    tag=$(tag_for "$(basename "$path")")
    want+="$tag "
    if ! tmux -L "rc-$tag" has-session -t "rc-$tag" 2>/dev/null; then
      start "$path"
      sleep 2  # stagger, so login doesn't launch every server at once
    elif tmux -L "rc-$tag" capture-pane -p -J -t "rc-$tag" | grep -qF "Trust $path? [y/N]"; then
      tmux -L "rc-$tag" send-keys -t "rc-$tag" y Enter && log "trusted $path"
    fi
  done 3< <(folders)

  # Folders no longer listed (or deleted): stop their servers.
  for sock in "$SOCKETS"/rc-*; do
    [ -S "$sock" ] || continue
    tag=${sock##*/rc-}
    if [[ $want != *" $tag "* ]]; then
      tmux -S "$sock" kill-server 2>/dev/null && log "stopped $PREFIX-$tag (not in $FOLDERS_FILE)"
      rm -f "$sock"
    fi
  done

  sleep "$INTERVAL"
done
