"""Exercise the release image's actual loopback origin inside its network namespace."""

import base64
import gzip
import io
import json
import os
import signal
import socket
import stat
import sys
import time
from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

CANARIES = {kind: f"synthetic-dashboard-{kind}-canary" for kind in
            ("path", "query", "referer", "cookie", "authorization", "wrong-user", "wrong-password",
             "callback", "malformed")}
AUTH_TOKEN = base64.b64encode(f"synthetic:{CANARIES['authorization']}".encode()).decode()
AUTH_HEADER = f"Basic {AUTH_TOKEN}"
WRONG_AUTH_TOKEN = base64.b64encode(f"{CANARIES['wrong-user']}:{CANARIES['wrong-password']}".encode()).decode()
AUTH_CANARIES = (AUTH_TOKEN, WRONG_AUTH_TOKEN, CANARIES["authorization"], CANARIES["wrong-user"],
                 CANARIES["wrong-password"])
HEADERS = {"Referer": f"https://example.invalid/{CANARIES['referer']}",
           "Cookie": f"probe={CANARIES['cookie']}", "Authorization": AUTH_HEADER}
FORECASTS = (("20500101000000", 3, "01 Jan 2050 00:00"), ("20500101060000", 12, "01 Jan 2050 06:00"))


class SmokeError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise SmokeError(message)


def get_or_post(path, *, payload=None, headers=None, timeout=5, authenticated=True):
    segments = urlsplit(path)
    require(path.startswith("/") and not path.startswith("//") and not segments.scheme and not segments.netloc,
            "Dashboard returned a nonlocal resource")
    headers = {} if headers is None else headers.copy()
    if authenticated:
        headers.setdefault("Authorization", AUTH_HEADER)
    method = "GET"
    if payload is not None:
        method = "POST"
        headers["Content-Type"] = "application/json"
    with closing(HTTPConnection("127.0.0.1", 8000, timeout=timeout)) as conn:
        conn.request(method, path, body=None if payload is None else json.dumps(payload).encode(), headers=headers)
        response = conn.getresponse()
        limit = 2 * 1024 * 1024
        data = response.read(limit + 1)
        require(len(data) <= limit, "Dashboard probe response exceeds limit")
        return response.status, dict((key.lower(), val) for key, val in response.getheaders()), data


def wait_for_origin():
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            if all(get_or_post(path, timeout=1)[0] == 200 for path in ("/health", "/_dash-layout")):
                return
        except (OSError, ConnectionError):
            pass
        time.sleep(0.25)
    raise ValueError("Dash and tile backends did not become ready")


def check_authentication():
    require(get_or_post("/health", authenticated=False)[0] == 200, "Unauthenticated health check failed")
    for path in ("/", "/_dash-layout", "/tiles/", "/report", "/health/", "/unexpected-route"):
        for headers in (None, {"Authorization": f"Basic {WRONG_AUTH_TOKEN}"}):
            status, response_headers, _ = get_or_post(path, headers=headers, authenticated=False)
            require(status == 401 and response_headers.get("www-authenticate", "").startswith("Basic "),
                    "Dashboard route did not reject missing or incorrect credentials")


