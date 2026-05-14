"""
Single Retailer Extractor
Extracts ALL products from one retailer website.
One Camoufox browser context per retailer.
Saves products to DynamoDB IMMEDIATELY as extracted.
"""
import asyncio
import time
import logging
from typing import List, Tuple, Optional

from config import PAGE_LOAD_TIMEOUT, SCROLL_PAUSE, MAX_PAGES_PER_CATEGORY
from stall_detector import check_stall

logger = logging.getLogger("extractor")


# ── Category Discovery JS ────────────────────────────────────────────────
DISCOVER_CATEGORIES_JS = """
() => {
    const cats = [];
    const seen = new Set();
    const domain = window.location.hostname;
    const baseDomain = domain.replace(/^www\\./, '');

    const catPatterns = [
        /\\/categorie/i, /\\/category/i, /\\/rayon/i,
        /\\/univers/i, /\\/famille/i, /\\/rubrique/i,
        /\\/catalogue/i, /\\/collection/i,
        /\\/shop\\//i, /\\/boutique\\//i,
        /\\/c\\//i, /\\/r\\//i,
        /-C-\\d/i, /-R\\d/i, /-r\\d/i, /\\/l\\//i,
    ];
    const excludeUrl = [
        /\\/panier/i, /\\/cart/i, /\\/compte/i, /\\/account/i,
        /\\/login/i, /\\/register/i, /\\/aide/i, /\\/help/i,
        /\\/contact/i, /\\/about/i, /\\/mentions/i, /\\/cgv/i,
        /\\/politique/i, /\\/privacy/i, /\\/cookie/i,
        /\\/blog/i, /\\/magazine/i, /\\/guide/i,
        /\\/magasin/i, /\\/store/i, /\\/click-collect/i,
        /javascript:/i, /mailto:/i, /tel:/i, /#$/,
        /\\/recherche/i, /\\/search/i,
        /\\/favoris/i, /\\/wishlist/i, /\\/commande/i, /\\/order/i,
        /\\/retour/i, /\\/return/i, /\\/message/i, /\\/avoir/i,
        /\\/adresse/i, /\\/address/i, /\\/mon-/i, /\\/my-/i,
        /\\/profil/i, /\\/profile/i, /\\/newsletter/i,
        /\\/faq/i, /\\/conditions/i, /\\/livraison/i, /\\/delivery/i,
    ];
    const excludeText = ['mon', 'mes', 'compte', 'favoris', 'panier',
        'connexion', 'commande', 'inscription', 'se connecter',
        'mon espace', 'mes commandes', 'deconnexion'];

    function isValid(url, name) {
        try { const h = new URL(url).hostname;
            if (h !== domain && !h.endsWith('.' + baseDomain)) return false;
        } catch(e) { return false; }
        if (excludeUrl.some(p => p.test(url))) return false;
        const ln = name.toLowerCase();
        if (excludeText.some(x => ln.includes(x))) return false;
        if (name.length < 2 || name.length > 80) return false;
        return true;
    }
    function addLink(a) {
        const href = a.href;
        if (!href || !href.startsWith('http')) return;
        const url = href.split('?')[0].split('#')[0];
        if (seen.has(url)) return;
        const name = a.textContent.trim().replace(/\\s+/g, ' ');
        if (!isValid(url, name)) return;
        seen.add(url);
        cats.push([url, name]);
    }
    // Strategy 1: nav/menu
    ['nav a[href]', 'header a[href]', '[class*="menu"] a[href]',
     '[class*="Menu"] a[href]', '[class*="nav"] a[href]',
     '[role="navigation"] a[href]', '[class*="categor"] a[href]'
    ].forEach(sel => {
        try { document.querySelectorAll(sel).forEach(addLink); } catch(e) {}
    });
    // Strategy 2: category URL patterns
    if (cats.length < 5) {
        document.querySelectorAll('a[href]').forEach(a => {
            const href = a.href;
            if (!href || !href.startsWith('http')) return;
            const url = href.split('?')[0].split('#')[0];
            if (seen.has(url)) return;
            if (!catPatterns.some(p => p.test(url))) return;
            addLink(a);
        });
    }
    // Strategy 3: any link with path depth
    if (cats.length < 3) {
        document.querySelectorAll('a[href]').forEach(a => {
            const href = a.href;
            if (!href || !href.startsWith('http')) return;
            const url = href.split('?')[0].split('#')[0];
            if (seen.has(url)) return;
            try {
                const path = new URL(url).pathname;
                if (path === '/' || path.split('/').filter(Boolean).length < 1) return;
            } catch(e) { return; }
            addLink(a);
        });
    }
    return cats;
}
"""

