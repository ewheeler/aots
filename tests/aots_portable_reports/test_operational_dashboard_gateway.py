"""Build gateway/ locally, then set AOTS_TEST_GATEWAY_IMAGE to its tag and run this file.

The fixture binds only to host loopback and never calls a cloud service or uses live data.
"""

import base64
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
import socket
import subprocess
import time

import pytest

_IMAGE = os.getenv("AOTS_TEST_GATEWAY_IMAGE")
pytestmark = pytest.mark.skipif(not _IMAGE, reason="requires a locally built gateway image")
_ENV_NAME = "AOTS_DASHBOARD_HTPASSWD"
_USER = "viewer-canary-fixture"
_PASSWORD = "password-canary-only-fixture"
_HASH = "$2y$10$T/iAja1qW6O7aYjfuubO6.NlFAOitC3HA19G4k/l.685kkhLXPRG2"
_RECORD = f"{_USER}:{_HASH}"
_PATH = "private-path-canary"
_QUERY = "private-query-canary"
_REFERER = "private-referrer-canary"
_COOKIE = "private-cookie-canary"
_HEADER = "private-header-canary"
_HOST = "private-host-canary"
_OTHER_USER = "unknown-user-canary"
_WRONG_PASS = "wrong-password-canary"
_MALFORMED_AUTH = "malformed-auth-canary"
_HEALTH_BODY = "nonpublic-upstream-health-body-canary"
_POST_BODY = json.dumps({"fixture": "private-post-body-canary", "padding": "x" * 65536})
_CANARIES = (
    _PATH, _QUERY, _USER, _PASSWORD, _HASH, _REFERER, _COOKIE, _HEADER, _HOST, _OTHER_USER,
    _WRONG_PASS, _MALFORMED_AUTH, _HEALTH_BODY, "private-post-body-canary",
)

# Synthetic upstream in the same container network namespace, as an App Service sidecar
# would be. It is not exposed to the host, and has no external network dependencies.
_FIXTURE = f"""set -eu
mkdir /tmp/aots-gateway-fixture
cd /tmp/aots-gateway-fixture
printf 200 > tile_status
printf 200 > dash_status
cat > fixture.js <<'JS'
import fs from 'fs';
async function response(r) {{
    if (r.uri === '/health' || r.uri === '/_dash-dependencies') {{
        if (r.method !== 'GET' || r.variables.args || r.headersIn.Authorization
            || r.headersIn.Cookie || r.headersIn.Referer || r.headersIn['X-Fixture']) {{
            r.return(422, '{_HEALTH_BODY}');
            return;
        }}
        const file = r.uri === '/health' ? 'tile_status' : 'dash_status';
        r.return(Number(fs.readFileSync(`/tmp/aots-gateway-fixture/${{file}}`, 'utf8')),
                 '{_HEALTH_BODY}');
        return;
    }}
    if (r.uri === '/_dash-update-component') {{
        r.return(200, await r.readRequestText());
        return;
    }}
    r.headersOut['Cache-Control'] = 'public, max-age=86400';
    if (r.uri === '/existing-csp') {{
        r.headersOut['Content-Security-Policy'] = "default-src 'self'";
    }}
    r.headersOut['Referrer-Policy'] = 'unsafe-url';
    r.headersOut['Set-Cookie'] = 'upstream=fixture';
    r.return(200, JSON.stringify({{
        path: r.uri, query: r.variables.args, host: r.headersIn.Host,
        authorization: r.headersIn.Authorization, cookie: r.headersIn.Cookie,
        referer: r.headersIn.Referer, arbitrary: r.headersIn['X-Fixture'],
    }}));
}}
export default {{ response }};
JS
cat > fixture.conf <<'NGINX'
load_module /usr/lib/nginx/modules/ngx_http_js_module.so;
pid /tmp/aots-gateway-fixture/nginx.pid;
error_log /dev/null;
events {{ worker_connections 32; }}
http {{
    access_log off;
    client_body_buffer_size 128k;
    client_body_temp_path /run/aots-gateway/no-spool;
    proxy_temp_path /run/aots-gateway/no-spool;
    fastcgi_temp_path /run/aots-gateway/no-spool;
    uwsgi_temp_path /run/aots-gateway/no-spool;
    scgi_temp_path /run/aots-gateway/no-spool;
    js_engine qjs;
    js_import fixture from /tmp/aots-gateway-fixture/fixture.js;
    server {{
        listen 127.0.0.1:8000;
        location / {{ js_content fixture.response; }}
    }}
}}
NGINX
nginx -e /dev/null -c /tmp/aots-gateway-fixture/fixture.conf
"""


