"""The question relay: a Santa emails the person they drew, that person answers, and nobody learns who
the Santa is. Mailtrap sits in the middle both ways.

How it works:
  - When the relay is on, each email the app sends has Reply-To set to a Mailtrap inbound inbox and a
    code like [#k7m2p9xq] in the subject. Each person has two codes: "ask" for questions to the person
    they drew, and "ans" for answers to their own Santa.
  - The app polls the inbound inbox over HTTPS. Only outgoing connections are needed, so it works from
    a home server that nothing on the internet can reach.
  - From each reply it keeps only the newly typed text, then sends that on from the app's own address.
  - A question with the Santa's name or email in it is held back, and the Santa is told why.
  - Wish lists ride the same relay: each person has a third code, "wish". Replying with ideas (one per
    line, "remove 2", "clear") edits their list, and their Santa gets the list once it settles. A
    price or link typed with an idea is kept with it.

Settings, from the environment:
  MAILTRAP_INBOUND_INBOX_ID   the inbound inbox's id (Mailtrap: Inbound > the inbox)
  MAILTRAP_INBOUND_ADDRESS    its address, like secret-santa-1a2b3c4d@inbound-mailtrap.io, or one on your
                              own domain (secret-santa@example.com) once its MX records point at Mailtrap
  MAILTRAP_INBOUND_TOKEN      optional; defaults to MAILTRAP_API_TOKEN
  RELAY_POLL_SECONDS          optional; how often to check for replies (default 60)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Callable

import mailer
from santa import Person

INBOUND_URL = "https://mailtrap.io/api/inbound/inboxes/{inbox_id}/messages"
TOKEN_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i
TOKEN_RE = re.compile(r"\[#([a-z0-9]{8})\]", re.I)
MAX_TEXT = 4000
DAILY_LIMIT = 25  # messages per conversation per day; stops runaway auto-reply loops
ROLES = ("ask", "ans", "wish")
MAX_IDEAS = 25
MAX_IDEA = 300


@dataclass(frozen=True)
class RelayConfig:
    inbox_id: str = ""
    address: str = ""
    token: str = ""
    poll_seconds: float = 60.0

    @classmethod
    def from_env(cls, env=None) -> "RelayConfig":
        env = os.environ if env is None else env
        try:
            poll = float(env.get("RELAY_POLL_SECONDS", "").strip() or 60)
        except ValueError:
            poll = 60.0
        return cls(
            inbox_id=env.get("MAILTRAP_INBOUND_INBOX_ID", "").strip(),
            address=env.get("MAILTRAP_INBOUND_ADDRESS", "").strip(),
            token=(env.get("MAILTRAP_INBOUND_TOKEN", "").strip() or env.get("MAILTRAP_API_TOKEN", "").strip()),
            poll_seconds=max(15.0, poll),
        )

    @property
    def configured(self) -> bool:
        return bool(self.inbox_id and self.address and self.token)

    def missing(self) -> list[str]:
        return [name for name, value in (("MAILTRAP_INBOUND_INBOX_ID", self.inbox_id),
                                         ("MAILTRAP_INBOUND_ADDRESS", self.address),
                                         ("MAILTRAP_API_TOKEN", self.token)) if not value]


def new_tokens(names: list[str], existing: dict[str, dict[str, str]] | None = None) -> dict[str, dict[str, str]]:
    """Fresh codes per person: "ask" (questions to who they drew), "ans" (answers to their Santa) and
    "wish" (their own wish list). Codes in `existing` are kept; only missing ones are made."""
    tokens = {name: dict(pair) for name, pair in (existing or {}).items()}
    used = {code for pair in tokens.values() for code in pair.values()}
    for name in names:
        pair = tokens.setdefault(name, {})
        for role in ROLES:
            if role in pair:
                continue
            token = "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(8))
            while token in used:
                token = "".join(secrets.choice(TOKEN_ALPHABET) for _ in range(8))
            used.add(token)
            pair[role] = token
    return tokens


# ---- Mailtrap's inbound API ----

class InboundError(Exception):
    pass


class Inbound:
    """List, read and delete messages in a Mailtrap inbound inbox."""

    def __init__(self, config: RelayConfig, opener=urllib.request.urlopen):
        self._base = INBOUND_URL.format(inbox_id=urllib.parse.quote(config.inbox_id, safe=""))
        self._token = config.token
        self._opener = opener

    def list_messages(self, max_pages: int = 10) -> list[dict]:
        """Every message in the inbox, oldest first."""
        found: list[dict] = []
        cursor = None
        for _ in range(max_pages):
            query = f"?last_id={urllib.parse.quote(cursor, safe='')}" if cursor else ""
            page = self._call("GET", self._base + query) or {}
            data = page.get("data") or []
            found += data
            cursor = page.get("last_id")
            if not cursor or not data:
                break
        return sorted(found, key=lambda m: str(m.get("received_at") or ""))

    def get(self, message_id: str) -> dict:
        return self._call("GET", f"{self._base}/{urllib.parse.quote(message_id, safe='')}") or {}

    def delete(self, message_id: str) -> None:
        self._call("DELETE", f"{self._base}/{urllib.parse.quote(message_id, safe='')}")

    def _call(self, method: str, url: str):
        request = urllib.request.Request(url, method=method, headers={
            "Authorization": f"Bearer {self._token}", "Accept": "application/json",
            "User-Agent": "secret-santa/1.0"})
        try:
            with self._opener(request, timeout=20) as response:
                raw = response.read()
        except urllib.error.HTTPError as err:
            raise InboundError(f"Mailtrap inbound said {err.code}: {mailer._error_detail(err)}") from None
        except urllib.error.URLError as err:
            raise InboundError(f"Couldn't reach Mailtrap: {err.reason}") from None
        except (TimeoutError, OSError) as err:
            raise InboundError(f"Couldn't reach Mailtrap: {err}") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise InboundError("Mailtrap's inbound API sent back something that wasn't JSON.") from None


# ---- keeping only what someone typed ----

_FORWARD = re.compile(r"^\s*(-{2,}\s*(original message|forwarded message)\s*-{2,}|_{8,}\s*$|begin forwarded message:)", re.I)
# Footers phones and mail apps add: "Sent from my iPhone", "Sent from Android", "Sent via Yahoo Mail",
# "Sent with Spark", "Get Outlook for iOS". Without "my", the line has to name a device or app, so an
# idea like "Sent from Japan tea set" isn't mistaken for one.
_MOBILE = re.compile(
    r"^\s*(?:sent from my\b|get outlook for\b|sent (?:from|via|with|using)\b.{0,40}?\b(?:android|iphone|ipad|"
    r"galaxy|samsung|mobile|phone|smartphone|tablet|pixel|outlook|yahoo|aol|e?mail|gmail|proton|spark|"
    r"blackberry|windows|device|verizon|t-mobile|xfinity)\b)", re.I)
_SIGNATURE = re.compile(r"^-- ?$")
_WROTE = re.compile(r"(\bwrote|schrieb|a écrit|escribió|scrisse|schreef)\s*:\s*$", re.I)
_HEADER = re.compile(r"^\s*\*?(from|sent|date|to|subject|cc)\*?\s*:", re.I)


def _quote_starts(lines: list[str], i: int) -> bool:
    """Does line i start the quoted email, a signature, or our marker?"""
    line = lines[i]
    stripped = line.strip()
    if stripped.startswith(">") or mailer.MARKER.lower() in stripped.lower():
        return True
    if _FORWARD.match(line) or _MOBILE.match(line) or _SIGNATURE.match(line):
        return True
    if _WROTE.search(line) and ("@" in line or re.match(r"^\s*(on|am|le|el|il|op)\b", line, re.I)):
        return True
    if re.match(r"^\s*on\b", line, re.I):  # "On Mon, Dec 22, ... <a@b.com> wrote:", maybe wrapped
        for j in range(i, min(i + 3, len(lines))):
            if not lines[j].strip():
                break
            if _WROTE.search(lines[j]):
                return True
    if re.match(r"^\s*\*?from\*?\s*:", line, re.I):  # Outlook's From: / Sent: / To: block
        return any(_HEADER.match(lines[j]) for j in range(i + 1, min(i + 5, len(lines))))
    return False


def clean_reply(text: str) -> str:
    """The new text of a reply: what's above the quoted email, signature and phone footers removed.
    For someone who wrote under the quote instead, the lines that aren't quoted."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ").split("\n")
    top = []
    for i in range(len(lines)):
        if _quote_starts(lines, i):
            break
        top.append(lines[i])
    found = _tidy(_without_signoff(top))
    if found:
        return found
    kept = []
    for i, line in enumerate(lines):
        if _SIGNATURE.match(line) or _MOBILE.match(line):
            break
        if not _quote_starts(lines, i) and not (i and _WROTE.search(line) and lines[i - 1].strip()):
            kept.append(line)
    return _tidy(_without_signoff(kept))


