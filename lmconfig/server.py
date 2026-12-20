"""Local web server: JSON API plus the single-page UI.

Security model: listens on 127.0.0.1 only; every /api call must carry the
per-run random token embedded in the page (other websites can't read it), and
Host/Origin headers must name this server (blocks DNS rebinding and CSRF).
"""
import hmac
import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import discovery, optimizer, sdk_support, transport
from .db import History

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR.parent / "data"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8")}
MAX_BODY = 1024 * 1024

DEFAULT_SETTINGS = dict(optimizer.DEFAULT_SETTINGS, **{
    "lmstudio_url": "http://127.0.0.1:1234",
    "access": "local",          # local | ssh
    "ssh_target": "",           # user@host, key-based login only
    "ssh_port": "",
    "ssh_identity": "",         # optional path to a private key file (the key itself is never read)
    "remote_python": "python3",
    "discovery_ports": "1234",
})
SETTING_TYPES = {"memory_budget_percent": float, "memory_budget_gb": float, "context_cap": int}


class App:
    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data_dir / "settings.json"
        self.history = History(self.data_dir / "lmconfig.db")
        self.lock = threading.Lock()
        self.plan = {}       # rel -> (model_key, load_key, variant)
        self.token = secrets.token_urlsafe(32)

    # -------------------------------------------------- settings
    def settings(self):
        s = dict(DEFAULT_SETTINGS)
        if self.settings_path.exists():
            try:
                s.update(json.loads(self.settings_path.read_text("utf-8")))
            except ValueError:
                pass
        return s

    def save_settings(self, new):
        s = self.settings()
        for k, v in new.items():
            if k not in DEFAULT_SETTINGS:
                continue
            if k in SETTING_TYPES:
                v = SETTING_TYPES[k](v or 0)
            elif isinstance(v, str):
                v = v.strip()
            s[k] = v
        if s["access"] not in ("local", "ssh"):
            raise ValueError("access must be local or ssh")
        if s["access"] == "ssh":
            transport.from_settings(s)  # validates the SSH fields
        u = urlparse(s["lmstudio_url"])
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("LM Studio URL must look like http://host:1234")
        self.settings_path.write_text(json.dumps(s, indent=2), "utf-8")
        return s

    def transport(self):
        return transport.from_settings(self.settings())

    # -------------------------------------------------- operations
    def discover(self, _body):
        ports = [int(p) for p in str(self.settings()["discovery_ports"]).replace(",", " ").split() if p.isdigit()]
        return discovery.discover(ports or [1234])

    def test(self, _body):
        s = self.settings()
        out = {"http": None, "files": None}
        u = urlparse(s["lmstudio_url"])
        out["http"] = discovery.identify(u.hostname, u.port or 1234) or {"error": "No LM Studio server answered at " + s["lmstudio_url"]}
        try:
            p = self.transport().call("probe")
            out["files"] = {k: p[k] for k in ("os", "hostname", "lmstudio_home", "home_exists",
                                              "downloads_folder", "downloads_mounted", "python")}
            out["files"]["config_count"] = len(p["configs"])
        except transport.TransportError as e:
            out["files"] = {"error": str(e)}
        return out

    def scan(self, _body):
        t = self.transport()
        probe = t.call("probe")
        if not probe.get("home_exists"):
            raise RuntimeError("No LM Studio folder found at %s on %s." % (probe["lmstudio_home"], t.name))
        if not any(s["target"] == t.name for s in self.history.snapshots(limit=1000000)):
            self._backup(t, probe["configs"], "Automatic first backup of every per-model config")
        estimates = {}
        for item in optimizer.resolve_library(probe):
            e = item["entry"]
            for m in item["concretes"]:
                if m["format"] == "gguf" and e.get("type") == "llm":
                    try:
                        r = t.call("estimate", model_key=e["modelKey"], contexts=[8192, 131072])
                        a, b = r.get("8192"), r.get("131072")
                        if a and b and b > a:
                            per = (b - a) / (131072 - 8192)
                            estimates[m["rel"]] = {"per_token": per, "base": a - per * 8192}
                    except transport.TransportError:
                        pass
        rows = optimizer.plan(probe, self.settings(), estimates)
        lib = {i["entry"].get("modelKey"): i["entry"] for i in optimizer.resolve_library(probe)}
        with self.lock:
            self.plan = {}
            for row in rows:
                entry = lib.get(row["model_key"], {})
                for v in row["variants"]:
                    self.plan[v["rel"]] = (row["model_key"], _load_key(entry, v), v)
        mem = probe["memory"]
        budget, why = optimizer.budget_bytes(mem, self.settings())
        return {"target": t.name, "host": {k: probe[k] for k in ("os", "machine", "hostname", "downloads_folder", "downloads_mounted")},
                "memory": mem, "budget_bytes": budget, "budget_why": why, "models": rows,
                "orphan_configs": sorted(set(probe["configs"]) - set(self.plan))}

    def _backup(self, t, configs, note):
        rows = [{"rel": rel, "before": text, "after": text} for rel, text in configs.items()]
        return self.history.record(t.name, "backup", rows, note)

    def backup(self, _body):
        t = self.transport()
        configs = t.call("configs")
        return {"snapshot_id": self._backup(t, configs, "Manual backup"), "files": len(configs)}

    def apply(self, body):
        rels = body.get("rels") or []
        with self.lock:
            chosen = {r: self.plan[r] for r in rels if r in self.plan}
        if not chosen:
            raise ValueError("Nothing selected, or the scan is out of date: scan again.")
        t = self.transport()
        live = t.call("configs")
        stale = [r for r, (_, _, v) in chosen.items() if live.get(r) != v["current_text"]]
        if stale:
            raise RuntimeError("These configs changed since the scan; scan again first: " + ", ".join(stale))
        writes = {r: v["proposed_text"] for r, (_, _, v) in chosen.items() if v["proposed_text"] != v["current_text"]}
        if not writes:
            return {"written": [], "message": "Already up to date."}
        rows = [{"rel": r, "model_key": chosen[r][0], "before": live.get(r), "after": txt} for r, txt in writes.items()]
        sid = self.history.record(t.name, "apply", rows, "Applied optimized settings to %d model(s)" % len(rows))
        after = t.call("write", files=writes)["configs"]
        bad = [r for r, txt in writes.items() if after.get(r) != txt]
        return {"snapshot_id": sid, "written": sorted(writes), "verify_failed": bad}

    def restore(self, body):
        snap = self.history.snapshot(int(body["snapshot_id"]))
        if not snap:
            raise ValueError("No such snapshot.")
        t = self.transport()
        if snap["target"] != t.name and not body.get("force"):
            raise RuntimeError("Snapshot was taken on %s but the app is connected to %s." % (snap["target"], t.name))
        files = [f for f in snap["files"] if not body.get("rel") or f["rel"] == body["rel"]]
        live = t.call("configs")
        writes = {f["rel"]: f["before"] for f in files if live.get(f["rel"]) != f["before"]}
        if not writes:
            return {"written": [], "message": "Those files already match the snapshot."}
        rows = [{"rel": r, "model_key": next(f["model_key"] for f in files if f["rel"] == r),
                 "before": live.get(r), "after": txt} for r, txt in writes.items()]
        sid = self.history.record(t.name, "restore", rows, "Restored to the state before snapshot #%d" % snap["id"])
        after = t.call("write", files=writes)["configs"]
        bad = [r for r, txt in writes.items() if after.get(r) != txt]
        return {"snapshot_id": sid, "written": sorted(writes), "verify_failed": bad}

    def history_list(self, _q):
        return {"snapshots": self.history.snapshots()}

    def snapshot(self, q):
        return self.history.snapshot(int(q["id"][0]))

    def sdk(self, _q):
        return sdk_support.status()

    def sdk_install(self, body):
        if body.get("confirm") is not True:
            raise ValueError("Install needs confirmation.")
        return sdk_support.install()

    def benchmark(self, body):
        with self.lock:
            if body.get("rel") not in self.plan:
                raise ValueError("Scan first, then benchmark.")
            model_key, load_key, variant = self.plan[body["rel"]]
        return sdk_support.benchmark(self.settings()["lmstudio_url"], load_key, variant)


