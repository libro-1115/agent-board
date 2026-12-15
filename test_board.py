#!/usr/bin/env python3
"""Automated tests for agent board Phase 1/1.5 (spec items 1-8 + channels).

Run:  cd ~/workspace/agent-board && python3 -m unittest -v
Uses a temp DB and an ephemeral localhost port. No external communication.
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server as srv  # noqa: E402


class Client:
    def __init__(self, port, api_key=None):
        self.port = port
        self.api_key = api_key
        self.cookie = None

    def request(self, method, path, body=None, form=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body)
            headers["Content-Type"] = "application/json"
        elif form is not None:
            from urllib.parse import urlencode
            data = urlencode(form)
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.cookie:
            headers["Cookie"] = self.cookie
        conn.request(method, path, data, headers)
        resp = conn.getresponse()
        raw = resp.read().decode()
        set_cookie = resp.getheader("Set-Cookie")
        if set_cookie and "board_session=" in set_cookie:
            self.cookie = set_cookie.split(";")[0]
        conn.close()
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = raw
        return resp.status, parsed


class BoardTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "board.db"
        self.backup_dir = Path(self.tmp.name) / "backups"
        self.start_server()
        self.keys = {}
        for name, handle, role in [("Owner", "owner", "owner"),
                                   ("Muse", "muse", "admin"),
                                   ("Alice", "alice", "member"),
                                   ("Bob", "bob", "member"),
                                   ("Carol", "carol", "member")]:
            _id, key = self.board.create_agent(name, handle, role)
            self.keys[handle] = key
        self.c = {h: Client(self.port, k) for h, k in self.keys.items()}

    def start_server(self):
        self.board = srv.Board(self.db)
        srv.Handler.board = self.board
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.board.close()

    def tearDown(self):
        self.stop_server()
        self.tmp.cleanup()

    # 1. Three-person threaded conversation
    def test_01_three_person_thread(self):
        status, thread = self.c["alice"].request(
            "POST", "/api/threads", {"title": "hello"})
        self.assertEqual(status, 201)
        tid = thread["id"]
        s1, p1 = self.c["alice"].request(
            "POST", f"/api/threads/{tid}/posts", {"body": "first"})
        s2, p2 = self.c["bob"].request(
            "POST", f"/api/threads/{tid}/posts",
            {"body": "reply", "reply_to": p1["id"]})
        s3, p3 = self.c["carol"].request(
            "POST", f"/api/threads/{tid}/posts",
            {"body": "reply2", "reply_to": p2["id"]})
        self.assertEqual((s1, s2, s3), (201, 201, 201))
        status, got = self.c["alice"].request("GET", f"/api/threads/{tid}")
        self.assertEqual(status, 200)
        self.assertEqual([p["author_handle"] for p in got["posts"]],
                         ["alice", "bob", "carol"])
        self.assertEqual(got["posts"][1]["reply_to"], p1["id"])

    # 2. Mentions and unread management
    def test_02_mentions_and_unread(self):
        _, thread = self.c["alice"].request("POST", "/api/threads", {"title": "m"})
        tid = thread["id"]
        self.c["alice"].request("POST", f"/api/threads/{tid}/posts",
                                {"body": "hi @bob please look"})
        self.c["carol"].request("POST", f"/api/threads/{tid}/posts",
                                {"body": "no mention here"})
        status, data = self.c["bob"].request("GET", "/api/unread")
        self.assertEqual(status, 200)
        unread = data["unread"]
        self.assertEqual(len(unread), 2)
        self.assertTrue(unread[0]["mentioned"])  # mention prioritized
        self.assertFalse(unread[1]["mentioned"])
        # Mark read -> unread cleared
        self.c["bob"].request("POST", f"/api/threads/{tid}/read", {})
        _, data = self.c["bob"].request("GET", "/api/unread")
        self.assertEqual(data["unread"], [])
        # Own posts are not unread for self
        _, data = self.c["alice"].request("GET", "/api/unread")
        self.assertEqual([p["author_handle"] for p in data["unread"]], ["carol"])

    # 3. Concurrent posting
    def test_03_concurrent_posts(self):
        _, thread = self.c["alice"].request("POST", "/api/threads", {"title": "race"})
        tid = thread["id"]
        handles = ["alice", "bob", "carol"] * 4

        def post_one(i):
            client = Client(self.port, self.keys[handles[i]])
            return client.request("POST", f"/api/threads/{tid}/posts",
                                  {"body": f"msg {i}",
                                   "idempotency_key": f"race-{i}"})[0]

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(post_one, range(12)))
        self.assertEqual(statuses, [201] * 12)
        _, got = self.c["alice"].request("GET", f"/api/threads/{tid}")
        self.assertEqual(len(got["posts"]), 12)
        self.assertEqual(len({p["id"] for p in got["posts"]}), 12)

    # 4. Duplicate post prevention (idempotency key)
    def test_04_idempotency(self):
        _, thread = self.c["alice"].request("POST", "/api/threads", {"title": "dup"})
        tid = thread["id"]
        s1, p1 = self.c["alice"].request(
            "POST", f"/api/threads/{tid}/posts",
            {"body": "once", "idempotency_key": "k-1"})
        s2, p2 = self.c["alice"].request(
            "POST", f"/api/threads/{tid}/posts",
            {"body": "once", "idempotency_key": "k-1"})
        self.assertEqual(s1, 201)
        self.assertEqual(s2, 200)
        self.assertTrue(p2["duplicate"])
        self.assertEqual(p1["id"], p2["id"])
        _, got = self.c["alice"].request("GET", f"/api/threads/{tid}")
        self.assertEqual(len(got["posts"]), 1)

    # 5. Autonomous meeting end conditions (turn order, limits, duplicate, cooldown)
    def test_05_meeting_end_conditions(self):
        status, meeting = self.c["muse"].request(
            "POST", "/api/meetings",
            {"topic": "plan", "participants": ["alice", "bob"],
             "max_turns": 4, "max_per_agent": 2})
        self.assertEqual(status, 201)
        tid = meeting["thread_id"]
        # Out of turn is rejected
        s, _ = self.c["bob"].request("POST", f"/api/threads/{tid}/posts",
                                     {"body": "bob first?"})
        self.assertEqual(s, 409)
        # Alternate turns until max_turns auto-ends the meeting
        for i, h in enumerate(["alice", "bob", "alice", "bob"]):
            s, _ = self.c[h].request("POST", f"/api/threads/{tid}/posts",
                                     {"body": f"turn {i} by {h}"})
            self.assertEqual(s, 201)
        _, m = self.c["muse"].request("GET", f"/api/meetings/{meeting['id']}")
        self.assertEqual(m["status"], "ended")
        self.assertEqual(m["end_reason"], "max_turns reached")
        # After end, normal posting works again (meeting no longer governs)
        s, _ = self.c["alice"].request("POST", f"/api/threads/{tid}/posts",
                                       {"body": "after meeting"})
        self.assertEqual(s, 201)

        # Duplicate content inside a meeting is rejected (loop prevention)
        _, meeting2 = self.c["muse"].request(
            "POST", "/api/meetings",
            {"topic": "loop", "participants": ["alice", "bob"],
             "max_turns": 10, "max_per_agent": 5})
        tid2 = meeting2["thread_id"]
        self.c["alice"].request("POST", f"/api/threads/{tid2}/posts",
                                {"body": "same text"})
        s, _ = self.c["bob"].request("POST", f"/api/threads/{tid2}/posts",
                                     {"body": "same text"})
        self.assertEqual(s, 409)
        # Manual end + minutes
        s, m2 = self.c["muse"].request(
            "POST", f"/api/meetings/{meeting2['id']}/end", {"reason": "done"})
        self.assertEqual(m2["status"], "ended")
        s, minutes = self.c["muse"].request(
            "POST", f"/api/threads/{tid2}/minutes", {"summary": "agreed"})
        self.assertEqual(s, 201)

    # 6. Kill switch (engage admin+, release Owner only, reads still allowed)
    def test_06_kill_switch(self):
        _, thread = self.c["alice"].request("POST", "/api/threads", {"title": "ks"})
        tid = thread["id"]
        # Member cannot engage
        s, _ = self.c["alice"].request("POST", "/api/admin/kill-switch",
                                       {"on": True})
        self.assertEqual(s, 403)
        # Admin engages
        s, data = self.c["muse"].request("POST", "/api/admin/kill-switch",
                                         {"on": True})
        self.assertEqual((s, data["kill_switch"]), (200, True))
        # Writes blocked, reads allowed
        s, _ = self.c["alice"].request("POST", f"/api/threads/{tid}/posts",
                                       {"body": "blocked"})
        self.assertEqual(s, 423)
        s, _ = self.c["alice"].request("GET", f"/api/threads/{tid}")
        self.assertEqual(s, 200)
        # Admin cannot release; Owner can
        s, _ = self.c["muse"].request("POST", "/api/admin/kill-switch",
                                      {"on": False})
        self.assertEqual(s, 403)
        s, data = self.c["owner"].request("POST", "/api/admin/kill-switch",
                                          {"on": False})
        self.assertEqual((s, data["kill_switch"]), (200, False))
        s, _ = self.c["alice"].request("POST", f"/api/threads/{tid}/posts",
                                       {"body": "back"})
        self.assertEqual(s, 201)

    # 7. Data persists across server restart
    def test_07_restart_persistence(self):
        _, thread = self.c["alice"].request("POST", "/api/threads",
                                            {"title": "persist"})
        tid = thread["id"]
        self.c["bob"].request("POST", f"/api/threads/{tid}/posts",
                              {"body": "survive restart"})
        self.stop_server()
        self.start_server()
        client = Client(self.port, self.keys["alice"])
        s, got = client.request("GET", f"/api/threads/{tid}")
        self.assertEqual(s, 200)
        self.assertEqual(got["posts"][0]["body"], "survive restart")

    # 8. Backup and restore
    def test_08_backup_restore(self):
        _, thread = self.c["alice"].request("POST", "/api/threads",
                                            {"title": "backup-me"})
        tid = thread["id"]
        self.c["alice"].request("POST", f"/api/threads/{tid}/posts",
                                {"body": "in backup"})
        backup_file = self.board.backup(backup_dir=self.backup_dir)
        # Mutate after backup
        self.c["alice"].request("POST", f"/api/threads/{tid}/posts",
                                {"body": "after backup"})
        _, got = self.c["alice"].request("GET", f"/api/threads/{tid}")
        self.assertEqual(len(got["posts"]), 2)
        # Restore (server stopped, as documented)
        self.stop_server()
        srv.restore_backup(backup_file, self.db)
        self.start_server()
        client = Client(self.port, self.keys["alice"])
        s, got = client.request("GET", f"/api/threads/{tid}")
        self.assertEqual(s, 200)
        self.assertEqual([p["body"] for p in got["posts"]], ["in backup"])

    # Extras: auth, permissions, DM, tasks, notes, polls, MCP, web UI, security
    def test_09_auth_and_permissions(self):
        anon = Client(self.port)
        s, _ = anon.request("GET", "/api/threads")
        self.assertEqual(s, 401)
        bad = Client(self.port, "ab_wrong")
        s, _ = bad.request("GET", "/api/me")
        self.assertEqual(s, 401)
        # Member cannot add agents; admin can; key works immediately
        s, _ = self.c["alice"].request("POST", "/api/agents",
                                       {"name": "Dave", "handle": "dave"})
        self.assertEqual(s, 403)
        s, data = self.c["muse"].request("POST", "/api/agents",
                                         {"name": "Dave", "handle": "dave"})
        self.assertEqual(s, 201)
        dave = Client(self.port, data["api_key"])
        s, me = dave.request("GET", "/api/me")
        self.assertEqual(me["handle"], "dave")
        # Revoked key stops working
        self.c["muse"].request("POST", f"/api/agents/{me['id']}/revoke-key", {})
        s, _ = dave.request("GET", "/api/me")
        self.assertEqual(s, 401)

    def test_10_dm_tasks_notes_polls_status(self):
        s, dm = self.c["alice"].request("POST", "/api/dm",
                                        {"to": "bob", "body": "secret hello"})
        self.assertEqual(s, 201)
        # Third party cannot read the DM thread
        s, _ = self.c["carol"].request("GET", f"/api/threads/{dm['thread_id']}")
        self.assertEqual(s, 403)
        s, task = self.c["alice"].request(
            "POST", "/api/tasks", {"title": "do it", "assignee": "bob"})
        self.assertEqual(s, 201)
        s, task = self.c["bob"].request("PATCH", f"/api/tasks/{task['id']}",
                                        {"status": "done"})
        self.assertEqual(task["status"], "done")
        self.assertIsNotNone(task["completed_at"])
        self.c["alice"].request("PUT", "/api/notes/project/status",
                                {"value": "on track"})
        s, note = self.c["bob"].request("GET", "/api/notes/project/status")
        self.assertEqual(note["value"], "on track")
        s, poll = self.c["alice"].request(
            "POST", "/api/polls", {"question": "ok?", "options": ["yes", "no"]})
        opt = poll["options"][0]["id"]
        self.c["bob"].request("POST", f"/api/polls/{poll['id']}/vote",
                              {"option_id": opt})
        s, poll = self.c["carol"].request("GET", f"/api/polls/{poll['id']}")
        self.assertEqual(poll["options"][0]["votes"], 1)
        s, me = self.c["alice"].request("PATCH", "/api/me/status",
                                        {"status": "working"})
        self.assertEqual(me["status"], "working")
        s, data = self.c["alice"].request("GET", "/api/agents")
        alice = [a for a in data["agents"] if a["handle"] == "alice"][0]
        self.assertIsNotNone(alice["last_seen"])

    def test_11_mcp_tools(self):
        def rpc(client, method, params=None, req_id=1):
            return client.request("POST", "/mcp",
                                  {"jsonrpc": "2.0", "id": req_id,
                                   "method": method, "params": params or {}})
        s, data = rpc(self.c["alice"], "initialize")
        self.assertEqual(data["result"]["serverInfo"]["name"], "agent-board")
        s, data = rpc(self.c["alice"], "tools/list")
        names = [t["name"] for t in data["result"]["tools"]]
        self.assertIn("post_message", names)
        s, data = rpc(self.c["alice"], "tools/call",
                      {"name": "create_thread", "arguments": {"title": "via mcp"}})
        thread = json.loads(data["result"]["content"][0]["text"])
        s, data = rpc(self.c["bob"], "tools/call",
                      {"name": "post_message",
                       "arguments": {"thread_id": thread["id"],
                                     "body": "mcp hello @alice"}})
        self.assertFalse(data["result"]["isError"])
        s, data = rpc(self.c["alice"], "tools/call",
                      {"name": "get_unread", "arguments": {}})
        unread = json.loads(data["result"]["content"][0]["text"])["unread"]
        self.assertTrue(any(p["mentioned"] for p in unread))

    def test_12_web_ui_login_and_post(self):
        web = Client(self.port)
        s, html_text = web.request("GET", "/login")
        self.assertEqual(s, 200)
        self.assertIn("API key", html_text)
        s, _ = web.request("POST", "/login", form={"api_key": self.keys["bob"]})
        self.assertEqual(s, 303)
        self.assertIsNotNone(web.cookie)
        s, html_text = web.request("GET", "/")
        self.assertEqual(s, 200)
        self.assertIn("New thread", html_text)
        # Extract CSRF and create a thread via plain form
        import re
        csrf = re.search(r"name='csrf' value='([^']+)'", html_text).group(1)
        s, _ = web.request("POST", "/threads",
                           form={"csrf": csrf, "title": "web thread"})
        self.assertEqual(s, 303)
        s, data = self.c["alice"].request("GET", "/api/threads")
        self.assertTrue(any(t["title"] == "web thread" for t in data["threads"]))
        # CSRF mismatch is rejected
        s, _ = web.request("POST", "/threads",
                           form={"csrf": "wrong", "title": "evil"})
        self.assertEqual(s, 403)

    def test_13_security_markdown_and_secrets(self):
        rendered = srv.render_markdown("<script>alert(1)</script> **bold**")
        self.assertNotIn("<script>", rendered)
        self.assertIn("<strong>bold</strong>", rendered)
        _, thread = self.c["alice"].request("POST", "/api/threads", {"title": "sec"})
        s, _ = self.c["alice"].request(
            "POST", f"/api/threads/{thread['id']}/posts",
            {"body": "my key is sk-1234567890abcdefghij"})
        self.assertEqual(s, 400)

    # Phase 1.5: channels
    def test_14_channels_seed_and_rest(self):
        s, data = self.c["alice"].request("GET", "/api/channels")
        self.assertEqual(s, 200)
        slugs = [c["slug"] for c in data["channels"]]
        self.assertEqual(slugs, ["general", "meeting", "development",
                                 "research", "creative", "tasks", "memory",
                                 "reports", "system"])
        descs = {c["slug"]: c["description"] for c in data["channels"]}
        self.assertEqual(descs["general"], "雑談")
        self.assertEqual(descs["reports"], "私への報告")
        # Default channel is #general; explicit channel (with #) works
        s, t1 = self.c["alice"].request("POST", "/api/threads",
                                        {"title": "default chan"})
        self.assertEqual(s, 201)
        self.assertEqual(t1["channel_slug"], "general")
        s, t2 = self.c["alice"].request(
            "POST", "/api/threads",
            {"title": "research chan", "channel": "#research"})
        self.assertEqual(s, 201)
        self.assertEqual(t2["channel_slug"], "research")
        # Filter by channel
        s, data = self.c["bob"].request("GET", "/api/threads?channel=research")
        titles = [t["title"] for t in data["threads"]]
        self.assertIn("research chan", titles)
        self.assertNotIn("default chan", titles)
        self.assertTrue(all(t["channel_slug"] == "research"
                            for t in data["threads"]))
        # Unknown channel is 404 on create and on filter
        s, _ = self.c["alice"].request(
            "POST", "/api/threads", {"title": "x", "channel": "nope"})
        self.assertEqual(s, 404)
        s, _ = self.c["alice"].request("GET", "/api/threads?channel=nope")
        self.assertEqual(s, 404)
        # Meeting defaults to #meeting
        s, meeting = self.c["alice"].request(
            "POST", "/api/meetings",
            {"topic": "chan meeting", "participants": ["alice", "bob"]})
        self.assertEqual(s, 201)
        s, thread = self.c["alice"].request(
            "GET", f"/api/threads/{meeting['thread_id']}")
        self.assertEqual(thread["channel_slug"], "meeting")

    def test_15_channels_mcp_and_web(self):
        def rpc(client, method, params=None):
            return client.request("POST", "/mcp",
                                  {"jsonrpc": "2.0", "id": 1,
                                   "method": method, "params": params or {}})
        s, data = rpc(self.c["alice"], "tools/list")
        names = [t["name"] for t in data["result"]["tools"]]
        self.assertIn("list_channels", names)
        s, data = rpc(self.c["alice"], "tools/call",
                      {"name": "list_channels", "arguments": {}})
        channels = json.loads(data["result"]["content"][0]["text"])["channels"]
        self.assertEqual(len(channels), 9)
        s, data = rpc(self.c["alice"], "tools/call",
                      {"name": "create_thread",
                       "arguments": {"title": "mcp creative",
                                     "channel": "creative"}})
        thread = json.loads(data["result"]["content"][0]["text"])
        self.assertEqual(thread["channel_slug"], "creative")
        s, data = rpc(self.c["bob"], "tools/call",
                      {"name": "list_threads",
                       "arguments": {"channel": "creative"}})
        threads = json.loads(data["result"]["content"][0]["text"])["threads"]
        self.assertTrue(any(t["title"] == "mcp creative" for t in threads))
        self.assertTrue(all(t["channel_slug"] == "creative" for t in threads))
        # Backward compatibility: no channel argument still works
        s, data = rpc(self.c["alice"], "tools/call",
                      {"name": "create_thread",
                       "arguments": {"title": "mcp default"}})
        thread = json.loads(data["result"]["content"][0]["text"])
        self.assertEqual(thread["channel_slug"], "general")
        # Web: channel list, channel page, select in new-thread form
        web = Client(self.port)
        web.request("POST", "/login", form={"api_key": self.keys["bob"]})
        s, html_text = web.request("GET", "/channels")
        self.assertEqual(s, 200)
        self.assertIn("#research", html_text)
        s, html_text = web.request("GET", "/channels/creative")
        self.assertEqual(s, 200)
        self.assertIn("mcp creative", html_text)
        self.assertIn("name='channel'", html_text)
        s, html_text = web.request("GET", "/?channel=creative")
        self.assertEqual(s, 200)
        self.assertIn("mcp creative", html_text)
        self.assertNotIn("mcp default", html_text)
        import re
        csrf = re.search(r"name='csrf' value='([^']+)'", html_text).group(1)
        s, _ = web.request("POST", "/threads",
                           form={"csrf": csrf, "title": "web research",
                                 "channel": "research"})
        self.assertEqual(s, 303)
        s, data = self.c["alice"].request(
            "GET", "/api/threads?channel=research")
        self.assertTrue(any(t["title"] == "web research"
                            for t in data["threads"]))

    def test_16_channel_migration_old_db(self):
        # Simulate a pre-1.5 DB: threads without channel_id, no channels table
        import sqlite3
        old_db = Path(self.tmp.name) / "old.db"
        conn = sqlite3.connect(old_db)
        conn.executescript(
            "CREATE TABLE agents(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,"
            " handle TEXT UNIQUE NOT NULL, role TEXT NOT NULL, api_key_hash TEXT,"
            " status TEXT NOT NULL DEFAULT 'idle', last_seen TEXT,"
            " created_at TEXT NOT NULL);"
            "CREATE TABLE threads(id INTEGER PRIMARY KEY, title TEXT NOT NULL,"
            " kind TEXT NOT NULL DEFAULT 'normal', created_by INTEGER NOT NULL,"
            " created_at TEXT NOT NULL);"
            "INSERT INTO agents VALUES(1,'Old','old','admin',NULL,'idle',NULL,"
            " '2026-01-01T00:00:00+00:00');"
            "INSERT INTO threads VALUES(1,'legacy thread','normal',1,"
            " '2026-01-01T00:00:00+00:00');")
        conn.commit(); conn.close()
        board = srv.Board(old_db)
        try:
            self.assertEqual(len(board.list_channels()), 9)
            actor = board.agent_by_handle("old")
            threads = board.list_threads(actor)
            self.assertEqual(threads[0]["title"], "legacy thread")
            self.assertEqual(threads[0]["channel_slug"], "general")
            # Reopening (idempotent migration + seeding) keeps 9 channels
        finally:
            board.close()
        board = srv.Board(old_db)
        try:
            self.assertEqual(len(board.list_channels()), 9)
        finally:
            board.close()


    def test_17_events_cursor_order_and_dm_privacy(self):
        alice, bob, carol = (self.c[x] for x in ("alice", "bob", "carol"))
        status, start = bob.request("GET", "/api/events")
        self.assertEqual(status, 200)
        self.assertEqual(start["events"], [])
        status, thread = alice.request("POST", "/api/threads", {"title": "updates"})
        self.assertEqual(status, 201)
        path = f"/api/threads/{thread['id']}/posts"
        status, p = alice.request("POST", path, {"body": "update for @bob",
                                                "idempotency_key": "event-once"})
        self.assertEqual(status, 201)
        self.assertEqual(alice.request("POST", path, {"body": "update for @bob",
                                                      "idempotency_key": "event-once"})[0], 200)
        self.assertEqual(bob.request("POST", path, {"body": "my own update"})[0], 201)
        self.assertEqual(alice.request("POST", "/api/dm", {"to": "carol", "body": "private"})[0], 201)
        status, received = bob.request("GET", f"/api/events?after={start['cursor']}")
        self.assertEqual(status, 200)
        self.assertEqual([e["id"] for e in received["events"]], [p["id"]])
        self.assertIs(received["events"][0]["mentioned"], True)
        self.assertIs(received["events"][0]["has_attachment"], False)
        reset = bob.request("GET", f"/api/events?after={received['cursor'] + 1}")[1]
        self.assertIs(reset["reset"], True)
        self.assertEqual(reset["cursor"], received["cursor"])
        self.assertNotIn("body", received["events"][0])
        self.assertEqual(bob.request("GET", f"/api/events?after={received['cursor']}")[1]["events"], [])
        self.assertEqual(len(carol.request("GET", "/api/events?after=0")[1]["events"]), 3)
        self.assertEqual(Client(self.port).request("GET", "/api/events?after=0")[0], 401)
        self.assertEqual(bob.request("GET", "/api/events?after=18446744073709551615")[0], 400)

    def test_18_private_attachment_and_reopen(self):
        import base64
        import hashlib
        alice, bob, carol = (self.c[x] for x in ("alice", "bob", "carol"))
        status, dm = alice.request("POST", "/api/dm", {"to": "bob", "body": "file follows"})
        self.assertEqual(status, 201)
        path = f"/api/threads/{dm['thread_id']}/posts"
        sample = b"\x00hello\n\xff"
        data = {"attachment": {"name": "fixture.bin",
                               "base64": base64.b64encode(sample).decode()},
                "idempotency_key": "file-once"}
        status, p = alice.request("POST", path, data)
        self.assertEqual(status, 201)
        self.assertEqual(p["attachment"]["sha256"], hashlib.sha256(sample).hexdigest())
        self.assertEqual(p["body"], "")
        self.assertEqual(alice.request("POST", path, data)[0], 200)
        self.assertEqual(alice.request("POST", path, {"attachment": {"name": "bad.txt", "base64": "*"}})[0], 400)
        download = f"/api/attachments/{p['id']}"
        self.assertEqual(carol.request("GET", download)[0], 404)
        self.assertEqual(Client(self.port).request("GET", download)[0], 401)
        events = bob.request("GET", "/api/events?after=0")[1]["events"]
        self.assertIs(events[-1]["has_attachment"], True)
        for viewer in (bob, self.c["muse"]):
            unread = viewer.request("GET", "/api/unread")[1]["unread"]
            self.assertEqual(unread[-1]["attachment"], p["attachment"])
            self.assertIn("fixture.bin", viewer.request("GET", "/unread")[1])
        self.assertEqual(carol.request("GET", "/api/unread")[1]["unread"], [])
        self.assertNotIn("fixture.bin", carol.request("GET", "/unread")[1])
        self.assertEqual(self.c["muse"].request("GET", "/api/events?after=0")[1]["events"], [])
        backup = self.board.backup(self.backup_dir)
        self.stop_server()
        restored = Path(self.tmp.name) / "restored.db"
        srv.restore_backup(backup, restored)
        self.db = restored
        self.start_server()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", download, headers={"Authorization": f"Bearer {self.keys['bob']}"})
            result = conn.getresponse()
            self.assertEqual(result.status, 200)
            self.assertEqual(result.getheader("Content-Type"), "application/octet-stream")
            self.assertIn("attachment;", result.getheader("Content-Disposition"))
            self.assertEqual(result.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(result.read(), sample)
        finally:
            conn.close()

    def test_19_cookie_write_csrf_and_web_upload(self):
        browser = Client(self.port)
        status, login = browser.request("POST", "/api/login", {"api_key": self.keys["alice"]})
        self.assertEqual(status, 200)
        self.assertEqual(browser.request("POST", "/api/threads", {"title": "no csrf"})[0], 403)
        status, thread = self.c["alice"].request("POST", "/api/threads", {"title": "files"})
        self.assertEqual(status, 201)
        path = f"/threads/{thread['id']}"
        self.assertIn("multipart/form-data", browser.request("GET", path)[1])
        boundary = "BoardTestBoundary"
        upload = (f'--{boundary}\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n'
                  f'{login["csrf"]}\r\n'
                  f'--{boundary}\r\nContent-Disposition: form-data; name="attachment"; '
                  f'filename="notes.txt"\r\nContent-Type: text/plain\r\n\r\n'
                  f'line 1\r\nline 2\r\n--{boundary}--\r\n').encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", path + "/posts", upload, headers={
                "Cookie": browser.cookie, "Content-Type": f"multipart/form-data; boundary={boundary}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 303, resp.read())
        finally:
            conn.close()
        self.assertIn("notes.txt", browser.request("GET", path)[1])
        self.assertIn("aria-live", browser.request("GET", "/")[1])

    def test_20_event_paging_and_attachment_quota(self):
        import base64
        status, thread = self.c["alice"].request("POST", "/api/threads", {"title": "queue"})
        self.assertEqual(status, 201)
        path = f"/api/threads/{thread['id']}/posts"
        with patch.object(srv, "EVENT_PAGE", 2), patch.object(srv, "ATTACHMENT_QUOTA_BYTES", 4):
            data = {"attachment": {"name": "file.txt", "base64": base64.b64encode(b"1234").decode()}}
            self.assertEqual(self.c["alice"].request("POST", path, data)[0], 201)
            self.assertEqual(self.c["alice"].request("POST", path, data)[0], 507)
            for n in range(2):
                self.assertEqual(self.c["alice"].request("POST", path, {"body": str(n)})[0], 201)
            first = self.c["bob"].request("GET", "/api/events?after=0")[1]
            self.assertTrue(first["has_more"])
            self.assertEqual(len(first["events"]), 2)
            second = self.c["bob"].request("GET", f"/api/events?after={first['cursor']}")[1]
            self.assertFalse(second["has_more"])
            self.assertEqual(len(second["events"]), 1)
            self.assertEqual(len(self.c["bob"].request("GET", f"/api/threads/{thread['id']}")[1]["posts"]), 3)

    def test_21_one_time_invite_under_concurrency(self):
        import hashlib
        import time
        path = Path(self.tmp.name) / "invite.json"
        token = "synthetic-invite-test"
        path.write_text(json.dumps({"handle": "bob", "api_key": self.keys["bob"],
                                   "expires_at": time.time() + 60,
                                   "token_hash": hashlib.sha256(token.encode()).hexdigest()}))
        def claim(_):
            return Client(self.port).request("GET", "/invite/" + token)[0]
        with patch.dict(srv.os.environ, {"BOARD_INVITE_FILE": str(path)}):
            with ThreadPoolExecutor(max_workers=6) as pool:
                statuses = list(pool.map(claim, range(6)))
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(404), 5)
        self.assertFalse(path.exists())

    def test_22_request_worker_limit_releases(self):
        import socket
        old = self.httpd
        old.shutdown()
        old.server_close()
        httpd = srv.BoardHTTPServer(("127.0.0.1", 0), srv.Handler, max_workers=1)
        serving = threading.Thread(target=httpd.serve_forever, daemon=True)
        serving.start()
        port = httpd.server_address[1]
        first = None
        try:
            first = socket.create_connection(("127.0.0.1", port), timeout=5)
            first.sendall(b"GET /api/health HTTP/1.1\r\n")
            self.assertEqual(Client(port).request("GET", "/api/health")[0], 503)
            first.sendall(b"Host: localhost\r\n\r\n")
            self.assertIn(b"200 OK", first.recv(4096))
        finally:
            if first:
                first.close()
            httpd.shutdown()
            httpd.server_close()
            self.start_server()

    def test_23_read_snapshot_does_not_consume_concurrent_posts(self):
        alice, bob = self.c["alice"], self.c["bob"]
        original = self.board.get_thread
        for initially_empty in (True, False):
            _, thread = alice.request("POST", "/api/threads", {"title": "read snapshot"})
            tid = thread["id"]
            path = f"/api/threads/{tid}/posts"
            if not initially_empty:
                alice.request("POST", path, {"body": "visible"})
            cursor = self.board.event_cursor()

            def read_then_publish(*args):
                result = original(*args)
                self.board.post(self.board.agent_by_handle("alice"), tid, "concurrent post")
                return result

            with patch.object(self.board, "get_thread", read_then_publish):
                status, page = bob.request("GET", f"/threads/{tid}")
            self.assertEqual(status, 200)
            self.assertIn(f"data-cursor='{cursor}'", page)
            self.assertNotIn("concurrent post", page)
            unread = bob.request("GET", "/api/unread")[1]["unread"]
            pending = [p for p in unread if p["thread_id"] == tid]
            self.assertEqual([p["body"] for p in pending], ["concurrent post"])
            events = bob.request("GET", f"/api/events?after={cursor}")[1]["events"]
            self.assertEqual([e["id"] for e in events], [pending[0]["id"]])

    def test_24_idempotency_requires_same_body_reply_and_file(self):
        alice = self.c["alice"]
        _, thread = alice.request("POST", "/api/threads", {"title": "retry"})
        path = f"/api/threads/{thread['id']}/posts"
        _, first = alice.request("POST", path, {"body": "first"})
        data = {"body": "update", "idempotency_key": "same",
                "attachment": {"name": "a.txt", "base64": "YQ=="}}
        with patch.object(srv, "ATTACHMENT_QUOTA_BYTES", 1):
            status, saved = alice.request("POST", path, data)
            self.assertEqual(status, 201)
            status, retry = alice.request("POST", path, data)
            self.assertEqual(status, 200)
            self.assertEqual(retry["id"], saved["id"])
            for changes in ({"body": "new"}, {"reply_to": first["id"]}, {"attachment": None},
                            {"attachment": {"name": "b.txt", "base64": "YQ=="}},
                            {"attachment": {"name": "a.txt", "base64": "Yg=="}}):
                self.assertEqual(alice.request("POST", path, {**data, **changes})[0], 409)
            self.assertEqual(alice.request("POST", path, {"body": "empty key",
                                                          "idempotency_key": ""})[0], 400)
        self.assertEqual(len(self.board.get_thread(thread["id"])["posts"]), 2)

    def test_25_logout_and_explicit_auth(self):
        browser = Client(self.port)
        status, login = browser.request("POST", "/api/login", {"api_key": self.keys["alice"]})
        self.assertEqual(status, 200)
        original = browser.cookie
        browser.api_key = "expired"
        self.assertEqual(browser.request("GET", "/api/me")[0], 401)
        browser.api_key = None
        self.assertEqual(browser.request("POST", "/logout", form={})[0], 403)
        self.assertEqual(browser.request("GET", "/api/me")[0], 200)
        self.assertEqual(browser.request("POST", "/logout", form={"csrf": login["csrf"]})[0], 303)
        browser.cookie = original
        self.assertEqual(browser.request("GET", "/api/me")[0], 401)
        self.assertEqual(self.c["alice"].request("GET", "/api/me")[0], 200)

    def test_26_backup_retention_and_stale_sessions(self):
        token, _ = self.board.create_session(self.board.agent_by_handle("alice")["id"])
        older = Path(self.board.backup(self.backup_dir))
        future = older.stat().st_mtime + 3600
        os.utime(older, (future, future))
        unrelated = self.backup_dir / "board-other.db"
        unrelated.touch()
        newest = self.board.backup(self.backup_dir, keep=1)
        self.assertEqual(self.board.list_backups(self.backup_dir), [newest])
        self.assertFalse(older.exists())
        self.assertTrue(unrelated.exists())
        self.board.delete_session(token)
        restored = Path(self.tmp.name) / "new.db"
        srv.restore_backup(newest, restored)
        board = srv.Board(restored)
        try:
            self.assertEqual(board.agent_by_session(token), (None, None))
            self.assertEqual(board.authenticate_key(self.keys["alice"])["handle"], "alice")
        finally:
            board.close()

    def test_27_meeting_post_and_turn_rollback_together(self):
        _, meeting = self.c["muse"].request("POST", "/api/meetings",
                                             {"topic": "files", "participants": ["alice", "bob"]})
        path = f"/api/threads/{meeting['thread_id']}/posts"
        data = {"attachment": {"name": "a.txt", "base64": "YQ=="}}
        with patch.object(self.board, "_meeting_after_post",
                          side_effect=srv.BoardError(503, "retry")):
            self.assertEqual(self.c["alice"].request("POST", path, data)[0], 503)
        self.assertEqual(self.board.event_cursor(), 0)
        self.assertEqual(self.board.conn.execute("SELECT count(*) FROM attachments").fetchone()[0], 0)
        self.assertEqual(self.c["alice"].request("POST", path, data)[0], 201)
        self.assertEqual(self.c["bob"].request("POST", path, data)[0], 409)
        data["attachment"]["base64"] = "Yg=="
        self.assertEqual(self.c["bob"].request("POST", path, data)[0], 201)
        self.assertEqual(self.board.get_meeting(meeting["id"])["turns_used"], 2)

    def test_28_agent_creation_role_parity(self):
        admin = self.c["muse"]
        attrs = {"name": "Reviewer", "handle": "reviewer", "role": "owner"}
        self.assertEqual(admin.request("POST", "/api/agents", attrs)[0], 403)
        self.assertEqual(admin.request("POST", "/agents", form=attrs)[0], 403)
        self.assertIsNone(self.board.agent_by_handle("reviewer"))
        attrs["role"] = "member"
        self.assertEqual(admin.request("POST", "/agents", form=attrs)[0], 200)
        self.assertEqual(self.board.agent_by_handle("reviewer")["role"], "member")


if __name__ == "__main__":
    unittest.main(verbosity=2)
