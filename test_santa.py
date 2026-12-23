"""Tests: python3 test_santa.py  (standard library only; nothing is emailed)."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

import app as santa_app
import mailer
import relay
import santa
from store import Store

NAMES = ["Ann", "Ben", "Cat", "Dan", "Eve", "Fay"]
ROWS = [{"name": n, "email": f"{n.lower()}@example.com"} for n in NAMES]
SANDBOX = mailer.MailConfig(token="t0ken", from_email="santa@example.com", inbox_id="42")


def people(rows=ROWS):
    return santa.clean_people(rows)


class DrawTests(unittest.TestCase):
    def test_everyone_gives_once_gets_once_and_never_draws_themself(self):
        ps = people()
        for _ in range(500):
            a = santa.draw(ps)
            self.assertEqual(santa.verify(ps, set(), a), [])
            self.assertEqual(sorted(a), sorted(NAMES))
            self.assertEqual(sorted(a.values()), sorted(NAMES))
            self.assertTrue(all(g != r for g, r in a.items()))

    def test_rules_hold_in_both_directions(self):
        ps = people()
        rules = santa.clean_exclusions(ps, [["Ann", "Ben"], ["cat", "DAN"]])
        for _ in range(500):
            a = santa.draw(ps, rules)
            self.assertNotIn(a["Ann"], ("Ann", "Ben"))
            self.assertNotIn(a["Ben"], ("Ben", "Ann"))
            self.assertNotIn(a["Cat"], ("Cat", "Dan"))
            self.assertNotIn(a["Dan"], ("Dan", "Cat"))

    def test_draws_are_random(self):
        ps = people()
        seen = Counter(tuple(sorted(santa.draw(ps).items())) for _ in range(300))
        self.assertGreater(len(seen), 50)
        receivers_of_ann = {santa.draw(ps)["Ann"] for _ in range(300)}
        self.assertEqual(receivers_of_ann, set(NAMES) - {"Ann"})

    def test_the_fallback_search_finds_a_draw_under_tight_rules(self):
        ps = people()
        # Ann, Ben and Cat can't draw each other, so each must draw one of Dan, Eve, Fay and vice versa.
        rules = santa.clean_exclusions(ps, [["Ann", "Ben"], ["Ann", "Cat"], ["Ben", "Cat"]])
        for _ in range(200):
            a = santa.draw(ps, rules, tries=0)
            self.assertEqual(santa.verify(ps, rules, a), [])
            self.assertTrue(all(a[n] in ("Dan", "Eve", "Fay") for n in ("Ann", "Ben", "Cat")))

    def test_impossible_rules_say_so(self):
        ps = people(ROWS[:3])
        rules = santa.clean_exclusions(ps, [["Ann", "Cat"]])  # both 3-person cycles need Ann and Cat
        with self.assertRaises(santa.DrawError) as caught:
            santa.draw(ps, rules)
        self.assertIn("No draw fits", str(caught.exception))

    def test_someone_who_cant_give_to_anyone(self):
        ps = people(ROWS[:3])
        rules = santa.clean_exclusions(ps, [["Ann", "Ben"], ["Ann", "Cat"]])
        with self.assertRaises(santa.DrawError) as caught:
            santa.draw(ps, rules)
        self.assertIn("Ann can't give to anyone", str(caught.exception))

    def test_last_year_blocks_one_way_only(self):
        ps = people()
        last = santa.clean_last_year(ps, [["Ann", "Ben"], ["cat", "dan"]])
        ben_drew_ann = 0
        for _ in range(500):
            a = santa.draw(ps, set(), last)
            self.assertEqual(santa.verify(ps, set(), a, last), [])
            self.assertNotEqual(a["Ann"], "Ben")
            self.assertNotEqual(a["Cat"], "Dan")
            ben_drew_ann += a["Ben"] == "Ann"
        self.assertGreater(ben_drew_ann, 0)

    def test_last_year_with_three_people_leaves_the_other_cycle(self):
        ps = people(ROWS[:3])
        last = santa.clean_last_year(ps, [["Ann", "Ben"], ["Ben", "Cat"], ["Cat", "Ann"]])
        for tries in (20000, 0):  # the shuffle and the fallback search agree
            self.assertEqual(santa.draw(ps, set(), last, tries=tries), {"Ann": "Cat", "Cat": "Ben", "Ben": "Ann"})

    def test_last_year_and_rules_together_can_be_impossible(self):
        ps = people(ROWS[:3])
        rules = santa.clean_exclusions(ps, [["Ann", "Cat"]])
        with self.assertRaises(santa.DrawError):
            santa.draw(ps, rules, santa.clean_last_year(ps, [["Ann", "Ben"]]))

    def test_verify_catches_bad_draws(self):
        ps = people(ROWS[:3])
        self.assertIn("Someone drew themself.", santa.verify(ps, set(), {"Ann": "Ann", "Ben": "Cat", "Cat": "Ben"}))
        self.assertIn("Not everyone is getting exactly one gift.",
                      santa.verify(ps, set(), {"Ann": "Ben", "Ben": "Ann", "Cat": "Ann"}))
        rules = {frozenset(("Ann", "Ben"))}
        self.assertIn("A rule was broken.", santa.verify(ps, rules, {"Ann": "Ben", "Ben": "Cat", "Cat": "Ann"}))
        self.assertIn("Someone has the same person as last year.",
                      santa.verify(ps, set(), {"Ann": "Ben", "Ben": "Cat", "Cat": "Ann"}, {("Ben", "Cat")}))


class InputTests(unittest.TestCase):
    def test_blank_rows_are_skipped(self):
        ps = santa.clean_people(ROWS[:3] + [{"name": " ", "email": "", "ideas": ""}])
        self.assertEqual([p.name for p in ps], ["Ann", "Ben", "Cat"])

    def test_problems_are_listed(self):
        with self.assertRaises(santa.DrawError) as caught:
            santa.clean_people([{"name": "Ann", "email": "ann@example.com"},
                                {"name": "ann", "email": "nope"},
                                {"name": "", "email": "x@example.com"}])
        problems = caught.exception.problems
        self.assertIn("ann is listed twice. Give each person a different name.", problems)
        self.assertTrue(any("isn't an email address" in p for p in problems))
        self.assertIn("Row 3 has no name.", problems)

    def test_at_least_three_people(self):
        with self.assertRaises(santa.DrawError) as caught:
            santa.clean_people(ROWS[:2])
        self.assertIn("Add at least 3 people.", caught.exception.problems)

    def test_shared_emails_are_allowed(self):
        rows = [{"name": "Kid", "email": "ann@example.com"}] + ROWS[:3]
        self.assertEqual(len(santa.clean_people(rows)), 4)

    def test_bad_rules(self):
        ps = people()
        with self.assertRaises(santa.DrawError):
            santa.clean_exclusions(ps, [["Ann", "Zed"]])
        with self.assertRaises(santa.DrawError):
            santa.clean_exclusions(ps, [["Ann", "ann"]])

    def test_bad_last_year(self):
        ps = people()
        with self.assertRaises(santa.DrawError) as caught:
            santa.clean_last_year(ps, [["Ann", "Zed"]])
        self.assertIn("'Zed', who isn't in the list", str(caught.exception))
        with self.assertRaises(santa.DrawError):
            santa.clean_last_year(ps, [["Ann", "ANN"]])
        self.assertEqual(santa.clean_last_year(ps, [["ann", "ben"]]), {("Ann", "Ben")})


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def http_error(code, body, headers=None):
    return urllib.error.HTTPError(mailer.LIVE_URL, code, "error", headers or {}, io.BytesIO(json.dumps(body).encode()))


class MailerTests(unittest.TestCase):
    def test_modes_come_from_the_environment(self):
        self.assertEqual(mailer.MailConfig.from_env({}).mode, "dry_run")
        self.assertEqual(mailer.MailConfig.from_env({"MAILTRAP_API_TOKEN": "t"}).mode, "dry_run")
        live = mailer.MailConfig.from_env({"MAILTRAP_API_TOKEN": "t", "MAILTRAP_FROM_EMAIL": "s@example.com"})
        self.assertEqual((live.mode, live.url), ("live", "https://send.api.mailtrap.io/api/send"))
        sandbox = mailer.MailConfig.from_env({"MAILTRAP_API_TOKEN": "t", "MAILTRAP_FROM_EMAIL": "s@example.com",
                                              "MAILTRAP_INBOX_ID": "123456"})
        self.assertEqual((sandbox.mode, sandbox.url), ("sandbox", "https://sandbox.api.mailtrap.io/api/send/123456"))
        self.assertEqual(mailer.MailConfig.from_env({}).describe()["missing"],
                         ["MAILTRAP_API_TOKEN", "MAILTRAP_FROM_EMAIL"])

    def test_message_names_the_match_and_escapes_html(self):
        event = mailer.Event(name="Office <Party>", budget="$25", date="", note="Line one\nLine two")
        msg = mailer.build_message(event, santa.Person("Ann", "a@example.com"),
                                   santa.Person("Ben & <b>Co</b>", "b@example.com", "Socks"))
        self.assertIn("You're the Secret Santa for Ben & <b>Co</b>.", msg["text"])
        self.assertIn("Budget: $25", msg["text"])
        self.assertNotIn("Gift exchange", msg["text"])
        self.assertIn("Ben &amp; &lt;b&gt;Co&lt;/b&gt;", msg["html"])
        self.assertIn("Office &lt;Party&gt;", msg["html"])
        self.assertIn("Line one<br>Line two", msg["html"])
        self.assertNotIn("Ben", msg["subject"])

    def test_send_posts_mailtraps_format(self):
        captured = {}

        def opener(request, timeout):
            captured.update(url=request.full_url, auth=request.get_header("Authorization"),
                            body=json.loads(request.data))
            return FakeResponse(b'{"success": true, "message_ids": ["abc"]}')

        msg = {"subject": "S", "text": "T", "html": "H"}
        self.assertEqual(mailer.send(SANDBOX, "Ann", "ann@example.com", msg, opener=opener), "abc")
        self.assertEqual(captured["url"], "https://sandbox.api.mailtrap.io/api/send/42")
        self.assertEqual(captured["auth"], "Bearer t0ken")
        self.assertEqual(captured["body"]["to"], [{"email": "ann@example.com", "name": "Ann"}])
        self.assertEqual(captured["body"]["from"], {"email": "santa@example.com", "name": "Secret Santa"})

    def test_send_waits_and_retries_when_rate_limited(self):
        calls, waits = [], []

        def opener(request, timeout):
            calls.append(1)
            if len(calls) < 3:
                raise http_error(429, {"errors": ["Too many requests"]}, {"Retry-After": "1"})
            return FakeResponse(b'{"message_ids": ["ok"]}')

        msg = {"subject": "S", "text": "T", "html": "H"}
        self.assertEqual(mailer.send(SANDBOX, "Ann", "a@example.com", msg, opener=opener, sleep=waits.append), "ok")
        self.assertEqual(waits, [1.0, 1.0])

    def test_send_reports_mailtraps_error(self):
        def opener(request, timeout):
            raise http_error(401, {"errors": ["Unauthorized"]})

        with self.assertRaises(mailer.SendError) as caught:
            mailer.send(SANDBOX, "Ann", "a@example.com", {"subject": "", "text": "", "html": ""}, opener=opener)
        self.assertEqual(str(caught.exception), "Mailtrap said 401: Unauthorized")


class EnvFileTests(unittest.TestCase):
    def test_reads_the_file_but_the_shell_wins(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('# comment\nMAILTRAP_API_TOKEN="abc123"\nexport MAILTRAP_FROM_NAME=\'Santa\'\n'
                            "MAILTRAP_FROM_EMAIL=file@example.com\n\nnot a setting\n")
            env = {"MAILTRAP_FROM_EMAIL": "shell@example.com"}
            loaded = santa_app.load_env_file(path, env)
        self.assertEqual(loaded, ["MAILTRAP_API_TOKEN", "MAILTRAP_FROM_NAME"])
        self.assertEqual(env, {"MAILTRAP_API_TOKEN": "abc123", "MAILTRAP_FROM_NAME": "Santa",
                               "MAILTRAP_FROM_EMAIL": "shell@example.com"})

    def test_no_file_is_fine(self):
        from pathlib import Path
        self.assertEqual(santa_app.load_env_file(Path("/nonexistent/.env"), {}), [])


class DataDirTests(unittest.TestCase):
    def test_a_folder_it_can_write_is_fine_and_made_if_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "data"
            self.assertIsNone(santa_app.data_dir_problem(folder))
            self.assertEqual(list(folder.iterdir()), [])  # the write test leaves nothing behind

    @unittest.skipIf(not hasattr(santa_app.os, "getuid") or santa_app.os.getuid() == 0, "root can write anywhere")
    def test_a_folder_it_cant_write_says_how_to_fix_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "data"
            folder.mkdir()
            folder.chmod(0o500)
            try:
                problem = santa_app.data_dir_problem(folder)
            finally:
                folder.chmod(0o700)
        self.assertIn(f"Can't save the draw in {folder}", problem)
        self.assertIn(f"chown {santa_app.os.getuid()}:{santa_app.os.getgid()} <the folder>", problem)


class FakeSender:
    """Stands in for mailer.send and remembers who was told what."""

    def __init__(self, fail_once=()):
        self.fail_once = set(fail_once)
        self.told = []  # (giver, receiver)

    def __call__(self, config, to_name, to_email, message):
        receiver = re.search(r"Secret Santa for (.+)\.\n", message["text"]).group(1)
        if to_name in self.fail_once:
            self.fail_once.discard(to_name)
            raise mailer.SendError("Mailtrap said 500: oops")
        self.told.append((to_name, receiver))
        return "id"


class QuietHandler(santa_app.Handler):
    def log_message(self, *args):
        pass


class Serving:
    def start(self, app):
        server = santa_app.make_server(app, "127.0.0.1", 0)
        server.RequestHandlerClass = QuietHandler
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read())


class ServerTests(Serving, unittest.TestCase):
    def test_page_and_status(self):
        self.start(santa_app.App(config=mailer.MailConfig()))
        with urllib.request.urlopen(self.base + "/") as response:
            self.assertIn(b"<title>Secret Santa</title>", response.read())
        self.assertEqual(self.call("/api/status")[1]["mode"], "dry_run")

    def test_dry_run_draws_and_checks_but_reveals_nothing(self):
        sender = FakeSender()
        self.start(santa_app.App(config=mailer.MailConfig(), send=sender))
        code, data = self.call("/api/draw", {"people": ROWS, "exclusions": [["Ann", "Ben"]]})
        self.assertEqual(code, 200)
        self.assertEqual(sender.told, [])
        self.assertEqual([r["status"] for r in data["results"]], ["dry_run"] * 6)
        self.assertEqual(set(data), {"draw_id", "mode", "checks", "results", "relay", "wish"})
        self.assertTrue(all(set(r) == {"name", "email", "status"} for r in data["results"]))
        self.assertIn("The 1 rule held", data["checks"])

    def test_sandbox_sends_each_person_one_valid_match(self):
        sender = FakeSender()
        self.start(santa_app.App(config=SANDBOX, send=sender, gap=0))
        code, data = self.call("/api/draw", {"people": ROWS, "exclusions": [["Ann", "Ben"]]})
        self.assertEqual(code, 200)
        self.assertEqual([r["status"] for r in data["results"]], ["sent"] * 6)
        givers = [g for g, _ in sender.told]
        receivers = [r for _, r in sender.told]
        self.assertEqual(sorted(givers), sorted(NAMES))
        self.assertEqual(sorted(receivers), sorted(NAMES))
        told = dict(sender.told)
        self.assertNotEqual(told["Ann"], "Ben")
        self.assertNotEqual(told["Ben"], "Ann")

    def test_last_year_is_honoured_and_reported(self):
        sender = FakeSender()
        self.start(santa_app.App(config=SANDBOX, send=sender, gap=0))
        for _ in range(20):
            sender.told.clear()
            code, data = self.call("/api/draw", {"people": ROWS, "last_year": [["Ann", "Ben"], ["Ben", "Cat"]],
                                                 "replace": True})
            self.assertEqual(code, 200)
            told = dict(sender.told)
            self.assertNotEqual(told["Ann"], "Ben")
            self.assertNotEqual(told["Ben"], "Cat")
        self.assertIn("Nobody has the same person as last year (2 matches known)", data["checks"])
        code, data = self.call("/api/draw", {"people": ROWS, "last_year": [["Ann", "Nobody"]], "replace": True})
        self.assertEqual(code, 400)

    def test_a_failed_email_can_be_retried_with_the_same_match(self):
        sender = FakeSender(fail_once={"Cat"})
        self.start(santa_app.App(config=SANDBOX, send=sender, gap=0))
        _, data = self.call("/api/draw", {"people": ROWS})
        failed = [r for r in data["results"] if r["status"] == "failed"]
        self.assertEqual([r["name"] for r in failed], ["Cat"])
        self.assertEqual(failed[0]["error"], "Mailtrap said 500: oops")

        _, again = self.call("/api/resend", {"draw_id": data["draw_id"], "names": ["Cat"]})
        self.assertEqual(again["results"], [{"name": "Cat", "email": "cat@example.com", "status": "sent"}])
        _, twice = self.call("/api/resend", {"draw_id": data["draw_id"], "names": ["Cat"]})
        self.assertEqual(twice["results"][0]["status"], "sent")
        cats = [r for g, r in sender.told if g == "Cat"]
        self.assertEqual(len(cats), 2)
        self.assertEqual(cats[0], cats[1])

    def test_bad_input_gets_reasons(self):
        self.start(santa_app.App(config=mailer.MailConfig()))
        code, data = self.call("/api/draw", {"people": ROWS[:2]})
        self.assertEqual((code, data["problems"]), (400, ["Add at least 3 people."]))
        code, data = self.call("/api/resend", {"draw_id": "gone", "names": ["Ann"]})
        self.assertEqual(code, 400)
        self.assertIn("no longer has that draw", data["problems"][0])

    def test_preview_uses_sample_names(self):
        self.start(santa_app.App(config=mailer.MailConfig()))
        _, data = self.call("/api/preview", {"event": {"name": "Smith Family", "budget": "$30"}})
        self.assertEqual(data["subject"], "Smith Family: your match is inside")
        self.assertIn("Sam", data["html"])
        self.assertIn("$30", data["html"])


# ---------------------------------------------------------------- the question relay

RELAY = relay.RelayConfig(inbox_id="7", address="santa-relay@inbound-mailtrap.io", token="t0ken")
EVENT = mailer.Event(name="Smith Family", budget="$30")
TRIO = {"Ann": santa.Person("Ann", "ann@example.com"), "Ben": santa.Person("Ben", "ben@example.com"),
        "Cat": santa.Person("Cat Jones", "cat@example.com")}
TRIO = {p.name: p for p in TRIO.values()}
TOKENS = {"Ann": {"ask": "annask22", "ans": "annans22"}, "Ben": {"ask": "benask22", "ans": "benans22"},
          "Cat Jones": {"ask": "catask22", "ans": "catans22"}}
DRAW = {"event": EVENT, "people": TRIO, "assignment": {"Ann": "Ben", "Ben": "Cat Jones", "Cat Jones": "Ann"},
        "tokens": TOKENS}


def quoted(text):
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def gmail_reply(message, typed, sender):
    """A reply the way Gmail writes one: new text, a wrapped attribution line, the old email quoted."""
    return {"from": sender, "subject": "Re: " + message["subject"],
            "text_body": f"{typed}\n\nOn Mon, Dec 22, 2026 at 9:14 AM Secret Santa <\nsanta@example.com> wrote:\n\n"
                         + quoted(message["text"]) + "\n",
            "html_body": None, "attachments": []}


def everything(message):
    return " ".join(str(message.get(k, "")) for k in ("subject", "text", "html"))


class ReplyTextTests(unittest.TestCase):
    MATCH = "Reply above this line to ask a question.\n\nHi Ann,\n\nYou're the Secret Santa for Ben."

    def test_gmail_top_post(self):
        text = gmail_reply({"subject": "x", "text": self.MATCH}, "What size shirt?\nAnd colour?", "a")["text_body"]
        self.assertEqual(relay.clean_reply(text), "What size shirt?\nAnd colour?")

    def test_apple_mail_with_phone_footer(self):
        text = ("Do you like tea?\n\nSent from my iPhone\n\n> On Dec 22, 2026, at 9:00 AM, Secret Santa "
                "<santa@example.com> wrote:\n>\n> " + self.MATCH.replace("\n", "\n> "))
        self.assertEqual(relay.clean_reply(text), "Do you like tea?")

    def test_outlook_header_block_without_quote_marks(self):
        text = ("Any allergies?\r\n\r\n________________________________\r\nFrom: Secret Santa <santa@example.com>\r\n"
                "Sent: Monday, December 22, 2026 9:00 AM\r\nTo: Ann <ann@example.com>\r\n\r\n" + self.MATCH)
        self.assertEqual(relay.clean_reply(text), "Any allergies?")

    def test_marker_cuts_an_unmarked_quote(self):
        self.assertEqual(relay.clean_reply("Favourite colour?\n\n" + self.MATCH), "Favourite colour?")

    def test_signature_is_dropped(self):
        self.assertEqual(relay.clean_reply("Books or games?\n-- \nAnn Smith\n555-0100"), "Books or games?")

    def test_writing_under_the_quote(self):
        text = "On Mon, Dec 22, 2026 at 9:14 AM Secret Santa <santa@example.com> wrote:\n" + quoted(self.MATCH) + "\n\nSocks, size 9."
        self.assertEqual(relay.clean_reply(text), "Socks, size 9.")

    def test_gmail_html_only(self):
        html = ('<div dir="ltr">Board games?<br>Or puzzles?</div><br><div class="gmail_quote">'
                '<div dir="ltr" class="gmail_attr">On Mon, Dec 22 Secret Santa &lt;santa@example.com&gt; wrote:<br></div>'
                '<blockquote class="gmail_quote"><div>Hi Ann,</div><div>You\'re the Secret Santa for Ben</div>'
                '</blockquote></div>')
        self.assertEqual(relay.reply_text({"text_body": None, "html_body": html}), "Board games?\nOr puzzles?")

    def test_outlook_html_only(self):
        html = ('<html><head><style>p{}</style></head><body><div>Warm socks?</div><div id="appendonsend"></div>'
                '<hr><div id="divRplyFwdMsg"><b>From:</b> Secret Santa</div><div>Hi Ann,</div></body></html>')
        self.assertEqual(relay.reply_text({"text_body": "", "html_body": html}), "Warm socks?")

    def test_giveaway(self):
        ann = santa.Person("Ann", "ann.smith@example.com")
        self.assertEqual(relay.giveaway("Thanks!\nAnn", ann), "Ann")
        self.assertEqual(relay.giveaway("it's ann's turn", ann), "Ann")
        self.assertEqual(relay.giveaway("Ask Annie", ann), "")
        self.assertEqual(relay.giveaway("mail ann.smith@example.com", ann), "ann.smith@example.com")
        aunt = santa.Person("Aunt Sue", "s@example.com")
        self.assertEqual(relay.giveaway("love, Sue", aunt), "Sue")
        self.assertEqual(relay.giveaway("does your aunt know?", aunt), "")

    def test_same_address(self):
        self.assertTrue(relay.same_address("Ann.Smith+santa@GMAIL.com", "annsmith@googlemail.com"))
        self.assertTrue(relay.same_address("ann+x@example.com", "ANN@example.com"))
        self.assertFalse(relay.same_address("ann@example.com", "ann@example.org"))


class RouteTests(unittest.TestCase):
    def route(self, message, **kw):
        return relay.route(message, DRAW, relay_address=RELAY.address, own_addresses=("santa@example.com",), **kw)

    def match_email(self, giver):
        receiver = TRIO[DRAW["assignment"][giver]]
        return mailer.build_message(EVENT, TRIO[giver], receiver, mailer.Thread(RELAY.address, TOKENS[giver]["ask"]))

    def test_a_question_reaches_the_match_without_the_santa(self):
        out = self.route(gmail_reply(self.match_email("Ann"), "What's your shirt size?", "Ann <ann@example.com>"))
        self.assertEqual((out.kind, out.token), ("question", "annask22"))
        to_ben, to_ann = out.emails
        self.assertEqual((to_ben.email, to_ben.essential), ("ben@example.com", True))
        self.assertIn("What's your shirt size?", to_ben.message["text"])
        self.assertNotRegex(everything(to_ben.message), r"(?i)\bann\b|ann@example")
        self.assertIn("[#benans22]", to_ben.message["subject"])
        self.assertEqual(to_ben.message["reply_to"], RELAY.address)
        self.assertEqual(to_ben.message["headers"], {"Auto-Submitted": "auto-generated"})
        self.assertEqual((to_ann.email, to_ann.essential), ("ann@example.com", False))
        self.assertIn("[#annask22]", to_ann.message["subject"])
        self.assertNotIn("Ben", to_ann.message["subject"])

    def test_the_answer_goes_back_to_the_santa(self):
        question = mailer.question_message(EVENT, TRIO["Ben"], "Shirt size?", mailer.Thread(RELAY.address, "benans22"))
        out = self.route(gmail_reply(question, "Medium, thanks!", "ben@example.com"))
        self.assertEqual(out.kind, "answer")
        [to_ann] = out.emails
        self.assertEqual(to_ann.email, "ann@example.com")
        self.assertIn("Medium, thanks!", to_ann.message["text"])
        self.assertNotIn("Shirt size?", to_ann.message["text"])
        self.assertIn("[#annask22]", to_ann.message["subject"])
        self.assertNotIn("Ben", to_ann.message["subject"])

    def test_a_question_naming_its_sender_is_held(self):
        out = self.route(gmail_reply(self.match_email("Cat Jones"), "Any allergies? It's Cat btw", "cat@example.com"))
        self.assertEqual(out.kind, "held")
        [back] = out.emails
        self.assertEqual(back.email, "cat@example.com")
        self.assertIn("“Cat”", back.message["text"])

    def test_a_sign_off_is_cut_rather_than_held(self):
        out = self.route(gmail_reply(self.match_email("Cat Jones"), "Any allergies?\nLove, Cat", "cat@example.com"))
        self.assertEqual(out.kind, "question")
        self.assertIn("Any allergies?", out.emails[0].message["text"])
        self.assertNotIn("Cat", everything(out.emails[0].message))

    def test_a_leaked_quote_is_held(self):
        match = self.match_email("Ann")
        leaked = {"from": "ann@example.com", "subject": "Re: " + match["subject"],
                  "text_body": "Shirt size?\n\nHi Ann,\nYou're the Secret Santa for Ben."}
        self.assertEqual(self.route(leaked).kind, "held")

    def test_the_code_is_found_in_the_body_if_the_subject_changed(self):
        reply = gmail_reply(self.match_email("Ann"), "Shoe size?", "ann@example.com")
        reply["subject"] = "quick question"
        self.assertEqual(self.route(reply).kind, "question")

    def test_another_address_is_told_and_nothing_is_passed_on(self):
        out = self.route(gmail_reply(self.match_email("Ann"), "Size?", "stranger@example.com"))
        self.assertEqual(out.kind, "notice")
        [note] = out.emails
        self.assertEqual(note.email, "stranger@example.com")
        self.assertNotRegex(everything(note.message), r"Ann|Ben|ann@|ben@|annask22")

    def test_no_code_from_someone_in_the_draw_gets_help_and_strangers_get_nothing(self):
        fresh = {"from": "ben@example.com", "subject": "hello", "text_body": "Who has me?"}
        out = self.route(fresh)
        self.assertEqual(out.kind, "notice")
        self.assertEqual(out.emails[0].message["reply_to"], RELAY.address)
        out = self.route(dict(fresh, **{"from": "spam@example.net"}))
        self.assertEqual((out.kind, out.emails), ("ignored", []))

    def test_automatic_replies_and_our_own_mail_are_ignored(self):
        match = self.match_email("Ann")
        ooo = gmail_reply(match, "I'm away until Jan 2.", "ann@example.com")
        self.assertEqual(self.route(dict(ooo, subject="Automatic reply: " + match["subject"])).kind, "ignored")
        self.assertEqual(self.route(dict(ooo, headers={"auto-submitted": "auto-replied"})).kind, "ignored")
        self.assertEqual(self.route(dict(ooo, **{"from": "MAILER-DAEMON@mx.example.com"})).kind, "ignored")
        self.assertEqual(self.route(dict(ooo, **{"from": "Santa <santa@example.com>"})).kind, "ignored")
        self.assertFalse(self.route(dict(ooo, subject="Automatic reply: " + match["subject"])).keep)  # ours to delete

    def test_mail_that_isnt_the_relays_is_left_alone(self):
        other = {"from": "customer@example.net", "subject": "Re: your order", "text_body": "Thanks!", "attachments": []}
        for message in (other, dict(other, **{"from": "MAILER-DAEMON@mx.example.com"}),
                        dict(other, **{"from": "Santa <santa@example.com>"}), dict(other, **{"from": ""})):
            with self.subTest(sender=message["from"]):
                out = self.route(message)
                self.assertEqual((out.kind, out.keep, out.emails), ("ignored", True, []))
        bounce = dict(other, **{"from": "MAILER-DAEMON@mx.example.com"},
                      text_body=quoted(self.match_email("Ann")["text"]))
        self.assertFalse(self.route(bounce).keep)  # a bounce of one of our emails carries its code

    def test_a_busy_conversation_is_paused(self):
        reply = gmail_reply(self.match_email("Ann"), "Size?", "ann@example.com")
        self.assertEqual(self.route(reply, sent_today=lambda t: relay.DAILY_LIMIT).kind, "ignored")

    def test_an_empty_reply_gets_a_note(self):
        out = self.route(gmail_reply(self.match_email("Ann"), "", "ann@example.com"))
        self.assertEqual(out.kind, "notice")
        self.assertIn("[#annask22]", out.emails[0].message["subject"])

    def test_attachments_are_mentioned(self):
        reply = gmail_reply(self.match_email("Ann"), "Like this one?", "ann@example.com")
        reply["attachments"] = [{"filename": "a.jpg", "content_disposition": "attachment"}]
        self.assertIn("Attachments aren't passed on", self.route(reply).emails[1].message["text"])


class Recorder:
    """Stands in for mailer.send; keeps every email, and can fail for chosen addresses."""

    def __init__(self):
        self.sent = []  # (name, email, message)
        self.failing = set()

    def __call__(self, config, to_name, to_email, message):
        if to_email in self.failing:
            raise mailer.SendError("Mailtrap said 500: oops")
        self.sent.append((to_name, to_email, message))
        return "id"

    def to(self, email):
        return [m for _, e, m in self.sent if e == email]


class FakeInbound:
    def __init__(self):
        self.messages = {}
        self.deleted = []
        self.n = 0

    def add(self, message):
        self.n += 1
        self.messages[f"m{self.n}"] = dict(message, received_at=f"2026-12-22T10:{self.n:02d}:00Z")

    def list_messages(self):
        return [{"id": k, "received_at": v["received_at"], "subject": v.get("subject")} for k, v in self.messages.items()]

    def get(self, message_id):
        return dict(self.messages[message_id], id=message_id)

    def delete(self, message_id):
        self.deleted.append(message_id)
        self.messages.pop(message_id, None)


class RelayAppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.dat"
        self.sender, self.inbound = Recorder(), FakeInbound()

    def make(self, config=SANDBOX):
        return santa_app.App(config=config, send=self.sender, gap=0, relay_config=RELAY, inbound=self.inbound,
                             store=Store(self.path))

    def draw(self, app, rows=ROWS, **extra):
        return app.new_draw({"event": {"name": "Smith Family"}, "people": rows, **extra})

    def match_of(self, email):
        message = self.sender.to(email)[0]
        return message, re.search(r"Secret Santa for (.+)\.\n", message["text"]).group(1)

    def test_match_emails_invite_replies(self):
        data = self.draw(self.make())
        self.assertTrue(data["relay"])
        message, _ = self.match_of("ann@example.com")
        self.assertEqual(message["reply_to"], RELAY.address)
        self.assertRegex(message["subject"], r"^Smith Family: your match is inside \[#[a-z0-9]{8}\]$")
        self.assertTrue(message["text"].startswith(mailer.MARKER))

    def test_without_the_relay_emails_are_as_before(self):
        app = santa_app.App(config=SANDBOX, send=self.sender, gap=0, store=Store(self.path))
        self.assertFalse(self.draw(app)["relay"])
        message = self.sender.to("ann@example.com")[0]
        self.assertNotIn("reply_to", message)
        self.assertEqual(message["subject"], "Smith Family: your match is inside")

    def test_question_and_answer_round_trip(self):
        app = self.make()
        self.draw(app)
        match, receiver = self.match_of("ann@example.com")
        receiver_email = f"{receiver.lower()}@example.com"
        self.sender.sent.clear()

        self.inbound.add(gmail_reply(match, "Tea or coffee?", "Ann <ann@example.com>"))
        self.assertEqual(app.poll_once(), 1)
        [question] = self.sender.to(receiver_email)
        self.assertIn("Tea or coffee?", question["text"])
        self.assertNotRegex(everything(question), r"\bAnn\b|ann@example")
        self.assertEqual(len(self.sender.to("ann@example.com")), 1)  # the "sent" note
        self.assertEqual(self.inbound.deleted, ["m1"])

        self.sender.sent.clear()
        self.inbound.add(gmail_reply(question, "Tea, always.", receiver_email))
        self.assertEqual(app.poll_once(), 1)
        [answer] = self.sender.to("ann@example.com")
        self.assertIn("Tea, always.", answer["text"])
        self.assertEqual(self.sender.to(receiver_email), [])
        self.assertEqual(app.status()["relay"]["counts"], {"question": 1, "answer": 1})
        self.assertEqual(app.poll_once(), 0)

    def test_other_mail_to_the_domain_stays_in_the_inbox(self):
        app = self.make()
        self.draw(app)
        self.inbound.add({"from": "customer@example.net", "subject": "Re: your order", "text_body": "Thanks!"})
        app.poll_once()
        app.poll_once()
        self.make().poll_once()  # after a restart too
        self.assertEqual((self.inbound.deleted, list(self.inbound.messages)), ([], ["m1"]))
        self.assertEqual(self.sender.to("customer@example.net"), [])

    def test_the_draw_survives_a_restart_and_the_file_gives_nothing_away(self):
        app = self.make()
        self.draw(app)
        match, receiver = self.match_of("ann@example.com")
        raw = self.path.read_text()
        for name in NAMES:
            self.assertNotIn(name, raw)

        again = self.make()
        active = again.status()["active"]
        self.assertEqual(len(active["results"]), 6)
        self.sender.sent.clear()
        again.resend({"draw_id": active["draw_id"], "names": ["Ann"]})
        self.assertEqual(self.match_of("ann@example.com"), (self.sender.to("ann@example.com")[0], receiver))
        self.inbound.add(gmail_reply(match, "Gloves?", "ann@example.com"))
        self.assertEqual(again.poll_once(), 1)
        self.assertEqual(len(self.sender.to(f"{receiver.lower()}@example.com")), 1)

    def test_a_failed_send_is_tried_again_then_given_up(self):
        app = self.make()
        self.draw(app)
        match, receiver = self.match_of("ann@example.com")
        self.sender.failing.add(f"{receiver.lower()}@example.com")
        self.inbound.add(gmail_reply(match, "Hats?", "ann@example.com"))
        for _ in range(santa_app.MAX_TRIES - 1):
            self.assertEqual(app.poll_once(), 0)
        self.assertEqual(self.inbound.deleted, [])
        self.assertIn("try 4 of 5", app.status()["relay"]["last_error"])
        self.sender.failing.clear()
        self.assertEqual(app.poll_once(), 1)
        self.assertEqual(app.status()["relay"]["counts"], {"question": 1})

        self.sender.failing.add(f"{receiver.lower()}@example.com")
        self.inbound.add(gmail_reply(match, "Scarves?", "ann@example.com"))
        for _ in range(santa_app.MAX_TRIES):
            app.poll_once()
        self.assertEqual(app.status()["relay"]["counts"], {"question": 1, "failed": 1})
        self.assertEqual(self.inbound.messages, {})

    def test_a_new_draw_must_be_confirmed_and_ends_old_threads(self):
        app = self.make()
        self.draw(app)
        old_match, _ = self.match_of("ann@example.com")
        with self.assertRaises(santa_app.Conflict):
            self.draw(app)
        self.draw(app, replace=True)
        self.sender.sent.clear()
        self.inbound.add(gmail_reply(old_match, "Still there?", "ann@example.com"))
        app.poll_once()
        [note] = self.sender.sent
        self.assertEqual(note[1], "ann@example.com")
        self.assertIn("couldn't tell which conversation", note[2]["text"])

    def test_forgetting_the_draw_deletes_it_and_stops_the_relay(self):
        app = self.make()
        data = self.draw(app)
        match, _ = self.match_of("ann@example.com")
        with self.assertRaises(santa_app.BadRequest):
            app.forget({"draw_id": "nope"})
        app.forget({"draw_id": data["draw_id"]})
        self.assertIsNone(self.make().status()["active"])
        self.inbound.add(gmail_reply(match, "Hello?", "ann@example.com"))
        self.assertEqual(app.poll_once(), 0)
        self.assertEqual(self.make().status()["relay"]["state"], "waiting")

    def test_dry_runs_are_not_saved_and_the_relay_is_off(self):
        app = self.make(config=mailer.MailConfig())
        self.assertFalse(self.draw(app)["relay"])
        self.assertFalse(self.path.exists())
        self.assertEqual(app.status()["relay"]["state"], "dry_run")
        self.assertEqual(app.poll_once(), 0)

    def test_inbound_errors_are_reported(self):
        app = self.make()
        self.draw(app)

        def broken():
            raise relay.InboundError("Mailtrap inbound said 401: Unauthorized")
        self.inbound.list_messages = broken
        self.assertEqual(app.poll_once(), 0)
        status = app.status()["relay"]
        self.assertEqual((status["state"], status["last_error"]), ("error", "Mailtrap inbound said 401: Unauthorized"))

    def test_a_corrupt_file_is_set_aside(self):
        self.path.write_text("not a draw")
        self.assertIsNone(self.make().status()["active"])
        self.assertEqual(len(list(self.path.parent.glob("state.dat.unreadable-*"))), 1)


class InboundClientTests(unittest.TestCase):
    def test_lists_every_page_oldest_first_and_deletes(self):
        calls = []
        pages = {
            "": {"data": [{"id": "b", "received_at": "2026-12-22T10:02:00Z"}], "last_id": "c1"},
            "?last_id=c1": {"data": [{"id": "a", "received_at": "2026-12-22T10:01:00Z"}], "last_id": None},
        }

        def opener(request, timeout):
            calls.append((request.get_method(), request.full_url, request.get_header("Authorization")))
            base = "https://mailtrap.io/api/inbound/inboxes/7/messages"
            if request.get_method() == "DELETE":
                return FakeResponse(b"")
            return FakeResponse(json.dumps(pages[request.full_url[len(base):]]).encode())

        inbound = relay.Inbound(RELAY, opener=opener)
        self.assertEqual([m["id"] for m in inbound.list_messages()], ["a", "b"])
        inbound.delete("a")
        self.assertEqual(calls[-1], ("DELETE", "https://mailtrap.io/api/inbound/inboxes/7/messages/a", "Bearer t0ken"))

    def test_errors_say_what_happened(self):
        def opener(request, timeout):
            raise http_error(403, {"errors": "Access forbidden"})
        with self.assertRaises(relay.InboundError) as caught:
            relay.Inbound(RELAY, opener=opener).list_messages()
        self.assertEqual(str(caught.exception), "Mailtrap inbound said 403: Access forbidden")

    def test_config_from_the_environment(self):
        cfg = relay.RelayConfig.from_env({"MAILTRAP_API_TOKEN": "send", "MAILTRAP_INBOUND_INBOX_ID": "7",
                                          "MAILTRAP_INBOUND_ADDRESS": "x@inbound-mailtrap.io", "RELAY_POLL_SECONDS": "5"})
        self.assertEqual((cfg.token, cfg.configured, cfg.poll_seconds), ("send", True, 15.0))
        self.assertEqual(relay.RelayConfig.from_env({}).missing(),
                         ["MAILTRAP_INBOUND_INBOX_ID", "MAILTRAP_INBOUND_ADDRESS", "MAILTRAP_API_TOKEN"])


class RelayMailerTests(unittest.TestCase):
    def test_send_passes_reply_to_and_headers(self):
        captured = {}

        def opener(request, timeout):
            captured.update(json.loads(request.data))
            return FakeResponse(b'{"message_ids": ["x"]}')

        msg = mailer.question_message(EVENT, TRIO["Ben"], "Size?", mailer.Thread(RELAY.address, "benans22"))
        mailer.send(SANDBOX, "Ben", "ben@example.com", msg, opener=opener)
        self.assertEqual(captured["reply_to"], {"email": RELAY.address, "name": "Secret Santa"})
        self.assertEqual(captured["headers"], {"Auto-Submitted": "auto-generated"})
        self.assertEqual(captured["subject"], "Smith Family: a question from your Secret Santa [#benans22]")

    def test_question_html_is_escaped(self):
        msg = mailer.question_message(EVENT, TRIO["Ben"], "<b>hi</b>\nthere", mailer.Thread(RELAY.address, "benans22"))
        self.assertIn("&lt;b&gt;hi&lt;/b&gt;<br>there", msg["html"])


class AuthTests(Serving, unittest.TestCase):
    def test_admin_password(self):
        self.start(santa_app.App(config=mailer.MailConfig(), admin_password="sekret"))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.base + "/")
        with caught.exception as err:
            self.assertEqual(err.code, 401)
            self.assertIn("Basic", err.headers["WWW-Authenticate"])
        code, _ = self.call("/api/draw", {"people": ROWS})
        self.assertEqual(code, 401)
        good = base64.b64encode(b"santa:sekret").decode()
        request = urllib.request.Request(self.base + "/api/status", headers={"Authorization": f"Basic {good}"})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(json.loads(response.read())["mode"], "dry_run")
        with urllib.request.urlopen(self.base + "/healthz") as response:
            self.assertEqual(response.status, 200)

    def test_replacing_a_saved_draw_needs_confirming(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.start(santa_app.App(config=SANDBOX, send=FakeSender(), gap=0, store=Store(Path(tmp) / "s.dat")))
            self.assertEqual(self.call("/api/draw", {"people": ROWS})[0], 200)
            code, data = self.call("/api/draw", {"people": ROWS})
            self.assertEqual(code, 409)
            self.assertIn("already a saved draw", data["problems"][0])
            status = self.call("/api/status")[1]
            self.assertEqual(status["relay"], {"state": "off", "missing": [
                "MAILTRAP_INBOUND_INBOX_ID", "MAILTRAP_INBOUND_ADDRESS", "MAILTRAP_API_TOKEN"]})
            self.assertEqual(self.call("/api/forget", {"draw_id": status["active"]["draw_id"]})[0], 200)
            self.assertIsNone(self.call("/api/status")[1]["active"])



class CheckRelayTests(unittest.TestCase):
    def test_sends_to_its_own_inbox_reads_it_back_and_deletes_it(self):
        inbound = FakeInbound()
        sent = []

        def fake_send(config, name, email, message, **kw):
            sent.append(email)
            inbound.add({"from": "santa@example.com", "subject": message["subject"], "reply_to": message["reply_to"],
                         "headers": {"auto-submitted": "auto-generated"}, "text_body": message["text"]})
            return "id"

        live = mailer.MailConfig(token="t", from_email="santa@example.com")
        app = santa_app.App(config=live, relay_config=RELAY, inbound=inbound)
        original, mailer.send = mailer.send, fake_send
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(santa_app.check_relay(app, wait=1, sleep=lambda s: None), 0)
        finally:
            mailer.send = original
        self.assertEqual(sent, [RELAY.address])
        self.assertEqual(inbound.messages, {})
        self.assertIn("The relay works", out.getvalue())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(santa_app.check_relay(santa_app.App(config=live)), 1)



# ---------------------------------------------------------------- wish lists

WISH_ON = {"on": True, "min": 3, "every_days": 3, "max_reminders": 2}


def idea(text, price="", link=""):
    return {"text": text, "price": price, "link": link}


def texts(items):
    return [i["text"] for i in items]


def mailto_request(message, sender, body="list"):
    """What a mail app sends when someone taps the email's "Get the latest wish list" button."""
    link = re.search(r'href="(mailto:[^"]+)"', message["html"]).group(1).replace("&amp;", "&")
    to, _, query = link[len("mailto:"):].partition("?")
    fields = urllib.parse.parse_qs(query)
    return {"from": sender, "to": to, "subject": fields["subject"][0], "text_body": body, "html_body": None,
            "attachments": []}


