"""Tiny Home Assistant REST client (stdlib only)."""
import json, urllib.request

import settings as C

HA = C.HA_URL


def token():
    return open(C.HA_TOKEN_FILE).read().strip()


def api(method, path, body=None):
    req = urllib.request.Request(
        HA + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def service(domain, name, data, response=False):
    return api("POST", f"/api/services/{domain}/{name}" + ("?return_response" if response else ""), data)
