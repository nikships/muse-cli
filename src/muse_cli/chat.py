"""Interactive chat with your muse.ai agent: `muse-cli chat` (or bare `muse-cli`).

Plain, line-by-line text so it reads well in a terminal and with a screen
reader. Picks up the conversation you used last. Type /help for commands.
"""
import json
import os
import re
import shlex
import time
# Enable GNU readline / libedit for line editing, history, and proper
# CJK/wide-character deletion (wcwidth). It is a standard library C extension,
# but unavailable on native Windows or stripped/minimal Python installations.
try:
    import readline
except ImportError:
    readline = None

from .cli import CONFIG_DIR, build_parser, cmd_auth_export, connect, fmt_event, is_commentary, is_reply, load_config, reconnect, start_session
from .gateway import AuthError, GatewayError, error_text

WAIT = 300   # seconds to wait for the first reply
QUIET = 10   # seconds of silence after a reply before taking the next message
POLL = 1     # seconds between history reads while waiting for a reply
STATE = os.path.join(CONFIG_DIR, "chat.json")
HISTFILE = os.path.join(CONFIG_DIR, "chat_history")

HELP = """Commands:
  /chats          list your conversations
  /open N         switch to conversation number N from /chats
  /main           switch to your main chat
  /new [title]    start a new conversation
  /history [N]    read the last N messages here (default 10)
  /login          save your muse.ai login from Chrome again (same as `muse-cli auth export`)
  /<command>      run any muse-cli command (/status, /goals, /ideas, /files, etc.)
  /exit           quit (Ctrl+C works too)"""


