"""Secret Santa: a small web app that draws names and emails each person their match, plus a relay
so a Santa can email questions to the person they drew without giving themself away.

    python3 app.py            then open http://127.0.0.1:8765
    HOST=0.0.0.0 python3 app.py   to reach it from a phone on the same network
    python3 app.py --check-relay  email the relay's own inbox once, to check the relay is set up
    In Docker: see the Dockerfile and deploy-unraid.sh.

The matches are never shown or logged. A draw that sends email is saved, scrambled, in DATA_DIR, so
"send again" and the relay keep working across restarts. "Forget this draw" deletes it.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import secrets
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import mailer
import relay
import santa
from store import Store

HERE = Path(__file__).resolve().parent
KEEP_DRAWS = 5
MAX_BODY = 1_000_000
MAX_TRIES = 5  # times to try passing one reply on before giving up on it
KEEP_HANDLED = 500
DAY = 86400
LIST_QUIET = 600  # a Santa gets their match's list once it has gone this many seconds without a change
REMIND_HOURS = (9, 20)  # reminders only go out between these local hours
WISH_DEFAULTS = {"on": False, "min": 3, "every_days": 3.0, "max_reminders": 3}


def wish_settings(raw) -> dict:
    """Wish list settings from the page, kept within sensible bounds."""
    raw = raw if isinstance(raw, dict) else {}

    def number(key, low, high):
        try:
            value = float(raw.get(key, WISH_DEFAULTS[key]))
        except (TypeError, ValueError):
            value = WISH_DEFAULTS[key]
        return max(low, min(high, value))
    return {"on": raw.get("on") is True, "min": int(number("min", 0, 20)),
            "every_days": number("every_days", 1, 14), "max_reminders": int(number("max_reminders", 0, 10))}


class BadRequest(Exception):
    status = 400

    def __init__(self, problem: str):
        self.problems = [problem]
        super().__init__(problem)


class Conflict(BadRequest):
    status = 409


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


class App:
    def __init__(self, config: mailer.MailConfig | None = None, send=None, gap: float = 1.0, sleep=time.sleep,
                 *, store: Store | None = None, relay_config: relay.RelayConfig | None = None, inbound=None,
                 admin_password: str = "", clock=time.time, local_hour=None):
        self.config = config or mailer.MailConfig.from_env()
        self._send = send or mailer.send
        self.gap = gap  # seconds between emails, to stay under Mailtrap's rate limit
        self._sleep = sleep
        self._clock = clock
        self._local_hour = local_hour or (lambda t: time.localtime(t).tm_hour)
        self.relay_config = relay_config or relay.RelayConfig()
        self.inbound = inbound or (relay.Inbound(self.relay_config) if self.relay_config.configured else None)
        self.admin_password = admin_password
        self.store = store or Store(None)
        self._draws: OrderedDict[str, dict] = OrderedDict()
        self._active: str | None = None  # the saved draw: the one the relay serves
        self._relay = {"handled": [], "kept": [], "tries": {}, "counts": {}, "recent": {}}
        self._last_poll: float | None = None
        self._last_error = ""
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._stop = threading.Event()
        self._load()

    @property
    def relay_ready(self) -> bool:
        return self.relay_config.configured and self.config.mode != "dry_run"

    # ---- saving ----

    def _load(self) -> None:
        saved = self.store.load()
        if saved.get("draw"):
            record = _record_from_json(saved["draw"])
            self._draws[record["draw_id"]] = record
            self._active = record["draw_id"]
        for key, value in (saved.get("relay") or {}).items():
            if key in self._relay:
                self._relay[key] = value

    def _save(self) -> None:  # call with self._lock held
        active = self._draws.get(self._active) if self._active else None
        self.store.save({"version": 1, "draw": _record_to_json(active) if active else None, "relay": self._relay})

    # ---- the page's API ----

    def status(self) -> dict:
        info = self.config.describe()
        with self._lock:
            active = self._draws.get(self._active) if self._active else None
            info["active"] = None if active is None else {
                "draw_id": active["draw_id"], "created": active["created"], "mode": active["mode"],
                "event_name": active["event"].name, "checks": active.get("checks", []),
                "results": active.get("results", []), "relay": bool(active.get("tokens")),
                "wish": dict(active["wish"]),
                "lists": {name: {"ideas": len(active["lists"].get(name, [])),
                                 "reminded": active["reminders"].get(name, {}).get("count", 0)}
                          for name in active["people"]}}
            info["relay"] = self._relay_status(active)
        return info

    def _relay_status(self, active: dict | None) -> dict:
        cfg = self.relay_config
        if not cfg.configured:
            return {"state": "off", "missing": cfg.missing()}
        if self.config.mode == "dry_run":
            return {"state": "dry_run", "address": cfg.address}
        if active is None:
            state = "waiting"
        elif not active.get("tokens"):
            state = "no_codes"
        else:
            state = "error" if self._last_error else "on"
        return {"state": state, "address": cfg.address, "poll_seconds": cfg.poll_seconds,
                "last_poll": self._last_poll, "last_error": self._last_error,
                "counts": dict(self._relay["counts"])}

    def preview(self, body: dict) -> dict:
        event = mailer.Event.from_dict(body.get("event") or {})
        thread = mailer.Thread(self.relay_config.address, "k7m2p9xq") if self.relay_ready else None
        wishes = [] if thread and wish_settings(body.get("wish"))["on"] else None
        sample = mailer.build_message(event, santa.Person("Alex", "alex@example.com"),
                                      santa.Person("Sam", "", "A good book, warm socks"), thread, wishes)
        return {"subject": sample["subject"], "html": sample["html"]}

    def new_draw(self, body: dict) -> dict:
        event = mailer.Event.from_dict(body.get("event") or {})
        people = santa.clean_people(body.get("people") or [])
        exclusions = santa.clean_exclusions(people, body.get("exclusions") or [])
        last_year = santa.clean_last_year(people, body.get("last_year") or [])
        assignment = santa.draw(people, exclusions, last_year)
        problems = santa.verify(people, exclusions, assignment, last_year)
        if problems:  # the draw is built to pass; refuse to send if it somehow doesn't
            raise santa.DrawError(["The draw failed its own check, so nothing was sent."] + problems)

        sends = self.config.mode != "dry_run"
        with self._lock:
            replacing = sends and self._active is not None
        if replacing and body.get("replace") is not True:
            raise Conflict("There's already a saved draw. A new one gives everyone a new match and ends its "
                           "question threads, so confirm that first.")

        n, rules = len(people), len(exclusions)
        checks = [f"All {n} people give one gift and get one", "Nobody drew themself"]
        if rules:
            checks.append(f"{'The 1 rule' if rules == 1 else f'All {rules} rules'} held")
        if last_year:
            known = len(last_year)
            checks.append(f"Nobody has the same person as last year ({known} {'match' if known == 1 else 'matches'} known)")

        draw_id = secrets.token_urlsafe(9)
        tokens = relay.new_tokens([p.name for p in people]) if sends and self.relay_ready else None
        wish = wish_settings(body.get("wish"))
        wish["on"] = wish["on"] and tokens is not None  # replies need the relay
        record = {"draw_id": draw_id, "created": self._clock(), "mode": self.config.mode, "event": event,
                  "people": {p.name: p for p in people}, "assignment": assignment, "checks": checks,
                  "tokens": tokens, "results": [], "wish": wish, "lists": {}, "list_changed": {}, "list_sent": {}, "reminders": {}, "signatures": {}}
        with self._lock:
            self._draws[draw_id] = record
            for old in [d for d in self._draws if d not in (draw_id, self._active)][:-KEEP_DRAWS]:
                del self._draws[old]
            if sends:  # saved before sending, so a crash mid-send can't lose a draw people have heard about
                if self._active and self._active in self._draws:
                    del self._draws[self._active]
                self._active = draw_id
                self._relay.update(counts={}, recent={}, tries={})
                self._save()

        results = self._deliver(record, [p.name for p in people])
        with self._lock:
            record["results"] = results
            if self._active == draw_id:
                self._save()
        return {"draw_id": draw_id, "mode": self.config.mode, "checks": checks, "results": results,
                "relay": bool(record["tokens"]), "wish": wish["on"]}

    def resend(self, body: dict) -> dict:
        with self._lock:
            record = self._draws.get(str(body.get("draw_id") or ""))
        if record is None:
            raise BadRequest("The app no longer has that draw. A new draw gives everyone new matches.")
        names = [n for n in (body.get("names") or []) if n in record["people"]]
        if not names:
            raise BadRequest("Pick who to send to again.")
        results = self._deliver(record, names)
        with self._lock:
            by_name = {r["name"]: r for r in results}
            record["results"] = [by_name.get(r["name"], r) for r in record["results"]]
            if self._active == record["draw_id"]:
                self._save()
        return {"draw_id": body["draw_id"], "mode": self.config.mode, "results": results}

    def forget(self, body: dict) -> dict:
        """Delete the saved draw: the matches leave the disk and the relay stops."""
        with self._lock:
            if not self._active or str(body.get("draw_id") or "") != self._active:
                raise BadRequest("That isn't the saved draw. Reload the page.")
            self._draws.pop(self._active, None)
            self._active = None
            self._relay.update(counts={}, recent={}, tries={})
            self._save()
        log("The saved draw was forgotten.")
        return {"forgotten": True}

    def _saved(self, body: dict) -> dict:  # call with self._lock held
        record = self._draws.get(self._active) if self._active else None
        if record is None or str(body.get("draw_id") or "") != self._active:
            raise BadRequest("That isn't the saved draw. Reload the page.")
        return record

    def update_wish(self, body: dict) -> dict:
        """Change the saved draw's wish list settings, such as the reminders."""
        with self._lock:
            record = self._saved(body)
            if not record.get("tokens"):
                raise BadRequest("This draw went out without the relay, so nobody can reply with a wish list.")
            record["wish"] = wish_settings(body.get("wish"))
            self._save()
            return {"wish": dict(record["wish"])}

    def remind_now(self, body: dict) -> dict:
        """Remind everyone under the minimum now, whatever the schedule says."""
        with self._lock:
            record = self._saved(body)
            settings = dict(record["wish"])
            short = [n for n in record["people"] if len(record["lists"].get(n, [])) < settings["min"]]
        if not settings["on"] or not settings["min"]:
            raise BadRequest("Turn wish lists on, with a number of ideas to ask for, first.")
        reminded, failed = [], []
        for i, name in enumerate(short):
            if i and self.gap:
                self._sleep(self.gap)
            (reminded if self._remind(record, name) else failed).append(name)
        return {"reminded": reminded, "failed": failed}

    def _deliver(self, record: dict, givers: list[str]) -> list[dict]:
        results = []
        sent_any = False
        for name in givers:
            giver = record["people"][name]
            receiver = record["people"][record["assignment"][name]]
            thread = (mailer.Thread(self.relay_config.address, record["tokens"][name]["ask"])
                      if record.get("tokens") and self.relay_config.address else None)
            wishing = bool(thread and record.get("wish", {}).get("on"))
            messages = [mailer.build_message(record["event"], giver, receiver, thread,
                                             record["lists"].get(receiver.name, []) if wishing else None)]
            if wishing:
                messages.append(mailer.wish_request_message(
                    record["event"], giver, record["lists"].get(name, []), record["wish"]["min"],
                    mailer.Thread(self.relay_config.address, record["tokens"][name]["wish"])))
            row = {"name": giver.name, "email": giver.email}
            if self.config.mode == "dry_run":
                row["status"] = "dry_run"
            else:
                row["status"] = "sent"
                for message in messages:
                    if sent_any and self.gap:
                        self._sleep(self.gap)
                    sent_any = True
                    try:
                        self._send(self.config, giver.name, giver.email, message)
                    except mailer.SendError as err:
                        row.update(status="failed", error=str(err))
                        break
                if wishing and row["status"] == "sent":
                    with self._lock:  # what this Santa has seen, so the next update can mark what's new
                        record["list_sent"][receiver.name] = [
                            mailer.idea_key(i) for i in record["lists"].get(receiver.name, [])]
            results.append(row)
        return results

    # ---- the relay ----

    def start_relay(self) -> threading.Thread:
        def loop():
            while not self._stop.is_set():
                try:
                    self.poll_once()
                except Exception as err:  # keep polling whatever happens; say what went wrong
                    self._last_error = f"Unexpected error: {err}"
                    log(f"Relay: {self._last_error}")
                self._stop.wait(self.relay_config.poll_seconds)
        thread = threading.Thread(target=loop, name="relay", daemon=True)
        thread.start()
        return thread

    def stop_relay(self) -> None:
        self._stop.set()

    def poll_once(self) -> int:
        """Check the inbound inbox once and pass on what's there. Returns how many replies were handled."""
        if not (self.relay_ready and self.inbound):
            return 0
        with self._poll_lock:
            with self._lock:
                record = self._draws.get(self._active) if self._active else None
            if record is None or not record.get("tokens"):
                return 0
            done = self._read_inbox(record)
            self._wish_upkeep(record)
            return done

    def _read_inbox(self, record: dict) -> int:
        try:
            listed = self.inbound.list_messages()
        except relay.InboundError as err:
            self._note_error(str(err))
            return 0
        self._last_poll, self._last_error = self._clock(), ""
        done = 0
        for item in listed:
            message_id = str(item.get("id") or "")
            if not message_id:
                continue
            if message_id in self._relay["kept"]:
                continue  # not ours; it stays in the inbox
            if message_id in self._relay["handled"]:
                self._delete(message_id)  # handled before, but the delete didn't go through
                continue
            try:
                message = self.inbound.get(message_id)
            except relay.InboundError as err:
                self._note_error(str(err))
                continue
            if self._handle(message_id, message, record):
                done += 1
        return done

    def _handle(self, message_id: str, message: dict, record: dict) -> bool:
        now = self._clock()
        with self._lock:
            recent = {t: [s for s in stamps if now - s < DAY] for t, stamps in self._relay["recent"].items()}
        outcome = relay.route(message, record, relay_address=self.relay_config.address,
                              own_addresses=(self.config.from_email,),
                              sent_today=lambda token: len(recent.get(token, [])))
        failed = ""
        for i, out in enumerate(outcome.emails):
            if i and self.gap:
                self._sleep(self.gap)
            try:
                self._send(self.config, out.name, out.email, out.message)
            except mailer.SendError as err:
                if out.essential:
                    failed = str(err)
                    break
                log(f"Relay: a follow-up email didn't send: {err}")
        with self._lock:
            if failed:
                tries = self._relay["tries"].get(message_id, 0) + 1
                self._relay["tries"][message_id] = tries
                if tries < MAX_TRIES:
                    self._save()
                    self._note_error(f"Couldn't pass a message on yet (try {tries} of {MAX_TRIES}): {failed}")
                    return False
                outcome.kind, outcome.reason = "failed", f"gave up after {MAX_TRIES} tries: {failed}"
            self._relay["tries"].pop(message_id, None)
            if outcome.keep:
                self._relay["kept"] = (self._relay["kept"] + [message_id])[-KEEP_HANDLED:]
                self._save()
                log(f"Relay: {outcome.kind}: {outcome.reason}")
                return True
            self._relay["handled"] = (self._relay["handled"] + [message_id])[-KEEP_HANDLED:]
            counts = self._relay["counts"]
            counts[outcome.kind] = counts.get(outcome.kind, 0) + 1
            if outcome.signature and outcome.kind != "failed":
                whose, memory = outcome.signature
                record["signatures"][whose] = memory
            if outcome.list_update:
                whose, ideas = outcome.list_update
                record["lists"][whose] = ideas
                record["list_changed"][whose] = now
            if outcome.list_seen and not failed:  # the Santa asked and got the list: no update needed
                whose, keys = outcome.list_seen
                record["list_sent"][whose] = keys
                record["list_changed"].pop(whose, None)
            if outcome.kind in ("question", "answer", "wish", "list") and outcome.token:
                self._relay["recent"] = {t: s for t, s in recent.items() if s}
                self._relay["recent"].setdefault(outcome.token, []).append(now)
            self._save()
        log(f"Relay: {outcome.kind}: {outcome.reason}")
        self._delete(message_id)
        return True

    def _wish_upkeep(self, record: dict) -> None:
        """Send Santas lists that have settled, and remind people who are short of ideas."""
        settings = record.get("wish") or {}
        if not settings.get("on"):
            return
        now = self._clock()
        with self._lock:
            settled = [(n, t) for n, t in record["list_changed"].items() if now - t >= LIST_QUIET]
        for whose, changed_at in settled:
            giver = relay.giver_of(record, whose)
            with self._lock:
                items = list(record["lists"].get(whose, []))
                seen = record["list_sent"].get(whose)
            message = mailer.wish_list_message(record["event"], items,
                                               mailer.Thread(self.relay_config.address, record["tokens"][giver]["ask"]),
                                               seen=seen)
            try:
                self._send(self.config, giver, record["people"][giver].email, message)
            except mailer.SendError as err:
                self._note_error(f"Couldn't send a Santa their match's wish list yet: {err}")
                continue
            with self._lock:
                if record["list_changed"].get(whose) == changed_at:
                    del record["list_changed"][whose]
                record["list_sent"][whose] = [mailer.idea_key(i) for i in items]
                counts = self._relay["counts"]
                counts["list_sent"] = counts.get("list_sent", 0) + 1
                self._save()
            log("Relay: sent a Santa their match's wish list")
            if self.gap:
                self._sleep(self.gap)

        low, high = REMIND_HOURS
        if not (settings["min"] and settings["max_reminders"] and low <= self._local_hour(now) < high):
            return
        with self._lock:
            due = []
            for name in record["people"]:
                done = record["reminders"].get(name) or {"count": 0, "last": record["created"]}
                if (len(record["lists"].get(name, [])) < settings["min"] and done["count"] < settings["max_reminders"]
                        and now - done["last"] >= settings["every_days"] * DAY):
                    due.append(name)
        for i, name in enumerate(due):
            if i and self.gap:
                self._sleep(self.gap)
            self._remind(record, name)

    def _remind(self, record: dict, name: str) -> bool:
        person = record["people"][name]
        message = mailer.wish_request_message(
            record["event"], person, list(record["lists"].get(name, [])), record["wish"]["min"],
            mailer.Thread(self.relay_config.address, record["tokens"][name]["wish"]), reminder=True)
        try:
            self._send(self.config, person.name, person.email, message)
        except mailer.SendError as err:
            self._note_error(f"Couldn't send a wish list reminder: {err}")
            return False
        with self._lock:
            done = record["reminders"].get(name) or {"count": 0, "last": record["created"]}
            record["reminders"][name] = {"count": done["count"] + 1, "last": self._clock()}
            counts = self._relay["counts"]
            counts["reminder"] = counts.get("reminder", 0) + 1
            self._save()
        log("Relay: sent a wish list reminder")
        return True

    def _delete(self, message_id: str) -> None:
        try:
            self.inbound.delete(message_id)
        except relay.InboundError as err:
            log(f"Relay: couldn't delete a handled message from Mailtrap (will try again): {err}")

    def _note_error(self, error: str) -> None:
        self._last_error = error
        log(f"Relay: {error}")


