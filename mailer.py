"""Email through Mailtrap's sending API, or a dry run when it isn't set up.

Modes, from the environment:
  dry run  MAILTRAP_API_TOKEN or MAILTRAP_FROM_EMAIL missing: nothing is sent
  sandbox  both set, plus MAILTRAP_INBOX_ID: emails land in that Mailtrap test inbox, not with people
  live     both set, no MAILTRAP_INBOX_ID: real emails (the from address must be on a verified domain)
"""

from __future__ import annotations

import html
import json
import re
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from santa import Person

LIVE_URL = "https://send.api.mailtrap.io/api/send"
SANDBOX_URL = "https://sandbox.api.mailtrap.io/api/send/{inbox_id}"


class SendError(Exception):
    pass


@dataclass(frozen=True)
class MailConfig:
    token: str = ""
    from_email: str = ""
    from_name: str = "Secret Santa"
    inbox_id: str = ""

    @classmethod
    def from_env(cls, env=None) -> "MailConfig":
        env = os.environ if env is None else env
        return cls(
            token=env.get("MAILTRAP_API_TOKEN", "").strip(),
            from_email=env.get("MAILTRAP_FROM_EMAIL", "").strip(),
            from_name=env.get("MAILTRAP_FROM_NAME", "").strip() or "Secret Santa",
            inbox_id=env.get("MAILTRAP_INBOX_ID", "").strip(),
        )

    @property
    def mode(self) -> str:
        if not (self.token and self.from_email):
            return "dry_run"
        return "sandbox" if self.inbox_id else "live"

    @property
    def url(self) -> str:
        return SANDBOX_URL.format(inbox_id=self.inbox_id) if self.mode == "sandbox" else LIVE_URL

    def describe(self) -> dict:
        if self.mode == "dry_run":
            missing = [n for n, v in (("MAILTRAP_API_TOKEN", self.token),
                                      ("MAILTRAP_FROM_EMAIL", self.from_email)) if not v]
            return {"mode": "dry_run", "label": "Dry run: draws and checks, sends nothing", "missing": missing}
        if self.mode == "sandbox":
            return {"mode": "sandbox", "label": f"Mailtrap test inbox {self.inbox_id}",
                    "from_email": self.from_email, "inbox_id": self.inbox_id}
        return {"mode": "live", "label": f"Live: real emails from {self.from_email}",
                "from_email": self.from_email}


@dataclass(frozen=True)
class Event:
    name: str = "Secret Santa"
    budget: str = ""
    date: str = ""
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "Event":
        def text(key: str, limit: int) -> str:
            return str(raw.get(key) or "").strip()[:limit]
        return cls(name=text("name", 120) or "Secret Santa", budget=text("budget", 60),
                   date=text("date", 60), note=text("note", 2000))


# Every email the relay sends starts with this line. A reply is cut at it, so the quoted email
# under someone's question is never passed on.
MARKER = "Reply above this line"
# Asks vacation responders not to answer, so two out-of-office replies can't bounce off each other.
RELAY_HEADERS = {"Auto-Submitted": "auto-generated"}


@dataclass(frozen=True)
class Thread:
    """Where a reply goes: the relay's inbound address, and the code that says which conversation it is."""
    address: str
    token: str

    @property
    def tag(self) -> str:
        return f"[#{self.token}]"