def outlook_reply(message, typed, signature, sender):
    """Outlook for Windows: the plain text has the signature with nothing to mark it; the HTML marks it."""
    sig_html = "".join(f"<p class=MsoNormal>{line}</p>" for line in signature.split("\n"))
    return {"from": sender, "subject": "RE: " + message["subject"],
            "text_body": f"{typed}\n\n{signature}\n\nFrom: Secret Santa <santa@example.com>\nSent: Monday\n"
                         f"To: {sender}\nSubject: {message['subject']}\n\n{message['text']}",
            "html_body": "<html><body><div class=WordSection1>"
                         + "".join(f"<p class=MsoNormal>{line}</p>" for line in typed.split("\n"))
                         + f'<p class=MsoNormal><a name="_MailAutoSig">{signature.split(chr(10))[0]}</a></p>'
                         + sig_html + '<div id="divRplyFwdMsg">From: Secret Santa</div>' + message["html"]
                         + "</div></body></html>",
            "attachments": []}


def apple_reply(message, typed, signature, sender):
    """Apple Mail on a Mac: a signature in plain text and HTML, marked in neither."""
    return {"from": sender, "subject": "Re: " + message["subject"],
            "text_body": f"{typed}\n\n{signature}\n\n> On Dec 22, 2026, at 9:00 AM, Secret Santa "
                         f"<santa@example.com> wrote:\n> \n" + quoted(message["text"]),
            "html_body": None, "attachments": []}


