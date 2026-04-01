#!/usr/bin/env python3
"""
Chassis Parser — Phase 1.5

Parses two types of Navistar Chassis Search artifacts:
  1. ChassisHeader.html  — Line Set Ticket: VIN, model, build date, engine serial,
                           GVWR, wheel base, gear ratio, recall status, and the
                           full unit codes table (build option "DNA").
  2. chassisPartsExcel   — Excel file downloaded from chassisPartsExcel endpoint;
                           contains all parts for a VIN in one shot.

Outputs dicts that map directly to the chassis/unit_codes/chassis_parts schema.

Usage (standalone test):
    python agents/parser/chassis_parser.py --header path/to/ChassisHeader.html
    python agents/parser/chassis_parser.py --excel  path/to/1J010087_parts.xlsx
    python agents/parser/chassis_parser.py --dir    data/raw-chassis/1J010087/
"""

import argparse
import json
import logging
import re
import sys
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

PARSER_VERSION = "1.0.0"

# -------------------------------------------------------------------------
# ChassisHeader HTML parser
# -------------------------------------------------------------------------

def parse_chassis_header(html_path: str | Path) -> dict:
    """Parse ChassisHeader.html → chassis record + list of unit_code records.

    Returns:
        {
            "chassis": { ... fields matching schema ... },
            "unit_codes": [ { grp, unit_code, description, fetr_id }, ... ],
            "parse_version": "1.0.0",
            "raw_html_path": str,
            "errors": [ ... ]
        }
    """
    html_path = Path(html_path)
    errors = []
    chassis = {
        "chassis_number": None,
        "full_vin": None,
        "oem_source": "navistar",
        "model": None,
        "model_family_code": None,
        "model_code": None,
        "build_date": None,
        "engine_serial_number": None,
        "engine_oem": None,
        "gvwr_lbs": None,
        "wheel_base_in": None,
        "gear_ratio": None,
        "sold_to": None,
        "dealer_number": None,
        "recall_pending": None,
        "chass_id": None,
        "raw_html_path": str(html_path),
        "parse_version": PARSER_VERSION,
    }
    unit_codes = []

    try:
        html = html_path.read_text(encoding="windows-1252", errors="replace")
    except Exception as e:
        errors.append(f"Could not read file: {e}")
        return {"chassis": chassis, "unit_codes": unit_codes, "errors": errors,
                "parse_version": PARSER_VERSION, "raw_html_path": str(html_path)}

    soup = BeautifulSoup(html, "lxml")

    # ── 1. Extract chass_id from the URL comment at top of file ──────────
    url_comment = soup.find(string=re.compile(r"saved from url"))
    if url_comment:
        m = re.search(r"chass_id=(\d+)", url_comment)
        if m:
            chassis["chass_id"] = m.group(1)

    # Also try the CPPrefix anchor href
    cp_prefix = soup.find("a", id="CPPrefix")
    if cp_prefix and not chassis["chass_id"]:
        m = re.search(r"chass_id=(\d+)", cp_prefix.get("href", ""))
        if m:
            chassis["chass_id"] = m.group(1)

    # ── 2. Line Set Ticket table (div#printReady > table) ────────────────
    print_ready = soup.find("div", id="printReady")
    if not print_ready:
        errors.append("div#printReady not found — unexpected HTML structure")
    else:
        rows = print_ready.find_all("tr")
        # Build a flat label→value map by scanning <b> siblings
        lv = {}  # label → value
        for row in rows:
            cells = row.find_all("td")
            # Pair up consecutive cells: bold label + value
            i = 0
            while i < len(cells):
                b = cells[i].find("b")
                if b and i + 1 < len(cells):
                    label = b.get_text(strip=True).rstrip(":")
                    value = cells[i + 1].get_text(" ", strip=True)
                    lv[label] = value
                    i += 2
                else:
                    i += 1

        # VIN: cell text is "1HTXHAHT6<i>1J010087</i>" — full VIN is concat
        vin_cell = print_ready.find("b", string=re.compile(r"^VIN$"))
        if vin_cell:
            vin_td = vin_cell.find_parent("td")
            if vin_td and vin_td.find_next_sibling("td"):
                full_vin = vin_td.find_next_sibling("td").get_text(strip=True)
                chassis["full_vin"] = full_vin
                # chassis_number = last 8 chars of full VIN
                if len(full_vin) >= 8:
                    chassis["chassis_number"] = full_vin[-8:].upper()

        # Model: extract text + model_family_code from MS_Results link
        if "Model" in lv:
            chassis["model"] = lv["Model"]
        model_link = print_ready.find("a", href=re.compile(r"mdl_fmly_cd="))
        if model_link:
            m = re.search(r"mdl_fmly_cd=(\w+)", model_link.get("href", ""))
            if m:
                chassis["model_family_code"] = m.group(1)

        if "Build Date" in lv:
            chassis["build_date"] = _parse_date(lv["Build Date"])

        if "Model Code" in lv:
            chassis["model_code"] = lv["Model Code"].strip()

        if "GVWR" in lv:
            chassis["gvwr_lbs"] = _parse_int(lv["GVWR"])

        if "Wheel Base" in lv:
            # "212.0  in / 538.5 cm" → take the inch value
            m = re.match(r"([\d.]+)", lv["Wheel Base"])
            if m:
                chassis["wheel_base_in"] = float(m.group(1))

        if "Gear Ratio" in lv:
            chassis["gear_ratio"] = _parse_float(lv["Gear Ratio"])

        if "Recall Pending" in lv:
            chassis["recall_pending"] = lv["Recall Pending"].strip().lower() == "yes"

        if "Sold To" in lv:
            chassis["sold_to"] = lv["Sold To"].strip()

        if "Dealer Number" in lv:
            chassis["dealer_number"] = lv["Dealer Number"].strip()

    # ── 3. Engine serial + OEM detection ─────────────────────────────────
    engine_link = soup.find("a", id="enginelink")
    if engine_link:
        chassis["engine_serial_number"] = engine_link.get_text(strip=True)
        href = engine_link.get("href", "")
        if "quickserve.cummins.com" in href or "cummins" in href.lower():
            chassis["engine_oem"] = "cummins"
        elif href and href != "#":
            chassis["engine_oem"] = "navistar"
        else:
            chassis["engine_oem"] = "navistar"

    # ── 4. Unit codes table (div#scrollingDiv1) ───────────────────────────
    scrolling_div = soup.find("div", id="scrollingDiv1")
    if not scrolling_div:
        errors.append("div#scrollingDiv1 not found — unit codes unavailable")
    else:
        for row in scrolling_div.find_all("tr", class_=re.compile(r"(odd|evn)rowClass")):
            tds = row.find_all("td")
            if len(tds) < 4:
                continue

            grp = tds[0].get_text(strip=True)
            unit_code_td = tds[1]
            description = tds[3].get_text(strip=True)

            # Extract unit_code text and fetr_id from the CP() JS call
            uc_link = unit_code_td.find("a")
            unit_code_text = unit_code_td.get_text(strip=True)
            fetr_id = None
            if uc_link:
                href = uc_link.get("href", "")
                m = re.search(r"fetr_id=(\d+)", href)
                if m:
                    fetr_id = m.group(1)
                # Also pick up fetr_cd as cross-check
                m2 = re.search(r"fetr_cd=([^&']+)", href)
                if m2:
                    unit_code_text = m2.group(1)  # more reliable than td text

            if unit_code_text:
                unit_codes.append({
                    "unit_grp_code": grp,
                    "unit_code": unit_code_text.strip(),
                    "description": description,
                    "fetr_id": fetr_id,
                })

    return {
        "chassis": chassis,
        "unit_codes": unit_codes,
        "parse_version": PARSER_VERSION,
        "raw_html_path": str(html_path),
        "errors": errors,
    }