def _docker(*args, env=None, input=None):
    return subprocess.run(
        ["docker", *args], input=input, env=env, text=True, capture_output=True,
        check=True, timeout=12,
    ).stdout.strip()


@pytest.fixture(scope="module", autouse=True)
def match_image_platform():
    platform = _docker("image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", str(_IMAGE))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DOCKER_DEFAULT_PLATFORM", platform)
        yield


@contextmanager
def _container(*options, command=()):
    container = _docker(
        "run", "--detach", "--pull", "never", "--publish", "127.0.0.1::8080",
        "--env", _ENV_NAME, *options, str(_IMAGE), *command,
        env={**os.environ, _ENV_NAME: _RECORD},
    )
    try:
        port = int(_docker("port", container, "8080/tcp").rsplit(":", 1)[1])
        _eventually(lambda: _request(port, "/")[0] == 401)
        yield container, port
    finally:
        _docker("rm", "--force", container)


def _eventually(predicate):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except OSError:
            pass
        time.sleep(0.05)
    pytest.fail("gateway did not reach the expected local state")


def _basic(username, password):
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _headers(authorization):
    return {
        "Host": f"{_HOST}.invalid", "Authorization": authorization,
        "Cookie": f"value={_COOKIE}", "Referer": f"https://example.invalid/{_REFERER}",
        "X-Fixture": _HEADER,
    }


