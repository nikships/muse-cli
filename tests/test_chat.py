import io
import unittest
from unittest.mock import MagicMock, patch

from muse_cli import chat


class CommandLineTest(unittest.TestCase):
    def tokens(self, line, name):
        c = chat.Chat.__new__(chat.Chat)
        c.st = {"session_id": None}
        c.parser = chat.build_parser()
        with patch.object(chat.os, "name", name), \
                patch.object(c.parser, "parse_args", side_effect=SystemExit) as parse:
            c.run_cli(line)
        return parse.call_args.args[0]

    def test_windows_paths_keep_their_backslashes(self):
        self.assertEqual(self.tokens(r'/download 5 -o "C:\My Files\#1"', "nt"),
                         ["download", "5", "-o", r"C:\My Files\#1"])

    def test_windows_quotes_can_be_escaped(self):
        for line, last in ((r'/send "Say \"hello\""', 'Say "hello"'),
                           (r'/raw x --body "{\"p\": \"C:\a\"}"', r'{"p": "C:\a"}'),
                           (r"""/raw x --body '{"p": "C:\\a \"b\""}'""", r'{"p": "C:\\a \"b\""}'),
                           (r"/download 5 -o \\server\share", r"\\server\share"),
                           (r"""/send "it's in C:\a and it's ok" """, r"it's in C:\a and it's ok")):
            self.assertEqual(self.tokens(line, "nt")[-1], last)

    def test_posix_escapes_still_work(self):
        self.assertEqual(self.tokens(r"/download 5 -o My\ Files", "posix"),
                         ["download", "5", "-o", "My Files"])


class ChatReadLineTest(unittest.TestCase):
    def test_readline_imported(self):
        # On POSIX systems with standard python readline/libedit,
        # readline should be available.
        try:
            import readline as sys_readline
            self.assertIs(chat.readline, sys_readline)
        except ImportError:
            self.assertIsNone(chat.readline)

    @patch("muse_cli.chat.start")
    @patch("muse_cli.chat.input", side_effect=["/exit"])
    def test_cmd_chat_history_handled(self, mock_input, mock_start):
        mock_chat = MagicMock()
        mock_chat.st = {"title": "test chat"}
        mock_start.return_value = mock_chat

        with patch("muse_cli.chat.readline") as mock_rl:
            chat.cmd_chat(None)
            mock_rl.read_history_file.assert_called_once()
            mock_rl.write_history_file.assert_called_once()
from muse_cli.gateway import GatewayError


class DeletedSideChatRecoveryTest(unittest.TestCase):
    def test_is_not_found(self):
        err_404 = GatewayError(404, '{"ok":false,"error":{"code":"not_found","message":"session not found"}}')
        self.assertTrue(chat.is_not_found(err_404))

        err_msg = GatewayError(400, '{"error":"session not found"}')
        self.assertTrue(chat.is_not_found(err_msg))

        err_other = GatewayError(500, '{"error":"internal server error"}')
        self.assertFalse(chat.is_not_found(err_other))

        self.assertFalse(chat.is_not_found(RuntimeError("something else")))

    @patch("muse_cli.chat.save_state")
    def test_show_history_deleted_sidechat_recovers(self, mock_save_state):
        c = chat.Chat.__new__(chat.Chat)
        c.st = {"session_id": "deleted-uuid", "title": "side3"}
        c.gw = MagicMock()

        # First call to call_json (for deleted sidechat) raises 404
        # Second call to call_json (for main chat after switch) succeeds
        c.gw.call_json.side_effect = [
            GatewayError(404, '{"ok":false,"error":{"code":"not_found","message":"session not found"}}'),
            {"chat_events": []},
        ]

        c.show_history(3)

        # Should have switched to main chat
        self.assertIsNone(c.st["session_id"])
        self.assertEqual(c.st["title"], "main chat")
        mock_save_state.assert_called_with({"session_id": None, "title": "main chat"})

    @patch("muse_cli.chat.save_state")
    def test_send_deleted_sidechat_recovers(self, mock_save_state):
        c = chat.Chat.__new__(chat.Chat)
        c.st = {"session_id": "deleted-uuid", "title": "side3"}
        c.cfg = {"node_id": "test-node"}
        c.gw = MagicMock()

        # events(1) inside last_seq() raises 404
        c.gw.call_json.side_effect = [
            GatewayError(404, '{"ok":false,"error":{"code":"not_found","message":"session not found"}}'),
            {"chat_events": []},
        ]

        c.send("hello")

        # Should switch to main chat
        self.assertIsNone(c.st["session_id"])
        self.assertEqual(c.st["title"], "main chat")

    @patch("muse_cli.chat.start")
    @patch("muse_cli.chat.input", side_effect=["/exit"])
    def test_cmd_chat_startup_with_deleted_chat(self, mock_input, mock_start):
        mock_chat = MagicMock()
        mock_chat.st = {"session_id": "deleted-uuid", "title": "side3"}
        err = GatewayError(404, '{"ok":false,"error":{"code":"not_found","message":"session not found"}}')
        mock_chat.show_history.side_effect = err
        mock_start.return_value = mock_chat

        # Should not crash, should call switch(None, "main chat"), then proceed to /exit
        chat.cmd_chat(None)
        mock_chat.switch.assert_called_with(None, "main chat")
        mock_chat.gw.close.assert_called_once()


