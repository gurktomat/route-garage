#!/usr/bin/env bash
# Route Garage server launcher & macOS background service helper.
# Usage:
#   ./start.sh          Run interactively with auto-reload (Ctrl+C to stop)
#   ./start.sh daemon   Install & start persistent macOS LaunchAgent
#   ./start.sh stop     Stop the macOS LaunchAgent
#   ./start.sh status   Show LaunchAgent & /health status
#   ./start.sh logs     Tail background server logs
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
source "$ROOT_DIR/_env.sh"

LABEL="com.routegarage.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_FILE="$ROOT_DIR/logs/service.log"
MODE="${1:-foreground}"

write_plist() {
    mkdir -p "$HOME/Library/LaunchAgents" "$ROOT_DIR/logs"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>$LABEL</string>
	<key>ProgramArguments</key>
	<array>
		<string>$ROOT_DIR/.venv/bin/uvicorn</string>
		<string>app.main:app</string>
		<string>--host</string>
		<string>127.0.0.1</string>
		<string>--port</string>
		<string>8000</string>
	</array>
	<key>WorkingDirectory</key>
	<string>$ROOT_DIR</string>
	<key>RunAtLoad</key>
	<true/>
	<key>KeepAlive</key>
	<dict>
		<key>SuccessfulExit</key>
		<false/>
	</dict>
	<key>ThrottleInterval</key>
	<integer>30</integer>
	<key>StandardOutPath</key>
	<string>$LOG_FILE</string>
	<key>StandardErrorPath</key>
	<string>$LOG_FILE</string>
</dict>
</plist>
EOF
}

case "$MODE" in
    daemon|start)
        write_plist
        if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
            launchctl kickstart -k "gui/$(id -u)/$LABEL"
        else
            launchctl bootstrap "gui/$(id -u)" "$PLIST"
            launchctl kickstart -k "gui/$(id -u)/$LABEL"
        fi
        echo "Route Garage background service started at http://127.0.0.1:8000"
        echo "  Logs: $LOG_FILE"
        ;;
    stop)
        launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
        echo "Route Garage background service stopped."
        ;;
    status)
        if launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1; then
            echo "LaunchAgent ($LABEL): running"
        else
            echo "LaunchAgent ($LABEL): not loaded"
        fi
        curl -sS --max-time 3 http://127.0.0.1:8000/health && echo "" || echo "Server not reachable on 127.0.0.1:8000"
        ;;
    logs)
        mkdir -p "$ROOT_DIR/logs"
        touch "$LOG_FILE"
        tail -n 60 -f "$LOG_FILE"
        ;;
    foreground|*)
        echo ""
        echo "Route Garage running at http://127.0.0.1:8000  (Ctrl+C to stop)"
        echo "  /health    login + ComEd status"
        echo "  /car       live vehicle state"
        echo "  /charging  charging history + ComEd hourly costs"
        echo "  /comed     live ComEd hourly & 5-min electricity prices"
        echo "  /alerts    alert status"
        echo "  /docs      API docs"
        echo ""
        exec "$ROOT_DIR/.venv/bin/uvicorn" app.main:app --host 127.0.0.1 --port 8000 --reload
        ;;
esac
