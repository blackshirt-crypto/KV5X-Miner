#!/usr/bin/env bash
# Starts the miner and its web page together. Ctrl+C stops both.
#
#   bash start.sh                 asks solo or PPLNS, then starts mining
#   bash start.sh --solo          solo pool, without asking
#   bash start.sh --pplns         PPLNS pool, without asking
#   bash start.sh --tailscale     see the page from your other Tailscale devices too
#
# You can combine them. Anything else after start.sh goes to kv5_web.py (see: python3 kv5_web.py --help).
# To mine without the page, run ./kv5x-cli instead.
set -u
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

LOG=kv5-web.log
STATS=kv5x-stats.json
PAGE=
MINER=

stop_page() {
    [ -n "$PAGE" ] && kill "$PAGE" 2>/dev/null && wait "$PAGE" 2>/dev/null
    PAGE=
}
trap stop_page EXIT
trap 'exit 130' INT TERM HUP

if [ ! -x ./kv5x-cli ]; then
    echo "kv5x-cli isn't in this folder. Build it with: bash build.sh"
    exit 1
fi

# Solo or PPLNS? Ask now if needed, because the miner below can't read the keyboard.
CHOICE=()
WEB=()
for ARG in "$@"; do
    case "$ARG" in
        --solo|--pplns) CHOICE=("$ARG") ;;
        *) WEB+=("$ARG") ;;
    esac
done
MODE=$(./kv5x-cli --pick "${CHOICE[@]}") || exit 1
case "$MODE" in
    solo|pplns) CHOICE=("--$MODE") ;;
    *) CHOICE=() ;;
esac

# If the config names its own stats file, the page has to read that one.
if [ -f kv5x.config ]; then
    NAMED=$(sed -n 's/^[[:space:]]*"stats_file"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' kv5x.config | head -1)
    STATS=${NAMED:-$STATS}
fi

# The page runs in the background. A problem with it never stops the mining.
if command -v python3 >/dev/null; then
    python3 kv5_web.py --stats "$STATS" "${WEB[@]}" >"$LOG" 2>&1 </dev/null &
    PAGE=$!

    # Give it up to 10 seconds to say where it is.
    for _ in $(seq 1 50); do
        grep -q 'Press Ctrl' "$LOG" 2>/dev/null && break
        kill -0 "$PAGE" 2>/dev/null || break
        sleep 0.2
    done
else
    echo "Error: python3 is not installed" >"$LOG"
fi

if [ -n "$PAGE" ] && kill -0 "$PAGE" 2>/dev/null; then
    # The last address is the one other devices can use, if there is one.
    KV5X_WEB_PAGE=$(sed -n 's/^KV5 page: //p' "$LOG" | tail -1)
    export KV5X_WEB_PAGE
    echo "Web page: $KV5X_WEB_PAGE"
else
    PAGE=
    echo "The web page didn't start, so this is mining without it:"
    sed 's/^/  /' "$LOG" | tail -5
    sleep 5
fi

# Ctrl+C reaches the miner directly. Closing the window is passed on to it.
trap : INT
trap 'kill "$MINER" 2>/dev/null' TERM HUP

./kv5x-cli "${CHOICE[@]}" --stats-file "$STATS" &
MINER=$!

# "wait" returns early on a signal, so keep waiting until the miner has stopped.
while :; do
    wait "$MINER"
    CODE=$?
    kill -0 "$MINER" 2>/dev/null || break
done

[ -n "$PAGE" ] && echo "Miner and web page stopped."
exit $CODE
