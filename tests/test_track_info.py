import unittest
from pandora.track_info import version_labels,similar_in_library


class TrackInfoTests(unittest.TestCase):
    def test_labels_are_conservative_and_duplicate_warning_preserves_different_versions(self):
        self.assertEqual(version_labels('Live Forever'),[])
        self.assertIn('live',version_labels('Song (Live at Wembley)'))
        self.assertIn('ремікс',version_labels('Song (Artist Remix)'))
        rows=[{'artist':'Artist','title':'Song (Official Audio)'}]
        self.assertEqual(similar_in_library('Artist','Song (Slowed + Reverb)',rows),rows)
        self.assertEqual(similar_in_library('Unrelated','Song',rows),[])
        self.assertEqual(similar_in_library('Artist','Completely Different Song',rows),[])
