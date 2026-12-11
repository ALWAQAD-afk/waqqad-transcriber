import os
import socket
import unittest
from pathlib import Path
from unittest import mock

import url_media
import warp_services


class WarpServicesTests(unittest.TestCase):
    def test_socks_section_added_once(self):
        profile = "[Interface]\nPrivateKey = x\n\n[Peer]\nEndpoint = a:1\n"
        once = warp_services.with_socks_section(profile)
        twice = warp_services.with_socks_section(once)
        self.assertEqual(once, twice)
        self.assertIn("[Socks5]\nBindAddress = 127.0.0.1:1080", once)
        self.assertEqual(once.count("[Socks5]"), 1)

    def test_port_open_detects_listener(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            self.assertTrue(warp_services.port_open("127.0.0.1", port))
        self.assertFalse(warp_services.port_open("127.0.0.1", port))

    def test_disabled_by_default(self):
        with mock.patch.dict(os.environ, {"WAQQAD_WARP": ""}):
            self.assertEqual(
                warp_services.ensure_services(),
                {"proxy": False, "pot": False},
            )


class WarpPlanTests(unittest.TestCase):
    def test_warp_plan_starts_without_cookies_and_skips_anon_cookies(self):
        cookies = Path("/tmp/c.txt")
        plan = url_media._youtube_attempt_plan(
            cookies, cookies_auth=False, pot_ready=True, warp=True
        )
        clients, use_cookies, use_pot, _ = plan[0]
        self.assertIsNone(use_cookies)
        self.assertTrue(use_pot)
        self.assertEqual(
            set(clients) - {"tv_downgraded", "web", "mweb"}, set()
        )
        # بلا LOGIN_INFO: لا محاولة بالكوكيز إطلاقًا.
        self.assertFalse(any(item[1] for item in plan))

    def test_warp_plan_uses_authenticated_cookies_as_fallback(self):
        cookies = Path("/tmp/c.txt")
        plan = url_media._youtube_attempt_plan(
            cookies, cookies_auth=True, pot_ready=True, warp=True
        )
        self.assertIsNone(plan[0][1])
        self.assertTrue(any(item[1] for item in plan))

    def test_options_use_socks_proxy_and_http_pot(self):
        options = url_media._youtube_options(
            Path("/tmp"), None, None, ("web",),
            pot=True, warp_proxy=True, warp_pot=True,
        )
        self.assertEqual(options["proxy"], "socks5://127.0.0.1:1080")
        self.assertEqual(
            options["extractor_args"]["youtubepot-bgutilhttp"]["base_url"],
            ["http://127.0.0.1:4416"],
        )
        self.assertNotIn("youtubepot-bgutilscript", options["extractor_args"])


class WarpFallbackTests(unittest.TestCase):
    def test_retries_without_proxy_after_warp_round_fails(self):
        import types
        calls = []

        class FakeYDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=True):
                calls.append(self.options)
                if self.options.get("proxy"):
                    raise RuntimeError("HTTP Error 403: Forbidden")
                home = Path(self.options["paths"]["home"])
                (home / "a.mp3").write_bytes(b"audio")
                return {"title": "t", "formats": [], "acodec": "opus"}

        fake = types.ModuleType("yt_dlp")
        fake.version = types.SimpleNamespace(__version__="x")
        fake.YoutubeDL = FakeYDL
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as temp:
            with mock.patch.dict("sys.modules", {"yt_dlp": fake}), \
                 mock.patch.object(
                     warp_services, "ensure_services",
                     return_value={"proxy": True, "pot": True},
                 ), \
                 mock.patch.object(
                     url_media, "_file_has_audio", return_value=True
                 ):
                url_media._download_youtube(
                    "https://www.youtube.com/watch?v=abc", Path(temp), None
                )
        self.assertEqual(
            calls[0]["proxy"], "socks5://127.0.0.1:1080"
        )
        self.assertIsNone(calls[-1].get("proxy"))
        self.assertIsNone(calls[0].get("cookiefile"))


if __name__ == "__main__":
    unittest.main()
