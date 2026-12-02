import unittest

from app.agent_helpers import _extract_json_block


class ExtractJsonBlockTests(unittest.TestCase):
    def test_list_wrapped_in_prose_is_returned_whole(self):
        # feature_agent accepts a bare list of suggestions; it must not be cut down to its first item
        text = 'Here you go: [{"title": "a"}, {"title": "b"}] hope that helps'
        self.assertEqual(_extract_json_block(text), [{"title": "a"}, {"title": "b"}])

    def test_object_first_still_returns_object(self):
        self.assertEqual(_extract_json_block('ok {"k": [1, 2]} done'), {"k": [1, 2]})

    def test_stray_bracket_in_preamble_does_not_beat_the_object(self):
        self.assertEqual(_extract_json_block('See [1] then {"files": ["x"]}'), {"files": ["x"]})
        self.assertEqual(_extract_json_block('Sure [] {"a": 1}'), {"a": 1})
        self.assertEqual(_extract_json_block('Only [1, 2]'), [1, 2])


if __name__ == "__main__":
    unittest.main()
