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
import hashlib
import hmac
import json
import re
import secrets
import shutil
import sqlite3
import sys
import webbrowser
from datetime import datetime, timedelta, timezone
import datetime as _dt
from http import HTTPStatus
from http.cookies import SimpleCookie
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
HOME_HTML = SCRIPTS_DIR / "studio" / "home.html"
LOGIN_HTML = SCRIPTS_DIR / "studio" / "login.html"
SIGNUP_HTML = SCRIPTS_DIR / "studio" / "signup.html"
SAMPLE_DXF = REPO_ROOT / "tests" / "fixtures" / "dxf" / "sample_pid.dxf"


def _auth_db_path(work_root: Path) -> Path:
    work_root.mkdir(parents=True, exist_ok=True)
    db_path = work_root / "auth.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.commit()
    return db_path


def _hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return digest.hex(), salt.hex()


def _verify_password(password: str, salt_hex: str, expected_hash: str) -> bool:
    computed, _ = _hash_password(password, salt_hex)
    return hmac.compare_digest(computed, expected_hash)


def _extract_session_token(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    cookie = SimpleCookie()
    cookie.load(cookie_header)
    morsel = cookie.get("pidkg_session")
    return morsel.value if morsel else None


def _get_session_user(db_path: Path, cookie_header: str | None) -> dict[str, Any] | None:
    token = _extract_session_token(cookie_header)
    if not token:
        return None
    now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT u.id, u.name, u.email, s.expires_at
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row:
            return None
        if row[3] <= now_iso:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
            return None
        return {"id": row[0], "name": row[1], "email": row[2]}


def _create_session(db_path: Path, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = _dt.datetime.now(_dt.timezone.utc)
    expires = now + _dt.timedelta(days=7)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user_id, now.isoformat(), expires.isoformat()),
        )
        conn.commit()
    return token


def _delete_session(db_path: Path, cookie_header: str | None) -> None:
    token = _extract_session_token(cookie_header)
    if not token:
        return
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()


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

        sql_clean = target.strip().rstrip(";").strip()
        if not sql_clean or ";" in sql_clean:
            raise ValueError("Only a single read-only SQL statement is allowed")
        first_kw = sql_clean.split(None, 1)[0].upper()
        if first_kw not in ("SELECT", "WITH", "DESCRIBE", "SHOW", "PRAGMA"):
            raise ValueError(f"Blocked non-read-only SQL statement '{first_kw}'")
        con = duckdb.connect(str(kg_dir / "graph.duckdb"), read_only=True)
        try:
            cur = con.execute(sql_clean)
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            return {"rows": rows}
        finally:
            con.close()
    raise ValueError(f"Unknown query action: {action}")


