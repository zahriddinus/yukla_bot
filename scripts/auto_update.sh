#!/usr/bin/env bash
#
# auto_update.sh — pull the newest code from GitHub and restart the bot.
#
# Run every minute by yukla-bot-update.timer (see install_auto_update.sh).
# Flow:
#   1. git fetch; nothing new -> exit quietly.
#   2. git reset --hard origin/main  (untracked files such as .env,
#      cookies.txt, data/, .venv/ are never touched).
#   3. requirements.txt changed -> pip install.
#   4. Syntax-check every .py file, then run the tests (tests/); on
#      failure roll back and stop.
#   5. Only docs changed (*.md, scripts/, .github/) -> no restart.
#   6. Restart yukla-bot and wait for "Run polling"; if the bot does not
#      come up, roll back to the previous commit and restart that.
#
# Everything is inside main() so bash reads the whole script before running
# it: this file may itself be replaced by the `git reset` below.

set -euo pipefail

main() {
    local APP_DIR="${APP_DIR:-/opt/yukla-bot}"
    local SERVICE="${SERVICE:-yukla-bot}"
    local RUN_USER="${RUN_USER:-botuser}"
    local BRANCH="${BRANCH:-main}"
    local STATE_DIR="${STATE_DIR:-/var/lib/yukla-bot}"
    local GIT_SSH="ssh -i $STATE_DIR/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=$STATE_DIR/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes"

    # setpriv (not runuser): no PAM "session opened/closed" lines in the
    # journal every minute. HOME: botuser has no home dir (ssh wants ~/.ssh).
    as_user() { setpriv --reuid="$RUN_USER" --regid="$RUN_USER" --init-groups env HOME="$STATE_DIR" "$@"; }
    git_() { as_user GIT_SSH_COMMAND="$GIT_SSH" git -C "$APP_DIR" "$@"; }
    log() { echo "[auto-update] $*"; }

    cd "$APP_DIR"
    # Shared with update_ytdlp.sh: never two restarts at once. Busy -> try
    # again next minute.
    exec 9>"$STATE_DIR/update.lock"
    flock -n 9 || return 0
    git_ fetch -q origin "$BRANCH"
    local old new
    old="$(git_ rev-parse HEAD)"
    new="$(git_ rev-parse "origin/$BRANCH")"
    [[ "$old" == "$new" ]] && return 0
    # A commit that already failed (tests / syntax / start) is not retried
    # every minute; the next push replaces it.
    if [[ -f "$STATE_DIR/failed_commit" && "$(cat "$STATE_DIR/failed_commit")" == "$new" ]]; then
        return 0
    fi

    local changed
    changed="$(git_ diff --name-only "$old" "$new")"
    log "update ${old:0:7} -> ${new:0:7}: $(git_ log -1 --format=%s "$new")"
    log "changed: $(echo "$changed" | tr '\n' ' ')"

    # rollback MESSAGE [restart]: back to the old commit; restart the bot only
    # if it was already restarted onto the bad code.
    rollback() {
        log "ROLLBACK to ${old:0:7}: $1"
        git_ reset -q --hard "$old"
        echo "$new" > "$STATE_DIR/failed_commit"
        if echo "$changed" | grep -qx "requirements.txt"; then
            "$APP_DIR/.venv/bin/python" -m pip install -q -r "$APP_DIR/requirements.txt" || true
        fi
        if [[ "${2:-}" == "restart" ]]; then
            systemctl restart "$SERVICE"
        fi
    }

    git_ reset -q --hard "$new"

    if echo "$changed" | grep -qx "requirements.txt"; then
        log "requirements.txt changed -> pip install"
        if ! "$APP_DIR/.venv/bin/python" -m pip install -q -r requirements.txt; then
            rollback "pip install failed"; return 1
        fi
    fi

    if ! as_user "$APP_DIR/.venv/bin/python" -m compileall -q \
            bot.py config.py handlers services database middlewares keyboards utils >/dev/null; then
        rollback "syntax error in the new code"; return 1
    fi

    # Automated tests (tests/, pure logic, ~10 s): a failing test never
    # reaches the running bot.
    if [[ -d tests ]] && as_user "$APP_DIR/.venv/bin/python" -c "import pytest" 2>/dev/null; then
        local test_out
        if ! test_out="$(as_user timeout 300 "$APP_DIR/.venv/bin/python" -m pytest -q -x \
                -p no:cacheprovider tests 2>&1)"; then
            echo "$test_out" | tail -25
            rollback "tests failed"; return 1
        fi
        log "tests: $(echo "$test_out" | tail -1)"
    fi

    # Docs / helper scripts / tests only -> the running bot is unaffected.
    if [[ -z "$changed" ]] || ! echo "$changed" | grep -qvE '(\.md$|^scripts/|^tests/|^\.github/|^\.gitignore$|^\.gitattributes$|^\.dockerignore$|^Dockerfile$)'; then
        log "only docs/scripts changed -> no restart"
        return 0
    fi

    log "restarting $SERVICE"
    local since
    since="$(date '+%Y-%m-%d %H:%M:%S')"
    systemctl restart "$SERVICE"
    for _ in $(seq 1 36); do   # up to 3 minutes (the first start compiles .pyc)
        sleep 5
        if journalctl -u "$SERVICE" --since "$since" -o cat | grep -q "Run polling"; then
            log "OK: ${new:0:7} is running"
            return 0
        fi
    done
    rollback "bot did not start with ${new:0:7}" restart
    return 1
}

main "$@"
exit $?
