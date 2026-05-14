"""
Opus-powered product extractor.

Uses Bedrock Claude Opus 4.6 to:
1. Identify real products from page HTML
2. Extract complete product data (name, price, category hierarchy, etc.)
3. Validate that extracted data is a real product

Flow: Browser loads page → capture HTML → send to Opus → validate → save
"""

import asyncio
import json
import logging
import re
import time
from typing import List, Optional, Dict, Any

import boto3

logger = logging.getLogger(__name__)

BEDROCK_MODEL_ID = "eu.anthropic.claude-opus-4-6-v1"
BEDROCK_REGION = "eu-west-3"

# Max HTML chars to send to Opus (avoid token limits)
MAX_HTML_CHARS = 80_000

EXTRACTION_PROMPT = """You are a product data extractor for French e-commerce websites.

Given this HTML from a product listing or category page on {retailer_name} ({retailer_url}), extract ALL real products visible on the page.

For EACH product, extract:
- category: Top-level category (e.g. "Alimentaire", "Électroménager")
- subcategories: Full hierarchy as array (e.g. ["Alimentaire", "Épicerie salée", "Conserves"])
- name: Exact product name as shown on the page
- reference: SKU, EAN, product ID, or reference number (from URL, data attributes, or page content)
- url: Full product page URL (absolute URL, not relative)
- description: Product description if visible (can be short/truncated on listing pages)
- price: Current price in EUR (number only, e.g. 12.99)
- promo_price: Promotional/sale price if different from regular price (null if no promo)
- brand: Brand name
- image_url: Main product image URL (absolute)
- reviews_count: Number of reviews (0 if not shown)
- reviews_avg: Average review score out of 5 (null if not shown)
- trust_signals: Array of badges/certifications (e.g. ["Bio", "Made in France", "Nutri-Score A"])

CRITICAL RULES:
1. ONLY extract REAL PRODUCTS — items you can actually buy
2. NEVER extract: navigation links, category names, banners, ads, footer links, CSS, JS, HTML tags
3. If a product's name looks like code/HTML/CSS/JS, SKIP IT
4. Price must be a valid number > 0 (if no price visible, set to null)
5. URL must be a valid product page URL on this retailer's domain
6. If the page has no real products (e.g. it's a category listing with subcategories only), return empty array

Return ONLY a JSON array. No markdown, no explanation. Example:
[{{"category": "Alimentaire", "subcategories": ["Alimentaire", "Boissons", "Café"], "name": "Café moulu Classique CARTE NOIRE", "reference": "P12345", "url": "https://www.example.com/p/cafe-moulu-P12345", "description": "Café moulu 100% Arabica, 250g", "price": 4.99, "promo_price": 3.49, "brand": "Carte Noire", "image_url": "https://www.example.com/img/P12345.jpg", "reviews_count": 42, "reviews_avg": 4.2, "trust_signals": ["Nutri-Score C"]}}]

If no products found, return: []

PAGE HTML:
{html}"""

# Lightweight JS to get page HTML and current URL/category info
CAPTURE_PAGE_JS = """
() => {
    // Get visible product area HTML (avoid nav/footer/scripts)
    const main = document.querySelector('main, #main, [role="main"], .main-content, #content, .products, .product-list, .product-grid, [class*="product-list"], [class*="ProductList"]');
    let html = '';
    if (main) {
        html = main.innerHTML;
    } else {
        // Fallback: get body but strip scripts, styles, nav, footer
        const clone = document.body.cloneNode(true);
        clone.querySelectorAll('script, style, nav, footer, header, [role="navigation"], [role="banner"], [class*="cookie"], [class*="modal"], [class*="popup"]').forEach(el => el.remove());
        html = clone.innerHTML;
    }
    
    // Get breadcrumb for category hierarchy
    const breadcrumb = [];
    document.querySelectorAll('[class*="breadcrumb"] a, [class*="Breadcrumb"] a, nav[aria-label="breadcrumb"] a, .breadcrumb a').forEach(a => {
        const text = a.textContent.trim();
        if (text && text !== 'Accueil' && text !== 'Home' && text.length > 1) {
            breadcrumb.push(text);
        }
    });
    
    // Get page title/heading
    const heading = document.querySelector('h1')?.textContent?.trim() || '';
    
    return {
        html: html.substring(0, """ + str(MAX_HTML_CHARS) + """),
        url: window.location.href,
        breadcrumb: breadcrumb,
        heading: heading,
        productCount: document.querySelectorAll('[class*="product"], [class*="Product"], [data-product], article').length,
    };
}
"""


