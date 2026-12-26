#!/usr/bin/env bash
#
# Automated, all-in-one setup for the YouTube downloader Telegram bot (Linux server).
#
# Run it with NO arguments for a friendly interactive wizard that does EVERYTHING:
# installs system packages, builds the venv, installs Python deps, writes .env
# (asking for your token/admin id), optionally sets up the Local Bot API Server in
# Docker (2 GB uploads), and installs the systemd service so the bot runs forever.
#
#   Usage:
#     chmod +x setup.sh
#     ./setup.sh                 # interactive wizard (recommended — does it all)
#     ./setup.sh --service       # non-interactive: also install & start systemd service
#     ./setup.sh --bot-api       # configure Local Bot API (asks for API ID/hash)
#     ./setup.sh --service --bot-api   # both; bot API asks for credentials
#     ./setup.sh --pot           # non-interactive: install the PO Token provider
#                                #   (plugin + Docker token service; may help
#                                #   missing formats / 403s)
#     ./setup.sh --no-input      # non-interactive; never prompt (edit .env yourself)
#
set -euo pipefail
umask 077

# ---- helpers -------------------------------------------------------------
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; BOLD='\033[1m'; NC='\033[0m'
info()  { echo -e "${BLUE}==>${NC} $*"; }
ok()    { echo -e "${GREEN}✓${NC} $*"; }
warn()  { echo -e "${YELLOW}!${NC} $*"; }
err()   { echo -e "${RED}✗${NC} $*" >&2; }
die()   { err "$*"; exit 1; }

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

INSTALL_SERVICE=0
INSTALL_BOT_API=0
INSTALL_POT=0
NO_INPUT=0
INTERACTIVE_WIZARD=1

for arg in "$@"; do
  INTERACTIVE_WIZARD=0
  case "$arg" in
    --service)  INSTALL_SERVICE=1 ;;
    --bot-api)  INSTALL_BOT_API=1 ;;
    --pot)      INSTALL_POT=1 ;;
    --no-input) NO_INPUT=1 ;;
    -h|--help)  grep '^#' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "Unknown argument: $arg" ;;
  esac
done

if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
have() { command -v "$1" >/dev/null 2>&1; }
ask_yes() {
  local q="$1" def="${2:-y}" ans
  local hint="[Y/n]"; [ "$def" = "n" ] && hint="[y/N]"
  read -r -p "$(echo -e "${BOLD}${q}${NC} ${hint} ")" ans || true
  ans="${ans:-$def}"
  case "$ans" in [Yy]*) return 0 ;; *) return 1 ;; esac
}

run_wizard() {
  echo
  info "Interactive setup wizard. Press Enter to accept the [default]."
  echo

  if ask_yes "Install the Local Bot API Server (Docker) for uploads up to 2 GB?" y; then
    INSTALL_BOT_API=1
  else
    INSTALL_BOT_API=0
    warn "Skipping Bot API — uploads will be limited to 50 MB by Telegram."
  fi
  echo

  if ask_yes "Install the PO Token provider? (helps with restricted formats and 403 errors; does not replace age verification)" y; then
    INSTALL_POT=1
  else
    INSTALL_POT=0
    warn "Skipping the PO Token provider — restricted videos may keep failing."
  fi
  echo

  if ask_yes "Install a systemd service so the bot runs 24/7 and auto-restarts?" y; then
    INSTALL_SERVICE=1
  else
    INSTALL_SERVICE=0
  fi
  echo
}

install_system_deps() {
  info "Checking system dependencies (python3, venv, pip, ffmpeg, git)…"

  local pm=""
  if   have apt-get; then pm="apt"
  elif have dnf;     then pm="dnf"
  elif have yum;     then pm="yum"
  elif have pacman;  then pm="pacman"
  elif have apk;     then pm="apk"
  else
    die "No supported package manager found; install python3, pip, venv, ffmpeg, git and curl manually."
  fi

  local need_install=0
  for bin in python3 ffmpeg git; do
    have "$bin" || need_install=1
  done
  python3 -c 'import venv' >/dev/null 2>&1 || need_install=1

  if [ "$need_install" -eq 0 ]; then
    have curl || need_install=1
  fi
  if [ "$need_install" -eq 0 ]; then
    ok "All system dependencies already present."
    return
  fi

  info "Installing system packages with: $pm"
  case "$pm" in
    apt)
      $SUDO apt-get update -y
      $SUDO apt-get install -y python3 python3-venv python3-pip ffmpeg git fontconfig curl
      ;;
    dnf)
      $SUDO dnf install -y python3 python3-pip ffmpeg git fontconfig curl || \
        die "System dependencies unavailable; install ffmpeg from RPM Fusion and retry."
      ;;
    yum)
      $SUDO yum install -y python3 python3-pip ffmpeg git fontconfig curl || \
        die "System dependencies unavailable; install ffmpeg from EPEL/RPM Fusion and retry."
      ;;
    pacman)
      $SUDO pacman -Sy --noconfirm python python-pip ffmpeg git fontconfig curl
      ;;
    apk)
      $SUDO apk add --no-cache python3 py3-pip ffmpeg git fontconfig curl
      ;;
  esac

  for bin in python3 ffmpeg git curl; do
    have "$bin" || die "Missing required executable: $bin"
  done
  python3 -c 'import venv' >/dev/null || die "python3-venv is required"
  python3 -m pip --version >/dev/null 2>&1 || die "python3-pip is required"
  ok "System dependencies installed."

}


