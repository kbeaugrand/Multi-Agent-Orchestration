"""A credential is asked for, waited for, and answered once (#229).

The property that matters: the run holds an id and a link, the person holds the value, and the
only thing that ever carries the value is the vault. These tests cover the ask and the answer,
not the page - `test_vault_request.py` covers the page.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orchestra.credential_request import (
    AlreadyFulfilled,
    ExpiredRequest,
    RequestError,
    RequestStore,
    UnknownRequest,
)


class CreateAndReadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = RequestStore(Path(self._tmp.name) / "vault-requests")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create(self, **overrides: object):
        fields = {
            "site": "example.com",
            "fields": ("username", "password"),
            "run_id": "run-1",
            "unit": "synthese-fr",
            "reason": "this site needs your password",
        }
        fields.update(overrides)
        return self.store.create(**fields)  # type: ignore[arg-type]

    def test_a_request_round_trips_and_names_itself_in_the_link(self) -> None:
        request = self._create()
        read = self.store.read(request.id)
        self.assertEqual(read.site, "example.com")
        self.assertEqual(read.fields, ("username", "password"))
        self.assertEqual(read.link("http://127.0.0.1:8099/"), f"http://127.0.0.1:8099/r/{request.id}")
        self.assertFalse(read.expired())

    def test_the_id_is_long_and_unguessable(self) -> None:
        request = self._create()
        self.assertGreaterEqual(len(request.id), 32)
        self.assertTrue(request.id.isalnum())

    def test_an_unknown_id_says_nothing_about_whether_it_existed(self) -> None:
        for candidate in ("nope", "..", "a/b", ""):
            with self.subTest(candidate=candidate), self.assertRaises(UnknownRequest):
                self.store.read(candidate)

    def test_a_request_with_no_field_is_refused(self) -> None:
        with self.assertRaises(RequestError):
            self._create(fields=())

    def test_a_request_expires_and_a_late_answer_is_refused(self) -> None:
        request = self._create(ttl_s=-1)
        self.assertTrue(request.expired())
        with self.assertRaises(ExpiredRequest):
            self.store.fulfil(request.id)

    def test_an_answer_is_recorded_once_and_only_once(self) -> None:
        request = self._create()
        self.assertFalse(self.store.fulfilled(request.id))
        self.store.fulfil(request.id)
        self.assertTrue(self.store.fulfilled(request.id))
        with self.assertRaises(AlreadyFulfilled):
            self.store.fulfil(request.id)

    def test_waiting_returns_when_the_person_answers(self) -> None:
        request = self._create()
        threading.Timer(0.05, lambda: self.store.fulfil(request.id)).start()
        self.assertTrue(self.store.wait(request.id, timeout_s=2.0, poll_s=0.01))

    def test_waiting_gives_up_when_nobody_answers(self) -> None:
        request = self._create()
        started = time.monotonic()
        self.assertFalse(self.store.wait(request.id, timeout_s=0.1, poll_s=0.01))
        self.assertLess(time.monotonic() - started, 1.0)

    def test_pending_lists_the_asks_still_waiting(self) -> None:
        waiting = self._create()
        answered = self._create()
        self.store.fulfil(answered.id)
        expired = self._create(ttl_s=-1)
        pending = {request.id for request in self.store.pending()}
        self.assertIn(waiting.id, pending)
        self.assertNotIn(answered.id, pending)
        self.assertNotIn(expired.id, pending)

    def test_a_cancelled_request_is_no_longer_known(self) -> None:
        request = self._create()
        self.store.cancel(request.id)
        with self.assertRaises(UnknownRequest):
            self.store.read(request.id)

    def test_the_request_file_holds_no_secret_only_the_ask(self) -> None:
        request = self._create()
        text = (Path(self._tmp.name) / "vault-requests" / f"{request.id}.json").read_text()
        self.assertIn("example.com", text)
        self.assertIn("password", text)  # the field name, which is not a secret
        self.assertNotIn("hunter2", text)

    def test_an_answered_request_reports_itself_to_the_run(self) -> None:
        request = self._create()
        with self.assertRaises(RequestError):
            self.store.answered(request.id)
        self.store.fulfil(request.id)
        self.assertEqual(self.store.answered(request.id).id, request.id)

    def test_expiry_is_read_from_the_file_not_from_the_clock_it_was_written_with(self) -> None:
        moment = datetime.now(timezone.utc) - timedelta(seconds=5)
        request = self.store.create(
            site="example.com", fields=("password",), run_id="run-1", unit="unit-1",
            reason="why", ttl_s=1, now=moment,
        )
        self.assertTrue(request.expired())
