"""The draw: who gives to whom, with "can't draw each other" rules, and a check that a draw is valid."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_rng = secrets.SystemRandom()


class DrawError(ValueError):
    """The people or rules can't make a valid draw. `problems` holds one sentence per problem."""

    def __init__(self, problems: str | list[str]):
        self.problems = [problems] if isinstance(problems, str) else list(problems)
        super().__init__(" ".join(self.problems))


@dataclass(frozen=True)
class Person:
    name: str
    email: str
    ideas: str = ""


def clean_people(raw: list[dict]) -> list[Person]:
    """Turn form rows into people. Blank rows are skipped. Names must be unique; emails may repeat
    (a parent's address for a child, say)."""
    people: list[Person] = []
    problems: list[str] = []
    for i, row in enumerate(raw, 1):
        name = str(row.get("name") or "").strip()[:80]
        email = str(row.get("email") or "").strip()[:200]
        ideas = str(row.get("ideas") or "").strip()[:500]
        if not (name or email or ideas):
            continue
        label = name or f"Row {i}"
        if not name:
            problems.append(f"Row {i} has no name.")
        if not EMAIL_RE.match(email):
            problems.append(f"{label}: “{email}” isn't an email address." if email else f"{label} has no email.")
        people.append(Person(name, email, ideas))

    seen: dict[str, str] = {}
    for p in people:
        key = p.name.casefold()
        if p.name and key in seen:
            problems.append(f"{p.name} is listed twice. Give each person a different name.")
        seen.setdefault(key, p.name)
    if len(people) < 3:
        problems.append("Add at least 3 people.")
    if problems:
        raise DrawError(list(dict.fromkeys(problems)))
    return people


def clean_exclusions(people: list[Person], raw: list) -> set[frozenset[str]]:
    """Pairs of names who can't draw each other (in either direction)."""
    by_key = {p.name.casefold(): p.name for p in people}
    pairs: set[frozenset[str]] = set()
    problems: list[str] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            problems.append("Each rule needs two people.")
            continue
        a, b = (str(x or "").strip() for x in item)
        missing = [x for x in (a, b) if x.casefold() not in by_key]
        if missing:
            problems.append(f"A rule names {', '.join(repr(m) for m in missing)}, who isn't in the list.")
            continue
        a, b = by_key[a.casefold()], by_key[b.casefold()]
        if a == b:
            problems.append(f"A rule pairs {a} with themself. Pick two different people.")
            continue
        pairs.add(frozenset((a, b)))
    if problems:
        raise DrawError(list(dict.fromkeys(problems)))
    return pairs


def clean_last_year(people: list[Person], raw: list) -> set[tuple[str, str]]:
    """(giver, receiver) pairs from last year. One way only: if Ann had Ben, Ann can't draw Ben
    again, but Ben can still draw Ann."""
    by_key = {p.name.casefold(): p.name for p in people}
    pairs: set[tuple[str, str]] = set()
    problems: list[str] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            problems.append("Each of last year's matches needs a giver and who they had.")
            continue
        giver, receiver = (str(x or "").strip() for x in item)
        missing = [x for x in (giver, receiver) if x.casefold() not in by_key]
        if missing:
            problems.append(f"Last year's matches name {', '.join(repr(m) for m in missing)}, who isn't in the list.")
            continue
        giver, receiver = by_key[giver.casefold()], by_key[receiver.casefold()]
        if giver == receiver:
            problems.append(f"Last year's matches have {giver} giving to themself.")
            continue
        pairs.add((giver, receiver))
    if problems:
        raise DrawError(list(dict.fromkeys(problems)))
    return pairs


def _blocked(giver: str, receiver: str, exclusions: set[frozenset[str]],
             last_year: set[tuple[str, str]] = frozenset()) -> bool:
    return (giver == receiver or frozenset((giver, receiver)) in exclusions
            or (giver, receiver) in last_year)


def draw(people: list[Person], exclusions: set[frozenset[str]] = frozenset(),
         last_year: set[tuple[str, str]] = frozenset(), *,
         tries: int = 20000, rng=_rng) -> dict[str, str]:
    """Return {giver name: receiver name}. Raises DrawError when no draw fits the rules."""
    names = [p.name for p in people]
    allowed = {g: [r for r in names if not _blocked(g, r, exclusions, last_year)] for g in names}
    stuck = [g for g, options in allowed.items() if not options]
    if stuck:
        raise DrawError(f"{', '.join(stuck)} can't give to anyone with these rules.")

    # Shuffling until one fits gives every valid draw the same chance.
    for _ in range(tries):
        receivers = names[:]
        rng.shuffle(receivers)
        if not any(_blocked(g, r, exclusions, last_year) for g, r in zip(names, receivers)):
            return dict(zip(names, receivers))

    # Tight rules: a matching search finds a draw if there is one, or proves there isn't.
    found = _match(names, allowed, rng)
    if found is None:
        raise DrawError("No draw fits these rules. Remove a rule or add a person.")
    return found


def _match(names: list[str], allowed: dict[str, list[str]], rng) -> dict[str, str] | None:
    giver_of: dict[str, str] = {}  # receiver -> giver

    def place(giver: str, seen: set[str]) -> bool:
        options = allowed[giver][:]
        rng.shuffle(options)
        for receiver in options:
            if receiver in seen:
                continue
            seen.add(receiver)
            if receiver not in giver_of or place(giver_of[receiver], seen):
                giver_of[receiver] = giver
                return True
        return False

    order = names[:]
    rng.shuffle(order)
    for giver in order:
        if not place(giver, set()):
            return None
    return {g: r for r, g in giver_of.items()}


def verify(people: list[Person], exclusions: set[frozenset[str]], assignment: dict[str, str],
           last_year: set[tuple[str, str]] = frozenset()) -> list[str]:
    """Problems with a draw; an empty list means it's valid."""
    names = {p.name for p in people}
    problems = []
    if set(assignment) != names:
        problems.append("Not everyone is giving exactly one gift.")
    receivers = list(assignment.values())
    if sorted(receivers) != sorted(names):
        problems.append("Not everyone is getting exactly one gift.")
    for giver, receiver in assignment.items():
        if giver == receiver:
            problems.append("Someone drew themself.")
        elif frozenset((giver, receiver)) in exclusions:
            problems.append("A rule was broken.")
        elif (giver, receiver) in last_year:
            problems.append("Someone has the same person as last year.")
    return list(dict.fromkeys(problems))