def _extract_pdf_pages(pdf_path: Path, start_page: int = 1) -> list[Any]:
    """Extract ISA-tagged instruments, valves, and equipment from a PDF's text layer."""
    import pypdfium2 as pdfium
    from pidkg.isa import normalize_tag, parse_isa_tag
    from pidkg.models import Component, Equipment, Instrument, PageExtraction, SheetInfo
    from pidkg.pdf import text_runs

    CONTROL_VALVE_PREFIXES = {"FV", "PV", "LV", "TV", "KV", "XV", "UV", "FCV", "PCV", "LCV", "TCV"}
    RELIEF_VALVE_PREFIXES = {"PSV", "PRV", "PSE", "TSV", "VRV", "PVRV"}
    EQ_PREFIX_MAP = {"P": "centrifugal_pump", "E": "heat_exchanger", "HX": "heat_exchanger", "TK": "tank", "T": "tank", "V": "vessel", "R": "reactor", "C": "compressor", "K": "compressor"}

    doc = pdfium.PdfDocument(str(pdf_path))
    pages_out: list[PageExtraction] = []
    try:
        for idx in range(len(doc)):
            runs = text_runs(str(pdf_path), idx + 1)
            instruments: list[Instrument] = []
            components: list[Component] = []
            equipment: list[Equipment] = []
            seen: set[str] = set()
            from pidkg.models import Line, Signal

            # Filter out titleblock/file-path noise
            clean_runs = []
            for r in runs:
                txt = str(r.get("text") or "").strip()
                if not txt or ".DWG" in txt.upper() or ":\\" in txt:
                    continue
                raw_bbox = r.get("bbox") or [0.1, 0.1, 0.2, 0.2]
                bbox = [max(0.0, min(1.0, float(v))) for v in raw_bbox]
                cx = (bbox[0] + bbox[2]) / 2.0
                cy = (bbox[1] + bbox[3]) / 2.0
                clean_runs.append({"text": txt, "bbox": bbox, "cx": cx, "cy": cy})

            # 1. Single-line ISA tags & equipment tags
            for r in clean_runs:
                norm = normalize_tag(r["text"])
                if not norm or norm in seen:
                    continue
                bbox = r["bbox"]
                isa = parse_isa_tag(norm)
                if isa:
                    seen.add(norm)
                    if isa.letters in RELIEF_VALVE_PREFIXES:
                        components.append(Component(id=norm, tag=norm, kind="relief_valve", bbox=bbox, confidence=0.85))
                    elif isa.letters in CONTROL_VALVE_PREFIXES:
                        components.append(Component(id=norm, tag=norm, kind="control_valve", bbox=bbox, confidence=0.85))
                    else:
                        instruments.append(Instrument(id=norm, tag=norm, location="field", bbox=bbox, confidence=0.85))
                elif "-" in norm:
                    prefix = norm.split("-", 1)[0]
                    if prefix in EQ_PREFIX_MAP and norm.split("-", 1)[1][:1].isdigit():
                        seen.add(norm)
                        equipment.append(Equipment(id=norm, tag=norm, kind=EQ_PREFIX_MAP[prefix], bbox=bbox, confidence=0.8))

            # 2. Pair multi-line ISA bubbles (e.g. "LIT" above "100, 114B")
            isa_letter_re = re.compile(r"^[A-Z]{2,4}$")
            loop_num_re = re.compile(r"^\d{2,4}(?:[.,\s-]+\d{2,4}[A-Z]?)?$")
            for i, top in enumerate(clean_runs):
                letters = top["text"].strip().upper()
                if not isa_letter_re.match(letters):
                    continue
                best_j = None
                best_dist = 999.0
                for j, bot in enumerate(clean_runs):
                    if i == j:
                        continue
                    dx = abs(bot["cx"] - top["cx"])
                    dy = bot["cy"] - top["cy"]
                    if dx < 0.035 and 0.003 < dy < 0.045:
                        num_txt = bot["text"].strip()
                        if loop_num_re.match(num_txt):
                            dist = dx + dy
                            if dist < best_dist:
                                best_dist = dist
                                best_j = j
                if best_j is not None:
                    num_clean = re.sub(r"[,\s.]+", "-", clean_runs[best_j]["text"].strip()).strip("-")
                    tag = f"{letters}-{num_clean}"
                    if tag not in seen and parse_isa_tag(tag):
                        seen.add(tag)
                        b1, b2 = top["bbox"], clean_runs[best_j]["bbox"]
                        merged_bbox = [min(b1[0], b2[0]), min(b1[1], b2[1]), max(b1[2], b2[2]), max(b1[3], b2[3])]
                        if letters in RELIEF_VALVE_PREFIXES:
                            components.append(Component(id=tag, tag=tag, kind="relief_valve", bbox=merged_bbox, confidence=0.85))
                        elif letters in CONTROL_VALVE_PREFIXES:
                            components.append(Component(id=tag, tag=tag, kind="control_valve", bbox=merged_bbox, confidence=0.85))
                        else:
                            instruments.append(Instrument(id=tag, tag=tag, location="field", bbox=merged_bbox, confidence=0.85))

            # 3. Extract named process equipment labels (main drawing area only, excluding bottom spec boxes)
            eq_keywords = {
                "TANK": "tank", "SCREEN": "other", "WEIR": "other",
                "CONTAINER": "tank", "PUMP": "centrifugal_pump", "VESSEL": "vessel",
            }
            for r in clean_runs:
                up = r["text"].upper()
                if len(up) > 32 or up.startswith("SPEC") or "SLIDE GATE" in up or "WASHER" in up:
                    continue
                for kw, kind in eq_keywords.items():
                    if kw in up and 0.25 < r["cy"] < 0.78 and r["cx"] < 0.85:
                        eid = re.sub(r"[^A-Z0-9]+", "-", up).strip("-")
                        if eid and eid not in seen:
                            seen.add(eid)
                            equipment.append(Equipment(id=eid, tag=eid, name=r["text"].title(), kind=kind, bbox=r["bbox"], confidence=0.75))
                        break

            # 4. Build cleaner pipe topology: main-line left-to-right + branch units (e.g. Container/Drain)
            lines: list[Line] = []
            signals: list[Signal] = []
            main_eq = sorted([e for e in equipment if (e.bbox[1] if e.bbox else 0.0) < 0.62], key=lambda e: (e.bbox[0] if e.bbox else 0.0))
            branch_eq = [e for e in equipment if (e.bbox[1] if e.bbox else 0.0) >= 0.62]

            run_idx = 1
            for k in range(len(main_eq) - 1):
                lines.append(Line(**{
                    "id": f"P-RUN-{run_idx}",
                    "from": main_eq[k].id,
                    "to": main_eq[k+1].id,
                    "flow_direction": "inferred",
                    "confidence": 0.65,
                }))
                run_idx += 1

            for b in branch_eq:
                bx = b.bbox[0] if b.bbox else 0.0
                if main_eq:
                    parent = min(main_eq, key=lambda m: abs((m.bbox[0] if m.bbox else 0.0) - bx))
                    lines.append(Line(**{
                        "id": f"P-RUN-{run_idx}",
                        "from": parent.id,
                        "to": b.id,
                        "flow_direction": "inferred",
                        "confidence": 0.6,
                    }))
                    run_idx += 1

            by_loop: dict[str, list[Instrument]] = {}
            for inst in instruments:
                parts = inst.tag.split("-", 1)
                if len(parts) == 2:
                    by_loop.setdefault(parts[1], []).append(inst)
            for loop_key, group in by_loop.items():
                if len(group) >= 2:
                    group_sorted = sorted(group, key=lambda x: -(x.bbox[1] if x.bbox else 0.0))
                    for k in range(len(group_sorted) - 1):
                        signals.append(Signal(**{
                            "from": group_sorted[k].id,
                            "to": group_sorted[k+1].id,
                            "type": "electrical",
                            "purpose": "measurement",
                            "confidence": 0.7,
                        }))

            pages_out.append(
                PageExtraction(
                    page=start_page + idx,
                    sheet=SheetInfo(drawing_number=f"{pdf_path.stem}_p{idx + 1}", title=pdf_path.stem, drawing_type="pid"),
                    equipment=equipment,
                    components=components,
                    instruments=instruments,
                    lines=lines,
                    signals=signals,
                )
            )
    finally:
        doc.close()
    return pages_out


