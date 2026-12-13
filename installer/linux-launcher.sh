#!/bin/sh
# Shared per-user launcher. @MODULE@ is substituted by installer.
set -eu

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

APP_HOME=$(CDPATH= cd -- "$(dirname -- "$SELF")/.." && pwd -P)
if ! command -v realpath >/dev/null 2>&1; then
    echo "Time Tracker: required command not found: realpath" >&2
    exit 1
fi
if [ -z "${TIME_TRACKER_HOME:-}" ]; then
    DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
    TIME_TRACKER_HOME=$DATA_HOME/TimeTracker
fi
TIME_TRACKER_HOME=$(realpath -m -- "$TIME_TRACKER_HOME")
export TIME_TRACKER_HOME
paths_overlap() {
    case $1 in /|//) return 0 ;; esac
    case $2 in /|//) return 0 ;; esac
    [ "$1" = "$2" ] && return 0
    case $1 in "$2"/*) return 0 ;; esac
    case $2 in "$1"/*) return 0 ;; esac
    return 1
}
if paths_overlap "$APP_HOME" "$TIME_TRACKER_HOME"; then
    echo "Time Tracker: application and runtime paths must be disjoint (application=$APP_HOME runtime=$TIME_TRACKER_HOME)" >&2
    exit 1
fi

PYTHON=$APP_HOME/venv/bin/python
if [ ! -x "$PYTHON" ]; then
    echo "Time Tracker: installation is incomplete: $PYTHON not found" >&2
    exit 1
fi
exec "$PYTHON" -m "@@MODULE@@" "$@"
