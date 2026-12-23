#!/usr/bin/env bash
#
# deploy_vps.sh — set up the Yukla Telegram bot on a Linux VPS
# (Oracle Cloud Always Free, Ubuntu / Debian).
#
# Run from the project root, as root:
#
#     sudo ./scripts/deploy_vps.sh
#
# Everything below is idempotent — re-running it is safe (it will not
# recreate the database role, will not duplicate DATABASE_URL, and will not
# reinstall packages unnecessarily).
#
# Optional overrides (env vars):
#     APP_DIR=/opt/yukla-bot DB_NAME=yukla DB_USER=yukla DB_PASS=secret \
#         sudo -E ./scripts/deploy_vps.sh
#
#     # Install everything but leave the bot stopped (server migration):
#     sudo NO_START=1 bash ./scripts/deploy_vps.sh
#
#     # Ubuntu 20.04 ships Python 3.8; point PYTHON at 3.10+ for the venv:
#     sudo PYTHON=/opt/python/cpython-3.12.16-linux-x86_64-gnu/bin/python3.12 \
#         bash ./scripts/deploy_vps.sh

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/yukla-bot}"
DB_NAME="${DB_NAME:-yukla}"
DB_USER="${DB_USER:-yukla}"
DB_PASS="${DB_PASS:-}"
SERVICE="yukla-bot"
RUN_USER="botuser"
PYTHON="${PYTHON:-python3}"   # Python 3.10+ used for the virtualenv
NO_START="${NO_START:-0}"     # 1 = install + enable, but do not start the bot
                              # (server migration: the old server still polls)

say()  { printf '\n==> %s\n' "$*"; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ "$EUID" -eq 0 ]] || die "Run as root:  sudo ./scripts/deploy_vps.sh"
command -v apt-get >/dev/null 2>&1 \
    || die "Ubuntu/Debian only. Pick the Ubuntu image when creating your Oracle Cloud instance."

say "Checking the project at $APP_DIR"
cd "$APP_DIR" || die "$APP_DIR not found — copy the project there first."
[[ -f bot.py ]]      || die "bot.py not found — is $APP_DIR really the project root?"
[[ -f .env ]]        || die ".env not found — run:  cp .env.example .env  and fill it in."

# SQLite mode: DATABASE_URL=sqlite+aiosqlite:///... in .env -> no PostgreSQL at all.
USE_SQLITE=0
if grep -qE '^DATABASE_URL=sqlite\+aiosqlite://' .env; then
    USE_SQLITE=1
fi

# --------------------------------------------------------------------------- #
# 1. System packages
# --------------------------------------------------------------------------- #
PKGS=(ffmpeg curl unzip)
# The system python is only needed when no newer PYTHON was given. Skipping
# python3-pip also avoids its build-essential/gcc recommends (~150 MB).
[[ "$PYTHON" == "python3" ]] && PKGS+=(python3 python3-venv)
[[ "$USE_SQLITE" -eq 1 ]] || PKGS+=(postgresql)
say "Installing system packages (${PKGS[*]})"
export DEBIAN_FRONTEND=noninteractive
# APT_MIRROR=http://ftp.fau.de/ubuntu uses that mirror for THIS install only
# (a temporary source list; /etc/apt/sources.list is left untouched). Useful
# when the cloud's default mirror is broken or slow (Oracle's returned 503).
APT_OPTS=()
if [[ -n "${APT_MIRROR:-}" ]]; then
    codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
    APT_LIST="$(mktemp)"
    for pocket in "" -updates -security; do
        echo "deb ${APT_MIRROR%/} ${codename}${pocket} main universe" >> "$APT_LIST"
    done
    APT_OPTS=(-o "Dir::Etc::sourcelist=$APT_LIST" -o "Dir::Etc::sourceparts=-")
    say "Using apt mirror $APT_MIRROR"
fi
apt-get "${APT_OPTS[@]}" update -y -qq
apt-get "${APT_OPTS[@]}" install -y -qq --no-install-recommends "${PKGS[@]}"

# deno — JavaScript runtime yt-dlp needs for YouTube's "n challenge".
# Without it YouTube downloads fail with "Requested format is not available".
# Installed system-wide into /usr/local/bin so the service user finds it.
if command -v deno >/dev/null 2>&1; then
    say "deno already installed: $(deno --version | head -n 1)"
else
    say "Installing deno (YouTube n-challenge solver runtime)"
    if curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- -y >/dev/null; then
        say "deno installed: $(/usr/local/bin/deno --version | head -n 1)"
    else
        printf 'WARNING: deno install failed — YouTube downloads will not work.\n' >&2
        printf '         Install deno or Node.js 20+ manually (see JS_RUNTIMES in .env).\n' >&2
    fi
fi

# --------------------------------------------------------------------------- #
# 2. Database — provision a local PostgreSQL unless .env already points away
# --------------------------------------------------------------------------- #
DB_URL=""
if [[ "$USE_SQLITE" -eq 1 ]]; then
    say "DATABASE_URL uses SQLite (data/) — skipping PostgreSQL"
