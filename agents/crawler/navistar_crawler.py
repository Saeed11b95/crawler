#!/usr/bin/env python3
"""
Navistar eValue Portal Crawler Agent

Downloads and archives HTML for each part from the Navistar portal.
Reads jobs from the SQLite queue (queue_manager.py) and saves raw HTML
to data/raw-html/<part_id>/ for later parsing.

Features:
  - Playwright-based (handles frames/iframes natively)
  - Human-like rate limiting (2-8s between pages, 30-120s between parts)
  - Session persistence and automatic re-login
  - Exponential backoff on errors
  - Idempotent: skips already-crawled parts
  - Logs everything to SQLite queue for resume/monitoring

Usage:
    # Set credentials in environment or .env file:
    export NAVISTAR_USER="your_username"
    export NAVISTAR_PASS="your_password"

    # Seed queue from full SKU list (first time):
    python agents/crawler/navistar_crawler.py --seed

    # Run crawler (rate-limited, safe for background):
    python agents/crawler/navistar_crawler.py --run

    # Crawl specific parts only:
    python agents/crawler/navistar_crawler.py --run --parts ZBL8203954,ZBL8500633

    # Check queue status:
    python agents/crawler/navistar_crawler.py --status

    # Dry-run (navigate but don't save):
    python agents/crawler/navistar_crawler.py --run --dry-run --limit 5

Configuration:
    Adjust RATE_LIMIT_* constants below for faster/safer crawling.
    Default: ~500 parts/day (very conservative, human-like).
"""

import asyncio
import argparse
import json
import logging
import os
import random
from dotenv import load_dotenv

load_dotenv()
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from agents.crawler.queue_manager import QueueManager
from agents.crawler.session_manager import SessionManager

logger = logging.getLogger(__name__)

# -------------------------------------------------------------------------
# Rate limiting configuration
# Adjust these to control crawl speed:
#   CONSERVATIVE = ~500 parts/day   (safe, undetectable)
#   MODERATE     = ~1000 parts/day  (test on small batch first)
# -------------------------------------------------------------------------

# Delay between fetching individual pages within one part (seconds)
RATE_PAGE_MIN = 2.0
RATE_PAGE_MAX = 6.0

# Delay between parts (seconds) — this is the main throttle
RATE_PART_MIN = 30.0
RATE_PART_MAX = 90.0

# After every N parts, take a longer break (simulate user break)
LONG_BREAK_EVERY = 20
LONG_BREAK_MIN = 120.0  # 2 minutes
LONG_BREAK_MAX = 300.0  # 5 minutes

# Re-check session every N parts
SESSION_CHECK_EVERY = 50

# Max retry attempts before marking a job permanently failed
MAX_RETRIES = 3

# Portal URL templates
PORTAL_BASE = "https://evalue.internationaldelivers.com"
URL_TEMPLATES = {
    "PartDetail": (
        PORTAL_BASE
        + "/webipc/ipc/PartDetail?part_25_no={part_id}&fleetrite=&mtype=R&isLovesUser="
    ),
    "POL": (
        PORTAL_BASE
        + "/partsonline4/POL_ProductStockInq_IPC.aspx?ORDNO={part_id}"
    ),
    "CrossRef": (
        PORTAL_BASE
        + "/webipc/ipc/jsp/CR_Results.jsp?view_enhanced=true&rlt_typ_cd=all"
        "&isLovesUser=&part_25_no={part_id}"
    ),
    "Figures": (
        PORTAL_BASE
        + "/webipc/ipc/PartSearchFigures?part_25_no={part_id}"
    ),
}

OUTPUT_BASE = Path("data/raw-html")


# -------------------------------------------------------------------------
# Page fetcher
# -------------------------------------------------------------------------

