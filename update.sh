#!/usr/bin/env bash
# Update MiniSocial without taking the site down.
#
#   ./update.sh setup       one time: install the services and start MiniSocial
#   ./update.sh             pull the latest code from GitHub and switch to it
#   ./update.sh --no-pull   switch to the code already in this folder
#                           (after editing it, or after `git checkout` to go back)
#   ./update.sh status      show which copy is running
#   ./update.sh stop|start  stop the site (e.g. to restore a backup), start it again
#
# How it works: there are two services, minisocial@blue and minisocial@green, that
# run the same folder on the same port. An update starts the one that isn't running,
# waits until it says it's ready, then stops the old one, which finishes the requests
# it's in the middle of first. Visitors don't see a gap.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DIR=$(pwd)
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="minisocial"

say()  { printf '%s\n' "$*"; }
fail() { printf 'update.sh: %s\n' "$*" >&2; exit 1; }

load_settings() {
    # The same settings the service uses, so `server.py backup` writes to the right place.
    if [ -f minisocial.env ]; then set -a; . ./minisocial.env; set +a; fi
}

running() {
    for c in blue green; do
        if systemctl --user is-active --quiet "$UNIT@$c"; then echo "$c"; return; fi
    done
}

setup() {
    case "$DIR" in *[[:space:]]*) fail "move MiniSocial to a folder whose path has no spaces first";; esac
    local py; py=$(command -v python3) || fail "python3 not found"
    mkdir -p "$UNIT_DIR"

    # Carry settings over from the older single service in HOSTING.md, if there is one.
    local old="$UNIT_DIR/$UNIT.service"
    if [ ! -f minisocial.env ]; then
        {
            echo "# MiniSocial settings, read by the minisocial@ services and by update.sh."
            echo "# One NAME=value per line. Run ./update.sh --no-pull after changing them."
            if [ -f "$old" ]; then
                sed -n 's/^Environment=//p' "$old" | tr -d '"'
            else
                echo "# TRUST_PROXY=1"
                echo "# BACKUP_DIR=$HOME/minisocial-backups"
            fi
        } > minisocial.env
        say "Wrote minisocial.env (your settings live here now)."
    fi

    cat > "$UNIT_DIR/$UNIT@.service" <<EOF
[Unit]
Description=MiniSocial (%i)
After=network-online.target

[Service]
Type=notify
WorkingDirectory=$DIR
EnvironmentFile=-$DIR/minisocial.env
Environment=REUSE_PORT=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$py $DIR/server.py
Restart=on-failure
TimeoutStartSec=60
TimeoutStopSec=90

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload

    if systemctl --user is-active --quiet "$UNIT.service" || systemctl --user is-enabled --quiet "$UNIT.service" 2>/dev/null; then
        say "Replacing the old minisocial service (the site is down for about a second, this once)..."
        systemctl --user disable --now "$UNIT.service"
        rm -f "$old"
        systemctl --user daemon-reload
    fi

    if [ -n "$(running)" ]; then
        say "Already set up: minisocial@$(running) is running."
    else
        systemctl --user enable --now "$UNIT@blue"
        say "MiniSocial is running as minisocial@blue."
    fi
    say "From now on, update with: ./update.sh"
}

switch() {
    local pull=$1 old new before after
    old=$(running)
    [ -n "$old" ] || fail "MiniSocial isn't running as minisocial@blue or @green. Run ./update.sh setup first."
    if [ "$old" = blue ]; then new=green; else new=blue; fi

    before=$(git rev-parse --short HEAD)
    if [ "$pull" = yes ]; then
        git pull --ff-only --quiet || fail "git pull failed (see above). Nothing was changed; the site is still running."
        after=$(git rev-parse --short HEAD)
        if [ "$before" = "$after" ]; then say "Already up to date."; return; fi
        say "Updated $before -> $after:"
        git log --oneline "$before..$after" | sed 's/^/  /'
    fi

    # If the new code won't run, put the folder back to what's running, so a reboot
    # or crash restart doesn't pick up the broken version.
    give_up() {
        if [ "$pull" = yes ]; then
            git reset --quiet --keep "$before" && say "Put the code back to $before."
        else
            say "The code in this folder still has the problem: fix it or 'git checkout' the old version."
        fi
        fail "$1 $old is still serving the old version."
    }

    # Catch typos before touching the running site.
    python3 -c 'import ast; ast.parse(open("server.py").read(), "server.py")' \
        || give_up "server.py has an error (see above)."

    load_settings
    say "Backing up first..."
    python3 server.py backup

    say "Starting the new version as $new..."
    if ! systemctl --user start "$UNIT@$new"; then
        journalctl --user -u "$UNIT@$new" -n 25 --no-pager >&2 || true
        systemctl --user reset-failed "$UNIT@$new" 2>/dev/null || true
        give_up "the new version didn't start (log above)."
    fi

    systemctl --user enable --quiet "$UNIT@$new"
    systemctl --user disable --quiet "$UNIT@$old"
    say "Stopping $old (it finishes requests in progress first)..."
    systemctl --user stop "$UNIT@$old"

    say "Done: running $(git rev-parse --short HEAD) as $new."
    if [ "$pull" = yes ]; then
        say "To go back:  git checkout $before && ./update.sh --no-pull"
        say "  (then 'git checkout main' before the next ./update.sh)"
    fi
}

start_site() {
    [ -z "$(running)" ] || { say "Already running as $(running)."; return; }
    local c=blue
    if systemctl --user is-enabled --quiet "$UNIT@green" 2>/dev/null; then c=green; fi
    systemctl --user start "$UNIT@$c" && say "Started as $c."
}

stop_site() {
    systemctl --user stop "$UNIT@blue" "$UNIT@green" && say "Stopped."
}

case "${1:-}" in
    setup)      setup ;;
    "")         switch yes ;;
    --no-pull)  switch no ;;
    start)      start_site ;;
    stop)       stop_site ;;
    status)     c=$(running); if [ -n "$c" ]; then systemctl --user status "$UNIT@$c" --no-pager; else say "Not running."; fi ;;
    *)          sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
