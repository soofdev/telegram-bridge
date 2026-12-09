"""Test suite — stdlib unittest, no dependencies. From the repo root:

    python3 -m unittest

agent_bridge.bot reads its config at import time, and the /reconnect code
edits files under $HOME. So the environment is pointed at a throwaway
directory HERE, before any test module can import the package — the suite
never touches the real ~/.agent-bridge or ~/.claude.
"""

import atexit
import logging
import os
import shutil
import tempfile

# Keep the daemon's routine chatter out of the test output; errors still show
# (and fail the test — see BridgeTestCase).
logging.disable(logging.WARNING)

ROOT = tempfile.mkdtemp(prefix="agent-bridge-tests-")
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)

HOME = os.path.join(ROOT, "home")
INSTANCE = os.path.join(ROOT, "instance")
ALLOWED_USER = 42

os.makedirs(os.path.join(HOME, ".claude"))
os.makedirs(os.path.join(INSTANCE, "log"))

# Anything the developer's shell exports must not leak into the daemon config.
for _key in ("CLAUDE_BIN", "CLAUDE_MODEL", "CLAUDE_WORK_DIR", "CLAUDE_TIMEOUT_MIN",
             "CLAUDE_CODE_OAUTH_TOKEN", "ASSISTANT_USER_NAME", "TG_QUIET",
             "SHOW_COST", "VA_STATUS_UNIT_PREFIXES"):
    os.environ.pop(_key, None)
os.environ.update(
    HOME=HOME,
    VA_INSTANCE_DIR=INSTANCE,
    TELEGRAM_BOT_TOKEN="test-token",
    TELEGRAM_ALLOWED_USER_IDS=str(ALLOWED_USER),
)