async def fetch_page(page, url: str, page_type: str, timeout: int = 30000) -> str:
    """
    Navigate to URL and return full page HTML.
    Extracts content from ALL frames directly into a single massive HTML chunk
    to emulate 'View Source' or 'Save As' for complex framesets.
    """
    await page.goto(url, wait_until="networkidle", timeout=timeout)

    await asyncio.sleep(random.uniform(0.5, 1.5))

    if page_type == "CrossRef":
        try:
            # We must wait on the mainframe, but Playwright also searches in frames with wait_for_selector if we specify it?
            # Actually, let's just wait 2 seconds, which is usually enough for the tiny inner frame table to load.
            await asyncio.sleep(2.0)
        except Exception:
            pass

    html_chunks = []
    
    try:
        main_html = await page.main_frame.content()
        html_chunks.append(f"<!-- MAIN_FRAME_START url={page.url} -->\n{main_html}\n<!-- MAIN_FRAME_END -->")
    except Exception as e:
        logger.warning("Could not read main frame: %s", e)

    for i, frame in enumerate(page.frames):
        if frame == page.main_frame:
            continue
        try:
            frame_html = await frame.content()
            html_chunks.append(f"<!-- CHILD_FRAME_START index={i} name={frame.name} url={frame.url} -->\n{frame_html}\n<!-- CHILD_FRAME_END -->")
        except Exception as e:
            logger.debug("Could not read child frame %s: %s", getattr(frame, 'url', 'unknown'), e)

    return "\n\n".join(html_chunks)


async def fetch_via_search(page, part_id: str, search_link_text: str) -> str:
    """
    Navigate via the UI search box like a human.
    Finds the search input, types the part_id, clicks the link, and captures
    the popup window that spawns. Returns flattened HTML of the popup.
    """
    # 1. Ensure we are on the homepage
    if "index" not in page.url.lower():
        await page.goto(
            "https://evalue.internationaldelivers.com/webipc/ipc/jsp/index.jsp",
            wait_until="domcontentloaded", timeout=60000,
        )
        await asyncio.sleep(3.0)

    # 2. Find the localmenu frame (may take a moment for nested framesets)
    localmenu = None
    for attempt in range(10):
        for f in page.frames:
            if f.name == "localmenu":
                localmenu = f
                break
        if localmenu:
            break
        await asyncio.sleep(1.0)
            
    if not localmenu:
        logger.warning("Could not find localmenu frame. Refreshing page...")
        await page.reload(wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(3.0)
        for f in page.frames:
            if f.name == "localmenu":
                localmenu = f
                break

    if not localmenu:
        raise ValueError("localmenu frame completely missing from the page.")
        
    # 3. Fill the search box
    await localmenu.fill("input[name='search_input']", part_id)
    await asyncio.sleep(0.5)
    
    # 4. Click the target link and capture popup
    logger.debug("Clicking '%s' for part %s", search_link_text, part_id)
    async with page.context.expect_page(timeout=30000) as new_page_info:
        await localmenu.click(f"text='{search_link_text}'")
        
    popup = await new_page_info.value
    await popup.wait_for_load_state("networkidle")
    
    await asyncio.sleep(2.0)
    
    if search_link_text == "Cross Reference":
        try:
            await popup.wait_for_selector("table", timeout=5000)
        except Exception:
            pass
            
    # 5. Flatten all frames in the popup
    html_chunks = []
    try:
        main_html = await popup.main_frame.content()
        html_chunks.append(f"<!-- MAIN_FRAME_START url={popup.url} -->\n{main_html}\n<!-- MAIN_FRAME_END -->")
    except Exception as e:
        logger.warning("Could not read popup main frame: %s", e)

    for i, frame in enumerate(popup.frames):
        if frame == popup.main_frame:
            continue
        try:
            frame_html = await frame.content()
            html_chunks.append(f"<!-- CHILD_FRAME_START index={i} name={frame.name} url={frame.url} -->\n{frame_html}\n<!-- CHILD_FRAME_END -->")
        except Exception as e:
            logger.debug("Could not read popup child frame %s: %s", getattr(frame, 'url', 'unknown'), e)

    flattened_html = "\n\n".join(html_chunks)
    await popup.close()
    
    return flattened_html


async def fetch_part_frames(page, part_id: str, page_type: str) -> dict[str, str]:
    """
    Fetches the requested page type by simulating human search and flattens
    all internal frames into a single HTML file.
    Returns {filename: html_content}
    """
    results = {}

    if page_type == "PartDetail":
        html = await fetch_via_search(page, part_id, "Part Number")
        results["PartDetail.html"] = html

    elif page_type == "POL":
        url = URL_TEMPLATES[page_type].format(part_id=part_id)
        html = await fetch_page(page, url, page_type)
        results["POL.html"] = html

    elif page_type == "CrossRef":
        html = await fetch_via_search(page, part_id, "Cross Reference")
        results["CrossRef.html"] = html

    elif page_type == "Figures":
        html = await fetch_via_search(page, part_id, "Figure Number")
        results["PartSearchFigures.html"] = html

    return results


# -------------------------------------------------------------------------
# Single-part crawler
# -------------------------------------------------------------------------

async def crawl_part(session: SessionManager, part_id: str, page_types: list[str],
                     dry_run: bool = False) -> dict[str, str]:
    """
    Crawl all requested pages for one part.
    Returns {page_type: local_path} for successfully fetched pages.
    """
    out_dir = OUTPUT_BASE / part_id.lower()
    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True)

    page = await session.new_page()
    saved_paths: dict[str, str] = {}

    try:
        for i, page_type in enumerate(page_types):
            if i > 0:
                delay = random.uniform(RATE_PAGE_MIN, RATE_PAGE_MAX)
                logger.debug("  Page delay: %.1fs", delay)
                await asyncio.sleep(delay)

            try:
                files = await fetch_part_frames(page, part_id, page_type)
                if not dry_run:
                    for filename, html_content in files.items():
                        out_path = out_dir / filename
                        out_path.write_text(html_content, encoding="utf-8")
                        logger.debug("  Saved %s → %s", page_type, out_path)
                    if files:
                        saved_paths[page_type] = str(out_dir)
                else:
                    logger.info("  DRY RUN: would save %s for %s", page_type, part_id)
                    saved_paths[page_type] = str(out_dir)

            except Exception as e:
                logger.warning("  Failed %s/%s: %s", part_id, page_type, e)
                saved_paths[page_type] = ""  # signal failure for this page

    finally:
        await page.close()

    return saved_paths


