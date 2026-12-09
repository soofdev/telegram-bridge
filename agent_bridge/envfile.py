"""Shared .env parsing.

One implementation used by both the daemon and the CLI — duplicating this logic
has already produced two bugs (a comment read as a bot token, and comments
displayed as config values).
"""

import os
import re


def parse_value(raw):
    """Strip an inline comment and surrounding quotes from a raw .env value.

    A fully quoted value is taken verbatim, so a '#' inside quotes survives.
    A value that is nothing but a comment resolves to ''.
    """
    v = raw.strip()
    if _quoted(v):
        return v[1:-1]
    v = re.sub(r"\s+#.*$", "", v)
    if v.startswith("#"):
        return ""
    return v[1:-1] if _quoted(v) else v


def _quoted(v):
    return v[:1] in ("'", '"') and len(v) >= 2 and v.endswith(v[0])


def iter_entries(text):
    """Yield (key, parsed_value) for each assignment line, skipping comments."""
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        k = k.strip()
        if k:
            yield k, parse_value(v)


def write_private(path, data):
    """Atomically replace `path` with `data` (str or bytes), owner-only (0600)
    from creation.

    These files hold the bot token and the OAuth token — the temp file must
    never exist with wider permissions, even briefly.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o600)  # in case a stale temp file already existed
    os.replace(tmp, path)


def load_env_file(path):
    """Parse KEY=VALUE lines into os.environ; never override what's already set."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8", errors="replace") as f:
        for k, v in iter_entries(f.read()):
            if k not in os.environ:
                os.environ[k] = v