SIG = "Dana K.\nNorthwind Design LLC\nwww.example.org"


class SignatureTests(unittest.TestCase):
    def setUp(self):
        self.draw = dict(DRAW, tokens={n: dict(t, wish=n.split()[0].lower()[:3] + "wish2") for n, t in TOKENS.items()},
                         wish=dict(WISH_ON), lists={})
        self.match = mailer.build_message(EVENT, TRIO["Ann"], TRIO["Ben"], mailer.Thread(RELAY.address, "annask22"), [])
        self.request = mailer.wish_request_message(EVENT, TRIO["Ann"], [], 3, mailer.Thread(RELAY.address, "annwish2"))

    def route(self, message):
        out = relay.route(message, self.draw, relay_address=RELAY.address)
        if out.signature:  # what the app does with it
            self.draw.setdefault("signatures", {})[out.signature[0]] = out.signature[1]
        if out.list_update:
            self.draw["lists"][out.list_update[0]] = out.list_update[1]
        return out

    def test_sign_offs_and_what_follows_are_cut(self):
        cases = {"Do you like tea?\n\nThanks,\nAnn Smith\nAcme Corp": "Do you like tea?",
                 "Size M?\n\nBest regards,\nAnn": "Size M?", "Yes please\nLove, Mom": "Yes please",
                 "Socks\nTea\n-Ann": "Socks\nTea", "Socks\n- Tea": "Socks\n- Tea", "Thanks!": "Thanks!",
                 "Cheers": "Cheers", "Thanks for asking! Size M.": "Thanks for asking! Size M.",
                 "Socks\nBest Buy card\nLove Actually DVD\nCheers glasses": "Socks\nBest Buy card\nLove Actually DVD\nCheers glasses",
                 "Tea?\nThanks, Ann.": "Tea?", "Tea?\nMerry Christmas!\nA": "Tea?"}
        for typed, want in cases.items():
            with self.subTest(typed=typed):
                self.assertEqual(relay.clean_reply(typed), want)

    def test_a_signature_marked_in_the_html_is_left_out(self):
        out = self.route(outlook_reply(self.match, "Do you like tea?", "Ann Smith\nSenior Buyer, Acme\n(555) 123-4567",
                                       "ann@example.com"))
        self.assertEqual(out.kind, "question")
        self.assertEqual(relay.reply_text(outlook_reply(self.match, "Do you like tea?", "Ann\nAcme", "x")),
                         "Do you like tea?")
        for html in ('<div dir="ltr">Tea?</div><div id="Signature"><p>Ann</p><p>Acme</p></div>',
                     '<div>Tea?</div><div class="gmail_signature" data-smartmail="gmail_signature">Ann<br>Acme</div>',
                     '<div dir="ltr">Tea?</div><div dir="ltr" id="AppleMailSignature">Ann at Acme</div>'):
            with self.subTest(html=html):
                self.assertEqual(relay.reply_text({"text_body": "Tea?\n\nAnn\nAcme", "html_body": html}), "Tea?")

    def test_links_survive_reading_the_html(self):
        html = ('<div dir="ltr"><a href="https://www.amazon.com/dp/B0002TV2LU?th=1">Ticket to Ride - Amazon.com</a>'
                '<div><a href="https://example.com/p/1">https://example.com/p/1</a> $20</div>'
                '<div><a href="https://example.com/p/2?long=1">https://example.com/p/2?lo…</a></div></div>'
                '<div class="gmail_signature">Ann</div>')
        text = relay.reply_text({"text_body": "unused\n-- \nAnn", "html_body": html})
        self.assertEqual(relay.edit_list([], text).items, [
            idea("Ticket to Ride - Amazon.com", "", "https://www.amazon.com/dp/B0002TV2LU?th=1"),
            idea("", "$20", "https://example.com/p/1"), idea("", "", "https://example.com/p/2?long=1")])

    def test_a_phone_number_or_address_holds_a_question(self):
        for typed in ("Tea?\n\nNorthwind Design\n555-123-4567", "Tea?\n\nNorthwind Design | someone@example.org"):
            with self.subTest(typed=typed):
                out = self.route(apple_reply(self.match, typed, "", "ann@example.com"))
                self.assertEqual(out.kind, "held")

    def test_an_unmarked_signature_is_learned_from_two_emails(self):
        first = self.route(apple_reply(self.request, "Socks\nTea", SIG, "ann@example.com"))
        self.assertEqual(texts(self.draw["lists"]["Ann"]), ["Socks", "Tea", "Dana K.", "Northwind Design LLC", "www.example.org"])
        self.assertEqual(first.kind, "wish")
        second = self.route(apple_reply(self.request, "Puzzles", SIG, "ann@example.com"))
        self.assertEqual(texts(self.draw["lists"]["Ann"]), ["Socks", "Tea", "Puzzles"])  # the first one's lines came off
        self.assertIn("1. Socks\n2. Tea\n3. Puzzles\n", second.emails[0].message["text"])
        self.assertIn("Your email adds a signature by itself", second.emails[0].message["text"])
        self.assertNotIn("Took off", second.emails[0].message["text"])
        out = self.route(apple_reply(self.match, "Do you like tea?", SIG, "ann@example.com"))
        self.assertEqual(out.kind, "question")  # learned from her wish list replies
        self.assertNotIn("Northwind Design", everything(out.emails[0].message))
        self.assertNotIn("Northwind Design", json.dumps(self.draw["signatures"]))  # only fingerprints are kept

    def test_a_question_held_for_a_signature_goes_when_sent_again(self):
        held = self.route(apple_reply(self.match, "Do you like tea?", "Ann Smith\nAcme Corp", "ann@example.com"))
        self.assertEqual(held.kind, "held")
        self.assertIn("send the question again", held.emails[0].message["text"])
        out = self.route(apple_reply(self.match, "Do you like green tea?", "Ann Smith\nAcme Corp", "ann@example.com"))
        self.assertEqual(out.kind, "question")
        self.assertNotIn("Acme", everything(out.emails[0].message))

    def test_the_list_button_teaches_the_signature(self):
        self.route(mailto_request(self.match, "ann@example.com", body=f"list\n\n{SIG}"))
        out = self.route(apple_reply(self.match, "Do you like tea?", SIG, "ann@example.com"))
        self.assertEqual(out.kind, "question")
        self.assertNotIn("Dana", everything(out.emails[0].message))

    def test_a_question_sent_twice_teaches_nothing(self):
        self.route(apple_reply(self.match, "Tea?\nCoffee?", "", "ann@example.com"))
        out = self.route(apple_reply(self.match, "Tea?\nCoffee?", "", "ann@example.com"))
        self.assertIn("Tea?\n> Coffee?", out.emails[0].message["text"])
        self.route(apple_reply(self.match, "Size?\nCoffee?", "", "ann@example.com"))  # one line, not like a signature
        self.assertEqual(self.draw["signatures"]["Ann"]["known"], [])

    def test_phone_and_app_footers_are_cut(self):
        for footer in ("Sent from Android", "Sent from my Galaxy", "Sent from my iPhone", "Sent from Samsung Mobile",
                       "Sent via Yahoo Mail for Android", "Sent with Spark", "Sent from Proton Mail mobile",
                       "Get Outlook for Android", "Sent from Mail for Windows"):
            with self.subTest(footer=footer):
                self.assertEqual(relay.clean_reply(f"New bike, $25\n\nSome other thing $90\n\n{footer}"),
                                 "New bike, $25\n\nSome other thing $90")
        self.assertEqual(relay.clean_reply("Socks\nSent from Japan tea set"), "Socks\nSent from Japan tea set")

    def test_a_footer_already_on_a_list_comes_off(self):
        self.draw["lists"]["Ann"] = [idea("New bike", "$25"), idea("Sent from Android")]
        out = self.route(apple_reply(self.request, "Tea", "", "ann@example.com"))
        self.assertEqual(texts(self.draw["lists"]["Ann"]), ["New bike", "Tea"])
        self.assertIn("1. New bike \u00b7 $25\n2. Tea\n", out.emails[0].message["text"])

    def test_a_bare_budget_reads_as_dollars(self):
        event = mailer.Event(name="Test", budget="30")
        request = mailer.wish_request_message(event, TRIO["Ann"], [], 3, mailer.Thread(RELAY.address, "annwish2"))
        self.assertIn("The budget is $30.", request["text"])
        edit = relay.edit_list([], "Drone $90")
        saved = mailer.wish_saved_message(event, TRIO["Ann"], edit, 3, mailer.Thread(RELAY.address, "annwish2"))
        self.assertIn("priced over the $30 budget", saved["text"])
        self.assertEqual(mailer.budget_label("$20-30"), "$20-30")

    def test_contact_lines_and_your_own_name_are_not_ideas(self):
        edit = relay.edit_list([], "Socks\nAnn\ncell: 555.123.4567\nann@example.com\nAnnie's favorite tea", TRIO["Ann"])
        self.assertEqual(texts(edit.items), ["Socks", "Annie's favorite tea"])


