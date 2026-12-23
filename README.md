# Shutterfly Album Downloader

A Python script that bulk-downloads all albums and photos from Shutterfly using their unofficial site API. Supports rate limiting, exponential backoff, retries, parallel downloads, deduplication, and mid-download token refresh.

I reverse-engineered this from the site's network traffic. It's not documented and may change at any time (Shutterfly is incentivized to prevent bulk downloads), but it has held up so far. If it breaks, open an issue.

I built it for my girlfriend's mom, whose photos were being held ransom by Shutterfly. They make her buy something every year or they delete them, and they don't offer a good way to bulk download. If you're here, chances are you're in a similar situation.

## Requirements

- Python 3.10 or newer
- Pipenv (`pip install pipenv`)

## Quick Start

```bash
git clone https://github.com/JoshBurke/Shutterfly-Album-Downloader.git
cd Shutterfly-Album-Downloader
pipenv install
pipenv run python downloader.py --help
```

Use `pipenv run python` for the commands below so they use the same environment as `pipenv install`. If you see `ModuleNotFoundError: No module named 'requests'`, rerun the two Pipenv commands above from the repository directory. A plain `python` or `python3` command may use a different environment, even if `requests` is installed elsewhere.

Then get your access token (see below) and run:

```bash
export SHUTTERFLY_TOKEN=your_token_here
pipenv run python downloader.py --count-only   # see how many photos you have
pipenv run python downloader.py                 # download everything
```

## Authentication

You need a Shutterfly access token (JWT) to use this script. Tokens last ~23 hours; the script will prompt you for a new one when it expires.

### How to get your token

1. Log in to [photos.shutterfly.com](https://photos.shutterfly.com) in your browser.
2. Open Developer Tools (F12 or right-click → Inspect).
3. Go to the **Network** tab.
4. Navigate to **My Photos → Albums** on Shutterfly in your browser.
5. Look for a request to `cmd.thislife.com/json?method=album.getAlbums`.
6. Click the request and look at the **Request Body** (or "Payload" tab). In the `params` object, the first value is your access token — a long string starting with `eyJ`.
7. Copy the entire token string, export it into your env before you run this script.

```bash
export SHUTTERFLY_TOKEN=eyJr... (your full token here)
```

### Older accounts (LIFE_UID)

Shutterfly's album API needs an internal user ID that, on older accounts, differs from the one in the token. The script looks it up automatically. If you still see "Wrong or missing Parameter" or "Person not found", set it yourself, using the second value from step 6:

```bash
export LIFE_UID=your_uid_here
```

### Token refresh during long downloads

If your token expires mid-download, the script will pause and prompt you. You can either:
- Paste a new token directly into the terminal
- Save a new token to a file called `token.txt` in the directory you ran the script from, then press Enter (best for long tokens, which some terminals cut off)

### Managing credentials

I found it easiest to put values in a `.env` file in the repo root:

```
SHUTTERFLY_TOKEN=eyJr...
```

The `.env` file is gitignored so it won't be committed.

> **Note:** Treat your token like a password — anyone with it can access your photos.

## Usage

### Recommended workflow

1. **Count** — understand the scope:
   ```bash
   pipenv run python downloader.py --count-only
   ```

2. **Download** — let it run. If the token expires, refresh it (easiest via `token.txt`):
   ```bash
   pipenv run python downloader.py
   ```

3. **Speed up** — use parallel downloads:
   ```bash
   pipenv run python downloader.py --parallel-workers 8
   ```

4. **Resume** — if it stopped or some photos failed, run the same command again. Finished photos are skipped.

5. **Compare** — check local vs server to find gaps:
   ```bash
   pipenv run python downloader.py --compare
   ```

6. **Fix gaps** — download what is missing from incomplete albums:
   ```bash
   pipenv run python downloader.py --fix-incomplete
   ```

7. **Dedupe** — remove exact duplicates:
   ```bash
   pipenv run python downloader.py --dedupe --thorough
   ```

### All options

| Flag | Description | Default |
|------|-------------|---------|
| `--token`, `-t` | Access token (or set `SHUTTERFLY_TOKEN` env var) | — |
| `--output-dir`, `-o` | Output directory | `shutterfly_photos` |
| `--rate-limit`, `-r` | Delay before each photo, per worker (seconds) | `0.1` |
| `--parallel-workers`, `-p` | Max parallel downloads | `1` |
| `--count-only`, `-c` | Count albums/photos without downloading | — |
| `--compare` | Compare local downloads vs server | — |
| `--album`, `-a` | Download a single album by name | — |
| `--fix-incomplete` | Download missing photos from incomplete albums | — |
| `--resume-from` | Skip the albums listed before this one | — |
| `--ignore-albums` | Space-separated album names to skip | — |
| `--dedupe` | Find and remove duplicate photos | — |
| `--thorough` | Dedupe all albums (even correctly-sized ones) | — |
| `--verbose`, `-v` | Enable debug logging (tokens are hidden) | — |

### Examples

```bash
# Custom output dir, parallel, with rate limit
pipenv run python downloader.py -t YOUR_TOKEN -o my_photos -p 8 -r 0.5

# Download one album
pipenv run python downloader.py --album "Vacation 2019"

# Ignore specific albums
pipenv run python downloader.py --ignore-albums "Test Album" "Duplicates"

# Dedupe only (no token needed)
pipenv run python downloader.py --dedupe --thorough

# Debug a failing request
pipenv run python downloader.py -v --count-only
```

## What Gets Downloaded

Only photos that are in an album are downloaded. Photos in your library that aren't in any album are **not** included, so check for those before deleting anything from Shutterfly.

Finished photos are recorded in `.download_manifest.jsonl` in the output directory. Running the same command again skips them and downloads only what is missing or has changed size. Keep that file with your photos.

Albums whose names would share a folder (for example "A/B" and "AB") get the album ID added to the folder name.

## Comparing Local and Server Data

`--compare` checks each album's downloaded photos against the server's count. Missing files and files whose size has changed count as missing. Albums downloaded by an older version show as "Not verified" until you run a normal download again.

## Deduplication

`--dedupe` finds files with matching names (e.g. `IMG_1234.jpg` and `IMG_1234_1.jpg`) and removes a copy only if it is byte-for-byte identical. Files that differ in any way, including metadata, are kept.

Use `--thorough` to check all albums, even ones with the expected number of files.

## Testing

```bash
pipenv install --dev
pipenv run pytest
```

Tests run against a local imitation of Shutterfly and never contact the real site. CI runs automatically on PRs via GitHub Actions.