# A sign-off near the end ("Thanks,", "Best regards", "Love, Mom") and the few short lines under it:
# usually a name, and often a signature the email app adds by itself.
_SIGNOFF = re.compile(
    r"^\s*(?:thanks(?: so much| again| a lot)?|thank you(?: so much)?|many thanks|thx|cheers|best|all the best|"
    r"best wishes|(?:best|kind|warm|warmest) regards|regards|warmly|sincerely|love|lots of love|much love|"
    r"xo+|xoxo|hugs|take care|talk soon|merry christmas|happy holidays)"
    r"(?:\s*[,.!]*|\s*,\s*[^\W\d_][\w.'’-]*(?:\s+[^\W\d_][\w.'’-]*)?[.!]*)\s*$", re.I)  # "Love, Mom"; not "Love Actually"
# "-Ben", "— B", "~Ann" as the last line. "- Socks" (a dash and a space) is a bullet, not a name.
_DASH_NAME = re.compile(r"^\s*(?:(?:--|[–—~])\s?|-(?=\S))[^\W\d_][\w.'’]*(?:\s[^\W\d_][\w.'’]*)?\s*$")
_SIGNOFF_LINES = 6  # at most this many short lines under a sign-off


def _without_signoff(lines: list[str]) -> list[str]:
    filled = [i for i, line in enumerate(lines) if line.strip()]
    if len(filled) < 2:
        return lines  # a reply that's only "Thanks!" is the message
    if _DASH_NAME.match(lines[filled[-1]]):
        return _without_signoff(lines[:filled[-1]])
    for n, i in enumerate(filled[1:], 1):
        rest = filled[n + 1:]
        if (_SIGNOFF.match(lines[i]) and len(rest) <= _SIGNOFF_LINES
                and all(len(lines[j].strip()) <= 80 for j in rest)):
            return lines[:i]
    return lines


