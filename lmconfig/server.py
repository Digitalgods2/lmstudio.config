"""Local web server: JSON API plus the single-page UI.

Security model: listens on 127.0.0.1 only; every /api call must carry the
per-run random token embedded in the page (other websites can't read it), and
Host/Origin headers must name this server (blocks DNS rebinding and CSRF).
"""
import hmac
import json
import os
import secrets
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import discovery, jobs, optimizer, sdk_support, suite, transport
from .db import History
from . import research

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR.parent / "data"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/research.js": ("research.js", "text/javascript; charset=utf-8"),
          "/setup.js": ("setup.js", "text/javascript; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/reports.js": ("reports.js", "text/javascript; charset=utf-8"),
            "/simple.js": ("simple.js", "text/javascript; charset=utf-8"),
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
    "theme": "system",
})
THEMES = ("system", "light", "dark", "charcoal", "midnight")
SETTING_TYPES = {"memory_budget_percent": float, "memory_budget_gb": float, "context_cap": int}


class App:
    def __init__(self, data_dir=DATA_DIR):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.data_dir / "settings.json"
        self.history = History(self.data_dir / "lmconfig.db")
        self.lock = threading.Lock()
        self.scan_target = None
        self.scan_id = 0
        self.plan = {}       # rel -> (model_key, load_key, variant)
        self.token = secrets.token_urlsafe(32)
        self._machines = {}  # SSH target -> machine name, for this session
        self.jobs = jobs.Runner()
        self.history.interrupt_running_test_runs()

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
        if s["theme"] not in THEMES:
            raise ValueError("theme must be one of: " + ", ".join(THEMES))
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
        current = self.settings().get("ssh_target") or ""
        return discovery.discover(ports or [1234], current.split("@")[-1] or None)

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

    def _machine(self, t):
        """The name history is filed under: the machine itself, not the address used to reach it.

        The same Mac can be reached as user@name.local or user@192.168.x.y; both must find the
        same backups, benchmarks and choices.
        """
        if not isinstance(t, transport.SSHTransport):
            return t.name
        with self.lock:
            known = self._machines.get(t.name)
        if known:
            return known
        me = t.call("whoami")
        host = (me.get("hostname") or "").split(".")[0].lower()
        user = t.target.split("@")[0] if "@" in t.target else (me.get("user") or "")
        machine = ("%s@%s" % (user, host) if user else host) if host else t.name
        self.history.merge_target(t.name, machine)
        with self.lock:
            self._machines[t.name] = machine
        return machine

    def scan(self, _body):
        t = self.transport()
        tid = self._machine(t)
        put_back = self._restore_pending(t, tid)
        probe = t.call("probe")
        if not probe.get("home_exists"):
            raise RuntimeError("No LM Studio folder found at %s on %s." % (probe["lmstudio_home"], tid))
        if not any(s["target"] == tid for s in self.history.snapshots(limit=1000000)):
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
        rows = optimizer.plan(probe, self.settings(), estimates, self.history.mtp_prefs(tid))
        mtp_runs = self.history.latest_benchmarks(tid, "mtp")
        compare_runs = self.history.latest_benchmarks(tid, "compare")
        setup_runs = self.history.latest_benchmarks(tid, "setup")
        speed_runs = self.history.latest_benchmarks(tid, "speed")
        draft_runs = self.history.latest_benchmarks(tid, "draft")
        for row in rows:
            for v in row["variants"]:
                v["mtp_benchmark"] = mtp_runs.get(v["rel"])
                v["speed_benchmark"] = speed_runs.get(v["rel"])
                v["comparison"] = compare_runs.get(v["rel"])
                v["setup_benchmark"] = setup_runs.get(v["rel"])
                v["draft_benchmark"] = draft_runs.get(v["rel"])
        lib = {i["entry"].get("modelKey"): i["entry"] for i in optimizer.resolve_library(probe)}
        with self.lock:
            self.scan_target = tid
            self.scan_id += 1
            scan_id = self.scan_id
            self.plan = {}
            for row in rows:
                entry = lib.get(row["model_key"], {})
                for v in row["variants"]:
                    self.plan[v["rel"]] = (row["model_key"], _load_key(entry, v), v)
        mem = probe["memory"]
        budget, why = optimizer.budget_bytes(mem, self.settings())
        return {"scan_id": scan_id, "target": tid, "host": {k: probe[k] for k in ("os", "machine", "hostname", "downloads_folder", "downloads_mounted")},
                "memory": mem, "budget_bytes": budget, "budget_why": why, "models": rows,
                "orphan_configs": sorted(set(probe["configs"]) - set(self.plan)), "restored_pending": put_back}

    def _backup(self, t, configs, note):
        rows = [{"rel": rel, "before": text, "after": text} for rel, text in configs.items()]
        return self.history.record(self._machine(t), "backup", rows, note)

    def backup(self, _body):
        t = self.transport()
        configs = t.call("configs")
        return {"snapshot_id": self._backup(t, configs, "Manual backup"), "files": len(configs)}

    def research_trial(self, body):
        _, load_key, variant = self._planned(body["rel"])
        preview = research.preview(self, body)
        if preview["text"] != body.get("preview"):
            raise ValueError("Preview has changed. Review again.")
        cfg = json.loads(variant.get("current_text") or "{}")
        fields = optimizer._fields(cfg, "operation")
        baseline, saved = {}, {}
        for name, key in research.FIELDS.items():
            value = fields.get("llm.prediction." + key)
            saved[name] = value
            if isinstance(value, dict):
                value = value.get("value") if value.get("checked") else None
            if value is not None:
                baseline[key] = value
        inputs = {"context": variant.get("proposed_context"), "samplers": saved}
        url = self.settings()["lmstudio_url"]
        transport = self.transport()

        def work(job):
            target = self._machine(transport)
            original = variant.get("current_text") or ""
            def check_settings():
                live = transport.call("configs").get(body["rel"]) or ""
                if live.replace("\r\n", "\n") != original.replace("\r\n", "\n"):
                    raise ValueError("Your saved settings changed. Scan the library again before comparing.")

            check_settings()
            # Separate loads keep the second run from reusing the first prompt's KV cache.
            def measure(sampling):
                return sdk_support.benchmark(transport, url, load_key, variant, sdk_id=_sdk_id(variant),
                                             job=job, prediction=sampling)
            before = measure(baseline)
            job.check()
            after = measure({**baseline, **preview["prediction"]})
            job.check()
            check_settings()
            return research.record_trial(self, body["rel"], body["id"], target, preview["changes"], before, after, inputs)
        return self._start("research-trial", "Compare current and new sampling settings", body["rel"],
                           2 * sdk_support.speed_steps(), work)

    def research_apply(self, body):
        self._busy_guard("apply research")
        rel = body["rel"]
        entry = self._planned(rel)
        result = research.preview(self, body)
        if result["text"] != body.get("preview"):
            raise ValueError("Preview has changed. Review again.")
        return self.apply({"rels": [rel]}, (entry, result["text"]))

    def apply(self, body, reviewed=None):
        self._busy_guard("apply settings")
        rels = body.get("rels") or []
        with self.lock:
            if body.get("setup") and body.get("scan_id") != self.scan_id:
                raise ValueError("Library was scanned again. Run Quick Setup again.")
            chosen = {r: self.plan[r] for r in rels if r in self.plan}
        if reviewed:
            entry, text = reviewed
            if chosen.get(rels[0]) is not entry:
                raise ValueError("Scan changed. Preview again.")
            chosen[rels[0]] = (*entry[:2], dict(entry[2], proposed_text=text))
        if not chosen:
            raise ValueError("Nothing selected, or the scan is out of date: scan again.")
        t = self.transport()
        tid = self._machine(t)
        if (reviewed or body.get("setup")) and self.scan_target != tid:
            raise ValueError("Target changed. Scan again.")
        if body.get("setup") and (body.get("target") != tid or set(chosen) != set(rels)):
            raise ValueError("Library changed. Run Quick Setup again.")
        live = t.call("configs")
        stale = [r for r, (_, _, v) in chosen.items() if live.get(r) != v["current_text"]]
        if stale:
            raise RuntimeError("These configs changed since the scan; scan again first: " + ", ".join(stale))
        writes = {r: v["proposed_text"] for r, (_, _, v) in chosen.items() if v["proposed_text"] != v["current_text"]}
        if not writes:
            return {"written": [], "message": "Already up to date."}
        rows = [{"rel": r, "model_key": chosen[r][0], "before": live.get(r), "after": txt} for r, txt in writes.items()]
        note = "Applied reviewed sampling defaults" if reviewed else "Applied optimized settings to %d model(s)" % len(rows)
        if body.get("setup"):
            note = "Quick Setup"
        sid = self.history.record(tid, "apply", rows, note)
        after = t.call("write", files=writes)["configs"]
        bad = [r for r, txt in writes.items() if after.get(r) != txt]
        return {"snapshot_id": sid, "written": sorted(writes), "verify_failed": bad}

    def restore(self, body):
        self._busy_guard("restore settings")
        snap = self.history.snapshot(int(body["snapshot_id"]))
        if not snap:
            raise ValueError("No such snapshot.")
        t = self.transport()
        tid = self._machine(t)
        if snap["target"] != tid and not body.get("force"):
            raise RuntimeError("Snapshot was taken on %s but the app is connected to %s." % (snap["target"], tid))
        files = [f for f in snap["files"] if not body.get("rel") or f["rel"] == body["rel"]]
        live = t.call("configs")
        if body.get("setup") and any(live.get(f["rel"]) not in (f["before"], f["after"]) for f in files):
            raise ValueError("Settings changed since Quick Setup. Review the backup in History before restoring.")
        writes = {f["rel"]: f["before"] for f in files if live.get(f["rel"]) != f["before"]}
        if not writes:
            return {"written": [], "message": "Those files already match the snapshot."}
        rows = [{"rel": r, "model_key": next(f["model_key"] for f in files if f["rel"] == r),
                 "before": live.get(r), "after": txt} for r, txt in writes.items()]
        sid = self.history.record(tid, "restore", rows, "Restored to the state before snapshot #%d" % snap["id"])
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

    def _planned(self, rel, selected_only=False):
        with self.lock:
            if rel not in self.plan:
                raise ValueError("Scan first, then benchmark.")
            entry = self.plan[rel]
        if selected_only and not entry[2].get("selected_variant", True):
            raise ValueError("LM Studio only loads a model's selected variant. Select %s in LM Studio's "
                             "My Models, scan again, then benchmark it." % entry[2].get("concrete", rel))
        return entry

    # -------------------------------------------------- long tasks (background jobs)
    def _start(self, kind, title, rel, total, fn):
        """Queue fn(job) as a background job with `total` progress steps; return its snapshot."""
        def run(job):
            job.progress("Starting", step=0, total=total)
            return fn(job)
        job = self.jobs.submit(kind, title, run, rel=rel)
        return {"job": job.snapshot()}

    def _busy_guard(self, what):
        active = self.jobs.active()
        if active:
            raise RuntimeError("Can't %s while \"%s\" is running or queued: it may be swapping a settings file. "
                               "Wait for it to finish, or stop it from the Jobs panel." % (what, active[0].title))

    def benchmark(self, body):
        model_key, load_key, variant = self._planned(body.get("rel"))
        url = self.settings()["lmstudio_url"]

        def work(job):
            result = sdk_support.benchmark(self.transport(), url, load_key, variant, sdk_id=_sdk_id(variant), job=job)
            self.history.add_benchmark(self._machine(self.transport()), variant["rel"], "speed", result)
            return result
        return self._start("speed", "Benchmark %s" % variant["concrete"], variant["rel"], sdk_support.speed_steps(), work)

    def benchmark_mtp(self, body):
        model_key, load_key, variant = self._planned(body.get("rel"))
        if not variant.get("mtp_supported"):
            raise ValueError("This model has no multi-token-prediction layers.")

        def work(job):
            t = self.transport()
            return self._mtp_work(t, self._machine(t), model_key, load_key, variant, job)
        steps = sdk_support.mtp_steps() if variant.get("selected_variant", True) else sdk_support.compare_steps(2)
        return self._start("mtp", "Draft MTP benchmark of %s" % variant["concrete"], variant["rel"], steps, work)

    def _mtp_work(self, t, tid, model_key, load_key, variant, job):
        url = self.settings()["lmstudio_url"]
        if variant.get("selected_variant", True):  # the CLI switches MTP per load
            result = sdk_support.mtp_benchmark(t, url, load_key, variant=variant, job=job)
        else:  # loaded by name: switch MTP in its settings file, then put the file back
            live = t.call("configs").get(variant["rel"])
            sides = {"off": optimizer.with_load_field(live, optimizer.K_MTP, False),
                     "on": optimizer.with_load_field(live, optimizer.K_MTP, True)}
            measured, restored = self._swap_measure(t, tid, model_key, load_key, variant, live, sides,
                                                    "Safety copy before a Draft MTP benchmark of %s" % variant["rel"], job)
            if not restored:
                raise RuntimeError("MTP benchmark done, but the live settings file could not be verified: check History.")
            runs = {k: measured[k]["runs"] for k in ("off", "on")}
            result = dict(sdk_support.mtp_verdict(runs["off"], runs["on"]), runs=runs, model_key=load_key, context=8192)
        self.history.add_benchmark(tid, variant["rel"], "mtp", result)
        return result

    def benchmark_draft(self, body):
        model_key, load_key, variant = self._planned(body.get("rel"), selected_only=True)
        drafts = [c["model_key"] for c in variant.get("draft_candidates") or []]  # never keys from the request
        if not drafts:
            raise ValueError(variant.get("draft_note") or "No compatible draft model.")

        def work(job):
            t = self.transport()
            return self._draft_work(t, self._machine(t), load_key, variant, job)
        return self._start("draft", "Draft-model benchmark of %s" % variant["concrete"], variant["rel"],
                           sdk_support.draft_steps(len(drafts)), work)

    def _draft_work(self, t, tid, load_key, variant, job):
        drafts = [c["model_key"] for c in variant.get("draft_candidates") or []]
        result = sdk_support.draft_benchmark(t, self.settings()["lmstudio_url"], load_key, drafts, variant=variant, job=job)
        self.history.add_benchmark(tid, variant["rel"], "draft", result)
        return result

    def _compare_sides(self, t, variant, live):
        """Pick the 'before' and 'after' config texts for a comparison."""
        tid = self._machine(t)
        for s in self.history.snapshots(limit=1000000):  # newest first
            if s["kind"] != "apply" or s["target"] != tid:
                continue
            row = next((f for f in self.history.snapshot(s["id"])["files"] if f["rel"] == variant["rel"]), None)
            if row and row["after"] == live:
                return (row["before"], live, "Original (before snapshot #%d)" % s["id"],
                        "Current (applied in snapshot #%d)" % s["id"], s["id"])
            if row:
                break  # the file changed again after its last apply
        if variant.get("proposed_text") and variant["proposed_text"] != live:
            return live, variant["proposed_text"], "Current", "Proposed (not applied yet)", None
        raise ValueError("Nothing to compare: this model's settings haven't been changed by the app.")

    def _swap_measure(self, t, tid, model_key, load_key, variant, live, sides, note, job=sdk_support.NOJOB, *, setup=False):
        """Benchmark config texts by writing each to the live file in turn; back up and restore it.

        The live text is also kept as a pending restore until it's back, so a file swapped out
        when the app is closed mid-test is put back at the next scan.
        """
        rel = variant["rel"]
        self.history.record(tid, "backup", [{"rel": rel, "model_key": model_key, "before": live, "after": live}], note)
        self.history.set_pending(tid, rel, live)
        try:
            measure = sdk_support.compare_setup if setup else sdk_support.compare_configs
            measured = measure(t, self.settings()["lmstudio_url"], load_key, rel, sides,
                               sdk_id=_sdk_id(variant), variant=variant, job=job)
        finally:
            restored = t.call("write", files={rel: live})["configs"].get(rel) == live
            if restored:
                self.history.clear_pending(tid, rel)
        return measured, restored

    def _restore_pending(self, t, tid):
        """Put back live files a test swapped out when the app was closed mid-test."""
        pending = self.history.pending(tid)
        if not pending or self.jobs.active():
            return []
        live = t.call("configs")
        rows = [{"rel": rel, "model_key": None, "before": live.get(rel), "after": text} for rel, text in pending.items()]
        self.history.record(tid, "restore", rows, "Put back settings a test had swapped out when the app was closed mid-test")
        after = t.call("write", files=pending)["configs"]
        for rel, text in pending.items():
            if after.get(rel) == text:
                self.history.clear_pending(tid, rel)
        return sorted(pending)

    def compare(self, body):
        model_key, load_key, variant = self._planned(body.get("rel"))
        rel = variant["rel"]
        t = self.transport()
        live = t.call("configs").get(rel)
        if body.get("setup_snapshot") is not None:
            # Bind this test to the exact save the user is looking at, even after a rescan.
            sid = int(body["setup_snapshot"])
            snap = self.history.snapshot(sid)
            tid = self._machine(t)
            row = next((f for f in snap["files"] if f["rel"] == rel), None) if snap else None
            if (not row or snap["kind"] != "apply" or snap["note"] != "Quick Setup" or snap["target"] != tid or
                    row["after"] != live or variant.get("current_text") != live):
                raise ValueError("The saved settings have changed. Run Quick Setup again.")

            def test_setup(job):
                if self._machine(t) != tid or t.call("configs").get(rel) != live:
                    raise ValueError("The saved settings have changed. Run Quick Setup again.")
                measured, restored = self._swap_measure(
                    t, tid, model_key, load_key, variant, live, {"before": row["before"], "after": live},
                    "Safety copy before testing Quick Setup #%d" % sid, job, setup=True)
                if not restored:
                    raise RuntimeError("Could not verify the settings after testing. Scan again to recover the saved file.")
                result = dict(measured, rel=rel, apply_snapshot_id=sid, restored=True,
                              weights_bytes=variant.get("weights_bytes"))
                self.history.add_benchmark(tid, rel, "setup", result)
                return result

            return self._start("compare", "Test Quick Setup for " + variant["concrete"], rel,
                               2 * (1 + sdk_support.speed_steps()), test_setup)
        before, after, before_label, after_label, apply_id = self._compare_sides(t, variant, live)  # errors now, not in the job

        def work(job):
            t = self.transport()
            tid = self._machine(t)
            live = t.call("configs").get(rel)
            measured, restored = self._swap_measure(t, tid, model_key, load_key, variant, live,
                                                    {"before": before, "after": after},
                                                    "Safety copy before a before/after benchmark of %s" % rel, job)
            result = {"rel": rel, "test_context": 8192, "apply_snapshot_id": apply_id, "restored": restored,
                      "settle_s": sdk_support.CONFIG_SETTLE_S,
                      "before": dict(measured["before"], label=before_label, **optimizer.config_facts(before, variant)),
                      "after": dict(measured["after"], label=after_label, **optimizer.config_facts(after, variant))}
            self.history.add_benchmark(tid, rel, "compare", result)
            return result
        return self._start("compare", "Before/after comparison of %s" % variant["concrete"], rel,
                           sdk_support.compare_steps(2), work)

    # -------------------------------------------------- test suite and reports
    def _rates(self, tid):
        """Measured speeds per variant, for time estimates: the newest suite results, else benchmarks."""
        rates = {}
        for rel, r in self.history.latest_benchmarks(tid, "speed").items():
            pps = (r["prompt_tokens"] / r["time_to_first_token_s"]) if r.get("prompt_tokens") and r.get("time_to_first_token_s") else None
            rates[rel] = {"tps": r.get("tokens_per_second"), "pps": pps, "load_s": r.get("load_seconds")}
        for row in self.history.test_results(tid):  # oldest first, so newer results win
            res, d = row["result"], rates.setdefault(row["rel"], {})
            if row["status"] != "ok":
                continue
            if row["test"] == "speed":
                d["tps"] = res.get("tokens_per_second") or d.get("tps")
                d["load_s"] = res.get("load_seconds") or d.get("load_s")
            elif row["test"] == "prefill":
                pps = [x.get("prompt_tokens_per_second") for x in (res.get("sizes") or {}).values() if x.get("prompt_tokens_per_second")]
                if pps:
                    d["pps"] = min(pps)
        return rates

    def _plan_copy(self):
        with self.lock:
            plan = dict(self.plan)
        if not plan:
            raise ValueError("Scan your models first: click Scan library on the Models tab.")
        return plan

    def tests_info(self, _q):
        plan = self._plan_copy()
        tid = self._machine(self.transport())
        models = [{"model_key": mk, "load_key": lk, "sdk_id": _sdk_id(v), "variant": v} for mk, lk, v in plan.values()]
        rates = self._rates(tid)
        estimates = suite.plan_estimate(models, suite.TEST_IDS, rates)
        out = []
        for m in models:
            v = m["variant"]
            out.append({"rel": v["rel"], "model_key": m["model_key"], "concrete": v.get("concrete"), "format": v.get("format"),
                        "selected": v.get("selected_variant", True), "weights_bytes": v.get("weights_bytes"),
                        "model_max_context": v.get("model_max_context"),
                        "skip": {t: suite.applicable(t, v) for t in suite.TEST_IDS if suite.applicable(t, v)},
                        "estimate": estimates.get(v["rel"], {}), "measured_speed": v["rel"] in rates})
        return {"tests": suite.TESTS, "presets": suite.PRESETS, "models": out,
                "runs": self.history.test_runs(tid, limit=20), "target": tid}

    def run_tests(self, body):
        tests = [t for t in suite.TEST_IDS if t in (body.get("tests") or [])]
        plan = self._plan_copy()
        chosen = [plan[r] for r in body.get("rels") or [] if r in plan]
        if not tests or not chosen:
            raise ValueError("Choose at least one test and one model.")
        if not sdk_support.status()["installed"]:
            raise RuntimeError("The tests use the LM Studio SDK, which isn't installed: install it from the Models tab first.")
        tid = self._machine(self.transport())
        models = [{"model_key": mk, "load_key": lk, "sdk_id": _sdk_id(v), "variant": v} for mk, lk, v in chosen]
        estimates = suite.plan_estimate(models, tests, self._rates(tid))
        total_s = sum(sum(e.values()) for e in estimates.values())
        preset = body.get("preset") if body.get("preset") in suite.PRESETS else "custom"
        url = self.settings()["lmstudio_url"]

        def work(job):
            t = self.transport()
            run_id = self.history.start_test_run(tid, preset, {"tests": tests, "rels": [m["variant"]["rel"] for m in models],
                                                               "estimate_s": total_s})
            ctx = suite.Context(url, t,
                                mtp=lambda m, job: self._mtp_work(t, tid, m["model_key"], m["load_key"], m["variant"], job),
                                draft=lambda m, job: self._draft_work(t, tid, m["load_key"], m["variant"], job),
                                memory_estimate=_memory_estimate)

            def record(rel, key, test, status, result):
                self.history.add_test_result(run_id, tid, rel, key, test, status, result)
            try:
                suite.run(job, ctx, models, tests, estimates, record)
            except BaseException as e:
                stopped = job.cancelled
                self.history.finish_test_run(run_id, "cancelled" if stopped else "failed",
                                             "Stopped by you; the results up to then are kept." if stopped else str(e))
                raise
            self.history.finish_test_run(run_id, "done")
            return {"run_id": run_id}
        title = "Test run: %d test%s on %d model%s" % (len(tests), "" if len(tests) == 1 else "s", len(models), "" if len(models) == 1 else "s")
        job = self.jobs.submit("tests", title, work, estimate_s=total_s)
        return {"job": job.snapshot(), "estimate_s": total_s}

    def reports(self, _q):
        plan = self._plan_copy()
        t = self.transport()
        tid = self._machine(t)
        models = {}
        for rel, (mk, lk, v) in plan.items():
            models[rel] = {k: v.get(k) for k in ("rel", "concrete", "format", "weights_bytes", "overhead_bytes", "kv_fixed",
                                                 "kv_per_token", "model_max_context", "current_context", "proposed_context",
                                                 "budget_bytes", "mtp_supported")}
            models[rel].update(model_key=mk, selected=v.get("selected_variant", True),
                               memory_now=optimizer.config_facts(v.get("current_text"), v).get("memory_bytes"))
        return {"target": tid, "models": models, "results": self.history.test_results(tid),
                "runs": self.history.test_runs(tid), "benchmarks": self.history.all_benchmarks(tid),
                "tests": suite.TESTS}

    # -------------------------------------------------- jobs API
    def jobs_list(self, _q):
        return {"jobs": [j.snapshot() for j in reversed(self.jobs.list())]}

    def job(self, q):
        try:
            job = self.jobs.get(int((q.get("id") or ["0"])[0]))
        except ValueError:
            job = None
        if not job:
            raise ValueError("No such job (jobs are kept until the app is closed).")
        return job.snapshot(with_result=True)

    def job_cancel(self, body):
        job = self.jobs.cancel(int(body.get("id") or 0))
        if not job:
            raise ValueError("No such job.")
        if job.status == "running":  # unloading the test copy aborts the request in flight, so the stop is quick
            def abort():
                try:
                    self.transport().call("unload", identifier=sdk_support.BENCH_ID)
                except Exception:
                    pass
            threading.Thread(target=abort, daemon=True).start()
        return job.snapshot()

    def set_mtp(self, body):
        model_key, load_key, variant = self._planned(body.get("rel"))
        if not variant.get("mtp_supported"):
            raise ValueError("This model has no multi-token-prediction layers.")
        t = self.transport()
        tid = self._machine(t)
        enabled = body.get("enabled") is True
        measured = self.history.latest_benchmarks(tid, "mtp").get(variant["rel"])
        reason = ("Draft MTP %s. Measured %s: %s" % ("on" if enabled else "off", measured["measured_at"], measured["explanation"])
                  if measured else "Draft MTP %s (chosen without a benchmark)" % ("on" if enabled else "off"))
        self.history.set_mtp(tid, variant["rel"], enabled, reason)
        return {"rel": variant["rel"], "enabled": enabled, "reason": reason}


