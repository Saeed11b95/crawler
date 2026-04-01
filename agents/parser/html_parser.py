"""
Navistar Portal HTML Parser
Deterministic extraction from archived HTML files using BeautifulSoup4.
Selectors are derived from analysis of the portal's JSP-based HTML structure.

Page types handled:
  - PartDetail.html  → specs, classification codes, supplier info
  - POL.html         → pricing, availability, PDC inventory
  - CR_Results HTML  → cross-references (when available)

Usage:
    from agents.parser.html_parser import NavistarHTMLParser
    parser = NavistarHTMLParser()
    result = parser.parse_part_directory("/path/to/Part-Data/zbl8203954")
"""

import os
import re
import json
import logging
from datetime import datetime, date
from pathlib import Path
from typing import Optional

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

PARSE_VERSION = "1.0.0"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clean(text: Optional[str]) -> Optional[str]:
    """Strip whitespace and &nbsp; artifacts; return None if empty."""
    if text is None:
        return None
    text = text.replace("\xa0", " ").strip()
    return text if text else None


def _yn_bool(text: Optional[str]) -> Optional[bool]:
    """Convert 'Y'/'N' portal flags to Python bool. None if not Y/N."""
    val = _clean(text)
    if val is None:
        return None
    v = val.upper()
    if v == "Y":
        return True
    if v == "N":
        return False
    return None


