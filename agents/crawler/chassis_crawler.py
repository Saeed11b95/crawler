#!/usr/bin/env python3
"""
Chassis Crawler Agent — Phase 1.5

Scrapes VIN-level fitment data from the Navistar Chassis Search portal:

  1. ChassisHeader   — Line Set Ticket: model, build date, engine, unit codes
  2. chassisPartsExcel — Excel export with ALL parts for a VIN in one request

Also discovers new VINs via:
  - Model Search enumeration (MS_Results.jsp?mdl_fmly_cd=<CODE>)
  - chass_id sequential range walking (chass_id=91018 → enumerate neighbors)

Saves to: data/raw-chassis/<chassis_number>/
  ChassisHeader.html
  <chassis_number>_parts.xlsx

Usage:
    # Scrape specific chassis numbers:
    python agents/crawler/chassis_crawler.py --run --chassis 1J010087,2K015222

    # Discover chassis from model family codes:
    python agents/crawler/chassis_crawler.py --discover --models 5600,9900,4300

    # Walk chass_id range to discover chassis:
    python agents/crawler/chassis_crawler.py --discover --id-range 90000-92000

    # Show queue status:
    python agents/crawler/chassis_crawler.py --status

    # Dry-run (fetch but don't save):
    python agents/crawler/chassis_crawler.py --run --dry-run --limit 3

Configuration:
    NAVISTAR_USER / NAVISTAR_PASS environment variables (or .env file)
"""

import argparse
import asyncio
import json
import logging
import os
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from agents.crawler.session_manager import SessionManager

logger = logging.getLogger(__name__)

# -------------------------------------------------------------------------
# Rate limits — conservative, human-like
# -------------------------------------------------------------------------
RATE_PAGE_MIN = 3.0    # seconds between pages for the same chassis
RATE_PAGE_MAX = 8.0
RATE_CHASSIS_MIN = 45.0   # seconds between chassis
RATE_CHASSIS_MAX = 120.0
LONG_BREAK_EVERY = 15    # chassis count before long break
LONG_BREAK_MIN = 120.0
LONG_BREAK_MAX = 300.0
SESSION_CHECK_EVERY = 30  # chassis count between session validity checks

PORTAL_BASE = "https://evalue.internationaldelivers.com/webipc/ipc"

# -------------------------------------------------------------------------
# Chassis Job Queue (SQLite)
# -------------------------------------------------------------------------

class ChassisQueue:
    """Lightweight SQLite queue for chassis crawl jobs."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS chassis_queue (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    chassis_number  TEXT NOT NULL,
                    chass_id        TEXT,
                    source          TEXT,        -- 'manual' | 'model_search' | 'id_range'
                    status          TEXT NOT NULL DEFAULT 'pending',
                    attempts        INTEGER NOT NULL DEFAULT 0,
                    last_attempt_at REAL,
                    error           TEXT,
                    local_dir       TEXT,
                    enqueued_at     REAL NOT NULL DEFAULT (unixepoch()),
                    completed_at    REAL,
                    UNIQUE (chassis_number)
                )
            """)

    def enqueue(self, chassis_number: str, chass_id: str = None, source: str = "manual"):
        chassis_number = chassis_number.strip().upper()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO chassis_queue (chassis_number, chass_id, source) "
                "VALUES (?, ?, ?)",
                (chassis_number, chass_id, source)
            )

    def enqueue_many(self, items: list[dict]):
        """items: list of {chassis_number, chass_id, source}"""
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO chassis_queue (chassis_number, chass_id, source) "
                "VALUES (:chassis_number, :chass_id, :source)",
                items
            )

    def claim_next(self) -> Optional[sqlite3.Row]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM chassis_queue WHERE status='pending' "
                "ORDER BY id LIMIT 1"
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE chassis_queue SET status='in_progress', attempts=attempts+1, "
                "last_attempt_at=unixepoch() WHERE id=?",
                (row["id"],)
            )
            return row

    def complete(self, chassis_number: str, local_dir: str):
        with self._conn() as conn:
            conn.execute(
                "UPDATE chassis_queue SET status='done', completed_at=unixepoch(), "
                "local_dir=? WHERE chassis_number=?",
                (local_dir, chassis_number.upper())
            )

    def fail(self, chassis_number: str, error: str, max_retries: int = 3):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT attempts FROM chassis_queue WHERE chassis_number=?",
                (chassis_number.upper(),)
            ).fetchone()
            if row and row["attempts"] >= max_retries:
                conn.execute(
                    "UPDATE chassis_queue SET status='failed', error=? "
                    "WHERE chassis_number=?",
                    (error, chassis_number.upper())
                )
            else:
                conn.execute(
                    "UPDATE chassis_queue SET status='pending', error=? "
                    "WHERE chassis_number=?",
                    (error, chassis_number.upper())
                )

    def stats(self) -> dict:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM chassis_queue GROUP BY status"
            ).fetchall()
            return {r["status"]: r["cnt"] for r in rows}

    def already_done(self, chassis_number: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM chassis_queue WHERE chassis_number=? AND status='done'",
                (chassis_number.upper(),)
            ).fetchone()
            return row is not None


