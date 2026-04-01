#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import re
import time
from pathlib import Path
from typing import Optional, Tuple

from playwright.sync_api import BrowserContext, Error, Frame, Page, TimeoutError, sync_playwright


BASE_URL = "https://evalue.internationaldelivers.com/webipc/ipc/jsp/index.jsp"
DEFAULT_WAIT_SECONDS = 5.0
SECTION_FOLDER_MAP = {
    "01": "1_Frame",
    "02": "2_Front_Axle",
    "03": "3_Suspension",
    "04": "4_Brakes",
    "05": "5_Steering_Gear",
    "06": "6_Propeller_Shafts",
    "07": "7_Exhaust",
    "08": "8_Electrical",
    "09": "9_Front_Sheet_Metal",
    "10": "10_Miscellaneous",
    "11": "11_Clutch",
    "12": "12_Engines",
    "13": "13_Transmissions",
    "14": "14_Rear_Axle",
    "15": "15_Fuel_Tanks",
    "16": "16_Cab",
    "17": "17_Wheels",
}


def read_chassis_numbers(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Missing input file: {path}")
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def log_error(log_path: Path, chassis: str, message: str) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"[{timestamp}] {chassis}: {message}\n")


def wait_for_settle(page: Page, seconds: float) -> None:
    page.wait_for_timeout(int(seconds * 1000))


def all_frames(page: Page) -> list[Frame]:
    # Page can be frameset-based, so we search every frame.
    return [page.main_frame] + [f for f in page.frames if f != page.main_frame]


def try_auto_login(page: Page, username: str, password: str, slow_wait_seconds: float) -> bool:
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

    for frame in all_frames(page):
        try:
            pw_field = frame.locator(", ".join(pass_selectors)).first
            if pw_field.count() == 0 or not pw_field.is_visible(timeout=1500):
                continue

            user_field = None
            for sel in user_selectors:
                candidate = frame.locator(sel).first
                if candidate.count() > 0 and candidate.is_visible(timeout=1200):
                    user_field = candidate
                    break

            if user_field is None:
                continue

            user_field.fill(username)
            pw_field.fill(password)

            # Some login forms enable submit only after change/blur.
            user_field.dispatch_event("input")
            pw_field.dispatch_event("input")
            pw_field.dispatch_event("change")
            pw_field.blur()
            wait_for_settle(page, 0.5)

            submitted = False

            # First, try role/text-based buttons.
            role_candidates = [
                frame.get_by_role("button", name=re.compile(r"^\s*sign\s*in\s*$", re.I)).first,
                frame.get_by_role("button", name=re.compile(r"^\s*log\s*in\s*$", re.I)).first,
                frame.get_by_role("button", name=re.compile(r"^\s*login\s*$", re.I)).first,
                frame.get_by_role("link", name=re.compile(r"^\s*sign\s*in\s*$", re.I)).first,
            ]
            for candidate in role_candidates:
                try:
                    if candidate.count() > 0 and candidate.is_visible(timeout=800):
                        candidate.click(timeout=3000, force=True)
                        submitted = True
                        break
                except Exception:
                    continue

            # Then, CSS selector fallbacks.
            if not submitted:
                for sel in submit_selectors:
                    btn = frame.locator(sel).first
                    if btn.count() == 0:
                        continue
                    try:
                        if btn.is_visible(timeout=1000):
                            btn.click(timeout=3000, force=True)
                            submitted = True
                            break
                    except Exception:
                        try:
                            # Final fallback if a normal click is intercepted.
                            btn.evaluate("el => el.click()")
                            submitted = True
                            break
                        except Exception:
                            continue

            if not submitted:
                pw_field.press("Enter")

            wait_for_settle(page, slow_wait_seconds)
            return True
        except Error:
            continue
        except TimeoutError:
            continue
    return False


def find_chassis_link(page: Page, chassis: str, timeout_ms: int = 3000) -> Optional[Tuple[Frame, str]]:
    escaped = re.escape(chassis)
    exact = re.compile(rf"^{escaped}$")
    for frame in all_frames(page):
        try:
            link = frame.get_by_role("link", name=exact).first
            if link.count() > 0 and link.is_visible(timeout=timeout_ms):
                href = link.get_attribute("href")
                return frame, href or ""
        except Error:
            continue
        except TimeoutError:
            continue
    return None


def click_chassis_link_and_get_tab(context: BrowserContext, page: Page, frame: Frame, chassis: str) -> Page:
    escaped = re.escape(chassis)
    exact = re.compile(rf"^{escaped}$")
    link = frame.get_by_role("link", name=exact).first
    try:
        with context.expect_page(timeout=20000) as popup_info:
            link.click()
        new_tab = popup_info.value
        new_tab.wait_for_load_state("domcontentloaded", timeout=30000)
        return new_tab
    except TimeoutError:
        # Fallback for flows that navigate in the same tab.
        link.click()
        page.wait_for_load_state("domcontentloaded", timeout=30000)
        return page


