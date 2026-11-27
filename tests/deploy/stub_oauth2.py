"""Test stand-in for oauth2-proxy's /oauth2/auth (tests/deploy/run_deploy_test.sh only).

A request carrying the cookie ``stub_email=<email>`` is "signed in" as that email: 202 with
X-Auth-Request-Email, as oauth2-proxy answers with --set-xauthrequest. Anything else is
401. It lets the test drive nginx's auth_request path with chosen identities, which a real
Google session cannot do offline. Never part of a deployment.
"""

import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EMAIL = re.compile(r"(?:^|;\s*)stub_email=([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+)")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not self.path.startswith("/oauth2/auth"):
            self.send_response(404)
            self.end_headers()
            return
        match = EMAIL.search(self.headers.get("Cookie", ""))
        if match is None:
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(202)
        self.send_header("X-Auth-Request-Email", match.group(1))
        self.send_header("X-Auth-Request-User", match.group(1).split("@")[0])
        self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("stub oauth2-proxy on :4180 (test only)", file=sys.stderr, flush=True)
    ThreadingHTTPServer(("0.0.0.0", 4180), Handler).serve_forever()
