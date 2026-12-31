#!/usr/bin/env bash
# PineComm installer for Linux. Checks everything first, then sets it up.
# Safe to run again: it never overwrites your settings, token, prompt or messages.
# shellcheck disable=SC2329  # the steps are called by name, from STEPS
set -euo pipefail

APP_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
PY=$APP_DIR/.venv/bin/python
CONFIG=$APP_DIR/config.env
UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
UNIT=$UNIT_DIR/pinecomm.service
ME=$(id -un)

usage() {
  cat <<'USAGE'
Usage: ./install.sh [options]     install, or check and repair an install
       ./install.sh --update      get the newest version and restart
       ./install.sh --uninstall   remove the service and the Tailscale share, keep your files

  --yes              no questions: use the defaults and install missing packages
  --api-base URL     your assistant's address      (default http://127.0.0.1:8642)
  --model NAME       its model name                (default hermes-agent)
  --name NAME        what the assistant calls you  (default User)
  --port N           local port                    (default 8790)
  --https-port N     port on your Tailscale name   (default 8447)
  --reconfigure      change the settings in config.env (keeps a copy in config.env.bak)
  --no-service       don't set up the background service
  --no-tailscale     don't share it over Tailscale
  --skip-whisper     don't download the speech model now
  --help

An API key is never taken as an option, because other programs can see those. The
installer asks for it, or reads PINECOMM_API_KEY from the environment. The other
settings in config.env.example can be set through the environment too.
USAGE
}

# --- talking to the user ---
say() { printf '%s\n' "$*"; }
step() { printf '\n%s\n' "$*"; }
warn() { printf 'Note: %s\n' "$*" >&2; }
die() { printf '\n%s\n' "$*" >&2; exit 1; }

# read_answer VAR PROMPT: one line from the user, or stop if there's nobody there.
read_answer() {
  local line
  printf '%s' "$2" >&2
  IFS= read -r line || die "No answer. To install without questions, use --yes."
  printf -v "$1" '%s' "$line"
}

# ask_yes PROMPT DEFAULT(y|n): with --yes, the default.
ask_yes() {
  local answer hint='[y/N]'
  [[ $2 == y ]] && hint='[Y/n]'
  if [[ $YES == 1 ]]; then [[ $2 == y ]]; return; fi
  read_answer answer "$1 $hint "
  [[ ${answer:-$2} == [Yy]* ]]
}

as_root() {
  if [[ $EUID == 0 ]]; then "$@"; else sudo "$@"; fi
}

# --- settings: options and environment variables land in SET, by config.env name ---
declare -A SET=()
SETTINGS=(PINECOMM_API_BASE PINECOMM_MODEL PINECOMM_API_KEY PINECOMM_USER_NAME PINECOMM_HOTWORDS
  PINECOMM_PORT PINECOMM_RECALL_URL PINECOMM_WHISPER_MODEL PINECOMM_WHISPER_WARM)
ACTION=install YES=0 RECONFIGURE=0 SERVICE=1 TAILSCALE=1 WHISPER=1 HTTPS_PORT=''
PORT='' OLD_PORT='' BASE_PYTHON='' REPLACE_UNIT=0 CONFIG_SAFE=0

is_port() { [[ $1 =~ ^[0-9]{1,5}$ ]] && ((10#$1 >= 1 && 10#$1 <= 65535)); }

parse_args() {
  local key
  for key in "${SETTINGS[@]}"; do
    [[ -n ${!key:-} ]] && SET[$key]=${!key}
    # The background service won't have these, so don't let them colour the tests either.
    unset "$key"
  done
  while (($#)); do
    case $1 in
      --api-base | --model | --name | --port | --https-port)
        [[ -n ${2:-} ]] || die "$1 needs a value. See ./install.sh --help"
        case $1 in
          --api-base) SET[PINECOMM_API_BASE]=$2 ;;
          --model) SET[PINECOMM_MODEL]=$2 ;;
          --name) SET[PINECOMM_USER_NAME]=$2 ;;
          --port) SET[PINECOMM_PORT]=$2 ;;
          --https-port) HTTPS_PORT=$2 ;;
        esac
        shift
        ;;
      --yes | -y) YES=1 ;;
      --update) ACTION=update ;;
      --uninstall) ACTION=uninstall ;;
      --reconfigure) RECONFIGURE=1 ;;
      --no-service) SERVICE=0 ;;
      --no-tailscale) TAILSCALE=0 ;;
      --skip-whisper) WHISPER=0 ;;
      --help | -h) usage; exit 0 ;;
      *) usage >&2; die "Unknown option: $1" ;;
    esac
    shift
  done
  [[ -z ${SET[PINECOMM_PORT]:-} ]] || is_port "${SET[PINECOMM_PORT]}" || die "--port must be a number from 1 to 65535."
  [[ -z $HTTPS_PORT ]] || is_port "$HTTPS_PORT" || die "--https-port must be a number from 1 to 65535."
}

