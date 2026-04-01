"""
Navistar Portal Session Manager

Handles login, cookie persistence, and session health checks
for the Playwright-based crawler.

The Navistar eValue portal at https://evalue.internationaldelivers.com
requires form-based login. This manager:
  1. Logs in with provided credentials
  2. Saves cookies to disk for session reuse
  3. Detects session expiry and re-authenticates
  4. Provides stealth context configuration

Usage:
    async with SessionManager(playwright, credentials) as mgr:
        page = await mgr.new_page()
        await page.goto(url)
"""

import json
import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Portal URLs
PORTAL_BASE = "https://evalue.internationaldelivers.com"
LOGIN_URL = f"{PORTAL_BASE}/webipc/ipc/security/login.jsp"
IPC_HOME_URL = f"{PORTAL_BASE}/webipc/ipc/jsp/index.jsp"

# The portal uses Microsoft Azure AD SSO — redirects to login.microsoftonline.com
MS_LOGIN_HOST = "login.microsoftonline.com"

# Session validity check: we look for the index.jsp landing page
SESSION_CHECK_URL = IPC_HOME_URL

COOKIE_FILE = "data/navistar_session.json"


class SessionManager:
    def __init__(
        self,
        playwright,
        username: str,
        password: str,
        cookie_file: str = COOKIE_FILE,
        headless: bool = True,
    ):
        self.playwright = playwright
        self.username = username
        self.password = password
        self.cookie_file = cookie_file
        self.headless = headless
        self.browser = None
        self.context = None

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, *args):
        await self.stop()

    async def start(self) -> None:
        """Launch browser and restore session from saved cookies."""
        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ]
        
        if not self.headless:
            try:
                self.browser = await self.playwright.chromium.launch(
                    headless=False,
                    channel="chrome",
                    args=args + ["--start-maximized"],
                )
            except Exception:
                self.browser = await self.playwright.chromium.launch(
                    headless=self.headless,
                    args=args,
                )
        else:
            self.browser = await self.playwright.chromium.launch(
                headless=self.headless,
                args=args,
            )
            
        await self._create_context()

        # Try to restore existing session first
        if await self._restore_session():
            logger.info("Session restored from cookie file")
        elif self.username and self.password:
            if not self.headless:
                logger.info("No valid session — attempting interactive login")
                await self.interactive_login()
            else:
                logger.info("No valid session — attempting automated login")
                await self.login()
        else:
            raise RuntimeError(
                f"No saved session found at {self.cookie_file}.\n"
                "Run scripts/save_session.py to log in manually and save cookies."
            )

    async def stop(self) -> None:
        if self.context:
            await self.context.close()
        if self.browser:
            await self.browser.close()

    async def _create_context(self) -> None:
        """Create a stealthy browser context."""
        self.context = await self.browser.new_context(
            viewport={"width": 1366, "height": 768},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            timezone_id="America/Chicago",
            # Realistic HTTP headers
            extra_http_headers={
                "Accept-Language": "en-US,en;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "DNT": "1",
            },
        )
        # Disable webdriver flag (basic anti-detection)
        await self.context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

    async def new_page(self):
        """Get a new page in the current session context."""
        return await self.context.new_page()

    def _all_frames(self, page):
        return [page.main_frame] + [f for f in page.frames if f != page.main_frame]

    async def _try_auto_login(self, page, slow_wait_seconds: float, submit: bool = True) -> bool:
        user_selectors = [
            "input[type='email']",
            "input[name*='user' i]",
            "input[id*='user' i]",
            "input[name*='email' i]",
            "input[id*='email' i]",
            "input[type='text']",
        ]
        pass_selectors = [
            "input[type='password']",
        ]
        submit_selectors = [
            "button[type='submit']",
            "input[type='submit']",
            "button:has-text('Sign in')",
            "button:has-text('Sign In')",
            "button:has-text('Login')",
            "button:has-text('Log in')",
            "a:has-text('Sign in')",
            "a:has-text('Login')",
        ]

        import re
        for frame in self._all_frames(page):
            try:
                pw_field = frame.locator(", ".join(pass_selectors)).first
                if await pw_field.count() == 0 or not await pw_field.is_visible(timeout=1500):
                    continue

                user_field = None
                for sel in user_selectors:
                    candidate = frame.locator(sel).first
                    if await candidate.count() > 0 and await candidate.is_visible(timeout=1200):
                        user_field = candidate
                        break

                if user_field is None:
                    continue

                await user_field.fill(self.username)
                await pw_field.fill(self.password)

                await user_field.dispatch_event("input")
                await pw_field.dispatch_event("input")
                await pw_field.dispatch_event("change")
                await pw_field.blur()
                await _human_delay(0.5, 1.0)

                if submit:
                    submitted = False
                    
                    role_candidates = [
                        frame.get_by_role("button", name=re.compile(r"^\s*sign\s*in\s*$", re.I)).first,
                        frame.get_by_role("button", name=re.compile(r"^\s*log\s*in\s*$", re.I)).first,
                        frame.get_by_role("button", name=re.compile(r"^\s*login\s*$", re.I)).first,
                        frame.get_by_role("link", name=re.compile(r"^\s*sign\s*in\s*$", re.I)).first,
                    ]
                    
                    for candidate in role_candidates:
                        try:
                            if await candidate.count() > 0 and await candidate.is_visible(timeout=800):
                                await candidate.click(timeout=3000, force=True)
                                submitted = True
                                break
                        except Exception:
                            continue
                            
                    if not submitted:
                        for sel in submit_selectors:
                            btn = frame.locator(sel).first
                            if await btn.count() == 0:
                                continue
                            try:
                                if await btn.is_visible(timeout=1000):
                                    await btn.click(timeout=3000, force=True)
                                    submitted = True
                                    break
                            except Exception:
                                try:
                                    await btn.evaluate("el => el.click()")
                                    submitted = True
                                    break
                                except Exception:
                                    continue
                                    
                    if not submitted:
                        await pw_field.press("Enter")
                    
                await _human_delay(slow_wait_seconds, slow_wait_seconds + 1.0)
                return True
            except Exception:
                continue
                
        return False

    async def interactive_login(self) -> bool:
        """Perform interactive login. Pre-fills credentials and waits for user to log in."""
        page = await self.new_page()
        try:
            logger.info("Navigating to login page: %s", LOGIN_URL)
            await page.goto(LOGIN_URL, wait_until="networkidle", timeout=45000)

            logger.info("Landed on: %s", page.url)

            success = await self._try_auto_login(page, slow_wait_seconds=1.0, submit=False)
            
            if success:
                logger.info("Credentials filled. Please click Login manually and resolve any MFA.")
            else:
                logger.warning("Could not auto-fill credentials. Please enter them manually.")

            logger.info("Waiting for you to log in (up to 2 minutes)...")
            try:
                # Wait for the index.jsp url to appear, indicating successful login
                await page.wait_for_url("**/*index.jsp*", timeout=120000)
            except Exception:
                logger.error("Timed out waiting for successful login navigation.")
                return False

            await self._save_session()
            logger.info("Interactive login successful — session saved")
            return True

        except Exception as e:
            logger.error("Interactive login error: %s", e)
            return False
        finally:
            await page.close()

    async def login(self) -> bool:
        """Perform login using resilient auto-login logic."""
        page = await self.new_page()
        try:
            logger.info("Navigating to login page: %s", LOGIN_URL)
            await page.goto(LOGIN_URL, wait_until="networkidle", timeout=45000)

            current_url = page.url
            logger.info("Landed on: %s", current_url)

            success = await self._try_auto_login(page, slow_wait_seconds=3.0)

            if not success:
                logger.error("Auto login failed to find or submit the login form.")
                return False

            try:
                await page.wait_for_load_state("networkidle", timeout=30000)
            except Exception:
                pass

            final_url = page.url
            if MS_LOGIN_HOST in final_url or "login" in final_url.lower():
                content = await page.content()
                if "error" in content.lower() or "incorrect" in content.lower():
                    logger.error("Login failed (bad credentials or error on page). URL: %s", final_url)
                else:
                    logger.warning("Still on login page after submit: %s", final_url)
                return False

            # Save session cookies after successful login
            await self._save_session()
            logger.info("Login successful — session saved")
            return True

        except Exception as e:
            logger.error("Login error: %s", e)
            return False
        finally:
            await page.close()

    async def ensure_session(self) -> bool:
        """Check session validity and re-login if expired."""
        page = await self.new_page()
        try:
            await page.goto(SESSION_CHECK_URL, wait_until="domcontentloaded", timeout=15000)
            
            # If we land on a login page, the session is expired
            if "login.microsoftonline" in page.url or "login.jsp" in page.url.lower():
                logger.warning("Session expired — re-logging in")
                await page.close()
                await self._create_context()
                if not self.headless:
                    return await self.interactive_login()
                return await self.login()
                
            return True
        except Exception as e:
            logger.error("Session check error: %s", e)
            return False
        finally:
            try:
                await page.close()
            except Exception:
                pass

    async def _save_session(self) -> None:
        cookies = await self.context.cookies()
        Path(self.cookie_file).parent.mkdir(parents=True, exist_ok=True)
        with open(self.cookie_file, "w") as f:
            json.dump({"cookies": cookies, "saved_at": time.time()}, f, indent=2)
        logger.debug("Session saved to %s (%d cookies)", self.cookie_file, len(cookies))

    async def _restore_session(self) -> bool:
        """Restore cookies from disk and verify they're still valid."""
        cookie_path = Path(self.cookie_file)
        if not cookie_path.exists():
            return False

        try:
            with open(cookie_path) as f:
                data = json.load(f)

            # Don't restore sessions older than 24 hours
            age_hours = (time.time() - data.get("saved_at", 0)) / 3600
            if age_hours > 24:
                logger.info("Saved session is %.1fh old — discarding", age_hours)
                return False

            await self.context.add_cookies(data["cookies"])
            return await self.ensure_session()

        except Exception as e:
            logger.warning("Could not restore session: %s", e)
            return False


async def _human_delay(min_s: float = 1.0, max_s: float = 3.0) -> None:
    """Async human-like delay."""
    import asyncio
    import random
    await asyncio.sleep(random.uniform(min_s, max_s))
