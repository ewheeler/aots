"""Deterministically exercise the real dashboard and its gateway on loopback only."""

import base64
import gzip
import json
import re
import socket
import sys
import time
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

CANARIES = {kind: f"aots-operational-{kind}-canary" for kind in (
    "user", "password", "wrong-user", "wrong-password", "query", "uri", "cookie", "referer", "callback",
    "malformed", "forwarded",
)}
# Public test-only bcrypt record; never use this credential outside the offline smoke.
HTPASSWD = f"{CANARIES['user']}:$2y$10$AENWsEesPNeoNbc7/Avz7O7lK2c08FMXhTgObWnc4ndBW.RIn/zli"
AUTH = base64.b64encode(f"{CANARIES['user']}:{CANARIES['password']}".encode()).decode()
WRONG_AUTH = base64.b64encode(f"{CANARIES['wrong-user']}:{CANARIES['wrong-password']}".encode()).decode()
HEADERS = {
    "Authorization": f"Basic {AUTH}", "Cookie": f"probe={CANARIES['cookie']}",
    "Referer": f"https://example.invalid/{CANARIES['referer']}", "X-Forwarded-For": CANARIES["forwarded"],
}
FORECASTS = (("20500101000000", 3), ("20500101060000", 12))
FIXTURE_ROOT = "/aots-fixtures"
EMAIL_ORIGIN_CSP = (
    "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
)
EMAIL_GATEWAY_CSP = (
    "sandbox; default-src 'none'; style-src 'self' 'unsafe-inline'; img-src data:; frame-ancestors 'self'; "
    "base-uri 'none'; form-action 'none'"
)
SMOKE_RESULT = {
    "network": "none+shared-loopback", "fixture": "two-local-wind-runs-v1", "basic_authentication": "passed",
    "operational_dash": "passed", "vector_tiles": "passed", "health": "passed",
    "stored_email_not_found_isolation": "passed",
    "wind_stats": "passed", "wind_point_values": "passed",
    "failure_paths": "passed", "container_output_privacy": "passed",
}


class SmokeError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise SmokeError(message)


def create_fixture(root):
    import mercantile
    import pandas as pd

    tiles = root / "views" / "mercator_views"
    tiles.mkdir(parents=True)
    key = mercantile.quadkey(8192, 8191, 14)
    pd.DataFrame({"TILE_ID": [key], "POPULATION": [17]}).to_parquet(tiles / "ZZZ_14.parquet", index=False)
    for forecast, exposure in FORECASTS:
        (tiles / f"ZZZ_OFFLINE_{forecast}_34_14.csv").write_text(
            f"TILE_ID,PROBABILITY,E_POPULATION\n{key},0.75,{exposure}\n", encoding="utf-8",
        )


def request(path, *, port=8080, method="GET", headers=None, body=None, timeout=5):
    require(path.startswith("/") and not path.startswith("//"), "Smoke request is not a local origin path")
    with closing(HTTPConnection("127.0.0.1", port, timeout=timeout)) as conn:
        conn.request(method, path, body=body, headers=headers or {})
        reply = conn.getresponse()
        limit = 2 * 1024 * 1024
        data = reply.read(limit + 1)
        require(len(data) <= limit, "Operational smoke response exceeded its size limit")
        response_headers = {key.lower(): value for key, value in reply.getheaders()}
        policies = reply.headers.get_all("Content-Security-Policy")
        if policies:
            response_headers["content-security-policy"] = ", ".join(policies)
        return reply.status, response_headers, data


def wait_for_gateway():
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            status, _, body = request("/health", timeout=3)
            if status == 200 and body == b"OK\n":
                return
        except (OSError, HTTPException):
            pass
        time.sleep(0.25)
    raise SmokeError("Real gateway and origin backends did not become ready")


def verify_authentication():
    require(request("/health", method="HEAD")[0::2] == (200, b""), "Gateway HEAD health endpoint failed")
    for path in ("/", "/_dash-layout", "/tiles/", "/alert-email/", "/health/"):
        for supplied in ({}, {"Authorization": f"Basic {WRONG_AUTH}"}):
            status, headers, _ = request(path, headers=supplied)
            require(status == 401 and headers.get("www-authenticate", "").startswith("Basic ")
                    and headers.get("cache-control") == "no-store", "Gateway did not fail closed on authentication")


