"""Zero-token DXF parser that extracts P&ID entities into PageExtraction JSON.

Reads CAD entities (INSERT blocks, ATTRIBs, TEXT/MTEXT, LINE/LWPOLYLINE/POLYLINE)
via ``ezdxf``, classifies equipment, components, instruments, off-page connectors,
process lines and signal lines, and produces a schema-valid ``PageExtraction``
ready for ``build_kg.py``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import ezdxf
from ezdxf.tools.text import plain_mtext

from .isa import normalize_tag, parse_isa_tag
from .models import (
    Component,
    Equipment,
    Instrument,
    Line,
    OffPageConnector,
    PageExtraction,
    ProcessRef,
    SheetInfo,
    Signal,
)
from .ontology import COMPONENT_KINDS, EQUIPMENT_KINDS

# Keyword -> canonical kind mappings for block names and layer names.
_EQUIPMENT_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("centrifugal_pump", "centrifugal_pump"),
    ("metering_pump", "metering_pump"),
    ("slurry_pump", "slurry_pump"),
    ("sump_pump", "sump_pump"),
    ("pump", "centrifugal_pump"),
    ("heat_exchanger", "heat_exchanger"),
    ("exchanger", "heat_exchanger"),
    ("hx", "heat_exchanger"),
    ("pressure_vessel", "pressure_vessel"),
    ("agitated_tank", "agitated_tank"),
    ("tank", "tank"),
    ("vessel", "vessel"),
    ("drum", "vessel"),
    ("column", "column"),
    ("tower", "column"),
    ("reactor", "reactor"),
    ("clarifier", "clarifier"),
    ("thickener", "thickener"),
    ("compressor", "compressor"),
    ("blower", "blower"),
    ("fan", "fan"),
    ("cooler", "cooler"),
    ("heater", "heater"),
    ("boiler", "boiler"),
    ("furnace", "furnace"),
    ("filter", "filter"),
    ("cyclone", "cyclone"),
    ("separator", "separator"),
    ("centrifuge", "centrifuge"),
    ("dryer", "dryer"),
    ("mixer", "mixer"),
    ("agitator", "agitator"),
    ("sump", "sump"),
    ("hopper", "hopper"),
    ("bin", "bin"),
    ("silo", "silo"),
    ("motor", "motor"),
    ("scrubber", "scrubber"),
)

_COMPONENT_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("control_valve", "control_valve"),
    ("cvalve", "control_valve"),
    ("cv", "control_valve"),
    ("on_off_valve", "on_off_valve"),
    ("solenoid_valve", "solenoid_valve"),
    ("motor_operated_valve", "motor_operated_valve"),
    ("mov", "motor_operated_valve"),
    ("relief_valve", "relief_valve"),
    ("psv", "relief_valve"),
    ("prv", "relief_valve"),
    ("check_valve", "check_valve"),
    ("gate_valve", "gate_valve"),
    ("globe_valve", "globe_valve"),
    ("ball_valve", "ball_valve"),
    ("butterfly_valve", "butterfly_valve"),
    ("plug_valve", "plug_valve"),
    ("diaphragm_valve", "diaphragm_valve"),
    ("needle_valve", "needle_valve"),
    ("three_way_valve", "three_way_valve"),
    ("valve", "manual_valve"),
    ("strainer", "strainer"),
    ("reducer", "reducer"),
    ("spectacle_blind", "spectacle_blind"),
    ("blind", "blind"),
    ("rupture_disc", "rupture_disc"),
    ("steam_trap", "steam_trap"),
    ("tee", "tee"),
)

_SIGNAL_LAYER_HINTS = ("signal", "instr", "ctrl", "control", "loop", "dash", "elec", "pneum")
_PIPE_LAYER_HINTS = ("pipe", "piping", "process", "line", "flow", "stream")
_OPC_HINTS = ("opc", "offpage", "off_page", "off-page", "connector")
_LINE_TAG_RE = re.compile(r'^(?:\d+(?:\.\d+)?["\']?-)?[A-Z0-9]{1,6}-[A-Z0-9]{1,8}(?:-[A-Z0-9]{1,6})?$')
_CONTROL_VALVE_PREFIXES = {"FV", "PV", "LV", "TV", "KV", "XV", "UV", "FCV", "PCV", "LCV", "TCV"}
_RELIEF_VALVE_PREFIXES = {"PSV", "PRV", "PSE", "TSV", "VRV", "PVRV"}


@dataclass
class _TextLabel:
    text: str
    x: float
    y: float
    layer: str
    used: bool = False


@dataclass
class _PlacedItem:
    id: str
    kind_group: str  # "equipment" | "component" | "instrument" | "opc"
    x: float
    y: float
    obj: Any


@dataclass
class _PolyRun:
    points: list[tuple[float, float]]
    layer: str
    linetype: str
    is_signal: bool
    line_number: Optional[str] = None
    items: list[_PlacedItem] = field(default_factory=list)


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _point_to_segment_dist(
    p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
) -> tuple[float, float]:
    """Return (distance, projection parameter t in [0, 1]) from point p to segment ab."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    len_sq = dx * dx + dy * dy
    if len_sq == 0:
        return _dist(p, a), 0.0
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / len_sq))
    proj = (a[0] + t * dx, a[1] + t * dy)
    return _dist(p, proj), t