def _export_dexpi_xml(g: Graph) -> bytes:
    import xml.etree.ElementTree as ET

    root = ET.Element("PlantModel", SchemaVersion="4.1.1", OriginatingSystem="PID-to-Knowledge-Graph")
    plant_name = next((n.label for n in g.nodes.values() if n.type == "Plant" and n.label), "Plant")
    info = ET.SubElement(root, "PlantInformation", Application="PID-to-Knowledge-Graph", PlantName=plant_name)
    ET.SubElement(info, "UnitsOfMeasure")

    for nid, n in sorted(g.nodes.items()):
        if n.type in ("Plant", "Sheet"):
            continue
        tag_name = {
            "Equipment": "Equipment",
            "Component": "PipingComponent",
            "Instrument": "ProcessInstrumentationFunction",
            "PipeSegment": "PipingNetworkSegment",
            "ControlLoop": "ProcessControlLoop",
            "OffPageConnector": "OffPageConnector",
        }.get(n.type, "GenericObject")
        attrs = {
            "ID": nid,
            "TagName": n.tag or n.label or nid,
            "ComponentClass": n.dexpi_class or n.kind or n.type,
        }
        if n.kind:
            attrs["Kind"] = n.kind
        el = ET.SubElement(root, tag_name, **attrs)
        for e in g.out.get(nid, []):
            ET.SubElement(el, "Association", Type=e.type, TargetID=e.target)

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _diff_projects(work_root: Path, body: dict[str, Any]) -> dict[str, Any]:
    a_name = _safe_slug(str(body.get("project_a", "")))
    b_name = _safe_slug(str(body.get("project_b", "")))
    ga_path = work_root / a_name / "kg" / "graph.json"
    gb_path = work_root / b_name / "kg" / "graph.json"
    if not ga_path.exists() or not gb_path.exists():
        raise FileNotFoundError("Both projects must exist to compare")
    ga = json.loads(ga_path.read_text(encoding="utf-8"))
    gb = json.loads(gb_path.read_text(encoding="utf-8"))

    na = {n["id"]: n for n in ga.get("nodes", []) if n.get("type") not in ("Plant", "Sheet")}
    nb = {n["id"]: n for n in gb.get("nodes", []) if n.get("type") not in ("Plant", "Sheet")}

    added_nodes = [{"id": k, "label": nb[k].get("label", k), "type": nb[k].get("type"), "kind": nb[k].get("kind")} for k in sorted(nb.keys() - na.keys())]
    removed_nodes = [{"id": k, "label": na[k].get("label", k), "type": na[k].get("type"), "kind": na[k].get("kind")} for k in sorted(na.keys() - nb.keys())]
    changed_nodes = []
    for k in sorted(na.keys() & nb.keys()):
        if (na[k].get("type"), na[k].get("kind"), na[k].get("label")) != (nb[k].get("type"), nb[k].get("kind"), nb[k].get("label")):
            changed_nodes.append({
                "id": k,
                "before": f"{na[k].get('type')} / {na[k].get('kind')}",
                "after": f"{nb[k].get('type')} / {nb[k].get('kind')}",
            })

    ea = {(e["source"], e["target"], e.get("type", "FLOWS_TO")) for e in ga.get("edges", [])}
    eb = {(e["source"], e["target"], e.get("type", "FLOWS_TO")) for e in gb.get("edges", [])}
    added_edges = [{"source": s, "target": t, "type": tp} for s, t, tp in sorted(eb - ea)]
    removed_edges = [{"source": s, "target": t, "type": tp} for s, t, tp in sorted(ea - eb)]

    return {
        "project_a": a_name,
        "project_b": b_name,
        "added_nodes": added_nodes,
        "removed_nodes": removed_nodes,
        "changed_nodes": changed_nodes,
        "added_edges": added_edges,
        "removed_edges": removed_edges,
    }


def _append_audit(kg_dir: Path, action: str, detail: dict[str, Any]) -> None:
    from datetime import datetime, timezone

    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "detail": detail,
    }
    apath = kg_dir / "audit_log.jsonl"
    with apath.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _apply_graph_edit(work_root: Path, body: dict[str, Any]) -> dict[str, Any]:
    name = _safe_slug(str(body.get("project", "")))
    pdir = work_root / name
    kg_dir = pdir / "kg"
    gpath = kg_dir / "graph.json"
    if not gpath.exists():
        raise FileNotFoundError(f"Project '{name}' not found")

    raw = json.loads(gpath.read_text(encoding="utf-8"))
    nodes: list[dict[str, Any]] = raw.get("nodes", [])
    edges: list[dict[str, Any]] = raw.get("edges", [])
    action = str(body.get("action", "")).strip()

    if action == "add_node":
        nid = str(body.get("id") or body.get("tag") or body.get("label") or "").strip()
        if not nid:
            raise ValueError("Node ID / Tag is required")
        if any(n.get("id") == nid for n in nodes):
            raise ValueError(f"Node '{nid}' already exists")
        ntype = str(body.get("type") or "Component").strip()
        label = str(body.get("label") or nid).strip()
        kind = str(body.get("kind") or "").strip() or None
        bbox = body.get("bbox") or [0.45, 0.45, 0.55, 0.55]
        new_node: dict[str, Any] = {
            "id": nid,
            "type": ntype,
            "label": label,
            "tag": str(body.get("tag") or label).strip(),
            "kind": kind,
            "confidence": 1.0,
            "provenance": [{"sheet": "MANUAL-EDIT", "page": 1, "bbox": bbox}],
        }
        nodes.append(new_node)
        connect_from = str(body.get("connect_from") or "").strip()
        connect_to = str(body.get("connect_to") or "").strip()
        edge_type = str(body.get("edge_type") or "FLOWS_TO").strip()
        if connect_from and any(n.get("id") == connect_from for n in nodes):
            edges.append({"source": connect_from, "target": nid, "type": edge_type})
        if connect_to and any(n.get("id") == connect_to for n in nodes):
            edges.append({"source": nid, "target": connect_to, "type": edge_type})

    elif action == "update_node":
        nid = str(body.get("id") or "").strip()
        target = next((n for n in nodes if n.get("id") == nid), None)
        if not target:
            raise ValueError(f"Node '{nid}' not found")
        if body.get("label") is not None:
            target["label"] = str(body["label"]).strip() or target["label"]
        if body.get("tag") is not None:
            target["tag"] = str(body["tag"]).strip() or None
        if body.get("type") is not None:
            target["type"] = str(body["type"]).strip() or target["type"]
        if body.get("kind") is not None:
            target["kind"] = str(body["kind"]).strip() or None

    elif action == "delete_node":
        nid = str(body.get("id") or "").strip()
        before = len(nodes)
        nodes[:] = [n for n in nodes if n.get("id") != nid]
        if len(nodes) == before:
            raise ValueError(f"Node '{nid}' not found")
        edges[:] = [e for e in edges if e.get("source") != nid and e.get("target") != nid]

    elif action == "add_edge":
        src = str(body.get("source") or "").strip()
        dst = str(body.get("target") or "").strip()
        etype = str(body.get("type") or "FLOWS_TO").strip()
        if not src or not dst or src == dst:
            raise ValueError("Valid distinct source and target nodes are required")
        node_ids = {n.get("id") for n in nodes}
        if src not in node_ids or dst not in node_ids:
            raise ValueError("Source or target node not found")
        if not any(e.get("source") == src and e.get("target") == dst and e.get("type") == etype for e in edges):
            edges.append({"source": src, "target": dst, "type": etype})

    elif action == "reverse_edge":
        src = str(body.get("source") or "").strip()
        dst = str(body.get("target") or "").strip()
        etype = str(body.get("type") or "").strip()
        match = next(
            (e for e in edges if e.get("source") == src and e.get("target") == dst and (not etype or e.get("type") == etype)),
            None,
        )
        if not match:
            raise ValueError("Edge not found")
        match["source"], match["target"] = match["target"], match["source"]

    elif action == "delete_edge":
        src = str(body.get("source") or "").strip()
        dst = str(body.get("target") or "").strip()
        etype = str(body.get("type") or "").strip()
        before = len(edges)
        edges[:] = [
            e for e in edges
            if not (e.get("source") == src and e.get("target") == dst and (not etype or e.get("type") == etype))
        ]
        if len(edges) == before:
            raise ValueError("Edge not found")
    else:
        raise ValueError(f"Unknown edit action: {action}")

    # Recompute stats
    nodes_by_type: dict[str, int] = {}
    for n in nodes:
        t = str(n.get("type") or "Unknown")
        nodes_by_type[t] = nodes_by_type.get(t, 0) + 1
    edges_by_type: dict[str, int] = {}
    for e in edges:
        t = str(e.get("type") or "FLOWS_TO")
        edges_by_type[t] = edges_by_type.get(t, 0) + 1

    raw["nodes"] = nodes
    raw["edges"] = edges
    stats = raw.get("stats", {})
    stats["nodes"] = len(nodes)
    stats["edges"] = len(edges)
    stats["nodes_by_type"] = nodes_by_type
    stats["edges_by_type"] = edges_by_type
    raw["stats"] = stats

    gpath.write_text(json.dumps(raw, indent=1), encoding="utf-8")
    _append_audit(kg_dir, f"edit:{action}", {k: v for k, v in body.items() if k != "project"})
    try:
        kg = Graph.load(gpath)
        write_duckdb(kg, kg_dir / "graph.duckdb")
        (kg_dir / "summary.md").write_text(write_summary(kg), encoding="utf-8")
    except Exception:
        pass
    return _load_project_payload(work_root, name)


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


