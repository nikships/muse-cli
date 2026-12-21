import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from muse_cli import browsers, cli


def read(path):
    with open(path) as fh:
        return fh.read()


class LocalNameTest(unittest.TestCase):
    def test_plain_and_encoded_names(self):
        self.assertEqual(cli._local_name("sandbox://workspace/a/cat.mp4", "out"),
                         os.path.join("out", "cat.mp4"))
        self.assertEqual(cli._local_name("https://x.metaaivm.com/media/raw/workspace/cat%201.mp4?v=2", "out"),
                         os.path.join("out", "cat 1.mp4"))

    def test_never_escapes_directory(self):
        self.assertEqual(cli._local_name("sandbox://workspace/..%2F..%2Fevil.sh", "out"),
                         os.path.join("out", "evil.sh"))
        for path in ("sandbox://workspace/..", "sandbox://workspace/%2E%2E", "/.."):
            self.assertEqual(cli._local_name(path, "out"), os.path.join("out", "download"))


class BrowserRunTest(unittest.TestCase):
    def run_with(self, which):
        done = subprocess.CompletedProcess([], 0, stdout='{"success": true, "data": {"ok": 1}}', stderr="")
        with patch.object(cli.shutil, "which", return_value=which), \
                patch("subprocess.run", return_value=done) as run:
            data = cli._browser_run(["agent-browser", "tab", "list", "--json"])
        self.assertEqual(data, {"ok": 1})
        return run.call_args.args[0]

    def test_runs_the_resolved_path(self):
        # On Windows npm installs a .cmd shim that only PATHEXT lookup finds.
        shim = r"C:\Users\me\AppData\Roaming\npm\agent-browser.CMD"
        self.assertEqual(self.run_with(shim), [shim, "tab", "list", "--json"])

    def test_keeps_the_bare_name_when_not_on_path(self):
        self.assertEqual(self.run_with(None), ["agent-browser", "tab", "list", "--json"])

    @unittest.skipUnless(os.name == "nt", "Windows .cmd shims")
    def test_finds_a_cmd_shim_on_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "agent-browser.cmd"), "w") as fh:
                fh.write('@echo {"success": true, "data": {"argv": "%*"}}\n')
            with patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"]}):
                data = cli._browser_run(["agent-browser", "tab", "list"])
        self.assertEqual(data, {"argv": "tab list"})


