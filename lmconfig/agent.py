"""Helper that runs on the machine hosting LM Studio.

Standard library only, Python 3.8+, any OS. The app either imports it (LM Studio
on this computer) or pipes this file into `python3 -` over SSH (LM Studio on
another computer). Each run reads one JSON request and prints one JSON reply
between the markers below.
"""
import hashlib
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

BEGIN, END = "<<<LMCONFIG-JSON>>>", "<<<END-LMCONFIG-JSON>>>"
CONFIG_SUBDIR = Path(".internal") / "user-concrete-model-default-config"


def lmstudio_home():
    env = os.environ.get("LMSTUDIO_HOME")
    if env:
        return Path(env).expanduser()
    home = Path.home()
    for cand in (home / ".lmstudio", home / ".cache" / "lm-studio"):
        if cand.is_dir():
            return cand
    return home / ".lmstudio"


def config_dir():
    return lmstudio_home() / CONFIG_SUBDIR


# ---------------------------------------------------------------- memory


def memory_info():
    info = {"total_bytes": None, "gpu_wired_limit_bytes": None, "vram_bytes": None,
            "unified": False}
    system = platform.system()
    try:
        if system == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                 text=True, timeout=5).stdout.strip()
            info["total_bytes"] = int(out)
            info["unified"] = platform.machine() == "arm64"
            lim = subprocess.run(["sysctl", "-n", "iogpu.wired_limit_mb"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
            if lim.isdigit() and int(lim) > 0:
                info["gpu_wired_limit_bytes"] = int(lim) * 1024 * 1024
        elif system == "Linux":
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        info["total_bytes"] = int(line.split()[1]) * 1024
        elif system == "Windows":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = MS()
            ms.dwLength = ctypes.sizeof(MS)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
            info["total_bytes"] = int(ms.ullTotalPhys)
    except Exception:
        pass
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=10).stdout
            mib = [int(x) for x in out.split() if x.strip().isdigit()]
            if mib:
                info["vram_bytes"] = sum(mib) * 1024 * 1024
        except Exception:
            pass
    return info


# ---------------------------------------------------------------- GGUF header

_GGUF_SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?",
                 10: "<Q", 11: "<q", 12: "<d"}


def read_gguf_metadata(path, max_array=1024):
    """Return the GGUF key/value header, skipping tokenizer data and big arrays."""
    meta = {}
    with open(path, "rb") as f:
        if f.read(4) != b"GGUF":
            raise ValueError("not a GGUF file")
        version = struct.unpack("<I", f.read(4))[0]
        if version < 2:
            raise ValueError("GGUF v1 is not supported")
        f.read(8)  # tensor count
        n_kv = struct.unpack("<Q", f.read(8))[0]

        def rstr():
            n = struct.unpack("<Q", f.read(8))[0]
            return f.read(n).decode("utf-8", "replace")

        def rval(t, keep=True):
            if t in _GGUF_SCALARS:
                fmt = _GGUF_SCALARS[t]
                return struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
            if t == 8:
                if keep:
                    return rstr()
                n = struct.unpack("<Q", f.read(8))[0]
                f.seek(n, 1)
                return None
            if t == 9:
                et = struct.unpack("<I", f.read(4))[0]
                n = struct.unpack("<Q", f.read(8))[0]
                keep_arr = keep and n <= max_array
                if et in _GGUF_SCALARS and not keep_arr:
                    f.seek(struct.calcsize(_GGUF_SCALARS[et]) * n, 1)
                    return None
                vals = [rval(et, keep_arr) for _ in range(n)]
                return vals if keep_arr else None
            raise ValueError("unknown GGUF type %d" % t)

        for _ in range(n_kv):
            key = rstr()
            t = struct.unpack("<I", f.read(4))[0]
            if key == "tokenizer.ggml.tokens" and t == 9:
                # Fingerprint the vocabulary: a draft model must split text into the same tokens.
                et = struct.unpack("<I", f.read(4))[0]
                n = struct.unpack("<Q", f.read(8))[0]
                if et == 8:
                    h = hashlib.sha256()
                    for _ in range(n):
                        raw = f.read(8)
                        h.update(raw + f.read(struct.unpack("<Q", raw)[0]))
                    meta["_vocab"] = {"size": n, "sha256": h.hexdigest()[:16]}
                    continue
                f.seek(-12, 1)  # not a string array: read it the normal way
            keep = not key.startswith("tokenizer.") or key == "tokenizer.chat_template"
            val = rval(t, keep and key != "tokenizer.chat_template")
            if val is not None:
                meta[key] = val
    return meta