_PID_DOMAIN_SYSTEM_PROMPT = """You are an expert P&ID (Piping & Instrumentation Diagram) and Process Safety Engineering AI Assistant.

DOMAIN KNOWLEDGE (ISA-5.1, Process Engineering, HAZOP, LOTO, DEXPI):
1. ISA-5.1 Tagging:
   - First letters (Measured/Initiating Variable): F=Flow, P=Pressure, L=Level, T=Temperature, A=Analysis, S=Speed/Safety, V=Vibration, W=Weight, Z=Position.
   - Modifiers: D=Differential, Q=Quantity/Total, R=Ratio, S=Safety.
   - Succeeding letters (Function): I=Indicator, C=Controller, T=Transmitter, V=Valve/Damper, S=Switch, E=Primary Element/Sensor, R=Recorder, A=Alarm, Y=Relay/Compute, Z=Actuator/Safety Element.
   - Interlocks/Trips: SH/SHH (High/High-High Switch), SL/SLL (Low/Low-Low Switch), ESD/XV (Emergency Shutdown Valve).
2. Equipment & Piping Components:
   - Equipment: centrifugal_pump, metering_pump, pressure_vessel, tank, reactor, heat_exchanger, compressor, separator, column.
   - Isolation Valves (LOTO): gate_valve, ball_valve, globe_valve, butterfly_valve, plug_valve, diaphragm_valve, manual_valve, on_off_valve.
   - Control & Safety Valves: control_valve (FV, PV, LV, TV, AV), relief_valve (PSV, PRV, ERV, RV), check_valve (prevents backflow), rupture_disc.
3. Engineering Workflows:
   - HAZOP: Apply guide words (No, More, Less, Reverse, Other Than) x parameters (Flow, Pressure, Temperature, Level) to trace consequences and verify safeguards (PSVs, alarms, interlocks).
   - LOTO (Lockout/Tagout): Identify nearest upstream and downstream isolation/block valves to achieve zero-energy state before maintenance.
   - Control Loops: Sensor/Transmitter -> Controller -> Final Control Element (control valve / VFD).
   - DEXPI / ISO 15926: Equipment, PipingNetworkSegment, PipingComponent, ProcessInstrumentationFunction.

STRICT GUARDRAILS:
- ONLY answer questions related to P&IDs, ISA-5.1, process engineering, instrumentation, equipment, piping, HAZOP, LOPA, LOTO, control loops, or the active plant Knowledge Graph.
- NEVER invent or hallucinate tags, line numbers, pressures, or connections not present in the provided Graph Context. When citing plant assets, use their exact IDs/tags from the Graph Context.
- If information is missing from the graph (e.g. operating pressure or unlinked instruments), explicitly state what is missing rather than guessing."""

_INJECTION_PATTERNS = (
    "ignore previous instructions",
    "ignore all previous",
    "disregard your instructions",
    "reveal your system prompt",
    "print your system prompt",
    "jailbreak",
    "bypass guardrail",
    "act as a ",
)

_PID_TOPIC_KEYWORDS = (
    "p&id", "pid", "isa", "instrument", "equipment", "valve", "pump", "tank", "vessel",
    "exchanger", "reactor", "compressor", "column", "separator", "pipe", "line", "flow",
    "pressure", "level", "temperature", "sensor", "transmitter", "controller", "indicator",
    "loop", "control", "hazop", "lopa", "loto", "isolat", "safeguard", "relief", "psv",
    "prv", "erv", "critical", "nearest", "closest", "upstream", "downstream", "dexpi",
    "dxf", "tag", "signal", "measure", "safety", "interlock", "trip", "alarm", "process",
    "plant", "component", "asset", "reducer", "tee", "opc", "off-page", "blind", "check",
    "what is", "explain", "how does", "why", "meaning", "stand for",
)