def _tidy(lines: list[str]) -> str:
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in lines)).strip()
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT].rstrip() + "…"


class _HtmlText(HTMLParser):
    """HTML to plain text, leaving out quoted replies and signatures."""
    BLOCKS = {"p", "div", "br", "li", "tr", "table", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "pre"}
    SKIP_TAGS = {"style", "script", "head", "title", "blockquote"}
    SKIP_CLASSES = ("gmail_quote", "gmail_attr", "moz-cite-prefix", "yahoo_quoted", "protonmail_quote")
    STOP_IDS = {"appendonsend", "divrplyfwdmsg", "mail-editor-reference-message-container", "x_divrplyfwdmsg",
                "_mailautosig"}  # Outlook for Windows starts its signature with <a name="_MailAutoSig">

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_tag = ""
        self.skip_depth = 0
        self.stopped = False
        self.links: list[tuple[str, int]] = []  # (href, where its text starts in parts)

    def handle_starttag(self, tag, attrs):
        if self.stopped:
            return
        attrs = {k: v or "" for k, v in attrs}
        if attrs.get("id", "").lower() in self.STOP_IDS or attrs.get("name", "").lower() in self.STOP_IDS:
            self.stopped = True
            return
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth += 1
            return
        classes = attrs.get("class", "").lower()
        if (tag in self.SKIP_TAGS or any(c in classes for c in self.SKIP_CLASSES)
                or _SIGNATURE_MARK.search(" ".join(attrs.get(k, "") for k in ("class", "id", "name")))):
            self.skip_tag, self.skip_depth = tag, 1
            return
        if tag == "a" and re.match(r"https?://", attrs.get("href", ""), re.I):
            self.links.append((attrs["href"], len(self.parts)))
        if tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if not self.stopped and not self.skip_tag and tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.stopped:
            return
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth -= 1
                if self.skip_depth <= 0:
                    self.skip_tag = ""
            return
        if tag == "a" and self.links:
            self._end_link(*self.links.pop())
        if tag in self.BLOCKS:
            self.parts.append("\n")

    def _end_link(self, href: str, start: int) -> None:
        """A link whose words aren't its address ("Ticket to Ride - Amazon.com") keeps the address too."""
        shown = "".join(self.parts[start:])
        if re.match(r"\s*(?:https?://|www\.)", shown):
            self.parts[start:] = [href]
        elif re.sub(r"^https?://", "", href, flags=re.I).rstrip("/") not in shown:
            self.parts.append(" " + href)

    def handle_data(self, data):
        if not self.stopped and not self.skip_tag:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(markup: str) -> str:
    parser = _HtmlText()
    parser.feed(markup)
    parser.close()
    return "\n".join(line.strip() for line in "".join(parser.parts).split("\n"))


# Most email apps mark the signature they add in the HTML copy of an email, though not in the plain
# text: gmail_signature, id="Signature" (Outlook), AppleMailSignature (iPhone), moz-signature
# (Thunderbird), ymail_android_signature, composer_signature (Samsung), protonmail_signature_block.
_SIGNATURE_MARK = re.compile(r"signature", re.I)
_MARKED = re.compile(r"""\b(?:class|id|name)\s*=\s*["']?[^"'>]*signature|\bname\s*=\s*["']?_MailAutoSig""", re.I)