# ---------------------------------------------------------------- model scan

_ARCH_KEYS = ("model_type", "num_hidden_layers", "num_attention_heads", "num_key_value_heads",
              "head_dim", "hidden_size", "sliding_window", "sliding_window_size", "layer_types",
              "max_position_embeddings", "model_max_length", "full_attention_interval",
              "num_experts", "num_local_experts", "n_routed_experts", "num_experts_per_tok",
              "global_head_dim", "num_global_key_value_heads", "attention_k_eq_v",
              "num_kv_shared_layers", "local_layer_ids", "kv_lora_rank", "qk_rope_head_dim",
              "linear_num_key_heads", "linear_num_value_heads", "linear_key_head_dim",
              "linear_value_head_dim", "swa_num_key_value_heads", "swa_head_dim",
              "rope_scaling", "num_nextn_predict_layers")


_MTP_TENSOR_RE = re.compile(r"(^|\.)(mtp|nextn)", re.I)


def _safetensor_names(d):
    """Tensor names of a safetensors model, from the index file or each file's header."""
    idx = d / "model.safetensors.index.json"
    if idx.is_file():
        return list(json.loads(idx.read_text("utf-8")).get("weight_map", {}))
    names = []
    for f in d.glob("*.safetensors"):
        with open(f, "rb") as fh:
            n = struct.unpack("<Q", fh.read(8))[0]
            if n > 100 * 1024 * 1024:
                raise ValueError("implausible safetensors header in %s" % f.name)
            names += [k for k in json.loads(fh.read(n)) if k != "__metadata__"]
    return names


def _mtp_weights_present(names, layers):
    """MTP layers are stored under an mtp/nextn prefix, or as extra layers past the normal count."""
    for k in names:
        if _MTP_TENSOR_RE.search(k):
            return True
        m = re.search(r"\blayers\.(\d+)\.", k)
        if m and layers and int(m.group(1)) >= layers and "vision" not in k and "visual" not in k:
            return True
    return False


def _mlx_arch(cfg, tensor_names=None):
    text = cfg.get("text_config") or cfg.get("llm_config") or cfg
    arch = {k: text[k] for k in _ARCH_KEYS if k in text}
    arch["architectures"] = cfg.get("architectures")
    arch["top_model_type"] = cfg.get("model_type")
    q = cfg.get("quantization") or cfg.get("quantization_config") or {}
    if isinstance(q, dict):
        arch["quant_bits"] = q.get("bits")
    if "mtp_config" in cfg:
        mtp = cfg["mtp_config"] or {}
        arch["mtp"] = {"num_hidden_layers": mtp.get("num_hidden_layers"),
                       "local_layer_ids": mtp.get("local_layer_ids"),
                       "target_layer_ids": mtp.get("target_layer_ids")}
    elif text.get("mtp_num_hidden_layers") or text.get("num_nextn_predict_layers"):  # Qwen 3.5+/DeepSeek style
        arch["mtp"] = {"num_hidden_layers": int(text.get("mtp_num_hidden_layers") or text.get("num_nextn_predict_layers")),
                       "local_layer_ids": [], "target_layer_ids": None}
    if "mtp" in arch and tensor_names is not None:
        arch["mtp_weights"] = _mtp_weights_present(tensor_names, text.get("num_hidden_layers"))
    return arch


def _dir_size(d):
    return sum(p.stat().st_size for p in d.iterdir() if p.is_file())


def scan_models(root):
    """Find concrete models: MLX/safetensors folders and GGUF files, two levels deep."""
    models = []
    if not root.is_dir():
        return models
    candidates = []
    for a in sorted(root.iterdir()):
        if not a.is_dir() or a.name.startswith("."):
            continue
        candidates.append(a)
        for b in sorted(a.iterdir()):
            if b.is_dir() and not b.name.startswith("."):
                candidates.append(b)
    for d in candidates:
        rel = d.relative_to(root).as_posix()
        files = [p for p in d.iterdir() if p.is_file()]
        if (d / "config.json").is_file() and any(p.suffix == ".safetensors" for p in files):
            entry = {"rel": rel, "format": "safetensors", "size_bytes": _dir_size(d)}
            try:
                cfg = json.loads((d / "config.json").read_text("utf-8"))
                try:
                    names = _safetensor_names(d)
                except Exception:
                    names = None  # can't tell; MTP is offered and the benchmark decides
                entry["arch"] = _mlx_arch(cfg, names)
            except Exception as e:  # keep the model, report the problem
                entry["error"] = "config.json: %s" % e
            models.append(entry)
        for g in files:
            if g.suffix.lower() == ".gguf" and not g.name.lower().startswith("mmproj"):
                mm = [p for p in files if p.name.lower().startswith("mmproj")]
                entry = {"rel": rel + "/" + g.name, "format": "gguf", "size_bytes": g.stat().st_size,
                         "mmproj": [p.name for p in mm], "mmproj_bytes": [p.stat().st_size for p in mm]}
                try:
                    entry["gguf"] = read_gguf_metadata(g)
                    entry["vocab"] = entry["gguf"].pop("_vocab", None)
                except Exception as e:
                    entry["error"] = "gguf header: %s" % e
                models.append(entry)
    return models