# -------------------------------------------------------------------------
# chassisPartsExcel parser
# -------------------------------------------------------------------------

def parse_chassis_excel(excel_path: str | Path, chassis_number: str = None) -> dict:
    """Parse the Excel file from chassisPartsExcel endpoint.

    The Excel contains all parts for a VIN. Column structure varies slightly
    by portal version; we detect columns by header text.

    Returns:
        {
            "chassis_number": str,
            "parts": [ { unit_code, part_id, description, quantity }, ... ],
            "parse_version": "1.0.0",
            "raw_excel_path": str,
            "errors": [ ... ]
        }
    """
    try:
        import openpyxl
    except ImportError:
        return {
            "chassis_number": chassis_number,
            "parts": [],
            "parse_version": PARSER_VERSION,
            "raw_excel_path": str(excel_path),
            "errors": ["openpyxl not installed — run: pip install openpyxl"],
        }

    excel_path = Path(excel_path)
    errors = []
    parts = []

    # Infer chassis_number from filename if not provided
    if not chassis_number:
        chassis_number = excel_path.stem.split("_")[0].upper()

    try:
        wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    except Exception as e:
        errors.append(f"Could not open Excel: {e}")
        return {
            "chassis_number": chassis_number,
            "parts": parts,
            "parse_version": PARSER_VERSION,
            "raw_excel_path": str(excel_path),
            "errors": errors,
        }

    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    wb.close()

    if not rows:
        errors.append("Excel file is empty")
        return {
            "chassis_number": chassis_number,
            "parts": parts,
            "parse_version": PARSER_VERSION,
            "raw_excel_path": str(excel_path),
            "errors": errors,
        }

    # Find header row — look for a row containing "Part" or "part"
    header_idx = None
    col_map = {}
    for i, row in enumerate(rows):
        row_str = [str(c).lower().strip() if c is not None else "" for c in row]
        if any("part" in c for c in row_str):
            header_idx = i
            for j, h in enumerate(row_str):
                if "unit" in h and "code" in h:
                    col_map["unit_code"] = j
                elif "part" in h and ("number" in h or "no" in h or h == "part"):
                    col_map["part_id"] = j
                elif "desc" in h:
                    col_map["description"] = j
                elif "qty" in h or "quantity" in h or "quan" in h:
                    col_map["quantity"] = j
                elif "grp" in h or "group" in h:
                    col_map["grp"] = j
            break

    if header_idx is None:
        # Fallback: assume first row is header, map by position
        errors.append("Could not detect header row — falling back to positional columns")
        # Typical layout: Grp | Unit Code | Part Number | Description | Qty
        col_map = {"grp": 0, "unit_code": 1, "part_id": 2, "description": 3, "quantity": 4}
        header_idx = 0

    part_col = col_map.get("part_id")
    unit_col = col_map.get("unit_code")
    desc_col = col_map.get("description")
    qty_col = col_map.get("quantity")
    grp_col = col_map.get("grp")

    if part_col is None:
        errors.append("Could not find part number column in Excel")
        return {
            "chassis_number": chassis_number,
            "parts": parts,
            "parse_version": PARSER_VERSION,
            "raw_excel_path": str(excel_path),
            "errors": errors,
        }

    seen_parts = set()
    for row in rows[header_idx + 1:]:
        if not row or all(c is None for c in row):
            continue
        part_id = _cell_str(row, part_col)
        if not part_id or part_id.lower() in ("part number", "part no", "part"):
            continue  # skip sub-header rows

        part_id = part_id.strip().upper()
        if not part_id:
            continue

        unit_code = _cell_str(row, unit_col) if unit_col is not None else None
        description = _cell_str(row, desc_col) if desc_col is not None else None
        qty_raw = _cell_str(row, qty_col) if qty_col is not None else None
        quantity = _parse_int(qty_raw) if qty_raw else 1
        grp = _cell_str(row, grp_col) if grp_col is not None else None

        dedup_key = (unit_code, part_id)
        if dedup_key in seen_parts:
            continue
        seen_parts.add(dedup_key)

        parts.append({
            "chassis_number": chassis_number,
            "unit_code": unit_code,
            "unit_grp_code": grp,
            "part_id": part_id,
            "description": description,
            "quantity": quantity if quantity else 1,
            "source": "chassis_excel",
        })

    return {
        "chassis_number": chassis_number,
        "parts": parts,
        "parse_version": PARSER_VERSION,
        "raw_excel_path": str(excel_path),
        "errors": errors,
    }


