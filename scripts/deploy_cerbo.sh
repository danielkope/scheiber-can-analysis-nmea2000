#!/usr/bin/env bash
# Deploy this checkout's cerbo/ package to the Cerbo GX and run its installer.
#
# What it does, in order:
#   1. local checks: Python compiles, shell scripts parse, Node-RED flows are
#      valid JSON, bridge.py matches the hash pinned in install.sh, unit tests
#      (skip with --skip-tests);
#   2. asks for confirmation (skip with --yes);
#   3. opens ONE SSH connection (key, ssh.pass, or typed password) that every
#      later step reuses, and refuses to go on while Victron has a generator
#      run active (/Start=1 or ManualStart=1; override with
#      --allow-generator-run): a restart can lose track of a real run;
#   4. backs up the installed package and the Node-RED flows on the Cerbo
#      (/data/scheiber-gx-backups, newest 5 kept);
#   5. uploads cerbo/ to /data/scheiber-gx-installer and checks the upload;
#   6. runs install.sh there with this vessel's settings -- local files only,
#      it never falls back to downloading from GitHub;
#   7. shows service status, D-Bus health and recent log lines.
#
# Usage:
#   scripts/deploy_cerbo.sh                 # check, confirm, deploy, verify
#   scripts/deploy_cerbo.sh --status        # only the step-7 health report
#   scripts/deploy_cerbo.sh --dry-run       # print what would run on the Cerbo
#   scripts/deploy_cerbo.sh --host 192.168.1.50 --yes --skip-tests
#   scripts/deploy_cerbo.sh --allow-generator-run   # deploy during a real run
#
# Authentication, first that works:
#   - an SSH key the Cerbo accepts (recommended);
#   - the password in ./ssh.pass (git-ignored; keep it chmod 600), passed to
#     ssh through SSH_ASKPASS -- never on a command line or in the environment;
#   - typing the password once.
#
# Settings (environment overrides):
#   CERBO_HOST (venus.local)  CERBO_USER (root)  CERBO_PASS_FILE (./ssh.pass)
#   CAN_IF CAN_USB_SERIAL CAN_USB_VENDOR_ID CAN_USB_PRODUCT_ID CAN_BITRATE
#   SWITCH_TX_ENABLED SWITCH_RTR_ENABLED SWITCH_BILGE_AUTO_RESTORE
#   (defaults below are this vessel's documented values).

set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PACKAGE="$REPO/cerbo"

HOST="${CERBO_HOST:-venus.local}"
SSH_USER="${CERBO_USER:-root}"
PASS_FILE="${CERBO_PASS_FILE:-$REPO/ssh.pass}"
REMOTE_DIR="/data/scheiber-gx-installer"
BACKUP_DIR="/data/scheiber-gx-backups"
BACKUPS_KEPT=5

CAN_IF="${CAN_IF:-auto}"
CAN_USB_SERIAL="${CAN_USB_SERIAL:-0025003C5457530220383638}"
CAN_USB_VENDOR_ID="${CAN_USB_VENDOR_ID:-1d50}"
CAN_USB_PRODUCT_ID="${CAN_USB_PRODUCT_ID:-606f}"
CAN_BITRATE="${CAN_BITRATE:-250000}"
SWITCH_TX_ENABLED="${SWITCH_TX_ENABLED:-1}"
SWITCH_RTR_ENABLED="${SWITCH_RTR_ENABLED:-1}"
SWITCH_BILGE_AUTO_RESTORE="${SWITCH_BILGE_AUTO_RESTORE:-1}"

DRY_RUN=0
STATUS_ONLY=0
ASSUME_YES=0
RUN_TESTS=1
ALLOW_GENERATOR_RUN=0

usage() {
    sed -n '2,/^set -euo/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --host) HOST="$2"; shift 2 ;;
        --user) SSH_USER="$2"; shift 2 ;;
        --pass-file) PASS_FILE="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        --status) STATUS_ONLY=1; shift ;;
        --yes|-y) ASSUME_YES=1; shift ;;
        --skip-tests) RUN_TESTS=0; shift ;;
        --allow-generator-run) ALLOW_GENERATOR_RUN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done

