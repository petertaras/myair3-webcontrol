#!/usr/bin/env python3
"""MyAir3 WebControl: a LAN-only web UI for an Advantage Air MyAir3 (Series 3) controller.

Talks to the controller's own HTTP/XML API (the same calls the official app
makes after discovery). Python 3 standard library only.

Copyright (c) 2026 Peter Taras. MIT License. Not affiliated with Advantage Air.

Controller API (from MyAir3 Android app 3.290):
  GET /login?password=password
  GET /getSystemData
  GET /getZoneData?zone=N
  GET /setSystemData?airconOnOff=0|1
  GET /setSystemData?mode=1|2|3            (cool, heat, fan; 5 = dry exists but MyAir3 hides it)
  GET /setSystemData?fanSpeed=1|2|3        (low, medium, high; 4 = auto, hidden on MyAir3)
  GET /setSystemData?centralDesiredTemp=N  (minUserTemp..maxUserTemp)
  GET /setZoneData?zone=N&zoneSetting=0|1
  GET /setZoneData?zone=N&userPercentSetting=P

Configuration: see README.md.
"""
import http.client
import ipaddress
import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = os.environ.get("MYAIR3_HOST", "192.168.1.50")
CONTROLLER_PORT = int(os.environ.get("MYAIR3_CONTROLLER_PORT", "80"))
BIND = os.environ.get("MYAIR3_BIND", "0.0.0.0")
PORT = int(os.environ.get("MYAIR3_PORT", "8088"))
ALLOW = [ipaddress.ip_network(c.strip()) for c in
         os.environ.get("MYAIR3_ALLOW", "192.168.1.0/24,127.0.0.0/8").split(",") if c.strip()]
INDEX = (Path(__file__).parent / "index.html").read_bytes()
CTYPES = {".png": "image/png", ".svg": "image/svg+xml"}
STATIC = {p.name: (p.read_bytes(), CTYPES[p.suffix]) for p in (Path(__file__).parent / "static").iterdir()
          if p.suffix in CTYPES}

# The official MyAir3 app hides Dry (mode 5) and Auto fan (4) for MyAir3 systems, so we do too.
MODES = {1: "cool", 2: "heat", 3: "fan"}
FANS = {1: "low", 2: "medium", 3: "high"}
LOG_AGE = 30 * 86400
LOG_LIMIT = 1_000_000
DATE_FORMATS = ("yyyy-mm-dd", "dd/mm/yyyy")
CONTROLLER_NETWORKS = [ipaddress.IPv4Network(n) for n in
                       ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]

_lock = threading.RLock()  # serialise controller I/O and settings/timer changes
_zone_cache = {"t": 0.0, "n": 0, "zones": []}
runtime = None


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


