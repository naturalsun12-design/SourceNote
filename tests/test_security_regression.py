"""Security regression tests (stdlib unittest; run: python -m unittest discover -s tests)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("WORKBENCH_BASE_DIR", tempfile.mkdtemp(prefix="workbench_test_"))
sys.path.insert(0, str(ROOT / "server_app"))

import community_service as cs  # noqa: E402
import render_long_image as rli  # noqa: E402


class _FakeResp:
    status_code = 200
    headers = {"Content-Type": "text/html"}
    encoding = "utf-8"
    apparent_encoding = "utf-8"

    def iter_content(self, chunk_size=65536):
        yield b"<html><body>" + b"x" * 200 + b"</body></html>"

    def close(self):
        pass


class _FakeSession:
    def __init__(self, seen):
        self.seen = seen

    def get(self, url, headers=None, **kw):
        self.seen.append((url, dict(headers or {})))
        return _FakeResp()


class CommunityCookieSecurityTest(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self._orig_validate = cs.content.validate_public_url
        self._orig_cookie = cs.get_shared_cookie
        self._orig_session = cs.requests.Session
        cs.content.validate_public_url = lambda u: u
        cs.get_shared_cookie = lambda p: "SECRET_ADMIN_COOKIE" if p == "zhihu" else ""
        cs.requests.Session = lambda: _FakeSession(self.seen)

    def tearDown(self):
        cs.content.validate_public_url = self._orig_validate
        cs.get_shared_cookie = self._orig_cookie
        cs.requests.Session = self._orig_session

    def test_cookie_not_sent_to_arbitrary_host(self):
        cs._fetch_page("https://attacker.example/steal", "zhihu")
        self.assertEqual(len(self.seen), 1)
        self.assertNotIn("Cookie", self.seen[0][1])

    def test_cookie_sent_to_matching_platform_host(self):
        cs._fetch_page("https://www.zhihu.com/question/123", "zhihu")
        self.assertEqual(self.seen[0][1].get("Cookie"), "SECRET_ADMIN_COOKIE")


class LongImageLinkTest(unittest.TestCase):
    def test_javascript_link_is_removed(self):
        out = rli.inline_md("[x](javascript:alert(1))")
        self.assertNotIn("javascript:", out.lower())
        self.assertNotIn("<a", out)

    def test_https_link_is_kept(self):
        out = rli.inline_md("[site](https://example.com/a?b=1)")
        self.assertIn('href="https://example.com/a?b=1"', out)


class RequestGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as app_main
        cls.m = app_main

    class _Client:
        def __init__(self, host):
            self.host = host

    class _Req:
        def __init__(self, peer, headers):
            self.client = RequestGuardTest._Client(peer)
            self.headers = headers

    def test_forged_real_ip_from_untrusted_peer_ignored(self):
        req = self._Req("203.0.113.9", {"x-real-ip": "1.2.3.4"})
        self.assertEqual(self.m._client_ip(req), "203.0.113.9")

    def test_real_ip_from_local_proxy_trusted(self):
        req = self._Req("127.0.0.1", {"x-real-ip": "1.2.3.4"})
        self.assertEqual(self.m._client_ip(req), "1.2.3.4")

    def test_origin_referer_and_fetch_site(self):
        ok = self.m._origin_ok
        self.assertFalse(ok(self._Req("1.2.3.4", {"host": "a.example", "origin": "https://evil.example"})))
        self.assertTrue(ok(self._Req("1.2.3.4", {"host": "a.example", "origin": "http://a.example"})))
        self.assertFalse(ok(self._Req("1.2.3.4", {"host": "a.example", "referer": "https://evil.example/x"})))
        self.assertFalse(ok(self._Req("1.2.3.4", {"host": "a.example", "sec-fetch-site": "cross-site"})))


if __name__ == "__main__":
    unittest.main()