class ListEditTests(unittest.TestCase):
    def test_lines_become_ideas_without_bullets_or_repeats(self):
        edit = relay.edit_list([idea("Socks")], "- Board games\n2. A good book\n\n* socks\n• Scarf")
        self.assertEqual(texts(edit.items), ["Socks", "Board games", "A good book", "Scarf"])
        self.assertEqual((edit.added, edit.duplicates, edit.changed), (3, 1, True))

    def test_remove_and_clear(self):
        items = [idea(t) for t in "abcd"]
        edit = relay.edit_list(items, "remove 2 and 4\nRemove #9")
        self.assertEqual((texts(edit.items), edit.removed, edit.bad_numbers), (["a", "c"], 2, [9]))
        edit = relay.edit_list(items, "Clear.\nPuzzles")
        self.assertEqual((texts(edit.items), edit.cleared, edit.added), (["Puzzles"], True, 1))
        self.assertEqual(texts(items), ["a", "b", "c", "d"])  # the saved list itself is left alone

    def test_list_changes_nothing_and_numbers_in_ideas_stay(self):
        self.assertFalse(relay.edit_list([idea("a")], "List").changed)
        self.assertEqual(relay.edit_list([], "2 pairs of socks\n1.5 kg weights").items,
                         [idea("2 pairs of socks"), idea("1.5 kg weights")])

    def test_removing_in_your_own_words(self):
        items = [idea(t) for t in ("New bike", "Some other thing", "Thing with link", "Sent from Android", "Tea")]
        cases = {"Remove 4 from the list": ["New bike", "Some other thing", "Thing with link", "Tea"],
                 "please delete #2 and 3.": ["New bike", "Sent from Android", "Tea"],
                 "Take 5 off the list": ["New bike", "Some other thing", "Thing with link", "Sent from Android"],
                 "remove items 1 and 5": ["Some other thing", "Thing with link", "Sent from Android"],
                 "Remove sent from Android": ["New bike", "Some other thing", "Thing with link", "Tea"],
                 "remove the new bike from my list": ["Some other thing", "Thing with link", "Sent from Android", "Tea"],
                 "Take tea off": ["New bike", "Some other thing", "Thing with link", "Sent from Android"],
                 "Drop 1": ["Some other thing", "Thing with link", "Sent from Android", "Tea"]}
        for typed, want in cases.items():
            with self.subTest(typed=typed):
                edit = relay.edit_list(items, typed)
                self.assertEqual((texts(edit.items), edit.added), (want, 0))

    def test_a_removal_that_matches_nothing_or_several_is_reported(self):
        items = [idea("Blue scarf"), idea("Red scarf"), idea("Tea")]
        edit = relay.edit_list(items, "remove unicorn\nremove scarf")
        self.assertEqual((texts(edit.items), edit.added, edit.not_found, edit.unclear),
                         (["Blue scarf", "Red scarf", "Tea"], 0, ["unicorn"], ["scarf"]))
        msg = mailer.wish_saved_message(EVENT, TRIO["Ann"], edit, 3, mailer.Thread(RELAY.address, "annwish2"))
        self.assertIn("Nothing on your list matches \u201cunicorn\u201d", msg["text"])
        self.assertIn("\u201cscarf\u201d matches more than one idea", msg["text"])

    def test_ideas_that_start_like_a_removal_stay_ideas(self):
        edit = relay.edit_list([idea("Tea")], "Drop earrings\nTake me to dinner\nRemovable wall stickers\nScratch-off map")
        self.assertEqual(texts(edit.items), ["Tea", "Drop earrings", "Take me to dinner", "Removable wall stickers",
                                             "Scratch-off map"])

    def test_the_list_has_a_limit(self):
        edit = relay.edit_list([idea(f"idea {i}") for i in range(24)], "x\ny\nz")
        self.assertEqual((len(edit.items), edit.added, edit.dropped), (25, 1, 2))

    def test_price_and_link_come_out_of_the_line(self):
        cases = {
            "Blue scarf - $25 - https://amazon.com/dp/B0ABC?ref=x.": idea("Blue scarf", "$25", "https://amazon.com/dp/B0ABC?ref=x"),
            "Kindle Paperwhite, about $150": idea("Kindle Paperwhite", "about $150"),
            "Lego set ($40-60)": idea("Lego set", "$40-60"),
            "Gift card for $25": idea("Gift card", "$25"),
            "Wool socks 20 dollars": idea("Wool socks", "20 dollars"),
            "Scarf (https://shop.example.com/a/b)": idea("Scarf", "", "https://shop.example.com/a/b"),
            "Mug www.target.com/p/mug": idea("Mug", "", "https://www.target.com/p/mug"),
            "Puzzle amazon.com/dp/B07XYZ": idea("Puzzle", "", "https://amazon.com/dp/B07XYZ"),
            "Anything from etsy.com": idea("Anything from etsy.com"),  # just a site: stays in the words
            "Book: Dune": idea("Book: Dune"),
        }
        for line, want in cases.items():
            with self.subTest(line=line):
                self.assertEqual(relay.parse_idea(line), want)

    def test_a_price_or_link_under_an_idea_goes_with_it(self):
        link = "https://www.amazon.com/Scarf/dp/B0ABC123?th=1&psc=1"
        edit = relay.edit_list([], f"Blue wool scarf\nPrice: $25\n{link}\nLego, about $50\n$12\nTea")
        self.assertEqual(edit.items, [idea("Blue wool scarf", "$25", link), idea("Lego", "about $50"), idea("$12"),
                                      idea("Tea")])
        self.assertEqual(relay.edit_list([], link).items, [idea("", "", link)])  # first line: an idea of its own

    def test_long_links_are_kept_whole(self):
        link = "https://www.amazon.com/dp/B0ABC123?" + "x=1&" * 120 + "end=1"
        [item] = relay.edit_list([], f"Headphones {link}").items
        self.assertEqual(item, idea("Headphones", "", link))
        [item] = relay.edit_list([], "Big " * 100).items
        self.assertTrue(item["text"].endswith("Big…") and len(item["text"]) <= relay.MAX_IDEA + 1)

    def test_saying_an_idea_again_adds_its_price_or_link(self):
        edit = relay.edit_list([idea("Puzzles"), idea("Tea", "$10")], "puzzles https://example.com/p/1\nTea $10")
        self.assertEqual(edit.items, [idea("Puzzles", "", "https://example.com/p/1"), idea("Tea", "$10")])
        self.assertEqual((edit.updated, edit.duplicates, edit.added, edit.changed), (1, 1, 0, True))

    def test_lists_saved_as_plain_text_still_load(self):
        self.assertEqual(relay.as_idea("Scarf $20 https://example.com/s/1"), idea("Scarf", "$20", "https://example.com/s/1"))
        self.assertEqual(relay.as_idea("$20"), idea("$20"))
        self.assertEqual(relay.as_idea(idea("x", "$1")), idea("x", "$1"))

    def test_over_budget(self):
        over = lambda price, budget="$30": mailer.over_budget(idea("x", price), budget)
        self.assertTrue(over("$45"))
        self.assertTrue(over("about $50"))
        self.assertFalse(over("$30"))
        self.assertFalse(over("$20-40"))  # could be in budget
        self.assertFalse(over("under $50"))
        self.assertFalse(over("$45", ""))
        self.assertFalse(over("$45", "Keep it small"))
        self.assertTrue(over("$45", "$20-30"))


