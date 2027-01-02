import base64
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from curl_cffi import CurlError
from curl_cffi.requests.exceptions import RequestException, Timeout
from curl_cffi.requests.websockets import WebSocketError, WebSocketTimeout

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


    def test_characters_windows_refuses(self):
        self.assertEqual(cli._local_name("sandbox://workspace/10%3A30 a%5Cb%3F.txt", "out"),
                         os.path.join("out", "b_.txt" if os.name == "nt" else "10_30 a_b_.txt"))


class ConfigTest(unittest.TestCase):
    def load(self, data):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            if data is not None:
                with open(path, "wb") as fh:
                    fh.write(data)
            with patch.object(cli, "CONFIG_FILE", path):
                cfg = cli.load_config()
                self.assertEqual(cli.load_config(), cfg)
                return cfg

    def test_first_start_saves_a_node_id(self):
        self.assertTrue(self.load(None)["node_id"])

    def test_a_byte_order_mark_is_fine(self):
        self.assertEqual(self.load(b'\xef\xbb\xbf{"node_id": "n"}')["node_id"], "n")

    def test_a_damaged_file_is_named(self):
        for data in (b"", b'{"node_id": ', b"[]", b"\xff\xfe{"):
            with self.assertRaisesRegex(cli.AuthError, "config.json is damaged"):
                self.load(data)