def build_message(event: Event, giver: Person, receiver: Person, thread: Thread | None = None,
                  wishes: list[dict] | None = None) -> dict:
    """Subject, plain text and HTML for one giver. The subject leaves the name out, so a lock-screen
    preview doesn't give it away. With a thread, replying to it asks the receiver a question. With
    wish lists on, `wishes` is the receiver's list so far (None when they're off)."""
    details = []
    if receiver.ideas:
        details.append((f"Gift ideas from {receiver.name}", receiver.ideas))
    if event.budget:
        details.append(("Budget", event.budget))
    if event.date:
        details.append(("Gift exchange", event.date))
    ask = (f"Questions for {receiver.name}? Reply to this email. We'll pass it on without your name, and "
           "the answer comes back to you here. Don't sign it: a question with your name in it is held back.")
    if wishes is not None:
        wish_lead = (f"{receiver.name}'s wish list so far:" if wishes else
                     f"{receiver.name} is making a wish list. It'll come to you here as it fills in.")

    text = [f"{MARKER} to ask a question.", ""] if thread else []
    text += [f"Hi {giver.name},", "", f"You're the Secret Santa for {receiver.name}.", ""]
    text += [f"{label}: {value}" for label, value in details]
    if event.note:
        text += ["", event.note]
    if wishes is not None:
        text += ["", wish_lead, *_ideas_text(wishes, event.budget)]
    if thread:
        text += ["", ask]
    if thread:
        how_text, how_html = _examples(SANTA_EXAMPLES if wishes is not None else SANTA_EXAMPLES[:1])
        text += ["", *how_text]
    text += ["", "Keep it secret!"]

    e = html.escape
    rows = "".join(
        f'<tr><td style="padding:4px 16px 4px 0;color:#6f675e;vertical-align:top">{e(label)}</td>'
        f'<td style="padding:4px 0">{e(value)}</td></tr>' for label, value in details)
    note = f'<p style="margin:20px 0 0">{_lines(event.note)}</p>' if event.note else ""
    inner = (
        f'<p style="margin:0 0 20px">Hi {e(giver.name)},</p>'
        '<p style="margin:0;font-size:18px">You\'re the Secret Santa for</p>'
        f'<p style="margin:4px 0 24px;font-size:30px;font-weight:bold;color:#a8233a">{e(receiver.name)}</p>'
        f'<table style="border-collapse:collapse;font-size:15px">{rows}</table>{note}'
        + (f'<p style="margin:24px 0 8px">{e(wish_lead)}</p>{_ideas_html(wishes, event.budget)}'
           if wishes is not None else "")
        + (f'<p style="margin:24px 0 16px">{e(ask)}</p>' + how_html if thread else "")
        + (_list_button(thread) if thread and wishes is not None else "")
        + '<p style="margin:28px 0 0;color:#6f675e">Keep it secret!</p>')
    marker = f"{MARKER} to ask a question." if thread else ""
    return _message(f"{event.name}: your match is inside", text, _shell(event.name, inner, marker, thread), thread)


def question_message(event: Event, receiver: Person, question: str, thread: Thread) -> dict:
    """A Santa's question, as the person they drew gets it."""
    after = "Reply to this email to answer. It goes to your Secret Santa, who stays a secret."
    text = [f"{MARKER} to answer.", "", f"Hi {receiver.name},", "", "Your Secret Santa asks:", "",
            *_quoted(question), "", after]
    inner = (_p(f"Hi {receiver.name},") + _p("Your Secret Santa asks:") + _quote(question) + _p(after))
    return _message(f"{event.name}: a question from your Secret Santa", text,
                    _shell(event.name, inner, f"{MARKER} to answer.", thread), thread)


# Emails to a Santa call the person they drew "your match", never by name, so a lock-screen preview
# can't give the match away. The match email is the one exception, as it always was.
AGAIN = f"{MARKER} to ask your match something else."


def sent_message(event: Event, question: str, thread: Thread, dropped_files: int = 0,
                 list_link: bool = False) -> dict:
    """Tells a Santa their question went, and shows exactly what was passed on. With `list_link`
    (wish lists on) it carries the button for the latest wish list."""
    after = ["The answer will come to you here. Reply to ask something else."]
    if dropped_files:
        after.append("Attachments aren't passed on, only the text.")
    lead = "Sent to your match, without your name:"
    text = [AGAIN, "", lead, "", *_quoted(question), "", *after, *(["", LIST_TEXT] if list_link else [])]
    inner = (_p(lead) + _quote(question) + "".join(_p(a) for a in after)
             + (_list_button(thread) if list_link else ""))
    return _message(f"{event.name}: your question was sent", text, _shell(event.name, inner, AGAIN, thread), thread)


def answer_message(event: Event, answer: str, thread: Thread, files: int = 0, list_link: bool = False) -> dict:
    """The answer, as the Santa gets it."""
    after = []
    if files:
        after.append("They attached something too, but only the text is passed on.")
    after.append("Reply to ask something else. Your name stays hidden.")
    lead = "Your match answered:"
    text = [AGAIN, "", lead, "", *_quoted(answer), "", *after, *(["", LIST_TEXT] if list_link else [])]
    inner = (_p(lead) + _quote(answer) + "".join(_p(a) for a in after)
             + (_list_button(thread) if list_link else ""))
    return _message(f"{event.name}: your match answered", text, _shell(event.name, inner, AGAIN, thread), thread)


