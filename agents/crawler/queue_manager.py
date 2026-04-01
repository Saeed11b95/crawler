"""
SQLite-backed job queue for the Navistar crawler.
Simple, persistent, crash-safe — no Redis dependency for POC.

Queue states: pending → in_progress → done | failed | skipped

Usage:
    qm = QueueManager("data/crawl_queue.sqlite")
    qm.seed_from_shopify_json("data/shopify_parts.json", priority="price_desc")
    job = qm.claim_next()
    qm.complete(job["id"])
"""

import sqlite3
import json
import time
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

PAGE_TYPES = ["PartDetail", "POL", "CrossRef", "Figures"]

CREATE_QUEUE = """
CREATE TABLE IF NOT EXISTS crawl_queue (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    part_id         TEXT NOT NULL,
    oem_source      TEXT NOT NULL DEFAULT 'navistar',
    page_type       TEXT NOT NULL,      -- PartDetail | POL | CrossRef | Figures
    priority        INTEGER DEFAULT 100,-- lower = higher priority
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending|in_progress|done|failed|skipped
    attempts        INTEGER DEFAULT 0,
    last_attempt_at TEXT,
    error           TEXT,
    local_path      TEXT,               -- where the HTML was saved
    enqueued_at     TEXT NOT NULL,
    completed_at    TEXT
);
"""

CREATE_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_queue_status_priority ON crawl_queue(status, priority, id);",
    "CREATE INDEX IF NOT EXISTS idx_queue_part_id ON crawl_queue(part_id);",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_queue_part_page ON crawl_queue(part_id, page_type);",
]


class QueueManager:
    def __init__(self, db_path: str = "data/crawl_queue.sqlite"):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(CREATE_QUEUE)
            for idx in CREATE_INDEXES:
                conn.execute(idx)

    def seed_from_shopify_json(
        self,
        shopify_json: str,
        priority_field: str = "shopify_price",
        only_page_types: Optional[list] = None,
        skip_existing: bool = True,
    ) -> int:
        """
        Load all part_ids from shopify_parts.json into the queue.
        Higher-priced parts get higher crawl priority (crawled first).

        Returns number of new jobs enqueued.
        """
        page_types = only_page_types or PAGE_TYPES
        with open(shopify_json, encoding="utf-8") as f:
            parts = json.load(f)

        # Sort by price descending (high-value parts first)
        parts.sort(key=lambda p: p.get(priority_field) or 0, reverse=True)

        now = _now()
        inserted = 0
        with self._conn() as conn:
            for priority_rank, part in enumerate(parts):
                part_id = part.get("part_id")
                if not part_id:
                    continue
                for page_type in page_types:
                    try:
                        conn.execute(
                            """INSERT OR IGNORE INTO crawl_queue
                               (part_id, page_type, priority, status, enqueued_at)
                               VALUES (?, ?, ?, 'pending', ?)""",
                            (part_id, page_type, priority_rank, now),
                        )
                        inserted += conn.execute("SELECT changes()").fetchone()[0]
                    except sqlite3.IntegrityError:
                        pass  # already exists

        logger.info("Seeded %d new jobs into queue", inserted)
        return inserted

    def seed_from_list(
        self,
        part_ids: list[str],
        page_types: Optional[list] = None,
        priority: int = 100,
    ) -> int:
        """Enqueue specific part_ids (useful for re-crawls or targeted updates)."""
        page_types = page_types or PAGE_TYPES
        now = _now()
        inserted = 0
        with self._conn() as conn:
            for part_id in part_ids:
                for page_type in page_types:
                    conn.execute(
                        """INSERT OR IGNORE INTO crawl_queue
                           (part_id, page_type, priority, status, enqueued_at)
                           VALUES (?, ?, ?, 'pending', ?)""",
                        (part_id.upper(), page_type, priority, now),
                    )
                    inserted += conn.execute("SELECT changes()").fetchone()[0]
        return inserted

    def claim_next_for_parts(self, part_ids: list[str], oem_source: str = "navistar") -> Optional[dict]:
        """Claim the next pending job restricted to the given part_ids list."""
        placeholders = ",".join("?" * len(part_ids))
        upper_ids = [p.upper() for p in part_ids]
        with self._conn() as conn:
            row = conn.execute(
                f"""SELECT id, part_id, page_type, priority, attempts
                    FROM crawl_queue
                    WHERE status = 'pending' AND oem_source = ?
                      AND part_id IN ({placeholders})
                    ORDER BY priority ASC, id ASC
                    LIMIT 1""",
                (oem_source, *upper_ids),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """UPDATE crawl_queue
                   SET status = 'in_progress', attempts = attempts + 1,
                       last_attempt_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (_now(), row["id"]),
            )
            return dict(row)

    def claim_next(self, oem_source: str = "navistar") -> Optional[dict]:
        """
        Atomically claim the next pending job.
        Returns job dict or None if queue is empty.
        """
        with self._conn() as conn:
            # Find next pending job
            row = conn.execute(
                """SELECT id, part_id, page_type, priority, attempts
                   FROM crawl_queue
                   WHERE status = 'pending' AND oem_source = ?
                   ORDER BY priority ASC, id ASC
                   LIMIT 1""",
                (oem_source,),
            ).fetchone()

            if not row:
                return None

            # Mark in_progress atomically
            conn.execute(
                """UPDATE crawl_queue
                   SET status = 'in_progress', attempts = attempts + 1,
                       last_attempt_at = ?
                   WHERE id = ? AND status = 'pending'""",
                (_now(), row["id"]),
            )
            return dict(row)

    def complete(self, job_id: int, local_path: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE crawl_queue SET status='done', local_path=?, completed_at=? WHERE id=?",
                (local_path, _now(), job_id),
            )

    def fail(self, job_id: int, error: str, retry: bool = True) -> None:
        """Mark job failed. If retry=True and attempts < 3, reset to pending."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT attempts FROM crawl_queue WHERE id=?", (job_id,)
            ).fetchone()
            if row and retry and row["attempts"] < 3:
                conn.execute(
                    "UPDATE crawl_queue SET status='pending', error=? WHERE id=?",
                    (error[:500], job_id),
                )
            else:
                conn.execute(
                    "UPDATE crawl_queue SET status='failed', error=? WHERE id=?",
                    (error[:500], job_id),
                )

    def skip(self, job_id: int, reason: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE crawl_queue SET status='skipped', error=? WHERE id=?",
                (reason, job_id),
            )

    def reset_in_progress(self) -> int:
        """Reset stuck in_progress jobs to pending (e.g., after crash)."""
        with self._conn() as conn:
            conn.execute(
                "UPDATE crawl_queue SET status='pending' WHERE status='in_progress'"
            )
            return conn.execute("SELECT changes()").fetchone()[0]

    def stats(self) -> dict:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) as cnt FROM crawl_queue GROUP BY status"
            ).fetchall()
        return {r["status"]: r["cnt"] for r in rows}

    def pending_count(self) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM crawl_queue WHERE status='pending'"
            ).fetchone()[0]

    def failed_part_ids(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT part_id FROM crawl_queue WHERE status='failed'"
            ).fetchall()
        return [r["part_id"] for r in rows]


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
