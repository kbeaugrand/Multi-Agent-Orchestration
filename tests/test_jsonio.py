import unittest

from orchestra.jsonio import JSONExtractionError, extract_json


class ExtractJsonTests(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(extract_json('{"a": 1}'), {"a": 1})

    def test_fenced_json(self):
        text = 'Here is the plan:\n```json\n{"units": []}\n```\nDone.'
        self.assertEqual(extract_json(text), {"units": []})

    def test_prose_before_and_after(self):
        text = 'Sure! {"verdict": "ACCEPT", "defects": []} Let me know.'
        self.assertEqual(extract_json(text), {"verdict": "ACCEPT", "defects": []})

    def test_array(self):
        self.assertEqual(extract_json('[{"rule": "R001"}]'), [{"rule": "R001"}])

    def test_braces_inside_strings_do_not_confuse_it(self):
        text = 'text {"detail": "a } inside a string", "n": 1} trailing'
        self.assertEqual(extract_json(text), {"detail": "a } inside a string", "n": 1})

    def test_missing_json_raises(self):
        with self.assertRaises(JSONExtractionError):
            extract_json("I could not do it.")

    def test_empty_raises(self):
        with self.assertRaises(JSONExtractionError):
            extract_json("")

    def test_truncated_json_raises(self):
        with self.assertRaises(JSONExtractionError):
            extract_json('{"units": [{"id": "a"')


if __name__ == "__main__":
    unittest.main()