def reply_text(message: dict) -> str:
    """What someone typed. From the HTML copy when it marks a signature, so the signature is left out."""
    text, markup = message.get("text_body") or "", message.get("html_body") or ""
    if markup and (not text.strip() or _MARKED.search(markup)):
        found = clean_reply(html_to_text(markup))
        if found or not text.strip():
            return found
    return clean_reply(text)


# ---- keeping the Santa secret ----

_TITLES = {"aunt", "auntie", "uncle", "grandma", "grandpa", "granny", "nana", "papa", "cousin",
           "mr", "mrs", "ms", "miss", "dr", "the", "and"}


def giveaway(text: str, person: Person) -> str:
    """The first thing in `text` that names `person` (their name, part of it, or their email), or ""."""
    name = person.name.strip()
    words = [person.email, name] if person.email else [name]
    parts = re.findall(r"[^\W\d_][\w'’-]*", name)
    if len(parts) > 1:
        words += [p for p in parts if len(p) >= 3 and p.casefold() not in _TITLES]
    for word in words:
        if word and re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.I):
            return word
    found = _PHONE.search(text) or _EMAIL.search(text)  # a signature's phone number or address
    return found.group(0) if found else ""


_PHONE = re.compile(r"(?<![\w+])(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\w)"
                    r"|(?<!\w)\+\d{1,3}(?:[\s.-]?\d{2,4}){3,5}(?!\w)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CONTACT_LABEL = re.compile(r"^(?:cell|mobile|mob|phone|tel|work|home|office|fax|e-?mail|[mptcewo])\s*[:.]\s*", re.I)


def contact_only(line: str, person: Person | None = None) -> bool:
    """A line that's only a phone number, an email address, or the person's own name: signature, not an idea."""
    bare = _CONTACT_LABEL.sub("", line.strip()).strip(" .,;")
    if _PHONE.fullmatch(bare) or _EMAIL.fullmatch(bare):
        return True
    if person is None:
        return False
    names = {person.name.casefold(), person.email.casefold()}
    names |= {p.casefold() for p in re.findall(r"[^\W\d_][\w'’-]*", person.name) if len(p) >= 3}
    return bare.casefold() in names


# ---- signatures an email app adds by itself, learned per person ----
# Some apps add a signature with no mark on it. It ends every email the same way, so when two
# emails from someone end with the same short lines, those lines are their signature, and they're
# cut from that email on. Only fingerprints of lines are kept, never the words.

_SIG_MAX_LINE = 100
_SIG_KEEP = 24


def line_print(line: str) -> str:
    return hashlib.sha256(" ".join(line.casefold().split()).encode()).hexdigest()[:16]


@dataclass
class Signature:
    text: str  # the reply with any signature cut
    memory: dict  # what to keep for this person: {"tail": [prints], "known": [prints]}
    learned: list[str]  # prints newly recognized as signature lines in this email


def cut_signature(text: str, memory: dict | None, person: Person, typed_lines: int | None = None) -> Signature:
    """Cut the signature this person's email app adds, once it has been seen twice.
    `typed_lines`: when it's known how many lines the person typed (the "list" button's email),
    everything under them is signature."""
    memory = {"tail": list((memory or {}).get("tail") or []), "known": list((memory or {}).get("known") or [])}
    lines = text.split("\n")
    filled = [i for i, line in enumerate(lines) if line.strip()]
    prints = [line_print(lines[i]) for i in filled]
    learned: list[str] = []
    if typed_lines is not None:
        learned = [h for i, h in zip(filled[typed_lines:], prints[typed_lines:])
                   if len(lines[i].strip()) <= _SIG_MAX_LINE]
    else:
        tail, k = memory["tail"], 0
        while k < min(len(tail), len(prints)) and tail[-1 - k] == prints[-1 - k]:
            k += 1
        k = min(k, len(prints) - 1)  # the same email twice says nothing about which part is the signature
        ends = [lines[i] for i in filled[len(filled) - k:]] if k else []
        if ends and all(len(line.strip()) <= _SIG_MAX_LINE for line in ends) and (
                k >= 2 or giveaway(ends[0], person) or contact_only(ends[0], person)):
            learned = prints[len(prints) - k:]
    known = set(memory["known"]) | set(learned)
    memory["tail"] = prints[-8:]
    memory["known"] = (memory["known"] + [h for h in learned if h not in memory["known"]])[-_SIG_KEEP:]
    cut = len(filled)
    while cut and prints[cut - 1] in known:
        cut -= 1
    if cut < len(filled):
        text = "\n".join(lines[:filled[cut - 1] + 1]).rstrip() if cut else ""
    return Signature(text, memory, [h for h in learned if h])


def same_address(a: str, b: str) -> bool:
    return _normal(a) == _normal(b)


def _normal(address: str) -> str:
    local, _, domain = address.strip().lower().rpartition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


# ---- wish lists ----

_BULLET = re.compile(r"^\s*(?:[-*•·–—]+|\d{1,2}[.)]|\[[ xX]?\])\s+")
# Taking an idea off: "remove 4", "Remove 4 from the list", "please delete #2 and 3", "take 2 off the
# list", "remove new bike". By name only with these verbs, so "Drop earrings" stays an idea.
_REMOVE = re.compile(r"^(?:please\s+)?(?:(?:can|could) you\s+)?(remove|delete|drop|take off|cross off|get rid of|"
                     r"scratch)\s+(.+)$", re.I)
_TAKE_OFF = re.compile(r"^(?:please\s+)?take\s+(.+?)\s+off(?:\s+(?:of\s+)?(?:the|my)\s+(?:wish\s*)?list)?$", re.I)
_LIST_TAIL = re.compile(r"\s+(?:(?:from|off(?:\s+of)?)\s+(?:the\s+|my\s+)?(?:wish\s*)?list|please)$", re.I)
_NUMBERS = re.compile(r"^(?:(?:numbers?|no\.?|items?|ideas?)\s*)?#?(\d{1,2}(?:\s*(?:,|and|&|\s)\s*#?\d{1,2})*)$", re.I)
_BY_NAME = {"remove", "delete", "take off", "cross off", "get rid of", "take"}


def _removal(line: str) -> tuple[str, str] | None:
    """("numbers", "4 and 5") or ("name", "new bike") when a line asks to take something off."""
    found = _TAKE_OFF.match(line)
    if found:
        verb, rest = "take", found.group(1)
    else:
        found = _REMOVE.match(line)
        if not found:
            return None
        verb, rest = found.group(1).lower(), found.group(2)
    while True:
        shorter = _LIST_TAIL.sub("", rest).strip()
        if shorter == rest:
            break
        rest = shorter
    rest = rest.strip(" \"'“”‘’")
    numbers = _NUMBERS.match(rest)
    if numbers:
        return "numbers", numbers.group(1)
    return ("name", rest) if verb in _BY_NAME and rest else None


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def _named(items: list[dict], name: str) -> list[int]:
    """The numbers of the ideas `name` points at: the one with those words, or else any that contain them."""
    want = _plain(name)
    words = [(_plain(i["text"] or i["link"]), n) for n, i in enumerate(items, 1)]
    exact = [n for text, n in words if text == want]
    if exact or len(want) < 3:
        return exact
    return [n for text, n in words if text and (want in text or (len(text) >= 3 and text in want))]
_CLEAR = {"clear", "clear list", "clear my list", "start over", "start again"}
SHOW = {"list", "show", "show list", "my list", "show my list", "wish list", "wishlist", "send list",
        "send the list", "the list"}


# An idea is {"text", "price", "link"}; price and link may be "". A line's first web address that
# goes past the domain (amazon.com/dp/..., not just amazon.com) becomes its link, and its first
# price ("$25", "about $30", "$20-30", "40 dollars") its price. A line that's only a price or a
# link goes with the idea on the line above it.
MAX_LINK = 2000
_LINK = re.compile(r"(?:https?://|www\.|\b(?=[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/))[^\s<>\"]+", re.I)
_NUM = r"\d[\d,]*(?:\.\d{1,2})?"
_PRICE = re.compile(
    r"(?<![\w$£€])(?:(?:about|around|roughly|approx\.?|under|less than|up to|~)\s*)?"
    rf"(?:[$£€]\s?{_NUM}(?:\s?(?:-|–|—|to)\s?[$£€]?\s?{_NUM})?"
    rf"|{_NUM}(?:\s?(?:-|–|—|to)\s?{_NUM})?\s?(?:dollars|bucks|usd)\b)", re.I)
_FILLER = {"price", "cost", "costs", "about", "around", "link", "url", "here", "see", "at"}


def as_idea(raw) -> dict:
    """An idea as saved: lists saved before prices and links were picked out held plain text."""
    if isinstance(raw, dict):
        return {"text": str(raw.get("text") or ""), "price": str(raw.get("price") or ""),
                "link": str(raw.get("link") or "")}
    return _standing(parse_idea(str(raw)))


def _standing(idea: dict) -> dict:
    """An idea that has to stand on its own: a bare price becomes its text."""
    if not idea["text"] and not idea["link"]:
        idea["text"], idea["price"] = idea["price"], ""
    return idea


def parse_idea(line: str) -> dict:
    """Split one typed idea into its text, price and link."""
    text, link = line, ""
    for found in _LINK.finditer(line):
        url = _trim_url(found.group(0))
        if "/" in re.sub(r"^https?://", "", url, flags=re.I).rstrip("/") and len(url) <= MAX_LINK:
            link = url if re.match(r"https?://", url, re.I) else "https://" + url
            text = line[:found.start()] + " " + line[found.end():]
            break
    price = ""
    found = _PRICE.search(text)
    if found:
        price = re.sub(r"\s+", " ", found.group(0)).strip()
        text = text[:found.start()] + " " + text[found.end():]
    text = _tidy_idea(text)
    if text.lower() in _FILLER:
        text = ""
    if len(text) > MAX_IDEA:
        text = text[:MAX_IDEA].rstrip() + "…"
    return {"text": text, "price": price, "link": link}


def _trim_url(url: str) -> str:
    url = url.rstrip(".,;:!?'\"")
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1].rstrip(".,;:!?'\"")
    return url