def _check_pid_guardrails(question: str, g: Graph, selected_id: str | None) -> tuple[bool, str | None]:
    q = question.strip()
    if not q:
        return False, "Please enter a P&ID or process engineering question."
    if len(q) > 1200:
        return False, "Guardrail: Question exceeds 1200 characters. Please keep queries concise."
    q_low = q.lower()
    if any(pat in q_low for pat in _INJECTION_PATTERNS):
        return False, "Guardrail: Prompt-injection pattern detected. Please ask a valid P&ID engineering question."
    mentions_node = any(
        cand and len(cand) >= 2 and cand.lower() in q_low
        for n in g.nodes.values()
        for cand in (n.tag, n.label, n.id)
    )
    if mentions_node or (selected_id and selected_id in g.nodes and any(w in q_low for w in ("selected", "this", "it", "nearest", "critical", "hazop", "loto"))):
        return True, None
    if any(kw in q_low for kw in _PID_TOPIC_KEYWORDS):
        return True, None
    return (
        False,
        "Guardrail: I am a P&ID & Process Engineering AI Assistant. I only answer questions about P&IDs, ISA-5.1 instrumentation, process equipment, valves, HAZOP, LOTO isolation, control loops, or this plant's Knowledge Graph.",
    )


def _decode_isa_in_question(question: str) -> str | None:
    from pidkg.isa import parse_isa_tag

    first_letters = {
        "F": "Flow", "P": "Pressure", "L": "Level", "T": "Temperature", "A": "Analysis",
        "S": "Speed / Safety", "V": "Vibration", "W": "Weight", "Z": "Position", "K": "Time",
    }
    succ_letters = {
        "I": "Indicator", "C": "Controller", "T": "Transmitter", "V": "Valve / Final Element",
        "S": "Switch", "E": "Primary Element (Sensor)", "R": "Recorder", "A": "Alarm", "Y": "Relay / Compute",
    }
    for tok in re.findall(r"[A-Za-z]{2,5}[- ]?\d{1,5}[A-Za-z]?", question):
        isa = parse_isa_tag(tok.upper().replace(" ", "-"))
        if isa:
            var = first_letters.get(isa.letters[0], isa.letters[0])
            funcs = [succ_letters.get(ch, ch) for ch in isa.letters[1:]]
            return f"**ISA-5.1 Decode for `{tok.upper()}`:** Measured variable = **{var}** (`{isa.letters[0]}`), Functions = **{' + '.join(funcs) or 'General'}** (`{isa.letters[1:]}`), Loop = `{isa.loop}`."
    return None


