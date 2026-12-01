"""Catalog metadata and private archive-location requests."""

import json
import logging
import os
import sqlite3
from pathlib import Path
from threading import Lock
from time import time_ns

import httpx

from .models import DataError, source_url_is_shareable


def _without_api_key(url):
    return url.copy_remove_param("api_key") if "api_key" in url.params else url


def _public_metadata_url(url):
    return not url.path.startswith("/sdlr/") and source_url_is_shareable(str(url))


def _ncbi_credentials(request):
    # HTTPX carries custom headers across redirects. Scope the key anew at each hop.
    key = os.environ.get("NCBI_API_KEY")
    request.headers.pop("api-key", None)
    request.url = _without_api_key(request.url)
    if key and request.url.scheme == "https":
        if request.url.host == "api.ncbi.nlm.nih.gov" and request.url.path.startswith("/datasets/"):
            request.headers["api-key"] = key
        elif request.url.host == "eutils.ncbi.nlm.nih.gov" and request.url.path.startswith("/entrez/eutils/"):
            request.url = request.url.copy_set_param("api_key", key)


class MetadataClient:
    def __init__(self, offline=False, refresh=False, *, transport=None):
        self.offline = offline
        self.refresh = refresh
        self._completed = {}
        self._private = {}
        cache = Path(os.environ.get("MONA_CACHE_DIR", Path.home() / ".cache" / "mona"))
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._cache_path = cache / "metadata-v3.db"
        self._db = None
        self._db_lock = Lock()
        self.http = httpx.Client(
            transport=transport,
            follow_redirects=True,
            timeout=60,
            event_hooks={"request": [_ncbi_credentials]},
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._private.clear()
        self._completed.clear()
        try:
            self.http.close()
        finally:
            if self._db is not None:
                self._db.close()

    def get(self, url, params=None):
        return self._request("GET", url, params)

    def head(self, url, params=None):
        return self._request("HEAD", url, params)

    def get_private(self, url, params=None, *, fresh=False):
        return self._private_request("GET", url, params, fresh=fresh)

    def head_private(self, url, params=None, *, fresh=False):
        return self._private_request("HEAD", url, params, fresh=fresh)

    def _private_request(self, method, url, params, *, fresh):
        request = self.http.build_request(method, url, params=params, headers=self._headers(method))
        key = (method, str(_without_api_key(request.url)))
        safe_url = request.url.copy_with(username=None, password=None, query=None, fragment=None)
        if safe_url.path.startswith("/sdlr/"):
            safe_url = safe_url.copy_with(path="/sdlr/")
        if not fresh and key in self._private:
            return self._private[key].raise_for_status()
        if self.offline:
            raise DataError(f"offline metadata cache miss: {method} {safe_url}")
        try:
            response = self.http.send(request)
        except httpx.RequestError as exc:
            raise DataError(f"Archive metadata request failed: {method} {safe_url}") from exc
        if not response.is_success:
            response.request = httpx.Request(method, safe_url)
        if not fresh and (response.is_success or response.status_code in (404, 410)):
            self._private[key] = response
        return response.raise_for_status()

    @staticmethod
    def _headers(method):
        return {"Accept-Encoding": "identity"} if method == "HEAD" else None

    def _cache_query(self, sql, params):
        # Archive location workers can share this client. Each statement commits
        # independently, and a cache failure still permits an online lookup.
        with self._db_lock:
            try:
                if self._db is None:
                    self._db = sqlite3.connect(self._cache_path, isolation_level=None, check_same_thread=False)
                    self._db.execute("""
                        CREATE TABLE IF NOT EXISTS responses (
                            key TEXT PRIMARY KEY, stored_at INTEGER NOT NULL, status INTEGER NOT NULL,
                            url TEXT NOT NULL, headers TEXT NOT NULL, body BLOB NOT NULL
                        )
                    """)
                cursor = self._db.execute(sql, params)
                return cursor.fetchone() if cursor.description else None
            except sqlite3.Error as exc:
                if self._db is not None:
                    self._db.close()
                    self._db = None
                logging.getLogger(__name__).warning("Metadata cache unavailable: %s", exc)
                return None

    def _cached_response(self, method, key):
        row = self._cache_query("SELECT stored_at, status, url, headers, body FROM responses WHERE key = ?", (key,))
        if row is None:
            return None
        stored_at, status, url, headers, body = row
        ttl = 300 if status in (404, 410) else 86400
        if not self.offline and time_ns() - stored_at >= ttl * 1_000_000_000:
            return None
        return httpx.Response(status, headers=httpx.Headers(json.loads(headers), encoding="latin-1"),
                              content=body, request=httpx.Request(method, url))

    def _store_response(self, key, response):
        headers = httpx.Headers(response.headers.raw, encoding="latin-1")
        if response.request.method == "GET" and headers.pop("content-encoding", None):
            # HTTPX has already decoded the body.
            headers["content-length"] = str(len(response.content))
        headers.pop("set-cookie", None)
        self._cache_query(
            "INSERT OR REPLACE INTO responses (key, stored_at, status, url, headers, body) VALUES (?, ?, ?, ?, ?, ?)",
            (key, time_ns(), response.status_code, str(response.url), json.dumps(headers.multi_items()), response.content),
        )

    def _request(self, method, url, params):
        request = self.http.build_request(method, url, params=params, headers=self._headers(method))
        public_url = _without_api_key(request.url)
        if not _public_metadata_url(public_url):
            return self._private_request(method, url, params, fresh=False)
        key = f"{method} {public_url}"
        if key in self._completed:
            return self._completed[key].raise_for_status()
        if self.offline or not self.refresh:
            if (cached := self._cached_response(method, key)) is not None:
                return cached.raise_for_status()
        if self.offline:
            raise DataError(f"offline metadata cache miss: {key}")

        try:
            response = self.http.send(request)
        except httpx.RequestError as exc:
            raise DataError(f"Archive metadata request failed: {key}") from exc
        final_url = _without_api_key(response.url)
        shareable = _public_metadata_url(final_url)
        # Keep public redirects for resolving relative links. A signed redirect
        # may be used for this lookup, but neither its URL nor its body is public.
        response.request = httpx.Request(method, final_url if response.is_success or shareable else public_url)
        if response.status_code == 403 or not shareable:
            self._cache_query("DELETE FROM responses WHERE key = ?", (key,))
        if response.status_code not in (404, 410):
            response.raise_for_status()
        if shareable:
            self._store_response(key, response)
        if self.refresh or not shareable:
            self._completed[key] = response
        return response.raise_for_status()