def _tidy_idea(text: str) -> str:
    """What's left of a line once its price and link are lifted out: "Scarf -  - navy" → "Scarf - navy"."""
    text = re.sub(r"\(\s*\)|\[\s*\]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(\s[-–—|]|[,;:])(?:\s*[-–—|,;:])+(?=\s|$)", r"\1", text)
    text = text.lstrip(" -–—|,;:)").rstrip(" -–—|,;:(")
    return re.sub(r"\s+(?:for|at|costs?|price|is|was|about|around)$", "", text, flags=re.I).strip(" -–—|,;:")


@dataclass
class ListEdit:
    items: list[dict]
    added: int = 0
    removed: int = 0
    cleared: bool = False
    updated: int = 0  # ideas already on the list that got a price or link
    bad_numbers: list[int] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)  # "remove <name>" that matched no idea
    unclear: list[str] = field(default_factory=list)  # "remove <name>" that matched several
    duplicates: int = 0
    dropped: int = 0  # didn't fit under MAX_IDEAS
    unsigned: int = 0  # lines of an email signature, saved as ideas before the signature was known

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed or self.cleared or self.updated or self.unsigned)


def edit_list(items: list[dict], text: str, owner: Person | None = None) -> ListEdit:
    """Apply a reply to a wish list. Each line is an idea; "remove 2" (numbers as last shown) takes
    one off; "clear" starts over; "list" changes nothing. Saying an idea again with a price or a
    link adds them to it. Lines that are only a phone number, an email address or the owner's own
    name are signature, and skipped."""
    items = [as_idea(i) for i in items]
    clear, remove, adds, not_found, unclear = False, [], [], [], []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        key = re.sub(r"[.!?]+$", "", line).strip().lower()
        if key in _CLEAR:
            clear = True
            continue
        if key in SHOW:
            continue
        removal = _removal(re.sub(r"[.!?]+$", "", line).strip())
        if removal and removal[0] == "numbers":
            remove += [int(n) for n in re.findall(r"\d+", removal[1])]
            continue
        if removal:
            matches = _named(items, removal[1])
            if len(matches) == 1:
                remove += matches
            else:
                (unclear if matches else not_found).append(removal[1])
            continue
        line = _BULLET.sub("", line, count=1).strip()
        if not line or contact_only(line, owner):
            continue
        idea = parse_idea(line)
        above = adds[-1] if adds else None
        if (not idea["text"] and above and (idea["price"] or idea["link"])
                and not (idea["price"] and above["price"]) and not (idea["link"] and above["link"])):
            above["price"] = above["price"] or idea["price"]  # "$25" or a link under the idea it's for
            above["link"] = above["link"] or idea["link"]
            continue
        if idea["text"] or idea["link"] or idea["price"]:
            adds.append(_standing(idea))
    if clear:
        kept, bad = [], []
    else:
        kept = [idea for i, idea in enumerate(items, 1) if i not in remove]
        bad = sorted({n for n in remove if not 1 <= n <= len(items)})
    edit = ListEdit(kept, removed=0 if clear else len(items) - len(kept), cleared=clear and bool(items),
                    bad_numbers=bad, not_found=[] if clear else not_found, unclear=[] if clear else unclear)
    by_key = {mailer.idea_key(idea): idea for idea in kept}
    for idea in adds:
        same = by_key.get(mailer.idea_key(idea))
        if same is not None:
            extra = {k: idea[k] for k in ("price", "link") if idea[k] and idea[k] != same[k]}
            if extra:
                same.update(extra)
                edit.updated += 1
            else:
                edit.duplicates += 1
        elif len(kept) >= MAX_IDEAS:
            edit.dropped += 1
        else:
            kept.append(idea)
            by_key[mailer.idea_key(idea)] = idea
            edit.added += 1
    return edit