# -------------------------------------------------------------------------
# Main crawl loop
# -------------------------------------------------------------------------

async def run_crawler(
    username: str,
    password: str,
    queue_db: str = "data/crawl_queue.sqlite",
    parts_filter: Optional[list] = None,
    dry_run: bool = False,
    limit: Optional[int] = None,
    interactive: bool = False,
) -> None:
    """Main async crawl loop. Reads from queue, crawls, updates queue."""
    from playwright.async_api import async_playwright

    qm = QueueManager(queue_db)

    # Reset any stuck in_progress jobs from previous run
    stuck = qm.reset_in_progress()
    if stuck:
        logger.info("Reset %d stuck in_progress jobs", stuck)

    stats = qm.stats()
    logger.info("Queue status: %s", stats)

    parts_crawled = 0
    session_checks_due = SESSION_CHECK_EVERY

    async with async_playwright() as playwright:
        async with SessionManager(
            playwright, 
            username, 
            password, 
            headless=not interactive
        ) as session:
            while True:
                if limit and parts_crawled >= limit:
                    logger.info("Reached --limit %d, stopping", limit)
                    break

                # Long break every N parts
                if parts_crawled > 0 and parts_crawled % LONG_BREAK_EVERY == 0:
                    break_time = random.uniform(LONG_BREAK_MIN, LONG_BREAK_MAX)
                    logger.info(
                        "Taking a %.0fs break after %d parts (simulating user break)",
                        break_time, parts_crawled,
                    )
                    await asyncio.sleep(break_time)

                # Periodic session check
                if parts_crawled >= session_checks_due:
                    ok = await session.ensure_session()
                    if not ok:
                        logger.error("Cannot maintain session — stopping")
                        break
                    session_checks_due += SESSION_CHECK_EVERY

                # Claim next job
                if parts_filter:
                    job = qm.claim_next_for_parts(parts_filter)
                else:
                    job = qm.claim_next()

                if job is None:
                    pending = qm.pending_count()
                    if pending == 0:
                        logger.info("Queue is empty — all done!")
                        break
                    logger.warning("No claimable job found (pending=%d)", pending)
                    await asyncio.sleep(10)
                    continue

                part_id = job["part_id"]
                page_type = job["page_type"]

                logger.info(
                    "[%d crawled] Fetching %s/%s (priority=%s, attempts=%s)",
                    parts_crawled, part_id, page_type,
                    job.get("priority"), job.get("attempts"),
                )

                try:
                    saved = await crawl_part(
                        session, part_id, [page_type], dry_run=dry_run
                    )
                    local_path = saved.get(page_type, "")

                    if local_path:
                        qm.complete(job["id"], local_path)
                        logger.info("  ✓ %s/%s → %s", part_id, page_type, local_path)
                    else:
                        qm.fail(job["id"], "fetch returned empty path")

                except Exception as e:
                    logger.error("  ✗ %s/%s: %s", part_id, page_type, e)
                    qm.fail(job["id"], str(e)[:500])
                    await asyncio.sleep(random.uniform(5, 15))  # error backoff
                    continue

                parts_crawled += 1

                # Part-level delay (between page_type jobs for different parts)
                # Note: jobs are queued by page_type, so same part's PartDetail
                # and POL will be separate queue entries. The part-level delay
                # prevents hammering the same part's pages in rapid succession.
                delay = random.uniform(RATE_PART_MIN, RATE_PART_MAX)
                logger.debug("Part delay: %.1fs", delay)
                await asyncio.sleep(delay)

    final_stats = qm.stats()
    logger.info("Crawl complete. Final stats: %s", final_stats)


