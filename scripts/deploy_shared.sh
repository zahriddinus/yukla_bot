#!/usr/bin/env bash
#
# deploy_shared.sh — set up the Yukla Telegram bot on a non-root shared host
# with SSH that can run a long-lived Python process (e.g. xuss.us).
#
# Run from the project root, as your normal user (NOT root, no sudo):
#
#     bash scripts/deploy_shared.sh
#
# Unlike scripts/deploy_vps.sh, this does NOT touch apt, systemd or any
# system-wide config (a jailed shared host has none of those). Everything
# stays inside the project folder: .venv, bin/ (static ffmpeg), downloads/,
# data/.
#
# When it finishes, start the bot with:
#
#     bash scripts/run_bot.sh
#
# or paste that exact command into your hosting panel's "run" / "startup" /
# "service" field for 24/7 operation.
#
# Optional overrides (env vars):
#     RID=1 bash scripts/deploy_shared.sh   # force re-download of ffmpeg

set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BIN_DIR="$APP_DIR/bin"
RUN_SCRIPT="$APP_DIR/scripts/run_bot.sh"

say()  { printf '\n==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    warn "You are running as root. On shared hosting you should be a normal user."
    warn "If this is a real VPS, use scripts/deploy_vps.sh instead."
fi

cd "$APP_DIR"

[[ -f bot.py ]] || die "bot.py not found — run this from the project root."
[[ -f .env ]]   || die ".env not found — run:  cp .env.example .env  and fill in BOT_TOKEN / ADMIN_ID."

# --------------------------------------------------------------------------- #
# 1. Python environment
# --------------------------------------------------------------------------- #
PY="$(command -v python3 || command -v python || true)"
[[ -n "$PY" ]] || die "python3 not found on this host — ask your provider."
say "Python: $("$PY" --version 2>&1)"

if [[ ! -d .venv ]]; then
    say "Creating the virtualenv (.venv)"
    "$PY" -m venv .venv
fi
VENV_PY="$APP_DIR/.venv/bin/python"

say "Installing dependencies (this can take a minute)"
"$VENV_PY" -m pip install --upgrade pip -q
"$VENV_PY" -m pip install -r requirements.txt -q

# --------------------------------------------------------------------------- #
# 2. ffmpeg — reuse an existing one, else fetch a static build into ./bin
# --------------------------------------------------------------------------- #
say "Checking for ffmpeg"
FFMPEG_OK=0

if command -v ffmpeg >/dev/null 2>&1; then
    printf '    ffmpeg already in PATH: %s\n' "$(command -v ffmpeg)"
    FFMPEG_OK=1
fi

if [[ "$FFMPEG_OK" -eq 0 && -z "${RID:-}" ]]; then
    loc="$(grep -E '^FFMPEG_LOCATION=' .env 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
    if [[ -n "$loc" ]] && { [[ -x "$loc" ]] || [[ -x "$loc/ffmpeg" ]]; }; then
        printf '    ffmpeg found via FFMPEG_LOCATION: %s\n' "$loc"
        FFMPEG_OK=1
    fi
fi

if [[ "$FFMPEG_OK" -eq 0 ]]; then
    say "ffmpeg not found — downloading a static build into ./bin"
    mkdir -p "$BIN_DIR"
    case "$(uname -m)" in
        x86_64|amd64)  ARCH=amd64 ;;
        aarch64|arm64) ARCH=arm64 ;;
        armv7l|armhf)  ARCH=armhf ;;
        *)             ARCH="" ;;
    esac
    if [[ -z "$ARCH" ]]; then
        warn "Unknown CPU architecture '$(uname -m)' — cannot auto-download ffmpeg."
    else
        url="https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-${ARCH}-static.tar.xz"
        tmp="$(mktemp -d)"
        if command -v curl >/dev/null 2>&1 \
            && curl -fsSL --max-time 120 "$url" -o "$tmp/ffmpeg.tar.xz" 2>/dev/null; then
            tar -xJf "$tmp/ffmpeg.tar.xz" -C "$tmp" 2>/dev/null \
                || tar -xf "$tmp/ffmpeg.tar.xz" -C "$tmp" 2>/dev/null || true
            inner="$(find "$tmp" -maxdepth 1 -type d -name 'ffmpeg-*-static' | head -n 1)"
            if [[ -n "$inner" && -f "$inner/ffmpeg" ]]; then
                cp "$inner/ffmpeg" "$inner/ffprobe" "$BIN_DIR/" 2>/dev/null || true
                chmod +x "$BIN_DIR/ffmpeg" "$BIN_DIR/ffprobe" 2>/dev/null || true
                printf '    Installed %s/{ffmpeg,ffprobe}\n' "$BIN_DIR"
                FFMPEG_OK=1
            fi
        fi
        rm -rf "$tmp"
    fi
    if [[ "$FFMPEG_OK" -eq 0 ]]; then
        warn "Could not install ffmpeg automatically."
        warn "Ask your host whether ffmpeg is available, or upload static"
        warn "'ffmpeg' + 'ffprobe' binaries into $BIN_DIR (chmod +x)."
    fi
fi

# --------------------------------------------------------------------------- #
# 2b. deno — JavaScript runtime yt-dlp needs for YouTube's "n challenge".
#     Without it YouTube downloads fail ("Requested format is not available").
#     Installed into ./bin (no root needed); run_bot.sh puts ./bin on PATH.
# --------------------------------------------------------------------------- #
say "Checking for a JavaScript runtime (deno / node)"
if command -v deno >/dev/null 2>&1 || [[ -x "$BIN_DIR/deno" ]]; then
    printf '    deno already available\n'