def _memory_estimate(variant, ctx):
    """The app's own memory estimate for a variant loaded at ctx tokens (None if unknown)."""
    if not variant.get("kv_per_token") or not variant.get("weights_bytes"):
        return None
    return variant["weights_bytes"] + (variant.get("overhead_bytes") or 0) + (variant.get("kv_fixed") or 0) + ctx * variant["kv_per_token"]


def _sdk_id(variant):
    """Name to load a variant by when it isn't the one LM Studio has selected (None: use the model key)."""
    return None if variant.get("selected_variant", True) else variant.get("concrete")


def _load_key(entry, variant):
    # `lms load` and the SDK accept only the plain model key and always load the variant
    # selected in LM Studio, so other variants can't be benchmarked until they're selected.
    return entry.get("modelKey")


# ------------------------------------------------------------ HTTP


GET_ROUTES = {"/api/settings": lambda app, q: app.settings(), "/api/history": App.history_list,
              "/api/snapshot": App.snapshot, "/api/sdk": App.sdk, "/api/jobs": App.jobs_list, "/api/job": App.job,
              "/api/tests": App.tests_info, "/api/reports": App.reports}
POST_ROUTES = {"/api/research": research.run, "/api/research/trial": App.research_trial, "/api/research/history": research.history,
               "/api/research/preview": research.preview, "/api/research/apply": App.research_apply,
               "/api/settings": lambda app, b: app.save_settings(b), "/api/discover": App.discover,
               "/api/test": App.test, "/api/scan": App.scan, "/api/apply": App.apply,
               "/api/backup": App.backup, "/api/restore": App.restore,
               "/api/sdk/install": App.sdk_install, "/api/benchmark": App.benchmark,
               "/api/benchmark/mtp": App.benchmark_mtp, "/api/benchmark/draft": App.benchmark_draft,
               "/api/mtp": App.set_mtp,
               "/api/compare": App.compare, "/api/job/cancel": App.job_cancel, "/api/tests/run": App.run_tests}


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
                    theme = app.settings().get("theme")
                    data = data.replace(b"__LMCONFIG_THEME__", (theme if theme in THEMES else "system").encode())
                return self._send(200, data, ctype)
            route = GET_ROUTES.get(u.path)
            if not route:
                return self._send(404, {"error": "not found"})
            self._run(route, parse_qs(u.query))

        def do_POST(self):
            u = urlparse(self.path)
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self.close_connection = True
                return self._send(400, {"error": "bad Content-Length"})
            if not 0 <= length <= MAX_BODY:
                self.close_connection = True
                return self._send(413, {"error": "too large"})
            # Read the body before any refusal: closing a socket with unread data makes
            # Windows reset the connection, and the client sees a network error instead.
            raw = self.rfile.read(length)
            err = self._guard(True)
            if err:
                return self._send(403, {"error": err})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._send(415, {"error": "JSON only"})
            try:
                body = json.loads(raw or b"{}")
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


class ExclusiveServer(ThreadingHTTPServer):
    """Owns its port alone. Python's server sets SO_REUSEADDR, which on Windows lets a second copy
    of the app bind the same port silently; the two then split the browser's requests between them."""
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(port=8765, open_browser=True, data_dir=DATA_DIR):
    url = "http://127.0.0.1:%d/" % port
    try:
        httpd = ExclusiveServer(("127.0.0.1", port), None)
    except OSError:
        print("Port %d is already in use: lmstudio.config is probably already running at %s" % (port, url))
        print("Opening that page instead. Close the other window first if you want to restart the app.")
        if open_browser:
            webbrowser.open(url)
        return
    app = App(data_dir)
    httpd.RequestHandlerClass = make_handler(app, port)
    print("lmstudio.config running at %s  (Ctrl+C to stop)" % url)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
