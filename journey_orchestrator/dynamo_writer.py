"""
DynamoDB Writer — Write JOURNEY records to DynamoDB.

JOURNEY record:
  PK = JOURNEY#{retailer}#{location}
  SK = {timestamp}#{journey_id}

Uses the same schema as pinata/src/VTAAS/db/models.py Journey model.
Table and region configured via env vars; defaults to eu-west-3.
"""

import logging
import time
from datetime import datetime
from decimal import Decimal
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from config import DYNAMODB_TABLE, DYNAMODB_REGION
from dashboard import DashboardStats

logger = logging.getLogger("journey.dynamo")


def _to_decimal(val) -> Optional[Decimal]:
    """Convert a numeric value to Decimal for DynamoDB."""
    if val is None:
        return None
    return Decimal(str(val))



import re as _re

def _is_valid_product(name: str, url: str) -> bool:
    """Reject garbage product names: HTML, CSS, JS, encoded data."""
    if not name or len(name) < 3:
        return False
    if "<" in name and ">" in name:
        return False
    if "{" in name and "}" in name:
        return False
    for junk in ["document.", "window.", "function(", "querySelectorAll",
                 "querySelector", "getElementById", "addEventListener",
                 "setTimeout", "console.", "var ", "const ", "let ",
                 "prodImage", "container-", ".forEach(", ".map("]:
        if junk in name:
            return False
    if name.startswith("http") or name.startswith("data:"):
        return False
    alpha = sum(1 for c in name if c.isalpha())
    if len(name) > 10 and alpha / len(name) < 0.4:
        return False
    code_chars = sum(1 for c in name if c in "{}[]();=><|\\`~^")
    if code_chars > 2:
        return False
    # Must have a URL too
    if not url or not url.startswith("http"):
        return False
    return True

def _url_matches_retailer(retailer_slug: str, url: str) -> bool:
    """Check if a product URL plausibly belongs to the retailer.
    Converts slug like 'rougegorge-fr' to expected domain 'rougegorge.fr'
    and checks if product URL contains that domain."""
    if not url or not retailer_slug:
        return False
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
    except Exception:
        return False
    
    import re
    # Convert slug to possible domains: rougegorge-fr -> rougegorge.fr
    # Handle common TLDs
    tlds = ["fr", "com", "net", "org", "eu", "de", "es", "it", "uk", "be", "nl", "ch", 
            "shop", "store", "io", "ma", "re", "bzh", "vin", "paris", "boutique"]
    for tld in tlds:
        if retailer_slug.endswith("-" + tld):
            base = retailer_slug[:-(len(tld)+1)]
            expected = base.replace("-", "") + "." + tld  # e.g., rougegorge.fr
            expected2 = base + "." + tld  # e.g., rouge-gorge.fr (keep hyphens)
            if host == expected or host == expected2 or host.endswith("." + expected):
                return True
            # Also check if the base name appears in the host at all
            base_clean = base.replace("-", "")
            host_clean = host.replace("-", "").replace(".", "")
            if len(base_clean) >= 4 and base_clean in host_clean:
                return True
            break
    
    # Fallback: just check if any substantial part of slug appears in URL host
    slug_base = retailer_slug.split("-")[0] if "-" in retailer_slug else retailer_slug
    if len(slug_base) >= 4 and slug_base in host.replace("-", "").replace(".", ""):
        return True
    
    return False


