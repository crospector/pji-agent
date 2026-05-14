"""
Stall detection — analyze WHY a page is not making progress.
NOT a blind timeout. Takes screenshot + checks page state.
Only declares stall if confirmed impasse found.
"""
import asyncio
import time
from pathlib import Path
from typing import Optional

from config import STATE_DIR


async def check_stall(page, retailer_slug: str) -> Optional[str]:
    """
    Analyze if page is in an impasse.
    Returns reason string if stalled, None if page looks OK (just slow).
    """
    if not page or page.is_closed():
        return "page_closed"

    try:
        title = await page.title()
        url = page.url
        html = await page.content()
        html_len = len(html)

        # 1. Blank/empty page
        if html_len < 1000:
            return f"blank_page ({html_len} chars)"

        # 2. Error page (title-based)
        tl = title.lower()
        for sig in ["404", "403", "500", "502", "503",
                     "not found", "access denied", "forbidden",
                     "erreur", "error", "maintenance", "blocked"]:
            if sig in tl:
                return f"error_page: {title[:80]}"

        # 3. URL redirected to login/error
        ul = url.lower()
        for sig in ["/login", "/error", "/404", "/403", "/500",
                     "/maintenance", "/blocked", "/captcha"]:
            if sig in ul:
                return f"redirect: {url[:100]}"

        # 4. Cloudflare/bot challenge (visible interstitial, no real content)
        html_lower = html.lower()
        challenge_signals = [
            "just a moment" in tl,
            "checking your browser" in html_lower[:2000],
            "cf-challenge" in html_lower[:5000],
            "turnstile" in html_lower[:5000] and html_len < 10000,
        ]
        if any(challenge_signals):
            return f"bot_challenge: {title[:80]}"

        # 5. Take screenshot for debugging
        try:
            ss_dir = Path(STATE_DIR) / "screenshots"
            ss_dir.mkdir(parents=True, exist_ok=True)
            ss_path = ss_dir / f"{retailer_slug}_{int(time.time())}.png"
            await page.screenshot(path=str(ss_path))
        except Exception:
            pass

        # Page looks normal — not stalled, just slow
        return None

    except Exception as e:
        return f"check_error: {str(e)[:100]}"
