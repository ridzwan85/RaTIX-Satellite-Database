#!/usr/bin/env python3
"""Fetch, validate and publish versioned CelesTrak GP JSON snapshots."""
from __future__ import annotations

import argparse
import csv
import io
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

SOURCE_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=active&FORMAT=json"
GP_DIRECTORY_URL = "https://celestrak.org/NORAD/elements/jsonDir.php"
GP_DIRECTORY_CACHE_MAX_AGE_SECONDS = 60 * 60
SATCAT_SOURCE_URL = "https://celestrak.org/pub/satcat.csv"
SATCAT_CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
SATCAT_TYPE_LABELS = {"PAY": "PAY", "R/B": "R/B", "DEB": "DEB", "UNK": "UNCLASSIFIED"}
USER_AGENT = "RaTIX-Satellite-Database/1.0 (+https://github.com/ridzwan85/RaTIX-Satellite-Database)"
REQUIRED_FIELDS = (
    "OBJECT_NAME", "NORAD_CAT_ID", "EPOCH", "MEAN_MOTION",
    "ECCENTRICITY", "INCLINATION", "RA_OF_ASC_NODE",
    "ARG_OF_PERICENTER", "MEAN_ANOMALY",
)
SNAPSHOT_RE = re.compile(r"^active-(\d{8}T\d{6}Z)\.json$")


class CatalogueError(Exception):
    """Raised when upstream data cannot safely be published."""