# get_setting KEY: the value config.env has now, or what config.env.example suggests.
get_setting() {
  local file value
  for file in "$CONFIG" "$APP_DIR/config.env.example"; do
    [[ -f $file ]] || continue
    value=$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$file" | head -n 1 | sed 's/[[:space:]]*$//; s/^"//; s/"$//')
    if [[ -n $value ]]; then printf '%s\n' "$value"; return 0; fi
  done
}

# put_settings KEY...: write SET[KEY] into config.env in place, comments and all.
put_settings() {
  local key
  for key in "$@"; do
    KEY=$key VALUE=${SET[$key]} "$BASE_PYTHON" - "$CONFIG" <<'PYTHON'
import os, re, sys
path, key, value = sys.argv[1], os.environ["KEY"], os.environ["VALUE"]
lines = open(path).read().splitlines()
new = "%s=%s" % (key, value)
for pattern in (r"\s*%s\s*=", r"#\s*%s\s*="):  # the live line, else the commented example
    at = [i for i, line in enumerate(lines) if re.match(pattern % key, line)]
    if at:
        lines[at[0]] = new
        break
else:
    lines.append(new)
part = path + ".part"
with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
    f.write("\n".join(lines) + "\n")
os.replace(part, path)
PYTHON
  done
}

backup_config() {
  cp -p "$CONFIG" "$CONFIG.bak"
  chmod 600 "$CONFIG.bak"
}

# ours CODE: run Python with PineComm's own code loaded as `s`. Works before .venv exists.
ours() {
  (cd "$APP_DIR" && PYTHONDONTWRITEBYTECODE=1 PINECOMM_PORT=$PORT "$BASE_PYTHON" -c "import server as s
$1")
}

# --- checks: nothing changes until these pass ---
find_python() {
  local candidate
  # The system's own first: another program's Python (Hermes has one) can vanish in an update.
  for candidate in /usr/bin/python3 python3 python3.13 python3.12 python3.11 python3.10; do
    candidate=$(command -v "$candidate") || continue
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
      BASE_PYTHON=$candidate
      return 0
    fi
  done
  return 1
}

venv_works() { [[ -x $PY ]] && "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; }

# list_missing: fills PACKAGES (this distro's names) and MISSING (plain words).
list_missing() {
  PACKAGES=() MISSING=()
  local python_pkg=python3 venv_pkg='' ffmpeg_pkg=ffmpeg
  case $MANAGER in
    apt-get) venv_pkg=python3-venv ;;
    dnf) ffmpeg_pkg=ffmpeg-free ;;
    pacman) python_pkg=python ;;
  esac
  if ! find_python; then
    if command -v python3 >/dev/null; then
      die "PineComm needs Python 3.10 or newer, and this computer has $(python3 --version 2>&1).
Install a newer Python, then run ./install.sh again."
    fi
    MISSING+=("Python 3") PACKAGES+=("$python_pkg")
    [[ -z $venv_pkg ]] || PACKAGES+=("$venv_pkg")
  elif ! venv_works && ! command -v uv >/dev/null && ! "$BASE_PYTHON" -c 'import venv, ensurepip' 2>/dev/null; then
    MISSING+=("Python's venv module")
    if [[ -n $venv_pkg && $BASE_PYTHON != */python3 ]]; then venv_pkg=${BASE_PYTHON##*/}-venv; fi
    PACKAGES+=("${venv_pkg:-$python_pkg}")
  fi
  command -v ffmpeg >/dev/null || { MISSING+=(ffmpeg) PACKAGES+=("$ffmpeg_pkg"); }
  command -v curl >/dev/null || { MISSING+=(curl) PACKAGES+=(curl); }
}

