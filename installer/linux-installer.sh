#!/bin/sh
# Self-contained source installer for Time Tracker on Linux.
# Python dependencies are downloaded by pip into an isolated per-user venv.
set -eu

APP_VERSION='@@VERSION@@'
PAYLOAD_SHA256='@@PAYLOAD_SHA256@@'
INSTALL_ID=time-tracker-sh-v1
PAYLOAD_MARKER=__TIME_TRACKER_PAYLOAD_BELOW__

usage() {
    cat <<EOF
Time Tracker $APP_VERSION — per-user Linux installer

Usage:
  sh $0 [--prefix /absolute/path] [--autostart]
  sh $0 --verify
  sh $0 --uninstall [--prefix /absolute/path] [--yes]
  sh $0 --help

Options:
  --prefix DIR   Application directory (default: ~/.local/lib/time-tracker).
  --autostart    Start the tray application at graphical session login.
  --verify       Verify and unpack-test the embedded source archive only.
  --uninstall    Remove application files, preserving the runtime directory.
  --yes          Confirm non-interactive uninstall.
  --help         Show this help.

Requires Linux, Python 3.12 or 3.13 (including venv and pip), and network
access for Python dependencies. No sudo or system package changes are used.
Runtime data stays separate at \$XDG_DATA_HOME/TimeTracker, or ~/.local/share/TimeTracker.
EOF
}

log() {
    printf '%s\n' "Time Tracker: $*"
}

die() {
    printf '%s\n' "Time Tracker: $*" >&2
    exit 1
}

if [ "${HOME:-}" = "" ]; then
    die "HOME is not set"
fi
PREFIX="$HOME/.local/lib/time-tracker"
ACTION=install
AUTOSTART=0
ASSUME_YES=0
while [ "$#" -gt 0 ]; do
    case $1 in
        --prefix)
            [ "$#" -ge 2 ] || die "--prefix requires a directory"
            PREFIX=$2
            shift 2
            ;;
        --prefix=*)
            PREFIX=${1#*=}
            shift
            ;;
        --autostart)
            AUTOSTART=1
            shift
            ;;
        --uninstall)
            ACTION=uninstall
            shift
            ;;
        --verify)
            ACTION=verify
            shift
            ;;
        --yes|-y)
            ASSUME_YES=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            usage >&2
            exit 2
            ;;
    esac
done