def held_message(event: Event, question: str, word: str, thread: Thread) -> dict:
    """A question that would have given the Santa away, sent back to them."""
    lead = (f"Your message has \u201c{word}\u201d in it, which could give you away, so it wasn't sent. "
            "This is what it said:")
    after = ("Reply with it reworded. If you didn't type that, it's probably your email's signature or the "
             "quoted email under your question. A signature your email adds by itself is fine: send the "
             "question again, reworded a little, and once two of your emails end the same way, that part "
             "is left off.")
    text = [f"{MARKER} to try again.", "", lead, "", *_quoted(question), "", after]
    inner = _p(lead) + _quote(question) + _p(after)
    return _message(f"{event.name}: your question wasn't sent", text,
                    _shell(event.name, inner, f"{MARKER} to try again.", thread), thread)


# "How to reply" boxes: a labelled example for each thing a reply can do.

def list_examples(items: list[dict]) -> list[tuple[str, list[str]]]:
    """For someone making a wish list. Uses one of their own ideas where it can."""
    mine = next((i["text"] for i in reversed(items) if i["text"] and len(i["text"]) <= 30), "Blue wool scarf")
    return [
        ("Add ideas, one per line. A price and a link are optional:",
         ["Blue wool scarf, about $25", "Lego flower bouquet $50 https://www.lego.com/\u2026", "Any mystery novel"]),
        ("Add a price or link to an idea already on your list by typing it again with them:",
         [f"{mine} $30 https://www.amazon.com/\u2026"]),
        ("Take ideas off, by number or by name:", ["remove 2", "remove 2 and 4", f"remove {mine.lower()}"]),
        ("Start over:", ["clear"]),
        ("See your list:", ["list"]),
    ]


SANTA_EXAMPLES = [
    ("Ask your match a question by replying with it. Don't sign it:", ["Do you like dark or milk chocolate?"]),
    ("Get their latest wish list:", ["list"]),
]


def _examples(groups: list[tuple[str, list[str]]]) -> tuple[list[str], str]:
    """The "How to reply" box, as plain text lines and as HTML."""
    e = html.escape
    text = ["How to reply:"]
    parts = ['<p style="margin:26px 0 0;font-size:13px;letter-spacing:.08em;text-transform:uppercase;'
             'color:#6f675e">How to reply</p>']
    for label, lines in groups:
        text += ["", f"  {label}", *[f"      {line}" for line in lines]]
        parts.append(
            f'<p style="margin:12px 0 4px;font-size:15px">{e(label)}</p>'
            '<div style="padding:8px 12px;background:#f5f0e8;border-left:3px solid #d8cfc2;'
            'font-family:Menlo,Consolas,monospace;font-size:14px;line-height:1.6;word-break:break-word">'
            # a line too long for a phone wraps with its second half indented, so it still reads as one line
            + "".join(f'<div style="padding-left:1.5em;text-indent:-1.5em">{e(line)}</div>' for line in lines)
            + "</div>")
    return text, "".join(parts)


def wish_request_message(event: Event, person: Person, items: list[dict], min_ideas: int, thread: Thread,
                         reminder: bool = False) -> dict:
    """Asks someone for gift ideas (or, as a reminder, for more of them)."""
    have = len(items)
    if reminder:
        lead = (f"Your Secret Santa would love a few more gift ideas. You have {have} so far"
                + (f"; could you add at least {min_ideas - have} more?" if min_ideas > have else "."))
    else:
        lead = ("Help your Secret Santa: reply with gift ideas, one per line. "
                "Only your Secret Santa sees your list"
                + (f", and they'd love at least {min_ideas}." if min_ideas else "."))
    paras = [f"Hi {person.name},", lead]
    if reminder:
        paras.append("Reply with ideas, one per line.")
    if event.budget:
        paras.append(f"The budget is {budget_label(event.budget)}.")
    text = [f"{MARKER} with your ideas.", "", *[line for para in paras for line in (para, "")]]
    inner = "".join(_p(para) for para in paras)
    if items:
        text += ["Your list so far:", *_ideas_text(items, event.budget), ""]
        inner += _p("Your list so far:") + _ideas_html(items, event.budget)
    how_text, how_html = _examples(list_examples(items))
    text += how_text
    inner += how_html
    subject = f"{event.name}: {'a reminder about ' if reminder else ''}your wish list"
    return _message(subject, text, _shell(event.name, inner, f"{MARKER} with your ideas.", thread), thread)


