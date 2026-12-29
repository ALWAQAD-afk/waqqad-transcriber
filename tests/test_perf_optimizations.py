import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.update({
    "TELEGRAM_BOT_TOKEN": "123:TEST",
    "WARRAQ_BOT_TOKEN": "456:TEST",
    "WARRAQ_STORAGE_CHAT_ID": "-1001",
    "WARRAQ_DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db?connect_timeout=1",
    "DATABASE_URL": "postgresql://u:p@127.0.0.1:1/db?connect_timeout=1",
    "TELEGRAM_WEBHOOK_SECRET": "secret",
    "WARRAQ_WEBHOOK_SECRET": "secret",
})

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import exporters  # noqa: E402
import http_pool  # noqa: E402
import refine  # noqa: E402
import url_media  # noqa: E402


class PerfOptimizationTests(unittest.TestCase):
    def test_http_pool_reuses_session_and_respects_mocks(self):
        s1 = http_pool.get_session()
        s2 = http_pool.get_session()
        self.assertIs(s1, s2)

        fake_resp = mock.Mock(status_code=200)
        with mock.patch.object(refine.requests, "post", return_value=fake_resp) as m:
            resp = http_pool.post("https://example.com", requests_mod=refine.requests)
        self.assertIs(resp, fake_resp)
        m.assert_called_once()

    def test_refine_is_valid_fast_on_8k_arabic_chunk(self):
        lines = [
            f"الفصل رقم {i}: يتناول هذا المبحث قواعد أصول الفقه والاجتهاد والاستنباط الشرعي مع أمثلة عملية من التراث العربي."
            for i in range(1, 90)
        ]
        src = " ".join(lines)[:8000]
        good = src.replace("أصول", "اصول").replace("أمثلة", "امثلة")
        bad = "نص مختلف تماماً لا علاقة له بالموضوع الأصلي إطلاقاً." * 140

        t0 = time.perf_counter()
        self.assertTrue(refine._is_valid(src, good, "conservative"))
        self.assertFalse(refine._is_valid(src, bad, "conservative"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Baseline was ~8,860 ms per chunk; O(N) trigram Dice runs in ~2 ms.
        self.assertLess(elapsed_ms, 100.0)

    def test_exporters_build_docx_fast_on_large_arabic_text(self):
        text = ("هذا نص عربي طويل لاختبار سرعة توليد ملفات وورد.\n\n") * 2000
        t0 = time.perf_counter()
        payload = exporters.build_docx(text, title="اختبار الأداء")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertGreater(len(payload), 1000)
        self.assertLess(elapsed_ms, 500.0)

    def test_url_media_uses_multithreaded_mono_speech_mp3(self):
        opts = url_media._youtube_options(Path("/tmp"), max_bytes=None, extract_audio=True)
        pp = opts["postprocessors"][0]
        self.assertEqual(pp["preferredquality"], "32")
        args = opts["postprocessor_args"]
        self.assertIn("-threads", args)
        self.assertIn("0", args)
        self.assertIn("-ac", args)
        self.assertIn("1", args)
        self.assertIn("-ar", args)
        self.assertIn("16000", args)


if __name__ == "__main__":
    unittest.main()
