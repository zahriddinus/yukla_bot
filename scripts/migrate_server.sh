#!/usr/bin/env bash
#
# migrate_server.sh — move the bot from one VPS to another (e.g. the Oracle
# x86 E2.1.Micro to an Ampere A1.Flex ARM instance). Run it on YOUR computer
# (Git Bash / Linux / macOS), it drives both servers over SSH:
#
#     NEW=ubuntu@NEW_IP bash scripts/migrate_server.sh prepare   # no downtime
#     NEW=ubuntu@NEW_IP bash scripts/migrate_server.sh cutover   # ~1 min downtime
#     NEW=ubuntu@NEW_IP bash scripts/migrate_server.sh rollback  # if needed
#
#   prepare   copies code, .env, cookies, the deploy key and the WARP account
#             to NEW, installs everything there (NO_START=1) and measures
#             YouTube speed. The old bot keeps serving users.
#   cutover   stops the bot + auto-update on OLD, copies the latest data/
#             (database, backups) and cookies.txt, starts the bot on NEW,
#             waits for "Run polling", then enables auto-update on NEW.
#             If NEW does not come up, OLD is started again automatically.
#   rollback  stops NEW, copies its data/ back to OLD and starts OLD.
#
# Nothing is deleted on OLD: its files stay as a fallback. Other services on
# OLD (e.g. tezkorelchi) are never touched.
#
# Env:
#   NEW        ubuntu@<new ip>                         (required)
#   OLD        ubuntu@130.61.249.216                   (default)
#   OLD_KEY    ~/.ssh/oracle_tezkorelchi               (default)
#   NEW_KEY    same as OLD_KEY                         (default)
#   REPO       git@github.com:zahriddinus/yukla_bot.git (default)
#   APT_MIRROR e.g. http://ftp.fau.de/ubuntu if the cloud mirror is broken

set -euo pipefail

ACTION="${1:-}"
OLD="${OLD:-ubuntu@130.61.249.216}"
OLD_KEY="${OLD_KEY:-$HOME/.ssh/oracle_tezkorelchi}"
NEW="${NEW:-}"
NEW_KEY="${NEW_KEY:-$OLD_KEY}"
REPO="${REPO:-git@github.com:zahriddinus/yukla_bot.git}"
APP=/opt/yukla-bot
STATE=/var/lib/yukla-bot

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$ACTION" =~ ^(prepare|cutover|rollback)$ ]] \
    || die "usage: NEW=ubuntu@IP bash $0 prepare|cutover|rollback"
[[ -n "$NEW" ]] || die "set NEW=ubuntu@<new server ip>"
[[ -f "$OLD_KEY" ]] || die "OLD_KEY not found: $OLD_KEY"
[[ -f "$NEW_KEY" ]] || die "NEW_KEY not found: $NEW_KEY"

SSH_OPTS=(-o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15)
old() { ssh -i "$OLD_KEY" "${SSH_OPTS[@]}" "$OLD" "$@"; }
new() { ssh -i "$NEW_KEY" "${SSH_OPTS[@]}" -o StrictHostKeyChecking=accept-new "$NEW" "$@"; }

