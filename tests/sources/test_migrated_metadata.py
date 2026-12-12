"""Metadata caching and retry behavior carried forward from v0.7.0."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from gzip import compress
from threading import Event

import httpx
import pytest

from mona.application.context import Context
from mona.sources.metadata import MetadataClient


def test_metadata_plan_scope_reuses_inflight_requests_without_stalling_other_keys(
    monkeypatch,
):
    url = "https://archive.example.org/list"
    missing = "https://archive.example.org/absent"
    started, waiting, complete = Event(), Event(), Event()
    calls = []

    class JoinedFuture(Future):
        def result(self, *args, **kwargs):
            waiting.set()
            return super().result(*args, **kwargs)

    def respond(request):
        calls.append((request.method, str(request.url)))
        if str(request.url) == url:
            started.set()
            assert complete.wait(5)
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=compress(str(calls.count(("GET", url))).encode()),
            )
        return httpx.Response(404)

    monkeypatch.setattr("mona.sources.metadata.Future", JoinedFuture)
    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        with client.operation(), ThreadPoolExecutor(3) as workers:

            def submit(call, target):
                return workers.submit(copy_context().run, call, target)

            initial = submit(client.get, url)
            try:
                assert started.wait(5)
                duplicate = submit(client.get, url)
                assert waiting.wait(5)
                with pytest.raises(httpx.HTTPStatusError) as absent:
                    submit(client.head, missing).result(timeout=3)
                assert absent.value.response.status_code == 404
            finally:
                complete.set()
            assert (
                initial.result(timeout=3).text
                == duplicate.result(timeout=3).text
                == "1"
            )
            with pytest.raises(httpx.HTTPStatusError) as repeated:
                client.head(missing)
            assert repeated.value.response.status_code == 404

        assert calls == [("GET", url), ("HEAD", missing)]
        with client.operation():
            assert client.get(url).text == "2"


def test_final_metadata_rate_limit_is_shared_by_default_transfer_policy(
    tmp_path, monkeypatch
):
    class Clock:
        now = 1.0

        def monotonic(self):
            return self.now

    now = Clock()
    monkeypatch.setattr("mona.transport.time", now)
    host = "archive.example.org"
    catalog_times = []
    with Context(tmp_path) as context:
        retry = context.storage.transfer.retry
        assert retry is context.registry.get("url").client.retry

        def advance(delay):
            now.now += delay

        def respond(_request):
            catalog_times.append(now.now)
            return httpx.Response(429, headers={"Retry-After": "2"})

        monkeypatch.setattr(retry, "pause", advance)
        with MetadataClient(
            transport=httpx.MockTransport(respond), retry=retry
        ) as client, pytest.raises(httpx.HTTPStatusError):
            client.get(f"https://{host}/catalogue")
        assert catalog_times == [1.0, 3.0, 5.0, 7.0]
        retry.wait("other.example.org")
        assert now.now == 7.0
        retry.wait(host)
        assert now.now == 9.0