class SaveResourcesTest(unittest.TestCase):
    def save(self, tmp, *resources, data=None, **kw):
        gw = MagicMock()
        gw.download_file.side_effect = lambda r: (data or {}).get(r["path"], r["path"].encode())
        return cli.save_resources(gw, list(resources), tmp, **kw)

    def test_two_files_with_one_name_are_both_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = {"path": "sandbox://workspace/a/r.txt"}, {"path": "sandbox://workspace/b/r.txt"}
            rows = self.save(tmp, a, b, overwrite=True)
            self.assertEqual([os.path.basename(r["file"]) for r in rows], ["r.txt", "r (2).txt"])
            self.assertEqual(read(rows[1]["file"]), b["path"])
            # A second run finds both and writes nothing.
            self.assertEqual([r.get("skipped") for r in self.save(tmp, a, b)], ["exists", "exists"])
            self.assertEqual(sorted(os.listdir(tmp)), ["r (2).txt", "r.txt"])

    def test_an_older_file_of_another_size_is_not_taken_for_this_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "r.txt"), "w") as fh:
                fh.write("mine")
            r = {"path": "sandbox://workspace/r.txt", "byte_len": 5}
            row, = self.save(tmp, r, data={r["path"]: b"newer"})
            self.assertEqual(os.path.basename(row["file"]), "r (2).txt")
            self.assertEqual(read(os.path.join(tmp, "r.txt")), "mine")
            self.assertEqual(self.save(tmp, r, data={r["path"]: b"newer"})[0].get("skipped"), "exists")

    def test_a_file_of_the_same_size_is_compared(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "report.txt"), "w") as fh:
                fh.write("old")
            r = {"path": "sandbox://workspace/report.txt", "byte_len": 3}
            row, = self.save(tmp, r, data={r["path"]: b"new"})
            self.assertNotIn("skipped", row)
            self.assertEqual(os.path.basename(row["file"]), "report (2).txt")
            self.assertEqual(read(row["file"]), "new")
            self.assertEqual(read(os.path.join(tmp, "report.txt")), "old")

    def test_the_identical_file_is_not_saved_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = {"path": "sandbox://workspace/report.txt"}
            for size in ({}, {"byte_len": 3}):
                self.save(tmp, r, data={r["path"]: b"old"})
                self.save(tmp, r, data={r["path"]: b"new"})
                row, = self.save(tmp, {**r, **size}, data={r["path"]: b"new"})
                self.assertEqual((row["skipped"], os.path.basename(row["file"])), ("exists", "report (2).txt"))
                self.assertEqual(sorted(os.listdir(tmp)), ["report (2).txt", "report.txt"])

    def test_a_file_that_cannot_be_read_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "r.txt"), "w") as fh:
                fh.write("old")
            r = {"path": "sandbox://workspace/r.txt"}
            with patch("builtins.open", side_effect=PermissionError("locked")):
                row, = self.save(tmp, r, data={r["path"]: b"new"})
            self.assertEqual(row.get("file"), os.path.abspath(os.path.join(tmp, "r (2).txt")))
            self.assertEqual(read(os.path.join(tmp, "r.txt")), "old")

    def test_a_folder_with_the_name_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mkdir(os.path.join(tmp, "r.txt"))
            row, = self.save(tmp, {"path": "sandbox://workspace/r.txt"})
            self.assertEqual(os.path.basename(row["file"]), "r (2).txt")

    def test_a_lost_connection_keeps_the_rest_of_the_batch(self):
        url = "wss://hatch.example/v1/noise?auth_token=secret"
        errors = [(CurlError(f"Failed: {url}", 56), "recv error (curl error 56)"),
                  (WebSocketError(f"Closed: {url}", 1006), "connection lost"),
                  (Timeout(f"Slow: {url}", 28), "timed out"),
                  (TimeoutError("gateway response timed out"), "gateway response timed out")]
        for error, message in errors:
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as tmp:
                gw = MagicMock()
                gw.download_file.side_effect = [b"one", error, b"three"]
                rows = cli.save_resources(gw, [{"path": f"sandbox://workspace/{n}.txt"} for n in "abc"], tmp)
                self.assertEqual([r.get("error") for r in rows], [None, message, None])
                self.assertNotIn("file", rows[1])
                self.assertEqual(sorted(os.listdir(tmp)), ["a.txt", "c.txt"])

    def test_an_unrelated_part_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            kept = {"report.txt": "old", "report (2).txt.part": "unrelated"}
            for name, text in kept.items():
                with open(os.path.join(tmp, name), "w") as fh:
                    fh.write(text)
            r = {"path": "sandbox://workspace/report.txt"}
            row, = self.save(tmp, r, data={r["path"]: b"new"})
            self.assertEqual(row["file"], os.path.abspath(os.path.join(tmp, "report (2).txt")))
            self.assertEqual({name: read(os.path.join(tmp, name)) for name in os.listdir(tmp)},
                             {**kept, "report (2).txt": "new"})

    def test_a_name_taken_by_another_command_meanwhile_is_not_overwritten(self):
        write = cli._write_atomic

        def late(dest, data, **kw):
            if not os.path.exists(dest) and not dest.endswith("(2).txt"):
                write(dest, b"theirs")
            write(dest, data, **kw)
        r = {"path": "sandbox://workspace/r.txt"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "_write_atomic", late):
            row, = self.save(tmp, r, data={r["path"]: b"mine"})
            self.assertEqual({name: read(os.path.join(tmp, name)) for name in os.listdir(tmp)},
                             {"r.txt": "theirs", "r (2).txt": "mine"})
            self.assertEqual(os.path.basename(row["file"]), "r (2).txt")

    def test_a_failed_write_is_a_row_and_leaves_nothing_behind(self):
        r = {"path": "sandbox://workspace/r.txt"}
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite), tempfile.TemporaryDirectory() as tmp:
                with open(os.path.join(tmp, "r.txt"), "w") as fh:
                    fh.write("old")
                with patch.object(cli.os, "replace", side_effect=OSError("No space left on device")):
                    rows = self.save(tmp, r, overwrite=overwrite)
                self.assertEqual(rows, [{**r, "error": "No space left on device"}])
                self.assertEqual(os.listdir(tmp), ["r.txt"])
                self.assertEqual(read(os.path.join(tmp, "r.txt")), "old")


