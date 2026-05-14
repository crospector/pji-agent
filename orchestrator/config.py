"""Configuration — all constants in one place."""
import os

DYNAMODB_TABLE = os.environ["DYNAMODB_TABLE_NAME"]  # required env var; e.g. "my-dynamodb-table"
DYNAMODB_REGION = os.environ.get("AWS_REGION", "eu-west-3")
S3_BUCKET = os.environ["S3_BUCKET"]  # required env var; e.g. "my-evidence-bucket"
BROWSER_POOL_SIZE = int(os.environ.get("BROWSER_POOL_SIZE", "40"))
WORKERS_PER_BROWSER = int(os.environ.get("WORKERS_PER_BROWSER", "2"))
PAGE_LOAD_TIMEOUT = int(os.environ.get("PAGE_LOAD_TIMEOUT", "30000"))
STALL_CHECK_INTERVAL = 5      # seconds between watchdog checks
STALL_THRESHOLD = 120          # seconds of no progress before stall check
SCROLL_PAUSE = 0.3
MAX_PAGES_PER_CATEGORY = 50
LOCATIONS_FILE = os.environ.get("LOCATIONS_FILE", "/app/locations.txt")
STATE_DIR = os.environ.get("STATE_DIR", "/app/state")
EVIDENCE_MODE = os.environ.get("EVIDENCE_MODE", "light")  # "heavy" for Lille
# Heavy evidence locations get S3 screenshots + HTML for every product
HEAVY_EVIDENCE_LOCATIONS = set(os.environ.get("HEAVY_EVIDENCE_LOCATIONS", "lille").split(","))
RETAILER_TIMEOUT = int(os.environ.get("RETAILER_TIMEOUT", "600"))  # 10 min per retailer
