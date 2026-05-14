#!/usr/bin/env python3
"""
Journey Testing Orchestrator — Main entry point.

docker compose -f docker-compose.journey.yml up

Tests product purchase journeys for ALL extracted products across 480 French locations.

CRITICAL DESIGN:
1. ABSOLUTIST — ALL products, ALL evidence, ALL details
2. Round-robin across retailers — every retailer always has a journey running/queued
3. Deduplication is PER-CYCLE only — same product can be re-journeyed next cycle
4. Lille = heavyweight (full S3 + DynamoDB + all 4 /v2 endpoints)
5. Other 479 = lightweight (DynamoDB + /v2/verify/dynamodb). Anomaly → full heavyweight.
6. 40 Camoufox browsers, 1 worker per browser
7. Location order: Lille → Paris → Lyon → Marseille → Bordeaux → alphabetical
8. Clear cart after each product journey
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from itertools import cycle
from pathlib import Path
from typing import List, Dict, Set

import boto3

try:
    from camoufox.async_api import AsyncCamoufox
    HAS_CAMOUFOX = True
except ImportError:
    HAS_CAMOUFOX = False

from config import (
    DYNAMODB_TABLE, DYNAMODB_REGION, BROWSER_POOL_SIZE,
    LOCATIONS_FILE, PRIORITY_LOCATIONS, HEAVYWEIGHT_LOCATIONS,
    PROGRESS_INTERVAL_S, VIEWPORT_WIDTH, VIEWPORT_HEIGHT,
    JOURNEY_TIMEOUT_S,
)
from config import STATE_DIR
from dynamo_writer import DynamoWriter
from journey_tester import JourneyTester, JOURNEY_COMPLETE, JOURNEY_BLOCKED, PRICE_MISMATCH
from validator import Validator

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("journey.main")


# ── Cleanup ───────────────────────────────────────────────────────────────
def cleanup_orphans():
    """Kill orphan browser processes."""
    for name in ["camoufox", "firefox"]:
        try:
            subprocess.run(["pkill", "-f", name], capture_output=True, timeout=5)
        except Exception:
            pass
    logger.info("Cleaned up orphan processes")


# ── State persistence ─────────────────────────────────────────────────────
def load_state() -> dict:
    """Load cycle state from disk."""
    state_file = Path(STATE_DIR) / "cycle_state.json"
    if state_file.exists():
        try:
            with open(state_file) as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "current_cycle": 0,
        "completed_locations": [],
        "journeyed_this_cycle": [],  # List of "retailer:ean:location" keys for dedup
    }


def save_state(state: dict):
    """Persist cycle state to disk."""
    Path(STATE_DIR).mkdir(parents=True, exist_ok=True)
    state_file = Path(STATE_DIR) / "cycle_state.json"
    with open(state_file, "w") as f:
        json.dump(state, f, indent=2)


# ── Location ordering ─────────────────────────────────────────────────────
def load_locations() -> List[str]:
    """
    Load locations from file.
    Order: Lille → Paris → Lyon → Marseille → Bordeaux → alphabetical rest.
    """
    p = Path(LOCATIONS_FILE)
    if p.exists():
        all_locs = [l.strip() for l in p.read_text().splitlines() if l.strip()]
    else:
        logger.warning(f"Locations file not found at {LOCATIONS_FILE}, using default")
        all_locs = ["lille"]

    # Separate priority from rest
    priority_set = set(PRIORITY_LOCATIONS)
    rest = sorted([l for l in all_locs if l not in priority_set])

    # Build ordered list: priority first (in defined order), then alphabetical rest
    ordered = []
    for p_loc in PRIORITY_LOCATIONS:
        if p_loc in set(all_locs):
            ordered.append(p_loc)
    ordered.extend(rest)

    logger.info(f"Loaded {len(ordered)} locations (order: {ordered[:5]}... → alphabetical)")
    return ordered


# ── Round-robin queue builder ─────────────────────────────────────────────
def build_round_robin_queue(
    products: List[dict],
    journeyed_keys: Set[str],
    location: str,
) -> List[dict]:
    """
    Build a ROUND-ROBIN queue from products grouped by retailer.

    CRITICAL: At EVERY moment, every retailer must have a journey running/queued.
    NEVER finish one retailer before starting another.
    Interleave one product from each retailer, cycling through all retailers.

    Deduplication: Skip products already journeyed THIS CYCLE (same retailer:ean:location).
    """
    # Group products by retailer
    by_retailer: Dict[str, List[dict]] = defaultdict(list)
    for p in products:
        retailer = p.get("retailer", "unknown")
        ean = p.get("ean", "")
        dedup_key = f"{retailer}:{ean}:{location}"

        # Per-cycle deduplication
        if dedup_key in journeyed_keys:
            continue

        by_retailer[retailer].append(p)

    if not by_retailer:
        return []

    # Sort retailers for consistent ordering
    retailer_names = sorted(by_retailer.keys())
    logger.info(
        f"Building round-robin queue for {location}: "
        f"{len(retailer_names)} retailers, "
        f"{sum(len(v) for v in by_retailer.values())} products"
    )

    # Build round-robin: one product from each retailer, repeat
    queue = []
    retailer_iterators = {r: iter(by_retailer[r]) for r in retailer_names}
    active_retailers = set(retailer_names)

    while active_retailers:
        for retailer in list(retailer_names):
            if retailer not in active_retailers:
                continue
            it = retailer_iterators[retailer]
            try:
                product = next(it)
                queue.append(product)
            except StopIteration:
                active_retailers.discard(retailer)

    logger.info(f"Round-robin queue built: {len(queue)} products for {location}")
    return queue


# ── Worker ────────────────────────────────────────────────────────────────
async def worker(
    worker_id: int,
    queue: asyncio.Queue,
    browser_context,
    dynamo_writer: DynamoWriter,
    validator: Validator,
    location: str,
    results: list,
    journeyed_keys: Set[str],
    lock: asyncio.Lock,
):
    """
    Pull products from the round-robin queue and test their purchase journey.
    One worker per Camoufox browser context.
    """
    page = None
    try:
        page = await browser_context.new_page()
        await page.set_viewport_size({"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT})
    except Exception as e:
        logger.error(f"Worker {worker_id}: Failed to create page: {e}")
        return

    # Determine mode
    mode = "heavy" if location in HEAVYWEIGHT_LOCATIONS else "light"

    tester = JourneyTester(
        page=page,
        dynamo_writer=dynamo_writer,
        validator=validator,
        mode=mode,
    )

    while True:
        try:
            product = await asyncio.wait_for(queue.get(), timeout=5)
        except asyncio.TimeoutError:
            if queue.empty():
                break
            continue
        except asyncio.CancelledError:
            break

        try:
            result = await asyncio.wait_for(
                tester.test_product(product, location),
                timeout=JOURNEY_TIMEOUT_S,
            )

            # None = anti-bot bypass failed — re-queue for retry later
            if result is None:
                retry_count = product.get("_antibot_retries", 0)
                if retry_count < 3:
                    product["_antibot_retries"] = retry_count + 1
                    await queue.put(product)
                    logger.info(
                        f"Worker {worker_id}: Anti-bot retry {retry_count + 1}/3 for "
                        f"{product.get('name', '?')} ({product.get('retailer', '?')})"
                    )
                else:
                    logger.warning(
                        f"Worker {worker_id}: Anti-bot failed 3x for "
                        f"{product.get('name', '?')} ({product.get('retailer', '?')}) — skipping"
                    )
                continue

            # If light mode detected anomaly, re-run in heavy mode
            if mode == "light" and result.get("anomaly"):
                logger.info(
                    f"Worker {worker_id}: Anomaly detected for "
                    f"{product.get('name', '?')} — re-running in heavy mode"
                )
                heavy_tester = JourneyTester(
                    page=page,
                    dynamo_writer=dynamo_writer,
                    validator=validator,
                    mode="heavy",
                )
                result = await asyncio.wait_for(
                    heavy_tester.test_product(product, location),
                    timeout=JOURNEY_TIMEOUT_S,
                )

            # Track as journeyed this cycle
            retailer = product.get("retailer", "unknown")
            ean = product.get("ean", "")
            dedup_key = f"{retailer}:{ean}:{location}"
            async with lock:
                journeyed_keys.add(dedup_key)
                results.append(result)

        except asyncio.TimeoutError:
            logger.warning(
                f"Worker {worker_id}: Journey timed out for "
                f"{product.get('name', '?')} ({product.get('retailer', '?')})"
            )
            async with lock:
                results.append({
                    "outcome": JOURNEY_BLOCKED,
                    "product_name": product.get("name", "?"),
                    "retailer": product.get("retailer", "?"),
                    "anomaly": True,
                    "error": "timeout",
                })
        except Exception as e:
            import traceback; logger.error(f"Worker {worker_id}: Error: {e}\n{traceback.format_exc()}")
            async with lock:
                results.append({
                    "outcome": JOURNEY_BLOCKED,
                    "product_name": product.get("name", "?"),
                    "retailer": product.get("retailer", "?"),
                    "anomaly": True,
                    "error": str(e)[:200],
                })

        queue.task_done()

    # Cleanup page
    try:
        if page:
            await page.close()
    except Exception:
        pass


# ── Progress reporter ─────────────────────────────────────────────────────
async def progress_reporter(
    location: str,
    queue: asyncio.Queue,
    results: list,
    total_products: int,
    start_time: float,
):
    """Report progress every PROGRESS_INTERVAL_S seconds."""
    while True:
        await asyncio.sleep(PROGRESS_INTERVAL_S)
        completed = len(results)
        pending = queue.qsize()
        elapsed = time.time() - start_time

        complete_count = sum(1 for r in results if r.get("outcome") == JOURNEY_COMPLETE)
        blocked_count = sum(1 for r in results if r.get("outcome") == JOURNEY_BLOCKED)
        mismatch_count = sum(1 for r in results if r.get("outcome") == PRICE_MISMATCH)
        anomaly_count = sum(1 for r in results if r.get("anomaly"))

        rate = completed / elapsed * 3600 if elapsed > 0 else 0

        logger.info(
            f"PROGRESS [{location}]: "
            f"{completed}/{total_products} done ({pending} pending) | "
            f"✓{complete_count} ✗{blocked_count} △{mismatch_count} "
            f"⚠{anomaly_count} anomalies | "
            f"{rate:.0f}/hr | {elapsed:.0f}s elapsed"
        )


# ── Run single location ──────────────────────────────────────────────────
async def run_location(
    location: str,
    dynamo_writer: DynamoWriter,
    validator: Validator,
    journeyed_keys: Set[str],
) -> dict:
    """
    Run journey tests for ALL products at a single location.
    Uses 40 Camoufox browsers with round-robin scheduling.
    """
    logger.info(f"{'=' * 60}")
    logger.info(f"LOCATION: {location} ({'HEAVYWEIGHT' if location in HEAVYWEIGHT_LOCATIONS else 'lightweight'})")
    logger.info(f"{'=' * 60}")

    # Load ALL products for this location
    products = dynamo_writer.scan_products_for_location(location)
    if not products:
        logger.warning(f"No products found for {location}, skipping")
        return {"location": location, "total_products": 0, "skipped": True}

    # Build round-robin queue
    rr_queue = build_round_robin_queue(products, journeyed_keys, location)
    if not rr_queue:
        logger.info(f"All products already journeyed this cycle for {location}")
        return {"location": location, "total_products": len(products), "all_done": True}

    total_products = len(rr_queue)

    # Start browser pool
    browser_contexts = []
    camoufox_instances = []

    if not HAS_CAMOUFOX:
        logger.error("Camoufox not available! Cannot run journey tests.")
        return {"location": location, "error": "no_camoufox"}

    for i in range(BROWSER_POOL_SIZE):
        try:
            cfox = AsyncCamoufox(headless=True, geoip=True)
            browser = await cfox.__aenter__()
            ctx = await browser.new_context(
                viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
                locale="fr-FR",
                timezone_id="Europe/Paris",
            )
            browser_contexts.append(ctx)
            camoufox_instances.append((cfox, browser))
        except Exception as e:
            logger.error(f"Camoufox browser {i} failed to start: {e}")

    if not browser_contexts:
        logger.error("No browsers available!")
        return {"location": location, "error": "no_browsers"}

    logger.info(f"Browser pool: {len(browser_contexts)} Camoufox browsers, {len(browser_contexts) * 3} workers (3 per browser)")

    # Populate asyncio queue
    queue = asyncio.Queue()
    for product in rr_queue:
        queue.put_nowait(product)

    results = []
    lock = asyncio.Lock()
    start_time = time.time()

    # Start progress reporter
    reporter = asyncio.create_task(
        progress_reporter(location, queue, results, total_products, start_time)
    )

    # Start 3 workers per browser context — while one waits for S3/validation,
    # others use the browser. This saturates CPU instead of blocking on I/O.
    WORKERS_PER_BROWSER = 3
    workers = []
    worker_id = 0
    for ctx in browser_contexts:
        for _ in range(WORKERS_PER_BROWSER):
            w = asyncio.create_task(
                worker(
                    worker_id=worker_id,
                    queue=queue,
                    browser_context=ctx,
                    dynamo_writer=dynamo_writer,
                    validator=validator,
                    location=location,
                    results=results,
                    journeyed_keys=journeyed_keys,
                    lock=lock,
                )
            )
            workers.append(w)
            worker_id += 1

    # Wait for all work to complete
    await queue.join()

    # Cancel reporter and workers
    reporter.cancel()
    for w in workers:
        w.cancel()

    # Cleanup browsers
    for ctx in browser_contexts:
        try:
            await ctx.close()
        except Exception:
            pass
    for cfox, browser in camoufox_instances:
        try:
            await browser.close()
        except Exception:
            pass
        try:
            await cfox.__aexit__(None, None, None)
        except Exception:
            pass

    # Summary
    elapsed = time.time() - start_time
    complete_count = sum(1 for r in results if r.get("outcome") == JOURNEY_COMPLETE)
    blocked_count = sum(1 for r in results if r.get("outcome") == JOURNEY_BLOCKED)
    mismatch_count = sum(1 for r in results if r.get("outcome") == PRICE_MISMATCH)
    anomaly_count = sum(1 for r in results if r.get("anomaly"))

    summary = {
        "location": location,
        "mode": "heavyweight" if location in HEAVYWEIGHT_LOCATIONS else "lightweight",
        "total_products": total_products,
        "completed": complete_count,
        "blocked": blocked_count,
        "price_mismatch": mismatch_count,
        "anomalies": anomaly_count,
        "duration_seconds": round(elapsed, 1),
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }

    # Save location status
    Path(STATE_DIR).mkdir(parents=True, exist_ok=True)
    status_file = Path(STATE_DIR) / f"status_{location}.json"
    with open(status_file, "w") as f:
        json.dump(summary, f, indent=2)

    logger.info(
        f"DONE [{location}]: {complete_count}✓ {blocked_count}✗ {mismatch_count}△ "
        f"({anomaly_count} anomalies) in {elapsed:.0f}s"
    )

    return summary


# ── Main loop ─────────────────────────────────────────────────────────────
async def main():
    cleanup_orphans()

    # Initialize services
    dynamo_writer = DynamoWriter()
    validator = Validator()

    # Load locations (ordered: Lille → Paris → Lyon → Marseille → Bordeaux → alphabetical)
    locations = load_locations()
    logger.info(f"Loaded {len(locations)} locations")

    # Load retailers (for logging)
    retailers = dynamo_writer.load_retailers()
    logger.info(f"Loaded {len(retailers)} retailers from DynamoDB")

    # Load state
    state = load_state()
    completed_locations = set(state.get("completed_locations", []))
    journeyed_keys = set(state.get("journeyed_this_cycle", []))
    cycle_num = state.get("current_cycle", 0)

    while True:
        cycle_num += 1
        logger.info(f"{'#' * 60}")
        logger.info(f"CYCLE {cycle_num}")
        logger.info(f"{'#' * 60}")

        for location in locations:
            if location in completed_locations:
                logger.info(f"Skipping {location} (already done this cycle)")
                continue

            summary = await run_location(
                location=location,
                dynamo_writer=dynamo_writer,
                validator=validator,
                journeyed_keys=journeyed_keys,
            )

            # Persist state after each location
            completed_locations.add(location)
            state["completed_locations"] = list(completed_locations)
            state["journeyed_this_cycle"] = list(journeyed_keys)
            state["current_cycle"] = cycle_num
            save_state(state)

        # Cycle complete — reset for next
        logger.info(f"{'#' * 60}")
        logger.info(f"CYCLE {cycle_num} COMPLETE — resetting state for next cycle")
        logger.info(f"{'#' * 60}")

        completed_locations.clear()
        journeyed_keys.clear()
        state = {
            "current_cycle": cycle_num,
            "completed_locations": [],
            "journeyed_this_cycle": [],
        }
        save_state(state)


if __name__ == "__main__":
    asyncio.run(main())