class MainTest(unittest.TestCase):
    def main(self, fn):
        err = io.StringIO()
        args = cli.argparse.Namespace(cmd="x", fn=fn)
        with patch.object(cli, "build_parser") as parser, patch.object(cli, "start_update_check", return_value=None), \
                patch("sys.stderr", err), self.assertRaises(SystemExit) as stop:
            parser.return_value.parse_args.return_value = args
            cli.main([])
        return stop.exception.code, err.getvalue()

    def test_network_errors_have_no_traceback(self):
        def fail(error):
            def fn(_args):
                raise error
            return fn
        url = "wss://hatch.example/v1/noise?auth_token=secret"
        lost = (3, "network error: connection lost\n")
        for error, result in (
                (RequestException(url, 6), (3, "network error: couldnt resolve host (curl error 6)\n")),
                (CurlError(url, 56), (3, "network error: recv error (curl error 56)\n")),
                (CurlError(url), lost),
                (WebSocketError(url, 1006), lost),
                (Timeout(url), (4, "timeout: timed out\n")),
                (WebSocketTimeout(url), (4, "timeout: timed out\n")),
                (CurlError(url, 28), (4, "timeout: timed out\n"))):
            with self.subTest(error=repr(error)):
                self.assertEqual(self.main(fail(error)), result)

    def test_piped_output_is_utf8(self):
        code = ("import sys; from muse_cli import cli; cli._utf8_pipes(); "
                "cli.out(['\\U0001f30d', '\\ud83d'])")
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env)
        self.assertEqual(r.stderr, b"")
        self.assertEqual(cli.json.loads(r.stdout.decode("utf-8")), ["\U0001f30d", "\ud83d"])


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

    def test_a_full_disk_keeps_the_saved_login(self):
        jar = [{"name": "hatch_sess", "value": "new", "domain": ".muse.ai"}]
        with tempfile.TemporaryDirectory() as tmp:
            cookies, args = self.export(tmp, "auto", [(jar, "chrome (Default)")])
            with open(cookies, "w") as fh:
                fh.write("hatch_sess=keep")
            with patch.object(cli, "_write_atomic", side_effect=OSError("disk full")), \
                    self.assertRaises(OSError):
                cli.cmd_auth_export(args)
            self.assertEqual(read(cookies), "hatch_sess=keep")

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

    def test_too_many_connections_does_not_connect_again(self):
        self.connect(MagicMock())
        gateway = MagicMock(side_effect=cli.GatewayError(429, "slow down"))
        with self.assertRaises(cli.GatewayError):
            self.connect(gateway)
        gateway.assert_called_once()
        self.assertEqual(len(self.fetches), 3)
        self.assertTrue(os.path.exists(cli.TOKENS_FILE))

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


class SendAttachmentTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        self.parser = cli.build_parser()
        self.gw = MagicMock()
        self.gw.call_json.return_value = {"chat_events": []}
        self.connect = MagicMock(return_value=self.gw)

    def write(self, name, data):
        path = os.path.join(self.folder, name)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def send(self, *flags):
        args = self.parser.parse_args(["send", "text", "--wait", "0", *flags])
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", self.connect), patch.object(cli, "out"):
            args.fn(args)

    def test_multiple_attachments_precede_text_in_the_selected_thread(self):
        image = self.write("foo.png", b"\x89PNG")
        archive = self.write("foo.zip", b"PK\x03\x04")
        self.send("--thread", "s1", "--attach", image, "--attach", archive)
        self.gw.call_json.assert_called_once_with("chat.history", body={"limit": 1, "session_id": "s1"})
        self.gw._open.assert_called_once_with("chat.stream", body={
            "node_id": "n", "capabilities": {}, "session_id": "s1",
            "items": [{"type": "image", "mime_type": "image/png", "filename": "foo.png",
                       "data_base64": "iVBORw=="},
                      {"type": "file", "mime_type": "application/zip", "filename": "foo.zip",
                       "data_base64": "UEsDBA=="},
                      {"type": "text", "text": "text"}]})

    def test_plain_text_is_unchanged_and_required(self):
        self.send()
        self.gw._open.assert_called_once_with("chat.stream", body={
            "node_id": "n", "capabilities": {}, "items": [{"type": "text", "text": "text"}]})
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as stop:
            self.parser.parse_args(["send", "--attach", "foo.png"])
        self.assertEqual(stop.exception.code, 2)

    def test_combined_limit_is_inclusive_and_untyped_files_are_binary(self):
        a, b = self.write("one", b"\x00\xff"), self.write("two", b"123")
        with patch.object(cli, "MAX_ATTACH_BYTES", 5):
            self.send("--attach", a, "--attach", b)
        items = self.gw._open.call_args.kwargs["body"]["items"]
        self.assertEqual(items[0], {"type": "file", "mime_type": "application/octet-stream",
                                    "filename": "one", "data_base64": "AP8="})
        self.assertEqual(len(items), 3)

    def test_bad_attachment_or_excess_total_fails_before_connect(self):
        a = self.write("one", b"123")
        for path in (os.path.join(self.folder, "missing"), self.folder,
                     self.write("empty", b""), self.write("two", b"456")):
            with self.subTest(path=path), patch.object(cli, "MAX_ATTACH_BYTES", 5), self.assertRaises(OSError):
                self.send("--attach", a, "--attach", path)
        self.connect.assert_not_called()

    def test_file_growing_after_stat_is_not_sent_partially(self):
        path = self.write("data", b"1")
        with patch("builtins.open", return_value=io.BytesIO(b"12")), self.assertRaises(OSError):
            self.send("--attach", path)
        self.connect.assert_not_called()

    def test_download_only_saves_the_reply(self):
        path = self.write("chart.png", b"png")
        args = self.parser.parse_args(["send", "review", "--attach", path, "--download", "out"])
        upload = {"seq": 1, "event_name": "message.user",
                  "resources": [{"path": "sandbox://workspace/chart.png"}]}
        reply = {"seq": 2, "event_name": "message.assistant",
                 "payload": {"status": "completed", "display_text": "Done"},
                 "resources": [{"path": "sandbox://workspace/review.txt"}]}
        history = {"chat_events": [upload, reply]}
        self.gw.call_json.side_effect = [{"chat_events": []}, history, history]
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", self.connect), patch.object(cli, "out"), \
                patch.object(cli, "SETTLE", 0), patch.object(cli, "save_resources") as save:
            args.fn(args)
        save.assert_called_once_with(self.gw, [{"path": "sandbox://workspace/review.txt",
                                               "kind": "resource"}], "out")


class SendDownloadTest(unittest.TestCase):
    def test_waits_for_media_that_lands_after_the_text_reply(self):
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
                return {"chat_events": [reply] if n < 5 else [reply, image]}

            def _open(self, method, body=None):
                return 1

            def close(self):
                pass

        saved = []
        args = cli.argparse.Namespace(text="x", thread=None, wait=30, download="out")
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=FakeGateway()), \
                patch.object(cli, "save_resources",
                             side_effect=lambda gw, res, d: saved.extend(res) or []), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "SETTLE", 0.2), \
                patch.object(cli, "out"):
            cli.cmd_send(args)
        self.assertEqual([r["path"] for r in saved], ["sandbox://workspace/dog.webp"])

    def test_notes_when_the_wait_ends_before_the_thread_is_quiet(self):
        reply = {"seq": 5, "event_name": "message.assistant",
                 "payload": {"display_text": "hi", "status": "completed", "message_id": "m1"}}
        gw = MagicMock()
        gw.call_json.side_effect = lambda method, body=None: {
            "chat_events": [] if gw.call_json.call_count == 1 else [reply]}
        gw._open.return_value = 1
        args = cli.argparse.Namespace(text="x", thread=None, wait=1, download="out")
        results = []
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "save_resources", return_value=[]), \
                patch.object(cli, "POLL", 0.02), patch.object(cli, "SETTLE", 60), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertIn("download_note", results[0])
        self.assertEqual(results[0]["reply"]["seq"], 5)


