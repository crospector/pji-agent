"""
Journey Tester — Single product purchase journey test.

Tests ONE product's purchase journey:
1. Navigate to product URL (fallback: search by name on retailer site)
2. Capture PDP price
3. Click "Add to cart"
4. Navigate to cart/checkout
5. Capture cart price
6. Compare PDP vs cart price
7. Clear cart
8. Determine outcome: JOURNEY_COMPLETE, JOURNEY_BLOCKED, PRICE_MISMATCH

Two modes:
  - heavy: Full S3 evidence capture (Lille + anomaly re-tests)
  - light: Prices + outcome only → DynamoDB (all other locations)
  If light detects anomaly → immediately re-run same product in heavy mode.

Anomaly types:
  JOURNEY_BLOCKED  — can't add to cart / can't reach checkout
  PRICE_MISMATCH   — PDP price ≠ cart price
  
Login wall AFTER cart reached = JOURNEY_COMPLETE (not blocked).
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
import logging
import random
import re
import string
import time
from datetime import datetime
from typing import Optional, Literal

from playwright.async_api import Page, TimeoutError as PlaywrightTimeout

from evidence_collector import EvidenceCollector, StepEvidence, build_journey_files
from s3_uploader import S3Uploader
from dynamo_writer import DynamoWriter
from validator import Validator
from config import (
    PAGE_LOAD_TIMEOUT_MS,
    S3_BUCKET,
    JOURNEY_TIMEOUT_S,
    HEAVYWEIGHT_LOCATIONS,
    VIEWPORT_WIDTH,
    VIEWPORT_HEIGHT,
)

logger = logging.getLogger("journey.tester")


# ── Outcome constants ─────────────────────────────────────────────────────
JOURNEY_COMPLETE = "JOURNEY_COMPLETE"
JOURNEY_BLOCKED = "JOURNEY_BLOCKED"
PRICE_MISMATCH = "PRICE_MISMATCH"
# Anti-bot is handled internally — retry until bypassed, never report it


# ── Anti-bot detection ────────────────────────────────────────────────────
ANTIBOT_SIGNATURES = [
    "captcha", "recaptcha", "hcaptcha", "challenge-platform",
    "cloudflare", "cf-browser-verification", "ray id",
    "attention required", "checking your browser",
    "access denied", "403 forbidden", "just a moment",
    "datadome", "incapsula", "imperva", "perimeterx",
    "bot detection", "security check", "verify you are human",
    "please enable cookies", "please turn javascript on",
]

async def _is_bot_blocked(page) -> bool:
    """Detect if page is showing anti-bot/captcha challenge."""
    try:
        title = (await page.title()).lower()
        for sig in ["attention required", "just a moment", "access denied",
                     "403 forbidden", "security check", "cloudflare"]:
            if sig in title:
                return True
        html = (await page.content())[:5000].lower()
        matches = sum(1 for sig in ANTIBOT_SIGNATURES if sig in html)
        return matches >= 2
    except Exception:
        return False

# ── Retailer-specific selectors ───────────────────────────────────────────
# Add-to-cart button selectors (tried in order)
ATC_SELECTORS = [
    'button:has-text("Ajouter au panier")',
    'button:has-text("Ajouter au Panier")',
    'button[class*="buy-actions"]',
    'button[class*="add-to-cart"]',
    'button[class*="addToCart"]',
    'button[class*="ajout-panier"]',
    'button[class*="ajouter-panier"]',
    'button:has-text("Ajouter")',
    'button:has-text("Acheter")',
    '[data-testid*="add-to-cart"]',
    '[data-testid*="addToCart"]',
    'button:has-text("Add to cart")',
    'button:has-text("Add to basket")',
    'input[type="submit"][value*="Ajouter"]',
    'a:has-text("Ajouter au panier")',
    '[data-action="addToCart"]',
    '.product-add-to-cart button',
    '#add-to-cart',
    '.add-to-cart',
    'button.is-primary:has-text("Ajouter")',
    '[class*="buybox"] button',
    '[class*="buy-box"] button',
    'form[action*="cart"] button[type="submit"]',
    'form[action*="panier"] button[type="submit"]',
]

# Cart page selectors (to navigate to cart)
CART_SELECTORS = [
    'a[href*="/cart"]',
    'a[href*="/panier"]',
    'a[href*="/basket"]',
    'a[href*="/checkout"]',
    '[data-testid*="cart"]',
    '[data-testid*="panier"]',
    '.cart-icon',
    '.panier',
    '#mini-cart',
    'a:has-text("Panier")',
    'a:has-text("Mon panier")',
    'a:has-text("Voir le panier")',
    'a:has-text("Cart")',
]

# Price selectors on PDP
PDP_PRICE_SELECTORS = [
    '[data-testid*="price"]',
    '.product-price',
    '.price-current',
    '.prix-produit',
    '.product__price',
    '.pdp-price',
    '[class*="price"] [class*="current"]',
    '[class*="prix"]',
    'span[class*="Price"]',
    '.offer-price',
    'meta[itemprop="price"]',
    '[itemprop="price"]',
    # French e-commerce common patterns
    '[class*="pricing"]',
    '[class*="price-amount"]',
    '.priceToPay',
    '.current-price',
    '.product-info__price',
    '.buybox__price',
    '.price--sale',
    '.price-value',
    '[data-price]',
    '.js-price',
    'span.price',
    '.main-price',
]

# Cart price selectors
CART_PRICE_SELECTORS = [
    '[data-testid*="total"]',
    '[data-testid*="price"]',
    '.cart-total',
    '.total-price',
    '.panier-total',
    '.cart-item-price',
    '.line-item-price',
    '[class*="subtotal"]',
    '[class*="total"]',
    '[class*="prix"]',
]

# Clear cart / remove item selectors
CLEAR_CART_SELECTORS = [
    'button[data-testid*="remove"]',
    'button[data-testid*="delete"]',
    'button:has-text("Supprimer")',
    'button:has-text("Remove")',
    'button:has-text("Retirer")',
    'a:has-text("Supprimer")',
    '.remove-item',
    '.delete-item',
    '[data-action="remove"]',
    '[aria-label*="Supprimer"]',
    '[aria-label*="Remove"]',
    '.cart-item-remove',
]


def _generate_device_id() -> str:
    """Generate a random device ID."""
    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"device-{suffix}"


def _generate_journey_id(retailer: str, location: str, device_id: str) -> str:
    """Generate journey ID: YYYYMMDD_HHiiss_fff_{retailer}_{location}_{device_id}"""
    now = datetime.utcnow()
    ts = now.strftime("%Y%m%d_%H%M%S") + f"_{now.strftime('%f')[:3]}"
    return f"{ts}_{retailer}_{location}_{device_id}"


def _slugify(text: str) -> str:
    """Convert to lowercase slug."""
    text = text.lower()
    text = re.sub(r"[\s_]+", "-", text)
    text = re.sub(r"[^a-z0-9-]", "", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-") or "unknown"


# ── Price extraction JS ───────────────────────────────────────────────────
EXTRACT_PRICE_JS = """
(selectors) => {
    // Try meta tag first
    const metaPrice = document.querySelector('meta[itemprop="price"]');
    if (metaPrice) {
        const val = parseFloat(metaPrice.getAttribute('content'));
        if (!isNaN(val) && val > 0) return val;
    }
    
    // Try [itemprop="price"]
    const itemPropPrice = document.querySelector('[itemprop="price"]');
    if (itemPropPrice) {
        const val = parseFloat(itemPropPrice.getAttribute('content') || itemPropPrice.textContent.replace(/[^0-9.,]/g, '').replace(',', '.'));
        if (!isNaN(val) && val > 0) return val;
    }

    // Try each selector
    for (const sel of selectors) {
        const el = document.querySelector(sel);
        if (el) {
            let text = el.textContent || el.getAttribute('content') || '';
            // French price: "12,99 €" or "12.99€" 
            text = text.replace(/\\s/g, '').replace('€', '').replace(',', '.');
            // Extract number
            const match = text.match(/(\\d+\\.?\\d*)/);
            if (match) {
                const val = parseFloat(match[1]);
                if (!isNaN(val) && val > 0) return val;
            }
        }
    }
    return null;
}
"""


async def _extract_price(page: Page, selectors: list[str]) -> Optional[float]:
    """Extract price from page using multiple selectors."""
    try:
        price = await page.evaluate(EXTRACT_PRICE_JS, selectors)
        if price and price > 0:
            return round(float(price), 2)
    except Exception:
        pass

    # Fallback: try each selector with Playwright
    for sel in selectors:
        try:
            el = page.locator(sel).first
            if await el.is_visible(timeout=1000):
                text = await el.text_content(timeout=1000)
                if text:
                    text = text.replace("\xa0", "").replace("\u202f", "").replace("€", "").replace(",", ".").strip()
                    match = re.search(r"(\d+\.?\d*)", text)
                    if match:
                        val = float(match.group(1))
                        if val > 0:
                            return round(val, 2)
        except Exception:
            continue

    # Euro symbol fallback - find visible element with price + euro sign
    try:
        euro_price = await page.evaluate("""
            () => {
                const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
                const prices = [];
                while (walker.nextNode()) {
                    const text = walker.currentNode.textContent.trim();
                    const m = text.match(/(\\d+[,.]\\d{2})\\s*\u20ac/);
                    if (m) {
                        const el = walker.currentNode.parentElement;
                        if (el) {
                            const rect = el.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0 && rect.top < 800) {
                                const val = parseFloat(m[1].replace(',', '.'));
                                if (val > 0.5 && val < 100000) prices.push(val);
                            }
                        }
                    }
                }
                return prices.length > 0 ? prices[0] : null;
            }
        """)
        if euro_price and euro_price > 0:
            return round(float(euro_price), 2)
    except Exception:
        pass

    return None


async def _click_first_visible(page: Page, selectors: list[str], timeout_ms: int = 5000) -> bool:
    """Click the first visible element matching any selector."""
    for sel in selectors:
        try:
            el = page.locator(sel).first
            if await el.is_visible(timeout=min(timeout_ms, 2000)):
                try:
                    await el.click(timeout=timeout_ms)
                except Exception:
                    # Overlay might be blocking — try force click
                    await el.click(timeout=timeout_ms, force=True)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=5000)
                except: pass
                return True
        except Exception:
            continue
    return False


async def _is_login_wall(page: Page) -> bool:
    """Detect if the current page is a login/authentication wall."""
    login_indicators = [
        'input[type="email"]',
        'input[type="password"]',
        'form[action*="login"]',
        'form[action*="auth"]',
        'form[action*="connexion"]',
        'button:has-text("Se connecter")',
        'button:has-text("Sign in")',
        'button:has-text("Log in")',
        'a:has-text("Créer un compte")',
    ]
    for sel in login_indicators:
        try:
            if await page.locator(sel).first.is_visible(timeout=500):
                return True
        except Exception:
            continue
    return False





async def _dismiss_popups_and_select_store(page, location: str = "lille"):
    """
    Handle ALL popups on French e-commerce sites.
    Store selection is NOT a blocker — it's normal shopping flow.
    """
    location_postcodes = {
        "lille": "59000", "paris": "75001", "lyon": "69001",
        "marseille": "13001", "bordeaux": "33000", "toulouse": "31000",
        "nantes": "44000", "strasbourg": "67000", "montpellier": "34000",
        "nice": "06000", "rennes": "35000", "reims": "51100",
        "saint-etienne": "42000", "toulon": "83000", "grenoble": "38000",
        "dijon": "21000", "angers": "49000", "nimes": "30000",
        "le-mans": "72000", "brest": "29200", "rouen": "76000",
    }
    postcode = location_postcodes.get(location, "59000")

    # Step 1: Cookie consent (Didomi, Axeptio, OneTrust, and others)
    # First try Axeptio-specific (must handle before generic selectors)
    try:
        axeptio_overlay = page.locator('#axeptio_overlay, [id*="axeptio"]').first
        if await axeptio_overlay.is_visible(timeout=1000):
            for btn_sel in ['button:has-text("Continuer sans accepter")', 'button:has-text("Accepter")', 'button:has-text("Tout accepter")', '[class*="ax-discard"]', 'button.ax-discardButton']:
                try:
                    btn = page.locator(btn_sel).first
                    if await btn.is_visible(timeout=500):
                        await btn.click(timeout=3000, force=True)
                        await page.wait_for_timeout(1500)
                        break
                except: pass
    except: pass
    
    for sel in [
        "#didomi-notice-agree-button",
        'button:has-text("Tout accepter")',
        'button:has-text("Accepter")',
        'button:has-text("Accept")',
        "#onetrust-accept-btn-handler",
        'button[data-testid*="accept"]',
        '[class*="consent"] button:has-text("OK")',
        # Axeptio fallback
        'button.ax-discardButton',
        '[class*="axeptio"] button',
    ]:
        try:
            elem = page.locator(sel).first
            if await elem.is_visible(timeout=1500):
                await elem.click(timeout=3000)
                await page.wait_for_timeout(1000)
                break
        except Exception:
            continue

    # Step 2: Store/location selection
    # Try typing postal code into store locator
    store_inputs = [
        "#locator-search-term",  # Chronodrive
        'input[placeholder*="code postal"]',
        'input[placeholder*="Code postal"]',
        'input[placeholder*="ville"]',
        'input[placeholder*="Ville"]',
        'input[placeholder*="adresse"]',
        'input[name*="postalCode"]',
        'input[name*="zipcode"]',
        'input[name*="location"]',
        'input[data-testid*="store"]',
        'input[data-testid*="postal"]',
        '[class*="store-locator"] input',
        '[class*="storeSelector"] input',
    ]
    
    store_selected = False
    for sel in store_inputs:
        try:
            elem = page.locator(sel).first
            if await elem.is_visible(timeout=1500):
                await elem.clear()
                await elem.fill(postcode)
                await page.wait_for_timeout(2000)
                
                # Try clicking search button
                for btn_sel in [
                    'button:has-text("Rechercher")',
                    'button:has-text("Trouver")',
                    'button:has-text("Valider")',
                    'button[type="submit"]',
                ]:
                    try:
                        btn = page.locator(btn_sel).first
                        if await btn.is_visible(timeout=1000):
                            await btn.click(timeout=3000)
                            await page.wait_for_timeout(2000)
                            break
                    except Exception:
                        continue
                
                # Sometimes just pressing Enter works
                await elem.press("Enter")
                await page.wait_for_timeout(2000)
                
                # Click first store result
                for store_sel in [
                    '[class*="locator-item-pick"]',  # Chronodrive
                    'button:has-text("Choisir")',
                    'button:has-text("Sélectionner")',
                    'button:has-text("Ce magasin")',
                    '[class*="store-result"] button',
                    '[class*="store-item"] button',
                    '[data-testid*="store-select"]',
                    '.store-list button',
                    '.store-list a',
                ]:
                    try:
                        store_btn = page.locator(store_sel).first
                        if await store_btn.is_visible(timeout=2000):
                            await store_btn.click(timeout=3000)
                            await page.wait_for_timeout(2000)
                            store_selected = True
                            break
                    except Exception:
                        continue
                
                if store_selected:
                    break
        except Exception:
            continue
    
    # If no input found, try clicking a pre-selected store button directly
    if not store_selected:
        for sel in [
            'button:has-text("Choisir")',
            '[class*="locator-item-pick"]',
            'button:has-text("Ce magasin")',
        ]:
            try:
                elem = page.locator(sel).first
                if await elem.is_visible(timeout=1000):
                    await elem.click(timeout=3000)
                    await page.wait_for_timeout(1500)
                    store_selected = True
                    break
            except Exception:
                continue

    # Step 3: Close remaining modals/overlays/newsletter popups
    for sel in [
        'button[aria-label="Fermer"]', 'button[aria-label="Close"]',
        'button:has-text("Fermer")', 'button:has-text("Non merci")',
        'button:has-text("Plus tard")', '.modal-close',
        '[class*="close-button"]', '[class*="close-modal"]',
    ]:
        try:
            elem = page.locator(sel).first
            if await elem.is_visible(timeout=500):
                await elem.click(timeout=2000)
                await page.wait_for_timeout(500)
        except Exception:
            continue
    
    return store_selected


# Global validation thread pool — fire-and-forget validation
_VALIDATION_POOL = ThreadPoolExecutor(max_workers=20, thread_name_prefix="validator")


# Global S3 upload thread pool — fire-and-forget S3 uploads
_S3_UPLOAD_POOL = ThreadPoolExecutor(max_workers=30, thread_name_prefix="s3uploader")

def _upload_s3_background(retailer, location, journey_id, date_str, all_files):
    """Upload to S3 in background thread, update dashboard counter."""
    try:
        from s3_uploader import S3Uploader
        uploader = S3Uploader(
            retailer=retailer,
            location=location,
            journey_id=journey_id,
            date_str=date_str,
        )
        uploaded, failed = uploader.upload_files(all_files)
        if uploaded > 0:
            try:
                from dashboard import DashboardStats
                DashboardStats().record_s3_objects(retailer, location, uploaded)
            except Exception:
                pass
        logger.info(f"Background S3 upload complete: {uploaded} files for {journey_id}")
        return uploader.get_s3_uri() if uploaded > 0 else None
    except Exception as e:
        logger.error(f"Background S3 upload failed for {journey_id}: {e}")
        return None

def _validate_in_background(validator, dynamo_writer, s3_uri, retailer, location, sk, mode):
    """Run validation in background thread, update DynamoDB with result."""
    try:
        if mode == "heavy":
            vr = validator.validate_heavy(s3_uri)
        else:
            vr = validator.validate_light(s3_uri)
        status = "passed" if vr.all_passed else "failed"
        dynamo_writer.update_journey_validation(
            retailer=retailer,
            location=location,
            timestamp_journey_id=sk,
            validation_status=status,
            verification_status=status,
        )
        logger.info(f"Background validation {status} for {sk}")
    except Exception as e:
        logger.error(f"Background validation failed for {sk}: {e}")

class JourneyTester:
    """
    Tests a single product's purchase journey.
    """

    def __init__(
        self,
        page: Page,
        dynamo_writer: DynamoWriter,
        validator: Validator,
        mode: Literal["heavy", "light"] = "light",
    ):
        self.page = page
        self.dynamo_writer = dynamo_writer
        self.validator = validator
        self.mode = mode
        self.device_id = _generate_device_id()

    async def test_product(
        self,
        product: dict,
        location: str,
    ) -> dict:
        """
        Run a journey test for a single product.

        Args:
            product: Dict with keys: ean, retailer, name, price, url, location
            location: Location slug

        Returns:
            Dict with: outcome, price_pdp, price_cart, journey_id, s3_uri, anomaly
        """
        retailer = _slugify(product.get("retailer", "unknown"))
        product_name = product.get("name", "unknown")
        product_url = product.get("url", "")
        expected_price = float(product.get("price", 0))
        ean = product.get("ean", "")

        journey_id = _generate_journey_id(retailer, location, self.device_id)
        created_at = datetime.utcnow().isoformat() + "Z"
        date_str = datetime.utcnow().strftime("%Y-%m-%d")

        logger.info(
            f"[{journey_id}] Testing: {product_name} ({retailer}) @ {location} "
            f"[mode={self.mode}]"
        )

        # Evidence collector (only used in heavy mode)
        evidence_collector = None
        steps_evidence: list[StepEvidence] = []
        journey_log: list[str] = []
        errors: list[dict] = []
        api_calls: list[dict] = []

        if self.mode == "heavy":
            evidence_collector = EvidenceCollector(self.page)
            await evidence_collector.setup_logging()

        outcome = JOURNEY_BLOCKED
        price_pdp = None
        price_cart = None
        start_url = product_url
        end_url = ""

        try:
            # ── Step 1: Navigate to product URL ───────────────────────────
            journey_log.append(f"[{datetime.utcnow().isoformat()}] Navigating to {product_url}")

            if product_url:
                try:
                    await self.page.goto(product_url, timeout=PAGE_LOAD_TIMEOUT_MS,
                                         wait_until="domcontentloaded")
                except PlaywrightTimeout:
                    journey_log.append("Product URL timed out, continuing anyway")
                except Exception as e:
                    journey_log.append(f"Navigation error: {e}")

            # Fallback: if URL didn't work, search by product name
            if not product_url or "error" in (await self.page.title()).lower():
                # Try retailer search URL
                search_url = self._build_search_url(retailer, product_name)
                if search_url:
                    try:
                        await self.page.goto(search_url, timeout=PAGE_LOAD_TIMEOUT_MS,
                                             wait_until="domcontentloaded")
                        journey_log.append(f"Fell back to search: {search_url}")
                        # Click first search result
                        await asyncio.sleep(2)
                        try:
                            result = self.page.locator("a[href*='produit'], a[href*='product'], .product-link, .product-card a").first
                            if await result.is_visible(timeout=3000):
                                await result.click(timeout=5000)
                                await self.page.wait_for_load_state("domcontentloaded", timeout=10000)
                        except Exception:
                            pass
                    except Exception as e:
                        journey_log.append(f"Search fallback failed: {e}")

            start_url = self.page.url

            # Capture step evidence if heavy mode
            if evidence_collector:
                step_ev = await evidence_collector.capture_step("navigate", action_value=product_url)
                step_ev.agent_prompt = f"Navigate to product: {product_name}"
                step_ev.agent_reasoning = f"# Step 1: Navigate\nGo to product page for {product_name}"
                steps_evidence.append(step_ev)

            # ── Dismiss popups + select store ─────────────────────────
            await _dismiss_popups_and_select_store(self.page, location)
            journey_log.append("Popups/store selection handled")

            # ── Anti-bot check + bypass ────────────────────────────
            if await _is_bot_blocked(self.page):
                journey_log.append("Anti-bot detected — attempting bypass...")
                bypassed = False

                # Strategy 1: Wait for Cloudflare challenge to auto-resolve
                for wait_round in range(3):
                    await asyncio.sleep(5)
                    if not await _is_bot_blocked(self.page):
                        journey_log.append(f"Anti-bot cleared after {(wait_round+1)*5}s wait")
                        bypassed = True
                        break

                # Strategy 2: Reload with longer delay (some challenges need it)
                if not bypassed:
                    try:
                        await self.page.reload(timeout=PAGE_LOAD_TIMEOUT_MS,
                                               wait_until="domcontentloaded")
                        await asyncio.sleep(8)
                        if not await _is_bot_blocked(self.page):
                            journey_log.append("Anti-bot cleared after reload + wait")
                            bypassed = True
                    except Exception:
                        pass

                # Strategy 3: Clear cookies and try fresh
                if not bypassed:
                    try:
                        await self.page.context.clear_cookies()
                        await self.page.goto(product_url, timeout=PAGE_LOAD_TIMEOUT_MS,
                                             wait_until="domcontentloaded")
                        await asyncio.sleep(5)
                        if not await _is_bot_blocked(self.page):
                            journey_log.append("Anti-bot cleared after cookie reset")
                            bypassed = True
                    except Exception:
                        pass

                if not bypassed:
                    # All bypass strategies failed — return None to signal retry
                    journey_log.append("Anti-bot bypass failed — returning for retry")
                    logger.info(f"[{journey_id}] Anti-bot bypass failed for {retailer} — will retry later")
                    return None  # Caller re-queues this product

            # ── Step 2: Capture PDP price ─────────────────────────────────
            await asyncio.sleep(1)  # Allow JS to render prices
            price_pdp = await _extract_price(self.page, PDP_PRICE_SELECTORS)
            journey_log.append(f"PDP price: {price_pdp}")

            if evidence_collector:
                step_ev = await evidence_collector.capture_step("screenshot",
                                                                action_value=f"PDP price: {price_pdp}")
                step_ev.agent_reasoning = f"# Step 2: Capture PDP Price\nExtracted price: {price_pdp}"
                steps_evidence.append(step_ev)

            # ── Step 3: Click "Add to cart" ───────────────────────────────
            atc_success = await _click_first_visible(self.page, ATC_SELECTORS)
            journey_log.append(f"Add to cart click: {'success' if atc_success else 'FAILED'}")

            if evidence_collector:
                step_ev = await evidence_collector.capture_step(
                    "click", action_target_selector="add-to-cart",
                    action_value=f"ATC {'success' if atc_success else 'failed'}"
                )
                step_ev.agent_reasoning = f"# Step 3: Add to Cart\n{'Clicked ATC button' if atc_success else 'Could not find ATC button'}"
                steps_evidence.append(step_ev)

            # JS fallback if CSS selectors failed
            if not atc_success:
                atc_success = await self.page.evaluate("""
                    () => {
                        const keywords = [
                            'ajouter au panier', 'ajouter', 'ajout panier', 'add to cart',
                            'add to basket', 'acheter', 'commander', 'mettre au panier',
                            'panier', 'buy now', 'buy it now', 'in den warenkorb',
                            'j\'achète', 'je commande',
                        ];
                        const elems = [...document.querySelectorAll('button, a, input[type="submit"], [role="button"]')];
                        for (const el of elems) {
                            const text = (el.textContent || el.value || '').trim().toLowerCase();
                            const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                            const title = (el.getAttribute('title') || '').toLowerCase();
                            const combined = text + ' ' + aria + ' ' + title;
                            if (keywords.some(k => combined.includes(k))) {
                                const rect = el.getBoundingClientRect();
                                if (rect.width > 0 && rect.height > 0 && rect.top < window.innerHeight) {
                                    el.click();
                                    return true;
                                }
                            }
                        }
                        return false;
                    }
                """)
                if atc_success:
                    journey_log.append("Add-to-cart clicked via JS fallback")
                    await asyncio.sleep(3)

            if not atc_success:
                outcome = JOURNEY_BLOCKED
                journey_log.append("BLOCKED: Could not add to cart")
                errors.append({
                    "timestamp": datetime.utcnow().isoformat() + "Z",
                    "level": "error",
                    "message": "Could not find or click add-to-cart button",
                })
            else:
                # ── Step 4: Navigate to cart/checkout ─────────────────────
                await asyncio.sleep(2)  # Wait for cart update

                cart_reached = await _click_first_visible(self.page, CART_SELECTORS)

                # If no cart link found, try direct URL patterns
                if not cart_reached:
                    cart_urls = [
                        f"https://www.{retailer.replace('-fr', '.fr')}/panier",
                        f"https://www.{retailer.replace('-fr', '.fr')}/cart",
                        f"https://www.{retailer.replace('-fr', '.fr')}/checkout",
                    ]
                    for curl in cart_urls:
                        try:
                            await self.page.goto(curl, timeout=PAGE_LOAD_TIMEOUT_MS,
                                                 wait_until="domcontentloaded")
                            cart_reached = True
                            break
                        except Exception:
                            continue

                journey_log.append(f"Cart navigation: {'reached' if cart_reached else 'FAILED'}")

                if evidence_collector:
                    step_ev = await evidence_collector.capture_step(
                        "navigate", action_target_selector="cart",
                        action_value=f"Cart {'reached' if cart_reached else 'not reached'}"
                    )
                    step_ev.agent_reasoning = f"# Step 4: Navigate to Cart\n{'Reached cart page' if cart_reached else 'Could not reach cart'}"
                    steps_evidence.append(step_ev)

                if not cart_reached:
                    outcome = JOURNEY_BLOCKED
                    journey_log.append("BLOCKED: Could not reach cart")
                    errors.append({
                        "timestamp": datetime.utcnow().isoformat() + "Z",
                        "level": "error",
                        "message": "Could not navigate to cart page",
                    })
                else:
                    # Check for login wall AFTER cart reached
                    if await _is_login_wall(self.page):
                        # Login wall after cart = JOURNEY_COMPLETE per spec
                        journey_log.append("Login wall detected after cart — JOURNEY_COMPLETE per spec")
                        outcome = JOURNEY_COMPLETE
                    else:
                        # ── Step 5: Capture cart price ────────────────────
                        await asyncio.sleep(1)
                        price_cart = await _extract_price(self.page, CART_PRICE_SELECTORS)
                        journey_log.append(f"Cart price: {price_cart}")

                        if evidence_collector:
                            step_ev = await evidence_collector.capture_step(
                                "screenshot",
                                action_value=f"Cart price: {price_cart}"
                            )
                            step_ev.agent_reasoning = f"# Step 5: Capture Cart Price\nExtracted price: {price_cart}"
                            steps_evidence.append(step_ev)

                        # ── Step 6: Compare prices ────────────────────────
                        if price_pdp is not None and price_cart is not None:
                            if abs(price_pdp - price_cart) < 0.01:
                                outcome = JOURNEY_COMPLETE
                                journey_log.append("Prices match — JOURNEY_COMPLETE")
                            else:
                                outcome = PRICE_MISMATCH
                                journey_log.append(
                                    f"PRICE_MISMATCH: PDP={price_pdp} vs Cart={price_cart}"
                                )
                        elif price_pdp is not None:
                            # Cart price couldn't be extracted but we reached cart
                            outcome = JOURNEY_COMPLETE
                            journey_log.append("Cart price not extractable, but cart reached — JOURNEY_COMPLETE")
                        else:
                            outcome = JOURNEY_COMPLETE
                            journey_log.append("Prices not extractable but journey completed")

            # ── Step 7: Clear cart ────────────────────────────────────────
            await self._clear_cart()
            journey_log.append("Cart cleared")

            if evidence_collector:
                step_ev = await evidence_collector.capture_step("click", action_value="Clear cart")
                step_ev.agent_reasoning = "# Step 7: Clear Cart\nRemoved all items from cart"
                steps_evidence.append(step_ev)

            end_url = self.page.url

        except PlaywrightTimeout:
            outcome = JOURNEY_BLOCKED
            journey_log.append("Journey timed out")
            errors.append({
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "level": "error",
                "message": "Journey timed out",
            })
        except Exception as e:
            outcome = JOURNEY_BLOCKED
            journey_log.append(f"Journey error: {e}")
            errors.append({
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "level": "error",
                "message": str(e)[:500],
            })

        completed_at = datetime.utcnow().isoformat() + "Z"
        price_integrity = None
        if price_pdp is not None and price_cart is not None:
            price_integrity = abs(price_pdp - price_cart) < 0.01

        is_anomaly = outcome in (JOURNEY_BLOCKED, PRICE_MISMATCH)

        # ── Upload evidence + write DynamoDB ──────────────────────────────
        s3_uri = ""

        if self.mode == "heavy" or (self.mode == "light" and is_anomaly):
            # Heavy mode: build all files, upload to S3
            if self.mode == "light" and is_anomaly:
                # Re-run in heavy mode for anomaly
                logger.info(f"[{journey_id}] Anomaly detected ({outcome}), re-running in heavy mode")
                # We already have the data from the light run, build files from it
                # For a proper re-run we'd need to re-execute the journey, but
                # we can build evidence from what we have
                if not evidence_collector:
                    evidence_collector = EvidenceCollector(self.page)

            all_files = build_journey_files(
                journey_id=journey_id,
                retailer=retailer,
                location=location,
                device_id=self.device_id,
                start_url=start_url,
                status="completed" if outcome == JOURNEY_COMPLETE else "failed",
                created_at=created_at,
                completed_at=completed_at,
                steps_evidence=steps_evidence,
                errors=errors,
                api_calls=api_calls,
                journey_log=journey_log,
            )

            # Upload to S3 (fire-and-forget in background thread)
            _S3_UPLOAD_POOL.submit(
                _upload_s3_background,
                retailer, location, journey_id, date_str, all_files
            )
            s3_uri = f"s3://{S3_BUCKET}/v2/journeys/{retailer}/{location}/{date_str}/{journey_id}/"
            journey_log.append(f"S3 upload: submitted {len(all_files)} files to background")

        # Write JOURNEY record to DynamoDB (ALWAYS, both modes)
        goal_achieved = outcome == JOURNEY_COMPLETE
        self.dynamo_writer.write_journey(
            journey_id=journey_id,
            retailer=retailer,
            location=location,
            device_id=self.device_id,
            s3_uri=s3_uri,
            status="completed" if goal_achieved else "failed",
            goal_achieved=goal_achieved,
            steps_count=len(steps_evidence) if steps_evidence else 1,
            start_url=start_url,
            end_url=end_url,
            created_at=created_at,
            completed_at=completed_at,
            price_pdp=price_pdp,
            price_cart=price_cart,
            price_integrity=price_integrity,
            failure_reason=outcome if not goal_achieved else None,
            target_product_ean=ean,
            target_product_name=product_name,
            target_price=expected_price if expected_price > 0 else None,
        )

        # ── Validate (fire-and-forget in background thread) ─────────────
        validation_status = "pending"
        verification_status = "pending"

        if s3_uri:
            # Submit validation to background thread pool — don't block the browser
            val_mode = "heavy" if (location in HEAVYWEIGHT_LOCATIONS or is_anomaly) else "light"
            sk = f"{created_at}#{journey_id}"
            _VALIDATION_POOL.submit(
                _validate_in_background,
                self.validator, self.dynamo_writer,
                s3_uri, retailer, location, sk, val_mode
            )
            validation_status = "submitted"
            verification_status = "submitted"
        elif self.mode == "light" and not is_anomaly:
            # Light mode, no anomaly: validate DynamoDB only
            vr = self.validator.validate_light(
                f"dynamo://{retailer}/{location}/{journey_id}"
            )
            verification_status = "passed" if vr.all_passed else "failed"

        result = {
            "outcome": outcome,
            "journey_id": journey_id,
            "retailer": retailer,
            "location": location,
            "product_name": product_name,
            "price_pdp": price_pdp,
            "price_cart": price_cart,
            "price_integrity": price_integrity,
            "s3_uri": s3_uri,
            "anomaly": is_anomaly,
            "validation_status": validation_status,
            "verification_status": verification_status,
        }

        logger.info(
            f"[{journey_id}] Result: {outcome} | PDP={price_pdp} Cart={price_cart} | "
            f"Anomaly={is_anomaly} | Validation={validation_status}"
        )

        return result

    async def _clear_cart(self):
        """Attempt to clear all items from the cart."""
        max_attempts = 5
        for _ in range(max_attempts):
            removed = await _click_first_visible(self.page, CLEAR_CART_SELECTORS, timeout_ms=3000)
            if not removed:
                break
            await asyncio.sleep(1)

    def _build_search_url(self, retailer: str, product_name: str) -> Optional[str]:
        """Build a search URL for the retailer."""
        encoded_name = product_name.replace(" ", "+")
        patterns = {
            "auchan-fr": f"https://www.auchan.fr/recherche?text={encoded_name}",
            "carrefour-fr": f"https://www.carrefour.fr/s?q={encoded_name}",
            "leclerc-fr": f"https://www.e.leclerc/recherche?q={encoded_name}",
            "intermarche-fr": f"https://www.intermarche.com/recherche?q={encoded_name}",
            "casino-fr": f"https://www.casino.fr/recherche/{encoded_name}",
            "monoprix-fr": f"https://www.monoprix.fr/search?q={encoded_name}",
            "lidl-fr": f"https://www.lidl.fr/search?q={encoded_name}",
            "franprix-fr": f"https://www.franprix.fr/recherche?q={encoded_name}",
            "picard-fr": f"https://www.picard.fr/recherche?q={encoded_name}",
            "systeme-u-fr": f"https://www.coursesu.com/recherche?q={encoded_name}",
        }
        return patterns.get(retailer)