check_system() {
  step "Checking this computer..."
  [[ $(uname -s) == Linux ]] || die "This installer is for Linux. See \"Install by hand\" in README.md."
  if [[ $EUID == 0 && -n ${SUDO_USER:-} ]]; then
    die "Run this as yourself, without sudo: PineComm runs as you. It asks if it needs sudo for something."
  fi

  local problems=() install=() refresh=() MANAGER='' PACKAGES MISSING candidate
  for candidate in apt-get dnf pacman zypper; do
    if command -v "$candidate" >/dev/null; then MANAGER=$candidate; break; fi
  done
  if [[ $SERVICE == 1 ]] && ! systemctl --user show-environment >/dev/null 2>&1; then
    problems+=("No systemd user session. Log in to this computer directly (not with su), or use --no-service.")
  fi
  if [[ $TAILSCALE == 1 ]]; then
    if ! command -v tailscale >/dev/null; then
      problems+=("Tailscale isn't installed. Get it at https://tailscale.com/download and log in, or use --no-tailscale.")
    elif ! tailscale status >/dev/null 2>&1; then
      problems+=("Tailscale isn't connected. Run: sudo tailscale up")
    fi
  fi

  list_missing
  if ((${#MISSING[@]})); then
    case $MANAGER in
      apt-get) refresh=(apt-get update) install=(env DEBIAN_FRONTEND=noninteractive apt-get install -y) ;;
      dnf) install=(dnf install -y) ;;
      pacman) install=(pacman -S --needed --noconfirm) ;;
      zypper) install=(zypper --non-interactive install) ;;
    esac
    local names
    names=$(printf ', %s' "${MISSING[@]}")
    say "Missing: ${names:2}"
    if [[ -z $MANAGER ]]; then
      problems+=("Install those with your system's package manager.")
    else
      local shown="$MANAGER install ${PACKAGES[*]}"
      [[ $MANAGER != pacman ]] || shown="pacman -S ${PACKAGES[*]}"
      [[ $EUID == 0 ]] || shown="sudo $shown"
      say "To install: $shown"
      [[ $EUID == 0 ]] || command -v sudo >/dev/null || problems+=("Run the command above as root (sudo isn't installed here).")
    fi
  fi
  if ((${#problems[@]})); then
    printf -- '- %s\n' "${problems[@]}" >&2
    die "Nothing was changed. Fix the above, then run ./install.sh again."
  fi
  if ((${#MISSING[@]})); then
    if [[ $YES == 0 ]]; then
      ask_yes "Run it now?" n || die "Nothing was changed. Run that command, then ./install.sh again."
    fi
    [[ ${#refresh[@]} == 0 ]] || as_root "${refresh[@]}"
    as_root "${install[@]}" "${PACKAGES[@]}" || die "That didn't install. Fix it, then run ./install.sh again."
    list_missing
    ((${#MISSING[@]} == 0)) || die "Still missing after installing: ${MISSING[*]}. Install it by hand, then run ./install.sh again."
  fi
}

unit_folder() { systemctl --user show pinecomm -p WorkingDirectory --value 2>/dev/null | sed 's/^!//'; }
unit_exists() { [[ $(systemctl --user show pinecomm -p LoadState --value 2>/dev/null) != not-found ]]; }
unit_is_here() { [[ $(readlink -f -- "$(unit_folder)") == "$APP_DIR" ]]; }

check_service() {
  [[ $SERVICE == 1 ]] || return 0
  # shellcheck disable=SC1003
  case $APP_DIR in
    *[%\"\'\\\$]* | *$'\n'*) die "systemd can't run a service from a folder with these characters in its name: $APP_DIR
Move PineComm somewhere else, or use --no-service." ;;
  esac
  if unit_exists && ! unit_is_here; then
    say "A pinecomm service already exists, for another folder:"
    say "  now:  $(unit_folder)"
    say "  here: $APP_DIR"
    ask_yes "Switch it to this folder? (The old service file is kept as a backup)" n ||
      die "Nothing was changed. Run ./install.sh from the other folder, or use --no-service here."
    REPLACE_UNIT=1
  fi
}

# port_holder: who answers on $PORT? free | this (this folder's PineComm: its page holds our
# token) | pinecomm (another copy) | other
port_holder() {
  ours '
import os, socket, urllib.request
try:
    socket.create_connection((s.BIND_HOST, s.BIND_PORT), 3).close()
except OSError:
    raise SystemExit(print("free"))
try:
    page = urllib.request.urlopen("http://%s:%d/" % (s.BIND_HOST, s.BIND_PORT), timeout=5).read(1 << 20).decode()
except Exception:
    page = ""
token = open(s.TOKEN_FILE).read().strip() if os.path.exists(s.TOKEN_FILE) else ""
print("this" if token and token in page else "pinecomm" if s.page_version(page) else "other")'
}

check_port() {
  PORT=${SET[PINECOMM_PORT]:-}
  if [[ -z $PORT || (-f $CONFIG && $RECONFIGURE == 0) ]]; then PORT=$(get_setting PINECOMM_PORT); fi
  PORT=${PORT:-8790}
  OLD_PORT=$(get_setting PINECOMM_PORT)  # differs only when --reconfigure is moving it
  is_port "$PORT" || die "PINECOMM_PORT in config.env isn't a port number: $PORT"
  local holder
  holder=$(port_holder)
  case $holder in
    free) ;;
    this)
      if [[ $SERVICE == 1 ]] && ! { unit_is_here && systemctl --user is-active --quiet pinecomm; }; then
        die "PineComm is already running by hand on port $PORT. Stop it (Ctrl-C in its terminal), then run ./install.sh again."
      fi
      ;;
    pinecomm)
      # Our own service from the old folder is about to be replaced; anything else is in the way.
      if [[ $REPLACE_UNIT == 0 ]] || ! systemctl --user is-active --quiet pinecomm; then
        die "Another copy of PineComm is using port $PORT. Stop it, or choose another port with --port."
      fi
      ;;
    *) die "Another program is using port $PORT. Stop it, or choose another port with --port (with --reconfigure if you've installed before)." ;;
  esac
}

# share_state PORT: free | ours | public | other, for that port on this computer's Tailscale name.
share_state() {
  ours "
shares, err = s.tailscale_shares()
print('unknown ' + err if shares is None else shares.get($1, 'free'))"
}

check_share() {
  [[ $TAILSCALE == 1 ]] || return 0
  local state shared
  shared=$(PORT=$OLD_PORT ours 'print(*sorted(p for p, kind in (s.tailscale_shares()[0] or {}).items() if kind == "ours"))')
  if [[ -z $HTTPS_PORT ]]; then HTTPS_PORT=${shared%% *}; fi  # already shared: keep that port
  HTTPS_PORT=${HTTPS_PORT:-8447}
  while :; do
    state=$(share_state "$HTTPS_PORT")
    case $state in
      free | ours) return ;;
      public) die "STOP: Tailscale Funnel has PineComm on the public internet. It must never be public.
Turn it off first: tailscale funnel --https=$HTTPS_PORT off" ;;
      other)
        # Ours from before the port changed: setup_tailscale points it at the new one.
        [[ $(PORT=$OLD_PORT share_state "$HTTPS_PORT") != ours ]] || return 0
        say "Port $HTTPS_PORT on your Tailscale name is already used by something else."
        [[ $YES == 0 ]] || die "Choose another port with --https-port."
        read_answer HTTPS_PORT "Another port to use (for example 8448): "
        while ! is_port "$HTTPS_PORT"; do read_answer HTTPS_PORT "A number from 1 to 65535: "; done
        ;;
      *) die "Can't read what Tailscale is sharing (${state#unknown }).
Try: sudo tailscale set --operator=$ME   then run ./install.sh again. Or use --no-tailscale." ;;
    esac
  done
}

# --- setup ---
setup_packages() {
  step "Setting up Python packages..."
  if ! venv_works; then
    rm -rf "$APP_DIR/.venv"  # missing or broken, and only ever made by this script
    if command -v uv >/dev/null; then
      uv venv --quiet --python "$BASE_PYTHON" "$APP_DIR/.venv"
    else
      "$BASE_PYTHON" -m venv "$APP_DIR/.venv"
    fi
  fi
  if "$PY" -m pip --version >/dev/null 2>&1; then
    "$PY" -m pip install --quiet --disable-pip-version-check -r "$APP_DIR/requirements.txt"
  elif command -v uv >/dev/null; then  # uv makes a .venv without pip
    uv pip install --quiet --python "$PY" -r "$APP_DIR/requirements.txt"
  else
    "$PY" -m ensurepip >/dev/null
    "$PY" -m pip install --quiet --disable-pip-version-check -r "$APP_DIR/requirements.txt"
  fi
  say "Done."
}

ask_setting() { # KEY PROMPT
  local answer now=${SET[$1]:-$(get_setting "$1")}
  if [[ $YES == 1 || -n ${SET[$1]:-} ]]; then
    [[ -n $now ]] && SET[$1]=$now
    return 0
  fi
  read_answer answer "$2 [$now]: "
  answer=${answer:-$now}
  [[ -z $answer ]] || SET[$1]=$answer
}

# read_secret VAR PROMPT: like read_answer, but nothing shows while typing.
read_secret() {
  local line
  printf '%s' "$2" >&2
  IFS= read -rs line || die "No answer. To install without questions, use --yes."
  printf '\n' >&2
  printf -v "$1" '%s' "$line"
}
read_key() { # PROMPT
  local key
  read_secret key "$1"
  SET[PINECOMM_API_KEY]=$key
}

ask_key() {
  [[ -z ${SET[PINECOMM_API_KEY]:-} ]] || return 0
  if [[ $RECONFIGURE == 1 && -n $(get_setting PINECOMM_API_KEY) ]]; then
    [[ $YES == 0 ]] || return 0
    read_key "API key (leave blank to keep the current one): "
    [[ -n ${SET[PINECOMM_API_KEY]} ]] || unset 'SET[PINECOMM_API_KEY]'
    return 0
  fi
  if grep -qs '^API_SERVER_KEY=.' "$HOME/.hermes/.env"; then
    # Not copied: PineComm reads it from there, so it keeps working when the key changes.
    if ask_yes "Found a Hermes key in ~/.hermes/.env. Use it?" y; then return 0; fi
    read_key "API key (leave blank if none): "
    # Blank would fall back to the Hermes key and send it to a server that isn't Hermes.
    [[ -n ${SET[PINECOMM_API_KEY]} ]] || SET[PINECOMM_API_KEY]=none
    return 0
  fi
  [[ $YES == 0 ]] || return 0
  read_key "API key (leave blank if none): "
  [[ -n ${SET[PINECOMM_API_KEY]} ]] || unset 'SET[PINECOMM_API_KEY]'
}

clean_api_base() { # PineComm adds /v1 itself
  local url=${SET[PINECOMM_API_BASE]:-}
  [[ -n $url ]] || return 0
  while [[ $url == */ ]]; do url=${url%/}; done
  url=${url%/v1}
  [[ $url == *://* ]] || url=http://$url
  SET[PINECOMM_API_BASE]=$url
}

setup_config() {
  if [[ -f $CONFIG && $RECONFIGURE == 0 ]]; then
    step "Keeping your settings in config.env."
    ((${#SET[@]} == 0)) || warn "settings you passed were ignored. To change config.env, add --reconfigure."
    return 0
  fi
  step "A few settings (Enter keeps the one in brackets)"
  if [[ -f $CONFIG ]]; then
    backup_config
    CONFIG_SAFE=1
    say "Your current settings are saved in config.env.bak."
  fi
  ask_setting PINECOMM_API_BASE "Where is your assistant's API?"
  clean_api_base
  ask_setting PINECOMM_MODEL "Which model should it use?"
  ask_key
  ask_setting PINECOMM_USER_NAME "What should the assistant call you?"
  if [[ ! -f $CONFIG ]]; then
    install -m 600 "$APP_DIR/config.env.example" "$CONFIG"
    CONFIG_SAFE=1
  fi
  put_settings "${!SET[@]}"
  say "Saved in config.env."
}

# check_result ID: that doctor check as three lines: status, message, fix.
check_result() {
  { "$PY" "$APP_DIR/server.py" doctor --json || true; } | "$PY" -c '
import json, sys
r = next(r for r in json.load(sys.stdin) if r["id"] == sys.argv[1])
print(r["status"], r["message"], r["fix"], sep="\n")' "$1"
}

test_assistant() {
  step "Testing your assistant..."
  local result answer key
  while :; do
    # Only this check: the others have nothing to look at yet.
    mapfile -t result < <(PINECOMM_DOCTOR_SKIP=packages,ffmpeg,whisper,running,service,linger,tailscale,recall check_result assistant)
    ((${#result[@]})) || die "server.py doctor didn't run. Try it: .venv/bin/python server.py doctor"
    if [[ ${result[0]} == ok ]]; then
      say "OK: ${result[1]}."
      return
    fi
    say "Problem: ${result[1]}."
    say "Fix: ${result[2]}."
    [[ $YES == 0 ]] || die "Stopped, because the assistant test failed. Fix it and run ./install.sh again.
To change the settings: ./install.sh --reconfigure"
    read_answer answer "[r]etry, change the [a]ddress, [m]odel or [k]ey, [c]ontinue anyway, or [q]uit? "
    case $answer in
      a* | A* | m* | M* | k* | K*)
        SET=()
        case $answer in
          a* | A*) key=PINECOMM_API_BASE; read_answer "SET[$key]" "Address: "; clean_api_base ;;
          m* | M*) key=PINECOMM_MODEL; read_answer "SET[$key]" "Model: " ;;
          *) key=PINECOMM_API_KEY; read_key "API key: " ;;
        esac
        [[ -n ${SET[$key]} ]] || continue
        if [[ $CONFIG_SAFE == 0 ]]; then
          backup_config
          CONFIG_SAFE=1
          say "Your settings from before are in config.env.bak."
        fi
        put_settings "$key"
        ;;
      c* | C*) warn "PineComm will answer once your assistant does."; return ;;
      q* | Q*) die "Stopped. Run ./install.sh again when you're ready." ;;
    esac
  done
}

setup_whisper() {
  [[ $WHISPER == 1 ]] || return 0
  step "Getting the speech model (about 145 MB for the usual one, downloaded once)..."
  # Loading it also proves it runs on this computer.
  (cd "$APP_DIR" && HF_HUB_VERBOSITY=error "$PY" -c 'import server; server.get_model()') ||
    warn "that didn't work. PineComm tries again when it starts."
}

setup_service() {
  [[ $SERVICE == 1 ]] || return 0
  step "Setting up the background service..."
  if unit_exists && [[ $REPLACE_UNIT == 0 ]]; then
    say "Already there, and it uses this folder."
  else
    mkdir -p "$UNIT_DIR"
    if [[ -e $UNIT ]]; then
      local backup
      backup=$UNIT.bak-$(date +%Y%m%d-%H%M%S)
      mv "$UNIT" "$backup"
      say "The old service file is now $backup"
    fi
    cat >"$UNIT" <<UNIT_FILE
# Written by PineComm's install.sh
[Unit]
Description=PineComm walkie-talkie

[Service]
WorkingDirectory=$APP_DIR
ExecStart="$PY" server.py
Restart=always
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
UNIT_FILE
    systemctl --user daemon-reload
  fi
  systemctl --user enable --quiet pinecomm
  systemctl --user restart pinecomm
  wait_healthy
  say "PineComm is running."

  [[ $(loginctl show-user "$ME" -p Linger --value 2>/dev/null) != yes ]] || return 0
  ask_yes "Keep PineComm running after you log out?" y || return 0
  loginctl --no-ask-password enable-linger "$ME" 2>/dev/null && return 0
  if [[ $YES == 0 ]] && ask_yes "That needs admin rights. Run: sudo loginctl enable-linger $ME ?" y; then
    as_root loginctl enable-linger "$ME" && return 0
  fi
  warn "PineComm will stop when you log out. To change that: sudo loginctl enable-linger $ME"
}

is_healthy() {
  local _
  for _ in {1..60}; do
    if curl -fs -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/health"; then return 0; fi
    sleep 0.5
  done
  journalctl --user -u pinecomm -n 15 -o cat --no-pager >&2 || true
  return 1
}

wait_healthy() {
  is_healthy || die "PineComm didn't start within 30 seconds. Its last log lines are above."
}

setup_tailscale() {
  [[ $TAILSCALE == 1 ]] || return 0
  step "Sharing it with your Tailscale devices..."
  if [[ $(share_state "$HTTPS_PORT") == ours ]]; then
    say "Already shared."
    return
  fi
  # `serve` keeps it inside the tailnet. Never use `funnel` here: that is the public internet.
  local log ok=0 try
  log=$(mktemp)
  for try in 1 2; do
    # If HTTPS is off for the tailnet, tailscale prints a link and waits for you to turn it on.
    if timeout --foreground 300 tailscale serve --bg --https="$HTTPS_PORT" "http://127.0.0.1:$PORT" 2>&1 | tee "$log"; then
      ok=1
      break
    fi
    if [[ $try == 2 ]] || ! grep -qiE 'denied|permission|operator' "$log"; then break; fi
    say "Tailscale only lets its operator share things. This makes you the operator, once:"
    say "  sudo tailscale set --operator=$ME"
    ask_yes "Run it now?" n || break
    as_root tailscale set --operator="$ME" || break
  done
  rm -f "$log"
  if [[ $ok == 0 || $(share_state "$HTTPS_PORT") != ours ]]; then
    die "Tailscale didn't share PineComm. Fix what it says above, then run ./install.sh again.
If it mentions HTTPS certificates: https://tailscale.com/kb/1153/enabling-https"
  fi
}

# setup_pin: ask for the page's PIN once. Later changes are made on the page, under Settings.
setup_pin() {
  local pin again
  if [[ -f $APP_DIR/pin.json ]]; then
    step "Keeping the page's PIN."
    return 0
  fi
  [[ $YES == 0 ]] || return 0
  step "A PIN for the page (each device enters it once)"
  say "Without one, anyone on your tailnet who opens the page can use your assistant."
  while :; do
    read_secret pin "PIN, 4 to 8 digits (leave blank for none): "
    if [[ -z $pin ]]; then
      say "No PIN. You can set one on the page later, under Settings."
      return 0
    fi
    if [[ ! $pin =~ ^[0-9]{4,8}$ ]]; then
      say "A PIN is 4 to 8 digits."
      continue
    fi
    read_secret again "The same PIN again: "
    [[ $pin == "$again" ]] && break
    say "Those two don't match."
  done
  printf '%s\n' "$pin" | "$PY" "$APP_DIR/server.py" set-pin --stdin || die "The PIN couldn't be saved."
  say "PIN saved."
}

finish() {
  local skip=(link) broken=0 link='' IFS=,
  [[ $SERVICE == 1 ]] || skip+=(token running service linger)
  [[ $TAILSCALE == 1 ]] || skip+=(tailscale)
  [[ $WHISPER == 1 ]] || skip+=(whisper)
  step "Checking everything..."
  PINECOMM_DOCTOR_SKIP="${skip[*]}" "$PY" "$APP_DIR/server.py" doctor || broken=1
  [[ $TAILSCALE == 0 ]] || link=$(ours 'print(s.phone_link())')

  say ""
  if [[ $SERVICE == 1 ]]; then
    say "PineComm is running."
  else
    say "PineComm is set up. Start it with:"
    say "  cd $(printf %q "$APP_DIR") && .venv/bin/python server.py"
  fi
  if [[ -n $link ]]; then
    say "On your iPhone, open:  $link"
    say "Then tap Share, then Add to Home Screen."
    say "Siri Shortcut guide:   $link/guide"
  elif [[ $TAILSCALE == 0 ]]; then
    say "To use it from your phone, share it with your Tailscale devices:"
    say "  tailscale serve --bg --https=${HTTPS_PORT:-8447} http://127.0.0.1:$PORT"
  fi
  say "Check it any time:     .venv/bin/python server.py doctor"
  return "$broken"
}

# --- ./install.sh --update ---
page_stamp() { sed -n 's/.*id="ver">\([^<]*\)<.*/\1/p' "$APP_DIR/index.html" | head -n 1; }

# service_is_ours: is there a background service, and is it for this folder?
service_is_ours() {
  command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1 && unit_exists && unit_is_here
}

check_update() {
  step "Looking for a new version..."
  command -v git >/dev/null || die "Updating needs git. Install it, then try again."
  [[ $(git rev-parse --show-toplevel 2>/dev/null) == "$APP_DIR" ]] ||
    die "This folder didn't come from git clone, so it can't update itself. Download the new version instead."
  local changed
  changed=$(git status --porcelain --untracked-files=no)
  [[ -z $changed ]] || die "These PineComm files have been changed here, and an update could lose that:
$changed
Commit them or undo them (git checkout -- FILE), then try again."
  git rev-parse --abbrev-ref '@{upstream}' >/dev/null 2>&1 ||
    die "This copy isn't on a branch that follows a remote one, so there's nothing to update from. Usually: git switch main"
  if ! venv_works || ! find_python; then die "PineComm isn't installed here yet. Run ./install.sh first."; fi
  PORT=$(get_setting PINECOMM_PORT)
  PORT=${PORT:-8790}
}

# go_back COMMIT WHY: undo an update that doesn't work. check_update made sure there's no other work here to lose.
go_back() {
  step "Going back to the version from before..."
  git reset --quiet --hard "$1"
  setup_packages
  if service_is_ours; then
    systemctl --user restart pinecomm
    is_healthy || die "$2 The version from before didn't start either. Run ./install.sh to repair it."
  fi
  die "$2 PineComm is back on $(page_stamp)."
}

do_update() {
  local old new before failed skip=()
  old=$(page_stamp)
  before=$(git rev-parse HEAD)
  git pull --ff-only --quiet || die "The update didn't download (see above). Nothing was changed."
  new=$(page_stamp)
  # In a subshell with its own -e: inside an `if`, bash would carry on past a failed step.
  set +e
  (set -e; setup_packages)
  failed=$?
  set -e
  [[ $failed == 0 ]] || go_back "$before" "The Python packages for $new didn't install."
  if service_is_ours; then
    step "Restarting PineComm..."
    systemctl --user restart pinecomm || true
    is_healthy || go_back "$before" "$new didn't start."
  else
    skip=(running service linger)
    warn "there's no background service for this folder. If PineComm is running, restart it by hand."
  fi
  step "Checking everything..."
  local IFS=, broken=0
  PINECOMM_DOCTOR_SKIP="${skip[*]}" "$PY" "$APP_DIR/server.py" doctor || broken=1
  if [[ $old == "$new" ]]; then step "PineComm is up to date ($new)."; else step "Updated PineComm: $old -> $new."; fi
  return "$broken"
}

# --- ./install.sh --uninstall ---
do_uninstall() {
  local port='' shared='' holder file kept=()
  find_python || die "Python 3.10 or newer is needed to check what Tailscale is sharing."
  PORT=$(get_setting PINECOMM_PORT)
  PORT=${PORT:-8790}
  step "This stops PineComm, and removes its background service and its Tailscale share."
  say "Your settings, messages and files stay where they are."
  # With --yes that's already answered.
  [[ $YES == 1 ]] || ask_yes "Go ahead?" n || die "Nothing was changed."

  holder=$(port_holder)  # look before stopping it
  if service_is_ours; then
    file=$(systemctl --user show pinecomm -p FragmentPath --value)
    systemctl --user disable --now --quiet pinecomm
    rm -f -- "$file"
    systemctl --user daemon-reload
    systemctl --user reset-failed pinecomm 2>/dev/null || true
    say "Removed the background service."
  else
    say "No background service for this folder."
  fi

  if [[ $holder == pinecomm || $holder == other ]]; then
    warn "something else is using port $PORT now, so its Tailscale share is left alone."
  elif command -v tailscale >/dev/null; then
    shared=$(ours 'print(*sorted(p for p, kind in (s.tailscale_shares()[0] or {}).items() if kind in ("ours", "public")))')
  fi
  # shellcheck disable=SC2086  # a list of ports
  for port in $shared; do
    if tailscale serve --https="$port" off; then
      say "Stopped sharing on Tailscale port $port."
    else
      warn "couldn't stop sharing. Run: sudo tailscale serve --https=$port off"
    fi
  done
  [[ -n $shared ]] || say "No Tailscale share to remove."

  step "Kept, with the command to delete each:"
  for file in config.env config.env.bak token.txt pin.json sessions.json hub_keys.json members.json prompt.txt replies.json conversation.json memory_mode.txt media .venv; do
    if [[ -e $APP_DIR/$file ]]; then kept+=("$APP_DIR/$file"); fi
  done
  for file in "${HF_HUB_CACHE:-${HF_HOME:-$HOME/.cache/huggingface}/hub}"/models--Systran--faster-whisper-*; do
    if [[ -e $file ]]; then kept+=("$file"); fi
  done
  for file in ${kept[@]+"${kept[@]}"}; do say "  rm -rf $(printf %q "$file")"; done
  say "(The faster-whisper folders hold the speech model. Other programs may use them too.)"
  say "Or everything in this folder at once:"
  say "  rm -rf $(printf %q "$APP_DIR")"
}

# The whole install, in order. Everything up to check_share only looks.
STEPS=(check_system check_service check_port check_share
  setup_packages setup_config setup_pin test_assistant setup_whisper setup_service setup_tailscale finish)
UPDATE_STEPS=(check_update do_update)
UNINSTALL_STEPS=(do_uninstall)

main() {
  local current
  umask 077
  cd "$APP_DIR"
  # Another program's Python settings (a Hermes terminal has them) would break ours.
  unset PYTHONPATH PYTHONHOME VIRTUAL_ENV
  parse_args "$@"
  case $ACTION in
    update) STEPS=("${UPDATE_STEPS[@]}") ;;
    uninstall) STEPS=("${UNINSTALL_STEPS[@]}") ;;
  esac
  for current in "${STEPS[@]}"; do "$current"; done
}

# On one line with exit, so bash has read all of this file before an update can change it.
main "$@"; exit