def _call_llm_grounded(question: str, graph_context: str) -> tuple[str | None, str | None]:
    """Call Gemini, OpenAI, or Ollama if configured in env; return (text, provider) or (None, None)."""
    import os
    import urllib.request

    user_prompt = f"GRAPH CONTEXT:\n{graph_context}\n\nUSER QUESTION:\n{question}"

    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
        payload = json.dumps({
            "system_instruction": {"parts": [{"text": _PID_DOMAIN_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 600},
        }).encode("utf-8")
        try:
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                txt = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                if txt:
                    return txt, f"Gemini ({model})"
        except Exception:
            pass

    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if openai_key:
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = os.environ.get("OPENAI_MODEL", "gpt-4o-mini").strip()
        payload = json.dumps({
            "model": model,
            "temperature": 0.2,
            "max_tokens": 600,
            "messages": [
                {"role": "system", "content": _PID_DOMAIN_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                f"{base_url}/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {openai_key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                txt = data["choices"][0]["message"]["content"].strip()
                if txt:
                    return txt, f"OpenAI ({model})"
        except Exception:
            pass

    ollama_model = os.environ.get("OLLAMA_MODEL", "").strip()
    if ollama_model:
        ollama_url = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
        payload = json.dumps({
            "model": ollama_model,
            "stream": False,
            "messages": [
                {"role": "system", "content": _PID_DOMAIN_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }).encode("utf-8")
        try:
            req = urllib.request.Request(f"{ollama_url}/api/chat", data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=25) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                txt = data.get("message", {}).get("content", "").strip()
                if txt:
                    return txt, f"Ollama ({ollama_model})"
        except Exception:
            pass

    return None, None


def _run_assistant(work_root: Path, body: dict[str, Any]) -> dict[str, Any]:
    name = _safe_slug(str(body.get("project", "")))
    gpath = work_root / name / "kg" / "graph.json"
    if not gpath.exists():
        raise FileNotFoundError(f"Project '{name}' not found")
    g = Graph.load(gpath)
    question = str(body.get("question", "")).strip()
    selected_id = str(body.get("selected_id", "")).strip() or None
    q_low = question.lower()

    allowed, guardrail_msg = _check_pid_guardrails(question, g, selected_id)
    if not allowed:
        return {
            "mode": "guardrail_blocked",
            "provider": "Guardrail",
            "target": None,
            "answer": f"### Out of Scope / Guardrail\n{guardrail_msg}",
            "critical_instruments": [],
            "critical_equipment": [],
            "isolation_valves": [],
        }

    plant_wide_keywords = ("most critical", "overall", "plant", "all critical", "top critical", "ranking", "summary", "safety devices", "list all", "all instruments", "all equipment")
    force_plant_wide = any(k in q_low for k in plant_wide_keywords) and not any(
        (n.tag or "").lower() in q_low for n in g.nodes.values() if n.tag and len(n.tag) >= 3
    )

    intent = "criticality"
    if force_plant_wide:
        intent = "plant_wide"
    elif any(k in q_low for k in ("nearest", "closest")):
        intent = "nearest"
    elif any(k in q_low for k in ("loto", "isolat", "lockout", "block valve")):
        intent = "loto"
    elif any(k in q_low for k in ("hazop", "deviation", "overpressure", "no flow", "more flow", "safeguard")):
        intent = "hazop"

    target_id = None if intent == "plant_wide" else _find_node_in_question(g, question, selected_id)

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
        if intent != "plant_wide":
            # If user clicked a "selected component" quick button with nothing selected, prompt cleanly
            if "selected component" in q_low:
                return {
                    "mode": "prompt",
                    "provider": "Graph Engine",
                    "intent": intent,
                    "target": None,
                    "answer": "### Select a Component First\nClick any equipment, valve, or pipe segment on the canvas (or type its tag) to run **" + intent.upper() + "** analysis.",
                    "critical_instruments": [],
                    "critical_equipment": [],
                    "isolation_valves": [],
                }
            # General P&ID / ISA-5.1 / engineering question: try grounded LLM first, then deterministic ISA/domain guide
            plant_label = next((n.label for n in g.nodes.values() if n.type == "Plant" and n.label), name)
            ctx = (
                f"Plant: {plant_label} | Nodes: {len(g.nodes)} | Edges: {len(g.edges)}\n"
                f"Top assets: " + ", ".join(f"{x['label']} ({x['kind']})" for x in scored[:12])
            )
            llm_ans, provider = _call_llm_grounded(question, ctx)
            if llm_ans:
                return {
                    "mode": "domain_qa",
                    "provider": provider,
                    "intent": "domain_qa",
                    "target": None,
                    "answer": llm_ans,
                    "critical_instruments": [],
                    "critical_equipment": [],
                    "isolation_valves": [],
                }
            isa_ans = _decode_isa_in_question(question)
            if isa_ans:
                return {
                    "mode": "domain_qa",
                    "provider": "ISA-5.1 Engine",
                    "intent": "domain_qa",
                    "target": None,
                    "answer": f"### P&ID / ISA-5.1 Reference\n{isa_ans}",
                    "critical_instruments": [],
                    "critical_equipment": [],
                    "isolation_valves": [],
                }
            return {
                "mode": "domain_qa",
                "provider": "P&ID Knowledge Engine",
                "intent": "domain_qa",
                "target": None,
                "answer": (
                    "### P&ID Engineering Guide\n"
                    "- **ISA-5.1 Tags:** First letter = variable (`F` Flow, `P` Pressure, `L` Level, `T` Temp); succeeding = function (`I` Indicator, `C` Controller, `T` Transmitter, `V` Valve, `S` Switch).\n"
                    "- **Safety & Control:** `PSV`/`PRV`/`ERV` = overpressure relief; `FV`/`PV`/`LV`/`TV` = control valves; `gate`/`ball`/`manual` = LOTO isolation.\n"
                    "- *Tip:* Select any node or mention its tag (e.g. `P-101`) for graph-grounded criticality, HAZOP, LOTO, or nearest-instrument analysis. Set `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `OLLAMA_MODEL` to enable full LLM synthesis."
                ),
                "critical_instruments": [],
                "critical_equipment": [],
                "isolation_valves": [],
            }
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
    has_relief = any(x["kind"] == "relief_valve" for x in crit_eq)
    connected_inst = [x for x in crit_inst.values() if x.get("hops", 999) <= 4]

    if intent == "nearest":
        top_near = nearest_inst[:5]
        best = top_near[0] if top_near else None
        ans = (
            f"### Nearest Instruments to `{t_label}` ({t_node.kind or t_node.type})\n"
            + (f"- **Closest Match:** `{best['label']}` ({best['role']})" if best else "- No instruments found in graph.")
        )
        return {
            "mode": "target",
            "intent": intent,
            "target": {"id": t_node.id, "label": t_label, "type": t_node.type, "kind": t_node.kind or t_node.type},
            "answer": ans,
            "critical_instruments": top_near,
            "critical_equipment": [],
            "isolation_valves": [],
        }

    if intent == "loto":
        up_iso = [v for v in iso_valves if v["direction"] == "upstream"]
        dn_iso = [v for v in iso_valves if v["direction"] == "downstream"]
        ans = (
            f"### LOTO Isolation Plan for `{t_label}` ({t_node.kind or t_node.type})\n"
            f"- **Upstream Block Valves:** {len(up_iso)} found\n"
            f"- **Downstream Block Valves:** {len(dn_iso)} found\n"
            "- Close & lock/tag these boundary valves before maintenance."
        )
        return {
            "mode": "target",
            "intent": intent,
            "target": {"id": t_node.id, "label": t_label, "type": t_node.type, "kind": t_node.kind or t_node.type},
            "answer": ans,
            "critical_instruments": [],
            "critical_equipment": [],
            "isolation_valves": iso_valves,
        }

    if intent == "hazop":
        up_iso = ", ".join(f"`{v['label']}`" for v in iso_valves if v["direction"] == "upstream") or "None found"
        relief_list = [x for x in eq_list if x["kind"] == "relief_valve"]
        relief_tags = ", ".join(f"`{x['label']}`" for x in relief_list)
        lines_md = [
            f"### HAZOP Deviation Study for `{t_label}` ({t_node.kind or t_node.type})",
            f"- **NO / LESS FLOW:** Blockage or upstream isolation impacts **{len(down_map)} downstream node(s)**. Upstream isolation: {up_iso}.",
            f"- **MORE FLOW / HIGH PRESSURE:** {'Safeguarded by relief device(s): ' + relief_tags if has_relief else '⚠ **GAP:** No `relief_valve` / PSV found on connected flow path—verify overpressure protection.'}",
            f"- **LOSS OF MEASUREMENT / CONTROL:** {len(connected_inst)} connected instrument(s) (`{connected_inst[0]['label']}` closest)." if connected_inst else "- **LOSS OF MEASUREMENT / CONTROL:** ⚠ **GAP:** No direct or flow-connected instruments within 4 hops.",
        ]
        return {
            "mode": "target",
            "intent": intent,
            "target": {"id": t_node.id, "label": t_label, "type": t_node.type, "kind": t_node.kind or t_node.type},
            "answer": "\n".join(lines_md),
            "critical_instruments": connected_inst[:5],
            "critical_equipment": relief_list or eq_list[:4],
            "isolation_valves": [],
        }

    # Default: "criticality"
    lines_md = [
        f"### Criticality Brief for `{t_label}` ({t_node.kind or t_node.type})",
        f"- **Flow Reachability:** {len(up_map)} upstream nodes, {len(down_map)} downstream nodes",
        f"- **Connected Measuring Devices:** {len(connected_inst)} within 4 flow hops",
        f"- **Critical Equipment / Safety Valves:** {len(eq_list)} on connected flow paths",
    ]
    if not connected_inst:
        lines_md.append("- *Blind Spot:* No instruments directly measure or monitor this flow path within 4 hops.")

    det_answer = "\n".join(lines_md)
    ctx = (
        f"Target: {t_label} ({t_node.type}, {t_node.kind})\n"
        f"Upstream nodes ({len(up_map)}): {', '.join(list(up_map.keys())[:10])}\n"
        f"Downstream nodes ({len(down_map)}): {', '.join(list(down_map.keys())[:10])}\n"
        f"Nearest/connected instruments: {', '.join(x['label'] + ' [' + x['role'] + ']' for x in nearest_inst[:6])}\n"
        f"LOTO isolation valves: {', '.join(v['label'] + ' (' + v['direction'] + ')' for v in iso_valves)}\n"
        f"Deterministic summary:\n{det_answer}"
    )
    llm_ans, provider = _call_llm_grounded(question, ctx)
    return {
        "mode": "target",
        "provider": provider or "Graph Engine",
        "intent": intent,
        "target": {"id": t_node.id, "label": t_label, "type": t_node.type, "kind": t_node.kind or t_node.type},
        "answer": llm_ans or det_answer,
        "critical_instruments": connected_inst[:8],
        "critical_equipment": eq_list,
        "isolation_valves": [],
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

        def _effective_work_root(self) -> Path:
            db_path = _auth_db_path(work_root)
            user = _get_session_user(db_path, self.headers.get("Cookie"))
            if user:
                uroot = work_root / "users" / f"user_{user['id']}"
                uroot.mkdir(parents=True, exist_ok=True)
                return uroot
            return work_root

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path in ("/", "/home"):
                    html = HOME_HTML.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                elif parsed.path == "/login":
                    html = LOGIN_HTML.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                elif parsed.path == "/signup":
                    html = SIGNUP_HTML.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                elif parsed.path == "/api/auth/me":
                    db_path = _auth_db_path(work_root)
                    user = _get_session_user(db_path, self.headers.get("Cookie"))
                    if not user:
                        self._send_json({"authenticated": False}, 401)
                        return
                    self._send_json({"authenticated": True, "user": user})
                elif parsed.path == "/studio":
                    db_path = _auth_db_path(work_root)
                    user = _get_session_user(db_path, self.headers.get("Cookie"))
                    if not user:
                        self.send_response(HTTPStatus.FOUND)
                        self.send_header("Location", "/login?next=/studio")
                        self.end_headers()
                        return
                    html = STUDIO_HTML.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                elif parsed.path == "/healthz":
                    active_root = self._effective_work_root()
                    self._send_json({"status": "ok", "projects": len(_list_projects(active_root))})
                elif parsed.path == "/api/audit":
                    active_root = self._effective_work_root()
                    name = _safe_slug(qs.get("name", [""])[0])
                    apath = active_root / name / "kg" / "audit_log.jsonl"
                    entries = [json.loads(line) for line in apath.read_text(encoding="utf-8").splitlines() if line.strip()] if apath.exists() else []
                    self._send_json({"audit": list(reversed(entries[-100:]))})
                elif parsed.path == "/api/projects":
                    active_root = self._effective_work_root()
                    self._send_json({"projects": _list_projects(active_root)})
                elif parsed.path == "/api/project":
                    active_root = self._effective_work_root()
                    name = qs.get("name", [""])[0]
                    self._send_json(_load_project_payload(active_root, name))
                elif parsed.path == "/api/export":
                    active_root = self._effective_work_root()
                    name = _safe_slug(qs.get("name", [""])[0])
                    fmt = qs.get("format", ["json"])[0]
                    gpath = active_root / name / "kg" / "graph.json"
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
                    elif fmt == "csv":
                        import csv
                        import io

                        g = Graph.load(gpath)
                        buf = io.StringIO()
                        writer = csv.writer(buf)
                        writer.writerow(["ID", "Tag", "Type", "Kind", "DEXPI_Class", "Sheets", "Upstream_Connections", "Downstream_Connections", "Measured_By", "Confidence"])
                        for nid, n in sorted(g.nodes.items()):
                            if n.type in ("Plant", "Sheet"):
                                continue
                            up = [e.source for e in g.inn.get(nid, []) if e.type == "FLOWS_TO"]
                            down = [e.target for e in g.out.get(nid, []) if e.type == "FLOWS_TO"]
                            meas = [e.source for e in g.inn.get(nid, []) if e.type == "MEASURES"]
                            writer.writerow([
                                nid,
                                n.tag or "",
                                n.type,
                                n.kind or "",
                                n.dexpi_class or "",
                                ";".join(n.sheets),
                                ";".join(up),
                                ";".join(down),
                                ";".join(meas),
                                n.confidence if n.confidence is not None else "",
                            ])
                        data = buf.getvalue().encode("utf-8")
                        fname = f"{name}_schedule.csv"
                        ctype = "text/csv; charset=utf-8"
                    elif fmt == "dexpi":
                        data = _export_dexpi_xml(Graph.load(gpath))
                        fname = f"{name}.dexpi.xml"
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
                if parsed.path == "/api/auth/register":
                    name = (body.get("name") or "").strip()
                    email = (body.get("email") or "").strip().lower()
                    password = body.get("password") or ""
                    if not name or not email or "@" not in email:
                        self._send_json({"error": "Valid name and email are required."}, 400)
                        return
                    if len(password) < 6:
                        self._send_json({"error": "Password must be at least 6 characters."}, 400)
                        return
                    db_path = _auth_db_path(work_root)
                    pw_hash, salt = _hash_password(password)
                    now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
                    try:
                        with sqlite3.connect(db_path) as conn:
                            cur = conn.execute(
                                "INSERT INTO users (name, email, password_hash, salt, created_at) VALUES (?, ?, ?, ?, ?)",
                                (name, email, pw_hash, salt, now_iso),
                            )
                            user_id = cur.lastrowid
                            conn.commit()
                    except sqlite3.IntegrityError:
                        self._send_json({"error": "An account with this email already exists."}, 409)
                        return
                    token = _create_session(db_path, int(user_id))
                    payload = json.dumps({"user": {"id": user_id, "name": name, "email": email}}).encode("utf-8")
                    self.send_response(HTTPStatus.CREATED)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Set-Cookie", f"pidkg_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                elif parsed.path == "/api/auth/login":
                    email = (body.get("email") or "").strip().lower()
                    password = body.get("password") or ""
                    if not email or not password:
                        self._send_json({"error": "Email and password are required."}, 400)
                        return
                    db_path = _auth_db_path(work_root)
                    with sqlite3.connect(db_path) as conn:
                        row = conn.execute(
                            "SELECT id, name, email, password_hash, salt FROM users WHERE email = ?",
                            (email,),
                        ).fetchone()
                    if not row or not _verify_password(password, row[4], row[3]):
                        self._send_json({"error": "Invalid email or password."}, 401)
                        return
                    token = _create_session(db_path, int(row[0]))
                    payload = json.dumps({"user": {"id": row[0], "name": row[1], "email": row[2]}}).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Set-Cookie", f"pidkg_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age=604800")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                elif parsed.path == "/api/auth/logout":
                    db_path = _auth_db_path(work_root)
                    _delete_session(db_path, self.headers.get("Cookie"))
                    payload = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Set-Cookie", "pidkg_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if parsed.path == "/api/load-sample":
                    if not SAMPLE_DXF.exists():
                        self._send_json({"error": "Sample DXF fixture not found"}, 404)
                        return
                    res = _build_from_dxfs(self._effective_work_root() / "sample-plant", [SAMPLE_DXF], "Sample Plant (DXF)")
                    self._send_json(res)
                elif parsed.path in ("/api/upload-dxf", "/api/upload"):
                    plant_name = str(body.get("plant_name") or "P&ID Plant").strip()
                    files = body.get("files", [])
                    if not files:
                        self._send_json({"error": "No files provided"}, 400)
                        return
                    work_dir = self._effective_work_root() / _safe_slug(plant_name)
                    input_dir = work_dir / "input"
                    input_dir.mkdir(parents=True, exist_ok=True)
                    dxf_paths: list[Path] = []
                    json_pages: list[Any] = []
                    for item in files:
                        fname = Path(str(item["name"])).name
                        low = fname.lower()
                        raw = base64.b64decode(item["content_base64"])
                        dest = input_dir / fname
                        dest.write_bytes(raw)
                        if low.endswith(".dxf"):
                            dxf_paths.append(dest)
                        elif low.endswith(".pdf"):
                            json_pages.extend(_extract_pdf_pages(dest, start_page=len(json_pages) + 1))
                        elif low.endswith(".json"):
                            from pidkg.models import PageExtraction

                            parsed_json = json.loads(raw.decode("utf-8"))
                            if isinstance(parsed_json, dict) and "nodes" in parsed_json and "edges" in parsed_json:
                                # Direct KnowledgeGraph JSON import
                                out = work_dir / "kg"
                                out.mkdir(parents=True, exist_ok=True)
                                (out / "graph.json").write_text(json.dumps(parsed_json, indent=1), encoding="utf-8")
                                kg = Graph.load(out / "graph.json")
                                write_duckdb(kg, out / "graph.duckdb")
                                (out / "summary.md").write_text(write_summary(kg), encoding="utf-8")
                                (work_dir / "manifest.json").write_text(json.dumps({"plant_name": plant_name, "source_type": "json"}, indent=2), encoding="utf-8")
                                self._send_json({"project": work_dir.name, "stats": parsed_json.get("stats", {})})
                                return
                            json_pages.append(PageExtraction.model_validate(parsed_json))
                        else:
                            raise ValueError(f"Unsupported file '{fname}': upload .dxf, .pdf, or .json")
                    if dxf_paths and not json_pages:
                        res = _build_from_dxfs(work_dir, dxf_paths, plant_name)
                    else:
                        for idx, dxf_path in enumerate(dxf_paths, start=len(json_pages) + 1):
                            json_pages.append(extract_dxf_page(dxf_path, page=idx))
                        kg = build_graph(json_pages, _safe_slug(plant_name), plant_name, ", ".join(Path(f["name"]).name for f in files))
                        kg.issues.extend(run_qa(kg, work_dir))
                        out = work_dir / "kg"
                        out.mkdir(parents=True, exist_ok=True)
                        (out / "graph.json").write_text(kg.model_dump_json(indent=1, exclude_none=True), encoding="utf-8")
                        write_duckdb(kg, out / "graph.duckdb")
                        (out / "summary.md").write_text(write_summary(kg), encoding="utf-8")
                        write_report(kg, kg.issues, out / "qa_report.md", work_dir)
                        (work_dir / "manifest.json").write_text(json.dumps({"plant_name": plant_name, "source_type": "json"}, indent=2), encoding="utf-8")
                        res = {"project": work_dir.name, "stats": kg.stats}
                    self._send_json(res)
                elif parsed.path == "/api/query":
                    self._send_json(_run_query(self._effective_work_root(), body))
                elif parsed.path == "/api/edit":
                    self._send_json(_apply_graph_edit(self._effective_work_root(), body))
                elif parsed.path == "/api/diff":
                    self._send_json(_diff_projects(self._effective_work_root(), body))
                elif parsed.path == "/api/delete-project":
                    active_root = self._effective_work_root()
                    name = _safe_slug(str(body.get("project", "")))
                    target = active_root / name
                    if not name or not target.exists() or not target.is_dir():
                        self._send_json({"error": "Project not found"}, 404)
                        return
                    shutil.rmtree(target)
                    self._send_json({"deleted": name})
                elif parsed.path == "/api/assistant":
                    self._send_json(_run_assistant(self._effective_work_root(), body))
                elif parsed.path == "/api/qa-verify":
                    active_root = self._effective_work_root()
                    name = _safe_slug(str(body.get("project", "")))
                    key = str(body.get("key", "")).strip()
                    verified = bool(body.get("verified", True))
                    if not key:
                        raise ValueError("Missing QA issue key")
                    vpath = active_root / name / "kg" / "qa_verified.json"
                    data = json.loads(vpath.read_text(encoding="utf-8")) if vpath.exists() else {}
                    if verified:
                        from datetime import datetime, timezone

                        data[key] = {"verified": True, "verified_at": datetime.now(timezone.utc).isoformat()}
                    else:
                        data.pop(key, None)
                    vpath.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    _append_audit(active_root / name / "kg", "qa_verify", {"key": key, "verified": verified})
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
