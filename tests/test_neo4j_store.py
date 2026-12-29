"""The Neo4j client, against a stub that speaks the transactional HTTP protocol."""

import base64
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from orchestra.neo4j_store import Neo4jClient, Neo4jConfig, Neo4jError, client_from_env


class _Stub(BaseHTTPRequestHandler):
    """Answers one canned JSON body, and records what it was asked."""

    answer: dict = {}
    status: int = 200
    seen: dict = {}

    def do_POST(self) -> None:  # noqa: N802 - the name http.server wants
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        type(self).seen = {
            "path": self.path,
            "authorization": self.headers.get("Authorization", ""),
            "payload": json.loads(body or "{}"),
        }
        raw = json.dumps(self.answer).encode("utf-8")
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:
        return


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), _Stub)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        _Stub.answer = {"results": [], "errors": []}
        _Stub.status = 200
        _Stub.seen = {}

    def _client(self) -> Neo4jClient:
        return Neo4jClient(Neo4jConfig(url=self.url, user="neo4j", password="stub-pass", database="neo4j"))  # noqa: S106

    def test_rows_come_back_keyed_by_column(self):
        _Stub.answer = {
            "results": [
                {"columns": ["id", "text"], "data": [{"row": ["mem-1", "the first"]}, {"row": ["mem-2", "the second"]}]}
            ],
            "errors": [],
        }
        rows = self._client().run("MATCH (m:Memory) RETURN m.id AS id, m.text AS text")
        self.assertEqual(rows, [{"id": "mem-1", "text": "the first"}, {"id": "mem-2", "text": "the second"}])

    def test_the_statement_and_its_parameters_are_what_is_sent(self):
        self._client().run("RETURN $x AS x", {"x": 1})
        seen = _Stub.seen
        self.assertEqual(seen["path"], "/db/neo4j/tx/commit")
        self.assertEqual(seen["payload"]["statements"][0]["statement"], "RETURN $x AS x")
        self.assertEqual(seen["payload"]["statements"][0]["parameters"], {"x": 1})
        expected = "Basic " + base64.b64encode(b"neo4j:stub-pass").decode("ascii")
        self.assertEqual(seen["authorization"], expected)

    def test_an_error_in_the_answer_is_raised_with_its_message(self):
        _Stub.answer = {
            "results": [],
            "errors": [{"code": "Neo.ClientError.Statement.SyntaxError", "message": "bad cypher"}],
        }
        with self.assertRaises(Neo4jError) as caught:
            self._client().run("NOT CYPHER")
        self.assertIn("bad cypher", str(caught.exception))

    def test_a_refused_connection_is_an_error_not_a_traceback(self):
        _Stub.status = 401
        _Stub.answer = {"errors": [{"message": "The client is unauthorized due to authentication failure."}]}
        with self.assertRaises(Neo4jError) as caught:
            self._client().run("RETURN 1")
        self.assertIn("401", str(caught.exception))
        self.assertIn("unauthorized", str(caught.exception))

    def test_an_unreachable_database_is_an_error(self):
        client = Neo4jClient(Neo4jConfig(url="http://127.0.0.1:1", password="stub-pass", timeout=1))  # noqa: S106
        with self.assertRaises(Neo4jError):
            client.run("RETURN 1")

    def test_verify_asks_the_database_for_one_row(self):
        _Stub.answer = {"results": [{"columns": ["ok"], "data": [{"row": [1]}]}], "errors": []}
        self.assertTrue(self._client().verify())

    def test_no_database_configured_means_no_client(self):
        self.assertIsNone(client_from_env({}))
        self.assertIsNone(client_from_env({"ORCH_NEO4J_URL": "http://neo4j:7474"}))
        self.assertIsNone(client_from_env({"ORCH_NEO4J_PASSWORD": "stub-pass"}))

    def test_a_configured_environment_builds_a_client(self):
        client = client_from_env(
            {"ORCH_NEO4J_URL": "http://neo4j:7474", "ORCH_NEO4J_PASSWORD": "stub-pass", "ORCH_NEO4J_DATABASE": "memory"}
        )
        self.assertIsNotNone(client)
        assert client is not None
        self.assertEqual(client.config.database, "memory")
        self.assertEqual(client.config.user, "neo4j")


if __name__ == "__main__":
    unittest.main()