def _request(port, path, *, method="GET", headers=None, body=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
        connection.request(method, path, headers=headers or {}, body=body)
        response = connection.getresponse()
        return response.status, response.headers, response.read()


def _logs(container):
    result = subprocess.run(
        ["docker", "logs", container], capture_output=True, text=True, check=True, timeout=5,
    )
    return result.stdout + result.stderr


def _assert_sanitized(logs):
    for canary in (*_CANARIES, *(
        _basic(user, password).split()[1]
        for user, password in ((_USER, _PASSWORD), (_USER, _WRONG_PASS), (_OTHER_USER, _PASSWORD))
    )):
        assert canary not in logs
    assert all(json.loads(line)["component"] == "gateway" for line in logs.splitlines())


def test_gateway_contract():
    credentials = _headers(_basic(_USER, _PASSWORD))
    with _container() as (container, port):
        _docker("exec", "-i", container, "/bin/sh", input=_FIXTURE)
        _eventually(lambda: _request(port, "/health")[0] == 200)
        assert _docker(
            "exec", container, "stat", "-c", "%a:%u:%g", "/run/aots-gateway/htpasswd",
        ) == "600:101:101"

        status, headers, body = _request(port, f"/{_PATH}?id={_QUERY}", headers=credentials)
        assert status == 200
        assert json.loads(body) == {"path": f"/{_PATH}", "query": f"id={_QUERY}", "host": "localhost"}
        assert headers.get_all("Cache-Control") == ["no-store"]
        assert headers.get_all("Referrer-Policy") == ["strict-origin"]
        assert headers["Content-Security-Policy"] is None
        assert _request(port, "/existing-csp", headers=credentials)[1].get_all(
            "Content-Security-Policy",
        ) == ["default-src 'self'"]
        assert headers["Set-Cookie"] is None
        assert _request(
            port, "/_dash-update-component", method="POST", body=_POST_BODY,
            headers={**credentials, "Content-Type": "application/json"},
        )[2].decode() == _POST_BODY

        for path in ("/", "/_dash-dependencies", f"/alert-email/{_PATH}/date/country", "/a/../health"):
            rejected, challenge, _ = _request(port, path)
            assert rejected == 401
            assert challenge["WWW-Authenticate"].startswith("Basic ")
            assert challenge["Cache-Control"] == "no-store"
        for bad in (_basic(_USER, _WRONG_PASS), _basic(_OTHER_USER, _PASSWORD), f"Basic {_MALFORMED_AUTH}"):
            assert _request(port, f"/{_PATH}?id={_QUERY}", headers=_headers(bad))[0] == 401

        for prefix, expected in (
            ("/alert-email", "/alert-email"), ("/%61lert-email", "/alert-email"),
            ("/ignored/../warning-email", "/warning-email"), ("//WARNING-email", "/WARNING-email"),
        ):
            status, headers, body = _request(port, f"{prefix}/{_PATH}", headers=credentials)
            assert status == 200
            assert json.loads(body)["path"] == f"{expected}/{_PATH}"
            assert headers.get_all("Content-Security-Policy") == [
                "sandbox; default-src 'none'; style-src 'self' 'unsafe-inline'; img-src data:; "
                "frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
            ]
        assert _request(port, f"/alert-email%25/{_PATH}", headers=credentials)[0] == 400
        with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
            connection.sendall(f"GET /{_PATH}%ZZ?value={_QUERY} HTTP/1.1\r\n"
                               f"Host: {_HOST}.invalid\r\nReferer: {_REFERER}\r\n\r\n".encode())
            with connection.makefile("rb") as response:
                assert response.readline().split()[1] == b"400"

        status, headers, body = _request(port, f"/health?q={_QUERY}", headers=credentials)
        assert (status, headers["Cache-Control"], body) == (200, "no-store", b"OK\n")
        assert _request(port, "/health", method="HEAD")[::2] == (200, b"")
        status, headers, _ = _request(port, "/health", method="POST", body=_POST_BODY)
        assert (status, headers["Allow"], headers["Cache-Control"]) == (405, "GET, HEAD", "no-store")
        assert _request(port, "/health", body=_POST_BODY)[0] == 400
        for probe, failing in (("tile_status", "500"), ("dash_status", "302")):
            path = f"/tmp/aots-gateway-fixture/{probe}"
            _docker("exec", container, "/bin/sh", "-c", f"printf {failing} > {path}")
            assert _request(port, "/health")[::2] == (503, b"Unavailable\n")
            _docker("exec", container, "/bin/sh", "-c", f"printf 200 > {path}")

        _docker("exec", container, "/bin/sh", "-c",
                'kill -QUIT "$(cat /tmp/aots-gateway-fixture/nginx.pid)"')
        _eventually(lambda: _request(port, f"/{_PATH}", headers=credentials)[0] == 502)
        assert _request(port, "/health")[0] == 503
        _eventually(lambda: '"event":"upstream_failure"' in _logs(container))
        logs = _logs(container)
        _assert_sanitized(logs)
        records = [json.loads(line) for line in logs.splitlines()]
        assert any(log["event"] == "auth_rejected" for log in records)
        assert any(log.get("status") == "400" for log in records)
        for tile, dash in (("200", "200"), ("500", "200"), ("200", "302"),
                           ("unreachable", "unreachable")):
            assert any((log.get("tile_health"), log.get("dash_health")) == (tile, dash)
                       for log in records)
        _docker("stop", "--time", "7", container)
        assert _docker("inspect", "--format", "{{.State.ExitCode}}", container) == "0"


@pytest.mark.parametrize("record, event", [(None, "credential_missing"), (
    f"{_RECORD}\n{_OTHER_USER}:{_HASH}", "credential_invalid",
), (f"{_USER}:{{PLAIN}}{_PASSWORD}", "credential_invalid")])
def test_gateway_never_starts_without_valid_credential(record, event):
    env = os.environ.copy()
    env.pop(_ENV_NAME, None)
    if record is not None:
        env[_ENV_NAME] = record
    result = subprocess.run(
        ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--env", _ENV_NAME, str(_IMAGE)],
        capture_output=True, env=env, text=True, timeout=8,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert json.loads(result.stderr)["event"] == event
    _assert_sanitized(result.stderr)


def test_nginx_startup_errors_are_sanitized():
    result = subprocess.run(
        ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--user", "0",
         "--env", _ENV_NAME, "--entrypoint", "/bin/sh", str(_IMAGE), "-c",
         f"printf '\\n{_HEADER};\\n' >> /etc/aots-gateway/nginx.conf; "
         "exec /usr/local/bin/aots-gateway"],
        capture_output=True, env={**os.environ, _ENV_NAME: _RECORD}, text=True, timeout=8,
    )
    assert result.returncode == 1
    _assert_sanitized(result.stdout + result.stderr)
    assert any(json.loads(line)["event"] == "nginx_emergency"
               for line in result.stderr.splitlines())


def test_gateway_stops_if_log_relay_cannot_write():
    with _container("--entrypoint", "/bin/sh", command=(
        "-c", "mkfifo /tmp/test-log-sink; "
        "cat /tmp/test-log-sink >&2 & echo $! > /tmp/test-log-sink.pid; "
        "exec /usr/local/bin/aots-gateway 2>/tmp/test-log-sink",
    )) as (container, port):
        _docker("exec", container, "/bin/sh", "-c", 'kill -KILL "$(cat /tmp/test-log-sink.pid)"')
        try:
            _request(port, f"/{_PATH}", headers=_headers(_basic(_OTHER_USER, _WRONG_PASS)))
        except OSError:
            pass  # nginx may exit before its 401 makes it onto the wire
        assert _docker("wait", container) == "1"
        _assert_sanitized(_logs(container))
