#!/usr/bin/env python3
"""Professional Studio Web UI server for P&ID Knowledge Graph.

Serves a CAD-studio-style interactive web interface for uploading .dxf files
(zero vision tokens), inspecting the Knowledge Graph, running upstream/downstream
and DuckDB SQL queries, reviewing QA reports, and exporting GraphML/JSON.

Usage:
    python studio.py [--work-root work] [--port 8765] [--no-browser]
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent.parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from pidkg.build import build_graph  # noqa: E402
from pidkg.dxf import extract_dxf_page  # noqa: E402
from pidkg.qa import run_qa, write_report  # noqa: E402
from pidkg.store import Graph, write_duckdb  # noqa: E402
from pidkg.summary import write_summary  # noqa: E402

STUDIO_HTML = SCRIPTS_DIR / "studio" / "index.html"
SAMPLE_DXF = REPO_ROOT / "tests" / "fixtures" / "dxf" / "sample_pid.dxf"


def _safe_slug(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-")
    return slug or "plant-project"


def _build_from_dxfs(work_dir: Path, dxf_paths: list[Path], plant_name: str) -> dict[str, Any]:
    extract_dir = work_dir / "extract"
    extract_dir.mkdir(parents=True, exist_ok=True)
    for old in extract_dir.glob("page_*.json"):
        old.unlink()

    pages = []
    pages_meta = []
    for idx, dxf_path in enumerate(dxf_paths, start=1):
        pe = extract_dxf_page(dxf_path, page=idx)
        (extract_dir / f"page_{idx:02d}.json").write_text(
            pe.model_dump_json(indent=2, exclude_none=True), encoding="utf-8"
        )
        pages.append(pe)
        pages_meta.append({"page": idx, "source_dxf": str(dxf_path), "drawing_number": pe.sheet.drawing_number})

    manifest = {
        "plant_name": plant_name,
        "plant_id": _safe_slug(plant_name),
        "source_type": "dxf",
        "vision_tokens": 0,
        "pages": pages_meta,
    }
    (work_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    kg = build_graph(pages, _safe_slug(plant_name), plant_name, ", ".join(p.name for p in dxf_paths))
    kg.issues.extend(run_qa(kg, work_dir))
    sev: dict[str, int] = {}
    for issue in kg.issues:
        sev[issue["severity"]] = sev.get(issue["severity"], 0) + 1
    kg.stats["issues_by_severity"] = sev

    out = work_dir / "kg"
    out.mkdir(parents=True, exist_ok=True)
    (out / "graph.json").write_text(kg.model_dump_json(indent=1, exclude_none=True), encoding="utf-8")
    write_duckdb(kg, out / "graph.duckdb")
    (out / "summary.md").write_text(write_summary(kg), encoding="utf-8")
    write_report(kg, kg.issues, out / "qa_report.md", work_dir)
    return {"project": work_dir.name, "stats": kg.stats}


def _list_projects(work_root: Path) -> list[dict[str, Any]]:
    if not work_root.exists():
        return []
    projects = []
    for d in sorted(work_root.iterdir()):
        gpath = d / "kg" / "graph.json"
        if d.is_dir() and gpath.exists():
            data = json.loads(gpath.read_text(encoding="utf-8"))
            mpath = d / "manifest.json"
            manifest = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
            projects.append(
                {
                    "id": d.name,
                    "name": data.get("plant", {}).get("name", d.name),
                    "stats": data.get("stats", {}),
                    "source_type": manifest.get("source_type", "pdf"),
                    "vision_tokens": manifest.get("vision_tokens"),
                }
            )
    return projects


def _load_project_payload(work_root: Path, name: str) -> dict[str, Any]:
    pdir = work_root / _safe_slug(name)
    kg_dir = pdir / "kg"
    gpath = kg_dir / "graph.json"
    if not gpath.exists():
        raise FileNotFoundError(f"Project '{name}' not found")
    graph = json.loads(gpath.read_text(encoding="utf-8"))
    summary = (kg_dir / "summary.md").read_text(encoding="utf-8") if (kg_dir / "summary.md").exists() else ""
    qa_report = (kg_dir / "qa_report.md").read_text(encoding="utf-8") if (kg_dir / "qa_report.md").exists() else ""
    manifest = json.loads((pdir / "manifest.json").read_text(encoding="utf-8")) if (pdir / "manifest.json").exists() else {}
    vpath = kg_dir / "qa_verified.json"
    qa_verified = json.loads(vpath.read_text(encoding="utf-8")) if vpath.exists() else {}
    return {
        "id": pdir.name,
        "graph": graph,
        "summary": summary,
        "qa_report": qa_report,
        "manifest": manifest,
        "qa_verified": qa_verified,
    }


def _run_query(work_root: Path, body: dict[str, Any]) -> dict[str, Any]:
    name = _safe_slug(str(body.get("project", "")))
    kg_dir = work_root / name / "kg"
    gpath = kg_dir / "graph.json"
    if not gpath.exists():
        raise FileNotFoundError(f"Project '{name}' not found")
    g = Graph.load(gpath)
    action = str(body.get("action", "downstream"))
    target = str(body.get("target", "")).strip()
    eq_only = bool(body.get("equipment_only", False))

    if action in ("upstream", "downstream"):
        nid = g.find(target)
        if not nid:
            raise ValueError(f"Node '{target}' not found")
        edge_types = ("FEEDS",) if eq_only else ("FLOWS_TO",)
        direction = "up" if action == "upstream" else "down"
        rows = []
        for hit_id, hops in g.walk(nid, direction=direction, edge_types=edge_types):
            n = g.nodes[hit_id]
            rows.append({"id": n.id, "label": n.label, "type": n.type, "kind": n.kind, "hops": hops})
        return {"rows": rows}
    if action == "path":
        dst = str(body.get("target2", "")).strip()
        a, b = g.find(target), g.find(dst)
        if not a or not b:
            raise ValueError(f"Node not found: '{target}' or '{dst}'")
        p = g.path(a, b)
        return {"path": p or []}
    if action == "loop":
        nid = g.find(target)
        if not nid:
            raise ValueError(f"Loop or instrument '{target}' not found")
        node = g.nodes[nid]
        members = [
            {"id": e.target, "label": g.nodes[e.target].label, "type": g.nodes[e.target].type}
            for e in g.out.get(nid, [])
            if e.type == "MEMBER_OF" or e.source == nid
        ]
        return {"node": node.model_dump(), "edges": [e.model_dump() for e in g.out.get(nid, []) + g.inn.get(nid, [])], "members": members}
    if action == "sql":
        import duckdb

        con = duckdb.connect(str(kg_dir / "graph.duckdb"), read_only=True)
        try:
            cur = con.execute(target)
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            return {"rows": rows}
        finally:
            con.close()
    raise ValueError(f"Unknown query action: {action}")


_ISOLATION_KINDS = {
    "gate_valve",
    "ball_valve",
    "globe_valve",
    "butterfly_valve",
    "plug_valve",
    "manual_valve",
    "on_off_valve",
    "diaphragm_valve",
    "needle_valve",
}
_SAFETY_KINDS = {"relief_valve", "rupture_disc", "control_valve", "motor_operated_valve", "solenoid_valve"}


def _find_node_in_question(g: Graph, question: str, selected_id: str | None) -> str | None:
    if selected_id and selected_id in g.nodes:
        # Check if user explicitly named a different node in the question
        q_low = question.lower()
        for nid, n in g.nodes.items():
            for cand in (n.tag, n.label, nid):
                if cand and len(cand) >= 3 and cand.lower() in q_low:
                    return nid
        return selected_id
    q_low = question.lower()
    best_id: str | None = None
    best_len = 0
    for nid, n in g.nodes.items():
        for cand in (n.tag, n.label, nid):
            if cand and len(cand) >= 2 and cand.lower() in q_low and len(cand) > best_len:
                best_id = nid
                best_len = len(cand)
    return best_id


def _bbox_center(node: Any) -> tuple[float, float] | None:
    prov = getattr(node, "provenance", None) or []
    if not prov:
        return None
    bbox = getattr(prov[0], "bbox", None)
    if bbox and len(bbox) == 4:
        return ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
    return None


def _nearest_instruments(g: Graph, target_id: str, limit: int = 8) -> list[dict[str, Any]]:
    """Find nearest instruments to target_id by graph distance and spatial CAD distance."""
    import math

    t_node = g.nodes[target_id]
    t_center = _bbox_center(t_node)
    up_map = dict(g.walk(target_id, direction="up", edge_types=("FLOWS_TO",)))
    down_map = dict(g.walk(target_id, direction="down", edge_types=("FLOWS_TO",)))

    direct_meas = {e.source for e in g.inn.get(target_id, []) if e.type == "MEASURES"}
    direct_sig = {
        (e.source if e.target == target_id else e.target)
        for e in g.inn.get(target_id, []) + g.out.get(target_id, [])
        if e.type in ("SIGNAL_TO", "SIGNALS_TO")
    }

    results: list[dict[str, Any]] = []
    for nid, n in g.nodes.items():
        if n.type != "Instrument":
            continue
        graph_hops: int | None = None
        relation = "Spatial proximity"
        if nid in direct_meas:
            graph_hops = 0
            relation = "Direct measurement (MEASURES)"
        elif nid in direct_sig:
            graph_hops = 0
            relation = "Direct signal (SIGNAL_TO)"
        else:
            # Check if instrument measures any node on upstream/downstream flow path
            best_h: int | None = None
            best_dir = ""
            for e in g.out.get(nid, []):
                if e.type == "MEASURES":
                    if e.target in up_map and (best_h is None or up_map[e.target] < best_h):
                        best_h = up_map[e.target]
                        best_dir = "upstream"
                    if e.target in down_map and (best_h is None or down_map[e.target] < best_h):
                        best_h = down_map[e.target]
                        best_dir = "downstream"
            if best_h is not None:
                graph_hops = best_h
                relation = f"{best_dir.title()} flow ({best_h} hop{'s' if best_h != 1 else ''})"

        n_center = _bbox_center(n)
        spatial_d = (
            round(math.hypot(t_center[0] - n_center[0], t_center[1] - n_center[1]), 4)
            if t_center and n_center
            else None
        )
        results.append(
            {
                "id": nid,
                "label": n.label or nid,
                "kind": n.kind or n.type,
                "role": relation if spatial_d is None else f"{relation} · dist {spatial_d:.3f}",
                "hops": graph_hops if graph_hops is not None else 999,
                "spatial_dist": spatial_d if spatial_d is not None else 999.0,
            }
        )

    results.sort(key=lambda x: (x["hops"], x["spatial_dist"], x["label"]))
    return results[:limit]


def _run_assistant(work_root: Path, body: dict[str, Any]) -> dict[str, Any]:
    name = _safe_slug(str(body.get("project", "")))
    gpath = work_root / name / "kg" / "graph.json"
    if not gpath.exists():
        raise FileNotFoundError(f"Project '{name}' not found")
    g = Graph.load(gpath)
    question = str(body.get("question", "")).strip()
    selected_id = str(body.get("selected_id", "")).strip() or None
    q_low = question.lower()

    plant_wide_keywords = ("most critical", "overall", "plant", "all critical", "top critical", "ranking", "summary", "safety devices", "list all", "all instruments", "all equipment")
    force_plant_wide = any(k in q_low for k in plant_wide_keywords) and not any(
        (n.tag or "").lower() in q_low for n in g.nodes.values() if n.tag and len(n.tag) >= 3
    )

    target_id = None if force_plant_wide else _find_node_in_question(g, question, selected_id)

    # Compute plant-wide criticality scores for all Equipment, Component, Instrument nodes
    scored: list[dict[str, Any]] = []
    for nid, n in g.nodes.items():
        if n.type not in ("Equipment", "Component", "Instrument", "OffPageConnector"):
            continue
        up = g.walk(nid, direction="up", edge_types=("FLOWS_TO",))
        down = g.walk(nid, direction="down", edge_types=("FLOWS_TO",))
        meas_in = [e for e in g.inn.get(nid, []) if e.type == "MEASURES"]
        meas_out = [e for e in g.out.get(nid, []) if e.type == "MEASURES"]
        sig_edges = [e for e in g.inn.get(nid, []) + g.out.get(nid, []) if e.type in ("SIGNAL_TO", "SIGNALS_TO")]
        loop_edges = [e for e in g.out.get(nid, []) if e.type == "MEMBER_OF"]

        score = len(up) * 2 + len(down) * 2 + (len(meas_in) + len(meas_out)) * 12 + len(sig_edges) * 10 + len(loop_edges) * 18
        reasons: list[str] = []
        if n.type == "Equipment":
            score += 25
            reasons.append("process equipment")
        if n.kind == "relief_valve":
            score += 45
            reasons.append("overpressure safety relief")
        elif n.kind == "control_valve":
            score += 32
            reasons.append("active flow/pressure control")
        elif n.type == "Instrument":
            score += 15
            if meas_out:
                reasons.append(f"measures {len(meas_out)} asset(s)")
            if sig_edges:
                reasons.append(f"{len(sig_edges)} signal link(s)")
        if loop_edges:
            reasons.append("control loop member")
        if len(up) + len(down) >= 8:
            reasons.append(f"high flow centrality ({len(up)} up / {len(down)} down)")
        if not reasons:
            reasons.append(n.kind or n.type)

        scored.append(
            {
                "id": nid,
                "label": n.label or nid,
                "type": n.type,
                "kind": n.kind or n.type,
                "score": score,
                "reason": ", ".join(reasons),
            }
        )
    scored.sort(key=lambda x: x["score"], reverse=True)

    if not target_id:
        top_eq_comp = [x for x in scored if x["type"] in ("Equipment", "Component", "OffPageConnector")][:8]
        top_inst = [x for x in scored if x["type"] == "Instrument"][:8]
        loops = [
            {"id": nid, "label": n.label or nid, "kind": n.kind or "loop"}
            for nid, n in g.nodes.items()
            if n.type in ("ControlLoop", "Loop")
        ]
        plant_label = next((n.label for n in g.nodes.values() if n.type == "Plant" and n.label), name)
        lines_md = [
            f"### Plant-Wide Criticality Assessment ({plant_label})",
            "Ranked by **flow reachability**, **safety/control role** (relief & control valves), and **instrumentation coupling**:",
            "",
            "**Top Critical Equipment & Valves:**",
        ]
        for item in top_eq_comp[:5]:
            lines_md.append(f"- `{item['label']}` ({item['kind']}) — score {item['score']} ({item['reason']})")
        lines_md.append("")
        lines_md.append("**Top Critical Measuring Devices (Instruments):**")
        for item in top_inst[:5]:
            lines_md.append(f"- `{item['label']}` ({item['kind']}) — score {item['score']} ({item['reason']})")
        if loops:
            lines_md.append("")
            lines_md.append(f"**Control Loops ({len(loops)}):** " + ", ".join(f"`{l['label']}`" for l in loops[:8]))
        return {
            "mode": "plant_wide",
            "target": None,
            "answer": "\n".join(lines_md),
            "critical_equipment": top_eq_comp,
            "critical_instruments": top_inst,
            "isolation_valves": [],
            "loops": loops,
        }

    # Component-specific criticality analysis
    t_node = g.nodes[target_id]
    up_walk = g.walk(target_id, direction="up", edge_types=("FLOWS_TO",))
    down_walk = g.walk(target_id, direction="down", edge_types=("FLOWS_TO",))
    up_map = {nid: hops for nid, hops in up_walk}
    down_map = {nid: hops for nid, hops in down_walk}

    # 1. Critical & nearest measuring devices (Instruments)
    nearest_inst = _nearest_instruments(g, target_id, limit=8)
    crit_inst: dict[str, dict[str, Any]] = {}
    for e in g.inn.get(target_id, []):
        if e.type == "MEASURES" and e.source in g.nodes:
            src = g.nodes[e.source]
            crit_inst[src.id] = {"id": src.id, "label": src.label or src.id, "kind": src.kind or src.type, "role": "Direct measurement (MEASURES)", "hops": 0}
    for e in g.inn.get(target_id, []) + g.out.get(target_id, []):
        other_id = e.source if e.target == target_id else e.target
        other = g.nodes.get(other_id)
        if other and other.type == "Instrument" and other.id not in crit_inst:
            crit_inst[other.id] = {"id": other.id, "label": other.label or other.id, "kind": other.kind or other.type, "role": f"Signal/Loop ({e.type})", "hops": 0}
        if other and other.type in ("ControlLoop", "Loop"):
            for le in g.inn.get(other.id, []):
                m = g.nodes.get(le.source)
                if m and m.type == "Instrument" and m.id not in crit_inst:
                    crit_inst[m.id] = {"id": m.id, "label": m.label or m.id, "kind": m.kind or m.type, "role": f"Same control loop ({other.label or other.id})", "hops": 1}

    # Merge nearest instruments (including spatial proximity fallback when no flow link exists)
    for ni in nearest_inst:
        if ni["id"] not in crit_inst:
            crit_inst[ni["id"]] = ni

    # 2. Critical Equipment & Safety Devices upstream/downstream
    crit_eq: list[dict[str, Any]] = []
    for fnid, hops, direction in [(nid, h, "upstream") for nid, h in up_walk] + [(nid, h, "downstream") for nid, h in down_walk]:
        fn = g.nodes[fnid]
        if fn.type in ("Equipment", "OffPageConnector") or fn.kind in _SAFETY_KINDS:
            role = f"{direction.title()} {fn.kind or fn.type}"
            if fn.kind == "relief_valve":
                role = f"{direction.title()} overpressure protection (relief)"
            elif fn.kind == "control_valve":
                role = f"{direction.title()} flow/pressure control valve"
            crit_eq.append({"id": fn.id, "label": fn.label or fn.id, "type": fn.type, "kind": fn.kind or fn.type, "role": role, "hops": hops})
    crit_eq.sort(key=lambda x: (x["hops"], x["label"]))

    # 3. Nearest LOTO Isolation Valves (upstream & downstream)
    iso_valves: list[dict[str, Any]] = []
    for direction, walk_list in (("upstream", up_walk), ("downstream", down_walk)):
        found = [
            {"id": fnid, "label": g.nodes[fnid].label or fnid, "kind": g.nodes[fnid].kind or "valve", "direction": direction, "hops": hops}
            for fnid, hops in sorted(walk_list, key=lambda x: x[1])
            if g.nodes[fnid].kind in _ISOLATION_KINDS
        ]
        iso_valves.extend(found[:3])

    inst_list = sorted(crit_inst.values(), key=lambda x: (x["hops"], x["label"]))[:10]
    eq_list = crit_eq[:10]

    t_label = t_node.label or t_node.id
    lines_md = [
        f"### Criticality & HAZOP Brief for `{t_label}` ({t_node.kind or t_node.type})",
        f"- **Flow Reachability:** {len(up_map)} upstream nodes, {len(down_map)} downstream nodes",
        f"- **Critical Measuring Devices:** {len(inst_list)} identified",
        f"- **Critical Equipment / Safety Valves:** {len(eq_list)} identified",
        f"- **LOTO Isolation Points:** {len(iso_valves)} nearest block/isolation valves",
    ]
    if not inst_list:
        lines_md.append("- *Note:* No direct `MEASURES` or nearby flow instruments are linked within 4 hops—check for unmonitored blind spots during HAZOP.")
    if not any(x["kind"] == "relief_valve" for x in eq_list):
        lines_md.append("- *HAZOP Tip:* Verify overpressure protection (`relief_valve` / PSV) if this component can block or dead-head flow.")

    return {
        "mode": "target",
        "target": {"id": t_node.id, "label": t_label, "type": t_node.type, "kind": t_node.kind or t_node.type},
        "answer": "\n".join(lines_md),
        "critical_instruments": inst_list,
        "critical_equipment": eq_list,
        "isolation_valves": iso_valves,
        "upstream_count": len(up_map),
        "downstream_count": len(down_map),
    }


def make_handler(work_root: Path):
    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path == "/":
                    html = STUDIO_HTML.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                elif parsed.path == "/api/projects":
                    self._send_json({"projects": _list_projects(work_root)})
                elif parsed.path == "/api/project":
                    name = qs.get("name", [""])[0]
                    self._send_json(_load_project_payload(work_root, name))
                elif parsed.path == "/api/export":
                    name = _safe_slug(qs.get("name", [""])[0])
                    fmt = qs.get("format", ["json"])[0]
                    gpath = work_root / name / "kg" / "graph.json"
                    if not gpath.exists():
                        self._send_json({"error": "Project not found"}, 404)
                        return
                    if fmt == "graphml":
                        from export import export_graphml

                        target = gpath.with_name("graph.graphml")
                        export_graphml(Graph.load(gpath), target)
                        data = target.read_bytes()
                        fname = f"{name}.graphml"
                        ctype = "application/xml; charset=utf-8"
                    else:
                        data = gpath.read_bytes()
                        fname = f"{name}.graph.json"
                        ctype = "application/json; charset=utf-8"
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self._send_json({"error": "Not found"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            try:
                body = self._read_json()
                if parsed.path == "/api/load-sample":
                    if not SAMPLE_DXF.exists():
                        self._send_json({"error": "Sample DXF fixture not found"}, 404)
                        return
                    res = _build_from_dxfs(work_root / "sample-plant", [SAMPLE_DXF], "Sample Plant (DXF)")
                    self._send_json(res)
                elif parsed.path == "/api/upload-dxf":
                    plant_name = str(body.get("plant_name") or "DXF Plant").strip()
                    files = body.get("files", [])
                    if not files:
                        self._send_json({"error": "No .dxf files provided"}, 400)
                        return
                    work_dir = work_root / _safe_slug(plant_name)
                    input_dir = work_dir / "input"
                    input_dir.mkdir(parents=True, exist_ok=True)
                    dxf_paths: list[Path] = []
                    for item in files:
                        fname = Path(str(item["name"])).name
                        if not fname.lower().endswith(".dxf"):
                            raise ValueError(f"Unsupported file '{fname}': only .dxf is supported in Studio")
                        raw = base64.b64decode(item["content_base64"])
                        dest = input_dir / fname
                        dest.write_bytes(raw)
                        dxf_paths.append(dest)
                    res = _build_from_dxfs(work_dir, dxf_paths, plant_name)
                    self._send_json(res)
                elif parsed.path == "/api/query":
                    self._send_json(_run_query(work_root, body))
                elif parsed.path == "/api/assistant":
                    self._send_json(_run_assistant(work_root, body))
                elif parsed.path == "/api/qa-verify":
                    name = _safe_slug(str(body.get("project", "")))
                    key = str(body.get("key", "")).strip()
                    verified = bool(body.get("verified", True))
                    if not key:
                        raise ValueError("Missing QA issue key")
                    vpath = work_root / name / "kg" / "qa_verified.json"
                    data = json.loads(vpath.read_text(encoding="utf-8")) if vpath.exists() else {}
                    if verified:
                        from datetime import datetime, timezone

                        data[key] = {"verified": True, "verified_at": datetime.now(timezone.utc).isoformat()}
                    else:
                        data.pop(key, None)
                    vpath.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    self._send_json({"qa_verified": data})
                else:
                    self._send_json({"error": "Not found"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)

    return StudioHandler


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work-root", type=Path, default=REPO_ROOT / "work", help="directory storing plant projects")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    args.work_root.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.work_root))
    url = f"http://{args.host}:{args.port}"
    print(f"P&ID Knowledge Studio running at {url} (work root: {args.work_root})")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Studio server.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
