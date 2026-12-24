"""CLI: ``python -m dispatchgrid serve`` or ``python -m dispatchgrid simulate``."""

from __future__ import annotations

import argparse
import os
import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help"}:
        print("usage: python -m dispatchgrid {serve,simulate} [options]")
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "simulate":
        from .simulate import main as sim

        return sim(rest)
    if cmd == "serve":
        import uvicorn

        ap = argparse.ArgumentParser(prog="dispatchgrid serve")
        ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
        ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
        a = ap.parse_args(rest)
        uvicorn.run("dispatchgrid.api:create_app", factory=True, host=a.host, port=a.port)
        return 0
    print(f"unknown command {cmd!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
