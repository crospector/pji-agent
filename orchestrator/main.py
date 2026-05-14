#!/usr/bin/env python3
"""
Standalone Orchestrator — docker compose up and walk away.

Layer 0: Resource cleanup
Layer 1: Location cycle (480 cities, state persisted)
Layer 2: Retailer queue (asyncio workers)
Layer 3: Single retailer extraction (Camoufox)
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional

import boto3

try:
    from camoufox.async_api import AsyncCamoufox
    HAS_CAMOUFOX = True
except ImportError:
    HAS_CAMOUFOX = False

from config import (
    DYNAMODB_TABLE, DYNAMODB_REGION, BROWSER_POOL_SIZE,
    WORKERS_PER_BROWSER, STATE_DIR, LOCATIONS_FILE,
    STALL_CHECK_INTERVAL, STALL_THRESHOLD,
)
from opus_extractor import OpusExtractor as RetailerExtractor
from stall_detector import check_stall
from dashboard import DashboardStats

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("orchestrator")

# Global dashboard instance (initialized once)
_dashboard: Optional[DashboardStats] = None

def get_dashboard() -> DashboardStats:
    global _dashboard
    if _dashboard is None:
        _dashboard = DashboardStats(DYNAMODB_TABLE, DYNAMODB_REGION)
    return _dashboard


# ── Layer 0: Cleanup ─────────────────────────────────────────────────────
def cleanup_orphans():
    """Kill orphan browser processes."""
    for name in ["camoufox", "firefox", "chrome", "chromium"]:
        try:
            subprocess.run(["pkill", "-f", name], capture_output=True, timeout=5)
        except Exception:
            pass
    logger.info("Cleaned up orphan processes")


# ── DynamoDB helpers ──────────────────────────────────────────────────────
def load_retailers(table) -> List[dict]:
    """Load all retailers from DynamoDB."""
    retailers = []
    resp = table.scan(
        FilterExpression="begins_with(PK, :pk)",
        ExpressionAttributeValues={":pk": "RETAILER#"},
    )
    retailers.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.scan(
            FilterExpression="begins_with(PK, :pk)",
            ExpressionAttributeValues={":pk": "RETAILER#"},
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        retailers.extend(resp.get("Items", []))

    result = []
    for item in retailers:
        slug = item.get("retailer_slug") or item["PK"].split("#")[1]
        # Get URL: prefer 'website' field (ETI retailers), then 'retailer_url', then construct from slug
        url = item.get("website", "") or item.get("retailer_url", "")
        if not url or not url.startswith("http"):
            # Construct URL from slug — handle common TLDs
            import re
            domain = re.sub(r"-(fr|com|net|org|eu|de|es|it|uk|be|nl|ch|shop|store|io|ma|re|bzh|vin|paris|boutique)$",
                           lambda m: "." + m.group(1), slug)
            url = f"https://www.{domain}"
        result.append({"slug": slug, "url": url})
    return result


def _is_valid_product_name(name: str) -> bool:
    """Reject garbage: HTML, CSS, JS, encoded data, etc."""
    if not name or len(name) < 3 or len(name) > 200:
        return False
    # Reject HTML tags
    if "<" in name and ">" in name:
        return False
    # Reject CSS (selectors, rules)
    if "{" in name and "}" in name:
        return False
    # Reject JS code
    for junk in ["document.", "window.", "function(", "var ", "const ", "let ",
                 "querySelectorAll", "querySelector", "getElementById",
                 "addEventListener", "setTimeout", "setInterval",
                 "console.log", "return ", ".forEach(", ".map(",
                 "prodImage", "container-", "wrapper"]:
        if junk in name:
            return False
    # Reject URLs stored as names
    if name.startswith("http://") or name.startswith("https://"):
        return False
    # Reject base64 / encoded data
    if name.startswith("data:") or "base64," in name:
        return False
    # Reject if mostly non-alpha (CSS selectors, encoded strings)
    alpha_count = sum(1 for c in name if c.isalpha())
    if len(name) > 10 and alpha_count / len(name) < 0.4:
        return False
    # Reject if it has too many special chars typical of code
    code_chars = sum(1 for c in name if c in "{}[]();=><|\\`~^")
    if code_chars > 2:
        return False
    return True


def save_products_batch(table, products: List[dict], slug: str, location: str) -> int:
    """Save Opus-validated products to DynamoDB with full schema."""
    if not products:
        return 0
    saved = 0
    ts = int(time.time() * 1000)
    now = datetime.utcnow().isoformat() + "Z"

    for i, p in enumerate(products):
        name = p.get("name", "")
        url = p.get("url", "")
        if not name or len(name) < 3 or not url:
            continue

        # Generate product ID from URL
        ref = p.get("reference", "")
        url_slug = url.split("/")[-1].split("?")[0].split("#")[0]
        product_id = ref if ref and len(ref) > 2 else url_slug if len(url_slug) > 2 else f"X{ts + i}"

        # Build rich product record
        item = {
            "PK": f"PRODUCT#{slug}#{product_id}",
            "SK": f"PRICE#{location}",
            "GSI4PK": f"PRICES_BY_LOCATION#{location}",
            "GSI4SK": f"{slug}#{product_id}",
            "record_type": "PRICE",
            "entity_type": "PRODUCT",
            "retailer": slug,
            "location": location,
            # Core product fields
            "name": name,
            "url": url,
            "price": str(p.get("price") or 0),
            "reference": ref,
            "brand": p.get("brand", ""),
            "description": p.get("description", ""),
            "image_url": p.get("image_url", ""),
            # Category hierarchy
            "category": p.get("category", ""),
            "subcategories": json.dumps(p.get("subcategories", []), ensure_ascii=False),
            # Pricing
            "promo_price": str(p.get("promo_price") or ""),
            # Reviews
            "reviews_count": str(p.get("reviews_count") or 0),
            "reviews_avg": str(p.get("reviews_avg") or ""),
            # Trust signals
            "trust_signals": json.dumps(p.get("trust_signals", []), ensure_ascii=False),
            # Metadata
            "extracted_at": now,
            "extraction_method": "opus_4.6",
        }

        # Remove empty string values
        item = {k: v for k, v in item.items() if v not in ("", None)}

        try:
            table.put_item(Item=item)
            saved += 1
        except Exception as e:
            logger.warning(f"[{slug}] Failed to save product {product_id}: {e}")

    # Update dashboard counters
    if saved > 0:
        try:
            get_dashboard().record_products_extracted(slug, location, saved)
        except Exception:
            pass  # Dashboard update is best-effort, never block extraction
    return saved


# ── Layer 1: State persistence ────────────────────────────────────────────
def load_state() -> dict:
    state_file = Path(STATE_DIR) / "cycle_state.json"
    if state_file.exists():
        with open(state_file) as f:
            return json.load(f)
    return {"completed_locations": [], "current_cycle": 0}


def save_state(state: dict):
    Path(STATE_DIR).mkdir(parents=True, exist_ok=True)
    state_file = Path(STATE_DIR) / "cycle_state.json"
    with open(state_file, "w") as f:
        json.dump(state, f, indent=2)


def save_location_status(location: str, status: dict):
    Path(STATE_DIR).mkdir(parents=True, exist_ok=True)
    f = Path(STATE_DIR) / f"status_{location}.json"
    with open(f, "w") as fh:
        json.dump(status, fh, indent=2)


# ── Layer 1: Location cycle ──────────────────────────────────────────────
def load_locations() -> List[str]:
    """Load locations from file."""
    p = Path(LOCATIONS_FILE)
    if p.exists():
        return [l.strip() for l in p.read_text().splitlines() if l.strip()]
    return ["lille"]


# ── Layer 2: Worker pool ─────────────────────────────────────────────────
async def worker(
    worker_id: int,
    queue: asyncio.Queue,
    browser_pool: list,
    table,
    location: str,
    results: list,
    lock: asyncio.Lock,
):
    """Pull retailers from queue, extract, save."""
    while True:
        try:
            retailer = await asyncio.wait_for(queue.get(), timeout=2)
        except asyncio.TimeoutError:
            if queue.empty():
                break
            continue
        except asyncio.CancelledError:
            break

        slug = retailer["slug"]
        url = retailer["url"]
        browser = browser_pool[worker_id % len(browser_pool)]

        # Save function — called immediately for each batch of products
        saved_count = [0]
        def save_fn(products):
            n = save_products_batch(table, products, slug, location)
            saved_count[0] += n

        extractor = RetailerExtractor(slug, url, location, browser, save_fn=save_fn)
        status = {"slug": slug, "status": "failed", "products": 0, "saved": 0, "error": None}
        start = time.time()

        try:
            # Start extraction with progress watchdog
            task = asyncio.ensure_future(extractor.extract())
            last_progress_val = 0
            last_progress_time = asyncio.get_event_loop().time()

            while not task.done():
                await asyncio.sleep(STALL_CHECK_INTERVAL)
                now = asyncio.get_event_loop().time()
                current = extractor.products_found + extractor.categories_crawled

                if current > last_progress_val:
                    last_progress_val = current
                    last_progress_time = now
                elif now - last_progress_time > STALL_THRESHOLD:
                    # No progress — check if actual impasse
                    page = extractor.get_page()
                    reason = await check_stall(page, slug)
                    if reason:
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
                        status["status"] = "stalled"
                        status["error"] = reason
                        status["products"] = extractor.products_found
                        logger.warning(f"[{slug}] Stalled: {reason}")
                        break
                    else:
                        # Page OK, just slow — reset
                        last_progress_time = now

            if task.done() and not task.cancelled():
                try:
                    products = task.result()
                    # Products already saved immediately during extraction
                    status["status"] = "completed"
                    status["products"] = len(products)
                    status["saved"] = saved_count[0]
                    logger.info(f"[{slug}] Completed: {len(products)} products, {saved_count[0]} saved to DynamoDB")
                except Exception as e:
                    status["error"] = str(e)[:200]
                    status["saved"] = saved_count[0]
                    logger.error(f"[{slug}] Failed: {e} (but {saved_count[0]} products already saved)")

        except Exception as e:
            status["error"] = str(e)[:200]
            logger.error(f"[{slug}] Worker error: {e}")

        status["duration"] = round(time.time() - start, 1)
        async with lock:
            results.append(status)
        queue.task_done()


async def run_location(location: str, retailers: List[dict], table) -> dict:
    """Run extraction for all retailers in one location."""
    logger.info(f"=== LOCATION: {location} | {len(retailers)} retailers ===")

    # Start browser pool
    browser_pool = []
    camoufox_instances = []

    if HAS_CAMOUFOX:
        for i in range(BROWSER_POOL_SIZE):
            try:
                cfox = AsyncCamoufox(headless=True, geoip=True)
                browser = await cfox.__aenter__()
                browser_pool.append(browser)
                camoufox_instances.append(cfox)
            except Exception as e:
                logger.error(f"Camoufox {i} failed: {e}")
    else:
        logger.error("Camoufox not available!")
        return {"location": location, "error": "no_camoufox"}

    num_workers = len(browser_pool) * WORKERS_PER_BROWSER
    logger.info(f"Browser pool: {len(browser_pool)}, Workers: {num_workers}")

    # Queue + workers
    queue = asyncio.Queue()
    for r in retailers:
        queue.put_nowait(r)

    results = []
    lock = asyncio.Lock()

    # Progress reporter
    async def progress_reporter():
        while True:
            await asyncio.sleep(30)
            completed = sum(1 for r in results if r["status"] == "completed")
            failed = sum(1 for r in results if r["status"] in ("failed", "stalled"))
            products = sum(r.get("products", 0) for r in results)
            logger.info(
                f"PROGRESS [{location}]: {completed} done, {failed} failed, "
                f"{queue.qsize()} pending | {products} products"
            )

    reporter = asyncio.create_task(progress_reporter())

    workers = [
        asyncio.create_task(
            worker(i, queue, browser_pool, table, location, results, lock)
        )
        for i in range(num_workers)
    ]

    await queue.join()

    reporter.cancel()
    for w in workers:
        w.cancel()

    # Cleanup browsers
    for browser in browser_pool:
        try:
            await browser.close()
        except Exception:
            pass
    for cfox in camoufox_instances:
        try:
            await cfox.__aexit__(None, None, None)
        except Exception:
            pass

    # Summary
    completed = sum(1 for r in results if r["status"] == "completed")
    failed = sum(1 for r in results if r["status"] in ("failed", "stalled"))
    total_products = sum(r.get("products", 0) for r in results)
    total_saved = sum(r.get("saved", 0) for r in results)

    summary = {
        "location": location,
        "total_retailers": len(retailers),
        "completed": completed,
        "failed": failed,
        "total_products": total_products,
        "total_saved": total_saved,
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "results": results,
    }

    save_location_status(location, summary)
    logger.info(
        f"=== DONE [{location}]: {completed}/{len(retailers)} retailers, "
        f"{total_saved} products saved ==="
    )
    return summary


# ── Smart scheduling ──────────────────────────────────────────────────────
# Priority locations: run 2x/day (every ~12h)
# All other locations: run ~1x/week (background cycle)
PRIORITY_LOCATIONS = ["lille", "paris", "lyon", "marseille", "bordeaux"]
PRIORITY_INTERVAL_H = 12  # Run priority locations every 12 hours
BACKGROUND_BATCH_SIZE = 10  # Process 10 background locations between priority runs

def get_location_last_run(state: dict, location: str) -> float:
    """Get timestamp of last completed run for a location."""
    return state.get("location_timestamps", {}).get(location, 0)

def set_location_last_run(state: dict, location: str):
    """Record that a location was just completed."""
    if "location_timestamps" not in state:
        state["location_timestamps"] = {}
    state["location_timestamps"][location] = time.time()


# ── Main loop ─────────────────────────────────────────────────────────────
async def main():
    cleanup_orphans()

    # Connect DynamoDB
    dynamodb = boto3.resource("dynamodb", region_name=DYNAMODB_REGION)
    table = dynamodb.Table(DYNAMODB_TABLE)

    # Load retailers
    retailers = load_retailers(table)
    logger.info(f"Loaded {len(retailers)} retailers from DynamoDB")

    # Load locations
    all_locations = load_locations()
    background_locations = [loc for loc in all_locations if loc not in PRIORITY_LOCATIONS]
    logger.info(f"Loaded {len(all_locations)} locations ({len(PRIORITY_LOCATIONS)} priority, {len(background_locations)} background)")

    # Load state
    state = load_state()
    bg_index = state.get("background_index", 0)  # Where we are in background rotation
    cycle = state.get("current_cycle", 0)

    while True:
        cycle += 1
        now = time.time()
        logger.info(f"========== CYCLE {cycle} ==========")

        # ── Phase 1: Priority locations (if due) ─────────────────────
        for loc in PRIORITY_LOCATIONS:
            last_run = get_location_last_run(state, loc)
            hours_since = (now - last_run) / 3600 if last_run else 999
            if hours_since >= PRIORITY_INTERVAL_H:
                logger.info(f"*** PRIORITY: {loc} (last run {hours_since:.1f}h ago) ***")
                summary = await run_location(loc, retailers, table)
                set_location_last_run(state, loc)
                state["current_cycle"] = cycle
                save_state(state)
            else:
                logger.info(f"Skipping priority {loc} (ran {hours_since:.1f}h ago, next in {PRIORITY_INTERVAL_H - hours_since:.1f}h)")

        # ── Phase 2: Background locations (batch of N) ────────────────
        batch_end = min(bg_index + BACKGROUND_BATCH_SIZE, len(background_locations))
        bg_batch = background_locations[bg_index:batch_end]

        if bg_batch:
            logger.info(f"--- Background batch: {len(bg_batch)} locations (index {bg_index}-{batch_end}/{len(background_locations)}) ---")
            for loc in bg_batch:
                summary = await run_location(loc, retailers, table)
                set_location_last_run(state, loc)
                state["current_cycle"] = cycle
                save_state(state)

            bg_index = batch_end
            if bg_index >= len(background_locations):
                bg_index = 0  # Wrap around
                logger.info("Background rotation complete — restarting from beginning")
        else:
            bg_index = 0

        state["background_index"] = bg_index
        save_state(state)

        logger.info(f"========== CYCLE {cycle} COMPLETE ==========")


if __name__ == "__main__":
    asyncio.run(main())
