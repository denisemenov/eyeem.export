import argparse
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests

GET_USER_PHOTOS_PERSISTED_QUERY_HASH_ENV = "GET_USER_PHOTOS_PERSISTED_QUERY_HASH"
GET_PHOTO_PERSISTED_QUERY_HASH_ENV = "GET_PHOTO_PERSISTED_QUERY_HASH"
GRAPHQL_URL = "https://www.eyeem.com/graphql"

DEFAULT_TIMEOUT_SECS = 30
ERROR_LOG_PATH = "errors.log"

MAX_RETRIES = 10
BACKOFF_INITIAL_SECS = 3.0
BACKOFF_MAX_SECS = 300.0


class RateLimitedError(Exception):
    pass

def parse_args():
    parser = argparse.ArgumentParser(
        description="Download EyeEm photos and metadata via GraphQL API"
    )
    parser.add_argument(
        "--nickname",
        default="",
        help="EyeEm username to scrape (can be set via env)",
    )
    parser.add_argument(
        "--page-limit",
        type=int,
        default=100,
        help="Number of photos to request per GraphQL page (max 100)",
    )
    parser.add_argument(
        "--max-photos",
        type=int,
        default=None,
        help="Stop after this many photos (use for testing)",
    )
    parser.add_argument(
        "--photo-ids",
        default="",
        help="Comma-separated list of photo IDs to download instead of scraping by nickname",
    )
    parser.add_argument(
        "--append-metadata",
        action="store_true",
        help="Keep existing metadata.json entries and merge new data instead of overwriting",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to env file (key=val) holding sensitive defaults",
    )
    return parser.parse_args()


def load_env(path: str) -> Dict[str, str]:
    if not path or not os.path.exists(path):
        return {}
    result: Dict[str, str] = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, val = map(str.strip, line.split("=", 1))
            result[key] = val
    return result


def resolve_env_int(env_vars: Dict[str, str], key: str, default: Optional[int]) -> Optional[int]:
    value = env_vars.get(key)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError:
        return default


def resolve_env_bool(env_vars: Dict[str, str], key: str, default: bool) -> bool:
    value = env_vars.get(key)
    if value is None or value == "":
        return default
    lowered = value.lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    return default