def parse_epoch(value: Any) -> datetime:
    if not isinstance(value, str):
        raise CatalogueError("EPOCH must be a string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CatalogueError(f"Invalid EPOCH: {value!r}") from exc
    # CelesTrak GP JSON emits UTC epochs, sometimes without an explicit
    # timezone suffix. Treat a naive upstream epoch as UTC by source contract.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def validate_catalogue(records: Any) -> tuple[list[dict[str, Any]], str]:
    if not isinstance(records, list) or not records:
        raise CatalogueError("Expected a non-empty JSON array")
    seen: set[int] = set()
    clean: list[dict[str, Any]] = []
    newest_epoch: datetime | None = None
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise CatalogueError(f"Record {index} is not a JSON object")
        missing = [field for field in REQUIRED_FIELDS if field not in record]
        if missing:
            raise CatalogueError(f"Record {index} missing fields: {', '.join(missing)}")
        if not isinstance(record["OBJECT_NAME"], str) or not record["OBJECT_NAME"].strip():
            raise CatalogueError(f"Record {index} has an invalid OBJECT_NAME")
        try:
            norad_id = int(record["NORAD_CAT_ID"])
            mean_motion = float(record["MEAN_MOTION"])
            eccentricity = float(record["ECCENTRICITY"])
            inclination = float(record["INCLINATION"])
            raan = float(record["RA_OF_ASC_NODE"])
            arg_perigee = float(record["ARG_OF_PERICENTER"])
            mean_anomaly = float(record["MEAN_ANOMALY"])
        except (TypeError, ValueError) as exc:
            raise CatalogueError(f"Record {index} has invalid numeric fields") from exc
        if norad_id <= 0:
            raise CatalogueError(f"Record {index} has a non-positive NORAD_CAT_ID")
        if norad_id in seen:
            raise CatalogueError(f"Duplicate NORAD_CAT_ID: {norad_id}")
        if mean_motion <= 0:
            raise CatalogueError(f"Record {index} has non-positive MEAN_MOTION")
        if not 0.0 <= eccentricity < 1.0:
            raise CatalogueError(f"Record {index} has invalid ECCENTRICITY")
        if not 0.0 <= inclination <= 180.0:
            raise CatalogueError(f"Record {index} has invalid INCLINATION")
        if not 0.0 <= raan <= 360.0 or not 0.0 <= arg_perigee <= 360.0:
            raise CatalogueError(f"Record {index} has invalid angular orbital elements")
        if not 0.0 <= mean_anomaly <= 360.0:
            raise CatalogueError(f"Record {index} has invalid MEAN_ANOMALY")
        epoch = parse_epoch(record["EPOCH"])
        newest_epoch = epoch if newest_epoch is None else max(newest_epoch, epoch)
        normalized = dict(record)
        normalized["EPOCH"] = epoch.isoformat().replace("+00:00", "Z")
        normalized["EPOCH_SOURCE"] = "CelesTrak GP/OMM"
        normalized["EPOCH_TIME_SYSTEM"] = "UTC"
        normalized["ORBIT_DATA_SOURCE"] = "CelesTrak GP active group"
        seen.add(norad_id)
        clean.append(normalized)
    assert newest_epoch is not None
    return clean, newest_epoch.isoformat().replace("+00:00", "Z")


def enrich_with_satcat(
    gp_records: list[dict[str, Any]],
    satcat_records: Any,
) -> list[dict[str, Any]]:
    """Join authoritative SATCAT metadata to GP elements by NORAD catalog ID."""
    if not isinstance(satcat_records, list):
        raise CatalogueError("SATCAT response must be a JSON array")
    satcat_by_id: dict[int, dict[str, Any]] = {}
    for index, record in enumerate(satcat_records):
        if not isinstance(record, dict):
            raise CatalogueError(f"SATCAT record {index} is not a JSON object")
        try:
            norad_id = int(record["NORAD_CAT_ID"])
        except (KeyError, TypeError, ValueError) as exc:
            raise CatalogueError(f"SATCAT record {index} has invalid NORAD_CAT_ID") from exc
        if norad_id <= 0 or norad_id in satcat_by_id:
            raise CatalogueError(f"SATCAT has invalid or duplicate NORAD_CAT_ID: {norad_id}")
        satcat_by_id[norad_id] = record

    enriched: list[dict[str, Any]] = []
    metadata_fields = (
        "OBJECT_ID", "OBJECT_TYPE", "OPS_STATUS_CODE", "OWNER",
        "LAUNCH_DATE", "LAUNCH_SITE", "DECAY_DATE", "PERIOD",
        "APOGEE", "PERIGEE", "RCS", "DATA_STATUS_CODE",
        "ORBIT_CENTER", "ORBIT_TYPE",
    )
    for gp in gp_records:
        norad_id = int(gp["NORAD_CAT_ID"])
        metadata = satcat_by_id.get(norad_id)
        row = dict(gp)
        if metadata is None:
            # CelesTrak GP can publish orbital elements before the corresponding
            # SATCAT row is available. Keep the valid GP record, but never
            # invent SATCAT metadata or reject the entire catalogue snapshot.
            row["OBJECT_TYPE"] = "UNCLASSIFIED"
            row["OBJECT_TYPE_CODE"] = "UNK"
            row["OBJECT_TYPE_SOURCE"] = "SATCAT metadata unavailable"
            row["SATCAT_METADATA_AVAILABLE"] = False
            row["SATCAT_MATCH_STATUS"] = "NO_MATCH"
            enriched.append(row)
            continue

        raw_type = str(metadata.get("OBJECT_TYPE") or "").strip().upper()
        if raw_type not in SATCAT_TYPE_LABELS:
            raise CatalogueError(
                f"NORAD {norad_id} has missing or unsupported SATCAT OBJECT_TYPE"
            )
        for field in metadata_fields:
            if metadata.get(field) is not None:
                row[field] = metadata[field]
        row["OBJECT_TYPE"] = SATCAT_TYPE_LABELS[raw_type]
        row["OBJECT_TYPE_CODE"] = raw_type
        row["OBJECT_TYPE_SOURCE"] = "CelesTrak SATCAT"
        row["SATCAT_METADATA_AVAILABLE"] = True
        row["SATCAT_MATCH_STATUS"] = "MATCHED"
        enriched.append(row)
    return enriched


def download_json(url: str = SOURCE_URL, attempts: int = 5, timeout: int = 180) -> bytes:
    """Fetch the upstream catalogue with a generous timeout and bounded backoff."""
    last_error: Exception | None = None
    retryable_http_statuses = {408, 425, 429, 500, 502, 503, 504}
    for attempt in range(attempts):
        try:
            request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            with urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    raise CatalogueError(f"Upstream returned HTTP {response.status}")
                payload = response.read()
            if not payload:
                raise CatalogueError("Upstream returned an empty response")
            return payload
        except HTTPError as exc:
            # CelesTrak requires clients to stop on every HTTP error. Retrying a
            # 403 can extend an IP-level block, so HTTP responses are never retried.
            raise CatalogueError(
                f"Upstream HTTP {exc.code}: {exc.reason}; request stopped without retry"
            ) from exc
        except (URLError, TimeoutError) as exc:
            last_error = exc

        if attempt + 1 < attempts:
            delay = min(60, 2 ** (attempt + 1))
            print(f"Upstream fetch attempt {attempt + 1}/{attempts} failed: {last_error}; retrying in {delay}s")
            time.sleep(delay)

    raise CatalogueError(
        f"Unable to fetch CelesTrak data after {attempts} attempts "
        f"(timeout={timeout}s): {last_error}"
    )


def get_gp_directory_mtime(root: Path) -> str:
    """Read the GP directory timestamp, caching it for at least one hour.

    This avoids downloading GROUP=active again when CelesTrak has not published
    a new GP dataset, which can otherwise result in an enforced HTTP 403.
    """
    cache_path = root / "data" / "gp-directory-cache.json"
    now = datetime.now(timezone.utc)
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            checked_at = datetime.fromisoformat(cached["checked_at_utc"].replace("Z", "+00:00"))
            age = (now - checked_at).total_seconds()
            if 0 <= age < GP_DIRECTORY_CACHE_MAX_AGE_SECONDS:
                return str(cached["file_mtime"])
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass

    payload = download_json(GP_DIRECTORY_URL)
    try:
        directory = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogueError(f"GP directory response is not valid JSON: {exc}") from exc
    if not isinstance(directory, list) or not directory:
        raise CatalogueError("GP directory response is empty or has an unexpected format")
    entries = [entry for entry in directory if isinstance(entry, dict) and entry.get("FILE_MTIME")]
    if not entries:
        raise CatalogueError("GP directory response does not contain FILE_MTIME")
    file_mtime = max(str(entry["FILE_MTIME"]) for entry in entries)
    cache = {
        "checked_at_utc": now.isoformat().replace("+00:00", "Z"),
        "file_mtime": file_mtime,
        "source_url": GP_DIRECTORY_URL,
    }
    atomic_write(cache_path, (json.dumps(cache, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return file_mtime


def read_previous_manifest(root: Path) -> dict[str, Any]:
    manifest_path = root / "latest.json"
    if not manifest_path.exists():
        return {}
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def atomic_write(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def prune_snapshots(root: Path, keep: int = 10) -> None:
    data_dir = root / "data"
    if not data_dir.exists():
        return
    snapshots = []
    for path in data_dir.glob("active-*.json"):
        match = SNAPSHOT_RE.match(path.name)
        if match:
            snapshots.append((match.group(1), path))
    snapshots.sort(reverse=True)
    for _, path in snapshots[keep:]:
        path.unlink(missing_ok=True)


def publish(payload: bytes, root: Path, upstream_file_mtime: str | None = None) -> dict[str, Any]:
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogueError(f"Upstream response is not valid UTF-8 JSON: {exc}") from exc
    records, newest_epoch = validate_catalogue(decoded)
    digest = hashlib.sha256(payload).hexdigest()
    manifest_path = root / "latest.json"
    if manifest_path.exists():
        try:
            previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            if previous.get("sha256") == digest:
                if upstream_file_mtime:
                    previous["upstream_file_mtime"] = upstream_file_mtime
                    previous["last_checked_at_utc"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    atomic_write(
                        manifest_path,
                        (json.dumps(previous, indent=2, sort_keys=True) + "\n").encode("utf-8"),
                    )
                print(f"Catalogue unchanged ({len(records)} records, sha256 {digest})")
                return previous
        except (OSError, json.JSONDecodeError, AttributeError):
            pass

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    relative_file = f"data/active-{stamp}.json"
    atomic_write(root / relative_file, payload)
    manifest = {
        "schema_version": 1,
        "updated_at_utc": now.isoformat().replace("+00:00", "Z"),
        "source": "CelesTrak GP active group + SATCAT metadata",
        "source_url": SOURCE_URL,
        "metadata_source_url": SATCAT_SOURCE_URL,
        "format": "CelesTrak GP JSON",
        "file": relative_file,
        "sha256": digest,
        "record_count": len(records),
        "latest_epoch_utc": newest_epoch,
        "upstream_file_mtime": upstream_file_mtime,
        "last_checked_at_utc": now.isoformat().replace("+00:00", "Z"),
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write(manifest_path, manifest_bytes)
    prune_snapshots(root, keep=10)
    print(f"Published {len(records)} records to {relative_file}; sha256={digest}")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--input", type=Path, help="Use a local GP JSON fixture instead of fetching CelesTrak")
    parser.add_argument("--satcat-input", type=Path, help="Use a local SATCAT CSV fixture instead of fetching CelesTrak")
    args = parser.parse_args()
    try:
        upstream_file_mtime = None
        if args.input:
            payload = args.input.read_bytes()
        else:
            upstream_file_mtime = get_gp_directory_mtime(args.root)
            previous_manifest = read_previous_manifest(args.root)
            if previous_manifest.get("upstream_file_mtime") == upstream_file_mtime:
                print(
                    "CelesTrak GP data has not changed since the last successful "
                    f"download ({upstream_file_mtime}); skipping GROUP=active fetch."
                )
                return 0
            payload = download_json()
        try:
            gp_records = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CatalogueError(f"GP response is not valid UTF-8 JSON: {exc}") from exc

        satcat_cache = args.root / "data" / "satcat.csv"
        satcat_cache_meta = args.root / "data" / "satcat-cache.json"
        satcat_payload: bytes
        use_cached_satcat = False
        if args.satcat_input:
            satcat_payload = args.satcat_input.read_bytes()
        elif satcat_cache.exists() and satcat_cache_meta.exists():
            try:
                cache_meta = json.loads(satcat_cache_meta.read_text(encoding="utf-8"))
                cached_at = datetime.fromisoformat(
                    cache_meta["downloaded_at_utc"].replace("Z", "+00:00")
                )
                use_cached_satcat = (
                    datetime.now(timezone.utc) - cached_at
                ).total_seconds() < SATCAT_CACHE_MAX_AGE_SECONDS
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                use_cached_satcat = False
            if use_cached_satcat:
                satcat_payload = satcat_cache.read_bytes()
            else:
                satcat_payload = download_json(SATCAT_SOURCE_URL)
        else:
            satcat_payload = download_json(SATCAT_SOURCE_URL)

        try:
            satcat_text = satcat_payload.decode("utf-8-sig")
            satcat_records = list(csv.DictReader(io.StringIO(satcat_text)))
        except (UnicodeDecodeError, csv.Error) as exc:
            raise CatalogueError(f"SATCAT response is not valid UTF-8 CSV: {exc}") from exc
        if not satcat_records:
            raise CatalogueError("SATCAT CSV contained no catalogue records")
        if use_cached_satcat and (
            hashlib.sha256(satcat_payload).hexdigest() != cache_meta.get("sha256")
            or len(satcat_records) != cache_meta.get("record_count")
        ):
            # A cache with a mismatched digest or row count is never trusted.
            use_cached_satcat = False
            satcat_payload = download_json(SATCAT_SOURCE_URL)
            try:
                satcat_text = satcat_payload.decode("utf-8-sig")
                satcat_records = list(csv.DictReader(io.StringIO(satcat_text)))
            except (UnicodeDecodeError, csv.Error) as exc:
                raise CatalogueError(f"SATCAT refresh is not valid UTF-8 CSV: {exc}") from exc
            if not satcat_records:
                raise CatalogueError("Refreshed SATCAT CSV contained no catalogue records")
        if not use_cached_satcat and not args.satcat_input:
            atomic_write(satcat_cache, satcat_payload)
            cache_meta = {
                "source": "CelesTrak SATCAT CSV",
                "source_url": SATCAT_SOURCE_URL,
                "downloaded_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "sha256": hashlib.sha256(satcat_payload).hexdigest(),
                "record_count": len(satcat_records),
            }
            atomic_write(
                satcat_cache_meta,
                (json.dumps(cache_meta, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            )
        validated_gp, _ = validate_catalogue(gp_records)
        enriched = enrich_with_satcat(validated_gp, satcat_records)
        enriched_payload = (json.dumps(enriched, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        publish(enriched_payload, args.root, upstream_file_mtime=upstream_file_mtime)
    except (OSError, CatalogueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
