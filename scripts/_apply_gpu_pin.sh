#!/bin/bash
# One-shot: pin the systemd vision unit (jarvis-llama) to the RTX 3060 Ti so it
# stops OOM-crash-looping on the 3090. UUID is stable for this rig.
set -e
DROPDIR="$HOME/.config/systemd/user/jarvis-llama.service.d"
mkdir -p "$DROPDIR"
cat > "$DROPDIR/10-gpu-pin.conf" <<'EOF'
[Service]
Environment=CUDA_VISIBLE_DEVICES=GPU-40ce33d0-e3fc-d85e-602a-896e89829b25
EOF
echo "=== drop-in written ==="
cat "$DROPDIR/10-gpu-pin.conf"
systemctl --user daemon-reload
systemctl --user reset-failed jarvis-llama 2>/dev/null || true
systemctl --user restart jarvis-llama
echo "=== unit environment ==="
systemctl --user show jarvis-llama -p Environment -p ActiveState -p SubState
