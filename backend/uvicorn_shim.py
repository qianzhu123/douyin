"""backend/uvicorn_shim.py - uvicorn launcher with self-managed logs.

restart.ps1 used to Start-Process python -m uvicorn with
-RedirectStandardOutput/-RedirectStandardError file handles. Those
handles were inherited by the playwright node driver subprocesses and
broke their stdio pipes at init ("Connection closed while reading from
the driver", recurring every few hours). This shim launches uvicorn
programmatically with its own log file opened INSIDE this process, so
node children inherit clean handles.

stdout/stderr of this process are detached (devnull) by restart.ps1.
"""
import sys
import os
import logging
from pathlib import Path

# script lives in backend/; add the project root so 'backend.app' imports
ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

LOG = Path(__file__).resolve().parent.parent / "backend.log"
ERR = Path(__file__).resolve().parent.parent / "backend.err.log"

# detach foreign handles
sys.stdout = open(os.devnull, "w", encoding="utf-8")
sys.stderr = open(os.devnull, "w", encoding="utf-8")

# uvicorn writes to stderr via logging; route it into our file
_err = open(ERR, "a", encoding="utf-8", buffering=1)
_out = open(LOG, "a", encoding="utf-8", buffering=1)


class _Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            try:
                st.write(s)
            except Exception:
                pass

    def flush(self):
        for st in self.streams:
            try:
                st.flush()
            except Exception:
                pass


sys.stderr = _Tee(sys.stderr, _err)
sys.stdout = _Tee(sys.stdout, _out)

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("backend.app:app", host="127.0.0.1", port=8000,
                log_config=None)