def _load_key(entry, variant):
    variants = entry.get("variants") or []
    rel = variant["concrete"].lower()
    for v in variants:
        tail = v.split("@", 1)[-1].lower()
        if rel.endswith(tail) or tail in rel:
            return v if len(variants) > 1 else entry.get("modelKey")
    return entry.get("modelKey")


# ------------------------------------------------------------ HTTP


GET_ROUTES = {"/api/settings": lambda app, q: app.settings(), "/api/history": App.history_list,
              "/api/snapshot": App.snapshot, "/api/sdk": App.sdk}
POST_ROUTES = {"/api/settings": lambda app, b: app.save_settings(b), "/api/discover": App.discover,
               "/api/test": App.test, "/api/scan": App.scan, "/api/apply": App.apply,
               "/api/backup": App.backup, "/api/restore": App.restore,
               "/api/sdk/install": App.sdk_install, "/api/benchmark": App.benchmark}


def make_handler(app, port):
    allowed_hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
    allowed_origins = {"http://" + h for h in allowed_hosts}

    class Handler(BaseHTTPRequestHandler):
        server_version = "lmconfig"
        sys_version = ""

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                             "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(data)

        def _guard(self, api):
            if self.headers.get("Host", "") not in allowed_hosts:
                return "bad host"
            origin = self.headers.get("Origin")
            if origin and origin not in allowed_origins:
                return "bad origin"
            if api and not hmac.compare_digest(self.headers.get("X-LMConfig-Token", ""), app.token):
                return "bad token"
            return None

        def do_GET(self):
            u = urlparse(self.path)
            api = u.path.startswith("/api/")
            err = self._guard(api)
            if err:
                return self._send(403, {"error": err})
            if not api:
                if u.path not in STATIC:
                    return self._send(404, {"error": "not found"})
                name, ctype = STATIC[u.path]
                data = (APP_DIR / "static" / name).read_bytes()
                if name == "index.html":
                    data = data.replace(b"__LMCONFIG_TOKEN__", app.token.encode())
                return self._send(200, data, ctype)
            route = GET_ROUTES.get(u.path)
            if not route:
                return self._send(404, {"error": "not found"})
            self._run(route, parse_qs(u.query))

        def do_POST(self):
            u = urlparse(self.path)
            err = self._guard(True)
            if err:
                return self._send(403, {"error": err})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._send(415, {"error": "JSON only"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"error": "bad Content-Length"})
            if not 0 <= length <= MAX_BODY:
                return self._send(413, {"error": "too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad JSON"})
            route = POST_ROUTES.get(u.path)
            if not route:
                return self._send(404, {"error": "not found"})
            self._run(route, body if isinstance(body, dict) else {})

        def _run(self, route, arg):
            try:
                self._send(200, route(app, arg))
            except (ValueError, RuntimeError, KeyError, transport.TransportError) as e:
                self._send(400, {"error": str(e)})
            except Exception as e:  # surface, don't crash the server
                self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    return Handler


def serve(port=8765, open_browser=True, data_dir=DATA_DIR):
    app = App(data_dir)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app, port))
    url = "http://127.0.0.1:%d/" % port
    print("lmstudio.config running at %s  (Ctrl+C to stop)" % url)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