def _parse_float(text: Optional[str]) -> Optional[float]:
    val = _clean(text)
    if not val:
        return None
    try:
        return float(val.replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _parse_date(text: Optional[str]) -> Optional[str]:
    """Parse M/D/YYYY portal dates → ISO YYYY-MM-DD."""
    val = _clean(text)
    if not val:
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(val, fmt).date().isoformat()
        except ValueError:
            pass
    return val  # return as-is if unparseable


# ---------------------------------------------------------------------------
# PartDetail.html parser
# ---------------------------------------------------------------------------

def parse_part_detail(html_path: str) -> dict:
    """
    Extract fields from PartDetail.html.
    Returns a flat dict of all extractable fields.
    """
    result: dict = {"_source": "PartDetail", "_parse_version": PARSE_VERSION}

    try:
        with open(html_path, "r", encoding="windows-1252", errors="replace") as f:
            soup = BeautifulSoup(f.read(), "html.parser")
    except OSError as e:
        logger.error("Cannot read %s: %s", html_path, e)
        result["_parse_error"] = str(e)
        return result

    # Strategy: inside div#printReady, build a label→value map by scanning
    # every <b> element and its adjacent value td.
    printready = soup.find("div", id="printReady")
    if not printready:
        result["_parse_error"] = "div#printReady not found"
        return result

    label_map: dict[str, str] = {}
    rows = printready.find_all("tr")
    for row in rows:
        cells = row.find_all("td", recursive=False)
        # Walk cells; when a cell contains a <b> label, next cell is the value
        i = 0
        while i < len(cells):
            cell = cells[i]
            bold = cell.find("b")
            if bold:
                label = _clean(bold.get_text())
                if label and i + 1 < len(cells):
                    value_cell = cells[i + 1]
                    # Get text but exclude nested <b> tags that are sub-labels
                    value = _clean(value_cell.get_text(separator=" "))
                    # Also try to get value from an anchor (e.g. SOS code)
                    if not value:
                        a_tag = value_cell.find("a")
                        if a_tag:
                            value = _clean(a_tag.get_text())
                    label_map[label] = value or ""
                    i += 2  # skip the value cell
                    continue
            i += 1

    # Map portal labels → schema field names
    def get(label: str) -> Optional[str]:
        return label_map.get(label) or None

    result["part_id"] = _clean(get("Part Number"))
    result["description"] = _clean(get("Description"))
    result["uom"] = _clean(get("UOM"))
    result["return_eligible"] = _yn_bool(get("Return Eligibility"))
    result["service_date"] = _parse_date(get("Service Date"))
    result["structure_code"] = _clean(get("Structure Code"))
    result["part_type_group_code"] = _clean(get("Part Type Grp Code"))
    result["noun_code"] = _clean(get("Noun"))
    result["adjective_code"] = _clean(get("Adjective"))
    result["release_number"] = _clean(get("Release Number"))
    result["release_type"] = _clean(get("Release Type"))
    result["srvc_part_number"] = _clean(get("Srvc Part Number"))
    result["supplier_part_number"] = _clean(get("Supplier Part Number"))
    result["supplier_body_code"] = _clean(get("Supplier Body"))
    result["msds_number"] = _clean(get("MSDS Number"))
    result["country_code"] = _clean(get("Country Code"))
    result["scrap_indicator"] = _yn_bool(get("Scrap Ind"))
    result["core_indicator"] = _yn_bool(get("Core Ind"))

    # SOS is behind a JS link — extract from the anchor text in its cell
    for row in rows:
        cells = row.find_all("td", recursive=False)
        for i, cell in enumerate(cells):
            bold = cell.find("b")
            if bold and _clean(bold.get_text()) == "SOS":
                if i + 1 < len(cells):
                    a_tag = cells[i + 1].find("a")
                    if a_tag:
                        result["sos_code"] = _clean(a_tag.get_text())
                    else:
                        result["sos_code"] = _clean(cells[i + 1].get_text())
                break

    # Supplier part number — strip search/CR link images from the text
    if result.get("supplier_part_number"):
        # The supplier part number cell has text + img links; find the first
        # text node that looks like a part number
        for row in rows:
            cells = row.find_all("td", recursive=False)
            for i, cell in enumerate(cells):
                bold = cell.find("b")
                if bold and _clean(bold.get_text()) == "Supplier Part Number":
                    if i + 1 < len(cells):
                        val_cell = cells[i + 1]
                        # Get text nodes only (ignore img alt text)
                        text_nodes = [
                            t.strip()
                            for t in val_cell.strings
                            if t.strip() and t.strip() != "\xa0"
                        ]
                        if text_nodes:
                            result["supplier_part_number"] = _clean(text_nodes[0])
                    break

    return result


# ---------------------------------------------------------------------------
# POL.html parser
# ---------------------------------------------------------------------------

def parse_pol(html_path: str) -> dict:
    """
    Extract product/stock inquiry data from POL.html.
    Uses span#id selectors for the product header fields.
    Parses PDC inventory table and direct-ship pricing table.
    """
    result: dict = {
        "_source": "POL",
        "_parse_version": PARSE_VERSION,
        "pdc_inventory": [],
        "direct_ship_pricing": [],
    }

    try:
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            soup = BeautifulSoup(f.read(), "html.parser")
    except OSError as e:
        logger.error("Cannot read %s: %s", html_path, e)
        result["_parse_error"] = str(e)
        return result

    def span_val(span_id: str) -> Optional[str]:
        el = soup.find("span", id=span_id)
        return _clean(el.get_text()) if el else None

    # --- Product header fields (span#id selectors) ---
    result["part_id"] = span_val("lblT_PRODUCT")
    result["short_description"] = span_val("lblT_EXTDES")
    result["current_replaced_part"] = span_val("lblT_REPPRT")
    result["mkt_method"] = _clean(span_val("lblT_MKTMTH"))
    result["order_on_demand"] = _yn_bool(span_val("lblT_OOD"))
    result["oversize"] = _yn_bool(span_val("lblT_OVERSIZE"))
    result["weight_raw"] = span_val("lblT_UNTWGT")
    result["weight_lbs"] = _parse_float(span_val("lblT_UNTWGT"))
    result["sales_uom"] = span_val("lblT_SLSUOM")
    result["sales_set_qty"] = span_val("lblT_SSSUOM")
    result["product_status"] = span_val("lblT_HAIRS")
    result["hazardous"] = _yn_bool(span_val("lblT_HAZ"))
    result["return_eligible"] = _yn_bool(span_val("lblstrEFReturn"))
    result["published_eligibility"] = _yn_bool(span_val("lblstrEFPublish"))
    result["currency_code"] = span_val("lblT_CurrencyCode")
    result["sos_code"] = span_val("lblT_SOSCode")
    result["cbs_can"] = _yn_bool(span_val("lblT_CANCBS"))
    result["cbs_mx"] = _yn_bool(span_val("lblT_MXCBS"))
    result["cbs_us"] = _yn_bool(span_val("lblT_USCBS"))

    # --- PDC panel ---
    pnl = soup.find("div", id="pnlDetails")
    if not pnl:
        # Some pages embed PDC data without the wrapper
        pnl = soup

    # PDC source code
    pdc_src_row = pnl.find(string=re.compile(r"PDC Source Code", re.I))
    if pdc_src_row:
        parent_td = pdc_src_row.find_parent("td")
        if parent_td:
            next_td = parent_td.find_next_sibling("td")
            if next_td:
                result["pdc_source_code"] = _clean(next_td.get_text())

    # PDC dealer net (from the first price table in the PDC section)
    # It's a small table with "Dealer Net" / "Special Price" / "Core Charge" headers
    for tbl in pnl.find_all("table"):
        headers = [_clean(td.get_text()) for td in tbl.find_all("td", class_="PDC")]
        if "Dealer Net" in headers:
            rows = tbl.find_all("tr")
            if len(rows) >= 2:
                val_cells = rows[1].find_all("td", class_="PDC")
                if len(val_cells) >= 1:
                    result["pdc_dealer_net"] = _parse_float(val_cells[0].get_text())
                if len(val_cells) >= 2:
                    result["pdc_special_price"] = _parse_float(val_cells[1].get_text())
                if len(val_cells) >= 3:
                    result["pdc_core_charge"] = _parse_float(val_cells[2].get_text())
            break

    # PDC inventory rows (table with 3-col pattern: index, PDC name, qty)
    inventory: list = []
    for tbl in pnl.find_all("table"):
        pdc_cells = tbl.find_all("td", class_="PDC")
        # Look for the table that has numbered rows with PDC names
        # Pattern: a cell whose text is a single digit (PDC index)
        pdc_rows = tbl.find_all("tr")
        for row in pdc_rows:
            cells = row.find_all("td", class_="PDC")
            if len(cells) == 3:
                idx_text = _clean(cells[0].get_text())
                name_text = _clean(cells[1].get_text())
                qty_text = _clean(cells[2].get_text())
                if idx_text and idx_text.isdigit() and name_text:
                    # Parse PDC code from name: "781 NAV Midwest PDC" → code=781
                    m = re.match(r"^(\d+)\s+(.+)", name_text)
                    if m:
                        pdc_code = m.group(1)
                        pdc_name = m.group(2).strip()
                    else:
                        pdc_code = None
                        pdc_name = name_text
                    inventory.append({
                        "pdc_index": int(idx_text),
                        "pdc_code": pdc_code,
                        "pdc_name": pdc_name,
                        "quantity_on_hand": int(qty_text) if qty_text and qty_text.isdigit() else None,
                    })
        if inventory:
            break

    result["pdc_inventory"] = inventory

    # Direct ship pricing rows (table with Price class cells)
    pricing: list = []
    for tbl in pnl.find_all("table"):
        price_cells = tbl.find_all("td", class_="Price")
        if not price_cells:
            continue
        rows = tbl.find_all("tr")
        if len(rows) < 2:
            continue
        # First row is headers
        header_cells = rows[0].find_all("td", class_="Price")
        headers = [_clean(c.get_text()) for c in header_cells]
        if "Dealer Net" not in headers:
            continue
        for data_row in rows[1:]:
            cells = data_row.find_all("td", class_="Price")
            if len(cells) < len(headers):
                continue
            row_dict = {}
            for h, c in zip(headers, cells):
                raw = _clean(c.get_text())
                row_dict[h] = raw
            pricing.append({
                "level": _clean(row_dict.get("Level")),
                "blanket_po": _clean(row_dict.get("Blanket PO")),
                "level_discount_pct": _parse_float(row_dict.get("Level Discount")),
                "dealer_net": _parse_float(row_dict.get("Dealer Net")),
                "special_price": _parse_float(row_dict.get("Special Price")),
                "core_charge": _parse_float(row_dict.get("Core Charge")),
            })
        break

    result["direct_ship_pricing"] = pricing

    # Direct ship supplier info (link with PDF)
    for a in pnl.find_all("a", href=True):
        if "PriceBook" in a["href"] and ".pdf" in a["href"].lower():
            result["direct_ship_supplier"] = _clean(a.get_text())
            result["direct_ship_pdf_url"] = a["href"]
            break

    return result


# ---------------------------------------------------------------------------
# Cross-reference parser (CR_Results1_Frame.html or similar)
# ---------------------------------------------------------------------------

def parse_cross_reference(html_path: str) -> list[dict]:
    """
    Parse a cross-reference results page.
    Returns a list of cross-reference records.

    The CR_Results page varies — this handles the standard table format.
    """
    results: list = []

    try:
        with open(html_path, "r", encoding="windows-1252", errors="replace") as f:
            soup = BeautifulSoup(f.read(), "html.parser")
    except OSError as e:
        logger.error("Cannot read %s: %s", html_path, e)
        return results

    # Find table with cross-reference data — look for rows with part numbers
    # Typical structure: table with headers like
    # "Part Number" | "Brand" | "Relationship" | "Description"
    for tbl in soup.find_all("table"):
        all_rows = tbl.find_all("tr")
        if not all_rows:
            continue

        # Look for a header row
        header_cells = all_rows[0].find_all(["th", "td"])
        headers = [_clean(c.get_text()) for c in header_cells]

        # Confirm it's the right table
        relevant_headers = {"Part Number", "Brand", "Relationship", "Description",
                            "Part No", "Mfr", "Relationship Type"}
        if not relevant_headers.intersection(set(h for h in headers if h)):
            continue

        for row in all_rows[1:]:
            cells = row.find_all("td")
            if not cells:
                continue
            row_dict: dict = {}
            for h, c in zip(headers, cells):
                if h:
                    row_dict[h] = _clean(c.get_text())

            # Normalize to schema fields
            xref_pn = (row_dict.get("Part Number") or row_dict.get("Part No") or "").strip()
            if not xref_pn:
                continue

            results.append({
                "xref_part_number": xref_pn,
                "xref_brand": row_dict.get("Brand") or row_dict.get("Mfr"),
                "relationship_type": (
                    row_dict.get("Relationship") or row_dict.get("Relationship Type") or "unknown"
                ).lower(),
                "description": row_dict.get("Description"),
                "source": "navistar_portal",
                "confidence": 1.0,
            })

    return results


# ---------------------------------------------------------------------------
# PartSearchFigures.html parser (extracts figure references)
# ---------------------------------------------------------------------------

def parse_figures(html_path: str) -> dict:
    """Extract figure/diagram info from PartSearchFigures.html."""
    result: dict = {"_source": "PartSearchFigures", "figures": []}

    try:
        with open(html_path, "r", encoding="windows-1252", errors="replace") as f:
            soup = BeautifulSoup(f.read(), "html.parser")
    except OSError as e:
        result["_parse_error"] = str(e)
        return result

    # Collect any PDF links (technical drawings)
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.endswith(".pdf") or ".pdf" in href.lower():
            result["figures"].append({
                "label": _clean(a.get_text()),
                "url": href,
            })

    # Look for figure numbers in the page
    fig_div = soup.find("div", id="scrollingDiv")
    if fig_div:
        result["has_figures"] = bool(fig_div.get_text(strip=True))

    return result


# ---------------------------------------------------------------------------
# Main: parse a full part directory
# ---------------------------------------------------------------------------

def parse_part_directory(part_dir: str) -> dict:
    """
    Parse all available HTML files for a single part.
    Returns a merged dict with all extracted data plus metadata.

    part_dir: path to directory like Part-Data/zbl8203954/PS_Results1_files/
              OR Part-Data/zbl8203954/ (will search inside)
    """
    part_path = Path(part_dir)

    # Support multiple directory naming conventions observed in Part-Data/:
    #   PS_Results1_files/  (most common)
    #   PS_Results.jsp_files/  (alternate scrape pattern)
    files_dir = None
    for candidate in ["PS_Results1_files", "PS_Results.jsp_files"]:
        candidate_path = part_path / candidate
        if candidate_path.exists():
            files_dir = candidate_path
            break
    if files_dir is None:
        files_dir = part_path  # already pointing at the files directory

    part_id_from_dir = part_path.name.upper()

    merged: dict = {
        "part_id": part_id_from_dir,
        "oem_source": "navistar",
        "raw_html_path": str(part_path),
        "scraped_at": None,
        "parse_version": PARSE_VERSION,
        "parsed_at": datetime.utcnow().isoformat() + "Z",
        "_parse_errors": [],
        "_fields_populated": 0,
        "_fields_total": 0,
    }

    # --- Parse PartDetail.html ---
    detail_path = files_dir / "PartDetail.html"
    if detail_path.exists():
        detail = parse_part_detail(str(detail_path))
        if "_parse_error" in detail:
            merged["_parse_errors"].append({"file": "PartDetail.html", "error": detail["_parse_error"]})
        else:
            # Merge, preferring detail data for these fields
            for k, v in detail.items():
                if not k.startswith("_"):
                    merged[k] = v
        # Use part_id from detail if available (authoritative)
        if detail.get("part_id"):
            merged["part_id"] = detail["part_id"].upper().strip()
    else:
        merged["_parse_errors"].append({"file": "PartDetail.html", "error": "file not found"})

    # --- Parse POL.html ---
    pol_path = files_dir / "POL.html"
    if pol_path.exists():
        pol = parse_pol(str(pol_path))
        if "_parse_error" in pol:
            merged["_parse_errors"].append({"file": "POL.html", "error": pol["_parse_error"]})
        else:
            # Merge POL-specific fields (don't overwrite PartDetail fields for shared keys)
            pol_only_fields = {
                "short_description", "current_replaced_part", "mkt_method",
                "order_on_demand", "oversize", "weight_lbs", "weight_raw",
                "sales_uom", "sales_set_qty", "product_status", "hazardous",
                "published_eligibility", "currency_code", "cbs_can", "cbs_mx",
                "cbs_us", "pdc_source_code", "pdc_dealer_net", "pdc_special_price",
                "pdc_core_charge", "pdc_inventory", "direct_ship_pricing",
                "direct_ship_supplier", "direct_ship_pdf_url",
            }
            for k in pol_only_fields:
                if k in pol:
                    merged[k] = pol[k]
            # Reconcile shared fields: prefer non-None value
            for k in ("return_eligible", "sos_code"):
                if not merged.get(k) and pol.get(k) is not None:
                    merged[k] = pol[k]
    else:
        merged["_parse_errors"].append({"file": "POL.html", "error": "file not found"})

    # --- Parse PartSearchFigures.html ---
    figs_path = files_dir / "PartSearchFigures.html"
    if figs_path.exists():
        figs = parse_figures(str(figs_path))
        merged["figures"] = figs.get("figures", [])
        merged["has_figures"] = figs.get("has_figures", False)

    # --- Cross-references (look for CR_Results files) ---
    cr_xrefs: list = []
    for cr_file in files_dir.glob("CR_Results*.html"):
        cr_xrefs.extend(parse_cross_reference(str(cr_file)))
    merged["cross_references"] = cr_xrefs

    # --- Completeness score ---
    key_fields = [
        "part_id", "description", "uom", "product_status", "service_date",
        "structure_code", "noun_code", "adjective_code", "sos_code",
        "supplier_part_number", "weight_lbs", "mkt_method", "return_eligible",
    ]
    populated = sum(1 for f in key_fields if merged.get(f) is not None)
    merged["_fields_populated"] = populated
    merged["_fields_total"] = len(key_fields)
    merged["data_completeness"] = round(populated / len(key_fields), 3)

    return merged


# ---------------------------------------------------------------------------
# CLI self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    import json

    if len(sys.argv) < 2:
        print("Usage: python html_parser.py <part_directory>")
        print("Example: python html_parser.py Part-Data/zbl8203954")
        sys.exit(1)

    result = parse_part_directory(sys.argv[1])
    print(json.dumps(result, indent=2, default=str))
