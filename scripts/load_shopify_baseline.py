#!/usr/bin/env python3
"""
Load FULL.xlsx (Shopify export) and merge with parsed portal JSON data.

Produces:
  data/shopify_parts.json       — all 153k SKUs from Shopify normalized
  data/merged_parts.json        — 198 portal-parsed parts enriched with Shopify data
  data/shopify_load_report.txt  — field coverage summary

The join key is: normalize(part_id) == normalize(shopify_handle)
Normalization: UPPERCASE, remove non-alphanumeric chars for fuzzy fallback.

Usage:
    cd /home/saeed/PyFlowLabs/part-catalog-1
    python scripts/load_shopify_baseline.py

    # Preview only (no write):
    python scripts/load_shopify_baseline.py --dry-run

    # Process only first N rows of FULL.xlsx:
    python scripts/load_shopify_baseline.py --limit 5000
"""

import sys
import os
import re
import json
import argparse
from pathlib import Path
from datetime import datetime
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import openpyxl
except ImportError:
    print("ERROR: openpyxl not installed. Run: pip install openpyxl", file=sys.stderr)
    sys.exit(1)


# -------------------------------------------------------------------------
# Shopify column mapping
# These are the 60 columns in FULL.xlsx — mapped to schema field names
# -------------------------------------------------------------------------

SHOPIFY_COL_MAP = {
    "Handle":                      "shopify_handle",
    "Title":                       "shopify_title",
    "Body (HTML)":                 "shopify_body_html",
    "Vendor":                      "shopify_vendor",
    "Product Category":            "shopify_product_category",
    "Type":                        "shopify_type",
    "Tags":                        "shopify_tags",
    "Published":                   "shopify_published",
    "Option1 Name":                "shopify_option1_name",
    "Option1 Value":               "shopify_option1_value",
    "Option1 Linked To":           "shopify_option1_linked_to",
    "Option2 Name":                "shopify_option2_name",
    "Option2 Value":               "shopify_option2_value",
    "Option2 Linked To":           "shopify_option2_linked_to",
    "Option3 Name":                "shopify_option3_name",
    "Option3 Value":               "shopify_option3_value",
    "Option3 Linked To":           "shopify_option3_linked_to",
    "Variant SKU":                 "shopify_sku",
    "Variant Grams":               "shopify_weight_grams",
    "Variant Inventory Tracker":   "shopify_inventory_tracker",
    "Variant Inventory Policy":    "shopify_inventory_policy",
    "Variant Fulfillment Service": "shopify_fulfillment_service",
    "Variant Price":               "shopify_price",
    "Variant Compare At Price":    "shopify_compare_at_price",
    "Variant Requires Shipping":   "shopify_requires_shipping",
    "Variant Taxable":             "shopify_taxable",
    "Variant Image":               "shopify_variant_image",
    "Variant Weight Unit":         "shopify_weight_unit",
    "Variant Tax Code":            "shopify_tax_code",
    "Cost per item":               "shopify_cost",
    "Variant Barcode":             "shopify_barcode",
    "Image Src":                   "shopify_image_src",
    "Image Position":              "shopify_image_position",
    "Image Alt Text":              "shopify_image_alt",
    "Gift Card":                   "shopify_gift_card",
    "SEO Title":                   "shopify_seo_title",
    "SEO Description":             "shopify_seo_description",
    "Google Shopping / Google Product Category": "shopify_google_category",
    "Google Shopping / Gender":    "shopify_google_gender",
    "Google Shopping / Age Group": "shopify_google_age_group",
    "Google Shopping / MPN":       "shopify_google_mpn",
    "Google Shopping / Condition": "shopify_google_condition",
    "Google Shopping / Custom Label 0": "shopify_google_label_0",
    "Google Shopping / Custom Label 1": "shopify_google_label_1",
    "Google Shopping / Custom Label 2": "shopify_google_label_2",
    "Google Shopping / Custom Label 3": "shopify_google_label_3",
    "Google Shopping / Custom Label 4": "shopify_google_label_4",
    "Metafield: custom.clearance [boolean]": "shopify_meta_clearance",
    "Metafield: custom.industry_market [single_line_text_field]": "shopify_meta_industry",
    "Metafield: custom.original_sale_price [money]": "shopify_meta_original_price",
    "Metafield: custom.oversized [boolean]": "shopify_meta_oversized",
    "Metafield: custom.pause_membership_sales [boolean]": "shopify_meta_pause_sales",
    "Google Custom Product Metafield": "shopify_google_custom_product",
    "Product Rating Count": "shopify_rating_count",
    "Status": "shopify_status",
}

