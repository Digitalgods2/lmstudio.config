"""Private line-delimited SDK job protocol. No HTTP listener."""
import json
import sys
from pathlib import Path

if Path(__file__).parent.name == "tools":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contextlib import redirect_stdout

from lmconfig import server

def run():
    import lmstudio
    app = server.App(sys.argv[1])
    allowed = {"/api/research", "/api/research/trial", "/api/research/history", "/api/research/preview",
               "/api/jobs", "/api/job", "/api/job/cancel", "/api/sdk", "/api/tests",
               "/api/tests/run", "/api/compare", "/api/benchmark", "/api/benchmark/mtp",
               "/api/benchmark/draft"}
    for line in sys.stdin:
        try:
            req = json.loads(line)
            path = req["path"]
            if path not in allowed:
                raise ValueError("Unknown SDK operation")
            if "plan" in req:
                with app.lock:
                    app.plan = req["plan"]
            fn = server.GET_ROUTES.get(path) or server.POST_ROUTES[path]
            reply = {"data": fn(app, req["args"] or {})}
            payload = json.dumps(reply, allow_nan=False)
        except Exception as exc:
            payload = json.dumps({"error": str(exc)})
        print(payload, file=sys.__stdout__, flush=True)

if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        run()