def try_search_box(page: Page, chassis: str, slow_wait_seconds: float) -> None:
    # Fallback path if chassis link is not initially visible.
    # Try likely search text inputs and trigger Enter.
    selector = (
        "input[type='text'][name*='chass' i], "
        "input[type='text'][id*='chass' i], "
        "input[type='text'][name*='search' i], "
        "input[type='text'][id*='search' i]"
    )
    for frame in all_frames(page):
        try:
            field = frame.locator(selector).first
            if field.count() == 0:
                continue
            if not field.is_visible(timeout=1500):
                continue
            field.fill(chassis)
            field.press("Enter")
            wait_for_settle(page, slow_wait_seconds)
            return
        except Error:
            continue
        except TimeoutError:
            continue


def _collect_frame_html(frame: Frame, depth: int = 0) -> str:
    """Recursively collect the HTML content of a frame and all its child frames."""
    try:
        content = frame.content()
    except (Error, TimeoutError):
        content = ""

    parts: list[str] = []
    indent = "  " * depth
    frame_name = frame.name or frame.url or f"frame-depth-{depth}"

    parts.append(f"\n{indent}<!-- === FRAME: {frame_name} === -->\n")
    parts.append(content)

    for child_frame in frame.child_frames:
        parts.append(_collect_frame_html(child_frame, depth + 1))

    return "\n".join(parts)


def save_html_for_chassis(tab: Page, output_path: Path, slow_wait_seconds: float) -> None:
    tab.wait_for_load_state("domcontentloaded", timeout=30000)
    try:
        tab.wait_for_load_state("networkidle", timeout=30000)
    except TimeoutError:
        pass
    wait_for_settle(tab, slow_wait_seconds)

    # Detect whether the page uses framesets.
    # If there are child frames, gather content from every frame instead of
    # saving the bare frameset shell.
    main_frame = tab.main_frame
    child_frames = main_frame.child_frames

    if child_frames:
        # Wait for each child frame to finish loading its content.
        for frame in tab.frames:
            if frame == main_frame:
                continue
            try:
                frame.wait_for_load_state("domcontentloaded", timeout=15000)
            except (Error, TimeoutError):
                pass
        # Extra settle time to let AJAX content within frames finish.
        wait_for_settle(tab, slow_wait_seconds)

        # Page is frameset-based – combine all frame contents into one HTML file.
        combined_parts: list[str] = [
            "<!DOCTYPE html>",
            "<html>",
            "<head>",
            f"  <meta charset='utf-8'>",
            f"  <title>Combined frames for {output_path.stem}</title>",
            "</head>",
            "<body>",
            f"<!-- Original page URL: {tab.url} -->",
            f"<!-- This file contains the content of all frames combined. -->",
        ]

        # Also save the top-level frameset markup as a comment for reference.
        top_html = main_frame.content()
        combined_parts.append("\n<!-- === TOP-LEVEL FRAMESET MARKUP (reference) === -->")
        combined_parts.append(f"<!-- \n{top_html}\n -->")

        # Now iterate every frame and embed its content.
        for frame in tab.frames:
            if frame == main_frame:
                continue
            frame_name = frame.name or frame.url or "unnamed-frame"
            try:
                frame_content = frame.content()
            except (Error, TimeoutError):
                frame_content = "<!-- frame content could not be captured -->"
            combined_parts.append(f"\n<div class='frame-content' data-frame-name='{frame_name}' data-frame-url='{frame.url}'>")
            combined_parts.append(f"<!-- === FRAME: {frame_name} | URL: {frame.url} === -->")
            combined_parts.append(frame_content)
            combined_parts.append("</div>")

        combined_parts.append("</body>")
        combined_parts.append("</html>")
        html = "\n".join(combined_parts)
    else:
        # Regular page – save as-is.
        html = tab.content()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html, encoding="utf-8")


def slugify(name: str) -> str:
    out = re.sub(r"[^A-Za-z0-9]+", "_", name.strip())
    out = re.sub(r"_+", "_", out).strip("_")
    return out or "section"


def existing_section_codes(chassis_dir: Path) -> set[str]:
    """Return set of 2-digit section codes already saved for this chassis."""
    codes: set[str] = set()
    if not chassis_dir.exists():
        return codes
    for html in chassis_dir.rglob("*.html"):
        prefix = html.stem.split("_", 1)[0]
        if len(prefix) == 2 and prefix.isdigit():
            codes.add(prefix)
    return codes


def discover_sections(tab: Page) -> list[tuple[str, str]]:
    found: dict[str, str] = {}
    pattern = re.compile(r"^\s*(\d{2})\s*-\s*(.+?)\s*$")
    for frame in all_frames(tab):
        try:
            links = frame.locator("a")
            count = links.count()
            for i in range(count):
                text = links.nth(i).inner_text(timeout=500).strip()
                match = pattern.match(text)
                if not match:
                    continue
                code, label = match.group(1), match.group(2).strip()
                if code not in found:
                    found[code] = label
        except Exception:
            continue
    return sorted(found.items(), key=lambda x: x[0])


