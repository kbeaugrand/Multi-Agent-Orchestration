"""A file shared in a chat: what the console takes, and where it puts it (#372)."""

import unittest

from orchestra.attachments import (
    ACCEPTED,
    MAX_BYTES,
    AttachmentRefused,
    AttachmentStore,
    check,
    human_size,
    key_for,
    safe_name,
)
from orchestra.publish import PublishError


class FakeClient:
    """A store that keeps what it was given, and records every put."""

    def __init__(self) -> None:
        self.puts: list[tuple[str, bytes, str]] = []

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        self.puts.append((key, data, content_type))
        return key


def store() -> tuple[AttachmentStore, FakeClient]:
    client = FakeClient()
    return AttachmentStore(client), client  # type: ignore[arg-type]


class RefusalTests(unittest.TestCase):
    """Every refusal says which limit it hit, and what the limit is."""

    def test_a_file_over_the_limit_names_both_sizes(self):
        with self.assertRaises(AttachmentRefused) as caught:
            check("dump.bin", "image/png", MAX_BYTES + 1)
        message = str(caught.exception)
        self.assertIn(human_size(MAX_BYTES + 1), message)
        self.assertIn(human_size(MAX_BYTES), message)

    def test_a_type_the_console_does_not_take_names_what_it_does(self):
        with self.assertRaises(AttachmentRefused) as caught:
            check("archive.zip", "application/zip", 1024)
        message = str(caught.exception)
        self.assertIn("application/zip", message)
        self.assertIn("PDF", message)

    def test_an_empty_file_is_refused_rather_than_stored(self):
        with self.assertRaises(AttachmentRefused) as caught:
            check("empty.txt", "text/plain", 0)
        self.assertIn("empty", str(caught.exception))

    def test_the_limit_is_the_size_of_the_file_that_arrived(self):
        # The check takes the size it was given, not the one a browser claimed.
        check("ok.png", "image/png", MAX_BYTES)
        self.assertEqual(MAX_BYTES, 10 * 1024 * 1024)


class NameTests(unittest.TestCase):
    """A name is what a person recognises, and never a path."""

    def test_a_path_from_another_platform_keeps_only_its_last_segment(self):
        self.assertEqual(safe_name(r"C:\Users\me\shot.png"), "shot.png")
        self.assertEqual(safe_name("../../etc/passwd"), "passwd")
        self.assertEqual(safe_name("/srv/x/report final.pdf"), "report-final.pdf")

    def test_a_name_that_is_only_separators_becomes_file(self):
        self.assertEqual(safe_name(".."), "file")
        self.assertEqual(safe_name(""), "file")

    def test_a_long_name_keeps_its_extension(self):
        name = safe_name("a" * 200 + ".png")
        self.assertLessEqual(len(name), 80)
        self.assertTrue(name.endswith(".png"))

    def test_the_key_carries_the_run_and_an_id_and_no_traversal(self):
        key = key_for("run-1", "abc123", "../../etc/passwd")
        self.assertEqual(key, "run-1/abc123-passwd")
        self.assertNotIn("..", key)


class StoreTests(unittest.TestCase):
    def test_an_accepted_file_lands_under_the_run_with_its_type(self):
        store_, client = store()
        attachment = store_.store("run-1", "cat.png", "image/png", b"\x89PNG\r\n")
        self.assertEqual(len(client.puts), 1)
        key, data, content_type = client.puts[0]
        self.assertEqual(key, attachment.key)
        self.assertTrue(key.startswith("run-1/"))
        self.assertTrue(key.endswith("-cat.png"))
        self.assertEqual(data, b"\x89PNG\r\n")
        self.assertEqual(content_type, "image/png")
        self.assertTrue(attachment.is_image)
        self.assertEqual(attachment.size, len(data))
        self.assertEqual(attachment.name, "cat.png")

    def test_a_refused_file_writes_nothing(self):
        store_, client = store()
        with self.assertRaises(AttachmentRefused):
            store_.store("run-1", "archive.zip", "application/zip", b"PK\x03\x04")
        self.assertEqual(client.puts, [], "a refused file was stored anyway")

    def test_two_files_with_one_name_do_not_overwrite_each_other(self):
        store_, client = store()
        first = store_.store("run-1", "shot.png", "image/png", b"one")
        second = store_.store("run-1", "shot.png", "image/png", b"two")
        self.assertNotEqual(first.key, second.key)
        self.assertEqual(len(client.puts), 2)

    def test_the_environment_pair_is_the_console_s_one(self):
        env = {
            "ORCH_S3_URL": "http://seaweedfs:8333",
            "ORCH_S3_ACCESS_KEY": "page-key",
            "ORCH_S3_SECRET_KEY": "page-secret",
            "ORCH_S3_ATTACHMENTS_ACCESS_KEY": "attachments-key",
            "ORCH_S3_ATTACHMENTS_SECRET_KEY": "attachments-secret",
            "ORCH_S3_ATTACHMENTS_BUCKET": "attachments",
        }
        store_ = AttachmentStore.from_env(env)
        self.assertIsNotNone(store_)
        config = store_.client.config  # type: ignore[union-attr]
        self.assertEqual(config.access_key, "attachments-key")
        self.assertEqual(config.bucket, "attachments")
        self.assertNotEqual(config.access_key, env["ORCH_S3_ACCESS_KEY"])

    def test_half_a_pair_is_named_and_no_pair_is_off(self):
        self.assertIsNone(AttachmentStore.from_env({"ORCH_S3_URL": "http://seaweedfs:8333"}))
        with self.assertRaises(PublishError) as caught:
            AttachmentStore.from_env(
                {"ORCH_S3_URL": "http://seaweedfs:8333", "ORCH_S3_ATTACHMENTS_ACCESS_KEY": "k"}
            )
        self.assertIn("ORCH_S3_ATTACHMENTS_SECRET_KEY", str(caught.exception))

    def test_every_accepted_type_has_a_short_list_a_person_can_read(self):
        self.assertIn("image/png", ACCEPTED)
        self.assertIn("application/pdf", ACCEPTED)
        self.assertNotIn("application/zip", ACCEPTED)