# Fields to extract for the BigQuery parts_master merge
MASTER_SHOPIFY_FIELDS = [
    "shopify_handle", "shopify_title", "shopify_sku", "shopify_price",
    "shopify_cost", "shopify_weight_grams", "shopify_status", "shopify_published",
    "shopify_tags", "shopify_product_category", "shopify_type", "shopify_vendor",
    "shopify_image_src", "shopify_meta_clearance", "shopify_meta_industry",
    "shopify_meta_oversized",
]


# -------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------

def normalize_part_id(raw: Optional[str]) -> Optional[str]:
    """Uppercase, strip whitespace. Used as primary join key."""
    if not raw:
        return None
    return str(raw).strip().upper()


def normalize_fuzzy(raw: Optional[str]) -> Optional[str]:
    """Remove all non-alphanumeric chars, uppercase. Fallback join key."""
    if not raw:
        return None
    return re.sub(r"[^A-Z0-9]", "", str(raw).upper())


def cell_value(cell) -> Optional[str]:
    """Extract cell value as string, handle None/empty."""
    v = cell.value
    if v is None:
        return None
    return str(v).strip() or None


def parse_bool(val: Optional[str]) -> Optional[bool]:
    if val is None:
        return None
    return val.lower() in ("true", "yes", "1")


def parse_float(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    try:
        return float(str(val).replace(",", "").replace("$", ""))
    except (ValueError, TypeError):
        return None


# -------------------------------------------------------------------------
# Load FULL.xlsx
# -------------------------------------------------------------------------

def load_shopify_xlsx(xlsx_path: str, limit: Optional[int] = None) -> tuple[list[dict], list[str]]:
    """
    Load FULL.xlsx and return (rows, headers).
    Deduplicates by handle, taking the first variant row for each product.
    """
    print(f"Opening {xlsx_path} ...")
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    ws = wb.active

    rows_iter = ws.iter_rows(values_only=True)
    raw_headers = [str(h).strip() if h else "" for h in next(rows_iter)]

    # Map header index → schema field name
    col_map: dict[int, str] = {}
    for i, h in enumerate(raw_headers):
        if h in SHOPIFY_COL_MAP:
            col_map[i] = SHOPIFY_COL_MAP[h]

    products: dict[str, dict] = {}   # handle → first row's data
    row_count = 0

    for raw_row in rows_iter:
        row_count += 1
        if limit and row_count > limit:
            break

        # Map columns
        row: dict = {}
        for i, field in col_map.items():
            v = raw_row[i] if i < len(raw_row) else None
            row[field] = str(v).strip() if v is not None else None

        handle = normalize_part_id(row.get("shopify_handle"))
        if not handle:
            continue

        # Keep only the first (primary) row per product handle
        # (subsequent rows are additional images/variants with mostly empty fields)
        if handle not in products:
            products[handle] = {
                "part_id": handle,
                "oem_source": "navistar",
                **{f: None for f in MASTER_SHOPIFY_FIELDS},
            }
            for field in MASTER_SHOPIFY_FIELDS:
                if row.get(field):
                    products[handle][field] = row[field]

            # Type coercions
            products[handle]["shopify_price"] = parse_float(row.get("shopify_price"))
            products[handle]["shopify_cost"] = parse_float(row.get("shopify_cost"))
            products[handle]["shopify_weight_grams"] = parse_float(row.get("shopify_weight_grams"))
            products[handle]["shopify_published"] = parse_bool(row.get("shopify_published"))
            products[handle]["shopify_meta_clearance"] = parse_bool(row.get("shopify_meta_clearance"))
            products[handle]["shopify_meta_oversized"] = parse_bool(row.get("shopify_meta_oversized"))

    wb.close()
    product_list = list(products.values())
    print(f"  Loaded {row_count:,} rows → {len(product_list):,} unique products")
    return product_list, raw_headers


# -------------------------------------------------------------------------
# Merge with portal-parsed data
# -------------------------------------------------------------------------

def merge_with_portal(shopify_map: dict[str, dict], parsed_dir: Path) -> list[dict]:
    """
    For each parsed portal JSON, enrich with matching Shopify record.
    Returns merged records for the 198 portal-parsed parts.
    """
    merged = []
    matched = 0

    for json_file in sorted(parsed_dir.glob("*.json")):
        if json_file.name.startswith("_"):
            continue
        with open(json_file, encoding="utf-8") as f:
            portal_data = json.load(f)

        part_id = portal_data.get("part_id", "")
        shopify_rec = shopify_map.get(part_id)

        # Fuzzy fallback
        if not shopify_rec:
            fuzzy = normalize_fuzzy(part_id)
            shopify_rec = next(
                (v for k, v in shopify_map.items() if normalize_fuzzy(k) == fuzzy),
                None,
            )

        record = dict(portal_data)
        if shopify_rec:
            matched += 1
            for field in MASTER_SHOPIFY_FIELDS:
                if shopify_rec.get(field) is not None:
                    record[field] = shopify_rec[field]
            record["_shopify_matched"] = True
        else:
            record["_shopify_matched"] = False

        merged.append(record)

    print(f"\nMerge: {matched}/{len(merged)} portal parts matched to Shopify records")
    return merged


# -------------------------------------------------------------------------
# Report
# -------------------------------------------------------------------------

def report(shopify_parts: list[dict], merged: list[dict]) -> str:
    lines = [
        f"\n{'='*60}",
        f"  SHOPIFY BASELINE LOAD REPORT",
        f"  {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"{'='*60}",
        f"  Shopify SKUs loaded: {len(shopify_parts):>8,}",
        f"  Portal-parsed parts: {len(merged):>8,}",
        f"  Portal↔Shopify matches: {sum(1 for r in merged if r.get('_shopify_matched')):>5}",
        f"\n  Shopify field coverage (across all {len(shopify_parts):,} SKUs):",
        f"  {'Field':<35} {'Non-null':>10} {'%':>7}",
        f"  {'-'*55}",
    ]

    total = len(shopify_parts)
    for field in MASTER_SHOPIFY_FIELDS:
        pop = sum(1 for r in shopify_parts if r.get(field) is not None)
        lines.append(f"  {field:<35} {pop:>10,} {pop/total*100:>6.1f}%")

    lines.append(f"{'='*60}\n")
    return "\n".join(lines)


# -------------------------------------------------------------------------
# Main
# -------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Load Shopify FULL.xlsx and merge with portal data")
    parser.add_argument("--xlsx", default="FULL.xlsx", help="Path to FULL.xlsx")
    parser.add_argument("--parsed-dir", default="data/parsed-json", help="Parsed portal JSON directory")
    parser.add_argument("--output-dir", default="data", help="Output directory")
    parser.add_argument("--limit", type=int, default=None, help="Limit xlsx rows for testing")
    parser.add_argument("--dry-run", action="store_true", help="Parse but don't write output files")
    args = parser.parse_args()

    xlsx_path = Path(args.xlsx)
    if not xlsx_path.exists():
        print(f"ERROR: {xlsx_path} not found", file=sys.stderr)
        sys.exit(1)

    parsed_dir = Path(args.parsed_dir)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Load Shopify
    shopify_parts, _ = load_shopify_xlsx(str(xlsx_path), limit=args.limit)
    shopify_map = {r["part_id"]: r for r in shopify_parts if r.get("part_id")}

    # Merge with portal data
    merged = merge_with_portal(shopify_map, parsed_dir)

    # Report
    rpt = report(shopify_parts, merged)
    print(rpt)

    if args.dry_run:
        print("Dry-run mode — no files written.")
        return

    # Write outputs
    shopify_out = output_dir / "shopify_parts.json"
    with open(shopify_out, "w", encoding="utf-8") as f:
        json.dump(shopify_parts, f, indent=2, default=str)
    print(f"Shopify data → {shopify_out}  ({shopify_out.stat().st_size / 1024**2:.1f} MB)")

    merged_out = output_dir / "merged_parts.json"
    with open(merged_out, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2, default=str)
    print(f"Merged data  → {merged_out}")

    rpt_out = output_dir / "shopify_load_report.txt"
    rpt_out.write_text(rpt, encoding="utf-8")
    print(f"Report       → {rpt_out}")


if __name__ == "__main__":
    main()