# -------------------------------------------------------------------------
# CLI
# -------------------------------------------------------------------------

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%H:%M:%S",
    )

    parser = argparse.ArgumentParser(description="Navistar eValue Portal Crawler")
    parser.add_argument("--seed", action="store_true",
                        help="Seed queue from data/shopify_parts.json (first-time setup)")
    parser.add_argument("--run", action="store_true",
                        help="Start crawling from queue")
    parser.add_argument("--status", action="store_true",
                        help="Show queue status and exit")
    parser.add_argument("--parts", default=None,
                        help="Comma-separated part IDs to target (overrides queue)")
    parser.add_argument("--page-types", default="PartDetail,POL,CrossRef,Figures",
                        help="Comma-separated page types to crawl")
    parser.add_argument("--interactive", action="store_true",
                        help="Run crawler visibly in Chrome (headful) to bypass headless blocks")
    parser.add_argument("--dry-run", action="store_true",
                        help="Navigate but don't save files")
    parser.add_argument("--limit", type=int, default=None,
                        help="Stop after N page fetches")
    parser.add_argument("--queue-db", default="data/crawl_queue.sqlite",
                        help="SQLite queue database path")
    parser.add_argument("--shopify-json", default="data/shopify_parts.json",
                        help="Shopify parts JSON for --seed")
    args = parser.parse_args()

    qm = QueueManager(args.queue_db)

    if args.status:
        stats = qm.stats()
        print("\nCrawl Queue Status:")
        total = sum(stats.values())
        for status, count in sorted(stats.items()):
            bar = "█" * int(count / max(total, 1) * 40)
            print(f"  {status:<14} {count:>7,}  {bar}")
        print(f"  {'TOTAL':<14} {total:>7,}")
        return

    if args.seed:
        shopify_json = args.shopify_json
        if not Path(shopify_json).exists():
            print(f"ERROR: {shopify_json} not found. Run load_shopify_baseline.py first.")
            sys.exit(1)
        page_types = [p.strip() for p in args.page_types.split(",")]
        print(f"Seeding queue from {shopify_json} for page types: {page_types}")
        n = qm.seed_from_shopify_json(shopify_json, only_page_types=page_types)
        print(f"Inserted {n:,} new jobs")
        print("Queue stats:", qm.stats())
        return

    if args.run:
        username = os.environ.get("NAVISTAR_USER") or os.environ.get("USER_NAME")
        password = os.environ.get("NAVISTAR_PASS") or os.environ.get("PASSWORD")

        if not username or not password:
            print(
                "ERROR: Set NAVISTAR_USER and NAVISTAR_PASS (or USER_NAME and PASSWORD) environment variables.\n"
                "  export NAVISTAR_USER='your_username'\n"
                "  export NAVISTAR_PASS='your_password'",
                file=sys.stderr,
            )
            sys.exit(1)

        parts_filter = None
        if args.parts:
            parts_filter = [p.strip().upper() for p in args.parts.split(",")]
            page_types = [p.strip() for p in args.page_types.split(",")]
            print(f"Targeted crawl: {parts_filter} | pages: {page_types}")
            # Seed targeted parts into queue
            qm.seed_from_list(parts_filter, page_types=page_types, priority=0)

        asyncio.run(run_crawler(
            username=username,
            password=password,
            queue_db=args.queue_db,
            parts_filter=parts_filter,
            dry_run=args.dry_run,
            limit=args.limit,
            interactive=args.interactive,
        ))
        return

    parser.print_help()


if __name__ == "__main__":
    main()