ensure_js_runtime() {
  local runtime="deno" binary path
  path=""
  if [ -f .env ]; then
    runtime="$(sed -n 's/^YTDLP_JS_RUNTIME=//p' .env | tail -1)"
    runtime="${runtime:-deno}"
    path="$(sed -n 's/^YTDLP_JS_RUNTIME_PATH=//p' .env | tail -1)"
  fi
  if [ "$runtime" = "deno" ]; then
    binary="${path:-$(command -v deno || true)}"
    binary="${binary:-$HOME/.deno/bin/deno}"
    if [ ! -x "$binary" ]; then
      info "Installing Deno for YouTube challenge solving..."
      curl -fsSL https://deno.land/install.sh | sh -s -- --yes --no-modify-path
      binary="$HOME/.deno/bin/deno"
    fi
    "$binary" --version | head -1 | python3 -c 'import re,sys; m=re.search(r"deno (\d+)\.(\d+)",sys.stdin.read()); sys.exit(0 if m and (int(m[1]),int(m[2])) >= (2,3) else 1)' || die "Deno 2.3+ is required"
    if [ ! -f .env ] || ! grep -q '^YTDLP_JS_RUNTIME_PATH=.' .env; then
      set_env YTDLP_JS_RUNTIME_PATH "$binary"
    fi
  elif [ "$runtime" = "node" ]; then
    binary="${path:-$(command -v node || true)}"
    [ -n "$binary" ] && [ -x "$binary" ] || die "Node 22+ is required; install it or choose Deno"
    "$binary" --version | python3 -c 'import re,sys; m=re.search(r"v(\d+)",sys.stdin.read()); sys.exit(0 if m and int(m[1]) >= 22 else 1)' || die "Node 22+ is required"
  else
    die "Unsupported YTDLP_JS_RUNTIME: $runtime"
  fi
  ok "JavaScript runtime checked ($runtime)."
}

setup_venv() {
  info "Setting up Python virtual environment…"
  if [ ! -d venv ]; then
    python3 -m venv venv
    ok "Created venv/"
  else
    ok "venv/ already exists."
  fi

  # shellcheck disable=SC1091
  source venv/bin/activate
  info "Upgrading pip and installing requirements…"
  python -m pip install --upgrade pip >/dev/null
  python -m pip install -r requirements.txt
  ok "Python dependencies installed."

  ffmpeg -version >/dev/null 2>&1 || die "ffmpeg is required for merging and hardsub"
}

set_env() {
  local key="$1" val="$2"
  if grep -q "^${key}=" .env 2>/dev/null; then
    sed -i "s|^${key}=.*|${key}=${val}|" .env
  else
    echo "${key}=${val}" >> .env
  fi
  chmod 600 .env
}

setup_env() {
  if [ -f .env ]; then
    chmod 600 .env
    ok ".env already exists — leaving it untouched."
    return
  fi
  info "Creating .env from .env.example…"
  cp .env.example .env
  chmod 600 .env
  set_env LOCAL_MODE false

  if [ "$NO_INPUT" -eq 1 ]; then
    warn "Non-interactive mode: edit .env manually and set BOT_TOKEN and ADMIN_IDS."
    return
  fi

  echo
  read -r -p "$(echo -e "${BOLD}Enter your BOT_TOKEN${NC} (from @BotFather): ")" token
  read -r -p "$(echo -e "${BOLD}Enter ADMIN_IDS${NC} (comma-separated numeric ids): ")" admins
  echo
  [ -n "$token" ]  && set_env BOT_TOKEN "$token"
  [ -n "$admins" ] && set_env ADMIN_IDS "$admins"
  ok ".env created. (You can edit it later for cookies / limits / channels.)"
}

