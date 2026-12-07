"""Tests for P&ID Knowledge Studio HTTP server and API endpoints."""

from __future__ import annotations

import http.client
import json
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "pid-to-kg" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import studio  # noqa: E402


def _req(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def test_studio_end_to_end(tmp_path: Path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), studio.make_handler(tmp_path))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        status, html = _req(port, "GET", "/")
        assert status == 200
        assert "P&amp;ID Knowledge Studio" in html.decode("utf-8")

        status, raw = _req(port, "POST", "/api/load-sample", {})
        assert status == 200
        res = json.loads(raw.decode("utf-8"))
        assert res["project"] == "sample-plant"
        assert res["stats"]["nodes"] > 0

        status, raw = _req(port, "GET", "/api/projects")
        assert status == 200
        projs = json.loads(raw.decode("utf-8"))["projects"]
        assert len(projs) == 1
        assert projs[0]["source_type"] == "dxf"
        assert projs[0]["vision_tokens"] == 0

        status, raw = _req(port, "GET", "/api/project?name=sample-plant")
        assert status == 200
        proj = json.loads(raw.decode("utf-8"))
        assert proj["graph"]["plant"]["name"] == "Sample Plant (DXF)"
        assert "TK-101" in proj["summary"]

        status, raw = _req(
            port,
            "POST",
            "/api/query",
            {"project": "sample-plant", "action": "downstream", "target": "TK-101", "equipment_only": True},
        )
        assert status == 200
        qres = json.loads(raw.decode("utf-8"))
        ids = {row["id"] for row in qres["rows"]}
        assert {"P-101", "E-101"} <= ids

        status, gml = _req(port, "GET", "/api/export?name=sample-plant&format=graphml")
        assert status == 200
        assert b"<graphml" in gml
    finally:
        server.shutdown()
        server.server_close()
