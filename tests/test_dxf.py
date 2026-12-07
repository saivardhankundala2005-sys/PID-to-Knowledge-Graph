"""Tests for zero-token DXF extraction and end-to-end KG build."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import ezdxf
import pytest

from pidkg.build import build_graph
from pidkg.dxf import extract_dxf_page

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "pid-to-kg" / "scripts"
FIXTURE_DXF = Path(__file__).resolve().parent / "fixtures" / "dxf" / "sample_pid.dxf"


def create_sample_pid_dxf(path: Path) -> Path:
    """Create a realistic sample P&ID .dxf drawing with equipment, valves, instruments, and loops."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()

    for layer_name in ("PID-EQUIPMENT", "PID-PIPING", "PID-VALVES", "PID-INSTRUMENTS", "PID-SIGNAL-ELEC"):
        if layer_name not in doc.layers:
            doc.layers.add(layer_name)

    def _add_block(name: str, with_tag: bool = True):
        blk = doc.blocks.new(name=name)
        blk.add_circle((0, 0), radius=2.5)
        if with_tag:
            blk.add_attdef("TAG", (0, -4.0), dxfattribs={"height": 1.5})
        return blk

    _add_block("TANK")
    _add_block("CENTRIFUGAL_PUMP")
    _add_block("HEAT_EXCHANGER")
    _add_block("GATE_VALVE")
    _add_block("CONTROL_VALVE")
    _add_block("INSTRUMENT_BUBBLE")

    # Equipment
    msp.add_blockref("TANK", (10, 50), dxfattribs={"layer": "PID-EQUIPMENT"}).add_auto_attribs(
        {"TAG": "TK-101"}
    )
    msp.add_blockref("CENTRIFUGAL_PUMP", (50, 50), dxfattribs={"layer": "PID-EQUIPMENT"}).add_auto_attribs(
        {"TAG": "P-101"}
    )
    msp.add_blockref("HEAT_EXCHANGER", (110, 50), dxfattribs={"layer": "PID-EQUIPMENT"}).add_auto_attribs(
        {"TAG": "E-101"}
    )

    # In-line valves
    msp.add_blockref("GATE_VALVE", (30, 50), dxfattribs={"layer": "PID-VALVES"}).add_auto_attribs(
        {"TAG": "HV-101"}
    )
    msp.add_blockref("CONTROL_VALVE", (85, 50), dxfattribs={"layer": "PID-VALVES"}).add_auto_attribs(
        {"TAG": "FV-101"}
    )

    # Process piping
    msp.add_lwpolyline([(10, 50), (50, 50)], dxfattribs={"layer": "PID-PIPING"})
    msp.add_text('4"-PG-101', dxfattribs={"layer": "PID-PIPING", "height": 1.5, "insert": (25, 53)})
    msp.add_lwpolyline([(50, 50), (110, 50)], dxfattribs={"layer": "PID-PIPING"})
    msp.add_text('4"-PG-102', dxfattribs={"layer": "PID-PIPING", "height": 1.5, "insert": (72, 53)})

    # Instruments & control loop (FT-101 -> FIC-101 -> FV-101, plus PI-101 on P-101)
    msp.add_blockref("INSTRUMENT_BUBBLE", (68, 50), dxfattribs={"layer": "PID-INSTRUMENTS"}).add_auto_attribs(
        {"TAG": "FT-101"}
    )
    msp.add_blockref("INSTRUMENT_BUBBLE", (68, 75), dxfattribs={"layer": "PID-INSTRUMENTS"}).add_auto_attribs(
        {"TAG": "FIC-101"}
    )
    msp.add_blockref("INSTRUMENT_BUBBLE", (50, 62), dxfattribs={"layer": "PID-INSTRUMENTS"}).add_auto_attribs(
        {"TAG": "PI-101"}
    )

    # Signal lines
    msp.add_line((68, 50), (68, 75), dxfattribs={"layer": "PID-SIGNAL-ELEC"})
    msp.add_line((68, 75), (85, 50), dxfattribs={"layer": "PID-SIGNAL-ELEC"})

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(str(path))
    return path


def test_extract_dxf_page_and_build_graph(tmp_path: Path):
    dxf_file = create_sample_pid_dxf(tmp_path / "sample_pid.dxf")
    pe = extract_dxf_page(dxf_file, page=1)

    eq_ids = {e.id for e in pe.equipment}
    comp_ids = {c.id for c in pe.components}
    inst_ids = {i.id for i in pe.instruments}

    assert {"TK-101", "P-101", "E-101"} <= eq_ids
    assert {"HV-101", "FV-101"} <= comp_ids
    assert {"FT-101", "FIC-101", "PI-101"} <= inst_ids
    assert len(pe.lines) == 2
    assert len(pe.signals) == 2

    kg = build_graph([pe], "sample_plant", "Sample Plant", dxf_file.name)
    node_ids = {n.id for n in kg.nodes}
    assert {"TK-101", "P-101", "E-101", "FV-101", "FT-101", "FIC-101"} <= node_ids
    assert kg.stats["loops_by_type"].get("control", 0) >= 1


def test_extract_dxf_cli_and_build_kg_cli(tmp_path: Path):
    dxf_file = FIXTURE_DXF if FIXTURE_DXF.exists() else create_sample_pid_dxf(tmp_path / "sample_pid.dxf")
    work = tmp_path / "work"

    r1 = subprocess.run(
        [sys.executable, str(SCRIPTS / "extract_dxf.py"), str(work), str(dxf_file), "--plant-name", "Demo Plant"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r1.returncode == 0, r1.stderr
    assert (work / "extract" / "page_01.json").exists()
    assert (work / "manifest.json").exists()

    r2 = subprocess.run(
        [sys.executable, str(SCRIPTS / "build_kg.py"), str(work)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r2.returncode == 0, r2.stderr
    assert (work / "kg" / "graph.json").exists()
    assert (work / "kg" / "graph.duckdb").exists()
    assert (work / "kg" / "summary.md").exists()
    assert (work / "kg" / "qa_report.md").exists()