def clean(text):
    """Text without terminal control codes, which could set the clipboard or hide lines."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def load_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {"session_id": None, "title": "main chat"}


def save_state(st):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    json.dump(st, open(STATE, "w"), indent=2)


def is_not_found(err):
    """True if a GatewayError indicates a missing or deleted session."""
    return isinstance(err, GatewayError) and (
        err.status == 404 or "not_found" in str(err) or "session not found" in str(err)
    )


class Chat:
    def __init__(self):
        self.cfg = load_config()
        self.st = load_state()
        self.gw = connect(self.cfg)
        self.listing = []
        self.parser = build_parser()
        if readline is not None:
            sub_actions = [a for a in self.parser._actions if a.dest == "cmd"]
            choices = [k for k in sub_actions[0].choices if k not in ("chat", "acp")] if sub_actions else []
            repl_cmds = ["chats", "open", "main", "new", "history", "login", "help", "exit", "quit"]
            all_cmds = sorted(set(f"/{c}" for c in repl_cmds + choices))

            def complete(text, state):
                line = (readline.get_line_buffer().lstrip() if hasattr(readline, "get_line_buffer") else "") or text
                if " " not in line and line.startswith("/"):
                    matches = [c for c in all_cmds if c.startswith(text)]
                    return matches[state] if state < len(matches) else None
                return None

            self.complete = complete
            try:
                delims = readline.get_completer_delims().replace("/", "").replace("-", "")
                readline.set_completer_delims(delims)
            except Exception:
                pass
            readline.set_completer(complete)
            if "libedit" in (readline.__doc__ or ""):
                readline.parse_and_bind("bind ^I rl_complete")
            else:
                readline.parse_and_bind("tab: complete")

    def scope(self):
        return {"session_id": self.st["session_id"]} if self.st["session_id"] else {}

    def events(self, limit):
        evs = self.gw.call_json("chat.history", body={"limit": limit, **self.scope()})
        return sorted(evs.get("chat_events", []), key=lambda e: e.get("seq", 0))

    def messages(self, limit):
        out = []
        for ev in self.events(limit):
            m = fmt_event(ev)
            name = ev.get("event_name", "")
            if m["text"] and name in ("message.user", "message.assistant"):
                out.append(("You" if name == "message.user" else "Muse", m["text"]))
        return out

    def show_history(self, n=10):
        try:
            msgs = self.messages(n * 3)[-n:]
        except GatewayError as e:
            if is_not_found(e) and self.st.get("session_id"):
                print(f"Chat '{clean(str(self.st.get('title')))}' was deleted. Switching to main chat.")
                self.switch(None, "main chat")
                return
            raise
        if not msgs:
            print("No messages here yet.")
        for who, text in msgs:
            print(f"\n{who}: {clean(text)}")

    def last_seq(self):
        evs = self.events(1)
        return evs[-1].get("seq", 0) if evs else 0

    def new_replies(self, after):
        # Commentary is shown too, but `send` keeps waiting for the answer.
        return [ev for ev in self.events(15) if is_reply(ev, after, commentary=True)]

    def send(self, text):
        try:
            try:
                seen = self.last_seq()
            except (AuthError, GatewayError):
                raise
            except Exception:
                # Dropped while waiting for input. Nothing is sent yet.
                self.reconnect()
                seen = self.last_seq()
            body = {"items": [{"type": "text", "text": text}],
                    "node_id": self.cfg["node_id"], "capabilities": {}, **self.scope()}
            self.gw._open("chat.stream", body=body)
        except GatewayError as e:
            if is_not_found(e) and self.st.get("session_id"):
                print(f"Chat '{clean(str(self.st.get('title')))}' was deleted. Switching to main chat.")
                self.switch(None, "main chat")
                return
            raise
        print("Muse is thinking...")
        deadline, got_any = time.time() + WAIT, False
        while time.time() < deadline:
            time.sleep(POLL)
            try:
                evs = self.new_replies(seen)
            except GatewayError:
                continue
            except AuthError:
                raise
            except Exception:
                # The message is already sent: asking to try again would send it twice.
                self.gw = reconnect(self.gw, self.cfg)
                continue
            for ev in evs:
                print(f"\nMuse: {clean(fmt_event(ev)['text'])}")
                seen = ev["seq"]
            if evs:
                got_any = True
                # Commentary means the agent is still working. After an answer,
                # keep listening briefly: the agent often sends follow-ups.
                deadline = time.time() + (WAIT if is_commentary(evs[-1]) else QUIET)
        if not got_any:
            print(f"(No reply within {WAIT} seconds. Type /history later to check.)")

    def list_chats(self):
        d = self.gw.call_json("sessions.list")
        self.listing = [s for s in d.get("sessions", []) if not s.get("archived")]
        for i, s in enumerate(self.listing, 1):
            when = time.strftime("%Y-%m-%d %H:%M",
                                 time.localtime((s.get("updated_at_ms") or 0) / 1000))
            main = "" if s.get("is_thread") else " (main chat)"
            print(f"{i}. {clean(s.get('title') or 'untitled')}{main}, updated {when}")
        print("Type /open and a number to switch.")

    def switch(self, session_id, title):
        self.st = {"session_id": session_id, "title": title}
        save_state(self.st)
        print(f"Now in: {clean(title)}")
        self.show_history(3)

    def open_chat(self, arg):
        if not self.listing:
            self.list_chats()
            return
        try:
            n = int(arg)
        except ValueError:
            print("Type /open and a number from /chats.")
            return
        if 1 <= n <= len(self.listing):
            s = self.listing[n - 1]
            self.switch(s["session_id"], s.get("title") or "untitled")
        else:
            print("No conversation with that number. Type /chats to see them.")

    def new_chat(self, title):
        d = start_session(self.gw, title)
        self.switch(d.get("session_id") or d.get("id"), title or "new conversation")

    def reconnect(self):
        self.gw.close()
        self.gw = connect(self.cfg)

    def run_cli(self, line):
        try:
            line = line.lstrip("/")
            if os.name == "nt":  # a backslash separates folders there, unless it escapes a quote
                line = re.sub(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\(?!")""",
                              lambda m: m[0] if m[0][0] == "'" else re.sub(r'\\(?!")', r"\\\\", m[0]), line)
            tokens = shlex.split(line)
        except ValueError as e:
            print(f"Error parsing command: {e}")
            return True
        if not tokens:
            return False
        if tokens[0] in ("chat", "acp", "exit", "quit"):
            if tokens[0] == "chat":
                print("Already in chat.")
                return True
            if tokens[0] == "acp":
                print("Run `muse-cli acp` directly from a shell.")
                return True
            return False

        sub_actions = [a for a in self.parser._actions if a.dest == "cmd"]
        choices = sub_actions[0].choices if sub_actions else {}
        if tokens[0] not in choices:
            return False

        try:
            args = self.parser.parse_args(tokens)
        except SystemExit:
            return True

        if getattr(args, "fn", None):
            if hasattr(args, "thread") and args.thread is None and self.st.get("session_id"):
                args.thread = self.st["session_id"]
            try:
                args.fn(args)
            except (SystemExit, KeyboardInterrupt):
                print()  # command stopped or exited; stay in the chat
            return True
        return False

    def handle(self, line):
        cmd, _, arg = line.partition(" ")
        arg = arg.strip()
        if cmd in ("/help", "/?"):
            print(HELP)
        elif cmd == "/chats":
            self.list_chats()
        elif cmd == "/open":
            self.open_chat(arg)
        elif cmd == "/main":
            self.switch(None, "main chat")
        elif cmd == "/new":
            self.new_chat(arg)
        elif cmd == "/history" and (not arg or arg.isdigit()):
            self.show_history(int(arg) if arg.isdigit() else 10)
        elif cmd == "/login":
            if login():
                self.reconnect()
                print("Signed in.")
        elif self.run_cli(line):
            pass
        else:
            print("Unknown command. Type /help.")