install_docker() {
  if have docker; then
    ok "Docker already installed."
    return 0
  fi
  info "Installing Docker Engine…"
  if have apt-get; then
    local distro
    distro="$(. /etc/os-release && echo "$ID")"
    case "$distro" in ubuntu|debian) ;; *) die "Docker apt setup supports Ubuntu/Debian only" ;; esac
    $SUDO apt-get update -y
    $SUDO apt-get install -y ca-certificates curl gnupg
    $SUDO install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/${distro}/gpg | \
      $SUDO gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    $SUDO chmod a+r /etc/apt/keyrings/docker.gpg
    local codename; codename="$(. /etc/os-release && echo "${VERSION_CODENAME:-stable}")"
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/${distro} ${codename} stable" | \
      $SUDO tee /etc/apt/sources.list.d/docker.list >/dev/null
    $SUDO apt-get update -y
    $SUDO apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  else
    warn "Automatic Docker install is only scripted for apt systems."
    warn "Install Docker manually, then re-run with --bot-api. See README."
    return 1
  fi
  $SUDO systemctl enable --now docker || die "Docker daemon failed to start"
  ok "Docker installed."
}

wait_for_bot_api() {
  info "Waiting for the Bot API server to become ready…"
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 2 -o /dev/null "http://127.0.0.1:8081/" ||
       [ "$(curl -s --max-time 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:8081/")" = 404 ]; then
      ok "Bot API server is up on port 8081."
      return 0
    fi
    sleep 1
  done
  warn "Bot API server didn't respond within 30s. Check: sudo docker logs telegram-bot-api"
  return 1
}

install_pot_provider() {
  info "Setting up the PO Token provider (bgutil)…"
  # shellcheck disable=SC1091
  source venv/bin/activate
  python -m pip show bgutil-ytdlp-pot-provider >/dev/null 2>&1 ||
    die "bgutil yt-dlp plugin is missing after requirements installation"

  install_docker || { warn "Docker unavailable; run the token service manually — see README → PO Token Provider."; return; }
  local container="bgutil-pot-provider"
  if $SUDO docker ps -a --format '{{.Names}}' | grep -qx "$container"; then
    ok "Container '$container' already exists — starting it if stopped."
    if ! $SUDO docker ps --format '{{.Names}}' | grep -qx "$container"; then
      $SUDO docker start "$container" >/dev/null 2>&1 || die "PO Token container failed to start"
    fi
  else
    $SUDO docker run -d --restart=always --name "$container" \
      -p 127.0.0.1:4416:4416 \
      brainicism/bgutil-ytdlp-pot-provider
    ok "PO Token service started on port 4416."
  fi
  local ready=0
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 2 "http://127.0.0.1:4416/ping" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done
  [ "$ready" -eq 1 ] || die "PO Token service not ready; see python doctor.py and Docker logs"
  python -c 'import cookies,sys; sys.exit(0 if cookies.pot_provider_status(ping=True)["ready"] else 1)' || die "PO Token plugin/service versions mismatch"
  ok "PO Token provider ready — the bot picks it up automatically."
}

