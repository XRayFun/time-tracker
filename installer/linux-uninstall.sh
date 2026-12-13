#!/bin/sh
# Remove application files installed by the Time Tracker SH installer.
# Runtime data (DB, tokens, reports and preferences) is deliberately preserved.
set -eu

INSTALL_ID=time-tracker-sh-v1
ASSUME_YES=0
case ${1:-} in
    "") ;;
    --yes|-y) ASSUME_YES=1 ;;
    *) echo "Usage: time-tracker-uninstall [--yes]" >&2; exit 2 ;;
esac
if [ "$#" -gt 1 ]; then
    echo "Usage: time-tracker-uninstall [--yes]" >&2
    exit 2
fi

SELF=$0
LINKS=0
while [ -L "$SELF" ]; do
    LINKS=$((LINKS + 1))
    if [ "$LINKS" -gt 40 ]; then
        echo "Time Tracker: too many symbolic links in $0" >&2
        exit 1
    fi
    TARGET=$(readlink "$SELF")
    case $TARGET in
        /*) SELF=$TARGET ;;
        *) SELF=$(dirname "$SELF")/$TARGET ;;
    esac
done
PREFIX=$(CDPATH= cd -- "$(dirname -- "$SELF")" && pwd -P)

if [ "${HOME:-}" = "" ]; then
    echo "Time Tracker: HOME is not set" >&2
    exit 1
fi
if ! command -v realpath >/dev/null 2>&1; then
    echo "Time Tracker: required command not found: realpath" >&2
    exit 1
fi
HOME_DIR=$(realpath -m -- "$HOME")
if [ "$PREFIX" = "/" ] || [ "$PREFIX" = "$HOME_DIR" ] || [ ! -f "$PREFIX/.time-tracker-installation" ]; then
    echo "Time Tracker: refusing to remove unrecognized directory: $PREFIX" >&2
    exit 1
fi
if ! grep -q "^$INSTALL_ID " "$PREFIX/.time-tracker-installation"; then
    echo "Time Tracker: installation marker mismatch in $PREFIX" >&2
    exit 1
fi

DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
CONFIG_HOME=${XDG_CONFIG_HOME:-"$HOME/.config"}
BIN_DIR="$HOME/.local/bin"
DESKTOP_FILE="$DATA_HOME/applications/time-tracker.desktop"
AUTOSTART_FILE="$CONFIG_HOME/autostart/time-tracker.desktop"
RUNTIME_DIR=$(realpath -m -- "${TIME_TRACKER_HOME:-$DATA_HOME/TimeTracker}")
paths_overlap() {
    case $1 in /|//) return 0 ;; esac
    case $2 in /|//) return 0 ;; esac
    [ "$1" = "$2" ] && return 0
    case $1 in "$2"/*) return 0 ;; esac
    case $2 in "$1"/*) return 0 ;; esac
    return 1
}
if paths_overlap "$PREFIX" "$RUNTIME_DIR"; then
    echo "Time Tracker: refusing removal: application and runtime paths overlap (prefix=$PREFIX runtime=$RUNTIME_DIR)" >&2
    exit 1
fi

if [ "$ASSUME_YES" -ne 1 ]; then
    if [ ! -t 0 ]; then
        echo "Time Tracker: interactive confirmation required; rerun with --yes" >&2
        exit 1
    fi
    printf 'Remove Time Tracker application files from %s? Data will be kept. [y/N] ' "$PREFIX"
    IFS= read -r ANSWER
    case $ANSWER in
        y|Y|yes|YES|Yes) ;;
        *) echo "Cancelled."; exit 0 ;;
    esac
fi

remove_owned_link() {
    LINK=$1
    EXPECTED_PREFIX=$2
    if [ -L "$LINK" ]; then
        TARGET=$(readlink "$LINK")
        case $TARGET in
            "$EXPECTED_PREFIX"/*) rm -f -- "$LINK" ;;
            *) printf 'Preserved link with another target: %s\n' "$LINK" >&2 ;;
        esac
    elif [ -e "$LINK" ]; then
        printf 'Preserved non-link file: %s\n' "$LINK" >&2
    fi
}

remove_marked_file() {
    FILE=$1
    if [ -f "$FILE" ] && grep -q "^X-TimeTracker-Installer=$INSTALL_ID$" "$FILE"; then
        rm -f -- "$FILE"
    elif [ -e "$FILE" ]; then
        printf 'Preserved file not owned by this installer: %s\n' "$FILE" >&2
    fi
}

remove_owned_link "$BIN_DIR/time-tracker-ui" "$PREFIX/current"
remove_owned_link "$BIN_DIR/time-tracker-api" "$PREFIX/current"
remove_owned_link "$BIN_DIR/time-tracker-uninstall" "$PREFIX"
remove_marked_file "$DESKTOP_FILE"
remove_marked_file "$AUTOSTART_FILE"

# Не пытаться удалять каталог, из которого мог быть вызван uninstall.
CDPATH= cd -- "$HOME"
# Only the application tree has been selected; XDG runtime data is never passed here.
rm -rf -- "$PREFIX"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA_HOME/applications" >/dev/null 2>&1 || :
fi
printf 'Time Tracker application files removed.\n'
printf 'Runtime data preserved: %s\n' "$RUNTIME_DIR"
