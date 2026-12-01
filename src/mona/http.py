"""Catalog metadata and private archive-location requests."""

import os
from pathlib import Path
from time import time_ns

import hishel
import httpx

from .models import DataError


def _without_api_key(url):
    return url.copy_remove_param("api_key") if "api_key" in url.params else url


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
        self.storage = hishel.SqliteStorage(database_path=cache / "metadata-v2.db", max_size=None)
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
        try:
            self.http.close()
        finally:
            self.storage.close()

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
        safe_url = _without_api_key(request.url).copy_with(query=None, fragment=None)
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

    def _request(self, method, url, params):
        request = self.http.build_request(method, url, params=params, headers=self._headers(method))
        public_url = _without_api_key(request.url)
        key = f"{method} {public_url}"
        if key in self._completed:
            return self._completed[key].raise_for_status()
        entries = self.storage.get_entries(key)
        if entries and (self.offline or not self.refresh):
            latest = max(entries, key=lambda entry: int(entry.request.headers["mona-stored-at"]))
            cached = latest.response
            ttl = 300 if cached.status_code in (404, 410) else 86400
            age = time_ns() - int(latest.request.headers["mona-stored-at"])
            if cached.status_code != 403 and (self.offline or age < ttl * 1_000_000_000):
                return httpx.Response(
                    cached.status_code,
                    headers=dict(cached.headers),
                    content=b"".join(cached.stream),
                    request=httpx.Request(method, latest.request.url),
                ).raise_for_status()
        if self.offline:
            raise DataError(f"offline metadata cache miss: {key}")
        response = self.http.send(request)
        # Keep credentials out of errors and persisted metadata.
        final_url = _without_api_key(response.url)
        response.request = httpx.Request(method, final_url)
        if response.status_code == 403:
            for entry in entries:
                self.storage.remove_entry(entry.id)
        if response.status_code not in (404, 410):
            response.raise_for_status()
        headers = dict(response.headers)
        if method == "GET" and headers.pop("content-encoding", None):
            headers["content-length"] = str(len(response.content))
        headers.pop("set-cookie", None)
        cached = hishel.Response(
            status_code=response.status_code,
            headers=hishel.Headers(headers),
            stream=iter([response.content]),
        )
        # The cache key is the original request. Store its final redirect URL for
        # offline callers that resolve relative links against the returned response.
        stored_request = hishel.Request(method, str(final_url), hishel.Headers({"mona-stored-at": str(time_ns())}))
        saved = self.storage.create_entry(stored_request, cached, key)
        # Hishel commits the stream as its iterator is consumed. Keep the older
        # entry readable until the entire replacement is available.
        for _ in saved.response.stream:
            pass
        # Hishel can pass the network body through if persistence fails. Only
        # retire old entries after a complete replacement is visible to readers.
        if entries and any(entry.id == saved.id for entry in self.storage.get_entries(key)):
            for entry in entries:
                self.storage.remove_entry(entry.id)
        if self.refresh:
            self._completed[key] = response
        return response.raise_for_status()