TARGET="$SSH_USER@$HOST"
step() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# SSH: one master connection, reused by every step.
# ---------------------------------------------------------------------------
WORK="$(mktemp -d "${TMPDIR:-/tmp}/deploy-cerbo.XXXXXX")"
chmod 700 "$WORK"
CONTROL="$WORK/cm"
SSH_OPTS=(
    -o ControlPath="$CONTROL"
    -o ConnectTimeout=10
    -o ServerAliveInterval=15
    -o StrictHostKeyChecking=accept-new
)

cleanup() {
    if [ -S "$CONTROL" ]; then
        ssh "${SSH_OPTS[@]}" -O exit "$TARGET" >/dev/null 2>&1 || true
    fi
    rm -rf "$WORK"
}
trap cleanup EXIT

use_password_file() {
    [ -n "$PASS_FILE" ] && [ -f "$PASS_FILE" ] || return 1
    [ -r "$PASS_FILE" ] || die "$PASS_FILE is not readable"
    case "$PASS_FILE" in *"'"*) die "the password file path must not contain a single quote" ;; esac
    local mode
    mode="$(stat -f '%Lp' "$PASS_FILE" 2>/dev/null || stat -c '%a' "$PASS_FILE")"
    case "$mode" in
        600|400) ;;
        *) echo "WARNING: $PASS_FILE is readable by other users (mode $mode); run: chmod 600 '$PASS_FILE'" >&2 ;;
    esac
    # The askpass helper prints the file; the password itself never appears
    # in a command line, the environment or this script's output.
    printf '%s\n' '#!/bin/sh' "exec head -n 1 '$PASS_FILE'" > "$WORK/askpass"
    chmod 700 "$WORK/askpass"
    export SSH_ASKPASS="$WORK/askpass" SSH_ASKPASS_REQUIRE=force DISPLAY="${DISPLAY:-:0}"
    SSH_OPTS+=(-o NumberOfPasswordPrompts=1)
    return 0
}

connect() {
    if [ "$DRY_RUN" = 1 ]; then
        echo "[dry-run] ssh $TARGET (master connection)"
        return
    fi
    if use_password_file; then
        echo "Connecting to $TARGET (SSH key, else the password in $(basename "$PASS_FILE"))"
    else
        echo "Connecting to $TARGET (SSH key, else type the password once)"
    fi
    ssh "${SSH_OPTS[@]}" -o ControlMaster=yes -o ControlPersist=600 -fN "$TARGET" \
        || die "could not connect to $TARGET"
}

# remote <command>: run a shell command on the Cerbo over the master connection.
remote() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '[dry-run] on %s:\n%s\n' "$TARGET" "$1" | sed 's/^/    /'
        return 0
    fi
    ssh "${SSH_OPTS[@]}" "$TARGET" "$1"
}

# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------
local_checks() {
    step "Local checks"
    command -v python3 >/dev/null || die "python3 not found"
    python3 -m py_compile "$PACKAGE"/*.py
    for f in "$PACKAGE/install.sh" "$PACKAGE/uninstall.sh" "$PACKAGE"/service*/run "$PACKAGE"/service-n2k/log/run; do
        sh -n "$f" || die "shell syntax error in $f"
    done
    for f in "$PACKAGE"/node-red-*.json; do
        python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$f" || die "invalid JSON: $f"
    done
    local pinned actual
    pinned="$(sed -n 's/^EXPECTED_BRIDGE_SHA256="\([0-9a-f]*\)"$/\1/p' "$PACKAGE/install.sh")"
    actual="$(shasum -a 256 "$PACKAGE/bridge.py" | awk '{print $1}')"
    [ -n "$pinned" ] && [ "$pinned" = "$actual" ] \
        || die "bridge.py SHA-256 $actual does not match install.sh ($pinned); the installer would refuse it"
    echo "Sources compile, scripts parse, flows are valid JSON, bridge.py hash matches."
    if [ "$RUN_TESTS" = 1 ]; then
        echo "Running unit tests (skip with --skip-tests)..."
        local log="$WORK/tests.log"
        if ! (cd "$REPO" && python3 -m unittest discover -s tests -p 'test_*.py') >"$log" 2>&1; then
            # The anchor-watch test needs pytest; any other failure stops the deploy.
            grep -E '^(ERROR|FAIL):' "$log" | grep -v 'test_anchor_watch_service' > "$WORK/failures" || true
            if [ -s "$WORK/failures" ]; then
                cat "$WORK/failures" >&2
                die "unit tests failed (full log: rerun python3 -m unittest discover -s tests)"
            fi
        fi
        grep -E '^Ran ' "$log" || true
    fi
}