def giver_of(draw: dict, receiver: str) -> str:
    return next(g for g, r in draw["assignment"].items() if r == receiver)


# ---- deciding what to do with a reply ----

_AUTO_SUBJECT = re.compile(r"^\s*(automatic reply|auto[- ]?(reply|response|matic reply)|out of (the )?office|"
                           r"autoreply|auto:|away:|vacation|undeliver|delivery status|returned mail|"
                           r"mail delivery|failure notice)", re.I)
_ROBOT = re.compile(r"^(mailer-daemon|postmaster|no-?reply|do-?not-?reply|bounces?)([+@.-]|$)", re.I)


def is_automatic(message: dict, sender: str) -> bool:
    headers = {str(k).lower(): str(v).strip().lower() for k, v in (message.get("headers") or {}).items()}
    if headers.get("auto-submitted", "no") not in ("", "no"):
        return True
    if headers.get("precedence") in ("bulk", "junk", "list", "auto_reply"):
        return True
    if any(k in headers for k in ("x-autoreply", "x-autorespond", "x-autoresponder", "x-auto-response-suppress")):
        return True
    return bool(_AUTO_SUBJECT.match(message.get("subject") or "") or _ROBOT.match(sender))


@dataclass
class Outgoing:
    name: str
    email: str
    message: dict
    essential: bool = True  # if it can't be sent, try the whole reply again later