def _point_to_polyline_dist(
    p: tuple[float, float], pts: list[tuple[float, float]]
) -> tuple[float, float]:
    """Return (min distance, normalized position along polyline [0..1])."""
    if len(pts) < 2:
        return (_dist(p, pts[0]), 0.0) if pts else (float("inf"), 0.0)
    total_len = sum(_dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
    if total_len == 0:
        return _dist(p, pts[0]), 0.0
    best_d = float("inf")
    best_s = 0.0
    acc = 0.0
    for i in range(len(pts) - 1):
        seg_len = _dist(pts[i], pts[i + 1])
        d, t = _point_to_segment_dist(p, pts[i], pts[i + 1])
        if d < best_d:
            best_d = d
            best_s = (acc + t * seg_len) / total_len
        acc += seg_len
    return best_d, best_s


def _clean_text(raw: str) -> str:
    return " ".join(raw.replace("\\P", " ").split()).strip()


def _match_keyword(text: str, table: tuple[tuple[str, str], ...]) -> Optional[str]:
    low = text.lower().replace("-", "_").replace(" ", "_")
    for key, canonical in table:
        if key in low:
            return canonical
    return None


def _norm_bbox(
    x: float, y: float, min_x: float, min_y: float, span_x: float, span_y: float, pad: float = 0.015
) -> list[float]:
    nx = (x - min_x) / span_x
    # Flip Y so 0 is top of page, matching PDF normalized coordinates.
    ny = 1.0 - (y - min_y) / span_y
    return [
        round(max(0.0, nx - pad), 4),
        round(max(0.0, ny - pad), 4),
        round(min(1.0, nx + pad), 4),
        round(min(1.0, ny + pad), 4),
    ]


def _infer_signal_type(layer: str, linetype: str) -> str:
    combined = f"{layer} {linetype}".lower()
    if "pneum" in combined or "air" in combined:
        return "pneumatic"
    if "soft" in combined or "dcs" in combined or "data" in combined:
        return "software"
    if "hyd" in combined:
        return "hydraulic"
    if "elec" in combined or "dash" in combined or "signal" in combined:
        return "electrical"
    return "unknown"


def _extract_polyline_points(entity) -> list[tuple[float, float]]:
    etype = entity.dxftype()
    if etype == "LINE":
        s, e = entity.dxf.start, entity.dxf.end
        return [(float(s.x), float(s.y)), (float(e.x), float(e.y))]
    if etype == "LWPOLYLINE":
        return [(float(p[0]), float(p[1])) for p in entity.get_points("xy")]
    if etype == "POLYLINE":
        return [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in entity.vertices]
    return []


def _merge_polylines(
    runs: list[_PolyRun],
    snap_tol: float,
    process_split_points: list[tuple[float, float]] | None = None,
    signal_split_points: list[tuple[float, float]] | None = None,
) -> list[_PolyRun]:
    """Merge connected polylines on the same signal kind unless separated by a terminal item."""
    def _has_splitter(pt: tuple[float, float], is_signal: bool) -> bool:
        pts = signal_split_points if is_signal else process_split_points
        return any(_dist(pt, sp) <= snap_tol * 2.5 for sp in (pts or ()))

    merged: list[_PolyRun] = []
    used = [False] * len(runs)
    for i, base in enumerate(runs):
        if used[i] or len(base.points) < 2:
            continue
        used[i] = True
        pts = list(base.points)
        changed = True
        while changed:
            changed = False
            for j, other in enumerate(runs):
                if used[j] or len(other.points) < 2 or other.is_signal != base.is_signal:
                    continue
                if not _has_splitter(pts[-1], base.is_signal) and _dist(pts[-1], other.points[0]) <= snap_tol:
                    pts.extend(other.points[1:])
                    used[j] = True
                    changed = True
                elif not _has_splitter(pts[-1], base.is_signal) and _dist(pts[-1], other.points[-1]) <= snap_tol:
                    pts.extend(reversed(other.points[:-1]))
                    used[j] = True
                    changed = True
                elif not _has_splitter(pts[0], base.is_signal) and _dist(pts[0], other.points[-1]) <= snap_tol:
                    pts = list(other.points[:-1]) + pts
                    used[j] = True
                    changed = True
                elif not _has_splitter(pts[0], base.is_signal) and _dist(pts[0], other.points[0]) <= snap_tol:
                    pts = list(reversed(other.points[1:])) + pts
                    used[j] = True
                    changed = True
        merged.append(_PolyRun(points=pts, layer=base.layer, linetype=base.linetype, is_signal=base.is_signal))
    return merged


def _unique_id(base: str, used: set[str]) -> str:
    candidate = base
    idx = 2
    while candidate in used:
        candidate = f"{base}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def extract_dxf_page(dxf_path: Path, page: int = 1) -> PageExtraction:
    """Parse a single DXF file into a validated ``PageExtraction``."""
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()

    labels: list[_TextLabel] = []
    raw_runs: list[_PolyRun] = []
    inserts: list[Any] = []
    all_coords: list[tuple[float, float]] = []

    for entity in msp:
        etype = entity.dxftype()
        layer = str(getattr(entity.dxf, "layer", ""))
        if etype in ("TEXT", "MTEXT"):
            raw_txt = entity.dxf.text if etype == "TEXT" else plain_mtext(entity.text)
            txt = _clean_text(raw_txt)
            if not txt:
                continue
            pos = entity.dxf.insert
            x, y = float(pos.x), float(pos.y)
            labels.append(_TextLabel(text=txt, x=x, y=y, layer=layer))
            all_coords.append((x, y))
        elif etype == "INSERT":
            pos = entity.dxf.insert
            x, y = float(pos.x), float(pos.y)
            inserts.append(entity)
            all_coords.append((x, y))
        elif etype in ("LINE", "LWPOLYLINE", "POLYLINE"):
            pts = _extract_polyline_points(entity)
            if len(pts) >= 2:
                linetype = str(getattr(entity.dxf, "linetype", ""))
                low_layer = layer.lower()
                low_lt = linetype.lower()
                is_sig = any(h in low_layer for h in _SIGNAL_LAYER_HINTS) or any(
                    h in low_lt for h in ("dash", "dot", "hidden", "signal")
                )
                is_pipe = any(h in low_layer for h in _PIPE_LAYER_HINTS)
                if is_sig or is_pipe or not low_layer.startswith(("border", "title", "dim", "defpoints")):
                    raw_runs.append(_PolyRun(points=pts, layer=layer, linetype=linetype, is_signal=is_sig))
                all_coords.extend(pts)

    if not all_coords:
        return PageExtraction(
            page=page,
            sheet=SheetInfo(drawing_number=dxf_path.stem, title=dxf_path.stem, drawing_type="pid"),
        )

    xs = [c[0] for c in all_coords]
    ys = [c[1] for c in all_coords]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max(max_x - min_x, 1.0)
    span_y = max(max_y - min_y, 1.0)
    diag = math.hypot(span_x, span_y)
    snap_tol = max(diag * 0.015, 0.5)
    label_tol = max(diag * 0.06, 2.0)

    used_ids: set[str] = set()
    equipment_list: list[Equipment] = []
    component_list: list[Component] = []
    instrument_list: list[Instrument] = []
    opc_list: list[OffPageConnector] = []
    placed: list[_PlacedItem] = []

    for idx, ins in enumerate(inserts, start=1):
        bname = str(ins.dxf.name)
        layer = str(getattr(ins.dxf, "layer", ""))
        x, y = float(ins.dxf.insert.x), float(ins.dxf.insert.y)
        attrs = {a.dxf.tag.upper(): _clean_text(a.dxf.text) for a in ins.attribs if _clean_text(a.dxf.text)}

        raw_tag = attrs.get("TAG") or attrs.get("TAGNO") or attrs.get("ID")
        name_text = attrs.get("NAME") or attrs.get("DESC") or attrs.get("DESCRIPTION")
        if not raw_tag:
            best_lbl = None
            best_d = label_tol
            for lbl in labels:
                if lbl.used:
                    continue
                d = _dist((x, y), (lbl.x, lbl.y))
                if d < best_d:
                    best_d = d
                    best_lbl = lbl
            if best_lbl:
                raw_tag = best_lbl.text
                best_lbl.used = True

        norm = normalize_tag(raw_tag) if raw_tag else None
        isa = parse_isa_tag(norm) if norm else None
        hint_str = f"{bname} {layer}"
        bbox = _norm_bbox(x, y, min_x, min_y, span_x, span_y)

        if any(h in hint_str.lower() for h in _OPC_HINTS):
            direction = "in" if "in" in hint_str.lower() and "out" not in hint_str.lower() else "out"
            item_id = _unique_id(norm or f"OPC_{idx}", used_ids)
            opc = OffPageConnector(
                id=item_id,
                tag=norm,
                direction=direction,
                other_drawing=attrs.get("DRAWING") or attrs.get("TO") or attrs.get("FROM"),
                line_number=attrs.get("LINE"),
                bbox=bbox,
                confidence=0.95,
            )
            opc_list.append(opc)
            placed.append(_PlacedItem(id=item_id, kind_group="opc", x=x, y=y, obj=opc))
            continue

        comp_kind = _match_keyword(hint_str, _COMPONENT_KEYWORDS)
        eq_kind = _match_keyword(hint_str, _EQUIPMENT_KEYWORDS)

        if isa and not eq_kind:
            if isa.letters in _RELIEF_VALVE_PREFIXES:
                comp_kind = "relief_valve"
            elif isa.letters in _CONTROL_VALVE_PREFIXES or comp_kind == "control_valve":
                comp_kind = "control_valve"

        if comp_kind and comp_kind in COMPONENT_KINDS:
            item_id = _unique_id(norm or f"COMP_{idx}", used_ids)
            comp = Component(
                id=item_id,
                tag=norm,
                name=name_text,
                kind=comp_kind,
                size=attrs.get("SIZE"),
                bbox=bbox,
                confidence=0.95,
            )
            component_list.append(comp)
            placed.append(_PlacedItem(id=item_id, kind_group="component", x=x, y=y, obj=comp))
        elif eq_kind and eq_kind in EQUIPMENT_KINDS and "inst" not in hint_str.lower():
            item_id = _unique_id(norm or f"EQ_{idx}", used_ids)
            eq = Equipment(
                id=item_id,
                tag=norm,
                name=name_text or bname,
                kind=eq_kind,
                bbox=bbox,
                confidence=0.95,
            )
            equipment_list.append(eq)
            placed.append(_PlacedItem(id=item_id, kind_group="equipment", x=x, y=y, obj=eq))
        elif isa or "inst" in hint_str.lower():
            item_id = _unique_id(norm or f"INST_{idx}", used_ids)
            inst = Instrument(
                id=item_id,
                tag=norm,
                function=None if norm else (attrs.get("FUNC") or "PI"),
                name=name_text,
                location="dcs" if "dcs" in hint_str.lower() else ("main_panel" if "panel" in hint_str.lower() else "field"),
                bbox=bbox,
                confidence=0.95,
            )
            instrument_list.append(inst)
            placed.append(_PlacedItem(id=item_id, kind_group="instrument", x=x, y=y, obj=inst))

    # Promote unused ISA-tagged text labels (e.g., drawn without INSERT blocks) to instruments.
    for idx, lbl in enumerate(labels, start=1):
        if lbl.used:
            continue
        norm = normalize_tag(lbl.text)
        isa = parse_isa_tag(norm) if norm else None
        if isa and isa.letters not in _CONTROL_VALVE_PREFIXES and isa.letters not in _RELIEF_VALVE_PREFIXES:
            item_id = _unique_id(norm, used_ids)
            inst = Instrument(
                id=item_id,
                tag=norm,
                location="field",
                bbox=_norm_bbox(lbl.x, lbl.y, min_x, min_y, span_x, span_y),
                confidence=0.9,
            )
            instrument_list.append(inst)
            placed.append(_PlacedItem(id=item_id, kind_group="instrument", x=lbl.x, y=lbl.y, obj=inst))
            lbl.used = True

    proc_splits = [(it.x, it.y) for it in placed if it.kind_group in ("equipment", "opc")]
    sig_splits = [(it.x, it.y) for it in placed]
    merged_runs = _merge_polylines(
        raw_runs, snap_tol=snap_tol, process_split_points=proc_splits, signal_split_points=sig_splits
    )
    process_runs = [r for r in merged_runs if not r.is_signal]
    signal_runs = [r for r in merged_runs if r.is_signal]

    # Attach line-number text labels to nearest process run.
    for lbl in labels:
        if lbl.used:
            continue
        cand = lbl.text.strip().upper()
        if _LINE_TAG_RE.match(cand) and not parse_isa_tag(cand):
            best_run = None
            best_d = label_tol
            for run in process_runs:
                d, _ = _point_to_polyline_dist((lbl.x, lbl.y), run.points)
                if d < best_d:
                    best_d = d
                    best_run = run
            if best_run is not None and not best_run.line_number:
                best_run.line_number = lbl.text.strip()
                lbl.used = True

    def _nearest_item(pt: tuple[float, float], groups: tuple[str, ...], max_d: float) -> Optional[_PlacedItem]:
        best: Optional[_PlacedItem] = None
        best_d = max_d
        for it in placed:
            if it.kind_group not in groups:
                continue
            d = _dist(pt, (it.x, it.y))
            if d < best_d:
                best_d = d
                best = it
        return best

    lines_out: list[Line] = []
    for idx, run in enumerate(process_runs, start=1):
        start_item = _nearest_item(run.points[0], ("equipment", "opc", "component"), snap_tol * 2.5)
        end_item = _nearest_item(run.points[-1], ("equipment", "opc", "component"), snap_tol * 2.5)
        if not start_item or not end_item or start_item.id == end_item.id:
            continue

        inline: list[tuple[float, _PlacedItem]] = []
        for it in placed:
            if it.id in (start_item.id, end_item.id):
                continue
            if it.kind_group not in ("component", "instrument"):
                continue
            d, pos_t = _point_to_polyline_dist((it.x, it.y), run.points)
            if d <= snap_tol * 1.5 and 0.02 < pos_t < 0.98:
                inline.append((pos_t, it))
        inline.sort(key=lambda pair: pair[0])

        line_id = _unique_id(f"L{idx}", used_ids)
        lines_out.append(
            Line(
                id=line_id,
                line_number=run.line_number,
                from_=start_item.id,
                to=end_item.id,
                path=[it.id for _, it in inline],
                flow_direction="shown",
                confidence=0.9,
            )
        )
        # Attach in-line instruments to this line if not already measuring something.
        for _, it in inline:
            if it.kind_group == "instrument" and it.obj.measures is None:
                it.obj.measures = ProcessRef(item=it.id)

    # Attach any remaining unlocated instruments to nearest equipment or line.
    for it in placed:
        if it.kind_group == "instrument" and it.obj.measures is None:
            near_eq = _nearest_item((it.x, it.y), ("equipment",), label_tol)
            if near_eq:
                it.obj.measures = ProcessRef(item=near_eq.id)
            else:
                best_line = None
                best_d = label_tol
                for r_idx, run in enumerate(process_runs):
                    if r_idx >= len(lines_out):
                        break
                    d, _ = _point_to_polyline_dist((it.x, it.y), run.points)
                    if d < best_d:
                        best_d = d
                        best_line = lines_out[r_idx]
                if best_line is not None:
                    it.obj.measures = ProcessRef(line=best_line.id)

    signals_out: list[Signal] = []
    for run in signal_runs:
        src = _nearest_item(run.points[0], ("instrument", "component", "equipment"), snap_tol * 2.5)
        dst = _nearest_item(run.points[-1], ("instrument", "component", "equipment"), snap_tol * 2.5)
        if not src or not dst or src.id == dst.id:
            continue
        purpose = "control" if dst.kind_group == "component" else "measurement"
        signals_out.append(
            Signal(
                from_=src.id,
                to=dst.id,
                type=_infer_signal_type(run.layer, run.linetype),
                purpose=purpose,
                confidence=0.9,
            )
        )

    return PageExtraction(
        page=page,
        sheet=SheetInfo(drawing_number=dxf_path.stem, title=dxf_path.stem, drawing_type="pid"),
        equipment=equipment_list,
        components=component_list,
        instruments=instrument_list,
        lines=lines_out,
        signals=signals_out,
        off_page_connectors=opc_list,
    )