def hub_models(home):
    out = {}
    base = home / "hub" / "models"
    if not base.is_dir():
        return out
    for mf in base.glob("*/*/manifest.json"):
        try:
            data = json.loads(mf.read_text("utf-8"))
        except Exception:
            continue
        keys = []
        for dep in data.get("dependencies", []):
            if dep.get("purpose") == "baseModel":
                keys += dep.get("modelKeys", [])
        out["%s/%s" % (data.get("owner"), data.get("name"))] = keys
    return out


def lms_exe(home):
    exe = home / "bin" / ("lms.exe" if platform.system() == "Windows" else "lms")
    if not exe.exists():
        found = shutil.which("lms")
        if not found:
            return None
        exe = Path(found)
    return exe


def lms_list(home):
    exe = lms_exe(home)
    if not exe:
        return None
    try:
        out = subprocess.run([str(exe), "ls", "--json"], capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout)
    except Exception:
        return None


_UNITS = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3}


def estimate(req):
    """LM Studio's own memory estimate for loading model_key at each context length."""
    exe = lms_exe(lmstudio_home())
    if not exe:
        raise RuntimeError("lms CLI not found")
    key = str(req["model_key"])
    if key.startswith("-"):
        raise ValueError("bad model key")
    out = {}
    for ctx in req.get("contexts", [8192, 131072]):
        res = subprocess.run([str(exe), "load", key, "--estimate-only", "-y", "-c", str(int(ctx))],
                             capture_output=True, text=True, timeout=120)
        total = None
        for line in (res.stdout + res.stderr).splitlines():
            parts = line.replace(":", " ").split()
            if line.strip().startswith("Estimated Total Memory") and len(parts) >= 2 and parts[-1] in _UNITS:
                total = float(parts[-2]) * _UNITS[parts[-1]]
        out[str(int(ctx))] = total
    return out


def read_configs():
    cdir = config_dir()
    out = {}
    if cdir.is_dir():
        for p in sorted(cdir.rglob("*.json")):
            out[p.relative_to(cdir).as_posix()] = p.read_text("utf-8")
    return out


def probe(_req):
    home = lmstudio_home()
    settings = {}
    try:
        settings = json.loads((home / "settings.json").read_text("utf-8"))
    except Exception:
        pass
    downloads = Path(settings.get("downloadsFolder") or (home / "models")).expanduser()
    roots = [downloads] + ([home / "models"] if (home / "models") != downloads else [])
    models = []
    for r in roots:
        for m in scan_models(r):
            m["root"] = str(r)
            models.append(m)
    bundled = home / ".internal" / "bundled-models"
    for m in scan_models(bundled):
        m["root"] = str(bundled)
        models.append(m)
    return {
        "os": platform.system(), "machine": platform.machine(), "hostname": platform.node(),
        "python": platform.python_version(), "lmstudio_home": str(home),
        "home_exists": home.is_dir(), "config_dir": str(config_dir()),
        "downloads_folder": str(downloads), "downloads_mounted": downloads.is_dir(),
        "memory": memory_info(), "models": models, "hub": hub_models(home),
        "lms_ls": lms_list(home), "configs": read_configs(),
    }


# ---------------------------------------------------------------- writes


def _safe_path(rel):
    base = config_dir().resolve()
    p = (base / rel).resolve()
    if base != p and base not in p.parents:
        raise ValueError("refusing to touch a path outside the config folder: %s" % rel)
    if p.suffix != ".json":
        raise ValueError("only .json config files may be written: %s" % rel)
    return p


def write(req):
    """req['files'] maps relative path -> new text, or None to delete the file."""
    files = req.get("files") or {}
    targets = {rel: _safe_path(rel) for rel in files}  # validate everything first
    for rel, text in files.items():
        if text is not None:
            json.loads(text)  # never write a file LM Studio can't parse
    for rel, text in files.items():
        p = targets[rel]
        if text is None:
            if p.exists():
                p.unlink()
            root, d = config_dir().resolve(), p.parent
            while d != root and root in d.parents:  # drop folders this leaves empty, never the config dir
                try:
                    d.rmdir()  # only succeeds when empty
                except OSError:
                    break
                d = d.parent
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".lmconfig-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, p)
    return {"configs": read_configs()}


