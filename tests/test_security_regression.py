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
os.environ["WORKBENCH_TESTING"] = "1"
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


class TaskRuntimeV340Test(unittest.TestCase):
    def test_task_logs_table_roundtrip_and_slim_task_json(self):
        import auth_db as auth
        import json as _json
        auth.init_db()
        tid = "T-TEST-LOGS-V340"
        auth.delete_task_row(tid)
        entries = [{"t": "12:00:01", "text": "第一行", "cls": "lg-info"}, {"t": "12:00:02", "text": "第二行", "cls": "lg-info"}]
        auth.append_task_logs(tid, entries)
        got = auth.get_task_logs(tid)
        self.assertEqual([x["text"] for x in got], ["第一行", "第二行"])
        auth.save_task({"id": tid, "_userId": 1, "status": "done", "logs": entries, "_cancel": True})
        with auth._db() as conn:
            row = conn.execute("SELECT data FROM tasks WHERE id=?", (tid,)).fetchone()
        stored = _json.loads(row["data"])
        self.assertNotIn("logs", stored)
        self.assertNotIn("_cancel", stored)
        auth.delete_task_row(tid)
        self.assertEqual(auth.get_task_logs(tid), [])

    def test_source_adapter_lanes(self):
        import source_adapters as sa
        self.assertEqual(sa.lane_for({"_pipeline": "audio"}), "cpu")
        self.assertEqual(sa.lane_for({"_pipeline": "video-source"}), "cpu")
        self.assertEqual(sa.lane_for({"_pipeline": "article"}), "io")
        self.assertEqual(sa.lane_for({"_seedFastPath": True}), "io")
        self.assertEqual(sa.adapter_for({"_pipeline": "unknown"})["runner"], "run_real_task")

    def test_lexical_chat_retrieval_finds_specific_detail(self):
        import llm_service as ls
        records = [
            {"_eid": f"e{i}", "_text": ("普通内容 " * 20) + (f"第{i}段")}
            for i in range(200)
        ]
        records[137]["_text"] += " 量子纠缠实验在低温光学平台完成"
        selected = ls._select_chat_records(records, "量子纠缠实验", 20)
        self.assertEqual(len(selected), 20)
        self.assertIn("e137", [x["_eid"] for x in selected])

    def test_stream_llm_parser_and_question_events(self):
        import llm_service as ls
        class FakeStreamResp:
            status_code = 200
            text = ""
            def iter_lines(self, decode_unicode=True):
                yield 'data: {"choices":[{"delta":{"content":"测试"}}]}'
                yield 'data: {"choices":[{"delta":{"content":"回答 [1]"}}]}'
                yield 'data: [DONE]'
            def close(self):
                pass
        orig_post = ls.requests.post
        orig_prepare = ls._prepare_task_question
        orig_stream = ls._call_llm_stream
        try:
            ls.requests.post = lambda *a, **kw: FakeStreamResp()
            cfg = {"api_key": "x", "base_url": "https://example.com", "model": "test-model", "enabled": True}
            deltas = list(ls._call_llm_stream(cfg, [{"role": "user", "content": "hi"}]))
            self.assertEqual("".join(deltas), "测试回答 [1]")
            refs = [{"ref": 1, "eid": "e1", "time": "00:01", "text": "证据"}]
            ls._prepare_task_question = lambda *a, **kw: (cfg, refs, [{"role": "user", "content": "hi"}])
            events = list(ls.stream_task_question(Path("."), "video", {}, question="q", history=[]))
            self.assertEqual(events[0]["type"], "delta")
            self.assertEqual(events[-1]["type"], "done")
            self.assertEqual(events[-1]["answer"], "测试回答 [1]")
            self.assertEqual(events[-1]["citations"][0]["eid"], "e1")
        finally:
            ls.requests.post = orig_post
            ls._prepare_task_question = orig_prepare
            ls._call_llm_stream = orig_stream


class TaskRuntimeV352Test(unittest.TestCase):
    def test_whisper_threads_and_status(self):
        import content_service as c
        old = os.environ.get("WHISPER_CPU_THREADS")
        try:
            os.environ["WHISPER_CPU_THREADS"] = "3"
            self.assertEqual(c._whisper_cpu_threads(), 3)
            os.environ.pop("WHISPER_CPU_THREADS", None)
            self.assertGreaterEqual(c._whisper_cpu_threads(), 1)
            self.assertLessEqual(c._whisper_cpu_threads(), 4)
            st = c.whisper_status()
            self.assertIn("loaded", st)
            self.assertIn("preload_enabled", st)
        finally:
            if old is None:
                os.environ.pop("WHISPER_CPU_THREADS", None)
            else:
                os.environ["WHISPER_CPU_THREADS"] = old

    def test_bili_logged_in_subtitles_prefer_ai_and_cache(self):
        import video_service as vs
        class FakeResp:
            status_code = 200
            def __init__(self, payload):
                self._payload = payload
            def json(self):
                return self._payload
        calls = []
        def fake_get(url, **kw):
            calls.append(("get", url, kw.get("cookies") or {}))
            return FakeResp({"data": {"subtitle": {"subtitles": [
                {"lan": "en", "subtitle_url": "//example.com/en.json"},
                {"lan": "ai-zh", "subtitle_url": "//example.com/zh.json"},
            ]}}})
        def fake_safe_get(url, **kw):
            calls.append(("safe", url, kw.get("cookies") or {}))
            return FakeResp({"body": [{"from": 0, "to": 2.5, "content": "登录态字幕测试"}]})
        orig_req = vs._bili_request_cookies
        orig_get = vs.requests.get
        orig_safe = vs._safe_get
        orig_buvid = vs.bili.buvid_cookies
        orig_cdp = vs.bili.get_cdp_cookies
        try:
            vs._BILI_SUB_CACHE.clear()
            vs._bili_request_cookies = lambda: {"SESSDATA": "login-cookie", "buvid3": "b"}
            vs.requests.get = fake_get
            vs._safe_get = fake_safe_get
            segs = vs._bilibili_public_subtitles({"bvid": "BVTEST", "cid": 123})
            self.assertEqual(segs[0]["text"], "登录态字幕测试")
            self.assertEqual(calls[0][2].get("SESSDATA"), "login-cookie")
            self.assertTrue(calls[1][1].endswith("/zh.json"))
            count = len(calls)
            segs2 = vs._bilibili_public_subtitles({"bvid": "BVTEST", "cid": 123})
            self.assertEqual(segs2[0]["text"], "登录态字幕测试")
            self.assertEqual(len(calls), count)
        finally:
            vs._bili_request_cookies = orig_req
            vs.requests.get = orig_get
            vs._safe_get = orig_safe
            vs.bili.buvid_cookies = orig_buvid
            vs.bili.get_cdp_cookies = orig_cdp
            vs._BILI_SUB_CACHE.clear()


if __name__ == "__main__":
    unittest.main()