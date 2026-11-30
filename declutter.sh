#!/usr/bin/env bash
# Start / stop the digital-declutter web UI in the background.
#
#   ./declutter.sh start      # runs at http://127.0.0.1:8765 (keeps running after you close the terminal)
#   ./declutter.sh stop       # refuses while a job runs; add --force to stop anyway
#   ./declutter.sh status
#   ./declutter.sh restart    # e.g. after `git pull`
#
# Uses this folder's .venv. Your data folder is ~/.digital-declutter unless you set DECLUTTER_HOME,
# e.g. in ~/.zshrc:  export DECLUTTER_HOME=~/path/to/your/data
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="$here/.venv/bin/declutter"
if [[ ! -x "$bin" ]]; then
  echo "Not installed yet. In $here run:" >&2
  echo "  python3 -m venv .venv && .venv/bin/pip install -e '.[outlook]'" >&2
  exit 1
fi
cmd="${1:-status}"
case "$cmd" in
  start|stop|status|restart) shift || true; exec "$bin" "$cmd" "$@" ;;
  *) echo "usage: $0 start|stop|status|restart [--port N] [--open] [--force]" >&2; exit 2 ;;
esac
