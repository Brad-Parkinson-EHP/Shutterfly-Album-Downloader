import argparse
import base64
import json
import mimetypes
import os
import random
import re
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote, quote_plus, unquote, urlencode

import requests
from requests.adapters import HTTPAdapter

T = TypeVar('T')
Album = dict[str, Any]

# (connect, read) seconds. The read timeout applies between chunks, not to the whole file.
REQUEST_TIMEOUT = (10, 60)
MOMENT_RECORD_LENGTH = 277
MANIFEST_NAME = '.download_manifest.jsonl'
TOKEN_FILE = Path('token.txt')

# Public client key embedded in Shutterfly's web app; not user-specific.
PHOTOS_API_KEY = 'zlrHU7h6cTGTApk3IbOU0aVuxlEJkPeA'

# Shutterfly rejects requests that don't look like they came from its web app.
# JSON payloads must also be sent with a form-encoded content type.
BROWSER_HEADERS = {
    'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
    'Origin': 'https://photos.shutterfly.com',
    'Referer': 'https://photos.shutterfly.com/',
    'User-Agent': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                   'AppleWebKit/605.1.15 (KHTML, like Gecko) '
                   'Version/18.5 Safari/605.1.15'),
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Accept-Language': 'en-US,en;q=0.9',
    'Sec-Fetch-Dest': 'empty',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Site': 'cross-site',
}

_backoff_sleep = time.sleep


class ShutterflyError(Exception):
    """A request that failed for good."""


class TokenRejectedError(Exception):
    """Shutterfly refused the current token."""


class TokenUnavailableError(Exception):
    """A new token is needed and none can be obtained, so the run must stop."""


