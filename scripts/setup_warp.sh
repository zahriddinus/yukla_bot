#!/usr/bin/env bash
#
# setup_warp.sh — Cloudflare WARP as a local SOCKS5 proxy, used ONLY for YouTube.
#
# Why: YouTube answers "Sign in to confirm you're not a bot" to datacenter
# IPs (Oracle, AWS, ...). Through WARP it sees a Cloudflare IP instead.
#
# How: wgcf registers a free WARP account and writes a WireGuard profile;
# wireproxy runs that profile in USERSPACE and exposes it as a SOCKS5 proxy
# on 127.0.0.1:40000. No kernel interface, no routing changes — SSH and the
# rest of the server keep using the server's own IP. (Cloudflare's own
# warp-cli package no longer supports Ubuntu 20.04, and its default mode
# would route ALL traffic.)
#
# Run once, as root:
#     sudo bash /opt/yukla-bot/scripts/setup_warp.sh
# then put into /opt/yukla-bot/.env:
#     YOUTUBE_PROXY=socks5://127.0.0.1:40000
# and restart the bot. Idempotent.

set -euo pipefail

RUN_USER="${RUN_USER:-botuser}"
W="${WARP_DIR:-/var/lib/yukla-bot/warp}"
PORT="${WARP_PORT:-40000}"
WGCF_VER="2.3.1"
WIREPROXY_VER="1.1.3"

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
[[ "$EUID" -eq 0 ]] || die "run as root (sudo)"
case "$(uname -m)" in            # x86 VM (E2.1.Micro) or Ampere ARM (A1.Flex)
    x86_64)         ARCH=amd64 ;;
    aarch64|arm64)  ARCH=arm64 ;;
    *) die "unsupported CPU $(uname -m) (amd64 / arm64 only)" ;;
esac

as_user() { setpriv --reuid="$RUN_USER" --regid="$RUN_USER" --init-groups env HOME="$W" "$@"; }

# 1. Binaries (checksums verified) ------------------------------------------ #
if ! command -v wgcf >/dev/null || ! command -v wireproxy >/dev/null; then
    say "Downloading wgcf $WGCF_VER and wireproxy $WIREPROXY_VER"
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
    (
        cd "$tmp"
        curl -fsSLO "https://github.com/ViRb3/wgcf/releases/download/v$WGCF_VER/wgcf_${WGCF_VER}_linux_${ARCH}"
        curl -fsSL -o wgcf.sums "https://github.com/ViRb3/wgcf/releases/download/v$WGCF_VER/checksums.txt"
        curl -fsSLO "https://github.com/windtf/wireproxy/releases/download/v$WIREPROXY_VER/wireproxy_linux_${ARCH}.tar.gz"
        curl -fsSL -o wireproxy.sums "https://github.com/windtf/wireproxy/releases/download/v$WIREPROXY_VER/checksums.txt"
        grep " wgcf_${WGCF_VER}_linux_${ARCH}\$" wgcf.sums | sha256sum -c -
        grep " wireproxy_linux_${ARCH}.tar.gz\$" wireproxy.sums | sha256sum -c -
        tar -xzf wireproxy_linux_${ARCH}.tar.gz wireproxy
        install -m 755 "wgcf_${WGCF_VER}_linux_${ARCH}" /usr/local/bin/wgcf
        install -m 755 wireproxy /usr/local/bin/wireproxy
    )
fi

# 2. WARP account + WireGuard profile -------------------------------------- #
install -d -m 700 -o "$RUN_USER" -g "$RUN_USER" "$W"
if [[ ! -f "$W/wgcf-account.toml" ]]; then
    say "Registering a free WARP account"
    (cd /tmp && as_user wgcf register --accept-tos --config "$W/wgcf-account.toml")
fi
(cd /tmp && as_user wgcf generate --config "$W/wgcf-account.toml" --profile "$W/wgcf-profile.conf")
printf 'WGConfig = %s/wgcf-profile.conf\n\n[Socks5]\nBindAddress = 127.0.0.1:%s\n' "$W" "$PORT" \
    | as_user tee "$W/wireproxy.conf" >/dev/null
chmod 600 "$W"/*

# 3. systemd service ---------------------------------------------------------- #
say "Installing yukla-warp.service (SOCKS5 on 127.0.0.1:$PORT)"
cat > /etc/systemd/system/yukla-warp.service <<EOF
[Unit]
Description=Yukla Bot: Cloudflare WARP as a local SOCKS5 proxy (YouTube only)
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
ExecStart=/usr/local/bin/wireproxy -c $W/wireproxy.conf
Restart=always
RestartSec=5
MemoryMax=80M

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now yukla-warp
systemctl restart yukla-warp

for _ in $(seq 1 10); do
    curl -s -m 10 --socks5-hostname "127.0.0.1:$PORT" https://www.cloudflare.com/cdn-cgi/trace | grep -q '^warp=on' && break
    sleep 2
done
trace="$(curl -s -m 10 --socks5-hostname "127.0.0.1:$PORT" https://www.cloudflare.com/cdn-cgi/trace | grep -E '^(ip|warp)=' | tr '\n' ' ')"
[[ "$trace" == *"warp=on"* ]] || die "WARP proxy is not working: $trace"
say "OK: $trace"
echo "    Add to .env:  YOUTUBE_PROXY=socks5://127.0.0.1:$PORT   then: systemctl restart yukla-bot"
