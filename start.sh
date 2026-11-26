#!/usr/bin/env bash
set -e

DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
cd "$DIR"

echo "=========================================="
echo "   🚀 Starting English Assist..."
echo "=========================================="
printf "\033]0;%s\007" "English Assist"

# Free ports if an old instance was left running
fuser -k 8765/tcp 2>/dev/null || true
fuser -k 5173/tcp 2>/dev/null || true

# Locate ollama binary
OLLAMA_BIN=""
if command -v ollama >/dev/null 2>&1; then
    OLLAMA_BIN="$(command -v ollama)"
elif [ -x "/home/linuxbrew/.linuxbrew/bin/ollama" ]; then
    OLLAMA_BIN="/home/linuxbrew/.linuxbrew/bin/ollama"
fi

if [ -z "$OLLAMA_BIN" ]; then
    echo "❌ Error: Ollama binary not found. Please install Ollama."
    exit 1
fi

# Ensure port 11434 is clean if an old instance was left running
fuser -k 11434/tcp 2>/dev/null || true
sleep 0.3

# Start Ollama
echo "🦙 Starting Ollama..."
"$OLLAMA_BIN" serve >/dev/null 2>&1 &
OLLAMA_PID=$!

# Wait for Ollama to become responsive
for i in {1..30}; do
    if curl -s http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
        echo "   ✅ Ollama is ready."
        break
    fi
    if ! kill -0 "$OLLAMA_PID" 2>/dev/null; then
        echo "❌ Ollama failed to start."
        exit 1
    fi
    sleep 0.4
done

# Start backend
"$DIR/.venv/bin/python3" "$DIR/assist.py" &
BACKEND_PID=$!

# Start frontend
CHOKIDAR_USEPOLLING=true npm --prefix "$DIR/frontend" run dev -- --clearScreen false &
FRONTEND_PID=$!

# Clean shutdown handler
cleanup() {
    echo ""
    echo "🛑 Shutting down English Assist..."
    kill "$BACKEND_PID" 2>/dev/null || true
    kill "$FRONTEND_PID" 2>/dev/null || true
    if [ -n "$OLLAMA_PID" ]; then
        echo "🦙 Stopping Ollama..."
        kill "$OLLAMA_PID" 2>/dev/null || true
        wait "$OLLAMA_PID" 2>/dev/null || true
    fi
    pkill -f "ollama serve" 2>/dev/null || true
    fuser -k 11434/tcp 2>/dev/null || true
    wait "$BACKEND_PID" 2>/dev/null || true
    wait "$FRONTEND_PID" 2>/dev/null || true
    echo "👋 Stopped cleanly."
    exit 0
}

trap cleanup INT TERM EXIT

# Open browser automatically once backend is ready
(
    while ! nc -z 127.0.0.1 8765 2>/dev/null; do
        sleep 0.4
    done
    sleep 0.5
    if [ -z "$NO_BROWSER" ] && command -v xdg-open >/dev/null 2>&1; then
        xdg-open "http://localhost:5173" >/dev/null 2>&1 || true
    fi
) &

echo ""
echo "✅ English Assist is running!"
echo "👉 Web UI: http://localhost:5173"
echo "👉 Press Ctrl+C at any time to stop everything."
echo "=========================================="
echo ""

# Wait for both processes
wait
