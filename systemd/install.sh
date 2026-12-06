#!/usr/bin/env bash
# Start CORE at boot and open it when you log in (CLAUDE.md: Startup).
#   systemd/install.sh           set it up and start CORE now
#   systemd/install.sh --remove  undo that
# Everything goes in your home folder. `loginctl enable-linger` lets your
# user services run before you log in, so CORE is up for SSH after a reboot.
set -euo pipefail
user="${USER:-$(id -un)}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
config="${XDG_CONFIG_HOME:-$HOME/.config}"
unit="$config/systemd/user/core.service"
desktop="$config/autostart/core.desktop"

if [[ ${1:-} == --remove ]]; then
    systemctl --user disable --now core.service 2>/dev/null || true
    rm -f "$unit" "$desktop"
    systemctl --user daemon-reload
    echo "Removed. Linger is still on; 'loginctl disable-linger $user' turns it off."
    exit 0
fi

for tool in tmux uv; do
    command -v "$tool" >/dev/null || { echo "Needs $tool first."; exit 1; }
done
# The terminal from [ui] terminal in config.toml (ptyxis if it isn't set).
terminal=$(python3 -c 'import sys, tomllib
try:
    print(tomllib.load(open(sys.argv[1], "rb")).get("ui", {}).get("terminal") or "ptyxis")
except OSError:
    print("ptyxis")' "$config/core/config.toml")

mkdir -p "$(dirname "$unit")" "$(dirname "$desktop")"
sed "s|@REPO@|$repo|g" "$repo/systemd/core.service" > "$unit"
sed -e "s|@REPO@|$repo|g" -e "s|@TERMINAL@|$terminal|g" "$repo/autostart/core.desktop" > "$desktop"
systemctl --user daemon-reload
systemctl --user enable --now core.service
loginctl enable-linger "$user"

echo "Done. CORE is running in tmux and starts at boot."
echo "  attach:   tmux attach -t core   (detach again: ctrl+b then d)"
echo "  restart:  systemctl --user restart core"
echo "  undo:     $0 --remove"
