"""Stand-in for the `claude` CLI. Speaks just enough stream-json for run_turn,
with the behaviour picked by $FAKE_MODE. Every invocation is recorded in
$FAKE_DIR/calls as "resume" or "fresh"; a spawned child's pid goes in
$FAKE_DIR/childpid."""

import json
import os
import subprocess
import sys
import time

MODE = os.environ["FAKE_MODE"]
DIR = os.environ["FAKE_DIR"]
RESUMING = "--resume" in sys.argv
SID = "sid-new"


def emit(obj):
    print(json.dumps(obj), flush=True)


def use_tool():
    emit({"type": "assistant", "session_id": SID, "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "true"}}]}})


def spawn_child():
    child = subprocess.Popen(["sleep", "120"])
    with open(os.path.join(DIR, "childpid"), "w") as f:
        f.write(str(child.pid))


def result(text):
    emit({"type": "result", "session_id": SID, "result": text, "is_error": False})


with open(os.path.join(DIR, "calls"), "a") as f:
    f.write(("resume" if RESUMING else "fresh") + "\n")
with open(os.path.join(DIR, "va_agent"), "a") as f:
    f.write(os.environ.get("VA_AGENT", "") + "\n")
emit({"type": "system", "subtype": "init", "session_id": SID})

if MODE == "ok":                # a plain successful turn
    result("hello")
elif MODE == "hang":            # runs a tool, spawns a child, never finishes
    use_tool()
    spawn_child()
    time.sleep(120)
elif MODE == "crash_early":     # dies before doing anything
    sys.exit(1)
elif MODE == "crash_acted":     # dies after a tool has run
    use_tool()
    sys.exit(1)
elif MODE == "crash_stale":     # dies before doing anything, but only on --resume
    if RESUMING:
        sys.exit(1)
    result("fresh ok")
elif MODE == "ok_detached":     # launches a background job, finishes normally
    use_tool()
    spawn_child()
    result("done")
else:
    sys.exit(f"fake_claude: unknown FAKE_MODE {MODE!r}")
