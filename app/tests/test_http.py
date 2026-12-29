"""Run with:  python -m unittest discover -s tests   (from the app folder)

Verifies the retry behavior directly against a real (if deliberately flaky)
local TCP server, rather than mocking requests/urllib3 internals -- the
thing worth proving is that a dropped-connection-before-any-response (the
`RemoteDisconnected` failure seen in practice) actually gets retried and
recovers, and that a real HTTP error response does not get silently retried
away.
"""

import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from frog_voice.http import new_session  # noqa: E402


class FlakyServer:
    """Accepts connections one at a time and responds however `script` says:
    None means "accept then close with no response" (RemoteDisconnected);
    an int status code means "respond with that status and a short body"."""

    def __init__(self, script):
        self.script = list(script)
        self.seen = 0
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.server.listen(5)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        for step in self.script:
            conn, _ = self.server.accept()
            self.seen += 1
            if step is None:
                conn.close()
            else:
                body = b"ok" if step == 200 else b"nope"
                conn.sendall(
                    (f"HTTP/1.1 {step} X\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode()
                    + body
                )
                conn.close()

    def url(self):
        return f"http://127.0.0.1:{self.port}/"

    def close(self):
        self.server.close()


class Retrying(unittest.TestCase):
    def test_recovers_from_a_connection_dropped_before_any_response(self):
        server = FlakyServer([None, 200])
        self.addCleanup(server.close)
        resp = new_session().post(server.url(), json={"hi": "there"}, timeout=5)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(server.seen, 2)

    def test_gives_up_after_the_configured_number_of_drops(self):
        server = FlakyServer([None, None, None, None])
        self.addCleanup(server.close)
        with self.assertRaises(Exception):
            new_session().post(server.url(), json={}, timeout=5)

    def test_a_real_error_response_is_not_silently_retried(self):
        server = FlakyServer([500])
        self.addCleanup(server.close)
        resp = new_session().post(server.url(), json={}, timeout=5)
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(server.seen, 1, "an actual HTTP response must be returned as-is, not retried")


if __name__ == "__main__":
    unittest.main()
