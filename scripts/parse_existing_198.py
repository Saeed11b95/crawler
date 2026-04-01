#!/usr/bin/env python3
"""
Phase 1 batch parser: process all 198 existing scraped parts in Part-Data/.

For each part directory:
  1. Runs html_parser.parse_part_directory()
  2. Saves parsed JSON to data/parsed-json/<part_id>.json
  3. Logs outcome to data/parse_log.sqlite

After all parts, prints a field-level completeness report.

Usage:
    cd /home/saeed/PyFlowLabs/part-catalog-1
    python scripts/parse_existing_198.py

Optional flags:
    --parts-dir   Part-Data directory (default: ./Part-Data)
    --output-dir  Output JSON directory (default: ./data/parsed-json)
    --log-db      SQLite log path (default: ./data/parse_log.sqlite)
    --limit N     Only process first N parts (for testing)
    --verbose     Print each parsed part summary
"""

import sys
import os
import argparse
import json
import sqlite3
import time
import traceback
from pathlib import Path
from datetime import datetime

# Add project root to path so we can import agents/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.parser.html_parser import parse_part_directory, PARSE_VERSION


# -------------------------------------------------------------------------
# SQLite log schema
# -------------------------------------------------------------------------

CREATE_LOG_TABLE = """
CREATE TABLE IF NOT EXISTS parse_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    part_id     TEXT NOT NULL,
    part_dir    TEXT NOT NULL,
    status      TEXT NOT NULL,        -- 'ok' | 'partial' | 'error'
    completeness REAL,
    fields_populated INTEGER,
    fields_total INTEGER,
    error_count INTEGER,
    errors_json TEXT,
    output_path TEXT,
    parse_version TEXT,
    parsed_at   TEXT NOT NULL
);
"""

CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_parse_log_part_id ON parse_log(part_id);
"""


def init_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(CREATE_LOG_TABLE)
    conn.execute(CREATE_INDEX)
    conn.commit()
    return conn


def log_result(conn: sqlite3.Connection, part_id: str, part_dir: str,
               result: dict, output_path: str) -> None:
    errors = result.get("_parse_errors", [])
    status = "ok" if not errors else ("partial" if result.get("description") else "error")
    conn.execute(
        """INSERT INTO parse_log
           (part_id, part_dir, status, completeness, fields_populated,
            fields_total, error_count, errors_json, output_path, parse_version, parsed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            part_id,
            part_dir,
            status,
            result.get("data_completeness"),
            result.get("_fields_populated"),
            result.get("_fields_total"),
            len(errors),
            json.dumps(errors),
            output_path,
            PARSE_VERSION,
            datetime.utcnow().isoformat() + "Z",
        ),
    )
    conn.commit()


# -------------------------------------------------------------------------
# Completeness report
# -------------------------------------------------------------------------

REPORT_FIELDS = [
    "part_id", "description", "uom", "product_status", "service_date",
    "structure_code", "part_type_group_code", "noun_code", "adjective_code",
    "sos_code", "release_number", "release_type", "supplier_part_number",
    "supplier_body_code", "weight_lbs", "mkt_method", "return_eligible",
    "hazardous", "cbs_can", "cbs_mx", "cbs_us", "pdc_inventory",
    "direct_ship_pricing", "cross_references",
]


def build_report(all_results: list[dict]) -> str:
    total = len(all_results)
    if total == 0:
        return "No parts parsed."

    lines = [
        f"\n{'='*65}",
        f"  NAVISTAR PARSE REPORT  —  {total} parts  —  {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}",
        f"{'='*65}",
        f"{'Field':<35} {'Populated':>10} {'%':>8}",
        f"{'-'*55}",
    ]

    for field in REPORT_FIELDS:
        populated = sum(
            1 for r in all_results
            if r.get(field) is not None and r.get(field) != [] and r.get(field) != ""
        )
        pct = populated / total * 100
        lines.append(f"{field:<35} {populated:>10} {pct:>7.1f}%")

    lines.append(f"{'-'*55}")

    ok = sum(1 for r in all_results if not r.get("_parse_errors"))
    partial = sum(1 for r in all_results if r.get("_parse_errors") and r.get("description"))
    errors = total - ok - partial
    avg_completeness = sum(r.get("data_completeness", 0) for r in all_results) / total

    lines += [
        f"\nStatus breakdown:",
        f"  OK (no errors):     {ok:>4}  ({ok/total*100:.1f}%)",
        f"  Partial (warnings): {partial:>4}  ({partial/total*100:.1f}%)",
        f"  Error (no data):    {errors:>4}  ({errors/total*100:.1f}%)",
        f"\nAverage data completeness: {avg_completeness:.1%}",
        f"{'='*65}\n",
    ]

    return "\n".join(lines)


# -------------------------------------------------------------------------
# Main
# -------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Batch parse existing Navistar HTML parts")
    parser.add_argument("--parts-dir", default="Part-Data",
                        help="Directory containing scraped part subdirectories")
    parser.add_argument("--output-dir", default="data/parsed-json",
                        help="Output directory for parsed JSON files")
    parser.add_argument("--log-db", default="data/parse_log.sqlite",
                        help="SQLite path for parse log")
    parser.add_argument("--limit", type=int, default=None,
                        help="Process only first N parts (for testing)")
    parser.add_argument("--verbose", action="store_true",
                        help="Print summary for each parsed part")
    args = parser.parse_args()

    parts_dir = Path(args.parts_dir)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not parts_dir.exists():
        print(f"ERROR: Parts directory not found: {parts_dir}", file=sys.stderr)
        sys.exit(1)

    # Collect part directories
    part_dirs = sorted([d for d in parts_dir.iterdir() if d.is_dir()])
    if args.limit:
        part_dirs = part_dirs[: args.limit]

    total = len(part_dirs)
    print(f"Found {total} part directories in {parts_dir}/")
    print(f"Output → {output_dir}/")
    print(f"Log DB → {args.log_db}\n")

    conn = init_db(args.log_db)

    all_results: list[dict] = []
    t0 = time.time()

    for i, part_dir in enumerate(part_dirs, 1):
        part_id = part_dir.name.upper()
        try:
            result = parse_part_directory(str(part_dir))
        except Exception as exc:
            result = {
                "part_id": part_id,
                "oem_source": "navistar",
                "_parse_errors": [{"file": "unknown", "error": str(exc)}],
                "data_completeness": 0.0,
                "_fields_populated": 0,
                "_fields_total": 13,
            }
            traceback.print_exc()

        # Save JSON
        out_path = output_dir / f"{part_id}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, default=str)

        log_result(conn, part_id, str(part_dir), result, str(out_path))
        all_results.append(result)

        if args.verbose or i % 25 == 0 or i == total:
            elapsed = time.time() - t0
            errors = len(result.get("_parse_errors", []))
            status = "OK" if not errors else f"WARN({errors})"
            print(f"[{i:>3}/{total}] {part_id:<30} "
                  f"completeness={result.get('data_completeness', 0):.0%}  {status}  "
                  f"({elapsed:.1f}s elapsed)")

    conn.close()
    print(build_report(all_results))

    # Write combined JSON for quick inspection
    combined_path = output_dir / "_all_parts.json"
    with open(combined_path, "w", encoding="utf-8") as f:
        json.dump(all_results, f, indent=2, default=str)
    print(f"Combined output: {combined_path}")


if __name__ == "__main__":
    main()