class DynamoWriter:
    """
    Writes JOURNEY records to DynamoDB.
    Schema matches pinata/src/VTAAS/db/models.py Journey model exactly.
    """

    def __init__(
        self,
        table_name: Optional[str] = None,
        region: Optional[str] = None,
    ):
        self.table_name = table_name or DYNAMODB_TABLE
        self.region = region or DYNAMODB_REGION

        dynamodb = boto3.resource("dynamodb", region_name=self.region)
        self.table = dynamodb.Table(self.table_name)
        self._dashboard = DashboardStats(self.table_name, self.region)

    def write_journey(
        self,
        journey_id: str,
        retailer: str,
        location: str,
        device_id: str,
        s3_uri: str,
        status: str,
        goal_achieved: bool,
        steps_count: int,
        start_url: str,
        end_url: str,
        created_at: str,
        completed_at: str,
        # Price metrics
        price_pdp: Optional[float] = None,
        price_cart: Optional[float] = None,
        price_integrity: Optional[bool] = None,
        # Journey outcome
        failure_reason: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        # Target product info
        target_product_ean: Optional[str] = None,
        target_product_name: Optional[str] = None,
        target_price: Optional[float] = None,
        # Validation
        validation_status: str = "pending",
        verification_status: str = "pending",
        # Session
        session_id: Optional[str] = None,
    ) -> bool:
        """
        Write a JOURNEY record to DynamoDB.

        PK: JOURNEY#{retailer}#{location}
        SK: {timestamp}#{journey_id}

        Returns True if successful, False otherwise.
        """
        now = datetime.utcnow().isoformat() + "Z"
        timestamp = created_at or now
        date = timestamp[:10]

        item = {
            "PK": f"JOURNEY#{retailer}#{location}",
            "SK": f"{timestamp}#{journey_id}",
            "entity_type": "JOURNEY",
            "journey_id": journey_id,
            "retailer_slug": retailer,
            "location_slug": location,
            # API compatibility aliases (v2/verify/dynamodb expects these names)
            "retailer": retailer,
            "location": location,
            "device_id": device_id,
            "session_id": session_id or f"journey-orchestrator-{int(time.time())}",
            "s3_uri": s3_uri,
            # Outcome
            "status": status,
            "goal_achieved": goal_achieved,
            "failure_reason": failure_reason,
            "steps_count": steps_count,
            "total_steps": steps_count,  # API alias
            "start_url": start_url,
            "end_url": end_url,
            "created_at": timestamp,
            "completed_at": completed_at,
            # Validation
            "validation_status": validation_status,
            "verification_status": verification_status,
            # GSIs
            "GSI1PK": f"JOURNEYS_BY_DATE#{date}",
            "GSI1SK": f"{retailer}#{location}#{journey_id}",
            "GSI5PK": f"JOURNEYS_BY_DEVICE#{device_id}",
            "GSI5SK": timestamp,
        }

        # Price metrics
        if price_pdp is not None:
            item["price_pdp"] = _to_decimal(price_pdp)
        if price_cart is not None:
            item["price_cart"] = _to_decimal(price_cart)
        if price_integrity is not None:
            item["price_integrity"] = price_integrity

        # Target product
        if target_product_ean:
            item["target_product_ean"] = target_product_ean
            item["GSI2PK"] = f"JOURNEYS_BY_PRODUCT#{target_product_ean}"
            item["GSI2SK"] = f"{timestamp}#{retailer}#{location}"
        if target_product_name:
            item["target_product_name"] = target_product_name
        if target_price is not None:
            item["target_price"] = _to_decimal(target_price)

        # Duration
        if duration_seconds is not None:
            item["duration_seconds"] = _to_decimal(duration_seconds)

        try:
            self.table.put_item(Item=item)
            logger.info(f"JOURNEY record written: {journey_id}")
            # Update dashboard counters
            try:
                is_anomaly = (failure_reason or status) in ("JOURNEY_BLOCKED", "PRICE_MISMATCH")
                self._dashboard.record_journey_completed(
                    retailer=retailer,
                    location=location,
                    is_anomaly=is_anomaly,
                    validation_passed=(validation_status == "passed"),
                )
            except Exception:
                pass  # Dashboard is best-effort
            return True
        except ClientError as e:
            logger.error(f"Failed to write JOURNEY record {journey_id}: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error writing JOURNEY {journey_id}: {e}")
            return False

    def update_journey_validation(
        self,
        retailer: str,
        location: str,
        timestamp_journey_id: str,
        validation_status: str,
        verification_status: str,
    ) -> bool:
        """
        Update validation/verification status on an existing JOURNEY record.

        Args:
            retailer: Retailer slug
            location: Location slug
            timestamp_journey_id: The SK value ({timestamp}#{journey_id})
            validation_status: "passed" | "failed" | "pending"
            verification_status: "passed" | "failed" | "pending"

        Returns True if successful.
        """
        try:
            self.table.update_item(
                Key={
                    "PK": f"JOURNEY#{retailer}#{location}",
                    "SK": timestamp_journey_id,
                },
                UpdateExpression="SET validation_status = :vs, verification_status = :vrs",
                ExpressionAttributeValues={
                    ":vs": validation_status,
                    ":vrs": verification_status,
                },
            )
            logger.info(f"Updated validation status for {timestamp_journey_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to update validation for {timestamp_journey_id}: {e}")
            return False

    def query_prices_for_location(self, location: str) -> list[dict]:
        """
        Query ALL PRICE records for a given location.
        Uses GSI4PK = PRICES_BY_LOCATION#{location_slug}.

        Returns list of product dicts with: ean, retailer, name, price, url, location
        """
        products = []
        try:
            resp = self.table.query(
                IndexName="GSI4",
                KeyConditionExpression="GSI4PK = :pk",
                FilterExpression="extraction_method = :em",
                ExpressionAttributeValues={
                    ":pk": f"PRICES_BY_LOCATION#{location}",
                    ":em": "opus_4.6",
                },
            )
            products.extend(resp.get("Items", []))

            while "LastEvaluatedKey" in resp:
                resp = self.table.query(
                    IndexName="GSI4",
                    KeyConditionExpression="GSI4PK = :pk",
                    FilterExpression="extraction_method = :em",
                    ExpressionAttributeValues={
                        ":pk": f"PRICES_BY_LOCATION#{location}",
                        ":em": "opus_4.6",
                    },
                    ExclusiveStartKey=resp["LastEvaluatedKey"],
                )
                products.extend(resp.get("Items", []))

        except ClientError as e:
            # GSI might not exist — fallback to scan
            logger.warning(f"GSI4 query failed, falling back to scan: {e}")
            products = self._scan_prices_for_location(location)

        logger.info(f"Found {len(products)} PRICE records for location {location}")
        return products

    def _scan_prices_for_location(self, location: str) -> list[dict]:
        """Fallback: scan for PRICE records with matching location."""
        products = []
        resp = self.table.scan(
            FilterExpression="entity_type = :et AND location_slug = :loc",
            ExpressionAttributeValues={
                ":et": "PRICE",
                ":loc": location,
            },
        )
        products.extend(resp.get("Items", []))

        while "LastEvaluatedKey" in resp:
            resp = self.table.scan(
                FilterExpression="entity_type = :et AND location_slug = :loc",
                ExpressionAttributeValues={
                    ":et": "PRICE",
                    ":loc": location,
                },
                ExclusiveStartKey=resp["LastEvaluatedKey"],
            )
            products.extend(resp.get("Items", []))

        return products

    def load_retailers(self) -> list[dict]:
        """Load all retailers from DynamoDB via GSI1 (fast query, not full-table scan)."""
        retailers = []
        resp = self.table.query(
            IndexName="GSI1",
            KeyConditionExpression="GSI1PK = :pk",
            ExpressionAttributeValues={":pk": "RETAILERS"},
        )
        retailers.extend(resp.get("Items", []))

        while "LastEvaluatedKey" in resp:
            resp = self.table.query(
                IndexName="GSI1",
                KeyConditionExpression="GSI1PK = :pk",
                ExpressionAttributeValues={":pk": "RETAILERS"},
                ExclusiveStartKey=resp["LastEvaluatedKey"],
            )
            retailers.extend(resp.get("Items", []))

        result = []
        for item in retailers:
            slug = item.get("retailer_slug") or item["PK"].split("#")[1]
            url = item.get("retailer_url", f"https://www.{slug.replace('-fr', '.fr')}")
            result.append({"slug": slug, "url": url, "name": item.get("retailer_name", slug)})

        logger.info(f"Loaded {len(result)} retailers from DynamoDB")
        return result

    def scan_products_for_location(self, location: str) -> list[dict]:
        """
        Scan for ALL products (PRODUCT#* or PRICE records) for a location.
        This handles the case where products are stored with different PK patterns.

        Returns normalized list of dicts:
        [{"ean": ..., "retailer": ..., "name": ..., "price": ..., "url": ..., "location": ...}]
        """
        products = []

        # First try PRICE records via GSI
        gsi_products = self.query_prices_for_location(location)
        for p in gsi_products:
            products.append({
                "ean": p.get("ean", ""),
                "retailer": p.get("retailer_slug", p.get("retailer", "")),
                "name": p.get("product_name", p.get("name", "")),
                "price": float(p.get("price", 0)),
                "url": p.get("source_url", p.get("url", "")),
                "location": location,
                "extracted_at": p.get("extracted_at", ""),
            })

        # GSI query above already gets all products for this location.
        # No need for full-table PRODUCT# scan (was scanning 10M+ records).

        # Filter out garbage products AND wrong-domain products AND old pre-fix products
        EXTRACTION_FIX_CUTOFF = "2026-02-10T20:24:00Z"
        clean = []
        domain_rejected = 0
        old_rejected = 0
        for p in products:
            if not _is_valid_product(p.get("name", ""), p.get("url", "")):
                continue
            if not _url_matches_retailer(p.get("retailer", ""), p.get("url", "")):
                domain_rejected += 1
                continue
            # Only accept products extracted after the domain validation fix
            extracted_at = p.get("extracted_at", "")
            if extracted_at and extracted_at < EXTRACTION_FIX_CUTOFF:
                old_rejected += 1
                continue
            clean.append(p)
        if domain_rejected > 0:
            logger.warning(f"Rejected {domain_rejected} products with URL not matching retailer domain")
        if old_rejected > 0:
            logger.warning(f"Rejected {old_rejected} products extracted before domain-validation fix")
        logger.info(f"Found {len(products)} raw products, {len(clean)} valid for location {location}")
        return clean
