"""
S3 Uploader — Upload journey evidence files to S3.

S3 path: v2/journeys/{retailer}/{location}/{YYYY-MM-DD}/{journey_id}/
Bucket and region configured via env vars; defaults to eu-west-3.
"""

import logging
import os
import mimetypes
from typing import Optional

import boto3
from botocore.exceptions import ClientError
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import S3_BUCKET, S3_REGION, S3_JOURNEY_PREFIX

logger = logging.getLogger("journey.s3")


# Content type mapping for known extensions
CONTENT_TYPE_MAP = {
    ".json": "application/json",
    ".html": "text/html",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webm": "video/webm",
    ".zip": "application/zip",
    ".har": "application/json",
    ".log": "text/plain",
    ".sha256": "text/plain",
}


def _get_content_type(filename: str) -> str:
    """Determine content type from filename."""
    for ext, ct in CONTENT_TYPE_MAP.items():
        if filename.endswith(ext):
            return ct
    return "application/octet-stream"


class S3Uploader:
    """
    Uploads journey evidence files to S3.

    S3 key format:
      v2/journeys/{retailer}/{location}/{YYYY-MM-DD}/{journey_id}/{relative_path}

    Journey ID format:
      YYYYMMDD_HHiiss_fff_{retailer}_{location}_{device_id}
    """

    def __init__(
        self,
        retailer: str,
        location: str,
        journey_id: str,
        date_str: str,
        bucket: Optional[str] = None,
        region: Optional[str] = None,
    ):
        self.retailer = retailer
        self.location = location
        self.journey_id = journey_id
        self.date_str = date_str
        self.bucket = bucket or S3_BUCKET
        self.region = region or S3_REGION

        self.s3_client = boto3.client("s3", region_name=self.region)
        self.base_key = f"{S3_JOURNEY_PREFIX}/{retailer}/{location}/{date_str}/{journey_id}"

        self._uploaded_count = 0
        self._failed_count = 0

    def upload_files(self, files: dict[str, bytes]) -> tuple[int, int]:
        """
        Upload all files to S3 in parallel (10 threads).
        """
        def _upload_one(relative_path: str, content: bytes) -> bool:
            s3_key = f"{self.base_key}/{relative_path}"
            content_type = _get_content_type(relative_path)
            try:
                self.s3_client.put_object(
                    Bucket=self.bucket,
                    Key=s3_key,
                    Body=content,
                    ContentType=content_type,
                )
                return True
            except Exception as e:
                logger.error(f"S3 upload failed for {s3_key}: {e}")
                return False

        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = {
                pool.submit(_upload_one, rp, content): rp
                for rp, content in files.items()
            }
            for future in as_completed(futures):
                if future.result():
                    self._uploaded_count += 1
                else:
                    self._failed_count += 1

        logger.info(
            f"S3 upload complete: {self._uploaded_count} uploaded, "
            f"{self._failed_count} failed for {self.journey_id}"
        )
        return self._uploaded_count, self._failed_count

    def get_s3_uri(self) -> str:
        """Get the S3 URI for this journey's evidence."""
        return f"s3://{self.bucket}/{self.base_key}/"

    @property
    def uploaded_count(self) -> int:
        return self._uploaded_count

    @property
    def failed_count(self) -> int:
        return self._failed_count