class ChatSubcommandsTest(unittest.TestCase):
    def setUp(self):
        self.c = chat.Chat.__new__(chat.Chat)
        self.c.st = {"session_id": None, "title": "main chat"}
        self.c.gw = MagicMock()

    @patch("muse_cli.cli.cmd_status")
    def test_run_cli_subcommand(self, mock_cmd_status):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        handled = self.c.run_cli("/status")
        self.assertTrue(handled)
        mock_cmd_status.assert_called_once()

    @patch("muse_cli.cli.cmd_files")
    def test_run_cli_injects_thread(self, mock_cmd_files):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        self.c.st["session_id"] = "side-123"
        self.c.run_cli("/files --limit 5")
        mock_cmd_files.assert_called_once()
        args = mock_cmd_files.call_args[0][0]
        self.assertEqual(args.thread, "side-123")
        self.assertEqual(args.limit, 5)

    @patch("muse_cli.cli.cmd_files")
    def test_run_cli_respects_explicit_thread(self, mock_cmd_files):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        self.c.st["session_id"] = "side-123"
        self.c.run_cli("/files --thread custom-thread")
        mock_cmd_files.assert_called_once()
        args = mock_cmd_files.call_args[0][0]
        self.assertEqual(args.thread, "custom-thread")

    def test_run_cli_handles_help_without_exit(self):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        # --help raises SystemExit internally in argparse; run_cli must catch it
        with patch("sys.stdout"):
            handled = self.c.run_cli("/status --help")
        self.assertTrue(handled)

    def test_run_cli_handles_invalid_flags_without_exit(self):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("sys.stderr"):
            handled = self.c.run_cli("/status --nonexistent-flag-123")
        self.assertTrue(handled)

    @patch("muse_cli.cli.cmd_download", side_effect=SystemExit(1))
    def test_run_cli_handles_handler_system_exit(self, mock_cmd_download):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("builtins.print") as mock_print:
            handled = self.c.run_cli("/download nope")
            self.assertTrue(handled)
            mock_print.assert_called_with()

    @patch("muse_cli.cli.cmd_status", side_effect=KeyboardInterrupt)
    def test_run_cli_handles_handler_keyboard_interrupt(self, mock_cmd_status):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("builtins.print") as mock_print:
            handled = self.c.run_cli("/status")
            self.assertTrue(handled)
            mock_print.assert_called_with()

    @patch("muse_cli.cli.cmd_status", side_effect=chat.AuthError("expired"))
    def test_run_cli_propagates_auth_error(self, mock_cmd_status):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with self.assertRaises(chat.AuthError):
            self.c.run_cli("/status")

    @patch("muse_cli.cli.cmd_status", side_effect=GatewayError(404, "session not found"))
    def test_run_cli_propagates_gateway_error(self, mock_cmd_status):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with self.assertRaises(GatewayError):
            self.c.run_cli("/status")

    @patch("muse_cli.cli.cmd_status", side_effect=TimeoutError("request timed out"))
    def test_run_cli_propagates_timeout_error(self, mock_cmd_status):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with self.assertRaises(TimeoutError):
            self.c.run_cli("/status")

    def test_run_cli_raw_bad_method_system_exit(self):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("sys.stderr"):
            with patch("builtins.print") as mock_print:
                handled = self.c.run_cli("/raw definitely_not_a_valid_method_12345")
                self.assertTrue(handled)
                mock_print.assert_called_with()

    @patch("muse_cli.cli._history_events", return_value=[])
    @patch("muse_cli.cli.connect")
    def test_run_cli_download_no_match_system_exit(self, mock_connect, mock_history):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("sys.stderr"):
            with patch("builtins.print") as mock_print:
                handled = self.c.run_cli("/download nope")
                self.assertTrue(handled)
                mock_print.assert_called_with()

    def test_handle_rejects_unknown_command(self):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("builtins.print") as mock_print:
            self.c.handle("/notarealcommand")
            mock_print.assert_called_with("Unknown command. Type /help.")

    def test_handle_chat_subcommand_in_chat(self):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("builtins.print") as mock_print:
            self.c.handle("/chat")
            mock_print.assert_called_with("Already in chat.")

    def test_handle_acp_subcommand_blocked_in_chat(self):
        from muse_cli.cli import build_parser
        self.c.parser = build_parser()
        with patch("builtins.print") as mock_print:
            self.c.handle("/acp")
            mock_print.assert_called_with("Run `muse-cli acp` directly from a shell.")