# -------------------------------------------------------------------------
# Parse a chassis directory (ChassisHeader.html + optional Excel)
# -------------------------------------------------------------------------

def parse_chassis_directory(chassis_dir: str | Path) -> dict:
    """Parse all artifacts in a chassis raw data directory.

    Expected layout:
        data/raw-chassis/<chassis_number>/
            ChassisHeader.html
            <chassis_number>_parts.xlsx    (optional)

    Returns merged result with chassis, unit_codes, and parts.
    """
    chassis_dir = Path(chassis_dir)
    result = {
        "chassis": None,
        "unit_codes": [],
        "parts": [],
        "errors": [],
        "parse_version": PARSER_VERSION,
    }

    # Parse header
    header_path = chassis_dir / "ChassisHeader.html"
    if header_path.exists():
        parsed = parse_chassis_header(header_path)
        result["chassis"] = parsed["chassis"]
        result["unit_codes"] = parsed["unit_codes"]
        result["errors"].extend(parsed["errors"])
    else:
        result["errors"].append(f"ChassisHeader.html not found in {chassis_dir}")

    # Parse Excel — look for any .xlsx file
    xlsx_files = list(chassis_dir.glob("*.xlsx"))
    if xlsx_files:
        chassis_number = result["chassis"]["chassis_number"] if result["chassis"] else None
        excel_parsed = parse_chassis_excel(xlsx_files[0], chassis_number=chassis_number)
        result["parts"] = excel_parsed["parts"]
        result["errors"].extend(excel_parsed["errors"])
        if not chassis_number and excel_parsed["chassis_number"]:
            if result["chassis"]:
                result["chassis"]["chassis_number"] = excel_parsed["chassis_number"]

    return result


