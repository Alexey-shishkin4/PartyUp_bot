import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic

START = monotonic()


class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health/ready":
            self.reply(b'{"status":"ready"}', "application/json")
        elif self.path == "/metrics":
            requests = 10 + int((monotonic() - START) * 2)
            metrics = (
                '# TYPE alttab_http_requests_total counter\n'
                f'alttab_http_requests_total{{method="GET",route="/miniapp/demo",status="200"}} {requests}\n'
                'alttab_ready 1\n'
                'alttab_db_pool_capacity 15\n'
                'alttab_db_pool_checked_out 3\n'
            )
            self.reply(metrics.encode(), "text/plain; version=0.0.4")
        else:
            self.send_error(404)

    def reply(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class MiniAppHandler(MetricsHandler):
    def do_GET(self):
        if self.path == "/miniapp/demo":
            self.reply(b"Monitoring smoke fixture", "text/plain")
        else:
            self.send_error(404)


if __name__ == "__main__":
    with ThreadingHTTPServer((os.environ["METRICS_HOST"], int(os.environ["METRICS_PORT"])), MetricsHandler) as metrics:
        Thread(target=metrics.serve_forever, daemon=True).start()
        with ThreadingHTTPServer(("0.0.0.0", int(os.environ["MINIAPP_PORT"])), MiniAppHandler) as miniapp:
            miniapp.serve_forever()
