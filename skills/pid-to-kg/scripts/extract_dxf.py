#!/usr/bin/env python3
"""Extract P&ID entities directly from .dxf CAD files with zero vision tokens.

Reads one or more .dxf drawings using ``ezdxf`` and writes:
    <work>/extract/page_NN.json
    <work>/manifest.json

Then run ``python build_kg.py <work>`` to build the knowledge graph.

Usage:
    python extract_dxf.py work/my-plant drawing1.dxf [drawing2.dxf ...]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pidkg.dxf import extract_dxf_page  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path, help="work directory (e.g. work/my-plant)")
    ap.add_argument("dxf_files", type=Path, nargs="+", help="one or more .dxf files")
    ap.add_argument("--plant-name", help="plant name for manifest.json")
    ap.add_argument("--plant-id", help="plant id for manifest.json")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    missing = [p for p in args.dxf_files if not p.exists()]
    if missing:
        for p in missing:
            print(f"error: file not found: {p}", file=sys.stderr)
        return 1

    extract_dir = args.work / "extract"
    extract_dir.mkdir(parents=True, exist_ok=True)

    pages_meta = []
    for idx, dxf_path in enumerate(args.dxf_files, start=1):
        pe = extract_dxf_page(dxf_path, page=idx)
        out_file = extract_dir / f"page_{idx:02d}.json"
        out_file.write_text(pe.model_dump_json(indent=2, exclude_none=True), encoding="utf-8")
        pages_meta.append({"page": idx, "source_dxf": str(dxf_path), "drawing_number": pe.sheet.drawing_number})
        print(
            f"page {idx:02d} ({dxf_path.name}): "
            f"{len(pe.equipment)} equipment, {len(pe.components)} components, "
            f"{len(pe.instruments)} instruments, {len(pe.lines)} lines, "
            f"{len(pe.signals)} signals -> {out_file}"
        )

    manifest = {
        "plant_name": args.plant_name or args.work.name,
        "plant_id": args.plant_id or args.work.name,
        "source_type": "dxf",
        "pages": pages_meta,
    }
    (args.work / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