class ChatCompletionTest(unittest.TestCase):
    @patch("muse_cli.chat.connect")
    @patch("muse_cli.chat.load_config")
    @patch("muse_cli.chat.load_state")
    def test_completer_matches_slash_commands(self, mock_state, mock_cfg, mock_connect):
        mock_state.return_value = {"session_id": None, "title": "main chat"}
        mock_cfg.return_value = {}
        c = chat.Chat()
        if chat.readline is None:
            self.skipTest("readline not available")

        # Exact match
        self.assertEqual(c.complete("/status", 0), "/status")
        self.assertIsNone(c.complete("/status", 1))

        # Prefix match
        self.assertEqual(c.complete("/st", 0), "/status")

        # Goal commands
        matches = []
        i = 0
        while True:
            m = c.complete("/goa", i)
            if not m:
                break
            matches.append(m)
            i += 1
        self.assertIn("/goal", matches)
        self.assertIn("/goals", matches)

        # REPL-specific navigation commands
        self.assertEqual(c.complete("/ch", 0), "/chats")

        # Multi-word hyphenated commands
        self.assertEqual(c.complete("/feed-p", 0), "/feed-prompt")
        matches = []
        i = 0
        while True:
            m = c.complete("/session-", i)
            if not m:
                break
            matches.append(m)
            i += 1
        self.assertIn("/session-archive", matches)
        self.assertIn("/session-start", matches)

        # Non-slash text should return no matches
        self.assertIsNone(c.complete("hello", 0))

        # Check delimiter configuration
        delims = chat.readline.get_completer_delims()
        self.assertNotIn("/", delims)
        self.assertNotIn("-", delims)


class ChatReplSubcommandRecoveryTest(unittest.TestCase):
    def _make_chat(self):
        c = chat.Chat.__new__(chat.Chat)
        from muse_cli.cli import build_parser
        c.parser = build_parser()
        c.st = {"session_id": "side-1", "title": "side chat"}
        c.gw = MagicMock()
        c.reconnect = MagicMock()
        c.switch = MagicMock()
        return c

    @patch("muse_cli.chat.start")
    @patch("builtins.print")
    def test_slash_command_auth_error_prompts_login(self, mock_print, mock_start):
        with patch("muse_cli.cli.cmd_status", side_effect=chat.AuthError("expired")):
            c = self._make_chat()
            mock_start.return_value = c
            with patch("muse_cli.chat.input", side_effect=["/status", "/exit"]):
                chat.cmd_chat(None)
        mock_print.assert_any_call("Your login expired. Type /login to sign in again.")

    @patch("muse_cli.chat.start")
    @patch("builtins.print")
    def test_slash_command_deleted_chat_recovers(self, mock_print, mock_start):
        err = GatewayError(404, '{"ok":false,"error":{"code":"not_found","message":"session not found"}}')
        with patch("muse_cli.cli.cmd_status", side_effect=err):
            c = self._make_chat()
            mock_start.return_value = c
            with patch("muse_cli.chat.input", side_effect=["/status", "/exit"]):
                chat.cmd_chat(None)
        mock_print.assert_any_call("Chat 'side chat' was deleted. Switching to main chat.")
        c.switch.assert_called_with(None, "main chat")

    @patch("muse_cli.chat.start")
    @patch("builtins.print")
    def test_slash_command_timeout_error_reconnects(self, mock_print, mock_start):
        with patch("muse_cli.cli.cmd_status", side_effect=TimeoutError("timed out")):
            c = self._make_chat()
            mock_start.return_value = c
            with patch("muse_cli.chat.input", side_effect=["/status", "/exit"]):
                chat.cmd_chat(None)
        mock_print.assert_any_call("Connection problem (timed out). Reconnected; please try again.")
        c.reconnect.assert_called_once()

    @patch("muse_cli.chat.start")
    def test_slash_command_system_exit_stays_in_chat(self, mock_start):
        with patch("muse_cli.cli._history_events", return_value=[]):
            with patch("muse_cli.cli.connect"):
                with patch("sys.stderr"):
                    with patch("builtins.print"):
                        c = self._make_chat()
                        mock_start.return_value = c
                        with patch("muse_cli.chat.input", side_effect=["/download nope", "/exit"]) as mock_input:
                            chat.cmd_chat(None)
                            self.assertEqual(mock_input.call_count, 2)

    @patch("muse_cli.chat.start")
    def test_slash_command_keyboard_interrupt_stays_in_chat(self, mock_start):
        with patch("muse_cli.cli.cmd_status", side_effect=KeyboardInterrupt):
            with patch("builtins.print"):
                c = self._make_chat()
                mock_start.return_value = c
                with patch("muse_cli.chat.input", side_effect=["/status", "/exit"]) as mock_input:
                    chat.cmd_chat(None)
                    self.assertEqual(mock_input.call_count, 2)