# -------------------------------------------------------------------------
# Chassis Crawler
# -------------------------------------------------------------------------

class ChassisCrawler:
    def __init__(
        self,
        session_manager,
        queue: ChassisQueue,
        output_dir: Path,
        dry_run: bool = False,
    ):
        self.session = session_manager
        self.queue = queue
        self.output_dir = output_dir
        self.dry_run = dry_run
        self._chassis_count = 0
        self._page = None  # persistent page, created lazily

    async def _get_page(self):
        if self._page is None:
            self._page = await self.session.new_page()
        return self._page

    # ── Core fetch methods ────────────────────────────────────────────────

    async def fetch_chassis_header(self, chassis_number: str, chass_id: str = None) -> Optional[str]:
        """Fetch ChassisHeader HTML for a chassis. Returns HTML string or None."""
        page = await self._get_page()
        params = f"veh_chass_no={chassis_number}"
        if chass_id:
            params += f"&chass_id={chass_id}"
        url = f"{PORTAL_BASE}/ChassisHeader?{params}&unit_grp_cd=none"

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await _human_delay(1.5, 3.0)

            # Check for error indicators
            content = await page.content()
            if "no chassis found" in content.lower() or "invalid chassis" in content.lower():
                logger.warning("Chassis %s not found on portal", chassis_number)
                return None
            if len(content) < 500:
                logger.warning("Suspiciously short response for chassis %s (%d bytes)",
                               chassis_number, len(content))
                return None
            return content
        except Exception as e:
            logger.error("Error fetching ChassisHeader for %s: %s", chassis_number, e)
            return None

    async def fetch_chassis_excel(self, chassis_number: str) -> Optional[bytes]:
        """Download chassisPartsExcel for a chassis. Returns bytes or None."""
        page = await self._get_page()
        url = f"{PORTAL_BASE}/chassisPartsExcel?veh_chass_no={chassis_number}"

        try:
            # Use response interception to capture the binary download
            async with page.expect_download(timeout=60000) as download_info:
                await page.evaluate(f"""
                    (() => {{
                        const a = document.createElement('a');
                        a.href = '{url}';
                        a.click();
                    }})()
                """)
            download = await download_info.value
            content = await download.read_all_bytes()
            await _human_delay(2.0, 4.0)
            return content
        except Exception:
            # Fallback: direct navigation (some portal configs return inline)
            try:
                response = await page.request.get(url, timeout=60000)
                if response.ok:
                    content = await response.body()
                    await _human_delay(2.0, 4.0)
                    return content
                logger.warning("Excel download failed for %s: HTTP %d",
                               chassis_number, response.status)
                return None
            except Exception as e2:
                logger.error("Error fetching Excel for %s: %s", chassis_number, e2)
                return None

    # ── Main crawl loop ───────────────────────────────────────────────────

    async def crawl_chassis(self, chassis_number: str, chass_id: str = None) -> bool:
        """Fetch and save all data for one chassis. Returns True on success."""
        chassis_dir = self.output_dir / chassis_number.upper()

        # Skip if already fully crawled
        header_path = chassis_dir / "ChassisHeader.html"
        excel_path = chassis_dir / f"{chassis_number.upper()}_parts.xlsx"
        if header_path.exists() and excel_path.exists():
            logger.info("[%s] Already crawled — skipping", chassis_number)
            return True

        logger.info("[%s] Crawling chassis (chass_id=%s)", chassis_number, chass_id)

        # Fetch ChassisHeader
        header_html = await self.fetch_chassis_header(chassis_number, chass_id)
        if not header_html:
            return False

        await _human_delay(RATE_PAGE_MIN, RATE_PAGE_MAX)

        # Fetch Excel parts export
        excel_bytes = await self.fetch_chassis_excel(chassis_number)

        if self.dry_run:
            logger.info("[%s] DRY-RUN: would save %d bytes header, %s excel",
                        chassis_number, len(header_html),
                        f"{len(excel_bytes)} bytes" if excel_bytes else "None")
            return True

        # Save artifacts
        chassis_dir.mkdir(parents=True, exist_ok=True)

        header_path.write_text(header_html, encoding="utf-8")
        logger.info("[%s] Saved ChassisHeader.html (%d bytes)", chassis_number, len(header_html))

        if excel_bytes:
            excel_path.write_bytes(excel_bytes)
            logger.info("[%s] Saved %s (%d bytes)", chassis_number, excel_path.name, len(excel_bytes))
        else:
            logger.warning("[%s] Excel download failed — header only", chassis_number)

        return True

    async def run(self, limit: int = None):
        """Process chassis jobs from the queue."""
        await self._get_page()   # create persistent page after session is ready
        processed = 0

        while True:
            if limit and processed >= limit:
                logger.info("Reached limit of %d chassis", limit)
                break

            job = self.queue.claim_next()
            if not job:
                logger.info("Queue empty — done")
                break

            chassis_number = job["chassis_number"]
            chass_id = job["chass_id"]

            # Periodic long break
            if self._chassis_count > 0 and self._chassis_count % LONG_BREAK_EVERY == 0:
                break_time = random.uniform(LONG_BREAK_MIN, LONG_BREAK_MAX)
                logger.info("Taking long break: %.0fs after %d chassis",
                            break_time, self._chassis_count)
                await asyncio.sleep(break_time)

            # Periodic session check
            if self._chassis_count % SESSION_CHECK_EVERY == 0 and self._chassis_count > 0:
                await self.session.ensure_session()

            try:
                success = await self.crawl_chassis(chassis_number, chass_id)
                if success:
                    local_dir = str(self.output_dir / chassis_number.upper())
                    self.queue.complete(chassis_number, local_dir)
                    processed += 1
                    self._chassis_count += 1
                else:
                    self.queue.fail(chassis_number, "Fetch returned None")
            except Exception as e:
                logger.error("[%s] Unexpected error: %s", chassis_number, e)
                self.queue.fail(chassis_number, str(e))

            # Rate limit between chassis
            if job:
                delay = random.uniform(RATE_CHASSIS_MIN, RATE_CHASSIS_MAX)
                logger.info("Sleeping %.0fs before next chassis...", delay)
                await asyncio.sleep(delay)

        logger.info("Crawl complete. Processed %d chassis this session.", processed)

    # ── VIN Discovery methods ─────────────────────────────────────────────

    async def discover_from_model_search(self, model_family_codes: list[str]) -> int:
        """Scrape MS_Results to get chassis numbers for each model family.

        Returns count of newly enqueued chassis.
        """
        await self._get_page()
        total_new = 0

        for mfc in model_family_codes:
            logger.info("Discovering chassis for model family: %s", mfc)
            try:
                new = await self._scrape_model_search(mfc)
                total_new += new
                await _human_delay(5.0, 15.0)
            except Exception as e:
                logger.error("Error in model search for %s: %s", mfc, e)

        logger.info("Discovery complete: %d new chassis enqueued", total_new)
        return total_new

    async def _scrape_model_search(self, model_family_code: str) -> int:
        """Scrape one model family's chassis list from the portal."""
        page = await self._get_page()
        url = (f"{PORTAL_BASE}/jsp/MS_Results.jsp?"
               f"mdl_fmly_cd={model_family_code}&unit_grp_cd=01&year=all&mtype=R")

        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await _human_delay(2.0, 4.0)
        content = await page.content()

        # Parse chassis numbers from the model search results table
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(content, "lxml")

        items = []
        # Portal typically shows chassis as links with pattern chassis_no=XXXXXXXX
        for link in soup.find_all("a", href=re.compile(r"chassis_no=")):
            href = link.get("href", "")
            m = re.search(r"chassis_no=([A-Z0-9]+)", href, re.IGNORECASE)
            chass_m = re.search(r"chass_id=(\d+)", href)
            if m:
                cn = m.group(1).upper()
                cid = chass_m.group(1) if chass_m else None
                if not self.queue.already_done(cn):
                    items.append({
                        "chassis_number": cn,
                        "chass_id": cid,
                        "source": "model_search",
                    })

        if items:
            self.queue.enqueue_many(items)
            logger.info("  Model %s: found %d chassis", model_family_code, len(items))

        # Handle pagination if present
        next_link = soup.find("a", string=re.compile(r"next|>", re.IGNORECASE))
        if next_link and next_link.get("href"):
            await _human_delay(3.0, 7.0)
            await page.goto(next_link["href"], wait_until="domcontentloaded", timeout=30000)
            await _human_delay(2.0, 4.0)
            more_content = await page.content()
            more_soup = BeautifulSoup(more_content, "lxml")
            more_items = []
            for link in more_soup.find_all("a", href=re.compile(r"chassis_no=")):
                href = link.get("href", "")
                m = re.search(r"chassis_no=([A-Z0-9]+)", href, re.IGNORECASE)
                chass_m = re.search(r"chass_id=(\d+)", href)
                if m:
                    cn = m.group(1).upper()
                    cid = chass_m.group(1) if chass_m else None
                    if not self.queue.already_done(cn):
                        more_items.append({
                            "chassis_number": cn,
                            "chass_id": cid,
                            "source": "model_search",
                        })
            if more_items:
                self.queue.enqueue_many(more_items)
                items.extend(more_items)

        return len(items)

    async def discover_from_id_range(self, start: int, end: int) -> int:
        """Walk a chass_id range to discover valid chassis.

        For each ID, fetches ChassisHeader and checks if it returns valid data.
        Enqueues valid chassis into the queue.
        """
        page = await self._get_page()
        new_count = 0

        for chass_id in range(start, end + 1):
            # Build a probe URL — we don't know chassis_number yet
            url = f"{PORTAL_BASE}/ChassisHeader?chass_id={chass_id}&unit_grp_cd=none"
            try:
                response = await page.request.get(url, timeout=20000)
                if not response.ok:
                    logger.debug("chass_id=%d → HTTP %d", chass_id, response.status)
                    await _human_delay(1.0, 2.0)
                    continue

                html = await response.text()
                if len(html) < 500 or "no chassis found" in html.lower():
                    logger.debug("chass_id=%d → empty/invalid", chass_id)
                    await _human_delay(1.0, 2.0)
                    continue

                # Extract chassis_number from the VIN cell
                m_vin = re.search(r"veh_chass_no[=&]([A-Z0-9]{8})", html)
                m_input = re.search(r'name="veh_chass_no"\s+value="([A-Z0-9]+)"', html)
                chassis_number = None
                if m_input:
                    chassis_number = m_input.group(1).upper()
                elif m_vin:
                    chassis_number = m_vin.group(1).upper()

                if not chassis_number:
                    # Try the VIN table cell pattern
                    from bs4 import BeautifulSoup
                    soup = BeautifulSoup(html, "lxml")
                    form = soup.find("input", {"name": "veh_chass_no"})
                    if form:
                        chassis_number = form.get("value", "").strip().upper()

                if chassis_number and not self.queue.already_done(chassis_number):
                    self.queue.enqueue(chassis_number, chass_id=str(chass_id), source="id_range")
                    new_count += 1
                    logger.info("chass_id=%d → chassis %s (queued)", chass_id, chassis_number)

                await _human_delay(2.0, 5.0)

            except Exception as e:
                logger.debug("chass_id=%d → error: %s", chass_id, e)
                await _human_delay(1.0, 3.0)
                continue

            # Long break every 50 probes
            if (chass_id - start) > 0 and (chass_id - start) % 50 == 0:
                break_time = random.uniform(30.0, 90.0)
                logger.info("ID range probe: %d/%d done, sleeping %.0fs",
                            chass_id - start, end - start, break_time)
                await asyncio.sleep(break_time)

        logger.info("ID range walk done: %d new chassis discovered", new_count)
        return new_count