elif command -v node >/dev/null 2>&1; then
    printf '    node found: %s (yt-dlp will use it; needs Node.js 20+)\n' "$(node --version)"
else
    case "$(uname -m)" in
        x86_64|amd64)  DENO_TARGET=x86_64-unknown-linux-gnu ;;
        aarch64|arm64) DENO_TARGET=aarch64-unknown-linux-gnu ;;
        *)             DENO_TARGET="" ;;
    esac
    if [[ -z "$DENO_TARGET" ]]; then
        warn "Unknown CPU architecture '$(uname -m)' — install deno manually."
    else
        say "Downloading deno into ./bin"
        mkdir -p "$BIN_DIR"
        tmp="$(mktemp -d)"
        url="https://github.com/denoland/deno/releases/latest/download/deno-${DENO_TARGET}.zip"
        if command -v curl >/dev/null 2>&1 \
            && curl -fsSL --max-time 180 "$url" -o "$tmp/deno.zip" \
            && "$VENV_PY" -m zipfile -e "$tmp/deno.zip" "$BIN_DIR/"; then
            chmod +x "$BIN_DIR/deno"
            printf '    Installed %s/deno\n' "$BIN_DIR"
        else
            warn "Could not install deno — YouTube downloads will not work."
            warn "Upload a 'deno' binary into $BIN_DIR (chmod +x) or install Node.js 20+."
        fi
        rm -rf "$tmp"
    fi
fi

# --------------------------------------------------------------------------- #
# 3. Reconcile FFMPEG_LOCATION — a stale Windows path in .env breaks the bot
#    on Linux even when ffmpeg is on PATH (effects.py trusts the path blindly).
# --------------------------------------------------------------------------- #
say "Reconciling FFMPEG_LOCATION in .env"
loc="$(grep -E '^FFMPEG_LOCATION=' .env 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
loc_valid=0
if [[ -n "$loc" ]] && { [[ -x "$loc" ]] || [[ -x "$loc/ffmpeg" ]]; }; then
    loc_valid=1
fi

if [[ "$loc_valid" -eq 0 ]]; then
    newloc=""
    if [[ -x "$BIN_DIR/ffmpeg" ]]; then
        newloc="$BIN_DIR"
    fi
    tmp="$(mktemp)"
    grep -vE '^FFMPEG_LOCATION=' .env > "$tmp" || true
    printf 'FFMPEG_LOCATION=%s\n' "$newloc" >> "$tmp"
    mv "$tmp" .env
    if [[ -n "$newloc" ]]; then
        printf '    Set FFMPEG_LOCATION=%s\n' "$newloc"
    else
        printf '    Cleared a stale FFMPEG_LOCATION (ffmpeg is taken from PATH).\n'
    fi
else
    printf '    FFMPEG_LOCATION is already valid: %s\n' "$loc"
fi

# --------------------------------------------------------------------------- #
# 4. BOT_API_URL preflight — a leftover local Bot API URL breaks startup
# --------------------------------------------------------------------------- #
bot_api_url="$(grep -E '^BOT_API_URL=' .env 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
if [[ -n "$bot_api_url" ]]; then
    warn "BOT_API_URL is set to '${bot_api_url}'."
    warn "A shared host normally cannot run a local telegram-bot-api server,"
    warn "so remove that line from .env unless you really run one here."
fi

# --------------------------------------------------------------------------- #
# 5. Database
# --------------------------------------------------------------------------- #
say "Checking the database"
if grep -qE '^DATABASE_URL=postgresql\+asyncpg://' .env; then
    printf '    PostgreSQL is configured — verifying with scripts/test_db.py\n'
    "$VENV_PY" scripts/test_db.py \
        || die "Database check failed — verify DATABASE_URL in .env (your panel's PostgreSQL details)."
else
    printf '    Using SQLite (data/bot.db). Data stays in the project folder.\n'
    mkdir -p data
    "$VENV_PY" scripts/test_db.py || warn "SQLite check failed — see above."
fi

# --------------------------------------------------------------------------- #
# 6. Start script (usable by the panel's "run" field or by hand)
# --------------------------------------------------------------------------- #
say "Writing $RUN_SCRIPT"
cat > "$RUN_SCRIPT" <<'EOF'
#!/usr/bin/env bash
# Generated by scripts/deploy_shared.sh — starts the Yukla bot.
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"
# Make the bundled static ffmpeg/ffprobe/deno (if any) available on PATH.
if [[ -d "$APP_DIR/bin" ]]; then
    export PATH="$APP_DIR/bin:$PATH"
fi
exec "$APP_DIR/.venv/bin/python" bot.py
EOF
chmod +x "$RUN_SCRIPT"

mkdir -p downloads data

# --------------------------------------------------------------------------- #
# 7. Done
# --------------------------------------------------------------------------- #
say "Setup complete"
cat <<EOF
Start the bot:

    bash scripts/run_bot.sh

For 24/7 operation, put that command into your panel's "run" / "startup" /
"service" field (xuss.us runs long-lived Python processes this way).

Notes
    * Logs go to stdout — capture them the way your panel expects.
    * After a code update:  .venv/bin/pip install -r requirements.txt
    * ffmpeg location:      ./bin  (also on PATH via run_bot.sh)
    * Database:             see DATABASE_URL in .env
EOF
