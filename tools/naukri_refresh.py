"""
Naukri resume refresh script.
Uploads Dakshata's latest resume to her Naukri profile so she appears
as "recently updated" in recruiter searches.

Primary path: Chrome extension background alarm runs every 3 hours automatically
              while Chrome is open.

Fallback path (this script): run when Chrome is closed, or for a one-off refresh.
  python tools/naukri_refresh.py
  python tools/naukri_refresh.py --headless   # for unattended Task Scheduler runs

The script launches a NEW Chrome instance (not the user's normal one) using a
copy of Profile 14 so there is no conflict with open Chrome windows.

Task Scheduler backup: install_naukri_refresh.bat (runs every 3h when Chrome is closed).
"""

import argparse
import base64
import logging
import shutil
import sys
import time
from pathlib import Path
from datetime import datetime

# ── config ──────────────────────────────────────────────────────────────
CHROME_EXE   = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
PROFILE_SRC  = r"C:\Users\rohit\AppData\Local\Google\Chrome\User Data\Profile 14"
PROFILE_COPY = r"C:\Users\rohit\AppData\Local\Temp\NaukriRefreshProfile"
_PROFILE_DIR = Path(__file__).parent.parent / "profiles" / "dakshata"
_pdfs = sorted(_PROFILE_DIR.glob("*.pdf"))
RESUME_PDF   = _pdfs[0] if _pdfs else (_PROFILE_DIR / "master.pdf")
PROFILE_URL  = "https://www.naukri.com/mnjuser/profile"
LOG_DIR      = Path(__file__).parent.parent / "data" / "logs"
LOG_FILE     = LOG_DIR / "naukri_refresh.log"
TIMEOUT_MS   = 30_000

LOG_DIR.mkdir(parents=True, exist_ok=True)
(LOG_DIR / "shots").mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
    ],
)
log = logging.getLogger("naukri_refresh")


def _copy_profile():
    """Copy Profile 14 to a temp dir so we don't conflict with the running Chrome."""
    src = Path(PROFILE_SRC)
    dst = Path(PROFILE_COPY)
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    dst.mkdir(parents=True)
    # Copy only the files needed for session continuity (cookies, local storage, login state)
    for item in ["Cookies", "Login Data", "Local State", "Web Data",
                 "Local Storage", "Session Storage", "Network"]:
        s = src / item
        if s.exists():
            if s.is_dir():
                try:
                    shutil.copytree(s, dst / item)
                except Exception:
                    pass
            else:
                shutil.copy2(s, dst / item)
    return dst


def run(headless=False):
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    if not RESUME_PDF.exists():
        log.error("Resume not found: %s", RESUME_PDF)
        sys.exit(1)

    resume_b64 = base64.b64encode(RESUME_PDF.read_bytes()).decode()
    resume_name = RESUME_PDF.name
    log.info("Resume: %s  (%d KB)", resume_name, RESUME_PDF.stat().st_size // 1024)

    # Copy profile so we don't conflict with open Chrome instances
    log.info("Copying Chrome profile to temp dir…")
    profile_copy = _copy_profile()

    with sync_playwright() as p:
        log.info("Launching Chrome (headless=%s, profile copy)…", headless)
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_copy),
            channel="chrome",
            executable_path=CHROME_EXE,
            headless=headless,
            args=[
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-popup-blocking",
            ],
            slow_mo=100,
        )

        page = ctx.new_page()
        log.info("Navigating to %s", PROFILE_URL)
        page.goto(PROFILE_URL, wait_until="domcontentloaded", timeout=TIMEOUT_MS)

        try:
            page.wait_for_selector("#attachCV", timeout=TIMEOUT_MS)
        except PWTimeout:
            log.error("Profile page did not load or user is not logged in.")
            _shot(page, "fail")
            ctx.close()
            sys.exit(2)

        log.info("Profile page loaded. Injecting resume…")

        result = page.evaluate("""
            ([b64, name]) => {
                const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
                const file  = new File([bytes], name, { type: 'application/pdf', lastModified: Date.now() });
                const dt    = new DataTransfer();
                dt.items.add(file);
                const inp   = document.getElementById('attachCV');
                if (!inp) return { ok: false, error: 'No #attachCV input found' };
                inp.files = dt.files;
                inp.dispatchEvent(new Event('change', { bubbles: true }));
                return { ok: true };
            }
        """, [resume_b64, resume_name])

        if not result.get("ok"):
            log.error("File injection failed: %s", result.get("error"))
            _shot(page, "fail")
            ctx.close()
            sys.exit(3)

        log.info("File injected. Waiting 10s for upload to complete…")
        page.wait_for_timeout(10_000)

        shot_path = _shot(page, "done")
        log.info("Done. Screenshot: %s", shot_path.name)
        ctx.close()


def _shot(page, label):
    path = LOG_DIR / "shots" / f"naukri_refresh_{label}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
    try:
        page.screenshot(path=str(path))
    except Exception:
        pass
    return path


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--headless", action="store_true", help="Run Chrome in headless mode")
    args = p.parse_args()
    run(headless=args.headless)