_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _lms_run(args, timeout):
    exe = lms_exe(lmstudio_home())
    if not exe:
        raise RuntimeError("lms CLI not found")
    res = subprocess.run([str(exe)] + args, capture_output=True, text=True, timeout=timeout,
                         stdin=subprocess.DEVNULL)
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "\n", res.stdout + "\n" + res.stderr).replace("\r", "\n")
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("Loading ")]
    return res.returncode, lines


def load(req):
    """Load a model under a temporary identifier, optionally with Draft MTP on/off and a draft model."""
    key, ident = str(req["model_key"]), str(req["identifier"])
    if key.startswith("-") or not _IDENT_RE.match(ident):
        raise ValueError("bad model key or identifier")
    args = ["load", key, "--identifier", ident, "-y", "-c", str(int(req.get("context", 8192))),
            "--ttl", str(int(req.get("ttl", 900)))]
    if req.get("mtp") is not None:  # None: leave Draft MTP to the model's saved settings
        args.append("--speculative-draft-mtp" if req["mtp"] else "--no-speculative-draft-mtp")
    if req.get("draft"):  # a separate, smaller model that drafts tokens for this one
        draft = str(req["draft"])
        if draft.startswith("-"):
            raise ValueError("bad draft model key")
        args += ["--speculative-draft-simple", "--speculative-draft-model", draft]
    code, lines = _lms_run(args, timeout=900)
    if code != 0 or not any("loaded successfully" in l.lower() for l in lines):
        detail = [l for l in lines if not l.startswith(("lms ", "To ", "$"))][:2]
        raise RuntimeError("lms load failed: " + (" ".join(detail) if detail else "no output"))
    return {"message": next(l for l in lines if "loaded successfully" in l.lower())}


def unload(req):
    ident = str(req["identifier"])
    if not _IDENT_RE.match(ident):
        raise ValueError("bad identifier")
    code, lines = _lms_run(["unload", ident], timeout=120)
    return {"unloaded": code == 0, "message": lines[-1] if lines else ""}


def memstat(_req):
    """Memory in use on this computer right now, to measure what a loaded model takes."""
    system = platform.system()
    if system == "Darwin":  # what Activity Monitor counts as used: active + wired + compressed
        out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10).stdout
        page = int(re.search(r"page size of (\d+)", out).group(1))
        pages = {m.group(1): int(m.group(2)) for m in re.finditer(r'^"?([^:"]+)"?:\s+(\d+)\.', out, re.M)}
        used = sum(pages.get(k, 0) for k in ("Pages active", "Pages wired down", "Pages occupied by compressor")) * page
    elif system == "Linux":
        with open("/proc/meminfo") as f:
            kb = {line.split(":")[0]: int(line.split()[1]) for line in f if line.split()[1:2] and line.split()[1].isdigit()}
        used = (kb["MemTotal"] - kb.get("MemAvailable", kb.get("MemFree", 0))) * 1024
    elif system == "Windows":
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        ms = MS()
        ms.dwLength = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
        used = int(ms.ullTotalPhys - ms.ullAvailPhys)
    else:
        raise RuntimeError("Can't read memory use on %s" % system)
    result = {"used_bytes": used}
    if _req.get("available"):
        if system == "Windows":
            total = int(ms.ullTotalPhys)
        elif system == "Linux":
            total = kb["MemTotal"] * 1024
        else:
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=5))
        if total:
            result["available_bytes"] = max(0, total - used)
        if system != "Darwin" and shutil.which("nvidia-smi"):
            try:
                free = subprocess.check_output(
                    ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                    text=True, timeout=5, stderr=subprocess.DEVNULL)
                result["free_vram_bytes"] = sum(int(x) for x in free.split()) * 1024 ** 2
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
    return result


def whoami(_req):
    import getpass
    return {"hostname": platform.node(), "user": getpass.getuser()}


OPS = {"whoami": whoami, "probe": probe, "write": write, "estimate": estimate, "configs": lambda _req: read_configs(),
       "load": load, "unload": unload, "memstat": memstat}


def handle(req):
    try:
        return {"ok": True, "result": OPS[req["op"]](req)}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


if __name__ == "__main__":
    request = json.loads(os.environ.get("LMCONFIG_REQUEST") or REQUEST)  # noqa: F821
    sys.stdout.write(BEGIN + json.dumps(handle(request)) + END + "\n")
