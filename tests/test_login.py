import json
import unittest

from muse_cli import login

EMAIL = """- region "Muse, AI that gets it done for you" [ref=e3]
  - heading "Muse, AI that gets it done for you" [level=1, ref=e15]
  - heading "Log in or create an account" [level=2, ref=e40]
  - textbox "Mobile number or email" [ref=e44]
  - link "Learn more" [ref=e45]
  - button "Continue" [ref=e43]
- heading "Ready to try Muse?" [level=2, ref=e11]
- button "Log in" [ref=e12]"""
CODE = """- heading "Enter your code to log in" [level=2, ref=e5]
- textbox "6-digit security code" [ref=e7]
- button "Continue" [ref=e8]"""
PASSWORD = """- heading "Enter your password" [level=2, ref=e5]
- textbox "Password" [ref=e7]
- button "Log in" [ref=e8]"""
CHOICE = """- heading "Choose a way to confirm it's you" [level=2, ref=e2]
- button "Download apps" [ref=e3]
- button "Text me a code" [ref=e4]
- button "Email me a code" [ref=e5]"""
SESSION = {"name": "hatch_sess", "value": "secret", "domain": ".muse.ai"}


class FakeBrowser:
    """agent-browser stand-in: one screen at a time; the screen's submit
    button moves to the next one and the last one logs in."""

    def __init__(self, screens, covered=False, full_extra=""):
        self.screens = list(screens)
        self.covered = covered
        self.full_extra = full_extra
        self.calls = []
        self.stdins = []
        self.filled = {}

    def __call__(self, args, stdin=None, require_json=True):
        self.calls.append(list(args))
        cmd = args[0]
        if cmd == "batch":
            self.stdins.append(stdin)
            for _, ref, value in json.loads(stdin):
                self.filled[ref] = value
            return {}
        if cmd == "snapshot":
            screen = self.screens[0] if self.screens else ""
            return {"snapshot": screen + (self.full_extra if "-i" not in args else "")}
        if cmd == "cookies":
            jar = [{"name": "datr", "value": "x", "domain": ".muse.ai"},
                   {"name": "hatch_sess", "value": "sub", "domain": "www.muse.ai"}]
            return {"cookies": jar + ([SESSION] if not self.screens else [])}
        if cmd == "click":
            if self.covered:
                raise RuntimeError("Element '@e43' is covered by <span>")
            self.screens.pop(0)
        if cmd == "press" and self.covered:
            self.screens.pop(0)
        return {}


def run_login(browser, answers=(), secrets=(), **kw):
    asked, said = [], []
    answers, secrets = list(answers), list(secrets)

    def ask(prompt):
        asked.append(prompt)
        return answers.pop(0)

    def secret(prompt):
        asked.append(("secret", prompt))
        return secrets.pop(0)

    jar = login.login(browser, ask=ask, secret=secret, say=said.append, sleep=lambda _: None, **kw)
    return jar, asked, said


