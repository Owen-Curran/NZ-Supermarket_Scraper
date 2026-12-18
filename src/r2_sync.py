"""Cloudflare R2 gzipped JSON snapshot upload and local dry-run export utilities."""

from __future__ import annotations

import gzip
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import boto3
from botocore.exceptions import ClientError

from src.config import BASE_DIR, DEFAULT_OUT_DIR

logger = logging.getLogger(__name__)

STORE_KEY_TEMPLATE = "stores/{store_slug}.json.gz"
INDEX_KEY = "stores/index.json"
CACHE_CONTROL_HEADER = "public, max-age=3600"


def format_utc_iso(timestamp: Optional[datetime] = None) -> str:
    """Format a UTC datetime as an ISO-8601 string ending in `Z`."""
    dt = timestamp or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def build_store_payload(
    store_slug: str,
    items: List[Dict[str, Any]],
    updated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the canonical per-store snapshot payload."""
    return {
        "storeSlug": store_slug,
        "updatedAt": updated_at or format_utc_iso(),
        "itemCount": len(items),
        "items": items,
    }


def compress_payload(payload: Dict[str, Any]) -> bytes:
    """Serialize a JSON payload compactly and compress it with gzip."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return gzip.compress(raw)


def merge_index_manifest(
    existing_manifest: Optional[Dict[str, Any]],
    updates: Dict[str, Dict[str, Any]],
    updated_at: str,
) -> Dict[str, Any]:
    """Merge updated store snapshot entries into the `stores/index.json` manifest."""
    stores_map: Dict[str, Dict[str, Any]] = {}
    if isinstance(existing_manifest, dict):
        raw_stores = existing_manifest.get("stores")
        if isinstance(raw_stores, dict):
            for slug, entry in raw_stores.items():
                if isinstance(entry, dict):
                    stores_map[str(slug)] = dict(entry)

    for slug, entry in updates.items():
        stores_map[slug] = entry

    ordered = dict(sorted(stores_map.items()))
    return {
        "updatedAt": updated_at,
        "storeCount": len(ordered),
        "stores": ordered,
    }


def write_local_snapshot(
    store_slug: str,
    items: List[Dict[str, Any]],
    out_dir: Path = DEFAULT_OUT_DIR,
    updated_at: Optional[str] = None,
) -> tuple[Path, int, Dict[str, Any]]:
    """Write a gzipped `.json.gz` store snapshot to `out/{storeSlug}.json.gz`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = updated_at or format_utc_iso()
    payload = build_store_payload(store_slug=store_slug, items=items, updated_at=ts)
    compressed = compress_payload(payload)

    target = out_dir / f"{store_slug}.json.gz"
    target.write_bytes(compressed)
    return target, len(compressed), payload


def write_local_index(
    updates: Dict[str, Dict[str, Any]],
    out_dir: Path = DEFAULT_OUT_DIR,
    updated_at: Optional[str] = None,
) -> Path:
    """Merge and write local dry-run manifest to `out/index.json`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = updated_at or format_utc_iso()
    index_path = out_dir / "index.json"

    existing: Optional[Dict[str, Any]] = None
    if index_path.exists():
        try:
            existing = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None

    manifest = merge_index_manifest(existing, updates, ts)
    index_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return index_path


class R2Sync:
    """Uploads gzipped per-store JSON snapshots and index manifest to Cloudflare R2."""

    def __init__(
        self,
        account_id: Optional[str] = None,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        bucket_name: Optional[str] = None,
        s3_client: Any = None,
    ) -> None:
        # Ensure .env is loaded even when R2Sync is instantiated directly in scripts/tests.
        if (BASE_DIR / ".env").exists():
            from dotenv import load_dotenv

            load_dotenv(BASE_DIR / ".env")

        self.account_id = (account_id or os.getenv("R2_ACCOUNT_ID") or "").strip()
        self.access_key_id = (access_key_id or os.getenv("R2_ACCESS_KEY_ID") or "").strip()
        self.secret_access_key = (
            secret_access_key or os.getenv("R2_SECRET_ACCESS_KEY") or ""
        ).strip()
        self.bucket_name = (bucket_name or os.getenv("R2_BUCKET_NAME") or "").strip()
        self._client = s3_client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client

        missing = [
            name
            for name, val in (
                ("R2_ACCOUNT_ID", self.account_id),
                ("R2_ACCESS_KEY_ID", self.access_key_id),
                ("R2_SECRET_ACCESS_KEY", self.secret_access_key),
                ("R2_BUCKET_NAME", self.bucket_name),
            )
            if not val
        ]
        if missing:
            raise ValueError(
                f"Missing required Cloudflare R2 environment variable(s): {', '.join(missing)}"
            )

        self._client = boto3.client(
            "s3",
            endpoint_url=f"https://{self.account_id}.r2.cloudflarestorage.com",
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            region_name="auto",
        )
        return self._client

    def upload_store_snapshot(
        self,
        store_slug: str,
        items: List[Dict[str, Any]],
        updated_at: Optional[str] = None,
    ) -> tuple[str, int, str]:
        """Compress and upload `stores/{storeSlug}.json.gz` to R2."""
        client = self._get_client()
        ts = updated_at or format_utc_iso()
        payload = build_store_payload(store_slug=store_slug, items=items, updated_at=ts)
        compressed = compress_payload(payload)
        key = STORE_KEY_TEMPLATE.format(store_slug=store_slug)

        client.put_object(
            Bucket=self.bucket_name,
            Key=key,
            Body=compressed,
            ContentType="application/json",
            ContentEncoding="gzip",
            CacheControl=CACHE_CONTROL_HEADER,
        )
        logger.info(
            "[%s] Uploaded %s (%d items, %d bytes gzipped) to R2 bucket '%s'.",
            store_slug,
            key,
            len(items),
            len(compressed),
            self.bucket_name,
        )
        return key, len(compressed), ts

    def _fetch_existing_index(self) -> Optional[Dict[str, Any]]:
        """Read existing `stores/index.json` from R2 if present."""
        client = self._get_client()
        try:
            obj = client.get_object(Bucket=self.bucket_name, Key=INDEX_KEY)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in {"NoSuchKey", "404", "NotFound"} or status == 404:
                return None
            raise

        body = obj["Body"].read()
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def upload_index_manifest(
        self,
        updates: Dict[str, Dict[str, Any]],
        updated_at: Optional[str] = None,
    ) -> str:
        """Merge updated store timestamps into `stores/index.json` and upload to R2."""
        if not updates:
            return INDEX_KEY

        client = self._get_client()
        ts = updated_at or format_utc_iso()
        existing = self._fetch_existing_index()
        manifest = merge_index_manifest(existing, updates, ts)
        body = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        client.put_object(
            Bucket=self.bucket_name,
            Key=INDEX_KEY,
            Body=body,
            ContentType="application/json",
            CacheControl=CACHE_CONTROL_HEADER,
        )
        logger.info(
            "Uploaded %s (%d store(s) indexed) to R2 bucket '%s'.",
            INDEX_KEY,
            manifest["storeCount"],
            self.bucket_name,
        )
        return INDEX_KEY