# Stream a directory from one server to the other through this computer
# (the servers do not need to reach each other). $1/$2 = old|new.
copy_tree() {
    local from="$1" to="$2" parent="$3" name="$4"; shift 4
    local extra=""; (($#)) && extra="$(printf '%q ' "$@")"   # quote globs for the remote shell
    "$from" "sudo tar -C '$parent' $extra-czf - '$name'" | "$to" "sudo tar -C '$parent' -xzf -"
}

wait_polling() {  # $1 = old|new, $2 = since (journalctl time)
    local host="$1" since="$2"
    for _ in $(seq 1 45); do
        if "$host" "sudo journalctl -u yukla-bot --since '$since' -o cat | grep -q 'Run polling'"; then
            return 0
        fi
        sleep 4
    done
    return 1
}

preflight() {
    say "Preflight"
    old true || die "cannot SSH to OLD ($OLD)"
    new true || die "cannot SSH to NEW ($NEW) — did you add the SSH key when creating it?"
    printf '    OLD: %s\n' "$(old 'echo "$(uname -m), $(. /etc/os-release; echo $PRETTY_NAME), bot=$(systemctl is-active yukla-bot)"')"
    printf '    NEW: %s\n' "$(new 'echo "$(uname -m), $(. /etc/os-release; echo $PRETTY_NAME), $(nproc) CPU, $(free -m | awk "/Mem/{print \$2}") MB RAM"')"
}

prepare() {
    preflight
    if new "systemctl is-active --quiet yukla-bot"; then
        die "yukla-bot is already RUNNING on NEW — run 'cutover' or stop it first"
    fi

    say "Service user on NEW (before copying, so file owners map correctly)"
    new "id -u botuser >/dev/null 2>&1 || sudo useradd -r -s /usr/sbin/nologin botuser"

    say "Copying $APP (code, .git, .env, cookies.txt) OLD -> NEW"
    copy_tree old new /opt yukla-bot \
        --exclude=yukla-bot/.venv "--exclude=yukla-bot/downloads/*" "--exclude=yukla-bot/logs/*" \
        "--exclude=yukla-bot/data/*" "--exclude=*/__pycache__"
    new "sudo mkdir -p $APP/data $APP/downloads $APP/logs && sudo chown -R botuser:botuser $APP"

    say "Copying $STATE (deploy key, GitHub host key, WARP account) OLD -> NEW"
    copy_tree old new /var/lib yukla-bot
    new "sudo chown -R botuser:botuser $STATE && sudo chmod 700 $STATE"

    say "Installing the bot on NEW (NO_START=1: OLD keeps serving users)"
    new "cd $APP && sudo NO_START=1 APT_MIRROR='${APT_MIRROR:-}' bash scripts/deploy_vps.sh"
    # deploy_vps.sh's DB self-test may leave a fresh empty database; the real
    # one arrives at cutover.

    if new "grep -q '^YOUTUBE_PROXY=socks5' $APP/.env"; then
        say "WARP proxy on NEW (reuses the copied WARP account)"
        new "cd $APP && sudo bash scripts/setup_warp.sh"
    fi

    say "YouTube speed on NEW (the reason for moving)"
    new "cd $APP && proxy=\$(sudo grep -E '^YOUTUBE_PROXY=' .env | cut -d= -f2-); \
         for v in hDOkcKL53bo t9mMLkeTfRM; do \
           s=\$(date +%s%N); \
           r=\$(sudo -u botuser timeout 120 .venv/bin/yt-dlp --cookies cookies.txt \${proxy:+--proxy \$proxy} \
                 --cache-dir $APP/data/ytdlp-cache --no-warnings -s --print format_id \
                 https://www.youtube.com/watch?v=\$v 2>&1 | tail -1); \
           printf '    %s: %s ms -> %s\n' \$v \$(( (\$(date +%s%N) - s) / 1000000 )) \"\$r\"; \
         done"

    say "NEW is ready. Next:  NEW=$NEW bash $0 cutover"
}

cutover() {
    preflight
    say "Stopping the bot and auto-update on OLD (files stay as a fallback)"
    old "sudo systemctl disable --now yukla-bot-update.timer >/dev/null 2>&1 || true; \
         sudo systemctl stop yukla-bot; sudo systemctl disable yukla-bot >/dev/null 2>&1; \
         sudo systemctl disable --now yukla-warp >/dev/null 2>&1 || true"

    say "Copying the latest data/ and cookies.txt OLD -> NEW"
    new "sudo rm -rf $APP/data"
    copy_tree old new $APP data
    old "sudo tar -C $APP -czf - cookies.txt" | new "sudo tar -C $APP -xzf -"
    new "sudo chown -R botuser:botuser $APP/data $APP/cookies.txt && sudo chmod 600 $APP/cookies.txt"
    new "sudo -u botuser $APP/.venv/bin/python -c \"import sqlite3; c=sqlite3.connect('file:$APP/data/bot.db?mode=ro', uri=True); \
         print('    users:', c.execute('select count(*) from users').fetchone()[0], '| integrity:', c.execute('pragma integrity_check').fetchone()[0])\""

    say "Starting the bot on NEW"
    since="$(new 'date "+%Y-%m-%d %H:%M:%S"')"
    new "sudo systemctl enable --now yukla-bot"
    if ! wait_polling new "$since"; then
        printf '\nNEW did not reach "Run polling". Last log lines:\n' >&2
        new "sudo journalctl -u yukla-bot -n 25 --no-pager" >&2 || true
        say "AUTO-ROLLBACK: starting OLD again"
        new "sudo systemctl disable --now yukla-bot" || true
        old "sudo systemctl enable --now yukla-warp >/dev/null 2>&1 || true; \
             sudo systemctl enable --now yukla-bot yukla-bot-update.timer"
        die "cutover failed; OLD is serving users again"
    fi
    printf '    OK: bot is polling on NEW\n'

    say "Auto-update from GitHub on NEW"
    new "sudo bash $APP/scripts/install_auto_update.sh '$REPO'"

    say "Done"
    new "echo \"    bot: \$(systemctl is-active yukla-bot) | warp: \$(systemctl is-active yukla-warp 2>/dev/null) | update-timer: \$(systemctl is-active yukla-bot-update.timer)\""
    printf '    OLD keeps its files; after a week of stable work you can remove\n'
    printf '    /opt/yukla-bot there. Remember to update the server IP in your notes.\n'
}

rollback() {
    preflight
    say "Stopping the bot on NEW"
    new "sudo systemctl disable --now yukla-bot-update.timer >/dev/null 2>&1 || true; \
         sudo systemctl disable --now yukla-bot"
    say "Copying NEW's data/ (it is newer) and cookies.txt back to OLD"
    old "sudo rm -rf $APP/data.rollback-prev && sudo mv $APP/data $APP/data.rollback-prev"
    copy_tree new old $APP data
    new "sudo tar -C $APP -czf - cookies.txt" | old "sudo tar -C $APP -xzf -"
    old "sudo chown -R botuser:botuser $APP/data $APP/cookies.txt"
    say "Starting OLD"
    since="$(old 'date "+%Y-%m-%d %H:%M:%S"')"
    old "sudo systemctl enable --now yukla-warp >/dev/null 2>&1 || true; \
         sudo systemctl enable --now yukla-bot yukla-bot-update.timer"
    wait_polling old "$since" && printf '    OK: OLD is polling again\n' || die "OLD did not start — check journalctl -u yukla-bot"
}

"$ACTION"