# -------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------

def _cell_str(row, col: int) -> Optional[str]:
    try:
        val = row[col]
        return str(val).strip() if val is not None else None
    except (IndexError, TypeError):
        return None


def _parse_int(s: str) -> Optional[int]:
    if not s:
        return None
    m = re.search(r"[\d,]+", str(s).replace(",", ""))
    if m:
        try:
            return int(m.group().replace(",", ""))
        except ValueError:
            return None
    return None


def _parse_float(s: str) -> Optional[float]:
    if not s:
        return None
    m = re.search(r"[\d.]+", str(s))
    if m:
        try:
            return float(m.group())
        except ValueError:
            return None
    return None


def _parse_date(s: str) -> Optional[str]:
    """Normalize date string to ISO 8601 (YYYY-MM-DD)."""
    if not s:
        return None
    s = s.strip()
    # M/D/YYYY or MM/DD/YYYY
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    # Already ISO
    m2 = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m2:
        return s[:10]
    return s  # return as-is if unrecognized


# -------------------------------------------------------------------------
# CLI
# -------------------------------------------------------------------------

def _setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


def main():
    _setup_logging()
    parser = argparse.ArgumentParser(description="Chassis HTML/Excel parser")
    parser.add_argument("--header", help="Path to ChassisHeader.html")
    parser.add_argument("--excel", help="Path to chassis parts Excel file")
    parser.add_argument("--dir", help="Path to chassis directory (auto-detects both)")
    parser.add_argument("--out", help="Write JSON output to this file")
    args = parser.parse_args()

    result = None
    if args.dir:
        result = parse_chassis_directory(args.dir)
    elif args.header:
        result = parse_chassis_header(args.header)
    elif args.excel:
        result = parse_chassis_excel(args.excel)
    else:
        parser.print_help()
        sys.exit(1)

    output = json.dumps(result, indent=2, default=str)
    if args.out:
        Path(args.out).write_text(output)
        logger.info("Wrote output to %s", args.out)
    else:
        print(output)

    # Summary
    if "chassis" in result and result["chassis"]:
        c = result["chassis"]
        logger.info("Chassis: %s  VIN: %s  Model: %s  Build: %s",
                    c.get("chassis_number"), c.get("full_vin"),
                    c.get("model"), c.get("build_date"))
    if "unit_codes" in result:
        logger.info("Unit codes: %d", len(result["unit_codes"]))
    if "parts" in result:
        logger.info("Parts: %d", len(result["parts"]))
    if result.get("errors"):
        for e in result["errors"]:
            logger.warning("Parse error: %s", e)


if __name__ == "__main__":
    main()