def login():
    """Re-run `auth export`; True when fresh cookies were saved."""
    try:
        cmd_auth_export(None)
        return True
    except SystemExit:
        return False


def start():
    try:
        return Chat()
    except AuthError as e:
        print(f"Can't sign in to muse.ai: {e}")
        if login():
            return Chat()
        raise


def cmd_chat(_args):
    if readline is not None:
        try:
            readline.read_history_file(HISTFILE)
        except OSError:
            pass
    chat = start()
    print(f"Muse chat, in: {clean(chat.st['title'])}. Type /help for commands, /exit to quit.")
    try:
        chat.show_history(3)
    except GatewayError as e:
        if is_not_found(e) and chat.st.get("session_id"):
            print(f"Chat '{clean(str(chat.st.get('title')))}' was deleted. Switching to main chat.")
            chat.switch(None, "main chat")
        else:
            print(f"(Could not load history: {e})")
    except Exception as e:
        print(f"(Could not load history: {error_text(e)})")
    try:
        while True:
            try:
                line = input("\nYou: ").strip()
            except EOFError:
                break
            if not line:
                continue
            if line.lower() in ("/exit", "/quit", "exit", "quit"):
                break
            try:
                chat.handle(line) if line.startswith("/") else chat.send(line)
            except AuthError:
                print("Your login expired. Type /login to sign in again.")
            except GatewayError as e:
                if is_not_found(e) and chat.st.get("session_id"):
                    print(f"Chat '{clean(str(chat.st.get('title')))}' was deleted. Switching to main chat.")
                    chat.switch(None, "main chat")
                else:
                    print(f"Gateway error: {e}")
            except Exception as e:  # dropped connection: reconnect so the next try works
                print(f"Connection problem ({error_text(e)}). Reconnected; please try again.")
                try:
                    chat.reconnect()
                except Exception as e2:
                    print(f"Still can't connect: {error_text(e2)}")
    except KeyboardInterrupt:
        pass
    finally:
        if readline is not None:
            try:
                os.makedirs(CONFIG_DIR, exist_ok=True)
                readline.set_history_length(1000)
                readline.write_history_file(HISTFILE)
            except OSError:
                pass
        chat.gw.close()
    print("\nBye.")