class OpusExtractor:
    """Extracts products using Bedrock Opus 4.6 for validation."""

    def __init__(self, slug: str, url: str, location: str, browser, save_fn=None):
        self.slug = slug
        self.url = url
        self.location = location
        self._browser = browser
        self._page = None
        self._save_fn = save_fn
        self.products_found = 0
        self.categories_crawled = 0
        
        # Bedrock client
        self._bedrock = boto3.client(
            "bedrock-runtime",
            region_name=BEDROCK_REGION,
        )

    async def extract(self) -> List[dict]:
        """Run full extraction with Opus validation."""
        context = await self._browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale="fr-FR",
        )
        self._page = await context.new_page()

        try:
            # Navigate to retailer homepage
            logger.info(f"[{self.slug}] Starting Opus extraction from {self.url}")
            try:
                await self._page.goto(self.url, timeout=30000, wait_until="domcontentloaded")
            except Exception as e:
                logger.warning(f"[{self.slug}] Homepage load failed: {e}")
                return []

            await asyncio.sleep(2)
            await self._dismiss_popups()

            # Discover category URLs
            categories = await self._discover_categories()
            logger.info(f"[{self.slug}] Discovered {len(categories)} categories")

            all_products = []
            visited = set()

            for cat_url, cat_name in categories:
                clean = cat_url.split("?")[0].split("#")[0]
                if clean in visited:
                    continue
                visited.add(clean)

                try:
                    products = await self._extract_category(cat_url, cat_name)
                    if products:
                        # Save immediately
                        if self._save_fn:
                            self._save_fn(products)
                        all_products.extend(products)
                        self.products_found = len(all_products)
                        self.categories_crawled += 1
                        logger.info(f"[{self.slug}] Category '{cat_name}': {len(products)} products (Opus validated)")
                except Exception as e:
                    logger.warning(f"[{self.slug}] Category '{cat_name}' failed: {e}")
                    continue

            logger.info(f"[{self.slug}] DONE: {len(all_products)} total products, {self.categories_crawled} categories")
            return all_products

        finally:
            await context.close()

    async def _extract_category(self, url: str, name: str) -> List[dict]:
        """Extract products from a single category page using Opus."""
        try:
            await self._page.goto(url, timeout=30000, wait_until="domcontentloaded")
        except Exception as e:
            logger.warning(f"[{self.slug}] Page load failed for {name}: {e}")
            return []

        await asyncio.sleep(2)
        await self._dismiss_popups()

        all_products = []
        page_num = 0
        max_pages = 20  # Safety limit

        while page_num < max_pages:
            page_num += 1

            # Capture page HTML
            try:
                page_data = await self._page.evaluate(CAPTURE_PAGE_JS)
            except Exception as e:
                logger.warning(f"[{self.slug}] JS capture failed: {e}")
                break

            if not page_data or not page_data.get("html"):
                break

            # Send to Opus for extraction
            products = await self._opus_extract(page_data, name)
            if products:
                all_products.extend(products)

            # Try pagination
            has_next = await self._click_next_page()
            if not has_next:
                break

            await asyncio.sleep(2)

        return all_products

    async def _opus_extract(self, page_data: dict, category_name: str) -> List[dict]:
        """Send page HTML to Bedrock Opus 4.6 for product extraction."""
        html = page_data.get("html", "")
        if len(html) < 100:
            return []

        prompt = EXTRACTION_PROMPT.format(
            retailer_name=self.slug,
            retailer_url=self.url,
            html=html[:MAX_HTML_CHARS],
        )

        try:
            def _call_bedrock():
                return self._bedrock.invoke_model(
                    modelId=BEDROCK_MODEL_ID,
                    contentType="application/json",
                    accept="application/json",
                    body=json.dumps({
                        "anthropic_version": "bedrock-2023-05-31",
                        "max_tokens": 16000,
                        "messages": [
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": 0,
                    }),
                )

            response = await asyncio.to_thread(_call_bedrock)
            result = json.loads(response["body"].read())
            text = result.get("content", [{}])[0].get("text", "")

            # Parse JSON from response
            # Strip any markdown code blocks
            text = text.strip()
            if text.startswith("```"):
                text = re.sub(r"^```\w*\n?", "", text)
                text = re.sub(r"\n?```$", "", text)
            text = text.strip()

            products = json.loads(text)
            if not isinstance(products, list):
                return []

            # Python validation gate (Gate 3)
            valid_products = []
            for p in products:
                if self._validate_product(p):
                    # Ensure retailer and location
                    p["retailer"] = self.slug
                    p["location"] = self.location
                    # Use breadcrumb if category missing
                    if not p.get("subcategories") and page_data.get("breadcrumb"):
                        p["subcategories"] = page_data["breadcrumb"]
                    if not p.get("category") and p.get("subcategories"):
                        p["category"] = p["subcategories"][0]
                    valid_products.append(p)

            return valid_products

        except Exception as e:
            logger.warning(f"[{self.slug}] Opus extraction failed: {e}")
            return []

    def _validate_product(self, p: dict) -> bool:
        """Gate 3: Python validation of product fields."""
        name = p.get("name", "")
        url = p.get("url", "")

        # Must have name and URL
        if not name or len(name) < 3:
            return False
        if not url or not url.startswith("http"):
            return False

        # Reject garbage names
        if "<" in name and ">" in name:
            return False
        if "{" in name and "}" in name:
            return False
        for junk in ["document.", "window.", "function(", "querySelectorAll",
                     "querySelector", "getElementById", ".forEach("]:
            if junk in name:
                return False

        # Must have some alphabetic characters
        alpha = sum(1 for c in name if c.isalpha())
        if len(name) > 5 and alpha / len(name) < 0.3:
            return False

        return True

    async def _discover_categories(self) -> List[tuple]:
        """Discover category URLs from the retailer's navigation."""
        try:
            categories = await self._page.evaluate("""
            () => {
                const cats = [];
                const seen = new Set();
                const domain = window.location.hostname;
                
                // Look in nav menus, sidebars, category links
                const selectors = [
                    'nav a[href]',
                    '[class*="menu"] a[href]',
                    '[class*="Menu"] a[href]',
                    '[class*="category"] a[href]',
                    '[class*="Category"] a[href]',
                    '[class*="rayon"] a[href]',
                    '[class*="department"] a[href]',
                    '.sidebar a[href]',
                ];
                
                const excludePatterns = [
                    /\\/panier/i, /\\/cart/i, /\\/compte/i, /\\/account/i,
                    /\\/login/i, /\\/register/i, /\\/aide/i, /\\/help/i,
                    /\\/contact/i, /\\/about/i, /\\/mentions/i, /\\/cgv/i,
                    /\\/politique/i, /\\/privacy/i, /\\/cookie/i,
                    /\\/blog/i, /\\/magazine/i, /\\/guide/i,
                    /\\/magasin/i, /\\/store-locator/i,
                    /javascript:/i, /mailto:/i, /tel:/i,
                    /\\/recherche/i, /\\/search/i,
                    /\\.pdf$/i, /\\.jpg$/i, /\\.png$/i,
                    /#$/,
                ];
                
                for (const sel of selectors) {
                    document.querySelectorAll(sel).forEach(a => {
                        const href = a.href;
                        if (!href || !href.startsWith('http')) return;
                        const url = href.split('?')[0].split('#')[0];
                        if (seen.has(url)) return;
                        try {
                            const h = new URL(url).hostname;
                            if (h !== domain && !h.endsWith('.' + domain.replace(/^www\\./, ''))) return;
                        } catch(e) { return; }
                        if (excludePatterns.some(p => p.test(url))) return;
                        seen.add(url);
                        const text = a.textContent.trim();
                        if (text && text.length > 1 && text.length < 100) {
                            cats.push([url, text]);
                        }
                    });
                }
                return cats;
            }
            """)
            return categories or []
        except Exception as e:
            logger.warning(f"[{self.slug}] Category discovery failed: {e}")
            return []

    async def _click_next_page(self) -> bool:
        """Try to click next page button. Returns True if successful."""
        try:
            for selector in [
                'a:has-text("Suivant")', 'a:has-text("Page suivante")',
                'a:has-text("Next")', 'button:has-text("Suivant")',
                '[class*="next"] a', '[class*="Next"] a',
                'a[rel="next"]', 'li.next a', '.pagination .next a',
                'a[aria-label="Next"]', 'a[aria-label="Page suivante"]',
            ]:
                try:
                    elem = await self._page.query_selector(selector)
                    if elem and await elem.is_visible():
                        await elem.click()
                        await asyncio.sleep(2)
                        return True
                except Exception:
                    continue
            return False
        except Exception:
            return False

    async def _dismiss_popups(self):
        """Dismiss cookie/consent/newsletter popups."""
        for selector in [
            'button:has-text("Accepter")', 'button:has-text("Accept")',
            'button:has-text("J\'accepte")', 'button:has-text("Tout accepter")',
            'button:has-text("OK")', 'button:has-text("Fermer")',
            'button:has-text("Continuer")', '[id*="cookie"] button',
            '[class*="cookie"] button', '[class*="consent"] button',
            '[class*="Cookie"] button', '[class*="Consent"] button',
        ]:
            try:
                elem = await self._page.query_selector(selector)
                if elem and await elem.is_visible():
                    await elem.click()
                    await asyncio.sleep(0.5)
                    break
            except Exception:
                continue
