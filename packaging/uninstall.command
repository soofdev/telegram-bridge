#!/bin/bash
# Double-click to remove agent-bridge. Needs your admin password to clear
# /usr/local. Your settings in ~/.agent-bridge are kept unless you say otherwise.
set -u

echo "agent-bridge uninstaller"
echo "========================"
echo

# Stop and unload the daemon (as the current user, no sudo needed).
if [ -f "$HOME/Library/LaunchAgents/com.agent-bridge.plist" ]; then
    launchctl bootout "gui/$(id -u)/com.agent-bridge" 2>/dev/null
    rm -f "$HOME/Library/LaunchAgents/com.agent-bridge.plist"
    echo "✓ stopped the daemon and removed its LaunchAgent"
fi

echo "Removing /usr/local/agent-bridge (admin password required)…"
sudo rm -rf /usr/local/agent-bridge /usr/local/bin/agent-bridge /usr/local/bin/va-watch
sudo pkgutil --forget com.agent-bridge.pkg >/dev/null 2>&1
echo "✓ binaries removed"

echo
if [ -d "$HOME/.agent-bridge" ]; then
    echo "Your settings, sessions and workspace are still at ~/.agent-bridge"
    read -r -p "Delete them too? [y/N] " reply
    case "$reply" in
        [yY]*) rm -rf "$HOME/.agent-bridge"; echo "✓ ~/.agent-bridge deleted" ;;
        *)     echo "• kept ~/.agent-bridge" ;;
    esac
fi

echo
echo "Done. You can close this window."