def click_section(tab: Page, code: str) -> bool:
    regex = re.compile(rf"^\s*{re.escape(code)}\s*-\s*.+$")
    for frame in all_frames(tab):
        try:
            link = frame.get_by_role("link", name=regex).first
            if link.count() > 0 and link.is_visible(timeout=1200):
                link.click(timeout=4000, force=True)
                return True
        except Exception:
            continue
    return False


def save_all_sections_for_chassis(
    tab: Page,
    chassis_dir: Path,
    slow_wait_seconds: float,
    chassis: str,
) -> int:
    sections = discover_sections(tab)
    if not sections:
        raise RuntimeError("No section links found on chassis details page.")

    already = existing_section_codes(chassis_dir)
    if already:
        print(f"  existing sections for {chassis}: {sorted(already)}")

    saved = 0
    for code, label in sections:
        if code in already:
            continue
        clicked = click_section(tab, code)
        if not clicked:
            continue

        wait_for_settle(tab, slow_wait_seconds)
        try:
            tab.wait_for_load_state("networkidle", timeout=10000)
        except TimeoutError:
            pass

        folder_name = SECTION_FOLDER_MAP.get(code, f"{int(code)}_{slugify(label)}")
        output_dir = chassis_dir / folder_name
        file_name = f"{code}_{slugify(label)}.html"
        output_path = output_dir / file_name
        save_html_for_chassis(tab, output_path, slow_wait_seconds)
        saved += 1
        print(f"    saved section {code} - {label} -> {output_path}")

    if saved == 0:
        raise RuntimeError(f"No sections were saved for chassis {chassis}.")
    return saved


def run_agent(
    chassis_file: Path,
    base_output_dir: Path,
    log_path: Path,
    headless: bool,
    slow_wait_seconds: float,
    username: Optional[str],
    password: Optional[str],
) -> None:
    chassis_numbers = read_chassis_numbers(chassis_file)
    if not chassis_numbers:
        raise ValueError(f"No chassis numbers found in {chassis_file}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=150)
        context = browser.new_context(accept_downloads=True)
        page = context.new_page()

        print(f"Opening URL in browser: {BASE_URL}")
        page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60000)
        wait_for_settle(page, slow_wait_seconds)

        if username and password:
            logged = try_auto_login(page, username, password, slow_wait_seconds)
            if logged:
                print("Login form detected and submitted.")
            else:
                print("No login form detected for auto-login.")
        else:
            print("No credentials provided for auto-login.")

        print("If still on login page, complete login manually now.")
        print("Resuming in 20 seconds...")
        page.wait_for_timeout(20000)

        for idx, chassis in enumerate(chassis_numbers, start=1):
            print(f"[{idx}/{len(chassis_numbers)}] Processing {chassis}")
            try:
                wait_for_settle(page, slow_wait_seconds)
                link_info = find_chassis_link(page, chassis)
                if link_info is None:
                    try_search_box(page, chassis, slow_wait_seconds)
                    link_info = find_chassis_link(page, chassis, timeout_ms=5000)

                if link_info is None:
                    raise RuntimeError("Chassis link not found on page.")

                frame, _ = link_info
                chassis_tab = click_chassis_link_and_get_tab(context, page, frame, chassis)
                chassis_dir = base_output_dir / chassis
                # Save the opened chassis landing page.
                save_html_for_chassis(chassis_tab, chassis_dir / f"{chassis}.html", slow_wait_seconds)
                sections_saved = save_all_sections_for_chassis(chassis_tab, chassis_dir, slow_wait_seconds, chassis)
                if sections_saved:
                    print(f"  -> saved {sections_saved} new sections for {chassis}")
                else:
                    print(f"  -> all sections already present locally for {chassis}, nothing new saved")

                if chassis_tab != page:
                    chassis_tab.close()
                    page.bring_to_front()
                wait_for_settle(page, slow_wait_seconds)
            except Exception as exc:  # noqa: BLE001
                log_error(log_path, chassis, str(exc))
                print(f"  -> ERROR: {exc}")
                continue

        context.close()
        browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Automate chassis page capture from IPC site.")
    parser.add_argument("--input", type=Path, default=Path("chassis_numbers.txt"))
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    parser.add_argument("--error-log", type=Path, default=Path("errors.log"))
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without opening a visible browser window.",
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=DEFAULT_WAIT_SECONDS,
        help="Base wait time between major actions (default: 5 seconds).",
    )
    parser.add_argument("--username", type=str, default=os.getenv("IPC_USERNAME"))
    parser.add_argument("--password", type=str, default=os.getenv("IPC_PASSWORD"))
    args = parser.parse_args()

    run_agent(
        chassis_file=args.input,
        base_output_dir=args.output_dir,
        log_path=args.error_log,
        headless=args.headless,
        slow_wait_seconds=args.wait_seconds,
        username=args.username,
        password=args.password,
    )


if __name__ == "__main__":
    main()
