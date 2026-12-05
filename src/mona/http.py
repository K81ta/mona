"""Archive metadata access scoped to a single command invocation."""

import os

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
    def __init__(self, *, transport=None):
        self._responses = {}
        self.http = httpx.Client(
            transport=transport,
            follow_redirects=True,
            timeout=60,
            event_hooks={"request": [_ncbi_credentials]},
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._responses.clear()
        self.http.close()

    def get(self, url, params=None):
        return self._request("GET", url, params)

    def get_private(self, url, params=None, *, fresh=False):
        return self._request("GET", url, params, fresh=fresh)

    def head(self, url, params=None):
        return self._request("HEAD", url, params)

    def head_private(self, url, *, fresh=False):
        return self._request("HEAD", url, fresh=fresh)

    def _request(self, method, url, params=None, *, fresh=False):
        headers = {"Accept-Encoding": "identity"} if method == "HEAD" else None
        request = self.http.build_request(method, url, params=params, headers=headers)
        key = (method, str(_without_api_key(request.url)))
        if not fresh and key in self._responses:
            return self._responses[key].raise_for_status()

        # Some archive locations embed short-lived credentials in the URL.
        diagnostic_url = request.url.copy_with(username=None, password=None, query=None, fragment=None)
        if diagnostic_url.path.startswith("/sdlr/"):
            diagnostic_url = diagnostic_url.copy_with(path="/sdlr/")
        try:
            response = self.http.send(request)
        except httpx.RequestError as exc:
            raise DataError(f"Archive metadata request failed: {method} {diagnostic_url}") from exc

        # Catalogue readers need the final URL to resolve relative member paths.
        location = _without_api_key(response.url) if response.is_success else diagnostic_url
        response.request = httpx.Request(method, location)
        if not fresh and (response.is_success or response.status_code in (404, 410)):
            self._responses[key] = response
        return response.raise_for_status()