def _record_to_json(record: dict) -> dict:
    return {"draw_id": record["draw_id"], "created": record["created"], "mode": record["mode"],
            "event": asdict(record["event"]), "people": [asdict(p) for p in record["people"].values()],
            "assignment": record["assignment"], "checks": record.get("checks", []),
            "tokens": record.get("tokens"), "results": record.get("results", []), "wish": record["wish"],
            "lists": record["lists"], "list_changed": record["list_changed"], "list_sent": record["list_sent"],
            "reminders": record["reminders"], "signatures": record["signatures"]}


def _record_from_json(raw: dict) -> dict:
    people = [santa.Person(**p) for p in raw["people"]]
    tokens = raw.get("tokens")
    if tokens:  # drawn before wish lists existed: give everyone a wish code too
        tokens = relay.new_tokens([p.name for p in people], tokens)
    return {"draw_id": raw["draw_id"], "created": raw["created"], "mode": raw["mode"],
            "event": mailer.Event(**raw["event"]), "people": {p.name: p for p in people},
            "assignment": raw["assignment"], "checks": raw.get("checks", []), "tokens": tokens,
            "results": raw.get("results", []), "wish": {**WISH_DEFAULTS, **(raw.get("wish") or {})},
            "lists": {name: [relay.as_idea(i) for i in ideas] for name, ideas in (raw.get("lists") or {}).items()},
            "list_changed": raw.get("list_changed") or {}, "list_sent": raw.get("list_sent") or {},
            "signatures": raw.get("signatures") or {},
            "reminders": raw.get("reminders") or {}}