# ── Product Extraction JS ────────────────────────────────────────────────
EXTRACT_PRODUCTS_JS = """
() => {
    const products = [];
    const seen = new Set();
    const domain = window.location.hostname;
    const baseDomain = domain.replace(/^www\\./, '');
    const excludePatterns = [
        /\\/panier/i, /\\/cart/i, /\\/compte/i, /\\/account/i,
        /\\/login/i, /\\/register/i, /\\/aide/i, /\\/help/i,
        /\\/contact/i, /\\/about/i, /\\/mentions/i, /\\/cgv/i,
        /\\/politique/i, /\\/privacy/i, /\\/cookie/i,
        /\\/blog/i, /\\/magazine/i, /\\/guide/i,
        /\\/magasin/i, /\\/store-locator/i,
        /javascript:/i, /mailto:/i, /tel:/i, /\\/#$/,
        /\\/categorie/i, /\\/category/i, /\\/rayon/i,
        /\\/recherche/i, /\\/search/i,
    ];
    function extract(a) {
        const href = a.href;
        if (!href || !href.startsWith('http')) return null;
        const url = href.split('?')[0].split('#')[0];
        if (seen.has(url)) return null;
        try { const h = new URL(url).hostname;
            if (h !== domain && !h.endsWith('.' + baseDomain)) return null;
        } catch(e) { return null; }
        if (excludePatterns.some(p => p.test(url))) return null;
        seen.add(url);
        const card = a.closest('article, li, [class*="product"], [class*="item"], [data-product], [data-sku]') || a.parentElement;
        const text = card ? card.textContent : '';
        const priceMatch = text.match(/(\\d+)[,.]?(\\d{2})?\\s*\\u20ac/) || text.match(/\\u20ac\\s*(\\d+)[,.]?(\\d{2})?/);
        let name = '';
        if (card) {
            const t = card.querySelector('h2, h3, h4, [class*="title"], [class*="name"], [class*="label"], [class*="designation"]');
            if (t) name = t.textContent.trim();
        }
        if (name.length < 3) name = a.textContent.trim();
        if (name.length < 3 && a.querySelector('img')) name = a.querySelector('img').alt || '';
        name = name.replace(/\\s+/g, ' ').trim();
        if (name.length > 200) name = name.substring(0, 200);
        // Reject garbage: HTML, CSS, JS, encoded data
        if (name.length < 3) return null;
        if (name.includes('{') && name.includes('}')) return null;
        if (/<[a-z].*>/i.test(name)) return null;
        if (/document\\.|window\\.|function\\(|querySelectorAll|querySelector|getElementById|addEventListener|setTimeout|console\\.|var |const |let |=>/i.test(name)) return null;
        if (/^(http|data:|javascript:)/i.test(name)) return null;
        // Reject if mostly non-alpha (code/selectors)
        const alphaCount = (name.match(/[a-zA-ZÀ-ÿ]/g) || []).length;
        if (name.length > 10 && alphaCount / name.length < 0.4) return null;
        const codeChars = (name.match(/[{}\\[\\]();=><|\\\\`~^]/g) || []).length;
        if (codeChars > 2) return null;
        return {
            url: url, name: name,
            price: priceMatch ? parseFloat((priceMatch[1]||'0') + '.' + (priceMatch[2]||'00')) : 0,
        };
    }
    }
    // Pass 1: product cards
    for (const sel of ['[class*="product"]', '[class*="Product"]',
        '[class*="item-card"]', '[data-product]', '[data-sku]',
        'article', '.grid-item', '.card', '[class*="tile"]']) {
        const cards = document.querySelectorAll(sel);
        if (cards.length >= 3) {
            cards.forEach(c => {
                const link = c.querySelector('a[href]');
                if (link) { const p = extract(link); if (p) products.push(p); }
            });
            if (products.length >= 3) break;
        }
    }
    // Pass 2: any link with price
    if (products.length < 3) {
        document.querySelectorAll('a[href]').forEach(a => {
            const p = extract(a);
            if (p && p.price > 0) products.push(p);
        });
    }
    return products;
}
"""