class Runtime:
    def __init__(self, directory, host, port):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "settings.json"
        self.log = directory / "activity.jsonl"
        self.config = {"host": host, "port": port, "dateFormat": DATE_FORMATS[0], "timer": None}
        if self.path.exists():
            self.config.update(json.loads(self.path.read_text()))
        self.changed = threading.Condition(_lock)
        self.faults = set()
        self.poll_error = None

    def save(self, **changes):
        config = self.config | changes
        write_atomic(self.path, json.dumps(config).encode())
        self.config = config

    def settings(self):
        return {key: self.config[key] for key in ("host", "port", "dateFormat")}

    def set_settings(self, req, source):
        if set(req) != {"host", "port", "dateFormat"}:
            raise ValueError("Supply the controller IP address, port and date format")
        if req["dateFormat"] not in DATE_FORMATS:
            raise ValueError("Choose yyyy-mm-dd or dd/mm/yyyy")
        host, port = req["host"], req["port"]
        if not isinstance(host, str):
            raise ValueError("Enter an IPv4 address")
        host = host.strip()
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("The port must be between 1 and 65535")
        endpoint_changed = (host, port) != (self.config["host"], self.config["port"])
        date_changed = req["dateFormat"] != self.config["dateFormat"]
        if endpoint_changed:
            if self.config["timer"]:
                raise ValueError("Cancel the Sleep Timer before changing the controller")
            ip = ipaddress.IPv4Address(host)
            if not any(ip in network for network in CONTROLLER_NETWORKS):
                raise ValueError("Enter a private LAN or Tailscale IPv4 address")
            # Verify the endpoint with a read only. Do not log in or send a setting.
            body = controller_get(host, port, "getSystemData")
            myair3_header = re.match(r"\s*(?:<\?xml[^>]*\?>\s*)?<iZS10\.3>", body)
            if not myair3_header or tag(body, "authenticated") not in ("0", "1"):
                raise ValueError("That address did not respond as a MyAir3 controller")
        if endpoint_changed or date_changed:
            self.save(host=host, port=port, dateFormat=req["dateFormat"])
        if endpoint_changed:
            _zone_cache["t"] = 0.0
            self.faults.clear()
            self.poll_error = None
            self.record(f"Controller: {host}:{port}", source)
        if date_changed:
            self.record(f"Date format: {req['dateFormat']}", source)
        return self.settings()

    def record(self, event, source, error=False):
        row = {"at": time.time(), "event": event[:400], "from": source, "error": error}
        with _lock:
            try:
                with os.fdopen(os.open(self.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as f:
                    f.write((json.dumps(row) + "\n").encode())
                if self.log.stat().st_size > LOG_LIMIT:
                    self.history()
            except OSError:
                logging.exception("Could not write the activity log")

    def history(self):
        """Return oldest first and remove expired rows from the file."""
        try:
            raw = self.log.read_bytes()
        except FileNotFoundError:
            return []
        cutoff = time.time() - LOG_AGE
        rows = []
        for line in raw.splitlines(keepends=True):
            try:
                row = json.loads(line)
                if row["at"] >= cutoff and line.endswith(b"\n"):
                    rows.append((row, line))
            except (ValueError, KeyError, TypeError):
                continue  # ignore an incomplete/corrupt row
        rows.sort(key=lambda r: r[0]["at"])
        size = sum(len(line) for _, line in rows)
        start = 0
        if size > LOG_LIMIT:
            # Leave room for new events rather than rewriting on every append.
            while size > LOG_LIMIT * 9 // 10:
                size -= len(rows[start][1])
                start += 1
        if size != len(raw):
            write_atomic(self.log, b"".join(line for _, line in rows[start:]))
        return [row for row, _ in rows[start:]]

    def timer(self):
        return self.config["timer"] or {"endsAt": None, "minutes": None}

    def set_timer(self, req, source):
        if set(req) == {"cancel"} and req["cancel"] is True:
            if self.config["timer"]:
                self.save(timer=None)
                self.record("Sleep Timer cancelled", source)
        elif set(req) == {"minutes"} and type(req["minutes"]) is int and req["minutes"] in range(30, 241, 30):
            minutes = req["minutes"]
            action = "restarted" if self.config["timer"] else "started"
            self.save(timer={"endsAt": time.time() + minutes * 60, "minutes": minutes})
            self.record(f"Sleep Timer {action}: {minutes} min", source)
        else:
            raise ValueError("Choose 30 to 240 minutes in 30-minute steps")
        self.changed.notify()
        return self.timer()

    def expire_timer(self, now):
        with _lock:
            ends_at = self.timer()["endsAt"]
            if ends_at is None or ends_at > now:
                return
            # Disarm first so an expired timer cannot switch off twice after a restart.
            self.save(timer=None)
            try:
                ctl("setSystemData?airconOnOff=0")
            except Exception as e:
                self.record(f"Sleep Timer could not turn off the air-con: {e}", "Sleep Timer", error=True)
            else:
                self.record("Sleep Timer expired: Air-con off", "Sleep Timer")

    def run(self):
        cleanup = 0
        with self.changed:
            while True:
                if time.monotonic() >= cleanup:
                    try:
                        self.history()
                    except OSError:
                        logging.exception("Could not prune the activity log")
                    cleanup = time.monotonic() + 3600
                try:
                    self.expire_timer(time.time())
                except OSError:
                    logging.exception("Could not save the sleep timer state")
                    self.changed.wait(60)
                    continue
                ends_at = self.timer()["endsAt"]
                remaining = cleanup - time.monotonic()
                if ends_at is not None:
                    remaining = min(remaining, ends_at - time.time())
                self.changed.wait(max(0, remaining))


def controller_get(host, port, path):
    # Connect directly to the configured controller, without redirects or proxies.
    conn = http.client.HTTPConnection(host, port, timeout=6)
    try:
        conn.request("GET", "/" + path)
        with conn.getresponse() as r:
            if r.status != 200:
                raise RuntimeError(f"Controller HTTP error {r.status}")
            body = r.read(131073)
            if len(body) > 131072:
                raise RuntimeError("Controller response was too large")
            return body.decode("utf-8", "replace")
    finally:
        conn.close()


def ctl(path):
    """Call the controller, logging in again if the session has lapsed."""
    with _lock:
        host, port = runtime.config["host"], runtime.config["port"]
        body = controller_get(host, port, path)
        if "<authenticated>1</authenticated>" not in body:
            controller_get(host, port, "login?password=password")
            body = controller_get(host, port, path)
        if "<authenticated>1</authenticated>" not in body:
            raise RuntimeError("controller did not authenticate")
        return body


def tag(xml, name, default=None):
    m = re.search(rf"<{name}>(.*?)</{name}>", xml, re.S)
    return m.group(1).strip() if m else default


def num(v, cast=float, default=None):
    try:
        return cast(v)
    except (TypeError, ValueError):
        return default


def read_system():
    x = ctl("getSystemData")
    const = {num(tag(x, f"zsConstantZone{i}"), int) for i in (1, 2, 3)} - {0, None}
    return {
        "name": tag(x, "name"),
        "on": tag(x, "airconOnOff") == "1",
        "mode": num(tag(x, "mode"), int),
        "fan": num(tag(x, "fanSpeed"), int),
        "actualTemp": num(tag(x, "centralActualTemp")),
        "desiredTemp": num(tag(x, "centralDesiredTemp")),
        "minTemp": num(tag(x, "minUserTemp"), default=16.0),
        "maxTemp": num(tag(x, "maxUserTemp"), default=32.0),
        "error": (tag(x, "airConErrorCode") or "").strip(),
        "numZones": num(tag(x, "numberOfZones"), int, 0),
        "constantZones": sorted(const),
    }


def read_zone(z):
    x = ctl(f"getZoneData?zone={z}")
    return {
        "zone": z,
        "name": tag(x, "name"),
        "open": tag(x, "setting") == "1",
        "percent": num(tag(x, "userPercentSetting"), int),
        "minDamper": num(tag(x, "minDamper"), int, 0),
        "maxDamper": num(tag(x, "maxDamper"), int, 100),
        "percentAvail": tag(x, "userPercentAvail") == "1",
        "actualTemp": num(tag(x, "actualTemp")),
        "lowBattery": tag(x, "hasLowBatt") == "1",
        "motorError": tag(x, "hasMotorError") == "1",
    }


def read_zones(n, max_age=0.0):
    if max_age and _zone_cache["n"] == n and time.time() - _zone_cache["t"] < max_age:
        return _zone_cache["zones"]
    zones = [read_zone(z) for z in range(1, n + 1)]
    _zone_cache.update(t=time.time(), n=n, zones=zones)
    return zones


def state(max_age=0.0):
    s = read_system()
    s["zones"] = read_zones(s["numZones"], max_age)
    s["modes"] = MODES
    s["fans"] = FANS
    faults = set()
    if s["error"] and s["error"] != "0":
        faults.add(f"Air-con error: {s['error']}")
    for z in s["zones"]:
        if z["motorError"]:
            faults.add(f"{zone_name(z)}: Motor error")
        if z["lowBattery"]:
            faults.add(f"{zone_name(z)}: Low battery")
    for fault in sorted(faults - runtime.faults):
        runtime.record(fault, "Controller", error=True)
    runtime.faults = faults
    runtime.poll_error = None
    return s


def zone_name(z):
    name = z["name"] or f"Zone {z['zone']}"
    return name.title() if name.isupper() or name.islower() else name


def change(path, event, source):
    try:
        ctl(path)
    except Exception as e:
        raise RuntimeError(f"{event} failed: {e}") from None
    runtime.record(event, source)


def apply_system(req, sysinfo, source):
    if "on" in req:
        change(f"setSystemData?airconOnOff={1 if req['on'] else 0}",
               f"Air-con: {'On' if req['on'] else 'Off'}", source)
    if "mode" in req:
        m = int(req["mode"])
        if m not in MODES:
            raise ValueError("bad mode")
        change(f"setSystemData?mode={m}", f"Mode: {MODES[m].title()}", source)
    if "fan" in req:
        f = int(req["fan"])
        if f not in FANS:
            raise ValueError("bad fan speed")
        change(f"setSystemData?fanSpeed={f}", f"Fan: {FANS[f].title()}", source)
    if "desiredTemp" in req:
        t = int(round(float(req["desiredTemp"])))
        if not sysinfo["minTemp"] <= t <= sysinfo["maxTemp"]:
            raise ValueError("temperature out of range")
        change(f"setSystemData?centralDesiredTemp={t}", f"Target temperature: {t}°C", source)


def apply_zone(req, sysinfo, source):
    z = int(req["zone"])
    if not 1 <= z <= sysinfo["numZones"]:
        raise ValueError("bad zone")
    current = read_zone(z)
    name = zone_name(current)
    _zone_cache["t"] = 0.0
    if "open" in req:
        change(f"setZoneData?zone={z}&zoneSetting={1 if req['open'] else 0}",
               f"{name}: {'Open' if req['open'] else 'Closed'}", source)
    if "percent" in req:
        p = int(req["percent"])
        if not 0 <= p <= 100 or p % 10:
            raise ValueError("percent must be 0-100 in steps of 10")
        before = current["percent"]
        delta = f" {p - before:+d}%" if before is not None and p != before else ""
        change(f"setZoneData?zone={z}&userPercentSetting={p}", f"{name}{delta}: {p}%", source)


class Handler(BaseHTTPRequestHandler):
    server_version = "myair3-webcontrol/1.0"

    def _allowed(self):
        ip = ipaddress.ip_address(self.client_address[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return any(ip in n for n in ALLOW)

    def _source(self):
        ua = self.headers.get("User-Agent", "")
        devices = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
                   ("Macintosh", "Mac/iPad"), ("Linux", "Linux"))
        label = next((name for token, name in devices if token in ua), None)
        ip = self.client_address[0]
        return f"{ip} ({label})" if label else ip

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html", "/history", "/settings"):
                return self._send(200, INDEX, "text/html; charset=utf-8")
            if path.startswith("/static/"):
                name = path[len("/static/"):]
                if name in STATIC:
                    return self._send(200, *STATIC[name])
                return self._send(404, {"error": "not found"})
            if path == "/api/state":
                with _lock:
                    try:
                        result = state(max_age=4.0)
                    except Exception as e:
                        error = str(e)
                        if runtime.poll_error != error:
                            runtime.record(f"Could not read controller: {error}", "Controller", error=True)
                        runtime.poll_error = error
                        raise
                return self._send(200, result)
            if path == "/api/history":
                with _lock:
                    result = {"events": runtime.history()[::-1], "dateFormat": runtime.config["dateFormat"]}
                return self._send(200, result)
            if path == "/api/settings":
                with _lock:
                    settings = runtime.settings()
                return self._send(200, settings)
            if path == "/api/timer":
                with _lock:
                    timer = runtime.timer()
                return self._send(200, timer)
            return self._send(404, {"error": "not found"})
        except Exception as e:  # controller unreachable etc.
            return self._send(502, {"error": str(e)})

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        # Block cross-site form posts from other origins in the browser.
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._send(415, {"error": "json only"})
        path = urllib.parse.urlparse(self.path).path
        if path not in ("/api/system", "/api/zone", "/api/timer", "/api/history/clear", "/api/settings"):
            return self._send(404, {"error": "not found"})
        source = self._source()
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 <= n <= 4096:
                raise ValueError("Request body must be at most 4096 bytes")
            req = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("Expected a JSON object")
            with _lock:
                if path == "/api/timer":
                    result = runtime.set_timer(req, source)
                elif path == "/api/history/clear":
                    write_atomic(runtime.log, b"")
                    result = {"cleared": True}
                elif path == "/api/settings":
                    result = runtime.set_settings(req, source)
                else:
                    sysinfo = read_system()
                    if path == "/api/system":
                        apply_system(req, sysinfo, source)
                    else:
                        apply_zone(req, sysinfo, source)
                    result = state()
        except (ValueError, KeyError, TypeError) as e:
            runtime.record(f"Error ({path[5:]}): {e}", source, error=True)
            return self._send(400, {"error": str(e)})
        except Exception as e:
            runtime.record(f"Error ({path[5:]}): {e}", source, error=True)
            return self._send(502, {"error": str(e)})
        return self._send(200, result)

    def log_message(self, fmt, *args):
        if self.command == "POST":
            super().log_message(fmt, *args)


if __name__ == "__main__":
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    runtime = Runtime(Path(os.environ.get("MYAIR3_DATA_DIR") or state_home / "myair3-webcontrol"), HOST, CONTROLLER_PORT)
    with ThreadingHTTPServer((BIND, PORT), Handler) as server:
        threading.Thread(target=runtime.run, daemon=True).start()
        print(f"MyAir3 WebControl on http://{BIND}:{PORT} -> controller {runtime.config['host']}; allow {ALLOW}", flush=True)
        server.serve_forever()
