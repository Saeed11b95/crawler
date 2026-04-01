# Navistar Parts Catalog — Agentic Data Warehouse

An automated pipeline for extracting, parsing, and warehousing Navistar OEM spare parts data from the [eValue Parts Catalog Online (PCO)](https://evalue.internationaldelivers.com/webipc/ipc/jsp/index.jsp) portal into a structured BigQuery data warehouse.

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                    Navistar eValue Portal                │
│         (MS Azure AD SSO + MFA, frameset UI)            │
└──────────────────────┬──────────────────────────────────┘
                       │  Playwright (headed Chrome)
                       ▼
┌──────────────────────────────────────────────────────────┐
│  Crawler Agent                                           │
│  ├── session_manager.py   — Login, MFA, cookie persist   │
│  ├── navistar_crawler.py  — Search-box nav + popup cap   │
│  ├── chassis_crawler.py   — VIN / chassis BOM extraction │
│  └── queue_manager.py     — SQLite job queue + retries   │
│                                                          │
│  Output: data/raw-html/<part_id>/*.html                  │
└──────────────────────┬──────────────────────────────────┘
                       │  BeautifulSoup
                       ▼
┌──────────────────────────────────────────────────────────┐
│  Parser Agent                                            │
│  ├── html_parser.py       — Part specs, pricing, xrefs   │
│  └── chassis_parser.py    — Vehicle build, BOMs, VINs    │
│                                                          │
│  Output: data/parsed/<part_id>.json                      │
└──────────────────────┬──────────────────────────────────┘
                       │  BigQuery Client
                       ▼
┌──────────────────────────────────────────────────────────┐
│  Data Warehouse (BigQuery)                               │
│  └── warehouse/schema.sql — parts_master, cross_refs,    │
│                             fitment, chassis, etc.       │
└──────────────────────────────────────────────────────────┘
```

---

## Quick Start

### 1. Install Dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Configure Credentials

Create a `.env` file at the project root:

```env
USER_NAME=your_username@navistar.com
PASSWORD=your_password
```

### 3. Save a Login Session

The portal uses MS Azure AD SSO with MFA. Run this once to authenticate manually and save cookies:

```bash
python scripts/save_session.py
```

A Chrome window will open with credentials pre-filled. Complete the login/MFA, and the session will be saved automatically to `data/navistar_session.json`.

### 4. Crawl Parts

```bash
# Crawl a single part (interactive mode — visible browser):
python agents/crawler/navistar_crawler.py --run --limit 4 --parts ZBL8203954 --interactive

# Crawl multiple parts:
python agents/crawler/navistar_crawler.py --run --limit 8 --parts ZBL8203954,ZBL8500633 --interactive

# Headless mode (requires a valid saved session):
python agents/crawler/navistar_crawler.py --run --limit 4 --parts ZBL8203954

# Dry run (navigate but don't save files):
python agents/crawler/navistar_crawler.py --run --dry-run --limit 4 --parts ZBL8203954 --interactive

# Seed the queue from the full Shopify catalog:
python agents/crawler/navistar_crawler.py --seed

# Check queue status:
python agents/crawler/navistar_crawler.py --status
```

### 5. Parse HTML to JSON

```bash
python agents/parser/html_parser.py
```

---

## Project Structure

```
part-catalog-1/
├── agents/
│   ├── crawler/
│   │   ├── navistar_crawler.py   # Main parts crawler (search-box + popup capture)
│   │   ├── chassis_crawler.py    # Chassis/VIN BOM crawler
│   │   ├── session_manager.py    # Auth, MFA, cookie persistence
│   │   └── queue_manager.py      # SQLite job queue with retry logic
│   ├── parser/
│   │   ├── html_parser.py        # Extract specs, pricing, cross-refs from HTML
│   │   └── chassis_parser.py     # Extract VIN, build info, BOMs
│   ├── research/                 # (Planned) LLM-powered fitment research
│   └── standards/                # (Planned) VMRS code mapping
├── scripts/
│   ├── save_session.py           # Interactive login session saver
│   ├── load_shopify_baseline.py  # Merge Shopify catalog with parsed data
│   ├── import_cookies.py         # Import cookies from browser exports
│   └── parse_existing_198.py     # Batch parse existing HTML files
├── warehouse/
│   └── schema.sql                # BigQuery schema definition
├── data/                         # (gitignored) Runtime data
│   ├── raw-html/                 # Downloaded portal HTML
│   ├── parsed/                   # Extracted JSON
│   ├── navistar_session.json     # Saved auth cookies
│   └── crawl_queue.sqlite        # Job queue database
├── requirements.txt
├── .env                          # Credentials (gitignored)
└── README.md
```

---

## How the Crawler Works

The Navistar portal is built with deeply nested `<frameset>` layouts from the early 2000s. Clicking a search link opens results in a **new popup window**, not within the page.

The crawler handles this by:
1. **Authenticating** via MS Azure AD SSO (interactive login with MFA support)
2. **Navigating** to `index.jsp` and locating the search box inside the nested `localmenu` iframe
3. **Typing** the part number and clicking the search link (Part Number, Cross Reference, etc.)
4. **Intercepting** the popup window via Playwright's `expect_page()` API
5. **Flattening** all frames/iframes in the popup into a single HTML document
6. **Saving** the complete HTML with full content to `data/raw-html/<part_id>/`

### Page Types

| Type | Link Clicked | Description |
|------|-------------|-------------|
| `PartDetail` | Part Number | Part specs, description, dealer net pricing |
| `CrossRef` | Cross Reference | Supersession chain, alternate part numbers |
| `POL` | *(direct URL)* | Product stock inquiry, availability |
| `Figures` | Figure Number | Assembly diagrams and figure references |

### Rate Limiting

The crawler uses conservative human-like delays:
- **2–6s** between pages within a part
- **30–120s** between different parts
- Exponential backoff on errors (max 3 retries)

---

## License

Internal use only — PyFlowLabs.