class RetailerExtractor:
    """Extracts all products from a single retailer."""

    def __init__(self, slug: str, url: str, location: str, browser, save_fn=None):
        self.slug = slug
        self.url = url
        self.location = location
        self._browser = browser
        self._save_fn = save_fn  # Called immediately for each batch of products
        self._context = None
        self._page = None
        self.products_found = 0
        self.categories_crawled = 0

    async def extract(self) -> List[dict]:
        """Run full extraction. Returns list of products."""
        try:
            self._context = await self._browser.new_context(
                viewport={"width": 1920, "height": 1080},
                locale="fr-FR",
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            self._page = await self._context.new_page()
            self._page.on("dialog", lambda d: asyncio.ensure_future(d.accept()))

            # 1. Navigate
            await self._page.goto(
                self.url, timeout=PAGE_LOAD_TIMEOUT,
                wait_until="domcontentloaded",
            )
            await asyncio.sleep(2)

            # 2. Dismiss consent
            await self._dismiss_consent()

            # 3. Discover categories
            categories = await self._page.evaluate(DISCOVER_CATEGORIES_JS)
            logger.info(f"[{self.slug}] Discovered {len(categories)} categories")

            # 4. Crawl all categories — save products IMMEDIATELY
            all_products = []
            visited = set()

            for cat_url, cat_name in categories:
                clean = cat_url.split("?")[0].split("#")[0]
                if clean in visited:
                    continue
                visited.add(clean)

                try:
                    await self._page.goto(
                        cat_url, timeout=PAGE_LOAD_TIMEOUT,
                        wait_until="domcontentloaded",
                    )
                    await asyncio.sleep(2)
                    products = await self._extract_with_pagination()
                    if products:
                        # Save to DynamoDB immediately
                        if self._save_fn:
                            self._save_fn(products)
                        all_products.extend(products)
                        self.products_found = len(all_products)
                        self.categories_crawled += 1
                        logger.info(f"[{self.slug}] Category '{cat_name}': {len(products)} products (saved)")

                    # Subcategories
                    sub_cats = await self._page.evaluate(DISCOVER_CATEGORIES_JS)
                    for sub_url, sub_name in sub_cats:
                        sc = sub_url.split("?")[0].split("#")[0]
                        if sc in visited:
                            continue
                        visited.add(sc)
                        try:
                            await self._page.goto(
                                sub_url, timeout=PAGE_LOAD_TIMEOUT,
                                wait_until="domcontentloaded",
                            )
                            await asyncio.sleep(2)
                            sp = await self._extract_with_pagination()
                            if sp:
                                # Save to DynamoDB immediately
                                if self._save_fn:
                                    self._save_fn(sp)
                                all_products.extend(sp)
                                self.products_found = len(all_products)
                                self.categories_crawled += 1
                                logger.info(f"[{self.slug}]   Sub '{sub_name}': {len(sp)} products (saved)")
                        except Exception:
                            continue

                except Exception as e:
                    logger.warning(f"[{self.slug}] Category '{cat_name}' failed: {str(e)[:100]}")

            return all_products

        finally:
            await self._cleanup()

    async def _cleanup(self):
        try:
            if self._page and not self._page.is_closed():
                await self._page.close()
            if self._context:
                await self._context.close()
        except Exception:
            pass
        self._page = None
        self._context = None

    async def _dismiss_consent(self):
        for sel in [
            '[id*="accept"]', '[class*="accept"]',
            'button:has-text("Accepter")', 'button:has-text("Tout accepter")',
            'button:has-text("J\'accepte")', 'button:has-text("OK")',
            'button:has-text("Continuer")',
        ]:
            try:
                btn = self._page.locator(sel).first
                if await btn.count() > 0:
                    await btn.click(timeout=3000)
                    return
            except Exception:
                continue

    async def _extract_with_pagination(self) -> List[dict]:
        all_products = []
        for _ in range(MAX_PAGES_PER_CATEGORY):
            for _ in range(8):
                await self._page.evaluate("window.scrollBy(0, 800)")
                await asyncio.sleep(SCROLL_PAUSE)

            products = await self._page.evaluate(EXTRACT_PRODUCTS_JS)
            if not products:
                break

            existing = set(p.get("url") for p in all_products)
            new = [p for p in products if p.get("url") not in existing]
            if not new:
                break
            all_products.extend(new)

            if not await self._go_next():
                break
            await asyncio.sleep(2)
        return all_products

    async def _go_next(self) -> bool:
        for sel in [
            'button:has-text("Voir plus")', 'button:has-text("Charger plus")',
            'button:has-text("Afficher plus")', 'button:has-text("Load more")',
            '[class*="load-more"]', '[class*="loadMore"]',
            'button:has-text("Suivant")', 'a:has-text("Suivant")',
        ]:
            try:
                btn = self._page.locator(sel).first
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click()
                    await asyncio.sleep(2)
                    return True
            except Exception:
                continue
        for sel in [
            'a[rel="next"]', '[class*="next"] a', 'a[aria-label*="Suivant"]',
            'li.next a', '.pagination a:last-child',
            'a:has-text("Page suivante")',
        ]:
            try:
                link = self._page.locator(sel).first
                if await link.count() > 0 and await link.is_visible():
                    old = self._page.url
                    await link.click()
                    await asyncio.sleep(2)
                    if self._page.url != old:
                        return True
            except Exception:
                continue
        return False

    def get_page(self):
        """Return page reference for stall detector."""
        return self._page