class AuthExportTest(unittest.TestCase):
    def test_cookie_file_is_private_and_old_one_is_backed_up(self):
        jar = [{"name": "hatch_sess", "value": "secret", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            cookies = os.path.join(tmp, "cookies.txt")
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=old")
            old_umask = os.umask(0)
            try:
                with patch.object(cli, "CONFIG_DIR", tmp), \
                        patch.object(cli, "COOKIES_FILE", cookies), \
                        patch.object(cli.browsers, "supported", return_value=False), \
                        patch.object(cli.browsers, "read_cookies",
                                     side_effect=browsers.BrowserCookieError("none")), \
                        patch.object(cli.shutil, "which", return_value="/bin/agent-browser"), \
                        patch.object(cli, "_browser_cookies", return_value=(jar, None)):
                    cli.cmd_auth_export(None)
            finally:
                os.umask(old_umask)
            self.assertEqual(stat.S_IMODE(os.stat(cookies).st_mode), 0o600)
            self.assertIn("hatch_sess\tsecret", read(cookies))
            self.assertEqual(read(cookies + ".bak"), "hatch_sess=old")

    def test_logged_out_jar_leaves_existing_cookies(self):
        jar = [{"name": "other", "value": "x", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            cookies = os.path.join(tmp, "cookies.txt")
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=keep")
            with patch.object(cli, "CONFIG_DIR", tmp), \
                    patch.object(cli, "COOKIES_FILE", cookies), \
                    patch.object(cli.browsers, "supported", return_value=False), \
                    patch.object(cli.browsers, "read_cookies",
                                 side_effect=browsers.BrowserCookieError("none")), \
                    patch.object(cli.shutil, "which", return_value="/bin/agent-browser"), \
                    patch.object(cli, "_browser_cookies", return_value=(jar, None)):
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_auth_export(None)
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(read(cookies), "hatch_sess=keep")
            self.assertFalse(os.path.exists(cookies + ".bak"))

    def export(self, tmp, browser, direct, which="/bin/agent-browser", agent=None):
        cookies = os.path.join(tmp, "cookies.txt")
        args = MagicMock(browser=browser)
        ctx = [patch.object(cli, "CONFIG_DIR", tmp), patch.object(cli, "COOKIES_FILE", cookies),
               patch.object(cli.browsers, "supported", return_value=True),
               patch.object(cli.browsers, "read_cookies", side_effect=direct),
               patch.object(cli.shutil, "which", return_value=which),
               patch.object(cli, "_browser_cookies", return_value=agent or (None, "no agent"))]
        for c in ctx:
            c.start()
        self.addCleanup(patch.stopall)
        return cookies, args

    def test_auto_prefers_reading_the_browser_directly(self):
        jar = [{"name": "hatch_sess", "value": "direct", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "auto", [(jar, "chrome (Default)")])
            cli.cmd_auth_export(args)
            self.assertIn("hatch_sess\tdirect", read(cookies))
            cli._browser_cookies.assert_not_called()

    def test_auto_falls_back_to_agent_browser(self):
        jar = [{"name": "hatch_sess", "value": "agent", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "auto", [browsers.BrowserCookieError("no login")],
                                        agent=(jar, None))
            cli.cmd_auth_export(args)
            self.assertIn("hatch_sess\tagent", read(cookies))

    def test_auto_without_agent_browser_explains_how_to_log_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "auto", [browsers.BrowserCookieError("no login")], which=None)
            with patch("sys.stderr", new_callable=io.StringIO) as err, \
                    self.assertRaises(SystemExit):
                cli.cmd_auth_export(args)
            self.assertIn("Log in at https://muse.ai/", err.getvalue())
            self.assertNotIn("npm i -g", err.getvalue())
            self.assertFalse(os.path.exists(cookies))

    def test_named_browser_failure_does_not_fall_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "brave", [browsers.BrowserCookieError("no brave profile found")])
            with patch("sys.stderr", new_callable=io.StringIO) as err, \
                    self.assertRaises(SystemExit):
                cli.cmd_auth_export(args)
            self.assertIn("no brave profile found", err.getvalue())
            cli._browser_cookies.assert_not_called()

    def test_invalid_session_leaves_existing_cookies_unchanged(self):
        for value, expires in (("", 0), ("expired", 1)):
            for browser in ("auto", "agent-browser"):
                with self.subTest(value=value, browser=browser), tempfile.TemporaryDirectory() as tmp:
                    jar = [{"name": "hatch_sess", "value": value, "expires": expires,
                            "domain": ".muse.ai"}]
                    cookies, args = self.export(tmp, browser, [(jar, "chrome (Default)")],
                                                agent=(jar, None))
                    with open(cookies, "w") as fh:
                        fh.write("hatch_sess=keep")
                    with patch("sys.stderr", new_callable=io.StringIO), \
                            self.assertRaises(SystemExit):
                        cli.cmd_auth_export(args)
                    self.assertEqual(read(cookies), "hatch_sess=keep")
                    self.assertFalse(os.path.exists(cookies + ".bak"))

    def test_agent_browser_accepts_session_cookie_without_expiration(self):
        jar = [{"name": "hatch_sess", "value": "session", "expires": -1,
                "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "agent-browser", [], agent=(jar, None))
            cli.cmd_auth_export(args)
            self.assertIn("hatch_sess\tsession", read(cookies))
            cli.browsers.read_cookies.assert_not_called()

    def test_named_browser_is_rejected_off_macos(self):
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "chrome", [browsers.BrowserCookieError(
                "reading Chromium browsers directly is macOS-only")])
            cli.browsers.supported.return_value = False
            with patch("sys.stderr", new_callable=io.StringIO) as err, \
                    self.assertRaises(SystemExit):
                cli.cmd_auth_export(args)
            self.assertIn("macOS-only", err.getvalue())
            cli._browser_cookies.assert_not_called()
            self.assertFalse(os.path.exists(cookies))

    def test_missing_cookie_error_does_not_require_remote_debugging(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(cli.AuthError) as cm:
                cli.connect({"cookies_file": os.path.join(tmp, "missing")})
        self.assertIn("muse-cli auth export", str(cm.exception))
        self.assertNotIn("remote debugging", str(cm.exception))


class TokenCacheTest(unittest.TestCase):
    """connect() reuses the last run's tokens instead of three HTTPS round trips."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = {"cookies_file": os.path.join(tmp.name, "cookies.txt")}
        with open(self.cfg["cookies_file"], "w") as fh:
            fh.write("hatch_sess=secret; datr=x")
        for name, value in (("CONFIG_DIR", tmp.name),
                            ("TOKENS_FILE", os.path.join(tmp.name, "tokens.json"))):
            p = patch.object(cli, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.fetches = []
        for name, value in (("fetch_session_info", {"vm_id": "vm1"}), ("fetch_access_token", "at"),
                            ("fetch_hatch_token", "ht")):
            p = patch.object(cli, name, side_effect=lambda *a, n=name, v=value: self.fetches.append(n) or v)
            p.start()
            self.addCleanup(p.stop)

    def connect(self, gateway):
        with patch.object(cli, "Gateway", gateway):
            return cli.connect(dict(self.cfg))

    def test_second_connect_skips_the_token_fetches(self):
        gateway = MagicMock()
        self.connect(gateway)
        self.assertEqual(len(self.fetches), 3)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(cli.TOKENS_FILE).st_mode), 0o600)
        self.connect(gateway)
        self.assertEqual(len(self.fetches), 3)
        gateway.assert_called_with("hatch_sess=secret; datr=x", vm_id="vm1",
                                   access_token="at", hatch_token="ht")

    def test_refused_cached_token_falls_back_to_fresh_ones(self):
        self.connect(MagicMock())
        gateway = MagicMock(side_effect=[RuntimeError("Refused WebSocket upgrade: 403"), MagicMock()])
        self.connect(gateway)
        self.assertEqual(len(self.fetches), 6)
        self.assertEqual(gateway.call_count, 2)

    def test_timeout_with_cached_token_is_not_retried(self):
        self.connect(MagicMock())
        with self.assertRaises(TimeoutError):
            self.connect(MagicMock(side_effect=TimeoutError("gateway connect timed out")))
        self.assertEqual(len(self.fetches), 3)

    def test_old_or_foreign_tokens_are_ignored(self):
        self.connect(MagicMock())
        with patch.object(cli.time, "time", return_value=cli.time.time() + cli.TOKEN_TTL + 1):
            self.connect(MagicMock())
        self.assertEqual(len(self.fetches), 6)
        with open(self.cfg["cookies_file"], "w") as fh:
            fh.write("hatch_sess=someone-else; datr=y")
        self.connect(MagicMock())
        self.assertEqual(len(self.fetches), 9)

    def test_pinned_vm_id_skips_a_cache_for_another_vm(self):
        self.connect(MagicMock())
        cfg = dict(self.cfg, vm_id="other-vm")
        with patch.object(cli, "Gateway", MagicMock()) as gateway:
            cli.connect(cfg)
        self.assertEqual(len(self.fetches), 5)
        gateway.assert_called_with("hatch_sess=secret; datr=x", vm_id="other-vm",
                                   access_token="at", hatch_token="ht")


@unittest.skipIf(os.name == "nt", "a closed pipe is not a BrokenPipeError on Windows")
class BrokenPipeTest(unittest.TestCase):
    def run_with_closed_reader(self, rows, close_first):
        src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
        code = ("import sys; from muse_cli import cli; "
                f"cli.cmd_threads = lambda a: cli.out(['x' * 100] * {rows}); "
                "sys.argv = ['muse-cli', 'threads']; cli.main()")
        env = dict(os.environ, PYTHONPATH=src, MUSE_NO_UPDATE_CHECK="1")
        env.pop("PYTHONUNBUFFERED", None)
        proc = subprocess.Popen([sys.executable, "-c", code], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if close_first:
            proc.stdout.close()
        else:
            proc.stdout.read(10)
            proc.stdout.close()
        err = proc.stderr.read()
        proc.stderr.close()
        return proc.wait(), err

    def test_reader_closing_mid_write_exits_quietly(self):
        self.assertEqual(self.run_with_closed_reader(100000, False), (141, b""))

    def test_small_output_flushed_after_reader_left_exits_quietly(self):
        self.assertEqual(self.run_with_closed_reader(3, True), (141, b""))


def _user_ev(text, seq=2):
    return {"seq": seq, "event_name": "message.user",
            "payload": {"display_text": text, "message_id": f"u{seq}"}}


class SendDownloadTest(unittest.TestCase):
    def test_waits_for_media_that_lands_after_the_text_reply(self):
        user = _user_ev("x")
        reply = {"seq": 5, "event_name": "message.assistant",
                 "payload": {"display_text": "hi", "status": "completed", "message_id": "m1"}}
        image = {"seq": 6, "event_name": "message.assistant",
                 "payload": {"data": {"images": [
                     {"path": "sandbox://workspace/dog.webp", "mime": "image/webp"}]}}}
        calls = []

        class FakeGateway:
            def call_json(self, method, body=None):
                calls.append(method)
                n = len(calls)
                if n == 1:
                    return {"chat_events": []}
                return {"chat_events": [user, reply] if n < 5 else [user, reply, image]}

            def _open(self, method, body=None):
                return 1

            def close(self):
                pass

        saved = []
        args = cli.argparse.Namespace(text="x", file=None, thread=None, wait=30, download="out")
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=FakeGateway()), \
                patch.object(cli, "save_resources",
                             side_effect=lambda gw, res, d: saved.extend(res) or []), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "SETTLE", 0.2), \
                patch.object(cli, "REPLY_QUIET", 0.02), \
                patch.object(cli, "out"):
            cli.cmd_send(args)
        self.assertEqual([r["path"] for r in saved], ["sandbox://workspace/dog.webp"])

    def test_notes_when_the_wait_ends_before_the_thread_is_quiet(self):
        user = _user_ev("x")
        reply = {"seq": 5, "event_name": "message.assistant",
                 "payload": {"display_text": "hi", "status": "completed", "message_id": "m1"}}
        gw = MagicMock()
        gw.call_json.side_effect = lambda method, body=None: {
            "chat_events": [] if gw.call_json.call_count == 1 else [user, reply]}
        gw._open.return_value = 1
        args = cli.argparse.Namespace(text="x", file=None, thread=None, wait=1, download="out")
        results = []
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "save_resources", return_value=[]), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "SETTLE", 60), \
                patch.object(cli, "REPLY_QUIET", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertIn("download_note", results[0])
        self.assertEqual(results[0]["reply"]["seq"], 5)


class SendBaselineTest(unittest.TestCase):
    def test_failed_history_read_does_not_send(self):
        old_reply = {"seq": 9, "event_name": "message.assistant",
                     "payload": {"display_text": "old answer", "status": "completed"}}
        for error in (cli.GatewayError(503, "unavailable"), TimeoutError("history timeout")):
            with self.subTest(error=type(error).__name__):
                gw = MagicMock()
                gw.call_json.side_effect = [error, {"chat_events": [old_reply]}]
                args = cli.argparse.Namespace(text="new question", file=None, thread=None,
                                              wait=1, download=None)
                with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                        patch.object(cli, "connect", return_value=gw), \
                        patch.object(cli, "out") as out, self.assertRaises(type(error)):
                    cli.cmd_send(args)
                gw._open.assert_not_called()
                out.assert_not_called()
                gw.close.assert_called_once()

    def test_null_seq_in_history_defaults_baseline_to_zero(self):
        user = {"seq": 1, "event_name": "message.user",
                "payload": {"display_text": "hi", "message_id": "u1"}}
        reply = {"seq": 2, "event_name": "message.assistant",
                 "payload": {"display_text": "fresh answer", "status": "completed",
                              "message_id": "a1"}}
        gw = MagicMock()
        poll = {"chat_events": [user, reply]}
        gw.call_json.side_effect = [{"chat_events": [{"seq": None}]}, poll, poll, poll, poll]
        gw._open.return_value = 1
        results = []
        args = cli.argparse.Namespace(text="hi", file=None, thread=None, wait=5, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "REPLY_QUIET", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertEqual(results[0]["reply"]["text"], "fresh answer")
        self.assertTrue(results[0]["delivered"])


class SendDeliveryTest(unittest.TestCase):
    def test_wait_zero_polls_until_the_user_message_lands(self):
        user = {"seq": 2, "event_name": "message.user",
                "payload": {"display_text": "ping", "message_id": "u1"}}
        gw = MagicMock()
        gw.call_json.side_effect = [{"chat_events": []}, {"chat_events": [user]},
                                    {"chat_events": [user]}]
        gw._open.return_value = 11
        results = []
        args = cli.argparse.Namespace(text="ping", file=None, thread=None, wait=0, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "POLL", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertTrue(results[0]["delivered"])
        self.assertEqual(results[0]["user_message"]["text"], "ping")
        self.assertIn("delivered", results[0]["note"])

    def test_wait_zero_reports_undelivered(self):
        gw = MagicMock()
        gw.call_json.side_effect = lambda method, body=None: {"chat_events": []}
        gw._open.return_value = 11
        results = []
        args = cli.argparse.Namespace(text="ping", file=None, thread=None, wait=0, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "DELIVERY_WAIT", 0.05), \
                patch.object(cli, "out", side_effect=results.append):
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_send(args)
        self.assertEqual(cm.exception.code, 1)
        self.assertFalse(results[0]["delivered"])
        self.assertNotIn("user_message", results[0])
        self.assertIn("not in history", results[0]["note"])

    def test_reply_wait_can_finish_without_a_reply_but_with_delivery(self):
        user = {"seq": 2, "event_name": "message.user",
                "payload": {"display_text": "slow", "message_id": "u1"}}
        gw = MagicMock()
        from itertools import chain, repeat
        poll = {"chat_events": [user]}
        gw.call_json.side_effect = chain([{"chat_events": []}], repeat(poll))
        gw._open.return_value = 3
        results = []
        args = cli.argparse.Namespace(text="slow", file=None, thread=None, wait=0.05, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "REPLY_QUIET", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertTrue(results[0]["delivered"])
        self.assertNotIn("reply", results[0])
        self.assertIn("no assistant reply", results[0]["note"])

    def test_trailing_newline_in_file_matches_history_without_it(self):
        user = {"seq": 2, "event_name": "message.user",
                "payload": {"display_text": "body", "message_id": "u1"}}
        gw = MagicMock()
        gw.call_json.side_effect = [{"chat_events": []}, {"chat_events": [user]}, {"chat_events": [user]}]
        gw._open.return_value = 1
        results = []
        args = cli.argparse.Namespace(text=None, file=None, thread=None, wait=0, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "resolve_send_text", return_value="body\n"), \
                patch.object(cli, "POLL", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertTrue(results[0]["delivered"])

    def test_reports_duplicate_user_rows_in_history(self):
        u1 = {"seq": 2, "event_name": "message.user",
              "payload": {"display_text": "dup", "message_id": "u1"}}
        u2 = {"seq": 3, "event_name": "message.user",
              "payload": {"display_text": "dup", "message_id": "u2"}}
        gw = MagicMock()
        rows = [{"chat_events": []}, {"chat_events": [u1, u2]}, {"chat_events": [u1, u2]}]
        gw.call_json.side_effect = rows + rows
        gw._open.return_value = 1
        results = []
        args = cli.argparse.Namespace(text="dup", file=None, thread=None, wait=0, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "POLL", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertEqual(results[0]["delivered_count"], 2)

    def test_collects_multiple_assistant_replies_during_wait(self):
        user = _user_ev("ask")
        r1 = {"seq": 3, "event_name": "message.assistant",
              "payload": {"display_text": "one", "status": "completed", "message_id": "a1"}}
        r2 = {"seq": 4, "event_name": "message.assistant",
              "payload": {"display_text": "two", "status": "completed", "message_id": "a2"}}
        gw = MagicMock()
        poll = {"chat_events": [user, r1, r2]}
        gw.call_json.side_effect = [{"chat_events": []}, poll, poll, poll, poll]
        gw._open.return_value = 1
        results = []
        args = cli.argparse.Namespace(text="ask", file=None, thread=None, wait=5, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "REPLY_QUIET", 0.02), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertEqual(results[0]["reply"]["text"], "one")
        self.assertEqual([r["text"] for r in results[0]["replies"]], ["one", "two"])


class SendInputTest(unittest.TestCase):
    def test_read_message_from_file(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as fh:
            fh.write("line1\nline2\n")
            path = fh.name
        try:
            args = cli.argparse.Namespace(text=None, file=path)
            self.assertEqual(cli.resolve_send_text(args), "line1\nline2\n")
        finally:
            os.unlink(path)

    def test_file_and_positional_are_rejected(self):
        args = cli.argparse.Namespace(text="hi", file="/tmp/x")
        with patch.object(sys, "exit", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                cli.resolve_send_text(args)

    def test_stdin_is_used_when_there_is_no_argument(self):
        args = cli.argparse.Namespace(text=None, file=None)
        with patch.object(sys.stdin, "isatty", return_value=False), \
                patch.object(sys.stdin, "read", return_value="from pipe\n"):
            self.assertEqual(cli.resolve_send_text(args), "from pipe\n")

    def test_send_parser_accepts_leading_dash_after_double_dash(self):
        ap = cli.build_parser()
        args = ap.parse_args(["send", "--", "-fix the bug"])
        self.assertEqual(args.text, "-fix the bug")
        self.assertIsNone(args.file)

    def test_empty_file_is_rejected(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as fh:
            fh.write("   \n")
            path = fh.name
        try:
            args = cli.argparse.Namespace(text=None, file=path)
            with patch.object(sys, "exit", side_effect=SystemExit) as ex:
                with self.assertRaises(SystemExit):
                    cli.resolve_send_text(args)
                self.assertEqual(ex.call_args[0][0], 2)
        finally:
            os.unlink(path)

    def test_file_dash_reads_stdin(self):
        args = cli.argparse.Namespace(text=None, file="-")
        with patch.object(sys.stdin, "isatty", return_value=False), \
                patch.object(sys.stdin, "read", return_value="stdin body"):
            self.assertEqual(cli.resolve_send_text(args), "stdin body")

    def test_negative_wait_is_rejected_by_parser(self):
        ap = cli.build_parser()
        with self.assertRaises(SystemExit):
            ap.parse_args(["send", "hi", "--wait", "-1"])


class ReplyRelationTest(unittest.TestCase):
    def test_short_reply_to_suffix_counts_as_self_reference(self):
        p = {"message_id": "assistant-msg-9", "reply_to_message_id": "9"}
        target, self_ref = cli.reply_relation({"message_id": "assistant-msg-9"}, p)
        self.assertTrue(self_ref)
        self.assertIsNone(target)

    def test_is_reply_accepts_push_with_suffix_id(self):
        ev = {"seq": 10, "event_name": "message.assistant",
              "message_id": "assistant-msg-10",
              "payload": {"display_text": "push", "status": "completed",
                          "message_id": "assistant-msg-10", "reply_to_message_id": "10"}}
        self.assertFalse(cli.is_reply(ev, 5))


class HistoryCliTest(unittest.TestCase):
    def test_limit_zero_is_rejected(self):
        ap = cli.build_parser()
        with self.assertRaises(SystemExit):
            ap.parse_args(["history", "--limit", "0"])

    def test_before_seq_is_forwarded(self):
        gw = MagicMock()
        gw.call_json.return_value = {"chat_events": []}
        args = cli.argparse.Namespace(limit=5, thread=None, before_seq=42,
                                      raw=False, download=None)
        with patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "connect", return_value=gw), patch.object(cli, "out"):
            cli.cmd_history(args)
        gw.call_json.assert_called_with("chat.history", body={"limit": 5, "before_seq": 42})


class StartSessionTest(unittest.TestCase):
    def test_title_is_applied_with_a_rename(self):
        gw = MagicMock()
        gw.call_json.side_effect = [{"created": True, "session_id": "s1"}, {"updated": True}]
        res = cli.start_session(gw, "hot dog court")
        self.assertEqual(res["title"], "hot dog court")
        method, kwargs = gw.call_json.call_args_list[1][0][0], gw.call_json.call_args_list[1][1]
        self.assertEqual(method, "session.rename")
        self.assertEqual(kwargs["body"], {"session_id": "s1", "title": "hot dog court"})

    def test_failed_rename_still_reports_the_created_chat(self):
        gw = MagicMock()
        gw.call_json.side_effect = [{"created": True, "session_id": "s1"},
                                    cli.GatewayError(500, "boom")]
        with patch.object(sys, "stderr", io.StringIO()):
            res = cli.start_session(gw, "hot dog court")
        self.assertEqual(res["session_id"], "s1")
        self.assertNotIn("title", res)
        self.assertIn("boom", res["title_error"])

    def test_no_title_means_no_rename(self):
        gw = MagicMock()
        gw.call_json.return_value = {"created": True, "session_id": "s1"}
        cli.start_session(gw)
        self.assertEqual(gw.call_json.call_count, 1)


class InterruptTest(unittest.TestCase):
    def test_ctrl_c_exits_130_without_traceback(self):
        def interrupted(args):
            raise KeyboardInterrupt

        with patch.object(cli, "cmd_threads", interrupted), \
                patch.object(sys, "argv", ["muse-cli", "threads"]), \
                patch.dict(os.environ, {"MUSE_NO_UPDATE_CHECK": "1"}), \
                patch.object(sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as cm:
                cli.main()
        self.assertEqual(cm.exception.code, 130)
        self.assertNotIn("Traceback", err.getvalue())


class NewCommandsTest(unittest.TestCase):
    def run_cmd(self, fn, gw, **kw):
        results = []
        with patch.object(cli, "load_config", return_value={}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "out", side_effect=results.append):
            fn(cli.argparse.Namespace(**kw))
        return results[0] if results else None

    def test_voices_sends_filters_as_lists(self):
        gw = MagicMock()
        gw.call_json.return_value = {"total": 1, "voices": [
            {"id": "v1", "name": "Aria", "description": "Warm", "is_selected": True}]}
        res = self.run_cmd(cli.cmd_voices, gw, search="calm", gender="F", accent=None, tone="Warm",
                           limit=5, offset=10, raw=False)
        self.assertEqual(gw.call_json.call_args[1]["query"],
                         {"source": "library", "limit": 5, "offset": 10, "query": "calm",
                          "gender": ["F"], "tone": ["Warm"]})
        self.assertEqual(res["voices"], [{"id": "v1", "name": "Aria", "description": "Warm",
                                          "selected": True}])

    def test_task_run_fills_path_and_body(self):
        gw = MagicMock()
        gw.call_json.return_value = {"queued": True}
        self.run_cmd(cli.cmd_task_run, gw, id="heartbeat")
        gw.call_json.assert_called_once_with("tasks.run", path_params={"job_id": "heartbeat"},
                                             body={"job_id": "heartbeat"})

    def test_tasks_rows(self):
        gw = MagicMock()
        gw.call_json.return_value = {"schedules": [
            {"id": "t1", "title": "Watch", "mode": "task", "enabled": True,
             "schedule_key": "interval@6h", "next_run_at_utc": 0, "timezone": "UTC"}]}
        rows = self.run_cmd(cli.cmd_tasks, gw, raw=False)
        self.assertEqual(rows[0]["id"], "t1")
        self.assertIsNone(rows[0]["next_run"])

    def test_peers_disabled_skips_the_contact_list(self):
        gw = MagicMock()
        gw.call_json.return_value = {"supported": True, "availability": "disabled",
                                     "identity": {"muse_id": "muse1x"},
                                     "features": {"pairing": False, "peer_sidechats": True}}
        res = self.run_cmd(cli.cmd_peers, gw, limit=50, raw=False)
        self.assertEqual(gw.call_json.call_count, 1)
        self.assertEqual(res["features"], ["peer_sidechats"])
        self.assertIn("turned off", res["note"])

    def test_email_thread_formats_messages(self):
        gw = MagicMock()
        gw.call_json.return_value = {"messages": [{
            "id": "m1", "direction": "inbound", "header_from": "a@x.com", "header_from_name": "Al",
            "subject": "Hi", "text_body": "hello", "created_at": 1794168000000,
            "sender_authentication": {"verdict": "pass"},
            "attachments": [{"index": 0, "filename": "a.pdf", "mime_type": "application/pdf"}]}]}
        rows = self.run_cmd(cli.cmd_email_thread, gw, id="th1", raw=False)
        gw.call_json.assert_called_once_with("email.threads.get", path_params={"thread_id": "th1"})
        self.assertEqual(rows[0]["from"], "Al <a@x.com>")
        self.assertEqual(rows[0]["authentication"], "pass")
        self.assertEqual(rows[0]["attachments"][0]["filename"], "a.pdf")

    def test_email_attachment_is_saved_inside_the_directory(self):
        gw = MagicMock()
        gw.call_json.return_value = {"content_base64": "aGk=",
                                     "metadata": {"filename": "../../evil.sh", "mime_type": "text/plain"}}
        with tempfile.TemporaryDirectory() as tmp:
            res = self.run_cmd(cli.cmd_email_attachment, gw, message="m1", index=0,
                               output=tmp, force=False)
            self.assertEqual(res["file"], os.path.join(os.path.abspath(tmp), "evil.sh"))
            self.assertEqual(read(res["file"]), "hi")

    def test_export_name_from_content_disposition(self):
        self.assertEqual(cli._export_name({"content-disposition": 'attachment; filename="EYI Package.zip"'}),
                         "EYI Package.zip")
        self.assertEqual(cli._export_name({"content-disposition": "attachment; filename*=UTF-8''a%2Fb"}),
                         "b.zip")
        self.assertEqual(cli._export_name({}), "Agent Data.zip")

    def export(self, tmp, headers, body=b"PKdata", **kw):
        gw = MagicMock()

        def request_to(fh, method, timeout=None, on_progress=None):
            fh.write(body)
            return headers
        gw.request_to.side_effect = request_to
        args = dict(output=tmp + os.sep, force=False, timeout=None)
        args.update(kw)
        with patch.object(sys, "stderr", io.StringIO()):
            return self.run_cmd(cli.cmd_export_data, gw, **args)

    def test_export_data_saves_the_zip_under_the_server_name(self):
        headers = {"content-type": "application/zip", "content-length": "6",
                   "content-disposition": 'attachment; filename="Agent Data.zip"'}
        with tempfile.TemporaryDirectory() as tmp:
            res = self.export(tmp, headers)
            self.assertEqual(res, {"file": os.path.join(os.path.abspath(tmp), "Agent Data.zip"), "bytes": 6})
            again = self.export(tmp, headers)
            self.assertNotEqual(again["file"], res["file"])
            self.assertEqual(set(os.listdir(tmp)),
                             {"Agent Data.zip", os.path.basename(again["file"])})

    def test_export_data_rejects_a_truncated_or_non_zip_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            for headers in ({"content-type": "text/html"},
                            {"content-type": "application/zip", "content-length": "99"}):
                with self.assertRaises(cli.GatewayError):
                    self.export(tmp, headers)
            self.assertEqual(os.listdir(tmp), [])

    def test_export_data_refuses_to_overwrite_a_named_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "mine.zip")
            with open(dest, "w") as fh:
                fh.write("keep")
            with self.assertRaises(SystemExit):
                self.export(tmp, {"content-type": "application/zip"}, output=dest)
            self.assertEqual(read(dest), "keep")

    def test_goal_row_falls_back_to_summary(self):
        self.assertEqual(cli.goal_row({"goal_id": "g1", "title": "T", "status": "active",
                                       "summary": "From summary"})["subtitle"], "From summary")
        self.assertEqual(cli.goal_row({"id": "g1", "title": "T", "status": "active",
                                       "subtitle": "Sub", "summary": "Sum"})["subtitle"], "Sub")

    def test_task_pause_resume_and_delete(self):
        gw = MagicMock()
        gw.call_json.return_value = {"job_id": "t1", "enabled": False, "changed": True}
        self.run_cmd(cli.cmd_task_pause, gw, id="t1")
        gw.call_json.assert_called_with("tasks.pause", path_params={"job_id": "t1"})
        self.run_cmd(cli.cmd_task_resume, gw, id="t1")
        gw.call_json.assert_called_with("tasks.resume", path_params={"job_id": "t1"})
        self.run_cmd(cli.cmd_task_delete, gw, id="t1")
        gw.call_json.assert_called_with("tasks.delete", path_params={"job_id": "t1"})

    def test_search_and_delete_commands(self):
        gw = MagicMock()
        gw.call_json.return_value = {"has_more": True, "hits": [{
            "chat_event": {"seq": 9, "message_id": "m9", "role": "assistant", "session_id": "s1",
                           "is_thread": True, "display_text": "hello world", "occurred_at_ms": 0},
            "snippet": "hello",
        }]}
        res = self.run_cmd(cli.cmd_search, gw, query="hello", thread="s1", limit=5, raw=False)
        gw.call_json.assert_called_with("chat.search", query={"query": "hello", "limit": 5, "session_id": "s1"})
        self.assertTrue(res["has_more"])
        self.assertEqual(res["hits"][0]["message_id"], "m9")
        self.assertEqual(res["hits"][0]["text"], "hello world")

        gw.reset_mock()
        gw.call_json.return_value = {"ok": True}
        self.run_cmd(cli.cmd_delete_message, gw, message_id="m1", thread="s1")
        gw.call_json.assert_called_with("chat.delete_message", body={"message_id": "m1", "session_id": "s1"})
        self.run_cmd(cli.cmd_delete_turn, gw, message_id="m2", thread=None)
        gw.call_json.assert_called_with("chat.delete_turn", body={"message_id": "m2"})

    def test_activity_and_goal_actions(self):
        gw = MagicMock()
        gw.call_json.return_value = {"days": [{
            "date": "2026-12-03",
            "activities": [{"timestamp": "2026-12-03T17:00:00Z", "type": "file_updated",
                            "title": "Updated: \u20681\u2069 file", "status": "success", "message_id": "m1"}],
        }]}
        rows = self.run_cmd(cli.cmd_activity, gw, limit=10, raw=False)
        self.assertEqual(rows[0]["title"], "Updated: 1 file")

        gw.reset_mock()
        gw.call_json.return_value = {"actions": [], "goal_action_count": 0}
        self.run_cmd(cli.cmd_goal_actions, gw, id="goal_1", limit=25)
        gw.call_json.assert_called_with("activity.goal_actions", path_params={"goal_id": "goal_1"},
                                        query={"limit": 25})

    def test_connectors_commands(self):
        gw = MagicMock()
        gw.call_json.return_value = {"connectors": [
            {"id": "github", "name": "GitHub", "state": "connected", "needs_reauth": False,
             "supports_multiple_accounts": True, "is_custom": False, "description": "Code hosting"},
            {"id": "asana", "name": "Asana", "state": "disconnected", "needs_reauth": False,
             "supports_multiple_accounts": False, "is_custom": False, "description": "Tasks"},
        ]}
        rows = self.run_cmd(cli.cmd_connectors, gw, connected=True, search="git", raw=False)
        self.assertEqual([r["id"] for r in rows], ["github"])

        gw.reset_mock()
        gw.call_json.side_effect = [
            {"id": "github", "name": "GitHub", "state": "connected", "supports_multiple_accounts": True,
             "management_kind": "auth"},
            {"accounts": [{"account_id": "a1", "display_name": "octo"}]},
        ]
        detail = self.run_cmd(cli.cmd_connector, gw, id="github", raw=False)
        self.assertEqual(detail["accounts"][0]["account_id"], "a1")

        gw.reset_mock()
        gw.call_json.side_effect = None
        gw.call_json.return_value = {"connector_id": "github", "sources": []}
        self.run_cmd(cli.cmd_connector_webhooks, gw, id="github", account="a1")
        gw.call_json.assert_called_with("connectors.webhooks", path_params={"id": "github"},
                                        query={"account_id": "a1"})

        self.run_cmd(cli.cmd_connector_reconnect, gw, id="github", account=None, thread="s1")
        gw.call_json.assert_called_with("connectors.reconnect", path_params={"id": "github"},
                                        body={"session_id": "s1"})
        self.run_cmd(cli.cmd_connector_reconnect, gw, id="github", account="a1", thread=None)
        gw.call_json.assert_called_with("connectors.accounts_reconnect",
                                        path_params={"id": "github", "account_id": "a1"}, body={})

    def test_spaces_and_space_templates(self):
        gw = MagicMock()
        uid = "cefd302d-616d-4836-b5f3-a91338a0a7e7"
        gw.call_json.return_value = {"spaces": [{
            "slug": "flights", "space_id": uid, "name": "Flights", "runtime": "static",
            "construction_status": "succeeded", "is_shared": False,
            "is_current_build_published": False, "updated_at_ms": 0,
        }]}
        rows = self.run_cmd(cli.cmd_spaces, gw, raw=False)
        self.assertEqual(rows[0]["slug"], "flights")

        gw.reset_mock()
        gw.call_json.return_value = {"slug": "flights", "name": "Trips"}
        self.run_cmd(cli.cmd_space_rename, gw, slug="flights", name="Trips")
        gw.call_json.assert_called_with("spaces.rename", body={"slug": "flights", "name": "Trips"})

        # Resolve slug -> space_id and send only side_chat_id in PUT body.
        gw.reset_mock()
        gw.call_json.side_effect = [
            {"spaces": [{"slug": "flights", "space_id": uid}]},
            {"ok": True},
        ]
        self.run_cmd(cli.cmd_space_side_chat, gw, space="flights", set="sess-1", clear=False)
        gw.call_json.assert_called_with("spaces.side_chat.set", path_params={"space_id": uid},
                                        body={"side_chat_id": "sess-1"})

        gw.reset_mock()
        gw.call_json.side_effect = None
        gw.call_json.return_value = {"ok": True}
        self.run_cmd(cli.cmd_space_side_chat, gw, space=uid, set=None, clear=True)
        gw.call_json.assert_called_with("spaces.side_chat.set", path_params={"space_id": uid},
                                        body={"side_chat_id": None})

        self.run_cmd(cli.cmd_space_side_chat, gw, space=uid, set=None, clear=False)
        gw.call_json.assert_called_with("spaces.side_chat.get", path_params={"space_id": uid})

        self.run_cmd(cli.cmd_space_share, gw, slug="flights", settings=False, review=True)
        gw.call_json.assert_called_with("spaces.share.review", path_params={"slug": "flights"})

        with tempfile.TemporaryDirectory() as tmp:
            gw.request.return_value = b"<html>ok</html>"
            res = self.run_cmd(cli.cmd_space_export, gw, slug="flights", output=tmp, force=False)
            self.assertEqual(res["bytes"], 15)
            self.assertEqual(read(res["file"]), "<html>ok</html>")

        # Space templates (PR 27)
        gw.reset_mock()
        gw.call_json.return_value = {"status": "started"}
        self.run_cmd(cli.cmd_space_template, gw, op="publish", slug="flights",
                     confirmation_token="tok", body='{"category":"travel"}')
        gw.call_json.assert_called_with("spaces.share.template.publish",
                                        path_params={"slug": "flights"},
                                        body={"category": "travel", "confirmation_token": "tok"})
        self.run_cmd(cli.cmd_space_template, gw, op="withdraw", slug="flights")
        gw.call_json.assert_called_with("spaces.share.template.withdraw",
                                        path_params={"slug": "flights"})
        self.run_cmd(cli.cmd_space_template, gw, op="tables", slug="flights", timeout=None)
        gw.call_json.assert_called_with("spaces.share.template.tables",
                                        path_params={"slug": "flights"}, body={}, timeout=None)
        self.run_cmd(cli.cmd_space_template, gw, op="card", link="https://muse.ai/t/1")
        gw.call_json.assert_called_with("spaces.templates.card",
                                        body={"link": "https://muse.ai/t/1"})

    def test_peers_nodes_travelers_avatar_and_raw_query_output(self):
        gw = MagicMock()
        gw.call_json.return_value = {"ok": True}
        self.run_cmd(cli.cmd_peers_suggestions, gw, purpose="share", search=None)
        gw.call_json.assert_called_with("peers.suggestions", query={"purpose": "share"})
        self.run_cmd(cli.cmd_peers_suggestions, gw, purpose=None, search="ada")
        gw.call_json.assert_called_with("peers.suggestions.search",
                                        body={"query": "ada", "purpose": "add_connection"})
        self.run_cmd(cli.cmd_peers_inbox, gw)
        gw.call_json.assert_called_with("peers.inbox.list")
        self.run_cmd(cli.cmd_peers_accept, gw, delivery_id="d1")
        gw.call_json.assert_called_with("peers.inbox.acceptById", path_params={"delivery_id": "d1"})
        self.run_cmd(cli.cmd_peers_connect, gw, connection_id="c1")
        gw.call_json.assert_called_with("peers.connections.connect", path_params={"connection_id": "c1"})
        self.run_cmd(cli.cmd_peers_confirm, gw, id="rg1")
        gw.call_json.assert_called_with("peers.requests.confirm",
                                        path_params={"relationship_generation_id": "rg1"})
        self.run_cmd(cli.cmd_peers_invite_link, gw, invite_id="inv1")
        gw.call_json.assert_called_with("peers.invites.link", path_params={"invite_id": "inv1"})

        gw.call_json.return_value = {"nodes": [{"node_id": "n1", "display_name": "Mac",
                                                "platform": "macos", "online": False,
                                                "capabilities": {"can_rename": True}}]}
        nodes = self.run_cmd(cli.cmd_nodes, gw, raw=False)
        self.assertEqual(nodes[0]["name"], "Mac")
        self.assertTrue(nodes[0]["can_rename"])
        self.run_cmd(cli.cmd_node_rename, gw, id="n1", name="Work Mac")
        gw.call_json.assert_called_with("node.rename", body={"node_id": "n1", "name": "Work Mac"})
        self.run_cmd(cli.cmd_travelers, gw)
        gw.call_json.assert_called_with("travelers.list")
        self.run_cmd(cli.cmd_avatar, gw, videos=True)
        gw.call_json.assert_called_with("avatar.videos")

        with tempfile.TemporaryDirectory() as tmp:
            out_file = os.path.join(tmp, "icon.bin")
            sibling_part = out_file + ".part"
            with open(sibling_part, "wb") as fh:
                fh.write(b"KEEP")
            gw.request.return_value = b"PNGDATA"
            res = self.run_cmd(cli.cmd_raw, gw, method="chat.search", body=None, param=[],
                               query=["query=hi", "limit=2"], output=out_file, timeout=None)
            gw.request.assert_called_with("chat.search", path_params=None, body=None,
                                          query={"query": "hi", "limit": "2"}, timeout=None)
            self.assertEqual(res["bytes"], 7)
            with open(out_file, "rb") as fh:
                self.assertEqual(fh.read(), b"PNGDATA")
            with open(sibling_part, "rb") as fh:
                self.assertEqual(fh.read(), b"KEEP")

            html_file = os.path.join(tmp, "s1.html")
            html_part = html_file + ".part"
            with open(html_part, "wb") as fh:
                fh.write(b"KEEP_HTML_PART")
            gw.request.return_value = b"<html>ok</html>"
            exp = self.run_cmd(cli.cmd_space_export, gw, slug="s1", output=html_file, force=False)
            self.assertEqual(exp["bytes"], 15)
            with open(html_file, "rb") as fh:
                self.assertEqual(fh.read(), b"<html>ok</html>")
            with open(html_part, "rb") as fh:
                self.assertEqual(fh.read(), b"KEEP_HTML_PART")

class BuildParserTest(unittest.TestCase):
    def test_build_parser_registers_all_commands(self):
        ap = cli.build_parser()
        sub_actions = [a for a in ap._actions if a.dest == "cmd"]
        self.assertTrue(sub_actions)
        choices = sub_actions[0].choices
        expected = {"auth", "chat", "status", "threads", "history", "send", "files",
                    "download", "watch", "search", "delete-message", "delete-turn",
                    "activity", "feed", "goals", "goal-actions", "ideas", "unread", "raw",
                    "tasks", "task-runs", "task-run", "task-pause", "task-resume", "task-delete",
                    "connectors", "connector", "connector-webhooks", "connector-reconnect",
                    "spaces", "space-rename", "space-side-chat", "space-share", "space-export",
                    "space-template", "voices", "voice", "email", "email-thread",
                    "email-message", "email-attachment", "peers", "peers-suggestions",
                    "peers-inbox", "peers-accept", "peers-connect", "peers-confirm",
                    "peers-invite-link", "nodes", "node-rename", "travelers", "avatar",
                    "export-data"}
        self.assertTrue(expected.issubset(set(choices.keys())))


if __name__ == "__main__":
    unittest.main()