class Handler(BaseHTTPRequestHandler):
    server_version = "SecretSanta/1.0"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            return self._json(200, {"ok": True})
        if not self._authorized():
            return
        if path in ("/", "/index.html"):
            self._send_bytes(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._json(200, self.app.status())
        else:
            self._json(404, {"problems": ["Not found."]})

    def do_POST(self):
        if not self._authorized():
            return
        routes = {"/api/draw": self.app.new_draw, "/api/resend": self.app.resend, "/api/preview": self.app.preview,
                  "/api/forget": self.app.forget, "/api/wish-settings": self.app.update_wish,
                  "/api/remind": self.app.remind_now}
        handler = routes.get(self.path.split("?", 1)[0])
        if handler is None:
            return self._json(404, {"problems": ["Not found."]})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._json(413, {"problems": ["That's too much to send."]})
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"problems": ["The request wasn't valid JSON."]})
        try:
            self._json(200, handler(body))
        except BadRequest as err:
            self._json(err.status, {"problems": err.problems})
        except santa.DrawError as err:
            self._json(400, {"problems": err.problems})

    def _authorized(self) -> bool:
        """With ADMIN_PASSWORD set, the page asks for it (any user name)."""
        password = self.app.admin_password
        if not password:
            return True
        header = self.headers.get("Authorization") or ""
        given = ""
        if header.startswith("Basic "):
            try:
                given = base64.b64decode(header[6:], validate=True).decode("utf-8").partition(":")[2]
            except (ValueError, UnicodeDecodeError):
                given = ""
        if given and hmac.compare_digest(given.encode(), password.encode()):
            return True
        data = json.dumps({"problems": ["This needs the admin password."]}).encode()
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Secret Santa", charset="UTF-8"')
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return False

    def log_message(self, format, *args):
        if self.path.split("?", 1)[0] not in ("/healthz", "/api/status"):  # polled; would flood the log
            super().log_message(format, *args)

    def _json(self, status: int, data: dict):
        self._send_bytes(status, json.dumps(data).encode(), "application/json")

    def _send_bytes(self, status: int, data: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def load_env_file(path: Path, env=None) -> list[str]:
    """Read KEY=VALUE lines from a .env file into the environment, and return the names read.
    Variables already set in the shell win over the file."""
    env = os.environ if env is None else env
    if not path.is_file():
        return []
    loaded = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in env:
            env[key] = value
            loaded.append(key)
    return loaded


def make_server(app: App, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.app = app  # type: ignore[attr-defined]
    return server


def check_relay(app: App, wait: float = 120.0, sleep=time.sleep) -> int:
    """Send one email to the relay's own inbound inbox, read it back, and delete it. Nobody else is emailed.
    Run it before the draw: while a draw is saved, the relay itself would handle the test email first."""
    cfg = app.relay_config
    if not cfg.configured:
        print(f"The relay isn't set up: set {', '.join(cfg.missing())}.")
        return 1
    if app.config.mode != "live":
        print("The check needs live sending (MAILTRAP_API_TOKEN and MAILTRAP_FROM_EMAIL, no MAILTRAP_INBOX_ID).")
        return 1
    code = secrets.token_hex(4)
    message = mailer.notice_message(mailer.Event(name="Secret Santa"), f"relay check {code}",
                                    ["A test of the question relay. It's deleted as soon as it's read."],
                                    mailer.Thread(cfg.address, "check000"))
    print(f"1. Sending a test email from {app.config.from_email} to {cfg.address}")
    try:
        mailer.send(app.config, "Secret Santa relay", cfg.address, message)
    except mailer.SendError as err:
        print(f"   Mailtrap wouldn't send it: {err}")
        return 1
    print("   Mailtrap accepted it, Reply-To and headers included.")
    print("2. Waiting for it to arrive in the inbound inbox")
    deadline = time.time() + wait
    while True:
        try:
            found = [m for m in app.inbound.list_messages() if code in str(m.get("subject") or "")]
        except relay.InboundError as err:
            print(f"   Couldn't read the inbox: {err}")
            return 1
        if found or time.time() > deadline:
            break
        sleep(5)
    if not found:
        print(f"   Nothing arrived in {wait:g} seconds. Check the inbox id and address in Mailtrap.")
        return 1
    got = app.inbound.get(str(found[0]["id"]))
    headers = got.get("headers") or {}
    print(f"   Arrived. From: {got.get('from')}  Reply-To: {got.get('reply_to')}")
    print(f"   Headers Mailtrap keeps: {', '.join(sorted(headers)) or 'none'}")
    print(f"   Text: {(got.get('text_body') or '').strip().splitlines()[:1]}")
    app.inbound.delete(str(found[0]["id"]))
    print("3. Deleted it. The relay works: draw when you're ready.")
    return 0


def data_dir_problem(data_dir: Path) -> str | None:
    """Why the draw can't be saved in data_dir, with the fix; None when it can."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        probe = data_dir / f".write-test-{os.getpid()}"
        probe.write_text("")
        probe.unlink()
        return None
    except OSError as err:
        problem = f"Can't save the draw in {data_dir}: {err.strerror or err}."
        if not hasattr(os, "getuid"):
            return f"{problem}\nGive the user running the app write access to it."
        uid, gid = os.getuid(), os.getgid()
        return (f"{problem}\nThe app runs as user {uid}, group {gid}, so give it the folder:\n"
                f"  chown {uid}:{gid} <the folder>   (in Docker: the folder on the host mounted at {data_dir})")


def main() -> None:
    env_file = Path(os.environ.get("ENV_FILE") or HERE / ".env")
    loaded = load_env_file(env_file)
    if "TZ" in loaded and hasattr(time, "tzset"):
        time.tzset()  # a TZ from the file sets the hours wish list reminders go out in
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8765"))
    data_dir = Path(os.environ.get("DATA_DIR") or HERE / "data")
    if loaded:
        print(f"Read from {env_file.name}: {', '.join(loaded)}")
    problem = data_dir_problem(data_dir)
    if problem:
        print(problem, flush=True)
        raise SystemExit(1)
    app = App(config=mailer.MailConfig.from_env(), relay_config=relay.RelayConfig.from_env(),
              store=Store(data_dir / "state.dat"), admin_password=os.environ.get("ADMIN_PASSWORD", ""))
    if "--check-relay" in sys.argv[1:]:
        raise SystemExit(check_relay(app))
    server = make_server(app, host, port)
    shown = "127.0.0.1" if host in ("0.0.0.0", "") else host
    status = app.status()
    print(f"Secret Santa: http://{shown}:{port}")
    print(f"Mode: {status['label']}")
    relay_info = status["relay"]
    if relay_info["state"] == "off":
        print(f"Questions relay: off (set {', '.join(relay_info['missing'])})")
    elif relay_info["state"] == "dry_run":
        print("Questions relay: off during a dry run")
    else:
        print(f"Questions relay: on, replies go to {relay_info['address']}, checked every "
              f"{app.relay_config.poll_seconds:g}s")
        app.start_relay()
    print(f"Saved draw: {'yes' if status['active'] else 'none'} (in {data_dir})")
    if host in ("0.0.0.0", ""):
        print("Listening on every network address, so phones on this network can open it too.")
        if not app.admin_password:
            print("No ADMIN_PASSWORD set: anyone on this network can open the page and draw.")
    print("Ctrl-C stops it.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop_relay()
        server.server_close()


if __name__ == "__main__":
    main()
