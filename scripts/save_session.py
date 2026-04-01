#!/usr/bin/env python3
"""
Manual Login Session Saver

Opens a real browser window so you can log in to the Navistar portal manually
(including Microsoft SSO, MFA, etc.). It pre-fills your credentials and waits
for you to complete the login. Once you reach the portal, the session is saved.

The crawler will then reuse these cookies for all future requests.

Usage:
    python scripts/save_session.py
"""

import asyncio
import os
import sys

# Ensure imports work from the project root
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agents.crawler.session_manager import SessionManager
from playwright.async_api import async_playwright
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

async def main():
    print("=" * 60)
    print("Navistar Portal — Interactive Manual Login")
    print("=" * 60)
    print()

    username = os.environ.get("NAVISTAR_USER", "") or os.environ.get("USER_NAME", "")
    password = os.environ.get("NAVISTAR_PASS", "") or os.environ.get("PASSWORD", "")

    if not username or not password:
        print("WARNING: NAVISTAR_USER or NAVISTAR_PASS not set in environment.")
        print("The browser will open, but credentials will not be auto-filled.")
    
    async with async_playwright() as p:
        sm = SessionManager(p, username, password, headless=False)
        
        # Launch using system Chrome if possible to avoid bot detection
        try:
            sm.browser = await p.chromium.launch(
                headless=False,
                channel="chrome",
                args=["--start-maximized"],
            )
        except Exception:
            sm.browser = await p.chromium.launch(
                headless=False,
                args=["--start-maximized", "--disable-blink-features=AutomationControlled"],
            )

        print("Browser launching...")
        await sm._create_context()
        
        print("Checking if session is already valid...")
        if await sm._restore_session():
            print("\nSession is still valid! No need to log in.")
        else:
            print("\nStarting interactive login...")
            success = await sm.interactive_login()
            
            if success:
                print("\nSession successfully verified and saved!")
                print("You can now run the crawler headlessly.")
            else:
                print("\nInteractive login did not complete successfully or timed out.")
                
        await sm.stop()

if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(main())