def wish_saved_message(event: Event, person: Person, edit, min_ideas: int, thread: Thread) -> dict:
    """Shows someone their wish list after a reply. `edit` is a relay.ListEdit."""
    def n(count: int, word: str) -> str:
        return f"{count} {word}{'' if count == 1 else 's'}"
    done = []
    if edit.unsigned:
        done.append("Your email adds a signature by itself, and its lines had gone on your list as ideas. "
                    "They're off now, and it'll be left off from here on.")
    if edit.cleared:
        done.append("Cleared your list.")
    if edit.removed:
        done.append(f"Took off {n(edit.removed, 'idea')}.")
    if edit.added:
        done.append(f"Added {n(edit.added, 'idea')}.")
    if edit.updated:
        done.append(f"Added a price or link to {n(edit.updated, 'idea')} already on it.")
    if edit.bad_numbers:
        done.append(f"There's no number {', '.join(map(str, edit.bad_numbers))} on your list.")
    for name in edit.not_found:
        done.append(f"Nothing on your list matches \u201c{name}\u201d, so nothing came off for it.")
    for name in edit.unclear:
        done.append(f"\u201c{name}\u201d matches more than one idea, so nothing came off for it. "
                    "Reply \u201cremove\u201d with the idea's number instead.")
    if edit.duplicates:
        done.append(f"{n(edit.duplicates, 'idea')} {'was' if edit.duplicates == 1 else 'were'} already on it.")
    if edit.dropped:
        done.append(f"The list holds 25 ideas, so {edit.dropped} didn't fit.")
    paras = [" ".join(done) or "Here's your wish list."]
    items = edit.items
    tail = []
    if min_ideas > len(items):
        tail.append(f"Add {min_ideas - len(items)} more to reach {min_ideas}.")
    over = [i for i, idea in enumerate(items, 1) if over_budget(idea, event.budget)]
    if over:
        tail.append(f"{'Number' if len(over) == 1 else 'Numbers'} {_and(over)} {'is' if len(over) == 1 else 'are'} "
                    f"priced over the {budget_label(event.budget)} budget. That's fine, but a cheaper idea or two helps.")
    if edit.changed:
        tail.append("Your Secret Santa will get the updated list.")
    how_text, how_html = _examples(list_examples(items))
    lead = "Your list now:" if items else "Your list is empty."
    text = [f"{MARKER} to add more.", "", *paras, "", lead, *_ideas_text(items, event.budget), "",
            *[line for t in tail for line in (t, "")], *how_text]
    inner = ("".join(_p(para) for para in paras) + _p(lead) + _ideas_html(items, event.budget)
             + "".join(_p(t) for t in tail) + how_html)
    return _message(f"{event.name}: your wish list", text, _shell(event.name, inner, f"{MARKER} to add more.", thread),
                    thread)


def wish_list_message(event: Event, items: list[dict], thread: Thread, seen: list[str] | None = None) -> dict:
    """A Santa's copy of their match's wish list. Like every email to a Santa, it doesn't name the match.
    `seen` is the list as the Santa last got it (idea_key of each), for an update that marks what's new."""
    new = set() if seen is None else {i for i, idea in enumerate(items) if idea_key(idea) not in set(seen)}
    if not items:
        lead = "Your match cleared their wish list." if seen else "Your match hasn't added any ideas yet."
    elif seen is None:
        lead = "Your match's wish list:"
    elif new:
        lead = f"Your match added {len(new)} new {'idea' if len(new) == 1 else 'ideas'} to their wish list:"
    else:
        lead = "Your match updated their wish list:"
    after = "Reply to ask them about any of it. Your name stays hidden."
    how_text, how_html = _examples(SANTA_EXAMPLES)
    text = [AGAIN, "", lead, *_ideas_text(items, event.budget, new), "", after, "", *how_text]
    inner = _p(lead) + _ideas_html(items, event.budget, new) + _p(after) + how_html + _list_button(thread)
    return _message(f"{event.name}: your match's wish list", text, _shell(event.name, inner, AGAIN, thread), thread)


def notice_message(event: Event, subject: str, paragraphs: list[str], thread: Thread | None = None,
                   reply_to: str = "") -> dict:
    """A short note from the relay: why something wasn't passed on."""
    marker = f"{MARKER}." if thread else ""
    text = ([marker, ""] if marker else []) + [line for para in paragraphs for line in (para, "")][:-1]
    message = _message(f"{event.name}: {subject}", text,
                       _shell(event.name, "".join(_p(para) for para in paragraphs), marker, thread), thread)
    if reply_to and not thread:
        message["reply_to"] = reply_to
        message["headers"] = dict(RELAY_HEADERS)
    return message


