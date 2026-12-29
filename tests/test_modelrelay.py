"""The model relay: one fixed destination, and slow answers survive it."""

from __future__ import annotations

import socket
import threading
import time
import unittest

from orchestra.modelrelay import Relay, target_from_base_url


class TargetTest(unittest.TestCase):
    def test_the_target_is_the_base_url_host_and_port(self) -> None:
        self.assertEqual(
            target_from_base_url("http://host.docker.internal:1234/v1"), ("host.docker.internal", 1234)
        )

    def test_the_scheme_supplies_a_missing_port(self) -> None:
        self.assertEqual(target_from_base_url("https://api.example.com/v1"), ("api.example.com", 443))

    def test_a_url_without_a_host_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            target_from_base_url("not a url")


class RelayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.upstream = socket.create_server(("127.0.0.1", 0))
        self.received = b""
        self.thread = threading.Thread(target=self._serve_once, daemon=True)
        self.thread.start()
        self.steps: list[dict] = []
        self.relay = Relay(self.upstream.getsockname()[:2], self.steps.append).start()

    def tearDown(self) -> None:
        self.relay.stop()
        self.upstream.close()

    def _serve_once(self) -> None:
        conn, _ = self.upstream.accept()
        with conn:
            while not self.received.endswith(b"BODY"):
                chunk = conn.recv(1024)
                if not chunk:
                    return
                self.received += chunk
            time.sleep(0.5)  # a model thinking
            conn.sendall(b"ANSWER")

    def test_a_body_sent_after_the_headers_and_a_slow_answer_both_get_through(self) -> None:
        with socket.create_connection(self.relay.address, timeout=5) as client:
            client.sendall(b"POST /v1/chat/completions HTTP/1.1\r\n\r\n")
            time.sleep(0.1)
            client.sendall(b"BODY")
            answer = b""
            while chunk := client.recv(1024):
                answer += chunk
        self.assertEqual(answer, b"ANSWER")
        self.assertTrue(self.received.endswith(b"BODY"))
        self.assertTrue(self.steps and self.steps[0]["ok"])


if __name__ == "__main__":
    unittest.main()
