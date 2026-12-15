"""UC1 saved MyCSULB session: keep-alive, restore and forget. No browser or network is used."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auth_manager
from auth_manager import MyCSULBAuth


class FakeContext:
    def storage_state(self):
        return {"cookies": [{"name": "PS_TOKEN", "value": "x"}], "origins": []}

    def close(self):
        pass


class FakePage:
    def __init__(self):
        self.visits = 0

    def goto(self, *args, **kwargs):
        self.visits += 1

    def evaluate(self, _script):
        return "Mozilla/5.0 HeadlessChrome/160"


class SavedSessionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "mycsulb_session.json"
        self.auth = MyCSULBAuth(session_file=self.file, keep_alive_seconds=300)

    def connect_fake(self):
        self.auth.context, self.auth.page, self.auth.headless = FakeContext(), FakePage(), True

    def test_save_writes_cookies_and_a_normal_user_agent(self):
        self.connect_fake()
        self.auth._save_session()
        data = json.loads(self.file.read_text(encoding="utf-8"))
        self.assertEqual(data["storage_state"]["cookies"][0]["name"], "PS_TOKEN")
        self.assertEqual(data["user_agent"], "Mozilla/5.0 Chrome/160")

    def test_keep_alive_waits_for_the_interval(self):
        self.connect_fake()
        self.auth._last_keep_alive = auth_manager.time.monotonic()
        with mock.patch.object(MyCSULBAuth, "_is_enrollment_cart", return_value=True):
            self.auth.keep_alive()
            self.assertEqual(self.auth.page.visits, 0)
            self.auth.keep_alive(force=True)
        self.assertEqual(self.auth.page.visits, 1)
        self.assertTrue(self.file.exists())  # refreshed cookies saved

    def test_keep_alive_forgets_session_when_csulb_signs_out(self):
        self.connect_fake()
        self.file.write_text("{}", encoding="utf-8")
        with mock.patch.object(MyCSULBAuth, "_is_enrollment_cart", return_value=False):
            self.auth.keep_alive(force=True)
        self.assertFalse(self.file.exists())

    def test_keep_alive_does_nothing_for_a_visible_login_window(self):
        self.connect_fake()
        self.auth.headless = False
        self.auth.keep_alive(force=True)
        self.assertEqual(self.auth.page.visits, 0)

    def test_restore_without_saved_session(self):
        self.assertFalse(self.auth.restore_saved_session())

    def test_expired_saved_session_is_removed(self):
        self.file.write_text("{}", encoding="utf-8")
        with mock.patch.object(MyCSULBAuth, "_open_headless_from_file", return_value=False):
            self.assertFalse(self.auth.restore_saved_session())
        self.assertFalse(self.file.exists())

    def test_disconnect_forgets_but_app_exit_keeps(self):
        self.file.write_text("{}", encoding="utf-8")
        self.auth.close()
        self.assertTrue(self.file.exists())
        self.auth.close(forget=True)
        self.assertFalse(self.file.exists())

    def test_login_progress(self):
        class Page:
            def __init__(self, url):
                self.url = url

            def is_closed(self):
                return False

        class Context:
            def __init__(self, pages):
                self.pages = pages

        self.auth.context = Context([])
        self.assertEqual(self.auth.login_progress(), "closed")
        self.auth.context = Context([Page("https://login.microsoftonline.com/saml2")])
        self.assertEqual(self.auth.login_progress(), "waiting")
        cart = Page("https://cmsweb.cms.csulb.edu/psc/CLBPRD/EMPLOYEE/SA/c/SA_LEARNER_SERVICES.SSR_SSENRL_CART.GBL?Page=SSR_SSENRL_CART")
        self.auth.context = Context([cart])
        with mock.patch.object(MyCSULBAuth, "_is_enrollment_cart", return_value=False):
            self.assertEqual(self.auth.login_progress(), "loading")
        with mock.patch.object(MyCSULBAuth, "_is_enrollment_cart", return_value=True):
            self.assertEqual(self.auth.login_progress(), "ready")
        self.assertIs(self.auth.page, cart)


if __name__ == "__main__":
    unittest.main()