def log_error(message: str) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(ERROR_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {message}\n")
    except OSError:
        print(f"Could not write to error log: {message}")


def resolve_required_env_str(env_vars: Dict[str, str], key: str) -> Optional[str]:
    value = (env_vars.get(key) or "").strip()
    if value:
        return value
    return None


def parse_id_list(value: str) -> List[str]:
    if not value:
        return []
    return [segment.strip() for segment in value.split(",") if segment.strip()]


def request_graphql(session: requests.Session, *, operation_name: str, variables: Dict[str, Any], sha256_hash: str) -> Optional[Dict[str, Any]]:
    params = {
        "operationName": operation_name,
        "variables": json.dumps(variables),
        "extensions": json.dumps(
            {"persistedQuery": {"version": 1, "sha256Hash": sha256_hash}}
        ),
    }
    backoff = BACKOFF_INITIAL_SECS
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(
                GRAPHQL_URL, params=params, timeout=DEFAULT_TIMEOUT_SECS
            )
        except requests.RequestException as exc:
            msg = f"GraphQL request failed ({operation_name}): {exc}"
            print(msg)
            if attempt == MAX_RETRIES:
                log_error(msg)
            if attempt < MAX_RETRIES:
                # exponential backoff with small jitter
                time.sleep(min(backoff + (attempt * 0.1), BACKOFF_MAX_SECS))
                backoff *= 2
                continue
            return None

        if response.status_code == 429 or response.status_code >= 500:
            msg = f"GraphQL rate-limited or server error ({operation_name}): status={response.status_code}"
            print(msg)
            if attempt == MAX_RETRIES:
                log_error(msg)
                if response.status_code == 429:
                    raise RateLimitedError(msg)
            retry_after = response.headers.get("Retry-After")
            if attempt < MAX_RETRIES:
                sleep_for = backoff
                if retry_after:
                    try:
                        sleep_for = max(sleep_for, float(retry_after))
                    except ValueError:
                        pass
                time.sleep(min(sleep_for + (attempt * 0.1), BACKOFF_MAX_SECS))
                backoff *= 2
                continue
            return None

        if response.status_code != 200:
            msg = f"GraphQL request failed ({operation_name}): status={response.status_code}"
            print(msg)
            log_error(msg)
            return None

        try:
            payload = response.json()
        except ValueError as exc:
            msg = f"GraphQL response was not JSON ({operation_name}): {exc}"
            print(msg)
            if attempt == MAX_RETRIES:
                log_error(msg)
            if attempt < MAX_RETRIES:
                time.sleep(min(backoff + (attempt * 0.1), BACKOFF_MAX_SECS))
                backoff *= 2
                continue
            return None

        if isinstance(payload, dict) and payload.get("errors"):
            first = payload["errors"][0] if payload["errors"] else {}
            message = first.get("message") if isinstance(first, dict) else None
            msg = f"GraphQL returned errors ({operation_name}): {message or payload['errors']}"
            print(msg)

            if message and "PersistedQuery" in message:
                log_error(msg)
                print(
                    "Hint: persisted query hash likely changed; set "
                    f"{GET_USER_PHOTOS_PERSISTED_QUERY_HASH_ENV} / {GET_PHOTO_PERSISTED_QUERY_HASH_ENV} in your .env."
                )
                return None

            if message and "Too many requests" in message:
                if attempt < MAX_RETRIES:
                    # Don't spam errors.log on retryable throttling.
                    time.sleep(min(backoff + (attempt * 0.1), BACKOFF_MAX_SECS))
                    backoff *= 2
                    continue
                log_error(msg)
                raise RateLimitedError(msg)

            log_error(msg)
            return None

        return payload

    return None


def fetch_user_photo_ids(
    session: requests.Session,
    nickname: str,
    page_limit: int = 100,
    max_photos: Optional[int] = None,
    sha256_hash: str = "",
) -> List[str]:
    ids: List[str] = []
    offset = 0
    seen = set()

    while True:
        print(f"Fetching photos {offset + 1}-{offset + page_limit} for {nickname}")
        payload = request_graphql(
            session,
            operation_name="getUserPhotos",
            variables={
                "nickname": nickname,
                "offset": offset,
                "limit": page_limit,
                "paginatableName": "photos",
                "isBuyer": True,
            },
            sha256_hash=sha256_hash,
        )
        if not payload:
            break

        user = payload.get("data", {}).get("user")
        if not user:
            msg = "No user data returned"
            print(msg)
            log_error(msg)
            break

        photos = user.get("photos", {})
        items = photos.get("items", [])
        if not items:
            print("No more photos in response")
            break

        for item in items:
            photo_id = item.get("id")
            if not photo_id or photo_id in seen:
                continue
            seen.add(photo_id)
            ids.append(photo_id)
            if max_photos and len(ids) >= max_photos:
                print(f"Reached max limit of {max_photos} photos")
                return ids

        total = photos.get("total")
        limit = photos.get("limit", page_limit)
        offset += limit

        if total and len(ids) >= total:
            break
        if len(items) < limit:
            break
        if offset >= (total or float("inf")):
            break

        time.sleep(0.5)

    return ids


def get_photo_data(session: requests.Session, photo_id: str, sha256_hash: str = "") -> Optional[Dict[str, Any]]:
    print(f"Requesting GraphQL for photo {photo_id}")
    payload = request_graphql(
        session,
        operation_name="getPhoto",
        variables={"photoId": photo_id, "isPhotographer": True},
        sha256_hash=sha256_hash,
    )
    if not payload:
        return None

    photo = payload.get("data", {}).get("photo")
    if not photo:
        msg = f"No photo data for {photo_id}"
        print(msg)
        log_error(msg)
        return None

    thumb_url = photo.get("thumbUrl", "")
    parts = thumb_url.split("/")
    file_id = parts[4] if len(parts) > 4 else None

    metadata = {
        "id": photo.get("id"),
        "title": photo.get("title"),
        "description": photo.get("simpleDescription") or photo.get("description"),
        "simpleDescription": photo.get("simpleDescription"),
        "location": photo.get("location"),
        "width": photo.get("width"),
        "height": photo.get("height"),
        "file_id": file_id,
        "tags": photo.get("tags"),
        "albums": photo.get("albums"),
        "eyevision": photo.get("eyevision"),
        "created_at": photo.get("createdAt"),
        "updated_at": photo.get("updatedAt"),
        "totalLikes": photo.get("totalLikes"),
        "totalComments": photo.get("totalComments"),
        "views": photo.get("views"),
        "liked": photo.get("liked"),
        "marketStatus": photo.get("marketStatus"),
        "partnerStatus": photo.get("partnerStatus"),
        "hidden": photo.get("hidden"),
        "blacklisted": photo.get("blacklisted"),
        "submittedToMarket": photo.get("submittedToMarket"),
        "isForSale": photo.get("isForSale"),
        "market": photo.get("market"),
        "getty": photo.get("getty"),
        "cart": photo.get("cart"),
        "webUrl": photo.get("webUrl"),
        "relativeUrl": photo.get("relativeUrl"),
        "route": photo.get("route"),
        "type": photo.get("type"),
        "thumbUrl": photo.get("thumbUrl"),
        "previewUrl": photo.get("previewUrl"),
        "previewUrlPublic": photo.get("previewUrlPublic"),
    }

    print(
        f"Extracted data for photo {photo_id}: totalLikes={metadata.get('totalLikes')}, totalComments={metadata.get('totalComments')}"
    )
    return metadata


def sanitize_segment(value: Any) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace(" ", "_")
    text = re.sub(r"[^0-9A-Za-z_\-]", "", text)
    return text[:64]


def build_location_label(photo: Dict[str, Any]) -> Optional[str]:
    location = photo.get("location")
    if isinstance(location, dict):
        for key in ("city", "venue", "region", "country"):
            label = sanitize_segment(location.get(key))
            if label:
                return label

    albums = photo.get("albums", {}).get("items", [])
    for kind in ("venue", "city", "country"):
        for album in albums:
            if album.get("type") == kind and album.get("name"):
                label = sanitize_segment(album["name"])
                if label:
                    return label

    for album in albums:
        label = sanitize_segment(album.get("name"))
        if label:
            return label

    return None


def build_date_label(photo: Dict[str, Any]) -> Optional[str]:
    raw_date = photo.get("updated_at") or photo.get("created_at")
    if raw_date and len(raw_date) >= 10:
        return sanitize_segment(raw_date[:10])
    return None


def build_photo_filename(photo: Dict[str, Any]) -> str:
    parts: List[str] = []

    date_label = build_date_label(photo)
    if date_label:
        parts.append(date_label)

    location_label = build_location_label(photo)
    if location_label:
        parts.append(location_label)

    photo_id = sanitize_segment(photo.get("id"))
    if photo_id:
        parts.append(photo_id)

    width = photo.get("width")
    height = photo.get("height")
    if width and height:
        parts.append(f"{width}x{height}")

    filename = "_".join(parts) if parts else str(photo.get("id"))
    return f"{filename}.jpg"


def load_metadata_file(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
        print(f"Unexpected metadata.json format, expected list but got {type(data).__name__}")
        return []
    except (json.JSONDecodeError, OSError) as exc:
        msg = f"Could not read {path}: {exc}"
        print(msg)
        log_error(msg)
        return []


def merge_metadata(existing: List[Dict[str, Any]], new_entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    existing_no_id = [entry for entry in existing if not entry.get("id")]
    existing_map = {entry["id"]: entry for entry in existing if entry.get("id")}
    new_map = {entry["id"]: entry for entry in new_entries if entry.get("id")}

    combined = existing_map.copy()
    combined.update(new_map)

    final: List[Dict[str, Any]] = existing_no_id[:]
    seen_ids = set()

    for entry in existing:
        entry_id = entry.get("id")
        if not entry_id:
            continue
        updated_entry = combined.get(entry_id)
        if updated_entry:
            final.append(updated_entry)
            seen_ids.add(entry_id)

    for entry_id, entry in new_map.items():
        if entry_id not in seen_ids:
            final.append(entry)

    return final


def download_photo(session: requests.Session, photo: Dict[str, Any], output_dir: str) -> None:
    filename = build_photo_filename(photo)
    filepath = os.path.join(output_dir, filename)
    if os.path.exists(filepath):
        print(f"Already downloaded {filename}")
        return

    file_id = photo.get("file_id")
    if not file_id:
        msg = f"file_id missing for {photo.get('id')}, skipping download"
        print(msg)
        log_error(msg)
        return

    width = photo.get("width")
    height = photo.get("height")
    if not width or not height:
        msg = f"Width/height missing for {photo.get('id')}, skipping download"
        print(msg)
        log_error(msg)
        return

    url = f"https://cdn.eyeem.com/thumb/{file_id}/{width}/{height}?watermark=false"
    print(f"Downloading from URL: {url}")

    backoff = BACKOFF_INITIAL_SECS
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(url, timeout=DEFAULT_TIMEOUT_SECS)
        except requests.RequestException as exc:
            msg = f"Failed to download {photo.get('id')}: {exc}"
            print(msg)
            if attempt == MAX_RETRIES:
                log_error(msg)
            if attempt < MAX_RETRIES:
                time.sleep(min(backoff + (attempt * 0.1), BACKOFF_MAX_SECS))
                backoff *= 2
                continue
            return

        if response.status_code == 200:
            with open(filepath, "wb") as f:
                f.write(response.content)
            print(f"Downloaded {filename}")
            return

        if response.status_code == 429 or response.status_code >= 500:
            msg = f"Download rate-limited or server error for {photo.get('id')}: status {response.status_code}"
            print(msg)
            if attempt == MAX_RETRIES:
                log_error(msg)
            retry_after = response.headers.get("Retry-After")
            if attempt < MAX_RETRIES:
                sleep_for = backoff
                if retry_after:
                    try:
                        sleep_for = max(sleep_for, float(retry_after))
                    except ValueError:
                        pass
                time.sleep(min(sleep_for + (attempt * 0.1), BACKOFF_MAX_SECS))
                backoff *= 2
                continue
            return

        msg = f"Failed to download {photo.get('id')}, status {response.status_code}"
        print(msg)
        log_error(msg)
        return


def main() -> None:
    args = parse_args()

    output_dir = "downloads"
    metadata_file = "metadata.json"
    os.makedirs(output_dir, exist_ok=True)

    env_vars = load_env(args.env_file)

    nickname = (args.nickname or "").strip() or (env_vars.get("NICKNAME") or "").strip()
    page_limit = resolve_env_int(env_vars, "PAGE_LIMIT", args.page_limit) or 100
    max_photos = resolve_env_int(env_vars, "MAX_PHOTOS", args.max_photos)

    # CLI wins for append, since there's no '--no-append-metadata' flag.
    append_metadata = bool(args.append_metadata) or resolve_env_bool(
        env_vars, "APPEND_METADATA", False
    )

    photo_ids_source = (args.photo_ids or "").strip() or (env_vars.get("PHOTO_IDS") or "")
    manual_ids = parse_id_list(photo_ids_source)

    get_user_photos_hash = resolve_required_env_str(
        env_vars, GET_USER_PHOTOS_PERSISTED_QUERY_HASH_ENV
    )
    get_photo_hash = resolve_required_env_str(env_vars, GET_PHOTO_PERSISTED_QUERY_HASH_ENV)

    missing: List[str] = []
    if not get_user_photos_hash:
        missing.append(GET_USER_PHOTOS_PERSISTED_QUERY_HASH_ENV)
    if not get_photo_hash:
        missing.append(GET_PHOTO_PERSISTED_QUERY_HASH_ENV)
    if missing:
        msg = (
            "Missing required persisted query hash env vars: "
            + ", ".join(missing)
            + ". Copy .env.example to .env and keep those values updated if EyeEm rotates them."
        )
        print(msg)
        log_error(msg)
        return

    try:
        with requests.Session() as session:
            if manual_ids:
                ids = manual_ids
                context_label = "manual list"
                print(f"Using manual photo IDs: {len(ids)} ids provided")
            else:
                if not nickname:
                    msg = (
                        "No nickname supplied. Set NICKNAME in the env file, pass --nickname, or provide --photo-ids."
                    )
                    print(msg)
                    log_error(msg)
                    return
                ids = fetch_user_photo_ids(
                    session,
                    nickname,
                    page_limit=page_limit,
                    max_photos=max_photos,
                    sha256_hash=get_user_photos_hash,
                )
                context_label = nickname

            print(f"Found {len(ids)} photo IDs for {context_label}")
            if not ids:
                msg = "No photo IDs found, nothing to do."
                print(msg)
                log_error(msg)
                return

            all_metadata = []
            for i, photo_id in enumerate(ids):
                print(f"Processing {i + 1}/{len(ids)}: {photo_id}")
                data = get_photo_data(session, photo_id, sha256_hash=get_photo_hash)
                if data:
                    all_metadata.append(data)
                    download_photo(session, data, output_dir)
                else:
                    msg = f"Failed to get data for {photo_id}"
                    print(msg)
                    log_error(msg)
                time.sleep(1)
    except RateLimitedError as exc:
        msg = (
            f"Rate limited by EyeEm while calling GraphQL. {exc}. "
            "Wait a few minutes and rerun (the script will resume and skip already-downloaded files)."
        )
        print(msg)
        log_error(msg)
        return

    if append_metadata:
        existing_metadata = load_metadata_file(metadata_file)
        print(
            f"Merging {len(all_metadata)} new metadata records with {len(existing_metadata)} existing entries"
        )
        final_metadata = merge_metadata(existing_metadata, all_metadata)
        mode_text = "merged into"
    else:
        final_metadata = all_metadata
        mode_text = "rewritten"

    with open(metadata_file, "w", encoding="utf-8") as f:
        json.dump(final_metadata, f, ensure_ascii=False, indent=4)

    print(f"Metadata {mode_text} {metadata_file} ({len(final_metadata)} entries)")


if __name__ == "__main__":
    main()