class ScriptPaths(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        if tag == "script" and (path := dict(attrs).get("src")):
            self.paths.append(path)


def check_dash_and_tiles():
    import mapbox_vector_tile
    from PIL import Image

    status, headers, page = get_or_post(f"/?probe={CANARIES['query']}", headers=HEADERS)
    require(status == 200 and b"_dash-config" in page and b'<html lang="en">' in page and
            "connect-src 'self'" in headers["content-security-policy"] and headers["referrer-policy"] == "no-referrer",
            "Unexpected Dash shell or same-origin privacy policy")
    scripts = ScriptPaths()
    scripts.feed(page.decode())
    require(bool(scripts.paths), "The Dash shell did not advertise any browser scripts")
    for path in scripts.paths:
        require(path.startswith("/_dash-component-suites/") and get_or_post(path)[0] == 200,
                "Dash script is not served by the credential-free origin")
    require(b"Synthetic forecast" in get_or_post("/_dash-layout")[2], "Synthetic Dash layout is missing")

    pixels = []
    for run, exposure, label in FORECASTS:
        status, _, body = get_or_post("/_dash-update-component", payload={
            "output": "..forecast-tile.src...forecast-exposure.children..",
            "outputs": [{"id": "forecast-tile", "property": "src"}, {"id": "forecast-exposure", "property": "children"}],
            "inputs": [{"id": f"forecast-run-{item}", "property": "n_clicks", "value": int(item == run)}
                       for item, _, _ in FORECASTS],
            "state": [], "changedPropIds": [f"forecast-run-{run}.n_clicks"],
        })
        require(status == 200, "Synthetic selection callback failed")
        view = json.loads(body)["response"]
        require(view["forecast-exposure"]["children"] == f"Synthetic expected population exposure: {exposure} ({label} UTC).",
                "Synthetic selection delivered the wrong exposure")
        raster_path = view["forecast-tile"]["src"]
        require(raster_path.startswith("/tiles/raster/"), "Dash selection did not return a raster route")
        status, headers, data = get_or_post(raster_path)
        require(status == 200 and headers["content-type"] == "image/webp", "Synthetic raster is not WebP")
        with Image.open(io.BytesIO(data)) as tile:
            require(tile.format == "WEBP" and tile.size == (512, 512), "Unexpected synthetic raster geometry")
            pixel = tile.convert("RGBA").getpixel((256, 256))
        require(pixel[3] > 0, "Synthetic raster is transparent at the fixture")
        pixels.append(pixel)

        base = f"/tiles/mercator/ZZZ/SYNTHETIC/{run}/14"
        status, headers, data = get_or_post(f"{base}/8192/8191.pbf?wind_threshold=34")
        require(status == 200 and headers.get("content-type") == "application/x-protobuf" and
                headers.get("content-encoding") == "gzip", "Synthetic vector tile did not load as gzip through nginx")
        features = mapbox_vector_tile.decode(gzip.decompress(data))["tiles"]["features"]
        require(len(features) == 1 and features[0]["geometry"]["type"] == "Polygon" and
                features[0]["properties"]["POPULATION"] == 17 and features[0]["properties"]["E_POPULATION"] == exposure,
                "Synthetic vector tile does not match the selected forecast")
        require(get_or_post(f"{base}/8193/8191.pbf?wind_threshold=34")[0] == 204 and
                get_or_post(f"{base}/8192/8191.pbf?wind_threshold=50")[0] == 404,
                "Empty tile or disallowed vector request did not behave as expected")
    require(pixels[0] != pixels[1], "Synthetic WebP pixels did not change between selected runs")
    for denied in ("/report", "/openapi.json", "/preload/ZZZ", "/geojson/ZZZ",
                   "/tiles/mercator/ZZZ/SYNTHETIC/20500101120000/14/8192/8191.pbf?wind_threshold=34"):
        require(get_or_post(denied)[0] == 404, "Non-fixture dashboard route was unexpectedly available")


def check_failure_paths():
    bad_callback = CANARIES["callback"]
    status, _, _ = get_or_post(f"/_dash-update-component?probe={CANARIES['query']}", headers=HEADERS, payload={
        "output": f"{bad_callback}.src", "outputs": {"id": bad_callback, "property": "src"},
        "inputs": [], "state": [], "changedPropIds": [],
    })
    require(status == 500, "Malformed Dash callback did not produce the expected sanitized error")

    request = (f"GET /{CANARIES['malformed']}?probe={CANARIES['query']} HTTP/1.1\r\n"
               "Host: localhost\r\nHost: duplicate\r\n"
               f"Referer: {HEADERS['Referer']}\r\nConnection: close\r\n\r\n").encode()
    with socket.create_connection(("127.0.0.1", 8000), timeout=3) as connection, connection.makefile("rb") as reply:
        connection.sendall(request)
        require(reply.readline(256).split()[1:2] == [b"400"], "Malformed HTTP request was not rejected")

    # Freeze the real Uvicorn process; exiting it would stop the whole entrypoint
    # before nginx could emit its native upstream failure diagnostic.
    children = (Path("/proc/1/task/1/children").read_text().split())
    (tile_pid,) = [int(pid) for pid in children if b"services.synthetic_tiles:app" in
                   Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\x00")]
    os.kill(tile_pid, signal.SIGSTOP)
    try:
        route = f"/tiles/{CANARIES['path']}?probe={CANARIES['query']}"
        require(get_or_post(route, headers=HEADERS, timeout=15)[0] == 504,
                "nginx did not report the real tile upstream timeout")
    finally:
        os.kill(tile_pid, signal.SIGCONT)
    require(get_or_post("/health")[0] == 200, "The tile backend did not recover after the failure probe")

    (runtime,) = Path("/tmp").glob("aots-nginx.*")
    errors = runtime / "error.log"
    require(stat.S_IMODE(runtime.stat().st_mode) == 0o700 and stat.S_IMODE(errors.stat().st_mode) == 0o600,
            "Native nginx diagnostics did not remain in a mode-restricted local sink")
    log = errors.read_text(encoding="utf-8")
    require(not any(canary in log for canary in AUTH_CANARIES),
            "Native nginx diagnostics disclosed authentication credentials")
    require(any("upstream timed out" in line and all(CANARIES[key] in line for key in ("path", "query", "referer"))
                for line in log.splitlines()), "The native sink did not prove request-bearing upstream diagnostics")


def main():
    wait_for_origin()
    check_authentication()
    check_dash_and_tiles()
    check_failure_paths()
    # Never export raw process or native nginx log contents as evidence.
    print(json.dumps({"authentication": "passed", "dash": "passed", "webp": "passed", "vector_tiles": "passed",
                      "failure_paths": "passed", "request_bearing_native_nginx_errors": "retained-locally"},
                     sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except SmokeError as error:
        # Only our fixed assertion messages are safe to print.
        print(f"Dashboard HTTP smoke failed: {error}.", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        print(f"Dashboard HTTP smoke failed ({type(error).__name__}).", file=sys.stderr)
        sys.exit(1)
