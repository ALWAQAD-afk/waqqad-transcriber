import os
import socket
import unittest
from pathlib import Path
from unittest import mock

import url_media
import warp_services


class WarpServicesTests(unittest.TestCase):
    def test_socks_section_added_once_and_strips_ipv6(self):
        profile = (
            "[Interface]\n"
            "PrivateKey = x\n"
            "Address = 172.16.0.2/32\n"
            "Address = 2606:4700:110:8a36::1/128\n"
            "DNS = 1.1.1.1, 2606:4700:4700::1111\n\n"
            "[Peer]\n"
            "AllowedIPs = 0.0.0.0/0, ::/0\n"
            "AllowedIPs = ::/0\n"
            "Endpoint = engage.cloudflareclient.com:2408\n"
        )
        once = warp_services.with_socks_section(profile)
        twice = warp_services.with_socks_section(once)
        self.assertEqual(once, twice)
        self.assertIn("[Socks5]\nBindAddress = 127.0.0.1:1080", once)
        self.assertEqual(once.count("[Socks5]"), 1)
        self.assertIn("Address = 172.16.0.2/32", once)
        self.assertIn("AllowedIPs = 0.0.0.0/0", once)
        self.assertIn("DNS = 1.1.1.1", once)
        self.assertNotIn("2606:4700", once)
        self.assertNotIn("::/0", once)

    def test_check_exit_ip_uses_socks5h(self):
        fake_resp = mock.MagicMock()
        fake_resp.text = "104.28.1.2\n"
        with mock.patch("requests.get", return_value=fake_resp) as mocked:
            ip = warp_services.check_exit_ip(timeout=3)
        self.assertEqual(ip, "104.28.1.2")
        self.assertEqual(
            mocked.call_args.kwargs["proxies"],
            {
                "http": "socks5h://127.0.0.1:1080",
                "https": "socks5h://127.0.0.1:1080",
            },
        )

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

    def test_ensure_services_disables_proxy_when_exit_ip_fails(self):
        with mock.patch.dict(os.environ, {"WAQQAD_WARP": "1"}), \
             mock.patch.object(warp_services, "start_warp_proxy", return_value=True), \
             mock.patch.object(warp_services, "start_pot_server", return_value=True), \
             mock.patch.object(warp_services, "check_exit_ip", return_value=None):
            state = warp_services.ensure_services()
        self.assertEqual(state, {"proxy": False, "pot": True})

    def test_with_socks_section_pins_endpoint_to_ipv4(self):
        profile = (
            "[Interface]\nPrivateKey = x\nAddress = 172.16.0.2/32\n\n"
            "[Peer]\nAllowedIPs = 0.0.0.0/0\n"
            "Endpoint = engage.cloudflareclient.com:2408\n"
        )
        fake_addr = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("162.159.192.1", 2408))]
        with mock.patch("socket.getaddrinfo", return_value=fake_addr):
            out = warp_services.with_socks_section(profile)
        self.assertIn("Endpoint = 162.159.192.1:2408", out)
        overridden = warp_services.with_socks_section(
            profile, endpoint_override="162.159.193.1:4500"
        )
        self.assertIn("Endpoint = 162.159.193.1:4500", overridden)

    def test_ensure_services_retries_alternate_endpoint_on_exit_ip_timeout(self):
        with mock.patch.dict(os.environ, {"WAQQAD_WARP": "1"}), \
             mock.patch.object(
                 warp_services, "start_warp_proxy", return_value=True
             ) as start_proxy, \
             mock.patch.object(
                 warp_services, "start_pot_server", return_value=True
             ), \
             mock.patch.object(
                 warp_services, "check_exit_ip", side_effect=[None, "104.28.9.9"]
             ):
            state = warp_services.ensure_services()
        self.assertEqual(state, {"proxy": True, "pot": True})
        self.assertEqual(start_proxy.call_count, 2)
        self.assertEqual(
            start_proxy.call_args.kwargs,
            {"endpoint_override": "162.159.193.1:4500", "restart": True},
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

    def test_options_use_socks5h_ipv4_and_http_pot(self):
        options = url_media._youtube_options(
            Path("/tmp"), None, None, ("web",),
            pot=True, warp_proxy=True, warp_pot=True,
        )
        self.assertEqual(options["proxy"], "socks5h://127.0.0.1:1080")
        self.assertEqual(options["source_address"], "0.0.0.0")
        self.assertEqual(
            options["extractor_args"]["youtubepot-bgutilhttp"]["base_url"],
            ["http://127.0.0.1:4416"],
        )
        self.assertNotIn("youtubepot-bgutilscript", options["extractor_args"])


class WarpFallbackTests(unittest.TestCase):
    def test_retries_backup_proxy_and_logs_pot_providers_on_first_failure(self):
        import contextlib
        import io
        import types
        from tempfile import TemporaryDirectory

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
                logger = self.options.get("logger")
                if logger is not None:
                    logger.debug(
                        "[debug] [youtube] [pot] PO Token Providers: "
                        "bgutil:http-0.8.1 (external)"
                    )
                if self.options.get("proxy") == "http://backup.proxy:8080":
                    home = Path(self.options["paths"]["home"])
                    (home / "a.mp3").write_bytes(b"audio")
                    return {"title": "t", "formats": [], "acodec": "opus"}
                raise RuntimeError("HTTP Error 403: Forbidden")

        fake = types.ModuleType("yt_dlp")
        fake.version = types.SimpleNamespace(__version__="x")
        fake.YoutubeDL = FakeYDL
        out = io.StringIO()
        with TemporaryDirectory() as temp:
            with mock.patch.dict("sys.modules", {"yt_dlp": fake}), \
                 mock.patch.dict(
                     os.environ, {"YTDLP_PROXY": "http://backup.proxy:8080"}
                 ), \
                 mock.patch.object(
                     warp_services, "ensure_services",
                     return_value={"proxy": True, "pot": True},
                 ), \
                 mock.patch.object(
                     url_media, "_file_has_audio", return_value=True
                 ), \
                 contextlib.redirect_stdout(out):
                url_media._download_youtube(
                    "https://www.youtube.com/watch?v=abc", Path(temp), None
                )
        self.assertEqual(calls[0]["proxy"], "socks5h://127.0.0.1:1080")
        self.assertEqual(calls[0]["source_address"], "0.0.0.0")
        self.assertEqual(calls[-1]["proxy"], "http://backup.proxy:8080")
        self.assertIn("PO Token Providers: bgutil:http-0.8.1", out.getvalue())

    def test_retries_without_proxy_after_warp_round_fails(self):
        import types
        from tempfile import TemporaryDirectory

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
        with TemporaryDirectory() as temp:
            with mock.patch.dict("sys.modules", {"yt_dlp": fake}), \
                 mock.patch.dict(os.environ, {"YTDLP_PROXY": ""}), \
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
            calls[0]["proxy"], "socks5h://127.0.0.1:1080"
        )
        self.assertIsNone(calls[-1].get("proxy"))
        self.assertIsNone(calls[0].get("cookiefile"))


if __name__ == "__main__":
    unittest.main()
