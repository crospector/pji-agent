"""Configuration for Journey Testing Orchestrator."""
import os

# DynamoDB
DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE_NAME"]  # required env var; e.g. "my-dynamodb-table"
DYNAMODB_REGION = os.environ.get("AWS_REGION", "eu-west-3")

# S3
S3_BUCKET = os.environ["S3_BUCKET"]  # required env var; e.g. "my-evidence-bucket"
S3_REGION = os.environ.get("S3_REGION", "eu-west-3")
S3_JOURNEY_PREFIX = "v2/journeys"

# Browser pool
BROWSER_POOL_SIZE = int(os.environ.get("BROWSER_POOL_SIZE", "40"))

# Verification endpoints
VERIFY_BASE_URL = os.environ.get("VERIFY_BASE_URL", "")  # optional: URL of external validator service, leave empty to skip
VERIFY_ENDPOINTS_HEAVY = [
    "/v2/validate",
    "/v2/verify",
    "/v2/validate/dynamodb",
    "/v2/verify/dynamodb",
]
VERIFY_ENDPOINTS_LIGHT = [
    "/v2/verify/dynamodb",
]

# Timeouts
PAGE_LOAD_TIMEOUT_MS = int(os.environ.get("PAGE_LOAD_TIMEOUT_MS", "30000"))
JOURNEY_TIMEOUT_S = int(os.environ.get("JOURNEY_TIMEOUT_S", "120"))
VERIFY_TIMEOUT_S = int(os.environ.get("VERIFY_TIMEOUT_S", "30"))
VERIFY_RETRIES = int(os.environ.get("VERIFY_RETRIES", "3"))

# Paths
LOCATIONS_FILE = os.environ.get("LOCATIONS_FILE", "/app/locations.txt")
STATE_DIR = os.environ.get("STATE_DIR", "/app/journey_state")

# Location ordering — Lille first (heavyweight), then priority cities, then alphabetical
PRIORITY_LOCATIONS = ["lille", "paris", "lyon", "marseille", "bordeaux"]

# Lille = heavyweight (full S3 evidence + all 4 /v2 endpoints)
# ALL other locations = lightweight (DynamoDB only + /v2/verify/dynamodb)
HEAVYWEIGHT_LOCATIONS = {"lille"}

# Progress reporting interval
PROGRESS_INTERVAL_S = 30

# Viewport
VIEWPORT_WIDTH = 1366
VIEWPORT_HEIGHT = 768