case $PREFIX in
    /*) ;;
    *) die "--prefix must be an absolute path" ;;
esac
case $PREFIX in
    *'
'*) die "--prefix must not contain newlines" ;;
esac
command -v realpath >/dev/null 2>&1 || die "required command not found: realpath"
PREFIX=$(realpath -m -- "$PREFIX")
HOME_DIR=$(realpath -m -- "$HOME")
[ "$PREFIX" != "/" ] && [ "$PREFIX" != "$HOME_DIR" ] || die "unsafe installation prefix"
BIN_DIR="$HOME/.local/bin"
DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
CONFIG_HOME=${XDG_CONFIG_HOME:-"$HOME/.config"}
RUNTIME_DIR=$(realpath -m -- "${TIME_TRACKER_HOME:-$DATA_HOME/TimeTracker}")
paths_overlap() {
    case $1 in /|//) return 0 ;; esac
    case $2 in /|//) return 0 ;; esac
    [ "$1" = "$2" ] && return 0
    case $1 in "$2"/*) return 0 ;; esac
    case $2 in "$1"/*) return 0 ;; esac
    return 1
}
if [ "$ACTION" != "verify" ] && paths_overlap "$PREFIX" "$RUNTIME_DIR"; then
    die "application prefix and runtime directory must be disjoint (prefix=$PREFIX runtime=$RUNTIME_DIR)"
fi

if [ "$(uname -s)" != "Linux" ] && [ "$ACTION" != "verify" ]; then
    die "this installer supports Linux only"
fi
if [ "$ACTION" = "uninstall" ]; then
    [ -x "$PREFIX/uninstall.sh" ] || die "no managed installation found in $PREFIX"
    if [ "$ASSUME_YES" -eq 1 ]; then
        exec "$PREFIX/uninstall.sh" --yes
    fi
    exec "$PREFIX/uninstall.sh"
fi

for COMMAND in awk base64 sha256sum tar tail realpath; do
    command -v "$COMMAND" >/dev/null 2>&1 || die "required command not found: $COMMAND"
done

TEMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/time-tracker-install.XXXXXX")
STAGE=
cleanup() {
    STATUS=$?
    trap - EXIT HUP INT TERM
    if [ -n "$STAGE" ] && [ -d "$STAGE" ]; then
        rm -rf -- "$STAGE"
    fi
    if [ -n "${TEMP_DIR:-}" ] && [ -d "$TEMP_DIR" ]; then
        rm -rf -- "$TEMP_DIR"
    fi
    exit "$STATUS"
}
trap cleanup EXIT HUP INT TERM

PAYLOAD_LINE=$(awk -v marker="$PAYLOAD_MARKER" '$0 == marker { print NR + 1; exit }' "$0")
[ -n "$PAYLOAD_LINE" ] || die "embedded archive marker is missing"
PAYLOAD="$TEMP_DIR/payload.tar.gz"
tail -n +"$PAYLOAD_LINE" "$0" | base64 -d > "$PAYLOAD"
ACTUAL_SHA256=$(sha256sum "$PAYLOAD" | awk '{ print $1 }')
[ "$ACTUAL_SHA256" = "$PAYLOAD_SHA256" ] || die "embedded archive checksum mismatch"
mkdir "$TEMP_DIR/source"
tar -xzf "$PAYLOAD" -C "$TEMP_DIR/source"
[ -f "$TEMP_DIR/source/pyproject.toml" ] || die "embedded archive is incomplete"
log "embedded source archive verified (SHA-256)"
if [ "$ACTION" = "verify" ]; then
    log "no files were installed"
    trap - EXIT HUP INT TERM
    rm -rf -- "$TEMP_DIR"
    exit 0
fi

find_python() {
    for CANDIDATE in "${PYTHON:-}" python3.13 python3.12 python3; do
        [ -n "$CANDIDATE" ] || continue
        if command -v "$CANDIDATE" >/dev/null 2>&1; then
            PYTHON_PATH=$(command -v "$CANDIDATE")
            if "$PYTHON_PATH" -c 'import sys; raise SystemExit(not ((3, 12) <= sys.version_info[:2] < (3, 14)))' >/dev/null 2>&1; then
                printf '%s\n' "$PYTHON_PATH"
                return 0
            fi
        fi
    done
    return 1
}
PYTHON_BIN=$(find_python) || die "Python 3.12 or 3.13 is required (install it together with venv and pip)"
log "using $PYTHON_BIN"

APPLICATIONS_DIR="$DATA_HOME/applications"
DESKTOP_FILE="$APPLICATIONS_DIR/time-tracker.desktop"
AUTOSTART_FILE="$CONFIG_HOME/autostart/time-tracker.desktop"
if [ -f "$AUTOSTART_FILE" ] && grep -q "^X-TimeTracker-Installer=$INSTALL_ID$" "$AUTOSTART_FILE"; then
    AUTOSTART=1
fi

if [ -e "$PREFIX" ]; then
    [ -d "$PREFIX" ] || die "installation prefix is not a directory: $PREFIX"
    if [ ! -f "$PREFIX/.time-tracker-installation" ] || ! grep -q "^$INSTALL_ID " "$PREFIX/.time-tracker-installation"; then
        die "refusing to write into an unrecognized directory: $PREFIX"
    fi
fi

check_link_destination() {
    LINK=$1
    EXPECTED=$2
    if [ -L "$LINK" ]; then
        [ "$(readlink "$LINK")" = "$EXPECTED" ] || die "link belongs to another application: $LINK"
    elif [ -e "$LINK" ]; then
        die "refusing to replace existing file: $LINK"
    fi
}
check_marked_destination() {
    FILE=$1
    if [ -e "$FILE" ] && { [ ! -f "$FILE" ] || ! grep -q "^X-TimeTracker-Installer=$INSTALL_ID$" "$FILE"; }; then
        die "refusing to replace an unowned desktop entry: $FILE"
    fi
}
check_link_destination "$BIN_DIR/time-tracker-ui" "$PREFIX/current/bin/time-tracker-ui"
check_link_destination "$BIN_DIR/time-tracker-api" "$PREFIX/current/bin/time-tracker-api"
check_link_destination "$BIN_DIR/time-tracker-uninstall" "$PREFIX/uninstall.sh"
check_marked_destination "$DESKTOP_FILE"
if [ "$AUTOSTART" -eq 1 ]; then
    check_marked_destination "$AUTOSTART_FILE"
fi

mkdir -p "$PREFIX/releases" "$BIN_DIR" "$APPLICATIONS_DIR"
if [ "$AUTOSTART" -eq 1 ]; then
    mkdir -p "$CONFIG_HOME/autostart"
fi
if [ ! -f "$PREFIX/.time-tracker-installation" ]; then
    printf '%s version=%s\n' "$INSTALL_ID" "$APP_VERSION" > "$PREFIX/.time-tracker-installation"
fi

RELEASE="$PREFIX/releases/$APP_VERSION"
STAGE="$PREFIX/releases/.$APP_VERSION.new.$$"
BACKUP="$PREFIX/releases/.$APP_VERSION.old.$$"
[ ! -e "$STAGE" ] && [ ! -e "$BACKUP" ] || die "temporary installation path already exists"
mkdir "$STAGE"

log "creating isolated virtual environment"
if ! "$PYTHON_BIN" -m venv "$STAGE/venv"; then
    die "could not create venv; install the Python venv/ensurepip package for your distribution"
fi
log "installing application and Python dependencies (network access required)"
"$STAGE/venv/bin/python" -m pip install --disable-pip-version-check --no-input "$TEMP_DIR/source"

cp -R "$TEMP_DIR/source/assets" "$STAGE/assets"
cp "$TEMP_DIR/source/README.md" "$TEMP_DIR/source/LICENSE" "$STAGE/"
mkdir "$STAGE/bin"
sed 's|@@MODULE@@|time_tracker.ui.__main__|g' "$TEMP_DIR/source/installer/linux-launcher.sh" > "$STAGE/bin/time-tracker-ui"
sed 's|@@MODULE@@|time_tracker.api.__main__|g' "$TEMP_DIR/source/installer/linux-launcher.sh" > "$STAGE/bin/time-tracker-api"
chmod 755 "$STAGE/bin/time-tracker-ui" "$STAGE/bin/time-tracker-api"

"$STAGE/venv/bin/python" -c 'import fastapi, pdfminer, psycopg, PySide6, time_tracker, tzdata, uvicorn; from time_tracker.ui.icons import icon_path; assert icon_path().is_file(); print("application modules and bundled icon verified")'

if [ -e "$RELEASE" ]; then
    mv "$RELEASE" "$BACKUP"
fi
mv "$STAGE" "$RELEASE"
STAGE=
ln -sfn "releases/$APP_VERSION" "$PREFIX/current"
cp "$TEMP_DIR/source/installer/linux-uninstall.sh" "$PREFIX/uninstall.sh"
chmod 755 "$PREFIX/uninstall.sh"
printf '%s version=%s\n' "$INSTALL_ID" "$APP_VERSION" > "$PREFIX/.time-tracker-installation"

link_launcher() {
    LINK=$1
    TARGET=$2
    if [ -L "$LINK" ]; then
        rm -f -- "$LINK"
    fi
    ln -s "$TARGET" "$LINK"
}
link_launcher "$BIN_DIR/time-tracker-ui" "$PREFIX/current/bin/time-tracker-ui"
link_launcher "$BIN_DIR/time-tracker-api" "$PREFIX/current/bin/time-tracker-api"
link_launcher "$BIN_DIR/time-tracker-uninstall" "$PREFIX/uninstall.sh"

# Desktop Entry Exec quoting: escape the four characters special to that format.
PREFIX_ESCAPED=$(printf '%s' "$PREFIX" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e 's/`/\\`/g' -e 's/\$/\\$/g')
DESKTOP_CONTENT="[Desktop Entry]
Type=Application
Version=1.0
Name=Time Tracker
Comment=Local work time tracking
Exec=\"$PREFIX_ESCAPED/current/bin/time-tracker-ui\"
Icon=$PREFIX_ESCAPED/current/assets/time-tracker.png
Terminal=false
Categories=Office;Utility;
Keywords=time;tracking;work;
StartupNotify=true
StartupWMClass=Time Tracker
X-TimeTracker-Installer=$INSTALL_ID"
write_desktop_file() {
    TARGET=$1
    TEMP_FILE="$TARGET.tmp.$$"
    printf '%s\n' "$DESKTOP_CONTENT" > "$TEMP_FILE"
    chmod 644 "$TEMP_FILE"
    mv "$TEMP_FILE" "$TARGET"
}
write_desktop_file "$DESKTOP_FILE"
if [ "$AUTOSTART" -eq 1 ]; then
    write_desktop_file "$AUTOSTART_FILE"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPLICATIONS_DIR" >/dev/null 2>&1 || :
fi
# Прежний release удаляется только после успешной регистрации новых ярлыков.
if [ -d "$BACKUP" ]; then
    rm -rf -- "$BACKUP"
fi

trap - EXIT HUP INT TERM
rm -rf -- "$TEMP_DIR"
log "installed Time Tracker $APP_VERSION"
printf '  UI:        %s\n' "$BIN_DIR/time-tracker-ui"
printf '  API:       %s\n' "$BIN_DIR/time-tracker-api"
printf '  Uninstall: %s\n' "$BIN_DIR/time-tracker-uninstall"
printf '  Runtime:   %s\n' "$RUNTIME_DIR (preserved on update and uninstall)"
printf 'Add %s to PATH if these commands are not found.\n' "$BIN_DIR"

__TIME_TRACKER_PAYLOAD_BELOW__
@@ARCHIVE@@
