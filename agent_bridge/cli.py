"""
agent-bridge CLI — install and manage the Telegram ⇄ Claude Code bridge daemon.

macOS: a launchd LaunchAgent (~/Library/LaunchAgents/com.agent-bridge.plist).
Linux: a systemd user unit (~/.config/systemd/user/agent-bridge.service).

  agent-bridge install     write instance dir, .env template, service file
  agent-bridge start       start the daemon (and enable at login)
  agent-bridge stop        stop it
  agent-bridge restart     restart it
  agent-bridge status      is it running?
  agent-bridge logs [-f]   show the daemon log
  agent-bridge config      show config; `config KEY=VALUE ...` to set
  agent-bridge run         run in the foreground (debugging)
  agent-bridge uninstall   remove the service (keeps ~/.agent-bridge)
"""

import os
import plistlib
import re
import subprocess
import sys

from agent_bridge.envfile import parse_value, write_private

LABEL = "com.agent-bridge"
# True when running from a PyInstaller bundle (the .pkg/.dmg install), where
# sys.executable IS our binary rather than a Python interpreter.
FROZEN = getattr(sys, "frozen", False)
INSTANCE_DIR = os.path.abspath(
    os.path.expanduser(os.environ.get("VA_INSTANCE_DIR", "~/.agent-bridge"))
)
PLIST_PATH = os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist")
UNIT_NAME = "agent-bridge.service"
UNIT_PATH = os.path.expanduser(f"~/.config/systemd/user/{UNIT_NAME}")
LOG_FILE = os.path.join(INSTANCE_DIR, "log", "bridge.log")
IS_MAC = sys.platform == "darwin"

ENV_TEMPLATE = """\
TELEGRAM_BOT_TOKEN=            # from @BotFather
TELEGRAM_ALLOWED_USER_IDS=     # comma-separated; message the bot to learn yours
ASSISTANT_USER_NAME=           # the name Claude calls you in chat
CLAUDE_CODE_OAUTH_TOKEN=       # long-lived token, ~1yr (claude setup-token)
#AGENT_BACKEND=claude          # agent a chat starts on: claude or codex (/agent switches)
#CLAUDE_BIN=~/.local/bin/claude
#CLAUDE_MODEL=claude-opus-5
#CODEX_BIN=codex
#CODEX_MODEL=                  # empty = Codex's own configured default
#CLAUDE_WORK_DIR=~/.agent-bridge/workspace
#CLAUDE_TIMEOUT_MIN=120        # abort a turn after this long; 0 = no timeout
#TG_QUIET=1                    # 0 = stream tool narration
#SHOW_COST=0
#VA_STATUS_UNIT_PREFIXES=      # (linux) unit prefixes shown in /status
"""


def _daemon_argv():
    """Command the service manager runs to start the daemon."""
    if FROZEN:
        return [os.path.abspath(sys.executable), "run"]
    return [sys.executable, "-m", "agent_bridge.bot"]


