from __future__ import annotations

import hashlib
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from api import mushrooms as api
from services.chrome_session import BrowserUser, ChromeSessionError, ChromeSessionReader, HOST
from services.mushrooms import MushroomService, normalize_records, parse_coordinates


def record(record_id=1, location="25.033,121.565"):
    return {"id": record_id, "name": "Test mushroom", "category": "Ice", "location": location,
            "remaining_hp": 400, "total_hp": 1000, "attacker_count": 2, "expires_at": 1794000000}


class FakeReader:
    def __init__(self, candidates=None, error=None):
        self.values = candidates if candidates is not None else [{"session": "valid"}]
        self.error = error
        self.reads = 0

    def chrome_app(self):
        if self.error == "chrome_missing":
            raise ChromeSessionError(self.error)
        return Path("/Applications/Google Chrome.app")

    def candidates(self):
        self.reads += 1
        if self.error:
            raise ChromeSessionError(self.error)
        return self.values

    def open_login(self):
        self.chrome_app()


class MushroomApiTests(unittest.TestCase):
    def setUp(self):
        self.reader = FakeReader()
        self.requests = []
        self.reply = lambda req: httpx.Response(200, json={"records": [record()], "csrf_token": "private"})

        def handle(request):
            self.requests.append(request)
            return self.reply(request)

        self.service = MushroomService(self.reader, httpx.MockTransport(handle))
        self.patcher = patch.object(api, "service", self.service)
        self.patcher.start()
        app = FastAPI()
        app.include_router(api.router)
        self.client = TestClient(app)
        self.headers = {"X-Ioslocctl-Mushrooms": "1", "Origin": "http://localhost:5173"}

    def tearDown(self):
        self.client.close()
        self.patcher.stop()

    def refresh(self, rediscover=False):
        response = self.client.post(f"/api/mushrooms/refresh?rediscover={str(rediscover).lower()}", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_authenticated_list_normalizes_and_never_exports_credentials(self):
        data = self.refresh()
        self.assertEqual(data["status"], "ready")
        self.assertEqual((data["records"][0]["lat"], data["records"][0]["lng"]), (25.033, 121.565))
        self.assertTrue(data["updated_at"])
        self.assertNotIn("csrf_token", data)
        self.assertNotIn("session", str(data))
        self.assertEqual(self.requests[0].method, "GET")
        self.assertEqual(str(self.requests[0].url), f"https://{HOST}/api/records")

    def test_missing_chrome_and_missing_login_have_distinct_states(self):
        self.reader.error = "chrome_missing"
        self.assertEqual(self.refresh()["status"], "chrome_missing")
        self.reader.error = None
        self.reader.values = []
        self.assertEqual(self.refresh()["status"], "login_required")

    def test_multiple_profiles_skip_expired_server_sessions(self):
        self.reader.values = [{"session": "expired"}, {"session": "valid"}]
        self.reply = lambda req: (httpx.Response(302, headers={"Location": "/login"})
                                 if req.headers["Cookie"] == "session=expired" else
                                 httpx.Response(200, json={"records": [record()]}))
        self.assertEqual(self.refresh()["status"], "ready")
        self.assertEqual(len(self.requests), 2)

    def test_session_cache_and_expiry_rediscovery(self):
        self.refresh()
        self.refresh()
        self.assertEqual(self.reader.reads, 1)
        self.reader.values = [{"session": "replacement"}]
        self.reply = lambda req: (httpx.Response(401) if req.headers["Cookie"] == "session=valid"
                                 else httpx.Response(200, json={"records": []}))
        self.assertEqual(self.refresh()["status"], "ready")
        self.assertEqual(self.reader.reads, 2)
        self.refresh(rediscover=True)
        self.assertEqual(self.reader.reads, 3)

    def test_login_and_upstream_failures_preserve_last_success(self):
        before = self.refresh()
        for response, expected in [
            (httpx.Response(503), "upstream_error"),
            (httpx.Response(403, text="Cloudflare challenge"), "upstream_error"),
            (httpx.Response(200, text="<html>not JSON</html>"), "upstream_error"),
            (httpx.Response(200, json={"records": {}}), "upstream_error"),
            (httpx.Response(302, headers={"Location": "/login"}), "login_required"),
        ]:
            with self.subTest(expected=expected, status=response.status_code):
                self.reply = lambda req, reply=response: reply
                data = self.refresh()
                self.assertEqual(data["status"], expected)
                self.assertEqual(data["records"], before["records"])
                self.assertEqual(data["updated_at"], before["updated_at"])

    def test_keychain_errors_do_not_become_login_prompts(self):
        for code in ("keychain_denied", "keychain_timeout", "browser_unavailable", "cookie_error"):
            self.reader.error = code
            self.assertEqual(self.refresh()["status"], code)

    def test_network_failure_is_not_misreported_as_login(self):
        def fail(req):
            raise httpx.ConnectError("offline", request=req)
        self.reply = fail
        self.assertEqual(self.refresh()["status"], "network_error")

    def test_valid_empty_list_is_a_success(self):
        self.reply = lambda req: httpx.Response(200, json={"records": []})
        data = self.refresh()
        self.assertEqual(data["status"], "ready")
        self.assertEqual(data["records"], [])

    def test_sensitive_endpoints_reject_cross_site_and_implicit_requests(self):
        for path in ("/api/mushrooms/refresh", "/api/mushrooms/login"):
            self.assertEqual(self.client.post(path).status_code, 403)
            self.assertEqual(self.client.post(path, headers={**self.headers, "Origin": "https://evil.example"}).status_code, 403)
            self.assertEqual(self.client.post(path, headers={**self.headers, "Origin": "http://localhost:5173.evil.example"}).status_code, 403)
        self.assertEqual(self.reader.reads, 0)

    def test_login_opens_only_chrome_without_fetching_records(self):
        self.assertEqual(self.client.post("/api/mushrooms/login", headers=self.headers).json(), {"status": "opened"})
        self.assertEqual(self.requests, [])


class ChromeCookieTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.reader = ChromeSessionReader(BrowserUser(self.home, "test"))
        (self.home / "Applications/Google Chrome.app").mkdir(parents=True)
        self.secret = b"test-keychain-secret"
        self.key = hashlib.pbkdf2_hmac("sha1", self.secret, b"saltysalt", 1003, 16)

    def tearDown(self):
        self.temp.cleanup()

    def database(self, profile, network=False, corrupt=False, expired=False):
        path = self.reader.profile_root / profile / ("Network/Cookies" if network else "Cookies")
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE meta (key TEXT,value TEXT)")
        db.execute("INSERT INTO meta VALUES ('version','24')")
        db.execute("CREATE TABLE cookies (host_key TEXT,name TEXT,value TEXT,encrypted_value BLOB,expires_utc INTEGER)")
        prefix = hashlib.sha256(("wrong.example" if corrupt else HOST).encode()).digest()
        pad = PKCS7(128).padder()
        plain = pad.update(prefix + b"test-session") + pad.finalize()
        enc = Cipher(algorithms.AES(self.key), modes.CBC(b" " * 16)).encryptor()
        value = b"v10" + enc.update(plain) + enc.finalize()
        db.execute("INSERT INTO cookies VALUES (?,?,?,?,?)", (HOST, "session", "", value, 1 if expired else 0))
        db.execute("INSERT INTO cookies VALUES (?,?,?,?,?)", ("unrelated.example", "secret", "never-read", b"", 0))
        db.commit()
        db.close()

    def test_regular_profiles_and_network_layout_are_decrypted_read_only(self):
        self.database("Default")
        self.database("Profile 2", network=True)
        with patch("services.chrome_session.subprocess.run", return_value=Mock(returncode=0, stdout=self.secret + b"\n")) as run:
            candidates = list(self.reader.candidates())
        self.assertEqual(candidates, [{"session": "test-session"}, {"session": "test-session"}])
        self.assertEqual(run.call_count, 1)

    def test_expired_cookies_do_not_trigger_keychain(self):
        self.database("Default", expired=True)
        with patch("services.chrome_session.subprocess.run") as run:
            self.assertEqual(list(self.reader.candidates()), [])
            run.assert_not_called()

    def test_bad_profile_does_not_hide_other_valid_profiles(self):
        self.database("Default", corrupt=True)
        self.database("Profile 2")
        with patch.object(self.reader, "_key", return_value=self.key):
            self.assertEqual(list(self.reader.candidates()), [{"session": "test-session"}])

    def test_wrong_domain_integrity_is_rejected(self):
        self.database("Default", corrupt=True)
        with patch.object(self.reader, "_key", return_value=self.key), self.assertRaises(ChromeSessionError) as result:
            list(self.reader.candidates())
        self.assertEqual(result.exception.code, "cookie_error")

    def test_keychain_denied_and_timeout(self):
        self.database("Default")
        with patch("services.chrome_session.subprocess.run", return_value=Mock(returncode=36, stdout=b"")):
            with self.assertRaises(ChromeSessionError) as result:
                list(self.reader.candidates())
        self.assertEqual(result.exception.code, "keychain_denied")
        with patch("services.chrome_session.subprocess.run", side_effect=subprocess.TimeoutExpired("security", 90)):
            with self.assertRaises(ChromeSessionError) as result:
                list(self.reader.candidates())
        self.assertEqual(result.exception.code, "keychain_timeout")

    def test_normal_chrome_login_url_is_fixed(self):
        app = self.home / "Applications/Google Chrome.app"
        with patch.object(self.reader, "chrome_app", return_value=app), patch("services.chrome_session.os.geteuid", return_value=501), patch("services.chrome_session.subprocess.run", return_value=Mock(returncode=0)) as run:
            self.reader.open_login()
        args = run.call_args.args[0]
        self.assertEqual(args, ["/usr/bin/open", "-a", str(self.home / "Applications/Google Chrome.app"), f"https://{HOST}/login"])

    def test_root_dev_uses_original_user_for_native_commands(self):
        with patch("services.chrome_session.os.geteuid", return_value=0):
            self.assertEqual(self.reader.user.command(["/usr/bin/security"]), ["/usr/bin/sudo", "-H", "-u", "test", "/usr/bin/security"])


class CoordinateTests(unittest.TestCase):
    def test_explicit_coordinates_and_map_urls_only(self):
        for value in ("25.033,121.565", "25.033 121.565", "https://maps.google.com/?q=25.033,121.565", "https://www.google.com/maps/@25.033,121.565,17z"):
            self.assertEqual(parse_coordinates(value), (25.033, 121.565))
        for value in ("美國/Saint Charles", "91,121", "25,181", "nan,121", ""):
            self.assertIsNone(parse_coordinates(value))

    def test_bad_upstream_numbers_do_not_reach_json(self):
        data = normalize_records({"records": [{**record(), "remaining_hp": float("nan"), "total_hp": -1, "attacker_count": True}]})
        self.assertIsNone(data[0].remaining_hp)
        self.assertIsNone(data[0].total_hp)
        self.assertIsNone(data[0].attacker_count)


if __name__ == "__main__":
    unittest.main()
