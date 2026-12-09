"""PyInstaller entry point for the packaged `agent-bridge` binary.

One binary serves both commands: /usr/local/bin/va-watch is a shim that calls
`agent-bridge __va_watch ...` (see agent_bridge.cli.main).
"""

from agent_bridge.cli import main

if __name__ == "__main__":
    main()
