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
if [ -z "${TIME_TRACKER_HOME:-}" ]; then
    DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
    TIME_TRACKER_HOME=$DATA_HOME/TimeTracker
    export TIME_TRACKER_HOME
fi

PYTHON=$APP_HOME/venv/bin/python
if [ ! -x "$PYTHON" ]; then
    echo "Time Tracker: installation is incomplete: $PYTHON not found" >&2
    exit 1
fi
exec "$PYTHON" -m "@@MODULE@@" "$@"
