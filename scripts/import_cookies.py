#!/usr/bin/env python3
"""
Import cookies from Cookie-Editor browser extension export.

Usage:
    python scripts/import_cookies.py

When prompted, paste the JSON copied from Cookie-Editor and press Enter twice.
"""

import json
import sys
import time
from pathlib import Path

COOKIE_FILE = Path("data/navistar_session.json")


def main():
    print("Paste the Cookie-Editor JSON export below.")
    print("Press Enter twice when done:")
    print()

    lines = []
    while True:
        try:
            line = input()
            if line == "" and lines and lines[-1] == "":
                break
            lines.append(line)
        except EOFError:
            break

    raw = "\n".join(lines).strip()
    if not raw:
        print("ERROR: No input provided")
        sys.exit(1)

    try:
        cookies_raw = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"ERROR: Invalid JSON — {e}")
        sys.exit(1)

    # Cookie-Editor exports as a list of cookie objects.
    # Playwright expects: name, value, domain, path, secure, httpOnly, sameSite
    # Cookie-Editor fields: name, value, domain, path, secure, httpOnly, sameSite, expirationDate
    playwright_cookies = []
    for c in cookies_raw:
        pc = {
            "name": c.get("name", ""),
            "value": c.get("value", ""),
            "domain": c.get("domain", ""),
            "path": c.get("path", "/"),
            "secure": c.get("secure", False),
            "httpOnly": c.get("httpOnly", False),
        }
        # sameSite: Playwright expects "Strict" | "Lax" | "None"
        same_site = c.get("sameSite") or "Lax"
        if same_site.lower() == "no_restriction":
            same_site = "None"
        elif same_site.lower() == "lax":
            same_site = "Lax"
        elif same_site.lower() == "strict":
            same_site = "Strict"
        else:
            same_site = "Lax"
        pc["sameSite"] = same_site

        # expirationDate → expires (unix timestamp float)
        if "expirationDate" in c:
            pc["expires"] = float(c["expirationDate"])

        playwright_cookies.append(pc)

    COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
    COOKIE_FILE.write_text(
        json.dumps({"cookies": playwright_cookies, "saved_at": time.time()}, indent=2)
    )

    print(f"\nSaved {len(playwright_cookies)} cookies to {COOKIE_FILE}")

    # Quick sanity check — look for the IBM session cookie
    names = [c["name"] for c in playwright_cookies]
    important = [n for n in names if any(k in n.lower() for k in ["pdwsession", "jsession", "ltpa", "iam", "webseal"])]
    if important:
        print(f"Session cookies found: {important}")
    else:
        print(f"Cookie names: {names[:10]}{'...' if len(names) > 10 else ''}")

    print("\nDone. You can now run the crawler:")
    print("  python agents/crawler/navistar_crawler.py --run --parts ZBL8203954,ZBL8500633 --limit 4")


if __name__ == "__main__":
    main()