class Manifest:
    """Append-only record of finished downloads, keyed by album folder and moment ID."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = output_dir
        self.path = output_dir / MANIFEST_NAME
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], tuple[str, int]] = {}
        if not self.path.exists():
            return
        text = self.path.read_text(encoding='utf-8')
        for line in text.splitlines():
            try:
                e = json.loads(line)
                self._entries[e['album'], e['moment']] = (e['file'], e['size'])
            except (ValueError, KeyError, TypeError):
                continue  # a line cut short by a crash; that photo is downloaded again
        if text and not text.endswith('\n'):
            with open(self.path, 'a', encoding='utf-8') as f:
                f.write('\n')

    def record(self, album: str, moment: str, filename: str, size: int) -> None:
        entry = {'album': album, 'moment': moment, 'file': filename, 'size': size}
        with self._lock:
            self._entries[album, moment] = (filename, size)
            with open(self.path, 'a', encoding='utf-8') as f:
                f.write(json.dumps(entry) + '\n')

    def is_complete(self, album: str, moment: str) -> bool:
        entry = self._entries.get((album, moment))
        if entry is None:
            return False
        filename, size = entry
        try:
            return (self.output_dir / album / filename).stat().st_size == size
        except OSError:
            return False

    def has_album(self, album: str) -> bool:
        return any(a == album for a, _ in self._entries)

    def complete_count(self, album: str) -> int:
        return sum(1 for a, m in list(self._entries) if a == album and self.is_complete(a, m))

    def repoint(self, album: str, removed: str, kept: str) -> None:
        for (a, moment), (filename, size) in list(self._entries.items()):
            if a == album and filename == removed:
                self.record(a, moment, kept, size)


class ShutterflyDownloader:
    def __init__(self, access_token: str | None, output_dir: str | Path = "downloads",
                 rate_limit_delay: float = 0.1, max_retries: int = 3,
                 ignore_albums: list[str] | None = None, max_parallel_workers: int = 1,
                 verbose: bool = False) -> None:
        self.access_token = access_token or ''
        self.verbose = verbose
        self.output_dir = Path(output_dir)
        self.rate_limit_delay = rate_limit_delay
        self.max_retries = max_retries
        self.ignore_albums = set(ignore_albums or [])
        self.max_parallel_workers = max_parallel_workers
        self.session = requests.Session()
        self.session.mount('https://', HTTPAdapter(pool_maxsize=max(10, max_parallel_workers)))
        self._token_lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._token_unavailable = False
        self._life_uid: str | None = None

        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.manifest = Manifest(self.output_dir)
        ignore_file = self.output_dir / 'ignore_albums.txt'
        if ignore_file.exists():
            lines = ignore_file.read_text(encoding='utf-8').splitlines()
            self.ignore_albums.update(line.strip() for line in lines if line.strip())

        self.claims: dict[str, Any] = {}
        self.token_expiry = datetime.max
        if self.access_token:
            self.claims, self.token_expiry = self._parse_token(self.access_token)
            self._debug(f"Token expiry: {self.token_expiry}")
            self._debug(f"Claims keys: {list(self.claims)}")

    def _redact(self, text: str) -> str:
        """Remove access tokens from text that is about to be printed."""
        if self.access_token:
            for form in (self.access_token, quote(self.access_token, safe=''), quote_plus(self.access_token)):
                text = text.replace(form, '[token]')
        return re.sub(r'accessToken=[^&\s\'")]+', 'accessToken=[token]', text)

    def _debug(self, msg: str) -> None:
        if self.verbose:
            print(f"[DEBUG] {self._redact(msg)}")

    @staticmethod
    def _parse_token(token: str) -> tuple[dict[str, Any], datetime]:
        """Return (claims, expiry) for a JWT or a URL-encoded base64 JSON blob.

        Unrecognised formats are still usable; they get a 1-hour expiry.
        """
        parts = token.split('.')
        body = parts[1] if len(parts) == 3 else unquote(token)
        body = body.replace('+', '-').replace('/', '_').rstrip('=')
        try:
            claims = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
            if 'exp' in claims:
                return claims, datetime.fromtimestamp(claims['exp'])
            return claims, datetime.now() + timedelta(hours=1)
        except (ValueError, TypeError):
            print("Warning: Could not parse token format. Setting default expiration to 1 hour.")
            return {}, datetime.now() + timedelta(hours=1)

    def update_access_token(self, new_token: str) -> None:
        self.claims, self.token_expiry = self._parse_token(new_token)
        self.access_token = new_token

    def _refresh_token(self, stale_token: str) -> None:
        """Ask for a new token, once, however many workers need it."""
        with self._token_lock:
            if self.access_token != stale_token:
                return
            if self._token_unavailable:
                raise TokenUnavailableError("No valid access token")

            print("\nThe access token has expired or was rejected. Please provide a new one.")
            print(f"1. Save it to {TOKEN_FILE.absolute()} and press Enter (best for long tokens)")
            print("2. Or paste it here")
            while True:
                new_token = ''
                if TOKEN_FILE.exists():
                    new_token = TOKEN_FILE.read_text(encoding='utf-8').strip()
                    TOKEN_FILE.unlink()
                if not new_token:
                    try:
                        new_token = input("Enter token: ").strip()
                    except EOFError:
                        self._token_unavailable = True
                        raise TokenUnavailableError("No valid access token") from None
                if not new_token:
                    continue
                if new_token == stale_token:
                    print("That is the same token. Please copy a fresh one.")
                    continue
                if self._parse_token(new_token)[1] <= datetime.now():
                    print("That token has already expired. Please copy a fresh one.")
                    continue
                self.update_access_token(new_token)
                print("Access token updated successfully")
                return

    def _retry(self, operation: Callable[[], T]) -> T:
        """Run operation until it succeeds, refreshing the token and backing off as needed.

        The operation must read self.access_token itself, so a retry uses a refreshed token.
        """
        failures = 0
        while True:
            token = self.access_token
            if datetime.now() >= self.token_expiry:
                self._refresh_token(token)
                continue
            try:
                return operation()
            except TokenRejectedError:
                self._refresh_token(token)
            except requests.exceptions.RequestException as e:
                message = self._redact(str(e))
                status = e.response.status_code if e.response is not None else None
                retryable = status is None or status >= 500 or status in (403, 408, 429)
                failures += 1
                if not retryable or failures > self.max_retries:
                    raise ShutterflyError(message) from None
                wait_time = (2 ** failures) + (random.random() * 0.5)
                print(f"Request failed: {message}\nRetrying in {wait_time:.1f} seconds...")
                _backoff_sleep(wait_time)

    @staticmethod
    def _raise_if_token_rejected(response: requests.Response) -> None:
        if response.status_code == 401 or 'invalid token' in response.text[:2000].lower():
            raise TokenRejectedError

    def make_request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """Send one request with browser-like headers and raise on any HTTP error."""
        headers = BROWSER_HEADERS | kwargs.pop('headers', {})
        if 'json' in kwargs:
            kwargs['data'] = json.dumps(kwargs.pop('json'))
        self._debug(f"Request: {method.upper()} {url}")
        if 'data' in kwargs:
            self._debug(f"Payload: {self._redact(kwargs['data'])[:500]}")

        response = self.session.request(method, url, headers=headers, timeout=REQUEST_TIMEOUT, **kwargs)
        self._debug(f"Response: {response.status_code}")
        if not response.ok:
            self._debug(f"Response body: {response.text[:500]}")
            self._raise_if_token_rejected(response)
        response.raise_for_status()
        return response

    def _call_api(self, method: str, build_params: Callable[[], list[Any]], sub_source: str) -> dict[str, Any]:
        def operation() -> dict[str, Any]:
            response = self.make_request('post', f'https://cmd.thislife.com/json?method={method}', json={
                "method": method,
                "params": build_params(),
                "headers": {"X-SFLY-SubSource": sub_source},
                "id": None,
            })
            data: dict[str, Any] = response.json()
            result = data.get('result') or {}
            if not result.get('success'):
                message = result.get('message') or 'Unknown error'
                if 'invalid token' in message.lower():
                    raise TokenRejectedError
                raise ShutterflyError(message)
            return data

        return self._retry(operation)

    def _fetch_life_uid(self) -> str | None:
        """Look up the ThisLife UID, which older accounts can't get from the token."""
        try:
            response = self.make_request(
                'post', 'https://photos-api3.shutterfly.com/photos/json?method=getStartupInfo',
                json={"method": "getStartupInfo",
                      "params": [self.access_token, None, None, True, True],
                      "id": None},
                headers={'Authorization': f'Bearer {self.access_token}',
                         'x-api-key': PHOTOS_API_KEY,
                         'Sfly-transactionId': str(uuid.uuid4()),
                         'Origin': 'https://photos3.shutterfly.com'})
            uid = response.json()['result']['payload']['person']['life_permissions'][0]['life']['uid']
            return str(uid)
        except (requests.exceptions.RequestException, TokenRejectedError,
                KeyError, IndexError, TypeError) as e:
            self._debug(f"ThisLife UID lookup failed ({type(e).__name__}): {e}")
            return None

    def _resolve_user_id(self) -> str | None:
        """Find the user ID: LIFE_UID, then Shutterfly's startup API, then the token."""
        env_uid = os.environ.get('LIFE_UID')
        if env_uid:
            return env_uid
        if self._life_uid is None:
            self._life_uid = self._fetch_life_uid()
        return self._life_uid or self.claims.get('sfly_uid')

    def get_albums(self) -> list[Album]:
        """Fetch all albums from Shutterfly"""
        try:
            data = self._call_api(
                'album.getAlbums',
                lambda: [self.access_token, self._resolve_user_id(), None, None, True],
                'library')
        except ShutterflyError as e:
            raise ShutterflyError(
                f"Failed to get albums: {e}\nIf this mentions a wrong parameter or a missing person, "
                "set LIFE_UID (see the README).") from None

        groups = data['result']['payload']
        skipped = sum(len(group) for group in groups[1:] if isinstance(group, list))
        if skipped:
            print(f"Warning: Shutterfly also returned {skipped} entries outside the main album list; "
                  "they are not downloaded.")
        return [{'id': p['story']['uid'],
                 'name': p['story']['name'],
                 'photo_count': p['story']['visible_moment_count']} for p in groups[0]]

    def get_album_contents(self, album_id: str) -> dict[str, Any]:
        """Fetch contents of a specific album"""
        return self._call_api(
            'album.getAlbum',
            lambda: [self.access_token, album_id, "startupItem", None, False, True, True],
            'albums')

    def extract_moment_ids(self, moments_string: str) -> list[str]:
        """Extract the 16-digit moment IDs (without leading zeros) from fixed-width records"""
        records = [moments_string[i:i + MOMENT_RECORD_LENGTH]
                   for i in range(0, len(moments_string), MOMENT_RECORD_LENGTH)]
        ids = [record[9:25] for record in records]
        if len(moments_string) % MOMENT_RECORD_LENGTH or not all(re.fullmatch('[0-9]{16}', i) for i in ids):
            raise ShutterflyError("Unexpected album data; Shutterfly may have changed its format")
        return [i.lstrip('0') for i in ids]

    def build_download_url(self, moment_id: str) -> str:
        params = {'accessToken': self.access_token, 'momentId': moment_id, 'source': 'library'}
        return f"https://io.thislife.com/download?{urlencode(params)}"

    @staticmethod
    def sanitize_filename(filename: str) -> str:
        """Remove invalid characters from an album name"""
        return "".join(c for c in filename if c.isalnum() or c in (' ', '-', '_')).rstrip()

    def album_folders(self, albums: list[Album]) -> dict[str, str]:
        """Map each album ID to its own folder name.

        Names that are empty or clash once sanitized get the album ID appended. Case is
        ignored because macOS and Windows treat "Trip" and "trip" as the same folder.
        """
        names = {a['id']: self.sanitize_filename(a['name']) for a in albums}
        counts = Counter(name.casefold() for name in names.values())
        return {album_id: name if name and counts[name.casefold()] == 1
                else f"{name or 'album'}_{self.sanitize_filename(album_id)}"
                for album_id, name in names.items()}

    @staticmethod
    def _response_filename(response: requests.Response, fallback_stem: str) -> str:
        """Get a safe local filename from the response headers"""
        headers = Message()
        headers['content-disposition'] = response.headers.get('content-disposition', '')
        name = headers.get_filename() or ''
        try:
            name = name.encode('latin-1').decode('utf-8')  # raw UTF-8 headers arrive as latin-1
        except UnicodeError:
            pass
        name = re.sub(r'[<>:"|?*\x00-\x1f]', '_', name.replace('\\', '/').split('/')[-1]).strip(' .')
        if not name:
            content_type = response.headers.get('content-type', '').split(';')[0]
            return fallback_stem + (mimetypes.guess_extension(content_type) or '.jpg')
        stem, ext = os.path.splitext(name)
        # Filesystems allow 255 bytes; leave room for the extension and a _N suffix.
        return stem.encode()[:200].decode(errors='ignore') + ext[:20]

    def _place_file(self, temp_path: Path, filename: str, stats: dict[str, int] | None) -> Path:
        """Move a finished download to a free name, never overwriting a different file"""
        stem, ext = os.path.splitext(filename)
        target = temp_path.parent / filename
        with self._file_lock:
            suffix = 0
            while target.exists():
                is_different, difference = self.files_are_different(target, temp_path)
                if suffix == 0 and stats is not None:
                    stats['same_name_count'] += 1
                    if difference:
                        stats[f'different_{difference}'] += 1
                if not is_different:
                    return target
                suffix += 1
                target = temp_path.parent / f"{stem}_{suffix}{ext}"
            temp_path.replace(target)
        return target

    def download_photo(self, moment_id: str, folder: str, index: int,
                       duplicate_stats: dict[str, int] | None = None) -> bool:
        """Download one photo into an album folder, unless it is already there"""
        if self.manifest.is_complete(folder, moment_id):
            return True

        album_dir = self.output_dir / folder
        album_dir.mkdir(parents=True, exist_ok=True)
        temp_path = album_dir / f".{moment_id}.part"

        def fetch() -> str:
            response = self.make_request('get', self.build_download_url(moment_id), stream=True)
            with closing(response):
                content_type = response.headers.get('content-type', '')
                if content_type.startswith(('application/json', 'text/html')):
                    self._raise_if_token_rejected(response)
                    raise requests.exceptions.RequestException(f"Got {content_type} instead of a photo")
                # urllib3 2+ raises if the body is shorter than Content-Length.
                with open(temp_path, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=65536):
                        f.write(chunk)
                if temp_path.stat().st_size == 0:
                    raise requests.exceptions.RequestException("Got an empty file")
                return self._response_filename(response, f"photo_{index:04d}_{moment_id}")

        try:
            time.sleep(self.rate_limit_delay)
            filename = self._retry(fetch)
            path = self._place_file(temp_path, filename, duplicate_stats)
            self.manifest.record(folder, moment_id, path.name, path.stat().st_size)
            print(f"Downloaded: {folder}/{path.name}")
            return True
        except (ShutterflyError, OSError) as e:
            print(f"Error downloading moment_id {moment_id} for album {folder}: {self._redact(str(e))}")
            return False
        finally:
            temp_path.unlink(missing_ok=True)

    @staticmethod
    def files_are_different(file1: Path, file2: Path) -> tuple[bool, str | None]:
        """Compare two files byte by byte; the second value is 'size', 'content' or None"""
        if file1.stat().st_size != file2.stat().st_size:
            return True, 'size'
        with open(file1, 'rb') as f1, open(file2, 'rb') as f2:
            while chunk := f1.read(65536):
                if chunk != f2.read(65536):
                    return True, 'content'
        return False, None

    def download_album(self, album_id: str, folder: str,
                       duplicate_stats: dict[str, int] | None = None) -> tuple[int, int]:
        """Download all photos in an album and return (successful, failed)"""
        contents = self.get_album_contents(album_id)
        all_ids = self.extract_moment_ids(contents['result']['payload'].get('moments') or '')
        moment_ids = list(dict.fromkeys(all_ids))
        already_done = sum(self.manifest.is_complete(folder, m) for m in moment_ids)
        print(f"Found {len(moment_ids)} photos in album ({already_done} already downloaded)")

        successful = failed = 0
        executor = ThreadPoolExecutor(max_workers=self.max_parallel_workers)
        try:
            futures = [executor.submit(self.download_photo, moment_id, folder, index, duplicate_stats)
                       for index, moment_id in enumerate(moment_ids, start=1)]
            for future in as_completed(futures):
                if future.result():
                    successful += 1
                else:
                    failed += 1
        finally:
            # On Ctrl-C or a missing token, drop the rest of the queue. Don't wait for running
            # workers: one may be stuck at the token prompt.
            executor.shutdown(wait=False, cancel_futures=True)
        return successful, failed

    def _download_albums(self, albums: list[Album], folders: dict[str, str]) -> tuple[int, int]:
        """Download several albums, carrying on past any that fail"""
        total_successful = total_failed = 0
        stats = {'same_name_count': 0, 'different_size': 0, 'different_content': 0}
        failed_albums = []

        for album in albums:
            print(f"\nProcessing album: {album['name']} ({album['photo_count']} photos)")
            try:
                successful, failed = self.download_album(album['id'], folders[album['id']], stats)
            except ShutterflyError as e:
                print(f"Failed to get album contents for {album['name']}: {e}")
                successful, failed = 0, max(1, album['photo_count'])
            if failed:
                failed_albums.append(f"{album['name']} ({failed} failed)")
            elif successful < album['photo_count']:
                print(f"Warning: Shutterfly counts {album['photo_count']} photos in this album "
                      f"but listed only {successful}")
            total_successful += successful
            total_failed += failed

        print("\nDownload finished" + (" with failures" if total_failed else ""))
        print(f"Total downloaded or already present: {total_successful}")
        print(f"Total failed downloads: {total_failed}")
        if stats['same_name_count']:
            print(f"Photos sharing a filename: {stats['same_name_count']} "
                  f"({stats['different_size'] + stats['different_content']} different, all kept)")
        if failed_albums:
            print("Albums with failures (run the same command again to retry):")
            for line in failed_albums:
                print(f"- {line}")
        return total_successful, total_failed

    def should_ignore_album(self, album_name: str) -> bool:
        return album_name in self.ignore_albums or self.sanitize_filename(album_name) in self.ignore_albums

    def _without_ignored(self, albums: list[Album]) -> list[Album]:
        for album in albums:
            if self.should_ignore_album(album['name']):
                print(f"Ignoring album: {album['name']}")
        return [a for a in albums if not self.should_ignore_album(a['name'])]

    def download_all_albums(self, resume_from: str | None = None) -> tuple[int, int]:
        """Download all albums and their photos"""
        albums = self.get_albums()
        folders = self.album_folders(albums)
        print(f"Found {len(albums)} albums")

        if resume_from:
            names = [album['name'] for album in albums]
            if resume_from in names:
                print(f"Resuming from album: {resume_from}")
                albums = albums[names.index(resume_from):]
            else:
                print(f"Warning: Album '{resume_from}' not found, starting from beginning")
        return self._download_albums(self._without_ignored(albums), folders)

    def download_single_album(self, album_name: str) -> tuple[int, int]:
        """Download every album with this name"""
        albums = self.get_albums()
        matches = [a for a in albums if a['name'] == album_name]
        if not matches:
            print("\nAvailable albums:")
            for album in albums:
                print(f"- {album['name']}")
            raise ShutterflyError(f"Album not found: {album_name}")
        return self._download_albums(matches, self.album_folders(albums))

    def count_items(self) -> tuple[int, int]:
        """Count total number of albums and photos without downloading"""
        albums = self.get_albums()
        total_photos = sum(album['photo_count'] for album in albums)
        print(f"\nFound {len(albums)} albums containing {total_photos} total photos:")
        for album in albums:
            print(f"- {album['name']}: {album['photo_count']} photos")
        return len(albums), total_photos

    @staticmethod
    def _local_files(album_dir: Path) -> list[Path]:
        """List an album folder's photos, skipping hidden files such as .DS_Store"""
        return [f for f in album_dir.iterdir() if f.is_file() and not f.name.startswith('.')]

    def _local_folders(self) -> list[Path]:
        return sorted(d for d in self.output_dir.iterdir() if d.is_dir())

    def _local_count(self, folder: str) -> tuple[int, bool]:
        """Return (photos present, whether that count was checked against the manifest)"""
        if self.manifest.has_album(folder):
            return self.manifest.complete_count(folder), True
        album_dir = self.output_dir / folder
        return (len(self._local_files(album_dir)) if album_dir.is_dir() else 0), False

    def compare_local_vs_server(self) -> None:
        """Compare local downloaded photos against server counts"""
        albums = self.get_albums()
        folders = self.album_folders(albums)
        print("\nComparison Results:")
        print("-" * 72)
        print(f"{'Album Folder':<40} {'Server':<8} {'Local':<8} Status")
        print("-" * 72)

        incomplete = []
        unverified = 0
        local_total = 0
        for album in sorted(albums, key=lambda a: folders[a['id']]):
            folder, server = folders[album['id']], album['photo_count']
            local, verified = self._local_count(folder)
            local_total += local
            if server and not (self.output_dir / folder).is_dir():
                status = "Not downloaded"
            elif local < server:
                status = f"Missing {server - local}"
            elif verified:
                status = "Complete"
            else:
                status = "Not verified" if server else "Empty"
                unverified += bool(server)
            if local < server:
                incomplete.append(f"{album['name']} ({server - local} missing)")
            print(f"{folder[:39]:<40} {server:<8} {local:<8} {status}")

        for album_dir in self._local_folders():
            if album_dir.name not in folders.values():
                print(f"{album_dir.name[:39]:<40} {'?':<8} {len(self._local_files(album_dir)):<8} Local only")

        print(f"\nTotal photos on server: {sum(a['photo_count'] for a in albums)}")
        print(f"Total photos locally: {local_total}")
        if incomplete:
            print("\nIncomplete albums (use --fix-incomplete to download what is missing):")
            for line in incomplete:
                print(f"- {line}")
        if unverified:
            print(f"\n{unverified} albums have enough files but were not downloaded by this version, "
                  "so damaged files can't be detected. Run a normal download to verify them.")

    def redownload_incomplete_albums(self) -> tuple[int, int]:
        """Download the missing photos from every incomplete album"""
        albums = self.get_albums()
        folders = self.album_folders(albums)
        incomplete = [a for a in self._without_ignored(albums)
                      if self._local_count(folders[a['id']])[0] < a['photo_count']]
        incomplete.sort(key=lambda a: a['photo_count'])
        print(f"\n{len(incomplete)} incomplete albums")
        return self._download_albums(incomplete, folders)

    @staticmethod
    def _copy_groups(path: Path) -> set[tuple[str, str, int]]:
        """Keys shared by possible copies: name with and without a _N suffix, extension, size"""
        size = path.stat().st_size
        return {(stem, path.suffix.lower(), size) for stem in (path.stem, re.sub(r'_\d+$', '', path.stem))}

    def dedupe_album(self, album_dir: Path) -> int:
        """Remove byte-identical copies with matching names, keeping the shortest name"""
        removed = 0
        kept: dict[tuple[str, str, int], list[Path]] = {}
        for path in sorted(self._local_files(album_dir), key=lambda p: (len(p.name), p.name)):
            groups = self._copy_groups(path)
            candidates = [k for group in groups for k in kept.get(group, [])]
            original = next((k for k in candidates if not self.files_are_different(k, path)[0]), None)
            if original:
                print(f"Removing duplicate: {path.name} (identical to {original.name})")
                self.manifest.repoint(album_dir.name, path.name, original.name)
                path.unlink()
                removed += 1
            else:
                for group in groups:
                    kept.setdefault(group, []).append(path)
        return removed

    def dedupe_all(self, thorough: bool = False) -> int:
        """Run deduplication across all album directories"""
        server_counts: dict[str, int] = {}
        if not thorough and self.access_token:
            albums = self.get_albums()
            folders = self.album_folders(albums)
            server_counts = {folders[a['id']]: a['photo_count'] for a in albums}

        total_removed = 0
        for album_dir in self._local_folders():
            server_count = server_counts.get(album_dir.name)
            if server_count is not None and len(self._local_files(album_dir)) <= server_count:
                continue
            print(f"Checking {album_dir.name}")
            total_removed += self.dedupe_album(album_dir)
        print(f"\nDeduplication complete. Removed {total_removed} duplicate files")
        return total_removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Download or count Shutterfly albums and photos')
    parser.add_argument('--token', '-t', help='Shutterfly access token')
    parser.add_argument('--output-dir', '-o', default='shutterfly_photos',
                        help='Output directory for downloaded photos')
    parser.add_argument('--rate-limit', '-r', type=float, default=0.1,
                        help='Delay before each photo download, per worker, in seconds')
    parser.add_argument('--parallel-workers', '-p', type=int, default=1,
                        help='Number of photos to download at the same time')
    parser.add_argument('--count-only', '-c', action='store_true',
                        help='Only count albums and photos without downloading')
    parser.add_argument('--resume-from', help='Skip the albums listed before this one')
    parser.add_argument('--compare', action='store_true',
                        help='Compare local downloads with server data')
    parser.add_argument('--album', '-a', help='Download a single album by name')
    parser.add_argument('--fix-incomplete', action='store_true',
                        help='Download missing photos from incomplete albums')
    parser.add_argument('--ignore-albums', nargs='+', help='List of album names to ignore')
    parser.add_argument('--dedupe', action='store_true',
                        help='Find and remove exact duplicate photos (keeps files with different content)')
    parser.add_argument('--thorough', action='store_true',
                        help='When deduping, check all albums even if they have the correct number of files')
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='Enable debug logging (tokens are hidden)')
    args = parser.parse_args(argv)

    token = args.token or os.environ.get('SHUTTERFLY_TOKEN')
    if not token and not args.dedupe:
        try:
            token = input("Enter Shutterfly access token: ").strip()
        except EOFError:
            pass
        if not token:
            print("An access token is required", file=sys.stderr)
            return 1

    downloader = ShutterflyDownloader(
        access_token=token,
        output_dir=args.output_dir,
        rate_limit_delay=args.rate_limit,
        ignore_albums=args.ignore_albums,
        max_parallel_workers=args.parallel_workers,
        verbose=args.verbose,
    )

    failed = 0
    try:
        if args.dedupe:
            downloader.dedupe_all(thorough=args.thorough)
        elif args.count_only:
            downloader.count_items()
        elif args.compare:
            downloader.compare_local_vs_server()
        elif args.fix_incomplete:
            _, failed = downloader.redownload_incomplete_albums()
        elif args.album:
            _, failed = downloader.download_single_album(args.album)
        else:
            _, failed = downloader.download_all_albums(resume_from=args.resume_from)
    except (ShutterflyError, TokenUnavailableError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to continue.", file=sys.stderr, flush=True)
        # A normal exit would wait for worker threads, one of which may be stuck at the token prompt.
        os._exit(130)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