def _message(subject: str, text: list[str], body: str, thread: Thread | None) -> dict:
    if thread:
        text = text + ["", f"Ref {thread.tag}"]
    message = {"subject": f"{subject} {thread.tag}" if thread else subject, "text": "\n".join(text), "html": body}
    if thread:
        message["reply_to"] = thread.address
        message["headers"] = dict(RELAY_HEADERS)
    return message


def _shell(event_name: str, inner: str, marker: str = "", thread: Thread | None = None) -> str:
    e = html.escape
    top = f'<p style="margin:0 0 18px;font-size:12px;color:#a39a8f">{e(marker)}</p>' if marker else ""
    ref = f'<p style="margin:28px 0 0;font-size:12px;color:#a39a8f">Ref {e(thread.tag)}</p>' if thread else ""
    return (
        '<div style="font-family:Georgia,serif;max-width:480px;margin:0 auto;padding:28px 24px;'
        f'color:#2a2622;background:#fffdf9">{top}'
        f'<p style="margin:0 0 4px;font-size:13px;letter-spacing:.08em;text-transform:uppercase;'
        f'color:#6f675e">{e(event_name)}</p>{inner}{ref}</div>')


def _lines(text: str) -> str:
    return html.escape(text).replace("\n", "<br>")


def _p(text: str) -> str:
    return f'<p style="margin:0 0 16px">{_lines(text)}</p>'


def _quote(text: str) -> str:
    return ('<div style="margin:0 0 20px;padding:12px 16px;border-left:3px solid #a8233a;background:#f5f0e8;'
            f'font-size:17px">{_lines(text)}</div>')


# ---- wish lists: ideas are {"text", "price", "link"}, as relay.parse_idea makes them

def idea_key(idea: dict) -> str:
    """What makes two ideas the same one: the words, or the link when there are none."""
    return idea["text"].casefold() or idea["link"].lower()


def budget_label(budget: str) -> str:
    """The budget for a sentence: "30" reads as "$30"; anything else as typed."""
    budget = budget.strip()
    return f"${budget}" if re.fullmatch(r"\d+(?:\.\d{1,2})?", budget) else budget


def over_budget(idea: dict, budget: str) -> bool:
    """True when the idea's price is clearly above the event's budget ("$25", "$20-30", "about 40").
    "Under $50" says nothing about how far under, so it's never flagged."""
    def amounts(text: str) -> list[float]:
        return [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text or "")]
    limit, price = amounts(budget), amounts(idea.get("price", ""))
    if not (limit and price) or re.match(r"(?:under|less than|up to)\b", idea["price"], re.I):
        return False
    return min(price) > max(limit)


def _ideas_text(items: list[dict], budget: str = "", new: set[int] = frozenset()) -> list[str]:
    lines = []
    for i, idea in enumerate(items):
        head = idea["text"] or idea["link"]
        if idea["price"]:
            head += f" \u00b7 {idea['price']}" + (" (over budget)" if over_budget(idea, budget) else "")
        lines.append(f"{i + 1}. {head}" + (" (new)" if i in new else ""))
        if idea["text"] and idea["link"]:
            lines.append(f"   {idea['link']}")
    return lines


def _ideas_html(items: list[dict], budget: str = "", new: set[int] = frozenset()) -> str:
    if not items:
        return ""
    e = html.escape
    rows = []
    for i, idea in enumerate(items):
        parts = []
        if i in new:
            parts.append('<span style="font-size:11px;font-weight:bold;letter-spacing:.06em;color:#fff;'
                         'background:#2f6b4f;border-radius:3px;padding:1px 5px;margin-right:6px">NEW</span>')
        link = (f'<a href="{e(idea["link"])}" style="color:#a8233a">See it on {e(_site(idea["link"]))}</a>'
                if idea["link"] else "")
        parts.append(_linked(idea["text"]) if idea["text"] else link)
        if idea["price"]:
            parts.append(f' <span style="color:#6f675e;white-space:nowrap">\u00b7 {e(idea["price"])}</span>')
            if over_budget(idea, budget):
                parts.append(' <span style="font-size:13px;color:#a8233a;white-space:nowrap">over budget</span>')
        if idea["text"] and link:
            parts.append(f'<br><span style="font-size:15px">{link}</span>')
        rows.append(f'<li style="margin:0 0 10px">{"".join(parts)}</li>')
    return f'<ol style="margin:0 0 20px;padding-left:24px;font-size:17px">{"".join(rows)}</ol>'