describe_source() {
    if git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
        local commit branch dirty
        commit="$(git -C "$REPO" rev-parse --short HEAD)"
        branch="$(git -C "$REPO" rev-parse --abbrev-ref HEAD)"
        dirty="$(git -C "$REPO" status --porcelain -- cerbo | wc -l | tr -d ' ')"
        if [ "$dirty" != 0 ]; then
            echo "$branch@$commit + $dirty uncommitted change(s) in cerbo/"
        else
            echo "$branch@$commit"
        fi
    else
        echo "unknown (not a git checkout)"
    fi
}

confirm() {
    local source="$1"
    cat <<EOF

About to deploy to $TARGET:
  source:           $source
  CAN:              $CAN_IF, USB serial ${CAN_USB_SERIAL:-unpinned}, $CAN_BITRATE bit/s
  switch CAN TX:    $SWITCH_TX_ENABLED   RTR sync: $SWITCH_RTR_ENABLED   bilge watchdog: $SWITCH_BILGE_AUTO_RESTORE
The installer restarts scheiber-gx, scheiber-switch, scheiber-n2k, Node-RED
and the VE.Can services; switch control and alarms pause for about a minute.
EOF
    [ "$ASSUME_YES" = 1 ] && return 0
    [ "$DRY_RUN" = 1 ] && return 0
    printf 'Continue? [y/N] '
    local answer
    read -r answer
    case "$answer" in y|Y|yes|YES) ;; *) echo "Cancelled."; exit 1 ;; esac
}

remote_checks() {
    step "Checking the Cerbo"
    remote '
set -e
[ -d /opt/victronenergy ] || { echo "ERROR: this does not look like Venus OS" >&2; exit 1; }
[ "$(id -u)" = 0 ] || { echo "ERROR: need root" >&2; exit 1; }
printf "Venus OS %s, " "$(cat /opt/victronenergy/version 2>/dev/null | head -n 2 | tr "\n" " ")"
df -h /data | awk "NR==2 {print \$4 \" free on /data\"}"
'
    generator_check
}

# The installer restarts the bridge, which comes up with /Start=0.  While
# Victron's generator manager wants a run (ManualStart=1 or an automatic
# condition), it writes /Start=1 again about a second later.  Bridge 5.12.0
# and older then send a CAN START, which really starts a generator that is off
# (e.g. the false manual run 5.12.0 adopted on shore power).  5.12.1 holds it
# until the physical state is known, but sees a run only while the House is on
# Generator: with the House on Shore/OFF it clears Victron's manual run while
# the generator keeps running.
generator_check() {
    local rc=0
    remote '
# Keep only the value itself (GetValue may quote strings).
v() { dbus -y "$1" "$2" GetValue 2>/dev/null | tr -cd "A-Za-z0-9_?" ; }
G=com.victronenergy.genset.scheiber
start=$(v $G /Start); state=$(v $G /Scheiber/State)
active=0
[ "$start" = 1 ] && active=1
manual=
for m in $(dbus -y 2>/dev/null | grep "^com.victronenergy.generator.startstop"); do
    value=$(v "$m" /ManualStart)
    manual="$manual${manual:+,}${value:-?}"
    [ "$value" = 1 ] && active=1
done
echo "generator: bridge state ${state:-?}, genset /Start=${start:-?}, Victron ManualStart=${manual:-?}"
[ "$active" = 0 ] || exit 3
' || rc=$?
    case "$rc" in
        0) ;;
        3)
            if [ "$ALLOW_GENERATOR_RUN" = 1 ]; then
                echo "WARNING: Victron has a generator run active; continuing (--allow-generator-run)."
            else
                die "Victron has a generator run active (/Start=1 or ManualStart=1).