class WishRouteTests(unittest.TestCase):
    def setUp(self):
        self.draw = dict(DRAW, tokens={n: dict(t, wish=n.split()[0].lower()[:3] + "wish2") for n, t in TOKENS.items()},
                         wish=dict(WISH_ON), lists={"Ben": [idea("Socks")]})

    def route(self, message):
        return relay.route(message, self.draw, relay_address=RELAY.address)

    def test_a_reply_edits_the_list_and_shows_it_back(self):
        request = mailer.wish_request_message(EVENT, TRIO["Ben"], [idea("Socks")], 3,
                                              mailer.Thread(RELAY.address, "benwish2"))
        self.assertIn("about $25", request["text"])  # shows how to add a price
        self.assertIn("The budget is $30.", request["text"])
        out = self.route(gmail_reply(request, "Puzzles\nremove 1", "ben@example.com"))
        self.assertEqual((out.kind, out.list_update), ("wish", ("Ben", [idea("Puzzles")])))
        [back] = out.emails
        self.assertEqual(back.email, "ben@example.com")
        self.assertIn("1. Puzzles", back.message["text"])
        self.assertIn("Add 2 more to reach 3.", back.message["text"])
        self.assertIn("[#benwish2]", back.message["subject"])

    def test_the_confirmation_flags_ideas_over_budget(self):
        request = mailer.wish_request_message(EVENT, TRIO["Ben"], [], 3, mailer.Thread(RELAY.address, "benwish2"))
        out = self.route(gmail_reply(request, "Drone $120\nSocks", "ben@example.com"))
        text = out.emails[0].message["text"]
        self.assertIn("2. Drone \u00b7 $120 (over budget)", text)
        self.assertIn("Number 2 is priced over the $30 budget.", text)

    def test_a_santa_can_ask_for_the_list(self):
        match = mailer.build_message(EVENT, TRIO["Ann"], TRIO["Ben"], mailer.Thread(RELAY.address, "annask22"),
                                     [idea("Socks")])
        self.assertIn("Ben's wish list so far:\n1. Socks", match["text"])
        out = self.route(gmail_reply(match, "list", "ann@example.com"))
        self.assertEqual((out.kind, out.list_seen), ("list", ("Ben", ["socks"])))
        [back] = out.emails
        self.assertEqual(back.email, "ann@example.com")
        self.assertIn("1. Socks", back.message["text"])
        self.assertNotIn("Ben", everything(back.message))
        self.draw["wish"] = dict(WISH_ON, on=False)
        self.assertEqual(self.route(gmail_reply(match, "list", "ann@example.com")).kind, "question")

    def test_the_button_asks_for_the_list(self):
        match = mailer.build_message(EVENT, TRIO["Ann"], TRIO["Ben"], mailer.Thread(RELAY.address, "annask22"), [])
        self.assertIn("Get the latest wish list", match["html"])
        request = mailto_request(match, "ann@example.com", body="list\n\nAnn Smith\n555-0100")  # a signature
        self.assertEqual(request["to"], RELAY.address)
        self.assertIn("[#annask22]", request["subject"])
        out = self.route(request)
        self.assertEqual(out.kind, "list")  # not held for the name in the signature, nor passed on
        self.assertEqual(out.emails[0].email, "ann@example.com")
        self.assertEqual(self.route(dict(request, text_body="")).kind, "list")
        self.draw["wish"] = dict(WISH_ON, on=False)
        out = self.route(request)
        self.assertEqual((out.kind, out.emails[0].email), ("notice", "ann@example.com"))

    def test_emails_to_a_santa_carry_the_button(self):
        answer = mailer.build_message(EVENT, TRIO["Cat Jones"], TRIO["Ann"], mailer.Thread(RELAY.address, "catask22"), [])
        out = self.route(gmail_reply(mailer.question_message(EVENT, TRIO["Ann"], "Tea?",
                                                             mailer.Thread(RELAY.address, "annans22")),
                                     "Yes please", "ann@example.com"))
        self.assertEqual(out.kind, "answer")
        self.assertIn("Get the latest wish list", out.emails[0].message["html"])
        self.assertIn("[#catask22]", mailto_request(out.emails[0].message, "cat@example.com")["subject"])
        out = self.route(gmail_reply(answer, "What size?", "cat@example.com"))
        self.assertEqual(out.kind, "question")
        self.assertIn("Get the latest wish list", out.emails[1].message["html"])  # the Santa's copy
        self.assertNotIn("wish list", out.emails[0].message["html"])  # the question itself
        self.draw["wish"] = dict(WISH_ON, on=False)
        out = self.route(gmail_reply(answer, "What size?", "cat@example.com"))
        self.assertNotIn("Get the latest wish list", out.emails[1].message["html"])

    def test_emails_show_how_to_reply(self):
        thread = mailer.Thread(RELAY.address, "benwish2")
        for reminder in (False, True):
            request = mailer.wish_request_message(EVENT, TRIO["Ben"], [], 3, thread, reminder=reminder)
            for example in ("How to reply", "Blue wool scarf, about $25", "remove 2 and 4", "remove blue wool scarf",
                            "Start over:", "      clear", "See your list:", "      list"):
                self.assertIn(example, request["text"])
            self.assertEqual(request["html"].count("font-family:Menlo"), 5)
            self.assertEqual(request["html"].count("text-indent:-1.5em"), 9)  # one per example line
        edit = relay.edit_list([], "New bike $25\nTea")
        saved = mailer.wish_saved_message(EVENT, TRIO["Ben"], edit, 3, thread)
        self.assertIn("remove tea", saved["text"])  # their own idea as the example
        self.assertIn("Tea $30 https://www.amazon.com/", saved["text"])
        santa = mailer.wish_list_message(EVENT, [idea("Tea")], mailer.Thread(RELAY.address, "annask22"))
        self.assertIn("Do you like dark or milk chocolate?", santa["text"])
        self.assertIn("Get their latest wish list:\n      list", santa["text"])
        self.assertNotIn("remove 2", santa["text"])
        match = mailer.build_message(EVENT, TRIO["Ann"], TRIO["Ben"], mailer.Thread(RELAY.address, "annask22"), [])
        self.assertIn("Do you like dark or milk chocolate?", match["text"])
        plain = mailer.build_message(EVENT, TRIO["Ann"], TRIO["Ben"], mailer.Thread(RELAY.address, "annask22"))
        self.assertNotIn("latest wish list", plain["text"])  # wish lists off: only how to ask

    def test_the_examples_do_what_they_say(self):
        items = relay.edit_list([], "\n".join(l for _, lines in mailer.list_examples([])[:1] for l in lines)).items
        self.assertEqual(items[:2], [idea("Blue wool scarf", "about $25"),
                                     idea("Lego flower bouquet", "$50", "https://www.lego.com/\u2026")])
        for line in ("remove 2", "remove 2 and 4", "remove blue wool scarf"):
            self.assertTrue(relay.edit_list(items, line).removed, line)
        self.assertTrue(relay.edit_list(items, "clear").cleared)
        self.assertFalse(relay.edit_list(items, "list").changed)

    def test_prices_and_links_show_in_the_list(self):
        link = "https://www.amazon.com/dp/B0ABC?a=1&b=2"
        items = [idea("Scarf", "$25", link), idea("", "", "https://example.com/p/9"), idea("Drone", "$120"),
                 idea("Tea https://tea.example.com/x/y.")]
        msg = mailer.wish_list_message(EVENT, items, mailer.Thread(RELAY.address, "annask22"))
        self.assertIn('<a href="https://www.amazon.com/dp/B0ABC?a=1&amp;b=2" style="color:#a8233a">See it on amazon.com</a>',
                      msg["html"])
        self.assertIn("See it on example.com</a>", msg["html"])
        self.assertIn("over budget", msg["html"])
        self.assertIn('<a href="https://tea.example.com/x/y"', msg["html"])
        self.assertIn(f"1. Scarf \u00b7 $25\n   {link}\n2. https://example.com/p/9\n3. Drone \u00b7 $120 (over budget)",
                      msg["text"])

    def test_an_update_marks_whats_new(self):
        thread = mailer.Thread(RELAY.address, "annask22")
        items = [idea("Socks"), idea("Tea"), idea("Puzzles")]
        msg = mailer.wish_list_message(EVENT, items, thread, seen=["socks"])
        self.assertIn("Your match added 2 new ideas", msg["text"])
        self.assertIn("1. Socks\n2. Tea (new)\n3. Puzzles (new)", msg["text"])
        self.assertEqual(msg["html"].count(">NEW</span>"), 2)
        self.assertIn("updated their wish list:", mailer.wish_list_message(EVENT, items[:1], thread, seen=["socks", "tea"])["text"])
        self.assertIn("cleared their wish list", mailer.wish_list_message(EVENT, [], thread, seen=["socks"])["text"])
        self.assertNotIn("(new)", mailer.wish_list_message(EVENT, items, thread)["text"])


class WishAppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.dat"
        self.sender, self.inbound = Recorder(), FakeInbound()
        self.now, self.hour = 1_800_000_000.0, 12

    def make(self):
        return santa_app.App(config=SANDBOX, send=self.sender, gap=0, relay_config=RELAY, inbound=self.inbound,
                             store=Store(self.path), clock=lambda: self.now, local_hour=lambda t: self.hour)

    def start(self, wish=WISH_ON):
        app = self.make()
        data = app.new_draw({"event": {"name": "Smith Family"}, "people": ROWS, "wish": wish})
        return app, data

    def emails(self, email, subject_part):
        return [m for m in self.sender.to(email) if subject_part in m["subject"]]

    def santa_of(self, email):
        """(santa's email, that santa's match email)"""
        for name in NAMES:
            match = self.emails(f"{name.lower()}@example.com", "your match is inside")[0]
            if re.search(r"Secret Santa for (.+)\.\n", match["text"]).group(1).lower() + "@example.com" == email:
                return f"{name.lower()}@example.com", match
        raise AssertionError(email)

    def test_everyone_is_asked_for_a_list_with_their_match(self):
        app, data = self.start()
        self.assertTrue(data["wish"])
        for name in NAMES:
            email = f"{name.lower()}@example.com"
            [match] = self.emails(email, "your match is inside")
            self.assertIn("is making a wish list", match["text"])
            [request] = self.emails(email, "your wish list")
            self.assertIn("they'd love at least 3", request["text"])
        self.assertEqual(app.status()["active"]["lists"]["Ann"], {"ideas": 0, "reminded": 0})

    def test_lists_reach_the_santa_once_they_settle(self):
        app, _ = self.start()
        [request] = self.emails("ben@example.com", "your wish list")
        santa_email, _ = self.santa_of("ben@example.com")
        self.sender.sent.clear()
        self.inbound.add(gmail_reply(request, "Socks\nPuzzles", "ben@example.com"))
        app.poll_once()
        self.assertEqual(len(self.emails("ben@example.com", "your wish list")), 1)
        self.assertEqual(self.sender.to(santa_email), [])  # not yet: Ben may still be adding
        self.now += 120
        self.inbound.add(gmail_reply(request, "Tea", "ben@example.com"))
        app.poll_once()
        self.now += santa_app.LIST_QUIET - 1
        app.poll_once()
        self.assertEqual(self.sender.to(santa_email), [])
        self.now += 2
        app.poll_once()
        [update] = self.sender.to(santa_email)
        self.assertIn("1. Socks (new)\n2. Puzzles (new)\n3. Tea (new)", update["text"])
        self.assertNotIn("Ben", everything(update))
        app.poll_once()
        self.assertEqual(len(self.sender.to(santa_email)), 1)
        self.assertEqual(app.status()["active"]["lists"]["Ben"]["ideas"], 3)
        self.assertEqual(self.make().status()["active"]["lists"]["Ben"]["ideas"], 3)  # saved

    def test_asking_for_the_list_resets_whats_new(self):
        app, _ = self.start()
        [request] = self.emails("ben@example.com", "your wish list")
        santa_email, match = self.santa_of("ben@example.com")
        self.inbound.add(gmail_reply(request, "Socks\nPuzzles $20 https://example.com/p/2", "ben@example.com"))
        app.poll_once()
        self.sender.sent.clear()
        self.inbound.add(mailto_request(match, santa_email))  # the Santa taps the button before the update
        app.poll_once()
        [got] = self.sender.to(santa_email)
        self.assertIn("2. Puzzles \u00b7 $20\n   https://example.com/p/2", got["text"])
        self.now += santa_app.LIST_QUIET + 1
        app.poll_once()
        self.assertEqual(len(self.sender.to(santa_email)), 1)  # no repeat: they have it already
        self.inbound.add(gmail_reply(request, "Tea", "ben@example.com"))
        app.poll_once()
        self.now += santa_app.LIST_QUIET + 1
        app.poll_once()
        update = self.sender.to(santa_email)[-1]
        self.assertIn("1. Socks\n2. Puzzles \u00b7 $20\n   https://example.com/p/2\n3. Tea (new)", update["text"])
        self.assertEqual(self.make()._draws[app._active]["list_sent"]["Ben"], ["socks", "puzzles", "tea"])

    def test_a_learned_signature_is_saved(self):
        app, _ = self.start()
        [request] = self.emails("ben@example.com", "your wish list")
        self.inbound.add(apple_reply(request, "Socks", SIG, "ben@example.com"))
        self.inbound.add(apple_reply(request, "Tea", SIG, "ben@example.com"))
        app.poll_once()
        self.assertEqual(texts(app._draws[app._active]["lists"]["Ben"]), ["Socks", "Tea"])
        again = self.make()
        self.inbound.add(apple_reply(request, "Puzzles", SIG, "ben@example.com"))
        again.poll_once()
        self.assertEqual(texts(again._draws[again._active]["lists"]["Ben"]), ["Socks", "Tea", "Puzzles"])

    def test_lists_saved_as_plain_text_still_load(self):
        self.start()
        saved = Store(self.path).load()
        saved["draw"]["lists"] = {"Ben": ["Socks $5", "https://example.com/p/1"]}
        del saved["draw"]["list_sent"]
        Store(self.path).save(saved)
        again = self.make()
        record = again._draws[again._active]
        self.assertEqual(record["lists"]["Ben"], [idea("Socks", "$5"), idea("", "", "https://example.com/p/1")])
        self.assertEqual(record["list_sent"], {})

    def test_reminders_follow_the_schedule(self):
        app, _ = self.start()
        [request] = self.emails("ann@example.com", "your wish list")
        self.inbound.add(gmail_reply(request, "a\nb\nc", "ann@example.com"))
        self.sender.sent.clear()
        app.poll_once()
        reminders = lambda: [e for _, e, m in self.sender.sent if "reminder" in m["subject"]]
        self.now += 3 * santa_app.DAY - 60
        app.poll_once()
        self.assertEqual(reminders(), [])
        self.now += 120
        self.hour = 22  # too late in the day
        app.poll_once()
        self.assertEqual(reminders(), [])
        self.hour = 10
        app.poll_once()
        self.assertEqual(sorted(reminders()), sorted(f"{n.lower()}@example.com" for n in NAMES if n != "Ann"))
        [one] = self.emails("ben@example.com", "a reminder about your wish list")
        self.assertIn("could you add at least 3 more?", one["text"])
        app.poll_once()
        self.assertEqual(len(reminders()), 5)  # not again until 3 more days
        self.now += 3 * santa_app.DAY
        app.poll_once()
        self.now += 3 * santa_app.DAY
        app.poll_once()
        self.assertEqual(len(reminders()), 10)  # stopped at the most, 2 each
        self.assertEqual(app.status()["active"]["lists"]["Ben"]["reminded"], 2)

    def test_remind_now_and_changing_the_settings(self):
        app, data = self.start()
        self.sender.sent.clear()
        self.assertEqual(sorted(app.remind_now({"draw_id": data["draw_id"]})["reminded"]), sorted(NAMES))
        app.update_wish({"draw_id": data["draw_id"], "wish": {"on": True, "min": 0, "every_days": 99}})
        self.assertEqual(app.status()["active"]["wish"], {"on": True, "min": 0, "every_days": 14, "max_reminders": 3})
        with self.assertRaises(santa_app.BadRequest):
            app.remind_now({"draw_id": data["draw_id"]})
        self.now += 30 * santa_app.DAY
        self.sender.sent.clear()
        app.poll_once()
        self.assertEqual(self.sender.sent, [])

    def test_wish_lists_stay_off_without_the_relay_or_when_unticked(self):
        _, data = self.start(wish=dict(WISH_ON, on=False))
        self.assertFalse(data["wish"])
        self.assertEqual(self.emails("ann@example.com", "your wish list"), [])
        app = santa_app.App(config=SANDBOX, send=self.sender, gap=0)
        self.assertFalse(app.new_draw({"people": ROWS, "wish": WISH_ON})["wish"])

    def test_a_draw_saved_before_wish_lists_gets_wish_codes(self):
        app, _ = self.start()
        saved = Store(self.path).load()
        for pair in saved["draw"]["tokens"].values():
            del pair["wish"]
        for key in ("wish", "lists", "list_changed", "list_sent", "reminders", "signatures"):
            del saved["draw"][key]
        Store(self.path).save(saved)
        again = self.make()
        self.assertFalse(again.status()["active"]["wish"]["on"])
        tokens = again._draws[again._active]["tokens"]
        self.assertTrue(all(set(pair) == {"ask", "ans", "wish"} for pair in tokens.values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
