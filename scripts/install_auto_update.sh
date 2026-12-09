#!/usr/bin/env bash
#
# install_auto_update.sh — make the server follow the GitHub repo.
#
# Run once, as root, on a server already set up with deploy_vps.sh:
#
#     sudo bash /opt/yukla-bot/scripts/install_auto_update.sh git@github.com:OWNER/REPO.git
#
# It
#   1. creates a read-only SSH "deploy key" in /var/lib/yukla-bot (prints the
#      public key: add it to the repo -> Settings -> Deploy keys, NO write
#      access) and pins GitHub's host key;
#   2. turns /opt/yukla-bot into a git checkout of the repo (keeps .env,
#      cookies.txt, data/, .venv/ — they are git-ignored);
#   3. installs yukla-bot-update.timer, which runs scripts/auto_update.sh
#      every minute: a `git push` reaches the bot about a minute later.
#
# Idempotent: re-running it is safe.

set -euo pipefail

REPO="${1:?usage: install_auto_update.sh git@github.com:OWNER/REPO.git}"
APP_DIR="${APP_DIR:-/opt/yukla-bot}"
RUN_USER="${RUN_USER:-botuser}"
BRANCH="${BRANCH:-main}"
STATE_DIR="/var/lib/yukla-bot"

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$EUID" -eq 0 ]] || die "run as root (sudo)"
[[ -f "$APP_DIR/bot.py" ]] || die "$APP_DIR is not the bot folder"
command -v git >/dev/null || apt-get install -y -qq git

# 1. Deploy key + GitHub host key ------------------------------------------- #
install -d -m 700 -o "$RUN_USER" -g "$RUN_USER" "$STATE_DIR"
if [[ ! -f "$STATE_DIR/deploy_key" ]]; then
    say "Creating the deploy key"
    runuser -u "$RUN_USER" -- ssh-keygen -q -t ed25519 -N "" -C "yukla-bot-deploy@$(hostname)" -f "$STATE_DIR/deploy_key"
fi
if [[ ! -s "$STATE_DIR/known_hosts" ]]; then
    # Pin github.com's published ED25519 host key (docs.github.com ->
    # "GitHub's SSH key fingerprints"), so the server never trusts an impostor.
    GITHUB_FP="SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"
    tmp_kh="$(mktemp)"
    ssh-keyscan -t ed25519 github.com 2>/dev/null > "$tmp_kh"
    fp="$(ssh-keygen -lf "$tmp_kh" | awk '{print $2}')"
    [[ "$fp" == "$GITHUB_FP" ]] || { rm -f "$tmp_kh"; die "github.com host key mismatch ($fp)"; }
    install -m 644 -o "$RUN_USER" -g "$RUN_USER" "$tmp_kh" "$STATE_DIR/known_hosts"
    rm -f "$tmp_kh"
fi
say "Deploy key (add to GitHub -> repo -> Settings -> Deploy keys, read-only):"
cat "$STATE_DIR/deploy_key.pub"

GIT_SSH="ssh -i $STATE_DIR/deploy_key -o IdentitiesOnly=yes -o UserKnownHostsFile=$STATE_DIR/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes"
git_() { runuser -u "$RUN_USER" -- env HOME="$STATE_DIR" GIT_SSH_COMMAND="$GIT_SSH" git -C "$APP_DIR" "$@"; }

if ! runuser -u "$RUN_USER" -- env HOME="$STATE_DIR" GIT_SSH_COMMAND="$GIT_SSH" git ls-remote -q "$REPO" "$BRANCH" >/dev/null 2>&1; then
    die "cannot read $REPO with the deploy key — add the key above to the repo, then re-run"
fi

# 2. Git checkout in place ---------------------------------------------------- #
say "Linking $APP_DIR to $REPO ($BRANCH)"
chown -R "$RUN_USER:$RUN_USER" "$APP_DIR"
if [[ ! -d "$APP_DIR/.git" ]]; then
    git_ init -q   # (no `-b`: Ubuntu 20.04 ships git 2.25)
    git_ symbolic-ref HEAD "refs/heads/$BRANCH"
    git_ remote add origin "$REPO"
else
    git_ remote set-url origin "$REPO"
fi
git_ config core.autocrlf false
git_ fetch -q origin "$BRANCH"
# Tracked files take the repo's version; untracked/ignored ones (.env,
# cookies.txt, data/, .venv/, downloads/) stay exactly as they are.
git_ reset -q --hard "origin/$BRANCH"
git_ branch -q --set-upstream-to="origin/$BRANCH" "$BRANCH" 2>/dev/null || true
echo "    now at $(git_ log -1 --format='%h %s')"

# 3. systemd timer ---------------------------------------------------------- #
say "Installing yukla-bot-update.timer (every minute)"
cat > /etc/systemd/system/yukla-bot-update.service <<EOF
[Unit]
Description=Yukla Bot: pull updates from GitHub
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash ${APP_DIR}/scripts/auto_update.sh
TimeoutStartSec=15min
EOF
cat > /etc/systemd/system/yukla-bot-update.timer <<'EOF'
[Unit]
Description=Yukla Bot: check GitHub for updates every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF
systemctl daemon-reload
systemctl enable --now yukla-bot-update.timer

say "Done. Useful commands"
cat <<EOF
    journalctl -u yukla-bot-update -f        # watch updates being applied
    systemctl list-timers yukla-bot-update   # next check
    systemctl disable --now yukla-bot-update.timer   # stop auto-updating
EOF
