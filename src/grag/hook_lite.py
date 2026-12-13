"""Lightweight push-delivery hook client (prototype): standard library only.

Run as a script, never imported through the grag package, so a prompt pays for a
bare interpreter and one local HTTP request instead of importing grag (pydantic,
httpx, config) and making four requests:

    python /path/to/grag/hook_lite.py --db /abs/path/memory.lbdb claude

It reads the owner's registration (~/.grag/run/<id8>.json, written by `grag start`),
posts the hook event to that owner's /api/brief/hook/claude with the database
identity, and prints the reply. Whenever that cannot work (no owner yet, an older
owner, another graph's server, a timeout), it hands the event to the full
`grag brief hook claude`, which starts the owner and fails open as before.
"""

import hashlib
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path

TIMEOUT = 5.0
# Run grag's CLI without the current directory on sys.path: hooks run in the
# user's project, where a file such as json.py must not shadow an import.
CLI_BOOTSTRAP = "import sys; sys.path[:] = [p for p in sys.path if p]; from grag.cli import main; sys.exit(main(sys.argv[1:]))"


def _fallback(db: str, harness: str, raw: bytes) -> int:
    done = subprocess.run(  # noqa: S603 - this interpreter and grag's own CLI
        [sys.executable, "-c", CLI_BOOTSTRAP,
         "--db", db, "brief", "hook", harness], input=raw, stdout=subprocess.PIPE, check=False)
    sys.stdout.buffer.write(done.stdout)
    return 0


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] != "--db":
        print("usage: hook_lite.py --db <database> claude", file=sys.stderr)
        return 0
    db, harness = argv[1], argv[2]
    raw = sys.stdin.buffer.read()
    if harness != "claude" or os.environ.get("GRAG_SERVER_URL"):
        return _fallback(db, harness, raw)  # remote owners and other harnesses take the full path
    identity = hashlib.sha256(str(Path(db).expanduser().resolve()).encode("utf-8")).hexdigest()
    try:
        info = json.loads((Path.home() / ".grag" / "run" / f"{identity[:8]}.json").read_text(encoding="utf-8"))
        host, port = info.get("host") or "127.0.0.1", int(info["port"])
        if host not in ("127.0.0.1", "localhost", "::1"):
            return _fallback(db, harness, raw)
        headers = {"content-type": "application/json", "x-grag-server-id": identity}
        if os.environ.get("GRAG_API_TOKEN"):
            headers["authorization"] = f"Bearer {os.environ['GRAG_API_TOKEN']}"
        conn = http.client.HTTPConnection(host, port, timeout=TIMEOUT)
        conn.request("POST", f"/api/brief/hook/{harness}", body=raw or b"{}", headers=headers)
        reply = conn.getresponse()
        body = reply.read()
        conn.close()
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return _fallback(db, harness, raw)
    if reply.status != 200:
        return _fallback(db, harness, raw)
    sys.stdout.buffer.write(body)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:  # noqa: BLE001 - a memory hook must never block the user's prompt
        sys.exit(0)
