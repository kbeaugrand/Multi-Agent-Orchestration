"""The console shows the link a person needs, and never the secret (#229).

The page is read-only on purpose: the request directory has two writers already, the run that
asks and the page service that answers. What the console adds is the link where the person
already is.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.credential_request import RequestStore
from orchestra.web import Console


class CredentialsPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs").mkdir(parents=True)
        self.queue = root / "queue"
        self.store = RequestStore(self.queue / "vault-requests")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _console(self, with_queue: bool = True) -> Console:
        return Console(self.workspace, queue_dir=self.queue if with_queue else None)

    def test_a_waiting_request_is_listed_with_its_link(self) -> None:
        request = self.store.create(
            site="shop.example.com", fields=("username", "password"), run_id="run-7",
            unit="synthese-fr", reason="this site needs your password",
        )
        page = self._console().page_credentials()
        self.assertIn("shop.example.com", page.body)
        self.assertIn(f"/r/{request.id}", page.body)
        self.assertIn("synthese-fr", page.body)
        self.assertIn("1 request(s) waiting", page.body)

    def test_an_answered_request_disappears_from_the_page(self) -> None:
        request = self.store.create(
            site="shop.example.com", fields=("password",), run_id="run-7", unit="u", reason="why",
        )
        self.store.fulfil(request.id)
        page = self._console().page_credentials()
        self.assertNotIn(request.id, page.body)
        self.assertIn("nothing is waiting", page.body)

    def test_a_console_without_a_queue_says_so_instead_of_claiming_nothing_is_waiting(self) -> None:
        # #336: a console with no queue directory cannot know whether something is waiting, so
        # it must not say nothing is. It names the variable instead.
        page = self._console(with_queue=False).page_credentials()
        self.assertIn("ORCH_QUEUE_DIR", page.body)
        self.assertNotIn("nothing is waiting", page.body)
        self.assertNotIn("request(s) waiting", page.body)

    def test_a_queue_that_cannot_be_read_is_not_an_empty_list(self) -> None:
        from unittest import mock

        from orchestra.credential_request import RequestError

        boom = RequestError("the request directory belongs to another user")
        with mock.patch.object(RequestStore, "pending", side_effect=boom):
            page = self._console().page_credentials()
        self.assertIn("could not be read", page.body)
        self.assertIn("belongs to another user", page.body)
        self.assertNotIn("nothing is waiting", page.body)

    def test_the_page_carries_no_secret(self) -> None:
        self.store.create(
            site="shop.example.com", fields=("password",), run_id="run-7", unit="u",
            reason="needs your password",
        )
        page = self._console().page_credentials()
        self.assertNotIn("hunter2", page.body)
        self.assertNotIn("password=", page.body)

    def test_the_route_is_wired(self) -> None:
        status, html = self._console().render("/credentials")
        self.assertEqual(status, 200)
        self.assertIn("Credentials", html)


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