elif grep -qE '^DATABASE_URL=postgresql\+asyncpg://' .env; then
    DB_URL="$(grep -E '^DATABASE_URL=postgresql\+asyncpg://' .env | head -n 1 | cut -d= -f2-)"
    say "DATABASE_URL already points at PostgreSQL — skipping local provisioning"
    systemctl enable --now postgresql >/dev/null 2>&1 || true
else
    say "Provisioning a local PostgreSQL database"
    systemctl enable --now postgresql

    if [[ -z "$DB_PASS" ]]; then
        DB_PASS="$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    fi

    if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='${DB_USER}'" | grep -q 1; then
        sudo -u postgres psql -v ON_ERROR_STOP=1 \
            -c "CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}'"
        say "Created database role '${DB_USER}'"
    fi
    # Always sync the password with what we are about to write into .env
    sudo -u postgres psql -v ON_ERROR_STOP=1 \
        -c "ALTER ROLE ${DB_USER} WITH PASSWORD '${DB_PASS}'"

    if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
        sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"
        say "Created database '${DB_NAME}'"
    fi

    # Loopback only — never exposed to the internet.
    DB_URL="postgresql+asyncpg://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}"

    say "Writing DATABASE_URL into .env"
    tmp="$(mktemp)"
    grep -vE '^DATABASE_URL=' .env > "$tmp" || true
    printf 'DATABASE_URL=%s\n' "$DB_URL" >> "$tmp"
    mv "$tmp" .env
fi

# --------------------------------------------------------------------------- #
# 3. Preflight — a stale BOT_API_URL would break startup on a fresh server
# --------------------------------------------------------------------------- #
bot_api_url="$(grep -E '^BOT_API_URL=' .env | tail -n 1 | cut -d= -f2- || true)"
if [[ -n "${bot_api_url}" ]]; then
    say "BOT_API_URL is set to '${bot_api_url}'"
    if command -v curl >/dev/null 2>&1 \
        && ! curl -s -o /dev/null --max-time 3 "${bot_api_url%/}/"; then
        printf '    WARNING: nothing is listening on %s.\n' "$bot_api_url"
        printf '    The bot will fail to start unless you either run telegram-bot-api\n'
        printf '    on this server or remove BOT_API_URL from .env.\n'
    else
        printf '    OK: a local Bot API server answered.\n'
    fi
fi

# --------------------------------------------------------------------------- #
# 4. Python environment
# --------------------------------------------------------------------------- #
say "Python virtualenv + dependencies ($PYTHON)"
# yt-dlp (and so the bot) needs Python 3.10+. Ubuntu 20.04 ships 3.8: point
# PYTHON at a newer interpreter, e.g. PYTHON=/opt/python/.../bin/python3.12
if ! "$PYTHON" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"; then
    die "$PYTHON is $("$PYTHON" --version 2>&1) — Python 3.10+ is required. Set PYTHON=/path/to/python3.12"
fi
if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"; then
    rm -rf .venv
    "$PYTHON" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -r requirements.txt -q

# --------------------------------------------------------------------------- #
# 5. Verify the database round-trip before starting the bot
# --------------------------------------------------------------------------- #
say "Verifying the database (scripts/test_db.py)"
if ! .venv/bin/python scripts/test_db.py; then
    die "Database verification failed — check DATABASE_URL in .env and see above."
fi

# --------------------------------------------------------------------------- #
# 6. Unprivileged service user + writable dirs
# --------------------------------------------------------------------------- #
say "Creating the service user '${RUN_USER}'"
if ! id -u "$RUN_USER" >/dev/null 2>&1; then
    useradd -r -s /usr/sbin/nologin "$RUN_USER"
fi
mkdir -p "$APP_DIR/downloads" "$APP_DIR/data"
chown -R "$RUN_USER:$RUN_USER" "$APP_DIR"

# --------------------------------------------------------------------------- #
# 7. systemd unit
# --------------------------------------------------------------------------- #
say "Installing the systemd service '${SERVICE}'"
cat > "/etc/systemd/system/${SERVICE}.service" <<EOF
[Unit]
Description=Yukla Telegram Bot
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
# The "-" prefix means "do not fail if the file is missing"; bot.py also
# reads .env itself via python-dotenv, so this is belt-and-braces.
EnvironmentFile=-${APP_DIR}/.env
ExecStart=${APP_DIR}/.venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
if [[ "$NO_START" == "1" ]]; then
    systemctl enable "$SERVICE"
    say "NO_START=1: ${SERVICE} is installed and enabled but NOT started"
    exit 0
fi
systemctl enable --now "$SERVICE"

say "Waiting for the bot to come up"
sleep 4
if systemctl is-active --quiet "$SERVICE"; then
    printf 'OK: %s is active\n' "$SERVICE"
else
    printf 'FAILED: %s did not start. Last log lines:\n' "$SERVICE"
    journalctl -u "$SERVICE" -n 30 --no-pager || true
    exit 1
fi

say "Useful commands"
cat <<EOF
    systemctl status ${SERVICE}
    journalctl -u ${SERVICE} -f        # follow the log
    systemctl restart ${SERVICE}       # after a code update
EOF