class SendReplyTest(unittest.TestCase):
    def event(self, seq, text, kind):
        return {"seq": seq, "event_name": "message.assistant",
                "payload": {"display_text": text, "status": "completed",
                            "metadata": {"message_kind": kind}}}

    def send(self, *connections):
        results = []
        args = cli.argparse.Namespace(text="x", thread=None, wait=5, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", side_effect=connections), \
                patch.object(cli, "POLL", 0.01), patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        return results[0]

    def test_commentary_is_not_the_reply(self):
        early, late = self.event(5, "Let me look", "commentary"), self.event(6, "Done", "message")
        gw = MagicMock()
        gw.call_json.side_effect = [{"chat_events": e} for e in ([], [early], [early, late])]
        self.assertEqual(self.send(gw)["reply"]["text"], "Done")

    def test_a_reply_whose_product_links_are_not_filled_in_yet_is_not_the_reply(self):
        raw, done = self.event(5, "product is $10", "message"), self.event(5, "[Chair](https://x.test) is $10", "message")
        raw["payload"]["display_text_ready"], done["payload"]["display_text_ready"] = False, True
        gw = MagicMock()
        gw.call_json.side_effect = [{"chat_events": e} for e in ([], [raw], [done])]
        self.assertEqual(self.send(gw)["reply"]["text"], "[Chair](https://x.test) is $10")

    def test_a_connection_lost_after_sending_is_replaced_and_nothing_is_sent_again(self):
        dead, fresh = MagicMock(), MagicMock()
        dead.call_json.side_effect = [{"chat_events": []}, ConnectionError("closed"), ConnectionError("closed")]
        fresh.call_json.return_value = {"chat_events": [self.event(6, "Done", "message")]}
        # The first try to reconnect fails too: the network is still down.
        self.assertEqual(self.send(dead, ConnectionError("offline"), fresh)["reply"]["text"], "Done")
        dead._open.assert_called_once()
        fresh._open.assert_not_called()

    def test_a_login_lost_after_sending_still_says_the_message_was_sent(self):
        gw, results = MagicMock(), []
        gw._open.return_value = 7
        gw.call_json.side_effect = [{"chat_events": []}, ConnectionError("closed")]
        args = cli.argparse.Namespace(text="x", thread=None, wait=5, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", side_effect=[gw, cli.AuthError("401")]), \
                patch.object(cli, "POLL", 0.01), patch.object(cli, "out", side_effect=results.append), \
                self.assertRaises(cli.AuthError):
            cli.cmd_send(args)
        self.assertEqual(len(results), 1)
        self.assertIs(results[0]["sent"], True)
        self.assertIn("history", results[0]["note"])
        gw._open.assert_called_once()

    def test_a_login_lost_after_a_side_chat_send_points_back_at_that_chat(self):
        gw, results = MagicMock(), []
        gw._open.return_value = 7
        gw.call_json.side_effect = [{"chat_events": []}, ConnectionError("closed")]
        args = cli.argparse.Namespace(text="x", thread="side42", wait=5, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", side_effect=[gw, cli.AuthError("401")]), \
                patch.object(cli, "POLL", 0.01), patch.object(cli, "out", side_effect=results.append), \
                self.assertRaises(cli.AuthError):
            cli.cmd_send(args)
        self.assertEqual(len(results), 1)
        self.assertIs(results[0]["sent"], True)
        self.assertIn("muse-cli history --thread side42", results[0]["note"])
        gw._open.assert_called_once()


class SendBaselineTest(unittest.TestCase):
    def test_failed_history_read_does_not_send(self):
        old_reply = {"seq": 9, "event_name": "message.assistant",
                     "payload": {"display_text": "old answer", "status": "completed"}}
        for error in (cli.GatewayError(503, "unavailable"), TimeoutError("history timeout")):
            with self.subTest(error=type(error).__name__):
                gw = MagicMock()
                gw.call_json.side_effect = [error, {"chat_events": [old_reply]}]
                args = cli.argparse.Namespace(text="new question", thread=None, wait=1,
                                              download=None)
                with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                        patch.object(cli, "connect", return_value=gw), \
                        patch.object(cli, "out") as out, self.assertRaises(type(error)):
                    cli.cmd_send(args)
                gw._open.assert_not_called()
                out.assert_not_called()
                gw.close.assert_called_once()

    def test_null_seq_in_history_defaults_baseline_to_zero(self):
        reply = {"seq": 1, "event_name": "message.assistant",
                 "payload": {"display_text": "fresh answer", "status": "completed"}}
        gw = MagicMock()
        gw.call_json.side_effect = [{"chat_events": [{"seq": None}]}, {"chat_events": [reply]}]
        gw._open.return_value = 1
        results = []
        args = cli.argparse.Namespace(text="hi", thread=None, wait=5, download=None)
        with patch.object(cli, "load_config", return_value={"node_id": "n"}), \
                patch.object(cli, "connect", return_value=gw), \
                patch.object(cli, "out", side_effect=results.append):
            cli.cmd_send(args)
        self.assertEqual(results[0]["reply"]["text"], "fresh answer")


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

    def test_another_email_attachment_with_the_same_name_is_kept_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            names = []
            for content in (b"old", b"new", b"new"):
                gw = MagicMock()
                gw.call_json.return_value = {"content_base64": base64.b64encode(content).decode(),
                                             "metadata": {"filename": "invoice.pdf"}}
                res = self.run_cmd(cli.cmd_email_attachment, gw, message="m1", index=0, output=tmp, force=False)
                names.append((os.path.basename(res["file"]), res.get("skipped")))
            self.assertEqual(names, [("invoice.pdf", None), ("invoice (2).pdf", None), ("invoice (2).pdf", "exists")])
            self.assertEqual(read(os.path.join(tmp, "invoice.pdf")), "old")

    def test_a_failed_email_attachment_leaves_no_file_behind(self):
        gw = MagicMock()
        gw.call_json.return_value = {"content_base64": "aGk=", "metadata": {"filename": "a.txt"}}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cli.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                self.run_cmd(cli.cmd_email_attachment, gw, message="m1", index=0, output=tmp, force=False)
            self.assertEqual(os.listdir(tmp), [])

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

    def test_two_exports_at_once_are_both_kept(self):
        headers = {"content-type": "application/zip", "content-length": "6"}
        others = []
        gw = MagicMock()

        def request_to(fh, method, timeout=None, on_progress=None):
            fh.write(b"PK")
            others.extend(self.export(tmp, headers, body=b"PKthem")["file"] for _ in range(2))
            fh.write(b"mine")
            return headers
        gw.request_to.side_effect = request_to
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, "stderr", io.StringIO()), \
                patch.object(cli.time, "strftime", return_value="20261224-120000"):
            res = self.run_cmd(cli.cmd_export_data, gw, output=tmp + os.sep, force=False, timeout=None)
            self.assertEqual({name: read(os.path.join(tmp, name)) for name in os.listdir(tmp)},
                             {"Agent Data.zip": "PKthem", "Agent Data 20261224-120000.zip": "PKthem",
                              "Agent Data 20261224-120000 (2).zip": "PKmine"})
            self.assertEqual(os.path.basename(res["file"]), "Agent Data 20261224-120000 (2).zip")

    def test_an_export_that_cannot_be_moved_leaves_nothing_behind(self):
        for force in (False, True):
            with self.subTest(force=force), tempfile.TemporaryDirectory() as tmp:
                with patch.object(cli.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                    self.export(tmp, {"content-type": "application/zip"}, force=force)
                self.assertEqual(os.listdir(tmp), [])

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
            gw.request.side_effect = lambda *a, **kw: open(html_file, "x").close() or b"mine"
            with self.assertRaises(FileExistsError):  # another command saved it meanwhile
                self.run_cmd(cli.cmd_space_export, gw, slug="s1", output=html_file, force=False)
            os.remove(html_file)
            gw.request.side_effect = None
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
        expected = {"auth", "chat", "acp", "status", "threads", "history", "send", "files",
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
