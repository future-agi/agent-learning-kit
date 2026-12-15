"""Loopback-only fake Future AGI; retain no bodies or header values."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread


class Sink:
    def __init__(self):
        self._requests = []
        self._lock = Lock()

    def __enter__(self):
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def record(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                with sink._lock:
                    sink._requests.append({'method': self.command, 'path': self.path,
                                           'headers': sorted(self.headers.keys())})
                body = json.dumps({'result': {
                    'run_test_id': 'run-test', 'scenario_ids': ['scenario'],
                    'test_execution_id': 'execution', 'call_execution_ids': ['call'],
                }}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_POST = record
            do_PATCH = record
            do_GET = record

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def url(self):
        return f'http://127.0.0.1:{self._server.server_port}'

    def requests(self):
        with self._lock:
            return list(self._requests)

    def __exit__(self, *args):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
