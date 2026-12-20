import argparse

from .server import serve


def main():
    ap = argparse.ArgumentParser(prog="lmconfig", description="Tune LM Studio per-model settings.")
    ap.add_argument("--port", type=int, default=8765, help="local port for the web UI (default 8765)")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    args = ap.parse_args()
    serve(port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
