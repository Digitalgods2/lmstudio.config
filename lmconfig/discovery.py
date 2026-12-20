"""Find LM Studio servers on this computer and the local network."""
import ipaddress
import json
import socket
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def local_ipv4s():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    # Ask the OS which interface it would route through. UDP connect sends no packets.
    for probe in ("10.255.255.255", "192.168.255.255", "172.31.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe, 1))
            ips.add(s.getsockname()[0])
            s.close()
        except OSError:
            pass
    return sorted(ip for ip in ips if ipaddress.ip_address(ip).is_private
                  and not ipaddress.ip_address(ip).is_loopback)


def candidate_hosts():
    hosts = ["127.0.0.1"]
    for ip in local_ipv4s():
        net = ipaddress.ip_network(ip + "/24", strict=False)
        hosts += [str(h) for h in net.hosts() if str(h) != ip]
        hosts.append(ip)
    return list(dict.fromkeys(hosts))


def port_open(host, port, timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_json(url, timeout=3):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def identify(host, port):
    """Return LM Studio server details, or None if this isn't LM Studio."""
    base = "http://%s:%d" % (host if ":" not in host else "[%s]" % host, port)
    try:
        data = get_json(base + "/api/v1/models")
        models = data.get("models")
        if isinstance(models, list):
            loaded = [m["key"] for m in models if m.get("loaded_instances")]
            return {"url": base, "host": host, "port": port, "model_count": len(models),
                    "loaded": loaded, "api": "v1"}
    except Exception:
        pass
    try:
        data = get_json(base + "/api/v0/models")
        if isinstance(data.get("data"), list):
            return {"url": base, "host": host, "port": port, "model_count": len(data["data"]),
                    "loaded": [m["id"] for m in data["data"] if m.get("state") == "loaded"], "api": "v0"}
    except Exception:
        pass
    return None


def discover(ports=(1234,)):
    hosts = candidate_hosts()
    pairs = [(h, p) for h in hosts for p in ports]
    with ThreadPoolExecutor(max_workers=128) as pool:
        open_pairs = [hp for hp, ok in zip(pairs, pool.map(lambda hp: port_open(*hp), pairs)) if ok]
        found = [r for r in pool.map(lambda hp: identify(hp[0], hp[1]), open_pairs) if r]
    for f in found:
        f["local"] = f["host"] in ("127.0.0.1", "localhost") or f["host"] in local_ipv4s()
        try:
            f["name"] = socket.gethostbyaddr(f["host"])[0]
        except OSError:
            f["name"] = None
    # The same local server answers on 127.0.0.1 and on this computer's LAN address: list it once.
    local_ports = {f["port"] for f in found if f["host"] == "127.0.0.1"}
    found = [f for f in found if f["host"] == "127.0.0.1" or not (f["local"] and f["port"] in local_ports)]
    found.sort(key=lambda f: (not f["local"], f["host"]))
    return {"found": found, "scanned_hosts": len(hosts), "ports": list(ports)}