install_bot_api() {
  info "Setting up the Local Bot API Server (uploads up to 2 GB)…"
  install_docker || die "Docker unavailable; Bot API not configured."

  local container="telegram-bot-api"
  if $SUDO docker ps -a --format '{{.Names}}' | grep -qx "$container"; then
    ok "Container '$container' already exists — starting it if stopped."
    if ! $SUDO docker ps --format '{{.Names}}' | grep -qx "$container"; then
      $SUDO docker start "$container" >/dev/null 2>&1 || die "Existing Bot API container failed to start"
    fi
    wait_for_bot_api || die "Bot API container is not ready; LOCAL_MODE unchanged."
    set_env LOCAL_MODE true
    set_env BASE_URL "http://localhost:8081/bot"
    set_env BASE_FILE_URL "http://localhost:8081/file/bot"
    set_env BOT_API_DATA_DIR "/opt/telegram-bot-api-data"
    return
  fi

  local api_id api_hash
  if [ "$NO_INPUT" -eq 1 ]; then
    die "--bot-api needs api_id/api_hash; use interactive setup or configure the container first."
  fi
  echo
  echo "Get api_id and api_hash from https://my.telegram.org (API development tools)."
  read -r -p "$(echo -e "${BOLD}Enter TELEGRAM_API_ID:${NC} ")" api_id
  read -r -p "$(echo -e "${BOLD}Enter TELEGRAM_API_HASH:${NC} ")" api_hash
  echo
  if [ -z "$api_id" ] || [ -z "$api_hash" ]; then
    die "api_id/api_hash empty; LOCAL_MODE unchanged."
  fi

  local data_dir="/opt/telegram-bot-api-data"
  $SUDO mkdir -p "$data_dir"
  export TELEGRAM_API_ID="$api_id" TELEGRAM_API_HASH="$api_hash"
  if [ -n "$SUDO" ]; then
    $SUDO --preserve-env=TELEGRAM_API_ID,TELEGRAM_API_HASH docker run -d --restart=always --name "$container" \
      -p 127.0.0.1:8081:8081 \
      -v "$data_dir":/var/lib/telegram-bot-api \
      -e TELEGRAM_API_ID -e TELEGRAM_API_HASH -e TELEGRAM_LOCAL=1 \
      aiogram/telegram-bot-api:latest
  else
    docker run -d --restart=always --name "$container" \
      -p 127.0.0.1:8081:8081 \
      -v "$data_dir":/var/lib/telegram-bot-api \
      -e TELEGRAM_API_ID -e TELEGRAM_API_HASH -e TELEGRAM_LOCAL=1 \
      aiogram/telegram-bot-api:latest
  fi
  unset TELEGRAM_API_ID TELEGRAM_API_HASH api_hash
  ok "Bot API container started."
  wait_for_bot_api || die "Bot API container failed readiness; LOCAL_MODE unchanged."

  set_env LOCAL_MODE true
  set_env BASE_URL "http://localhost:8081/bot"
  set_env BASE_FILE_URL "http://localhost:8081/file/bot"
  set_env BOT_API_DATA_DIR "$data_dir"
  ok ".env updated for Local Bot API mode."
}

install_service() {
  info "Installing systemd service…"
  have systemctl || die "systemd not available; service not installed."
  [ "$(id -u)" -ne 0 ] || die "Run setup as a non-root user with sudo access to install the service."

  local user; user="$(id -un)"
  local svc="/etc/systemd/system/youtube-bot.service"

  $SUDO tee "$svc" >/dev/null <<EOF
[Unit]
Description=YouTube Downloader Telegram Bot v1.0.0
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=${user}
WorkingDirectory=${PROJECT_DIR}
ExecStart=${PROJECT_DIR}/venv/bin/python ${PROJECT_DIR}/bot.py
Restart=always
RestartSec=5
StartLimitIntervalSec=0
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

  $SUDO systemctl daemon-reload
  $SUDO systemctl enable --now youtube-bot
  sleep 2
  if $SUDO systemctl is-active --quiet youtube-bot; then
    ok "Service installed and running."
  else
    warn "Service installed but not active. Check: journalctl -u youtube-bot -n 40"
  fi
  echo "   Live logs:  journalctl -u youtube-bot -f"
  echo "   Restart:    sudo systemctl restart youtube-bot"
}

echo "=============================================="
echo "  YouTube Downloader Bot v1.0.0 — Automated Setup"
echo "=============================================="

[ "$INTERACTIVE_WIZARD" -eq 1 ] && run_wizard

install_system_deps
setup_venv
setup_env
ensure_js_runtime

[ "$INSTALL_BOT_API" -eq 1 ] && install_bot_api
[ "$INSTALL_POT" -eq 1 ] && install_pot_provider
[ "$INSTALL_SERVICE" -eq 1 ] && install_service

echo
ok "Setup complete!"
echo

if grep -q '^BOT_TOKEN=123456' .env 2>/dev/null || ! grep -q '^BOT_TOKEN=.' .env 2>/dev/null; then
  warn "BOT_TOKEN looks unset in .env — edit it before the bot will work:  nano .env"
fi

if [ "$INSTALL_BOT_API" -eq 1 ]; then
  echo "Local Bot API Server: container 'telegram-bot-api' on port 8081."
  echo "    Check it:   curl -s http://localhost:8081/   (404 = alive)"
  echo
fi

if [ "$INSTALL_SERVICE" -eq 1 ]; then
  echo "The bot is running as a systemd service (youtube-bot)."
  echo "    Logs:     journalctl -u youtube-bot -f"
  echo "    Restart:  sudo systemctl restart youtube-bot"
else
  echo "To run the bot now:"
  echo "    source venv/bin/activate && python bot.py"
  echo
  echo "To install it as a permanent service later, re-run:  ./setup.sh --service"
fi
echo
echo "Reminder: for age/login-restricted videos, add YouTube cookies - either drop a"
echo "cookies.txt into this folder (auto-detected) or upload it from the bot itself:"
echo "Admin Panel -> Cookies -> Upload cookies.txt (see README)."
