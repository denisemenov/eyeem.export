# eyeem.export

A standalone GraphQL-based downloader for EyeEm that pulls every photo you can access, preserves the original metadata, and keeps the images at the full resolution reported in the response. It is written for personal archiving and configured through an `.env` file so you can share the code without leaking your username.

## Requirements

- Python 3.10+ (or whatever your local environment already uses)
- `requests`

```bash
python3 -m pip install requests
```

## Setup

1. Clone or copy this repository and `cd` into the project root.
2. Create a virtual environment (`python3 -m venv .venv`) and activate it.
3. Install the dependency: `python3 -m pip install requests`.
4. Copy `.env.example` to `.env` and fill in your `NICKNAME` (and any other overrides).

## Configuration

`eyeem_export.py` understands both CLI flags and `.env` overrides.

| Setting | CLI flag | Env variable | Notes |
| --- | --- | --- | --- |
| EyeEm nickname | `--nickname` | `NICKNAME` | Required unless you supply `--photo-ids`. |
| Page limit per GraphQL call | `--page-limit` | `PAGE_LIMIT` | Max 100. |
| Stop after N photos | `--max-photos` | `MAX_PHOTOS` | Use for tests or partial runs. |
| Manual photo IDs | `--photo-ids` | `PHOTO_IDS` | Comma-separated list; skips pagination. |
| Append metadata | `--append-metadata` | `APPEND_METADATA` | Merge new metadata with existing `metadata.json`. |
| GraphQL hash: getUserPhotos | N/A | `GET_USER_PHOTOS_PERSISTED_QUERY_HASH` | Required. Lists/paginates photo IDs; update if EyeEm rotates persisted-query hashes. |
| GraphQL hash: getPhoto | N/A | `GET_PHOTO_PERSISTED_QUERY_HASH` | Required. Fetches per-photo metadata; update if EyeEm rotates persisted-query hashes. |
| Env file path | `--env-file` | N/A | Defaults to `.env`. |

The `.env.example` file shows the keys you can set so nothing is hard-coded in the script.

## Usage

```bash
.venv/bin/python eyeem_export.py --nickname <your_nickname>
```

To download selected photos by ID without fetching the entire feed:

```bash
.venv/bin/python eyeem_export.py --photo-ids 112070536,14130612
```

If you already have `metadata.json` and want to add more records without overwriting what you collected earlier:

```bash
.venv/bin/python eyeem_export.py --photo-ids 14130760 --append-metadata
```

The script will automatically respect `PHOTO_IDS` from `.env` or the flag you pass on the command line. Manual IDs skip the pagination step entirely.

## What the script does

- Hits EyeEm's GraphQL API (`getUserPhotos` + `getPhoto`) using the persisted query hashes, so you can get the latest metadata without scraping HTML.
- Builds descriptive filenames (`DATE_LOCATION_ID_WIDTHxHEIGHT.jpg`) to avoid overwrites.
- Downloads images from `https://cdn.eyeem.com/thumb/{file_id}/{width}/{height}` using the width/height returned by GraphQL, so every asset stays at the original size.
- Saves metadata for each image into `metadata.json`. When `--append-metadata` is on, it merges new entries into the existing list (new data overrides duplicates, new IDs are appended, blank-ID entries are preserved).
- Keeps a polite delay between requests and skips already downloaded files.

## Output

- `downloads/`: Full-resolution `.jpg` files.
- `metadata.json`: Array of GraphQL metadata objects; run with `--append-metadata` to preserve what was already there.

## Publishing notes

- Ignore `.venv/`, `downloads/`, `metadata.json`, and `.env` so secrets and artifacts are not committed. Use `.env.example` to share configurable values.
- Provide your own `NICKNAME` in `.env`; nothing in this repo hard-codes it.
- EyeEm rotates the persisted-query hashes periodically. If you detect `PersistedQuery` failures, capture the new hashes via dev tools and put them into `.env` as `GET_USER_PHOTOS_PERSISTED_QUERY_HASH` and `GET_PHOTO_PERSISTED_QUERY_HASH`.

Quick DevTools steps to find the hashes:

1. Open eyeem.com, log in, then open DevTools -> Network.
2. Filter for `graphql` and click a request to `https://www.eyeem.com/graphql`.
3. In the request query string, find `extensions` -> `persistedQuery` -> `sha256Hash`.
4. The request also includes `operationName` (either `getUserPhotos` or `getPhoto`). Copy the matching `sha256Hash` into the corresponding env variable.

## Troubleshooting

- If a download fails, inspect the printed URL (`https://cdn.eyeem.com/thumb/...`) and try to open it in the browser; missing permissions or hash changes surface there.
- If the script keeps hitting the same photo, delete the file in `downloads/` and rerun with `--append-metadata` to refresh only that entry.
- If you run with `--append-metadata`, `metadata.json` should only grow (or update existing IDs). It should not shrink unless you ran without `--append-metadata`.
- If you see `Too many requests`, EyeEm is rate limiting you. The script retries with exponential backoff; if it still fails, wait a few minutes and rerun.

---