def _site(link: str) -> str:
    host = urllib.parse.urlsplit(link).hostname or link
    return host[4:] if host.startswith("www.") else host


def _and(numbers: list[int]) -> str:
    words = [str(n) for n in numbers]
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


# A Santa's way to get the latest list without typing: a mailto link to the relay. The subject
# carries their code, and the relay answers any email with this phrase in its subject with the list.
LIST_REQUEST = "Send me the latest wish list"
LIST_TEXT = "For the latest wish list any time, reply \u201clist\u201d."


def list_request_link(thread: Thread) -> str:
    query = urllib.parse.urlencode({"subject": f"{LIST_REQUEST} {thread.tag}", "body": "list"},
                                   quote_via=urllib.parse.quote)
    return f"mailto:{thread.address}?{query}"


def _list_button(thread: Thread) -> str:
    return (f'<p style="margin:4px 0 6px"><a href="{html.escape(list_request_link(thread))}" '
            'style="display:inline-block;padding:10px 16px;border:1px solid #a8233a;border-radius:6px;'
            'color:#a8233a;text-decoration:none;font-size:15px">Get the latest wish list</a></p>'
            '<p style="margin:0 0 16px;font-size:13px;color:#6f675e">It opens a short email: send it as it is, '
            'and the list comes right back. Or reply \u201clist\u201d to any of these emails.</p>')


def _linked(text: str) -> str:
    """Escape `text`, making web addresses in it clickable."""
    return re.sub(r"https?://[^\s<]+[^\s<.,;:!?)\]'\"]",
                  lambda m: f'<a href="{m.group(0)}" style="color:#a8233a">{m.group(0)}</a>', html.escape(text))


def _quoted(text: str) -> list[str]:
    return [f"> {line}" if line else ">" for line in text.split("\n")]


def send(config: MailConfig, to_name: str, to_email: str, message: dict, *,
         opener=urllib.request.urlopen, sleep=time.sleep, retries: int = 3) -> str:
    """Send one email and return Mailtrap's message id. Waits and retries when rate limited.
    `message` has subject, text and html, and optionally reply_to (an address) and headers."""
    payload = {
        "from": {"email": config.from_email, "name": config.from_name},
        "to": [{"email": to_email, "name": to_name}],
        "subject": message["subject"],
        "text": message["text"],
        "html": message["html"],
        "category": "Secret Santa",
    }
    if message.get("reply_to"):
        payload["reply_to"] = {"email": message["reply_to"], "name": config.from_name}
    if message.get("headers"):
        payload["headers"] = dict(message["headers"])
    request = urllib.request.Request(
        config.url, data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {config.token}", "Content-Type": "application/json",
                 "Accept": "application/json", "User-Agent": "secret-santa/1.0"})
    for attempt in range(retries + 1):
        try:
            with opener(request, timeout=20) as response:
                body = json.loads(response.read() or b"{}")
            ids = body.get("message_ids") or []
            return ids[0] if ids else ""
        except urllib.error.HTTPError as err:
            detail = _error_detail(err)
            if err.code == 429 and attempt < retries:
                sleep(_retry_after(err, attempt))
                continue
            raise SendError(f"Mailtrap said {err.code}: {detail}") from None
        except urllib.error.URLError as err:
            raise SendError(f"Couldn't reach Mailtrap: {err.reason}") from None
    raise SendError("Mailtrap kept rate limiting.")  # not reached


def _retry_after(err: urllib.error.HTTPError, attempt: int) -> float:
    try:
        return min(float(err.headers.get("Retry-After", "")), 30.0)
    except (TypeError, ValueError):
        return 2.0 * 2 ** attempt


def _error_detail(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read().decode("utf-8", "replace")
    except Exception:
        return err.reason or "no details"
    try:
        data = json.loads(raw)
    except ValueError:
        return raw.strip()[:200] or str(err.reason)
    errors = data.get("errors") or data.get("error")
    if isinstance(errors, list):
        return "; ".join(str(x) for x in errors)
    return str(errors or raw)[:200]