def verify_dash_and_tiles():
    import mapbox_vector_tile

    status, headers, page = request(f"/?probe={CANARIES['query']}", headers=HEADERS)
    require(status == 200 and b"_dash-config" in page and b"AoS Hurricane Impact" in page
            and headers.get("cache-control") == "no-store" and headers.get("referrer-policy") == "strict-origin"
            and headers.get("x-content-type-options") == "nosniff", "Unexpected operational Dash shell or gateway headers")
    status, _, layout = request("/_dash-layout", headers=HEADERS)
    require(status == 200 and json.loads(layout)["props"]["id"] == "mantine-provider", "Operational Dash layout failed")
    status, _, callbacks = request("/_dash-dependencies", headers=HEADERS)
    require(status == 200 and any("_pages_content.children" in item["output"] for item in json.loads(callbacks)),
            "Operational Dash callbacks are not registered")
    status, _, resource = request("/map-static/tile_palettes.js", headers=HEADERS)
    require(status == 200 and b"window._AOTS_PALETTES" in resource, "Operational map asset did not load")

    for forecast, exposure in FORECASTS:
        run = f"ZZZ/OFFLINE/{forecast}"
        prefix = f"/tiles/mercator/{run}/14"
        status, headers, body = request(f"{prefix}/8192/8191.pbf?wind_threshold=34", headers=HEADERS)
        require(status == 200 and headers.get("content-type") == "application/x-protobuf"
                and headers.get("content-encoding") == "gzip" and headers.get("cache-control") == "no-store",
                "Real operational tile endpoint did not return a gzipped vector tile")
        features = mapbox_vector_tile.decode(gzip.decompress(body))["tiles"]["features"]
        require(len(features) == 1 and features[0]["geometry"]["type"] == "Polygon"
                and features[0]["properties"]["POPULATION"] == 17
                and features[0]["properties"]["E_POPULATION"] == exposure,
                "Operational tile did not reflect the selected synthetic forecast")
        require(request(f"{prefix}/8193/8191.pbf?wind_threshold=34", headers=HEADERS)[0] == 204,
                "Empty neighboring tile returned a feature")
        status, _, body = request(f"/stats/{run}?wind_threshold=34", headers=HEADERS)
        require(status == 200 and json.loads(body)["E_population"] == {"min": exposure, "max": exposure},
                "Operational wind stats did not reflect the selected synthetic forecast")
        status, _, body = request(f"/tile-value/{run}?wind_threshold=34&lon=0.01&lat=0.01", headers=HEADERS)
        require(status == 200 and json.loads(body)["E_POPULATION"] == exposure,
                "Operational point value did not reflect the selected synthetic forecast")


def verify_missing_email(status, headers, *, via_gateway):
    policies = {policy.strip() for policy in headers.get("content-security-policy", "").split(",")}
    expected = {EMAIL_ORIGIN_CSP, EMAIL_GATEWAY_CSP} if via_gateway else {EMAIL_ORIGIN_CSP}
    require(status == 404 and headers.get("content-type", "").split(";", 1)[0] == "text/plain"
            and expected <= policies and headers.get("x-content-type-options") == "nosniff"
            and (not via_gateway or headers.get("cache-control") == "no-store"),
            "Stored email not-found response did not have isolated plain-text headers")


def verify_failure_paths():
    status, headers, _ = request("/health", method="POST", headers=HEADERS, body=b"test")
    require(status == 405 and headers.get("allow") == "GET, HEAD", "Gateway accepted a mutating health method")
    require(request("/health", headers=HEADERS, body=b"test")[0] == 400, "Gateway accepted a health request body")
    require(request(f"/{CANARIES['uri']}%252f?probe={CANARIES['query']}", headers=HEADERS)[0] == 400,
            "Gateway accepted an ambiguous URI")

    callback = f"{CANARIES['callback']}.children"
    status, _, _ = request(f"/_dash-update-component?probe={CANARIES['query']}", method="POST",
                           headers={**HEADERS, "Content-Type": "application/json"}, body=json.dumps({
                               "output": callback, "outputs": {"id": CANARIES["callback"], "property": "children"},
                               "inputs": [], "state": [], "changedPropIds": [],
                           }))
    require(status == 500, "Operational Dash did not exercise its request-bearing callback error path")

    malformed = (f"GET /{CANARIES['malformed']}?probe={CANARIES['query']} HTTP/1.1\r\n"
                 f"Host: localhost\r\nHost: duplicate\r\nReferer: {HEADERS['Referer']}\r\nConnection: close\r\n\r\n")
    with socket.create_connection(("127.0.0.1", 8080), timeout=3) as conn, conn.makefile("rb") as reply:
        conn.sendall(malformed.encode())
        require(reply.readline(256).split()[1:2] == [b"400"], "Malformed gateway request was not rejected")

    # Successful HTML comes only from Snowflake's sent-email tables, not the
    # offline tile fixtures. This covers the plain-text 404 response only.
    for path in (f"/alert-email/{CANARIES['uri']}/20500101000000/ZZZ",
                 f"/warning-email/{CANARIES['uri']}/20500101000000"):
        for port in (8000, 8080):
            status, headers, _ = request(path, port=port, headers=HEADERS)
            verify_missing_email(status, headers, via_gateway=(port == 8080))