def _path_env():
    """PATH for the daemon: our bin dir first (va-watch), then the usual spots."""
    candidates = [
        os.path.dirname(os.path.abspath(sys.executable)),
        os.path.expanduser("~/.local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    seen, parts = set(), []
    for p in candidates:
        if p and p not in seen and os.path.isdir(p):
            seen.add(p)
            parts.append(p)
    return ":".join(parts)


def _run(args, check=False, capture=False):
    return subprocess.run(
        args, check=check,
        capture_output=capture, text=True,
    )


def _gui():
    return f"gui/{os.getuid()}"


def write_instance():
    os.makedirs(os.path.join(INSTANCE_DIR, "workspace", "inbox"), exist_ok=True)
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    env_path = os.path.join(INSTANCE_DIR, ".env")
    created = False
    if not os.path.isfile(env_path):
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(ENV_TEMPLATE)
        os.chmod(env_path, 0o600)
        created = True
    return env_path, created


def plist_dict():
    return {
        "Label": LABEL,
        "ProgramArguments": _daemon_argv(),
        "WorkingDirectory": INSTANCE_DIR,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        # launchd's KillMode=process: leave in-flight claude runs alive on unload.
        "AbandonProcessGroup": True,
        "StandardOutPath": LOG_FILE,
        "StandardErrorPath": LOG_FILE,
        "EnvironmentVariables": {
            "PATH": _path_env(),
            "VA_INSTANCE_DIR": INSTANCE_DIR,
        },
    }


def systemd_unit():
    return f"""[Unit]
Description=Telegram to Claude Code bridge
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory={INSTANCE_DIR}
ExecStart={" ".join(_daemon_argv())}
Restart=always
RestartSec=5
# Only kill the bridge on restart — leave in-flight claude runs alive
KillMode=process
Environment=PATH={_path_env()}
Environment=VA_INSTANCE_DIR={INSTANCE_DIR}

[Install]
WantedBy=default.target
"""


def cmd_install():
    env_path, created = write_instance()
    if IS_MAC:
        os.makedirs(os.path.dirname(PLIST_PATH), exist_ok=True)
        with open(PLIST_PATH, "wb") as f:
            plistlib.dump(plist_dict(), f)
        service = PLIST_PATH
    else:
        os.makedirs(os.path.dirname(UNIT_PATH), exist_ok=True)
        with open(UNIT_PATH, "w", encoding="utf-8") as f:
            f.write(systemd_unit())
        _run(["systemctl", "--user", "daemon-reload"])
        service = UNIT_PATH
    print(f"instance dir : {INSTANCE_DIR}")
    print(f"config       : {env_path}" + ("  (new — fill it in!)" if created else ""))
    print(f"service file : {service}")
    print(f"log file     : {LOG_FILE}")
    print()
    print("Next steps:")
    print(f"  1. Edit {env_path} — set TELEGRAM_BOT_TOKEN (from @BotFather),")
    print("     ASSISTANT_USER_NAME and CLAUDE_CODE_OAUTH_TOKEN (claude setup-token).")
    print("  2. agent-bridge start")
    print("  3. Message the bot once to learn your user id, add it to")
    print("     TELEGRAM_ALLOWED_USER_IDS, then: agent-bridge restart")
    if not IS_MAC:
        print("  4. loginctl enable-linger $USER   # survive logout")


def _installed_or_die():
    path = PLIST_PATH if IS_MAC else UNIT_PATH
    if not os.path.isfile(path):
        print(f"not installed ({path} missing) — run `agent-bridge install` first.")
        sys.exit(1)


def cmd_start():
    _installed_or_die()
    if IS_MAC:
        _run(["launchctl", "bootout", f"{_gui()}/{LABEL}"], capture=True)  # ok if not loaded
        r = _run(["launchctl", "bootstrap", _gui(), PLIST_PATH], capture=True)
        if r.returncode != 0:
            print(f"launchctl bootstrap failed: {(r.stderr or r.stdout).strip()}")
            sys.exit(1)
    else:
        _run(["systemctl", "--user", "enable", "--now", UNIT_NAME])
    print("started. Check with: agent-bridge status / agent-bridge logs -f")


def cmd_stop():
    if IS_MAC:
        _run(["launchctl", "bootout", f"{_gui()}/{LABEL}"], capture=True)
    else:
        _run(["systemctl", "--user", "stop", UNIT_NAME])
    print("stopped (in-flight claude runs are left alive).")


def cmd_restart():
    if IS_MAC:
        r = _run(["launchctl", "kickstart", "-k", f"{_gui()}/{LABEL}"], capture=True)
        if r.returncode != 0:  # not loaded yet — just start it
            cmd_start()
            return
        print("restarted.")
    else:
        _run(["systemctl", "--user", "restart", UNIT_NAME])
        print("restarted.")


def cmd_status():
    if IS_MAC:
        r = _run(["launchctl", "print", f"{_gui()}/{LABEL}"], capture=True)
        if r.returncode != 0:
            print("not running (not loaded).")
            sys.exit(1)
        for line in r.stdout.splitlines():
            ls = line.strip()
            if ls.startswith(("state ", "state=", "pid ", "pid =", "last exit")):
                print(ls)
        print(f"log: {LOG_FILE}")
    else:
        _run(["systemctl", "--user", "--no-pager", "status", UNIT_NAME])


def cmd_logs(argv):
    follow = "-f" in argv
    n = "200" if follow else "50"
    if "-n" in argv:
        try:
            n = argv[argv.index("-n") + 1]
        except IndexError:
            pass
    if IS_MAC or os.path.isfile(LOG_FILE):
        if not os.path.isfile(LOG_FILE):
            print(f"no log yet at {LOG_FILE}")
            sys.exit(1)
        args = ["tail", "-n", n] + (["-f"] if follow else []) + [LOG_FILE]
    else:
        args = ["journalctl", "--user", "-u", UNIT_NAME, "-n", n, "--no-pager"] + (
            ["-f"] if follow else []
        )
    try:
        subprocess.run(args)
    except KeyboardInterrupt:
        pass


SECRET_KEYS = ("TELEGRAM_BOT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def _mask(key, value):
    if key in SECRET_KEYS and value:
        return f"{value[:6]}…{value[-4:]}" if len(value) > 12 else "set"
    return value


def cmd_config(argv):
    """Show or set values in the instance .env, preserving comments and order."""
    env_path, _ = write_instance()
    with open(env_path, encoding="utf-8") as f:
        lines = f.read().splitlines()

    if not argv:  # show
        print(f"{env_path}\n")
        for ln in lines:
            if not ln.strip() or ln.lstrip().startswith("#") or "=" not in ln:
                continue
            k, _, v = ln.partition("=")
            k, v = k.strip(), parse_value(v)
            print(f"  {k:26} {_mask(k, v) or '(unset)'}")
        return

    updates = {}
    for arg in argv:
        if "=" not in arg:
            print(f"expected KEY=VALUE, got: {arg}")
            sys.exit(1)
        k, _, v = arg.partition("=")
        updates[k.strip()] = v.strip()

    for key, value in updates.items():
        # Replace the first matching line (commented or not), else append.
        pattern = re.compile(rf"\s*#?\s*{re.escape(key)}\s*=")
        for i, ln in enumerate(lines):
            if pattern.match(ln):
                lines[i] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")

    write_private(env_path, "\n".join(lines) + "\n")
    for k in updates:
        print(f"set {k}={_mask(k, updates[k])}")
    print("run `agent-bridge restart` to apply.")


def cmd_run():
    os.environ.setdefault("VA_INSTANCE_DIR", INSTANCE_DIR)
    from agent_bridge import bot

    bot.main()


def cmd_uninstall():
    cmd_stop()
    path = PLIST_PATH if IS_MAC else UNIT_PATH
    if os.path.isfile(path):
        os.remove(path)
        print(f"removed {path}")
    if not IS_MAC:
        _run(["systemctl", "--user", "daemon-reload"])
    print(f"kept {INSTANCE_DIR} (sessions, watches, workspace) — delete it yourself if you're done.")


def main():
    argv = sys.argv[1:]
    cmd = argv[0] if argv else "help"
    if cmd == "__va_watch":
        # The packaged build ships a single binary; /usr/local/bin/va-watch is a
        # shim that calls in here.
        from agent_bridge import va_watch

        sys.exit(va_watch.main(argv[1:]))
    if cmd == "install":
        cmd_install()
    elif cmd == "start":
        cmd_start()
    elif cmd == "stop":
        cmd_stop()
    elif cmd == "restart":
        cmd_restart()
    elif cmd == "status":
        cmd_status()
    elif cmd == "logs":
        cmd_logs(argv[1:])
    elif cmd == "config":
        cmd_config(argv[1:])
    elif cmd == "run":
        cmd_run()
    elif cmd == "uninstall":
        cmd_uninstall()
    else:
        print(__doc__.strip())
        sys.exit(0 if cmd in ("help", "-h", "--help") else 1)


if __name__ == "__main__":
    main()
