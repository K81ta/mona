"""Local HTTP origin that counts metadata requests, body requests and body bytes."""

from collections import Counter
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread
from urllib.parse import urlsplit

HOST = "mona-benchmark.invalid"


@contextmanager
def serve(directory):
    counters = Counter()
    lock = Lock()

    def count(**values):
        with lock:
            counters.update(values)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_HEAD(self):
            self.respond(body=False)

        def do_GET(self):
            self.respond(body=True)

        def respond(self, *, body):
            count(**{"body_requests" if body else "metadata_requests": 1})
            target = directory / urlsplit(self.path).path.rsplit("/", 1)[-1]
            if not target.is_file():
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(target.stat().st_size))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            if body:
                with target.open("rb") as stream, suppress(BrokenPipeError, ConnectionResetError):
                    while block := stream.read(256 * 1024):
                        self.wfile.write(block)
                        count(network_payload_bytes=len(block))

        def log_message(self, *_args):
            pass

    class Origin:
        def __init__(self, port):
            self.port = port
            self.url = f"http://{HOST}:{port}"

        def counters(self):
            with lock:
                return counters.copy()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield Origin(server.server_port)
        finally:
            server.shutdown()
            thread.join()