@dataclass
class Outcome:
    kind: str  # question, answer, wish, list, held, notice or ignored
    reason: str  # for the log; never names anyone or quotes anything
    token: str = ""
    emails: list[Outgoing] = field(default_factory=list)
    list_update: tuple[str, list[dict]] | None = None  # (whose, their new list)
    list_seen: tuple[str, list[str]] | None = None  # (whose, idea keys): the list a Santa was just sent
    signature: tuple[str, dict] | None = None  # (whose, what was learned about their email signature)
    keep: bool = False  # not the relay's mail (the inbox may take a whole domain's mail): leave it be


def route(message: dict, draw: dict, *, relay_address: str, own_addresses: tuple[str, ...] = (),
          sent_today: Callable[[str], int] = lambda token: 0) -> Outcome:
    """What to do with one reply that arrived at the inbound inbox.

    `draw` holds event (mailer.Event), people ({name: Person}), assignment ({giver: receiver}),
    tokens ({name: {"ask": code, "ans": code, "wish": code}}), and for wish lists, wish (settings)
    and lists ({name: [ideas]})."""
    sender = parseaddr(message.get("from") or "")[1].strip()
    event, people, tokens = draw["event"], draw["people"], draw.get("tokens") or {}
    by_token = {code: (name, role) for name, pair in tokens.items() for role, code in pair.items()}
    token = _find_token(message, by_token)
    # Only mail with one of our codes, or from someone in the draw, is the relay's to delete. The rest
    # (other mail to the domain, if the inbox catches all of it) stays in the inbox untouched.
    in_draw = bool(sender) and any(same_address(sender, p.email) for p in people.values())
    keep = not (token or in_draw)
    if not sender or "@" not in sender:
        return Outcome("ignored", "no sender address", keep=keep)
    if any(same_address(sender, own) for own in own_addresses if own):
        return Outcome("ignored", "sent by the app itself", keep=keep)
    if is_automatic(message, sender):
        return Outcome("ignored", "an automatic reply", keep=keep)

    if not token:
        if in_draw:
            return Outcome("notice", "no conversation code", emails=[Outgoing(sender, sender, mailer.notice_message(
                event, "how to send a question", [
                    "We couldn't tell which conversation this belongs to, so it wasn't passed on.",
                    "To ask the person you drew a question, reply to the email that told you who you drew. "
                    "To answer your Secret Santa, reply to the email with their question. To add to your "
                    "wish list, reply to the email about your wish list."],
                reply_to=relay_address), essential=False)])
        return Outcome("ignored", "not from anyone in the draw, so left in the inbox", keep=True)

    name, role = by_token[token]
    person = people[name]
    if not same_address(sender, person.email):
        return Outcome("notice", "sent from a different address", token, [Outgoing(sender, sender, mailer.notice_message(
            event, "not passed on", [
                "This came from a different address than the one the Secret Santa email went to, so it "
                "wasn't passed on.",
                "Send it again from the address that got the Secret Santa email."]), essential=False)])
    if sent_today(token) >= DAILY_LIMIT:
        return Outcome("ignored", "conversation hit its daily limit", token)

    text = reply_text(message)
    asked_for_list = mailer.LIST_REQUEST.lower() in (message.get("subject") or "").lower()
    first = text.split("\n", 1)[0].strip(" .!?").lower()
    sig = cut_signature(text, (draw.get("signatures") or {}).get(name), person,
                        typed_lines=1 if asked_for_list and first in SHOW else None)
    lists = draw.get("lists") or {}
    own = [as_idea(i) for i in lists.get(name, [])]
    learned = set(sig.learned)
    # ideas that were really signature lines or a phone's footer, saved before they could be told apart
    own = [i for i in own if not i["text"] or not (line_print(i["text"]) in learned or _MOBILE.match(i["text"]))]
    outcome = _decide(message, draw, name, role, token, sig.text, own, asked_for_list, relay_address)
    outcome.signature = (name, sig.memory)
    if role != "wish" and outcome.list_update is None and len(own) != len(lists.get(name, [])):
        outcome.list_update = (name, own)
    return outcome


