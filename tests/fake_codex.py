"""Stand-in for `codex exec --json`, emitting the event shapes captured from
Codex CLI 0.162. Behaviour is picked by $FAKE_MODE; every invocation appends
its argv (as JSON) to $FAKE_DIR/argv and "resume"/"fresh" to $FAKE_DIR/calls."""

import json
import os
import sys

MODE = os.environ["FAKE_MODE"]
DIR = os.environ["FAKE_DIR"]
RESUMING = sys.argv[1:3] == ["exec", "resume"]
THREAD = "thread-new"


def emit(obj):
    print(json.dumps(obj), flush=True)


def message(item_id, text):
    emit({"type": "item.completed", "item": {"id": item_id, "type": "agent_message", "text": text}})


def run_command(item_id):
    item = {"id": item_id, "type": "command_execution", "command": "/bin/zsh -lc 'true'",
            "aggregated_output": "", "exit_code": None, "status": "in_progress"}
    emit({"type": "item.started", "item": item})
    emit({"type": "item.completed", "item": dict(item, exit_code=0, status="completed")})


def fail(api_message, status):
    wrapped = json.dumps({"type": "error", "status": status,
                          "error": {"type": "invalid_request_error", "message": api_message}})
    emit({"type": "error", "message": wrapped})
    emit({"type": "turn.failed", "error": {"message": wrapped}})
    sys.exit(1)


with open(os.path.join(DIR, "argv"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
with open(os.path.join(DIR, "calls"), "a") as f:
    f.write(("resume" if RESUMING else "fresh") + "\n")

with open(os.path.join(DIR, "va_agent"), "a") as f:
    f.write(os.environ.get("VA_AGENT", "") + "\n")

if MODE == "crash_stale" and RESUMING:   # real Codex: "no rollout found", exit 1, no events
    sys.exit(1)

emit({"type": "thread.started", "thread_id": THREAD})
emit({"type": "turn.started"})

if MODE in ("ok", "crash_stale"):
    message("item_0", "I'll check.\n")
    run_command("item_1")
    message("item_2", "final answer")
    emit({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}})
elif MODE == "failed":
    fail("The 'nope' model is not supported when using Codex with a ChatGPT account.", 400)
elif MODE == "auth":
    fail("401 Unauthorized: your session has expired", 401)
elif MODE == "crash_acted":
    run_command("item_0")
    sys.exit(1)
else:
    sys.exit(f"fake_codex: unknown FAKE_MODE {MODE!r}")
