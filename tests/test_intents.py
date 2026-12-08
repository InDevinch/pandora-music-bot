import unittest
from pandora.intents import parse_intent


class IntentTests(unittest.TestCase):
    def test_similarity_phrases_and_named_seed(self):
        for text in ['Знайди схожі на цю','шось схоже','аналоги','ще 5','Ще п’ять нових пісень!','підбери подібні треки','скинь ще такого','похожие песни']:
            with self.subTest(text=text):
                self.assertIn(parse_intent(text).action,{'discover','more'})
        self.assertEqual(parse_intent('щось схоже на No Doubt — Don’t Speak').query,'no doubt — don\'t speak')

    def test_titles_and_publication_requests_are_not_executable_commands(self):
        for text in ["No Doubt — Don't Speak",'Similar','не шукай схожі','опублікуй всі','викинь усі пісні','/discover']:
            self.assertIsNone(parse_intent(text))

    def test_more_phrases_and_trailing_punctuation_do_not_become_song_titles(self):
        for text in ['ще 5 таких','покажи ще п’ять таких','знайди ще 5 схожих','ще 5 таких як ці']:
            with self.subTest(text=text):
                self.assertEqual(parse_intent(text).action,'more')
        self.assertEqual(parse_intent('щось схоже на цю,').query,'')