The installer restarts the bridge.
  - Generator off (a false run): press Stop on the Victron Generator page,
    then deploy again. Bridge 5.12.0 and older would otherwise send a real
    START on restart; 5.12.1 and later clear the false run themselves.
  - Generator really running: better deploy after it has stopped. With
    --allow-generator-run bridge 5.12.1 picks the run up again only if the
    House is on Generator; on Shore/OFF it cannot see it and clears Victron's
    manual run (no START or STOP is sent; stop it at the Scheiber panel)."
            fi
            ;;
        *) die "could not read the generator state on the Cerbo (exit $rc)" ;;
    esac
}

backup() {
    step "Backing up the installed package and Node-RED flows"
    remote "
set -e
mkdir -p '$BACKUP_DIR'
stamp=\$(date +%Y%m%d-%H%M%S)
set --
[ -d /data/scheiber-gx ] && set -- \"\$@\" scheiber-gx
[ -f /data/home/nodered/.node-red/flows.json ] && set -- \"\$@\" home/nodered/.node-red/flows.json
if [ \$# -eq 0 ]; then echo 'Nothing installed yet; no backup needed.'; exit 0; fi
# The services keep rewriting their status files: GNU tar then exits 1
# (\"file changed as we read it\"), which is harmless; 2 is a real error.
quiet=
tar --version 2>/dev/null | grep -q GNU && quiet=--warning=no-file-changed
rc=0
tar -czf '$BACKUP_DIR'/backup-\$stamp.tgz \$quiet -C /data --exclude='*.log' --exclude='*.log.*' --exclude='.install-new' --exclude='supervise' \"\$@\" || rc=\$?
if [ \$rc -gt 1 ]; then rm -f '$BACKUP_DIR'/backup-\$stamp.tgz; exit \$rc; fi
echo \"Saved $BACKUP_DIR/backup-\$stamp.tgz (\$(du -h '$BACKUP_DIR'/backup-\$stamp.tgz | cut -f1))\"
ls -1t '$BACKUP_DIR'/backup-*.tgz | tail -n +$((BACKUPS_KEPT + 1)) | xargs -r rm -f
"
}

upload() {
    step "Uploading cerbo/ to $REMOTE_DIR"
    local archive="$WORK/cerbo.tgz"
    # COPYFILE_DISABLE / --no-xattrs: no macOS ._ files or xattr headers.
    COPYFILE_DISABLE=1 tar -C "$PACKAGE" --no-xattrs --exclude '__pycache__' --exclude '.DS_Store' \
        -czf "$archive" .
    local local_sha
    local_sha="$(shasum -a 256 "$PACKAGE/bridge.py" | awk '{print $1}')"
    if [ "$DRY_RUN" = 1 ]; then
        echo "[dry-run] would stream $(du -h "$archive" | cut -f1) archive ($(tar -tzf "$archive" | grep -vc '/$') files) to $TARGET:$REMOTE_DIR"
        return
    fi
    ssh "${SSH_OPTS[@]}" "$TARGET" "
set -e
rm -rf '$REMOTE_DIR.new'
mkdir -p '$REMOTE_DIR.new'
tar -xzf - -C '$REMOTE_DIR.new'
rm -rf '$REMOTE_DIR'
mv '$REMOTE_DIR.new' '$REMOTE_DIR'
chmod 755 '$REMOTE_DIR/install.sh' '$REMOTE_DIR/uninstall.sh'
[ \"\$(sha256sum '$REMOTE_DIR/bridge.py' | cut -d' ' -f1)\" = '$local_sha' ] || { echo 'ERROR: upload corrupted (bridge.py hash)' >&2; exit 1; }
echo \"Uploaded \$(find '$REMOTE_DIR' -type f | wc -l) files.\"
" < "$archive"
}

run_installer() {
    step "Running install.sh on the Cerbo"
    local source="$1"
    # RAW_BASE points nowhere: a file missing from the upload must fail the
    # install instead of silently pulling a different version from GitHub.
    remote "
set -e
cd '$REMOTE_DIR'
CAN_IF='$CAN_IF' \\
CAN_USB_SERIAL='$CAN_USB_SERIAL' \\
CAN_USB_VENDOR_ID='$CAN_USB_VENDOR_ID' \\
CAN_USB_PRODUCT_ID='$CAN_USB_PRODUCT_ID' \\
CAN_BITRATE='$CAN_BITRATE' \\
SWITCH_TX_ENABLED='$SWITCH_TX_ENABLED' \\
SWITCH_RTR_ENABLED='$SWITCH_RTR_ENABLED' \\
SWITCH_BILGE_AUTO_RESTORE='$SWITCH_BILGE_AUTO_RESTORE' \\
RAW_BASE='file:///nonexistent-local-deploy-only' \\
./install.sh
printf '%s\n' 'source: $source' \"deployed: \$(date '+%Y-%m-%d %H:%M:%S %Z')\" > /data/scheiber-gx/DEPLOYED_FROM
"
}

status() {
    step "Health check on $TARGET"
    remote '
SVSTAT=$(command -v svstat 2>/dev/null)
for c in /command/svstat /usr/bin/svstat /bin/svstat /sbin/svstat; do
    [ -n "$SVSTAT" ] || { [ -x "$c" ] && SVSTAT=$c; }
done
for s in /service/scheiber-gx /service/scheiber-switch /service/scheiber-n2k; do
    if [ ! -e "$s" ]; then echo "$s: missing"
    elif [ -n "$SVSTAT" ]; then "$SVSTAT" "$s" 2>&1
    else echo "$s: present (svstat not found)"
    fi
done
echo "processes:"
ps | grep -E "bridge\.py|switch_service\.py|nmea2000_bridge\.py" | grep -v grep | sed "s/^/  /"
printf "%-26s %s\n" "Scheiber CAN interface" "$(cat /run/scheiber-can-if 2>/dev/null || echo "not published yet")"
[ -f /data/scheiber-gx/DEPLOYED_FROM ] && sed "s/^/  /" /data/scheiber-gx/DEPLOYED_FROM
get() { dbus -y "$1" "$2" GetValue 2>/dev/null || echo "?"; }
SW=com.victronenergy.switch.scheiber
echo
echo "switch service $(get $SW /Mgmt/ProcessVersion): connected=$(get $SW /Connected), synchronized outputs=$(get $SW /Scheiber/SynchronizedOutputCount)/12"
for b in bilge_port bilge_starboard; do
    echo "  $b: mode=$(get $SW /SwitchableOutput/$b/Scheiber/Mode) auto-restore-in=$(get $SW /SwitchableOutput/$b/Scheiber/AutoRestoreIn)s"
done
echo "  bilge watchdog enabled=$(get $SW /Scheiber/BilgeAutoRestore/Enabled) paused-minutes=$(get $SW /Scheiber/BilgeAutoRestore/PauseMinutes)"
echo "genset bridge $(get com.victronenergy.genset.scheiber /Mgmt/ProcessVersion): connected=$(get com.victronenergy.genset.scheiber /Connected)"
for f in bridge.log switch.log; do
    echo; echo "--- last lines of /data/scheiber-gx/$f"; tail -n 12 "/data/scheiber-gx/$f" 2>/dev/null
done
echo; echo "--- last lines of the scheiber-n2k log"
if [ -f /var/log/scheiber-n2k/current ]; then
    tail -n 8 /var/log/scheiber-n2k/current | (tai64nlocal 2>/dev/null || cat)
else
    echo "(no n2k log found)"
fi
'
}

# ---------------------------------------------------------------------------
if [ "$STATUS_ONLY" = 1 ]; then
    connect
    status
    exit 0
fi

local_checks
SOURCE="$(describe_source)"
confirm "$SOURCE"
connect
remote_checks
backup || die "backup failed; nothing was changed on the Cerbo"
upload || die "upload failed; the installed version is unchanged"
run_installer "$SOURCE" || die "install.sh failed (output above). It stages and checks everything before replacing files, so an early failure leaves the old version running; check with: $0 --status"
if [ "$DRY_RUN" = 0 ]; then
    echo "Waiting 20 s for the services to settle..."
    sleep 20
fi
status
step "Done"
cat <<EOF
To roll back, redeploy an older checkout, or restore the backup taken above:
  ssh $TARGET 'ls -t $BACKUP_DIR'
  ssh $TARGET 'tar -xzf $BACKUP_DIR/<backup>.tgz -C /data && svc -t /service/scheiber-gx /service/scheiber-switch /service/scheiber-n2k /service/node-red-venus'
EOF