GATEWAY_ACCESS = {"component", "event", "route", "method", "status", "upstream_status", "duration", "tile_health",
                  "dash_health"}
ORIGIN_LOG = re.compile(
    r"component=(?P<component>[a-z]+) severity=(?:DEBUG|INFO|WARNING|ERROR|CRITICAL) event=(?P<event>[a-z_]+)"
    r"(?: line=[0-9]+| status=(?P<status>[1-5][0-9]{2}) duration_s=[0-9]+\.[0-9]+"
    r"(?: upstream_status=(?P<upstream>[1-5][0-9]{2}|-) upstream_duration_s=(?:[0-9]+\.[0-9]+|-))?)?"
)


def verify_privacy(gateway, origin):
    require(not any(value in text for text in (gateway, origin)
                    for value in (*CANARIES.values(), AUTH, WRONG_AUTH, HTPASSWD)), "Container output disclosed a privacy canary")
    outcomes, native = set(), set()
    for line in gateway.splitlines():
        item = json.loads(line)
        require(item["component"] == "gateway", "Unknown gateway log component")
        if item["event"] == "request":
            require(item.keys() == GATEWAY_ACCESS, "Unexpected gateway access log fields")
            outcomes.add(tuple(item[key] for key in ("route", "method", "status", "upstream_status")))
            if item["route"] == "health" and item["status"] == "200":
                require((item["tile_health"], item["dash_health"]) == ("200", "200"), "Gateway skipped a health backend")
        elif item["source"] == "nginx":
            require(item.keys() == {"component", "source", "level", "event"}, "Unexpected gateway native log fields")
            native.add(item["event"])
        else:
            require(item["source"] == "supervisor" and item.keys() == {"component", "source", "event"},
                    "Unexpected gateway lifecycle log fields")
    require({("health", "GET", "200", ""), ("dashboard", "GET", "401", ""), ("dashboard", "GET", "200", "200"),
             ("dash_asset", "POST", "500", "500"), ("stored_email", "GET", "404", "404"),
             ("map", "GET", "200", "200")} <= outcomes and "auth_rejected" in native
            and any(item[2] == "400" for item in outcomes), "Missing gateway success and failure diagnostics")
    origin_outcomes = set()
    for line in origin.splitlines():
        match = ORIGIN_LOG.fullmatch(line)
        require(match is not None, "Unexpected origin log fields")
        origin_outcomes.add(match.group("component", "event", "status", "upstream"))
    require({("nginx", "request", "200", "200"), ("nginx", "request", "500", "500"),
             ("nginx", "request", "404", "404"), ("gunicorn", "request", "500", None)} <= origin_outcomes,
            "Missing origin success and failure diagnostics")


def main():
    match sys.argv[1:]:
        case ["fixture"]:
            create_fixture(Path(FIXTURE_ROOT))
        case ["credential"]:
            print(f"AOTS_DASHBOARD_HTPASSWD={HTPASSWD}")
        case ["probe"]:
            wait_for_gateway()
            verify_authentication()
            verify_dash_and_tiles()
            verify_failure_paths()
        case ["privacy", gateway, origin]:
            verify_privacy(Path(gateway).read_text(), Path(origin).read_text())
            print(json.dumps(SMOKE_RESULT, sort_keys=True))
        case _:
            raise SmokeError("Unknown operational smoke mode")


if __name__ == "__main__":
    try:
        main()
    except SmokeError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit("Operational smoke failed without exporting request or diagnostic text.") from None