class LoginFlowTest(unittest.TestCase):
    def test_email_then_code_returns_the_muse_ai_jar(self):
        b = FakeBrowser([EMAIL, CODE])
        jar, asked, said = run_login(b, answers=["me@example.com", "123456"])
        self.assertEqual(asked, ["Mobile number or email: ", "6-digit security code: "])
        self.assertIn(SESSION, jar)
        # Only cookies gateway.load_cookies reads: never a subdomain-only one.
        self.assertTrue(all(c["domain"] in ("muse.ai", ".muse.ai") for c in jar))
        self.assertEqual(b.filled, {"@e44": "me@example.com", "@e7": "123456"})
        self.assertIn(["click", "@e43"], b.calls)
        self.assertIn("Log in or create an account", said)

    def test_typed_values_never_reach_a_command_line(self):
        b = FakeBrowser([EMAIL, CODE])
        run_login(b, answers=["me@example.com", "123456"])
        for argv in b.calls:
            self.assertNotIn("me@example.com", " ".join(argv))
            self.assertNotIn("123456", " ".join(argv))
        self.assertTrue(any("123456" in s for s in b.stdins))

    def test_covered_button_is_pressed_with_enter(self):
        b = FakeBrowser([EMAIL], covered=True)
        run_login(b, answers=["me@example.com"])
        i = b.calls.index(["click", "@e43"])
        self.assertEqual(b.calls[i + 1:i + 3], [["focus", "@e43"], ["press", "Enter"]])

    def test_password_is_asked_without_echo(self):
        b = FakeBrowser([PASSWORD])
        _, asked, _ = run_login(b, secrets=["hunter2"])
        self.assertEqual(asked, [("secret", "Password: ")])
        self.assertEqual(b.filled, {"@e7": "hunter2"})

    def test_choice_screen_lists_numbered_options_without_noise(self):
        b = FakeBrowser([CHOICE])
        _, asked, said = run_login(b, answers=["2"])
        self.assertIn("  1. Text me a code", said)
        self.assertNotIn("Download apps", " ".join(said))
        self.assertIn(["click", "@e5"], b.calls)
        self.assertEqual(asked, ["Pick a number (Enter to look again): "])

    def test_site_error_text_is_shown(self):
        b = FakeBrowser([CODE], full_extra='\n- StaticText "That code is incorrect."')
        _, _, said = run_login(b, answers=["000000"])
        self.assertIn("  ! That code is incorrect.", said)

    def test_captcha_stops_and_closes_the_browser(self):
        b = FakeBrowser([EMAIL], full_extra='\n- iframe "reCAPTCHA"')
        with self.assertRaises(login.LoginError):
            run_login(b)
        self.assertEqual(b.calls[0], ["close"])
        self.assertEqual(b.calls[-1], ["close"])

    def test_a_failed_fill_does_not_echo_the_typed_value(self):
        def run(args, stdin=None, require_json=True):
            if args[0] == "batch":
                raise RuntimeError('[{"command":["fill","@e7","hunter2"],"success":false}]')
            return FakeBrowser([PASSWORD])(args)
        with self.assertRaises(RuntimeError) as ctx:
            login._fill(run, [("e7", "hunter2")])
        self.assertNotIn("hunter2", str(ctx.exception))

    def test_gives_up_after_the_deadline(self):
        b = FakeBrowser([CHOICE])
        ticks = iter([0, 10, 20])
        with self.assertRaises(TimeoutError):
            run_login(b, answers=[""], clock=lambda: next(ticks), deadline=15)
        self.assertEqual(b.calls[-1], ["close"])

    def test_a_code_answered_after_the_deadline_still_logs_in(self):
        # The prompt shows before the deadline, the user answers after it.
        b = FakeBrowser([CODE])
        ticks = iter([0, 10, 20])
        jar, _, _ = run_login(b, answers=["123456"], clock=lambda: next(ticks), deadline=15)
        self.assertIn(SESSION, jar)

    def test_a_dead_browser_still_times_out(self):
        def run(args, stdin=None, require_json=True):
            if args[0] == "cookies":
                raise RuntimeError("daemon gone")
            return {}
        ticks = iter([0, 10, 20])
        with self.assertRaises(TimeoutError):
            run_login(run, clock=lambda: next(ticks), deadline=15)

    def test_a_browser_that_cannot_start_points_at_agent_browser_install(self):
        def run(args, stdin=None, require_json=True):
            if args[0] == "open":
                raise RuntimeError("Chrome not found")
            return {}
        with self.assertRaises(login.LoginError) as ctx:
            run_login(run)
        self.assertIn("agent-browser install", str(ctx.exception))

    def test_an_empty_page_is_opened_again(self):
        b = FakeBrowser([EMAIL])
        opens = []

        def run(args, stdin=None, require_json=True):
            if args[0] == "open":
                opens.append(args)
            if args[0] == "snapshot" and len(opens) < 2:
                return {"snapshot": ""}
            return b(args, stdin, require_json)
        _, asked, said = run_login(run, answers=["me@example.com"])
        self.assertEqual(len(opens), 2)
        # Nothing printed for the empty looks, then one notice.
        self.assertEqual(said[1:3], ["The page is empty; opening muse.ai again.", ""])
        self.assertEqual(asked, ["Mobile number or email: "])


if __name__ == "__main__":
    unittest.main()
