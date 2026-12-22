"""Security regression tests (stdlib unittest; run: python -m unittest discover -s tests)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TMP_DIR = tempfile.mkdtemp(prefix="workbench_test_")
os.environ.setdefault("WORKBENCH_BASE_DIR", _TMP_DIR)
os.environ["WORKBENCH_DB"] = str(Path(_TMP_DIR) / "test.db")
os.environ["WORKBENCH_SECRET_KEY_FILE"] = str(Path(_TMP_DIR) / "secret.key")
sys.path.insert(0, str(ROOT / "server_app"))

import community_service as cs  # noqa: E402
import render_long_image as rli  # noqa: E402
import secret_box  # noqa: E402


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


class SecretStorageTest(unittest.TestCase):
    def test_secret_box_roundtrip_and_tamper_detection(self):
        token = "sk-test-1234567890-中文密钥"
        enc = secret_box.encrypt_text(token)
        self.assertTrue(enc.startswith("enc:v1:"))
        self.assertNotIn(token, enc)
        self.assertEqual(secret_box.decrypt_text(enc), token)
        tampered = enc[:-1] + ("A" if enc[-1] != "A" else "B")
        with self.assertRaises(Exception):
            secret_box.decrypt_text(tampered)

    def test_plaintext_backward_compatible(self):
        self.assertEqual(secret_box.decrypt_text("legacy-plaintext"), "legacy-plaintext")

    def test_settings_encrypted_at_rest(self):
        import auth_db
        auth_db.init_db()
        auth_db.set_setting("llm_api_key", "sk-secret-abc")
        raw = auth_db.get_setting("llm_api_key")
        self.assertEqual(raw, "sk-secret-abc")
        with auth_db._db() as conn:
            stored = conn.execute("SELECT value FROM settings WHERE key='llm_api_key'").fetchone()["value"]
        self.assertTrue(stored.startswith("enc:v1:"))
        self.assertNotIn("sk-secret-abc", stored)

    def test_save_all_tasks_is_upsert_not_delete_all(self):
        import auth_db
        auth_db.init_db()
        auth_db.save_task({"id": "T-TEST-1", "title": "first"})
        auth_db.save_task({"id": "T-TEST-2", "title": "second"})
        auth_db.save_all_tasks([{"id": "T-TEST-1", "title": "first-updated"}])
        with auth_db._db() as conn:
            ids = {r["id"] for r in conn.execute("SELECT id FROM tasks WHERE id LIKE 'T-TEST-%'").fetchall()}
        self.assertEqual(ids, {"T-TEST-1", "T-TEST-2"})
        auth_db.delete_task_row("T-TEST-1")
        auth_db.delete_task_row("T-TEST-2")


class SafeRedirectTest(unittest.TestCase):
    def test_redirect_to_private_host_is_blocked_before_second_request(self):
        import video_service as vs
        class RedirectResp:
            is_redirect = True
            headers = {"Location": "http://127.0.0.1:8000/api/admin/llm"}
            def close(self):
                pass
        calls = []
        orig_get = vs.requests.get
        orig_validate = vs.content.validate_public_url
        def fake_validate(url):
            if "127.0.0.1" in url or "localhost" in url:
                raise ValueError("禁止访问内网地址")
            return url
        def fake_get(url, **kw):
            calls.append(url)
            return RedirectResp()
        try:
            vs.requests.get = fake_get
            vs.content.validate_public_url = fake_validate
            with self.assertRaises(ValueError):
                vs._safe_get("https://example.com/redirect")
            self.assertEqual(calls, ["https://example.com/redirect"])
        finally:
            vs.requests.get = orig_get
            vs.content.validate_public_url = orig_validate


if __name__ == "__main__":
    unittest.main()