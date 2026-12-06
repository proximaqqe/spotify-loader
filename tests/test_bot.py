import unittest
from unittest.mock import patch
from types import SimpleNamespace
import bot

class BotTests(unittest.TestCase):
    def test_video_links(self):
        for url in [
            "https://www.youtube.com/watch?v=abcdefghijk&list=PLabc",
            "https://youtu.be/abcdefghijk?si=test",
            "https://youtube.com/shorts/abcdefghijk",
            "https://music.youtube.com/watch?v=abcdefghijk",
        ]:
            self.assertEqual(bot.video_id(url), "abcdefghijk")
    def test_invalid_links(self):
        for url in [
            "https://youtube.com.evil.example/watch?v=abcdefghijk",
            "https://youtube.com@evil.example/watch?v=abcdefghijk",
            "https://youtube.com/playlist?list=PLabc",
            "https://open.spotify.com/track/0123456789ABCDEFGHIJKL",
            "https://youtu.be/short",
            "https://youtube.com/watch?v=abcdefghijk&v=12345678901",
            "http://youtu.be/abcdefghijk",
        ]:
            self.assertIsNone(bot.video_id(url))
    def test_owner(self):
        update = SimpleNamespace(effective_user=SimpleNamespace(id=123),
                                 effective_chat=SimpleNamespace(type="private"))
        with patch.object(bot, "OWNER_ID", 123):
            self.assertTrue(bot.is_owner(update))
        with patch.object(bot, "OWNER_ID", 0):
            self.assertFalse(bot.is_owner(update))
    def test_error_codes(self):
        self.assertEqual(bot.classify("HTTP Error 403"), "ACCESS_DENIED")
        self.assertEqual(bot.classify("HTTP Error 429"), "RATE_LIMIT")
        self.assertEqual(bot.classify("ffmpeg not found"), "CONVERSION_FAILED")

if __name__ == "__main__":
    unittest.main()
