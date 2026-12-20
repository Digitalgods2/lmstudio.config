"""Run agent.py operations on the machine that hosts LM Studio: in-process or over SSH."""
import json
import re
import subprocess
import time
from pathlib import Path

from . import agent

AGENT_SOURCE = Path(agent.__file__).read_text(encoding="utf-8")
_TARGET_RE = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9.-]+$|^(?:[A-Za-z0-9._-]+@)?\[[0-9A-Fa-f:]+\]$")
_PYTHON_RE = re.compile(r"^[A-Za-z0-9_./\\:-]+$")


class TransportError(RuntimeError):
    pass


class LocalTransport:
    name = "this computer"

    def call(self, op, **req):
        reply = agent.handle(dict(req, op=op))
        if not reply["ok"]:
            raise TransportError(reply["error"])
        return reply["result"]


class SSHTransport:
    """Key-based OpenSSH only. Passwords are never asked for, sent or stored."""

    def __init__(self, target, port=None, identity=None, python="python3", timeout=180):
        target = (target or "").strip()
        if not _TARGET_RE.match(target):
            raise TransportError("SSH target must look like user@host or host")
        if identity and str(identity).lstrip().startswith("-"):
            raise TransportError("Private key path can't start with '-'")
        if not _PYTHON_RE.match(python or ""):
            raise TransportError("Remote Python command may only contain letters, digits and ./\\:_-")
        self.target, self.port, self.identity = target, port, identity
        self.python, self.timeout = python, timeout
        self.name = target

    def _cmd(self):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if self.port:
            cmd += ["-p", str(int(self.port))]
        if self.identity:
            cmd += ["-i", str(Path(self.identity).expanduser())]
        return cmd + ["--", self.target, self.python, "-"]

    def call(self, op, **req):
        request = json.dumps(dict(req, op=op))
        script = "REQUEST = %s\n%s" % (json.dumps(request), AGENT_SOURCE)
        for attempt in (1, 2):
            try:
                res = subprocess.run(self._cmd(), input=script, capture_output=True, text=True,
                                     encoding="utf-8", timeout=self.timeout)
            except FileNotFoundError:
                raise TransportError("The ssh command isn't installed or isn't on PATH.")
            except subprocess.TimeoutExpired:
                raise TransportError("SSH to %s timed out." % self.target)
            # Local-network (.local) names sometimes miss on a cold lookup. Nothing ran on the
            # remote side, so trying once more is safe for every operation.
            if attempt == 1 and "Could not resolve hostname" in (res.stderr or "") and agent.BEGIN not in res.stdout:
                time.sleep(1)
                continue
            break
        out = res.stdout
        if agent.BEGIN not in out:
            err = (res.stderr or "").strip().splitlines()
            msg = err[-1] if err else "no reply"
            if "Host key verification failed" in msg:
                msg += (" This computer hasn't trusted that host's SSH key yet. Run `ssh %s` once in a"
                        " terminal, check the fingerprint and answer yes, then try again." % self.target)
            elif "Permission denied" in msg:
                msg += " Key-based login is required; set up an SSH key for this host (see README)."
            elif "command not found" in (res.stderr or "") or "not recognized" in (res.stderr or ""):
                msg += " Python wasn't found there; set 'Python on that computer' in Settings."
            raise TransportError("SSH to %s failed: %s" % (self.target, msg))
        reply = json.loads(out.split(agent.BEGIN, 1)[1].split(agent.END, 1)[0])
        if not reply["ok"]:
            raise TransportError(reply["error"])
        return reply["result"]


def from_settings(s):
    if s.get("access") == "ssh":
        return SSHTransport(s.get("ssh_target"), s.get("ssh_port") or None,
                            s.get("ssh_identity") or None, s.get("remote_python") or "python3")
    return LocalTransport()