# -------------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------------

async def _human_delay(min_s: float, max_s: float):
    await asyncio.sleep(random.uniform(min_s, max_s))


def _parse_id_range(range_str: str) -> tuple[int, int]:
    """Parse '90000-92000' → (90000, 92000)."""
    parts = range_str.strip().split("-")
    if len(parts) != 2:
        raise ValueError(f"Invalid range format: {range_str!r} (expected 'start-end')")
    return int(parts[0]), int(parts[1])


def _setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


# -------------------------------------------------------------------------
# CLI
# -------------------------------------------------------------------------

async def async_main(args):
    from dotenv import load_dotenv
    from playwright.async_api import async_playwright
    load_dotenv()

    # Accept both USER_NAME/PASSWORD (.env style) and NAVISTAR_USER/NAVISTAR_PASS
    username = (os.environ.get("NAVISTAR_USER") or
                os.environ.get("USER_NAME"))
    password = (os.environ.get("NAVISTAR_PASS") or
                os.environ.get("PASSWORD"))
    if not username or not password:
        logger.error("Set NAVISTAR_USER/NAVISTAR_PASS (or USER_NAME/PASSWORD) env vars")
        sys.exit(1)

    base_dir = Path(__file__).resolve().parent.parent.parent
    output_dir = base_dir / "data" / "raw-chassis"
    output_dir.mkdir(parents=True, exist_ok=True)

    db_path = base_dir / "data" / "chassis_queue.sqlite"
    queue = ChassisQueue(db_path)

    if args.status:
        stats = queue.stats()
        print(json.dumps(stats, indent=2))
        return

    try:
        async with async_playwright() as playwright:
            async with SessionManager(playwright, username, password) as session:
                crawler = ChassisCrawler(
                    session_manager=session,
                    queue=queue,
                    output_dir=output_dir,
                    dry_run=args.dry_run,
                )

                if args.chassis:
                    chassis_list = [c.strip().upper() for c in args.chassis.split(",")]
                    for cn in chassis_list:
                        queue.enqueue(cn, source="manual")
                    logger.info("Enqueued %d chassis numbers", len(chassis_list))

                if args.discover:
                    if args.models:
                        codes = [m.strip() for m in args.models.split(",")]
                        await crawler.discover_from_model_search(codes)
                    if args.id_range:
                        start, end = _parse_id_range(args.id_range)
                        await crawler.discover_from_id_range(start, end)

                if args.run or args.chassis:
                    await crawler.run(limit=args.limit)

    except KeyboardInterrupt:
        logger.info("Interrupted by user")


def main():
    _setup_logging()
    parser = argparse.ArgumentParser(description="Navistar Chassis Crawler")
    parser.add_argument("--run", action="store_true",
                        help="Process chassis jobs from the queue")
    parser.add_argument("--chassis", type=str,
                        help="Comma-separated chassis numbers to enqueue and crawl")
    parser.add_argument("--discover", action="store_true",
                        help="Discover new chassis numbers (use with --models or --id-range)")
    parser.add_argument("--models", type=str,
                        help="Comma-separated model family codes for discovery (e.g. 5600,9900)")
    parser.add_argument("--id-range", type=str,
                        help="chass_id range to walk for discovery (e.g. 90000-92000)")
    parser.add_argument("--status", action="store_true",
                        help="Show queue statistics")
    parser.add_argument("--dry-run", action="store_true",
                        help="Fetch but do not save files")
    parser.add_argument("--limit", type=int, default=None,
                        help="Maximum chassis to process in this run")
    args = parser.parse_args()

    if not any([args.run, args.chassis, args.discover, args.status]):
        parser.print_help()
        sys.exit(1)

    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
