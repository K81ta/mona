"""Persistent metadata responses shared by online and offline resolution."""

import os
from pathlib import Path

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
        cache = Path(os.environ.get("MONA_CACHE_DIR", Path.home() / ".cache" / "mona"))
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.storage = hishel.SyncSqliteStorage(database_path=cache / "metadata.db")
        self.http = httpx.Client(
            transport=transport,
            follow_redirects=True,
            timeout=60,
            event_hooks={"request": [_ncbi_credentials]},
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.http.close()
        finally:
            self.storage.close()

    def get(self, url, params=None):
        return self._request("GET", url, params)

    def head(self, url, params=None):
        return self._request("HEAD", url, params)

    def _request(self, method, url, params):
        headers = {"Accept-Encoding": "identity"} if method == "HEAD" else None
        request = self.http.build_request(method, url, params=params, headers=headers)
        public_url = _without_api_key(request.url)
        key = f"{method} {public_url}"
        entries = self.storage.get_entries(key)
        if entries and (self.offline or not self.refresh):
            cached = max(entries, key=lambda entry: entry.meta.created_at).response
            return httpx.Response(
                cached.status_code,
                headers=dict(cached.headers.items()),
                content=cached.read(),
                request=httpx.Request(method, cached.metadata["url"]),
            ).raise_for_status()
        if self.offline:
            raise DataError(f"offline metadata cache miss: {key}")
        response = self.http.send(request)
        # Keep credentials out of errors and persisted metadata.
        final_url = _without_api_key(response.url)
        response.request = httpx.Request(method, final_url)
        if response.status_code not in (403, 404, 410):
            response.raise_for_status()
        headers = dict(response.headers)
        if method == "GET" and headers.pop("content-encoding", None):
            headers["content-length"] = str(len(response.content))
        headers.pop("set-cookie", None)
        cached = hishel.Response(
            status_code=response.status_code,
            headers=hishel.Headers(headers),
            stream=iter([response.content]),
            metadata={"url": str(final_url)},
        )
        saved = self.storage.create_entry(hishel.Request(method, str(public_url)), cached, key)
        # Hishel commits the stream as its iterator is consumed. Keep the older
        # entry readable until the entire replacement is available.
        for _ in saved.response.stream:
            pass
        for entry in entries:
            self.storage.remove_entry(entry.id)
        return response.raise_for_status()