def _event(seq, text, kind="message", **payload):
    return {"seq": seq, "event_name": "message.assistant",
            "payload": {"display_text": text, "status": "completed", "message_id": f"m{seq}",
                        "metadata": {"message_kind": kind}, **payload}}


class PlainChatRepliesTest(unittest.TestCase):
    def chat(self, *reads):
        c = chat.Chat.__new__(chat.Chat)
        c.cfg = {"node_id": "n"}
        c.st = {"session_id": None, "title": "main chat"}
        c.gw = MagicMock()
        c.gw.call_json.side_effect = [r if isinstance(r, Exception) else {"chat_events": r} for r in reads]
        return c

    def send(self, c, wait=0.3, quiet=0.05):
        with patch.object(chat, "POLL", 0.01), patch.object(chat, "WAIT", wait), \
                patch.object(chat, "QUIET", quiet), patch("builtins.print") as out:
            c.send("hello")
        return [call.args[0] for call in out.call_args_list if call.args]

    def test_a_reply_that_quotes_a_message_is_shown(self):
        c = self.chat([_event(5, "quoting", reply_to_message_id="m2"),
                       _event(6, "push", reply_to_message_id="m6")])
        self.assertEqual([e["seq"] for e in c.new_replies(0)], [5])

    def test_background_commentary_is_not_shown(self):
        push = _event(5, "Checking your feed", kind="commentary")
        push["reply_to_message_id"] = push["payload"]["reply_to_message_id"] = push["payload"]["message_id"]
        c = chat.Chat.__new__(chat.Chat)
        c.events = lambda n: [push]
        self.assertEqual(c.new_replies(4), [])

    def test_commentary_does_not_end_the_wait(self):
        early, late = _event(5, "Let me look", kind="commentary"), _event(6, "Done")
        c = self.chat([], [early], *[[early]] * 8, *[[early, late]] * 90)
        self.assertEqual(self.send(c, wait=5, quiet=0.02)[1:], ["\nMuse: Let me look", "\nMuse: Done"])

    def test_a_dropped_connection_after_sending_is_not_a_failed_send(self):
        c = self.chat([], ConnectionError("closed"))
        fresh = MagicMock()
        fresh.call_json.return_value = {"chat_events": [_event(5, "Done")]}
        with patch.object(chat, "reconnect", return_value=fresh):
            self.assertIn("\nMuse: Done", self.send(c))
        fresh._open.assert_not_called()

    def test_a_connection_that_died_at_the_prompt_is_replaced_before_sending(self):
        c = self.chat(ConnectionError("closed"))
        fresh = MagicMock()
        fresh.call_json.side_effect = [{"chat_events": []}] + [{"chat_events": [_event(5, "Done")]}] * 90
        with patch.object(chat, "connect", return_value=fresh):
            self.assertIn("\nMuse: Done", self.send(c))
        fresh._open.assert_called_once()


class CleanTest(unittest.TestCase):
    def test_replies_cannot_control_the_terminal(self):
        c = chat.Chat.__new__(chat.Chat)
        c.messages = lambda n: [("Muse", "a\x1b]52;c;ZQ==\x07\r\n\tb\x9b2J é😀")]
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            c.show_history()
        self.assertEqual(out.getvalue(), "\nMuse: a]52;c;ZQ==\n\tb2J é😀\n")


if __name__ == "__main__":
    unittest.main()