def _decide(message: dict, draw: dict, name: str, role: str, token: str, text: str, own: list[dict],
            asked_for_list: bool, relay_address: str) -> Outcome:
    event, people, tokens = draw["event"], draw["people"], draw["tokens"]
    person = people[name]
    thread = mailer.Thread(relay_address, token)
    files = sum(1 for a in message.get("attachments") or [] if a.get("content_disposition") != "inline")
    wish = draw.get("wish") or {}
    lists = draw.get("lists") or {}
    if role == "ask" and (asked_for_list or (wish.get("on") and text.strip(" .!?").lower() in SHOW)):
        if not wish.get("on"):
            return Outcome("notice", "asked for a list with wish lists off", token, [Outgoing(
                person.name, person.email, mailer.notice_message(event, "no wish lists", [
                    "Wish lists are turned off for this Secret Santa, so there isn't one to send."], thread),
                essential=False)])
        whose = draw["assignment"][name]
        items = [as_idea(i) for i in lists.get(whose, [])]
        return Outcome("list", "sent a Santa their match's wish list", token, [Outgoing(
            person.name, person.email, mailer.wish_list_message(event, items, thread))],  # retried if it fails
            list_seen=(whose, [mailer.idea_key(i) for i in items]))
    if not text:
        return Outcome("notice", "nothing typed", token, [Outgoing(person.name, person.email, mailer.notice_message(
            event, "nothing to pass on", [
                "We couldn't find a message in your reply. Type it above the quoted email and send it again."],
            thread), essential=False)])

    if role == "wish":
        edit = edit_list(own, text, person)
        edit.unsigned = len(lists.get(name, [])) - len(own)
        confirm = Outgoing(person.name, person.email, mailer.wish_saved_message(
            event, person, edit, wish.get("min", 0), thread), essential=False)
        if not edit.changed:
            return Outcome("list", "showed someone their own wish list", token, [confirm])
        return Outcome("wish", "updated a wish list", token, [confirm], list_update=(name, edit.items))

    if role == "ask":
        receiver = people[draw["assignment"][name]]
        word = giveaway(text, person)
        if word:
            return Outcome("held", "the question named its sender", token, [Outgoing(
                person.name, person.email, mailer.held_message(event, text, word, thread), essential=False)])
        to_receiver = mailer.Thread(relay_address, tokens[receiver.name]["ans"])
        return Outcome("question", "passed a question on", token, [
            Outgoing(receiver.name, receiver.email, mailer.question_message(event, receiver, text, to_receiver)),
            Outgoing(person.name, person.email, mailer.sent_message(event, text, thread, files,
                                                                    list_link=bool(wish.get("on"))), essential=False),
        ])

    giver = people[giver_of(draw, name)]
    to_giver = mailer.Thread(relay_address, tokens[giver.name]["ask"])
    return Outcome("answer", "passed an answer on", token, [
        Outgoing(giver.name, giver.email, mailer.answer_message(event, text, to_giver, files,
                                                                list_link=bool(wish.get("on"))))])


def _find_token(message: dict, by_token: dict) -> str:
    """The conversation code: from the subject, or failing that from the quoted email in the body."""
    for source in (message.get("subject"), message.get("text_body"), message.get("html_body")):
        for code in TOKEN_RE.findall(source or ""):
            if code.lower() in by_token:
                return code.lower()
    return ""
