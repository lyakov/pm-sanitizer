#!/usr/bin/env python3
"""pm-sanitizer: make meeting transcripts safe to process on personal machines.

Runs on the PC where the originals are. Python 3.11 or later, standard library
only, no network. See README.md and DESIGN.md.

  python pm_sanitizer.py meeting EXPORT.md [--out trashcan|lab|both] [--title T] [--no-prompt]
  python pm_sanitizer.py check EXPORT.md            leak check only, writes nothing
  python pm_sanitizer.py import-roster ROSTER.md    draft people.toml and terms.toml
  python pm_sanitizer.py restore NOTES.md [--run ID] [--clock]
  python pm_sanitizer.py runs
  python pm_sanitizer.py purge --older-than 180d

Private lists and keys live in %USERPROFILE%\\.pm-sanitizer (or $PM_SANITIZER_HOME):
people.toml, terms.toml, allow.toml, keys.sqlite. The tool refuses to use a
folder inside a Git working tree, so real names cannot be committed by accident.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import tomllib
from pathlib import Path

VERSION = "0.2.2"
SOMEONE = "a colleague"     # stands for a real person the user cannot identify
RUN_RE = re.compile(r"\bR-\d{8}-\d{6}-[0-9a-f]{4}\b")

# First names that are also ordinary English words: never replaced blindly.
AMBIGUOUS_NAMES = {
    "will", "mark", "bill", "may", "june", "april", "august", "rose", "grace", "faith", "hope", "joy",
    "art", "frank", "rich", "sue", "pat", "ray", "dawn", "gene", "sky", "summer", "victor", "chase",
    "lane", "page", "major", "king", "price", "young", "best", "long", "short", "white", "black",
    "brown", "green", "gray", "grey", "hall", "hill", "lee", "wood", "rob", "drew", "jack", "max",
    "guy", "earl", "dean", "don", "sterling", "harry", "terry", "jimmy", "penny", "cash", "chip",
}
# Capitalised words that are fine to keep without asking (on top of allow.toml).
BUILTIN_ALLOW = {
    "I", "OK", "Okay", "AM", "PM", "Mr", "Mrs", "Ms", "Dr", "Sr", "Jr", "SR", "SRs", "RA", "RAs", "IT",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    "January", "February", "March", "April", "May", "June", "July", "August", "September",
    "October", "November", "December", "English", "Spanish", "Russian", "Excel", "Word", "PDF",
    "Q1", "Q2", "Q3", "Q4", "UI", "UAT", "QA", "API", "ID", "IDs", "URL", "VPN", "SSO", "PIN", "FYI", "ETA",
    "AI", "SME", "SMEs", "FAQ",
}
# Common words that start spoken sentences. Any other capitalised word at the start of a
# sentence is flagged unless it also appears in lower case in the same transcript.
SENTENCE_STARTERS = set("""
A About Absolutely Actually After Again Agreed All Alright Also An And Another Any Anyone Anything Anyway
Are As At Awesome Basically Be Because Before Both But By Can Certainly Cool Correct Could Definitely
Did Do Does Done Each Either Even Every Everybody Everyone Everything Exactly Fine First For From
Generally Go Good Got Great Had Has Have He Hello Her Here Hey Hi His Hmm Honestly How However If In
Is It Its Just Last Let Like Look Maybe Me Meanwhile Mhm Might Mm Most Much Must My Next No Nobody
None Nope Nor Not Nothing Now Of Oh Ok On Once One Only Or Other Otherwise Our Overall Perfect Please
Probably Quick Quickly Really Regarding Right Second See Shall She Should Since So Some Somebody
Someone Something Sorry Sounds Still Sure Thank Thanks That The Their Them Then There These They
Third This Those Though To Today Tomorrow Too True Two Uh Um Unless Until Up Us We Well Were What
Whatever When Where Whether Which While Who Why With Without Would Wow Yeah Yep Yes Yesterday Yet
You Your
""".split())

# Titles that point to one person in an organisation: a generic role is used instead.
UNIQUE_TITLE_WORDS = ("chief", "cio", "ciso", "cto", "cfo", "coo", "ceo", "commissioner", "deputy commissioner",
                      "director", "head of", "president", "general counsel", "secretary")


# ---------------------------------------------------------------- folders and lists

def home_dir():
    base = os.environ.get("PM_SANITIZER_HOME") or str(Path.home() / ".pm-sanitizer")
    p = Path(base).expanduser().resolve()
    for parent in [p, *p.parents]:
        if (parent / ".git").exists():
            sys.exit(f"Refusing to use {p}: it is inside a Git working tree ({parent}). "
                     "Private lists must never sit where they could be committed. Set PM_SANITIZER_HOME elsewhere.")
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_toml(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"{path}: {e}")


def q(s):
    return json.dumps(s, ensure_ascii=False)   # a TOML basic string is a JSON string


class Lists:
    """people.toml, terms.toml and allow.toml in the private folder."""

    def __init__(self, home):
        self.home = home
        data = load_toml(home / "people.toml")
        self.people = data.get("person", [])
        by_name = {p.get("name"): p for p in self.people}
        for al in data.get("alias", []):   # added by [s]ame-as answers; appended so hand edits survive
            p = by_name.get(al.get("name"))
            if p is None:
                sys.exit(f"people.toml: alias {al.get('form')!r} points to {al.get('name')!r}, who is not listed")
            p.setdefault("aliases", []).append(al["form"])
        self.run_names = {}       # form -> label, for this run only (a short name two people share)
        self.terms = dict(load_toml(home / "terms.toml").get("terms", {}))
        self.allow = set(load_toml(home / "allow.toml").get("words", []))
        self.amb = {}             # (turn, form, n-th sentence-start use) -> True if a name, False if a word
        self.check_unique()

    def check_unique(self):
        seen = {}
        for p in self.people:
            lab = p.get("label", "").strip()
            if not p.get("name") or not lab:
                sys.exit(f"people.toml: every person needs name and label ({p})")
            if lab in seen and seen[lab] != p["name"]:
                sys.exit(f"people.toml: label {lab!r} is used for two people ({seen[lab]!r} and {p['name']!r}). "
                         "Labels must be unique so restore can map them back.")
            seen[lab] = p["name"]

    def shared_terms(self):
        by = {}
        for real, gen in self.terms.items():
            by.setdefault(gen.lower(), []).append(real)
        return {g: r for g, r in by.items() if len(r) > 1}

    def label_owner(self, label):
        for p in self.people:
            if p["label"].strip().lower() == label.strip().lower():
                return p["name"]
        return None

    def add_alias(self, form, person):
        person.setdefault("aliases", []).append(form)
        with open(self.home / "people.toml", "a", encoding="utf-8") as f:
            f.write(f"\n[[alias]]\nform = {q(form)}\nname = {q(person['name'])}\n")

    def find_people(self, text):
        t = text.strip()
        if not t:
            return []
        rx = re.compile(r"\b" + re.escape(t), re.I)   # match at the start of a word: "bo" finds "Bo Kim", not "Harbor"
        return [p for p in self.people if rx.search(p["name"]) or rx.search(p["label"])
                or any(rx.search(a) for a in p.get("aliases", []))]

    def add_person(self, name, label, aliases=()):
        p = {"name": name, "label": label, "aliases": list(aliases)}
        self.people.append(p)
        self.check_unique()
        with open(self.home / "people.toml", "a", encoding="utf-8") as f:
            f.write(f"\n[[person]]\nname = {q(name)}\nlabel = {q(label)}\naliases = {q(list(aliases))}\n")

    def add_term(self, real, generic):
        self.terms[real] = generic
        path = self.home / "terms.toml"
        new = not path.exists() or "[terms]" not in path.read_text(encoding="utf-8")
        with open(path, "a", encoding="utf-8") as f:
            if new:
                f.write("[terms]\n")
            f.write(f"{q(real)} = {q(generic)}\n")

    def add_allow(self, word):
        self.allow.add(word)
        path = self.home / "allow.toml"
        words = sorted(self.allow)
        path.write_text("# Words the leak check may keep.\nwords = [\n" + "".join(f"  {q(w)},\n" for w in words) + "]\n",
                        encoding="utf-8")

    def shared_forms(self):
        """Short forms (a first or last name) that more than one listed person has."""
        owners = {}
        for f, lab, _ in self._forms():
            owners.setdefault(f, set()).add(lab)
        return {f: labs for f, labs in owners.items() if len(labs) > 1}

    def forms(self):
        """(text form, label, ambiguous) for every way a person can appear, longest first.
        A form that two people share ("Kim") is left out unless the user picked the person
        for this run: it is never guessed."""
        shared = self.shared_forms()
        out = [(f, lab, amb) for f, lab, amb in self._forms() if f not in shared]
        out += [(f, lab, False) for f, lab in self.run_names.items()]
        return sorted(out, key=lambda x: -len(x[0]))

    def _forms(self):
        out = []
        for p in self.people:
            name, lab = p["name"].strip(), p["label"].strip()
            parts = name.split()
            fs = {name}
            if len(parts) >= 2:
                fs |= {f"{parts[-1]}, {' '.join(parts[:-1])}", parts[0], parts[-1]}
            fs |= set(p.get("aliases", []))
            for f in fs:
                f = f.strip()
                if f:
                    out.append((f, lab, f.lower() in AMBIGUOUS_NAMES))
        return list(dict.fromkeys(out))

    def speaker_label(self, raw):
        """'Okafor, Dana (Example Org)' or 'Dana Okafor' -> label, or None."""
        s = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip()
        m = re.match(r"^([^,]+),\s*(.+)$", s)
        candidates = {raw.strip(), s}
        if m:
            candidates.add(f"{m.group(2)} {m.group(1)}")
        for p in self.people:
            names = {p["name"], *p.get("aliases", [])}
            if candidates & names:
                return p["label"]
        return None


# ---------------------------------------------------------------- parsing

TEAMS_MD_TURN = re.compile(r"^\*\*(?P<who>.+?)\*\*\s*\((?P<t>\d{1,2}:\d{2}(?::\d{2})?\s*[AP]M)\):\s*$", re.I)


def parse_teams_md(text):
    """Teams Markdown export: '**Last, First (Org)** (1:01:23 PM):' then '> ' lines."""
    start = None
    m = re.search(r"Meeting Start:\*\*\s*([0-9/]+),\s*([0-9:]+\s*[AP]M)", text, re.I)
    if m:
        try:
            start = dt.datetime.strptime(f"{m.group(1)} {m.group(2).replace(' ', '')}", "%m/%d/%Y %I:%M:%S%p")
        except ValueError:
            start = None
    body = text.split("# Transcript", 1)[1] if "# Transcript" in text else text
    turns, cur = [], None
    for line in body.splitlines():
        h = TEAMS_MD_TURN.match(line.strip())
        if h:
            t = h.group("t").upper().replace(" ", "")
            fmt = "%I:%M:%S%p" if t.count(":") == 2 else "%I:%M%p"
            cur = {"who": h.group("who").strip(), "clock": dt.datetime.strptime(t, fmt).time(), "lines": []}
            turns.append(cur)
        elif cur is not None and line.startswith(">"):
            cur["lines"].append(line[1:].strip())
    turns = [t for t in turns if t["lines"]]
    if not turns:
        sys.exit("No turns found. Expected a Teams Markdown export ('**Name** (1:01:23 PM):' then '> ' lines).")
    return start, turns


def rel_times(turns):
    """Seconds from the first turn (crossing midnight is handled)."""
    base = dt.datetime.combine(dt.date(2000, 1, 1), turns[0]["clock"])
    out = []
    for t in turns:
        d = dt.datetime.combine(dt.date(2000, 1, 1), t["clock"])
        if d < base:
            d += dt.timedelta(days=1)
        out.append(int((d - base).total_seconds()))
    return out


def fmt_rel(s):
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------- replacing

def word_re(form):
    return re.compile(r"(?<![\w-])" + re.escape(form) + r"(?![\w-])")


def sentence_start(text, pos):
    before = text[:pos].rstrip()
    return not before or before[-1] in ".!?:;\"'(" or before.endswith("...")


def replace_text(text, lists, counts, ambiguous_hits, turn=0):
    """Names first (longest form first), then terms. A first name that is also an
    English word ("Will") is replaced when capitalised mid-sentence. At the start
    of a sentence ("Will do." / "Will, send me...") each use needs the user's
    decision; undecided uses are left unchanged and reported in ambiguous_hits."""
    for form, lab, amb in lists.forms():
        if amb:
            k = 0

            def sub(m, form=form, lab=lab, text=text):
                nonlocal k
                if sentence_start(text, m.start()):
                    k += 1
                    decided = lists.amb.get((turn, form, k))
                    if decided is None:
                        ambiguous_hits.add((turn, form, k, text[max(0, m.start() - 40):m.start()] + ">>" + m.group(0)
                                            + "<<" + text[m.end():m.end() + 40]))
                        return m.group(0)
                    if not decided:
                        return m.group(0)
                counts["people"] += 1
                return lab
            text = word_re(form).sub(sub, text)
            continue
        text, n = word_re(form).subn(lab, text)
        counts["people"] += n
    for lab in {lab for _, lab, _ in lists.forms()}:   # first and last name both misheard: one label, not two
        if lab + " " + lab in text:
            text = re.sub(r"(?<![\w-])" + re.escape(lab) + r"(?: " + re.escape(lab) + r")+(?![\w-])", lambda m: lab, text)
    for real in sorted(lists.terms, key=len, reverse=True):
        rx = re.compile(r"(?<![\w-])" + re.escape(real) + r"(?![\w-])", re.I)
        text, n = rx.subn(lists.terms[real], text)
        counts["terms"] += n
    return text


# ---------------------------------------------------------------- leak check

LEAK_PATTERNS = [
    ("email address", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("web address", re.compile(r"\b(?:https?://|www\.)\S+", re.I)),
    ("phone number", re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?!\d)")),
    ("ID-like number", re.compile(r"(?<![\d,.])\d{5,}(?![\d,.])")),
    ("code with letters and digits", re.compile(r"\b(?=[A-Za-z-]*\d)(?=[\d-]*[A-Za-z])[A-Za-z]{1,6}-?\d{2,}[A-Za-z0-9-]*\b")),
]


# Abbreviations that name a role, not a system or an agency.
ROLE_ABBREVIATIONS = {"PM", "BA", "QA", "DBA", "IT", "SME", "SMEs", "UX", "UI", "AI", "VP", "HR"}


def abbreviations(label):
    """Parts of a role label that look like a system, program or agency: AMX, R&Q, ToolName."""
    return [m.group(0) for m in re.finditer(r"[A-Za-z0-9]+(?:&[A-Za-z0-9]+)*", label)
            if m.group(0) not in ROLE_ABBREVIATIONS
            and ("&" in m.group(0) or re.search(r"[A-Za-z0-9][A-Z]|\d{2}", m.group(0)))]


def risky_labels(lists):
    """{label: what is wrong} for labels that could name a system, a program or an organization."""
    bad = {}
    for p in lists.people:
        lab = p["label"]
        hits = [a for a in abbreviations(lab) if a not in lists.allow]
        hits += [t for t in lists.terms if re.search(r"(?<![\w-])" + re.escape(t) + r"(?![\w-])", lab, re.I)]
        if hits:
            bad[lab] = sorted(set(hits))
    return bad


def mask_inserted(text, lists):
    """Hide the labels and generic words this tool put in, as whole phrases only. The single
    words inside them stay checked: a label "TPX SME" must not make "TPX" safe in the text."""
    phrases = {p["label"] for p in lists.people} | set(lists.terms.values())
    for ph in sorted(phrases, key=len, reverse=True):
        text = word_re(ph).sub(lambda m: "x" * len(m.group(0)), text)
    return text


def leak_check(turn_texts, lists):
    """Return {token: (kind, [(turn index, snippet)])} for anything that may identify someone."""
    ok = BUILTIN_ALLOW | lists.allow
    lower = set(re.findall(r"\b[a-z][a-z'-]*\b", " ".join(turn_texts)))
    flags = {}

    def add(tok, kind, i, text, pos):
        shown = turn_texts[i]
        snip = (shown[max(0, pos - 40):pos] + ">>" + tok + "<<" + shown[pos + len(tok):pos + len(tok) + 40]).replace("\n", " ")
        flags.setdefault(tok, (kind, []))[1].append((i, snip))

    names = {f for f, _, _ in lists.forms()}
    shared = {f: labs for f, labs in lists.shared_forms().items() if f not in lists.run_names}
    kept = sorted((t for t in lists.allow if not t.isalpha()), key=len, reverse=True)
    for i, text in enumerate(turn_texts):
        text = mask_inserted(text, lists)
        for t in kept:   # a kept code like "AB-12" must not raise "AB" again
            text = word_re(t).sub(lambda m: " " * len(m.group(0)), text)
        for f in names:
            for m in word_re(f).finditer(text):
                if f.lower() not in AMBIGUOUS_NAMES:
                    add(f, "listed name still present", i, text, m.start())
        for f, labs in shared.items():
            if f in lists.allow:
                continue
            for m in word_re(f).finditer(text):
                add(f, f"name shared by {len(labs)} listed people ({', '.join(sorted(labs))}): which one?",
                    i, text, m.start())
        for kind, rx in LEAK_PATTERNS:
            for m in rx.finditer(text):
                if m.group(0) not in ok:
                    add(m.group(0), kind, i, text, m.start())
        for m in re.finditer(r"\b[A-Z]{2,8}s?\b", text):
            if m.group(0) not in ok:
                add(m.group(0), "abbreviation (agency, system or project?)", i, text, m.start())
        for m in re.finditer(r"\b(?=\w*[a-z0-9][A-Z])[A-Za-z]\w*\b", text):   # TidePortal, eTool, B2Tool
            if m.group(0) not in ok:
                add(m.group(0), "word with inner capitals (a product or a name?)", i, text, m.start())
        for m in re.finditer(r"\b[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?\b", text):
            w = m.group(0)
            if w in ok or w in names or w in shared:
                continue
            if sentence_start(text, m.start()):
                if w in SENTENCE_STARTERS or w.lower() in lower:
                    continue
                add(w, "capitalised word at the start of a sentence, never in lower case (a name?)",
                    i, text, m.start())
                continue
            add(w, "capitalised word mid-sentence (a name?)", i, text, m.start())
    return flags


# ---------------------------------------------------------------- keys

def db(home):
    con = sqlite3.connect(home / "keys.sqlite")
    con.executescript("""
    create table if not exists runs (run_id text primary key, created text, input_sha256 text,
        meeting_start text, turns integer, words integer, counts text);
    create table if not exists keymap (run_id text, kind text, label text, original text);
    create index if not exists keymap_run on keymap(run_id);
    """)
    return con


def new_run_id():
    return f"R-{dt.datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


# ---------------------------------------------------------------- commands

def ask(prompt, choices):
    while True:
        try:
            a = input(prompt).strip().lower()
        except EOFError:
            sys.exit("\nStopped (no more input). Nothing was written.")
        if a in choices:
            return a


def pick_person(lists):
    """Ask for part of a name or label; return the chosen person, or None."""
    while True:
        t = input("    Part of their name or label (Enter = back): ").strip()
        if not t:
            return None
        hits = lists.find_people(t)
        if not hits:
            print("    No listed person matches.")
            continue
        for n, p in enumerate(hits[:9], 1):
            print(f"     {n}. {p['name']} ({p['label']})")
        a = input("    Number (Enter = search again): ").strip()
        if a.isdigit() and 1 <= int(a) <= min(9, len(hits)):
            return hits[int(a) - 1]


def label_problem(lists, lab, name):
    """Why a new label cannot be used, or None."""
    owner = lists.label_owner(lab)
    if owner is not None:
        return (f"{lab!r} is already {owner}'s label. Labels must be unique. "
                "If this is the same person, go back and choose [s]ame.")
    words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]+", name) if len(w) > 1}
    if words & {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'-]+", lab)}:
        return f"{lab!r} contains part of the name. Use a role, for example 'Grants Lead'."
    return None


def ask_new_label(lists, name):
    """A role label no one else has; '' if the user gives up."""
    while True:
        lab = input("    Role label: ").strip()
        if not lab:
            return ""
        problem = label_problem(lists, lab, name)
        if problem is None:
            return lab
        print("    " + problem)
        continue


def likely_words(flags, all_text):
    """Capitalised words that also appear in lower case in this transcript ("Council" and
    "council"). First names that are also words ("Will") are never included."""
    lower = set(re.findall(r"\b[a-z][a-z'-]+\b", all_text))
    return sorted(tok for tok, (kind, _) in flags.items()
                  if kind.startswith("capitalised word") and tok.lower() in lower
                  and tok.lower() not in AMBIGUOUS_NAMES)


def resolve_speakers(turns, lists, no_prompt):
    labels, unknown_n = {}, 0
    for raw in dict.fromkeys(t["who"] for t in turns):
        lab = lists.speaker_label(raw)
        if lab:
            labels[raw] = lab
            continue
        if no_prompt:
            sys.exit(f"Speaker not in people.toml: {raw!r}. Add them, or run without --no-prompt.")
        print(f"\nSpeaker not in your list: {raw}")
        while True:
            a = input("  Role label for this person, s = same as a listed person, Enter = Unknown Speaker: ").strip()
            if a.lower() == "s":
                person = pick_person(lists)
                if person:
                    lists.add_alias(raw, person)
                    a = person["label"]
                    labels[raw] = a
                    break
                continue
            if a and label_problem(lists, a, re.sub(r"\s*\([^)]*\)\s*$", "", raw)):
                print("  " + label_problem(lists, a, re.sub(r"\s*\([^)]*\)\s*$", "", raw)))
                continue
            break
        if raw in labels:
            continue
        if a:
            name = re.sub(r"\s*\([^)]*\)\s*$", "", raw).strip()
            m = re.match(r"^([^,]+),\s*(.+)$", name)
            canonical = f"{m.group(2)} {m.group(1)}" if m else name
            lists.add_person(canonical, a, [raw] if raw != canonical else [])
            labels[raw] = a
        else:
            unknown_n += 1
            labels[raw] = None
    # Number unknown speakers only when there is more than one.
    unknowns = [r for r, l in labels.items() if l is None]
    for k, raw in enumerate(unknowns, 1):
        labels[raw] = "Unknown Speaker" if len(unknowns) == 1 else f"Unknown Speaker {k}"
    return labels


def sanitize(path, lists, no_prompt, title):
    raw_bytes = Path(path).read_bytes()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    start, turns = parse_teams_md(text)
    speakers = resolve_speakers(turns, lists, no_prompt)
    given_title, title = bool(title), title or "Meeting"
    for _ in range(20):
        counts = {"people": 0, "terms": 0}
        amb = set()
        out_title = replace_text(title, lists, counts, amb, turn=-1)
        texts = [replace_text(" ".join(t["lines"]), lists, counts, amb, turn=n) for n, t in enumerate(turns)]
        if amb:
            if no_prompt:
                sys.exit(f"Stopped: {len(amb)} use(s) of a first name that is also a word, at the start of a "
                         "sentence. Run without --no-prompt to decide each one.")
            print(f"\n{len(amb)} use(s) of a first name that is also a word, at the start of a sentence.")
            for turn, form, k, snip in sorted(amb):
                print(f"  ...{snip}...")
                a = ask(f"  Is this '{form}' the [n]ame or the [w]ord? ", {"n", "w"})
                lists.amb[(turn, form, k)] = a == "n"
            continue
        flags = leak_check(([out_title] if given_title else []) + texts, lists)
        if not flags:
            break
        print(f"\nLeak check: {len(flags)} item(s) to resolve (shown here only, never saved).")
        words = [] if no_prompt else likely_words(flags, " ".join(texts))
        if words:
            print(f"\n{len(words)} capitalised word(s) that also appear in lower case in this meeting, "
                  "so they are probably ordinary words:")
            print("  " + ", ".join(words))
            a = ask("  [a]llow all always  [o]ne by one: ", {"a", "o"})
            if a == "a":
                for w in words:
                    lists.add_allow(w)
                continue
        if no_prompt:
            for tok, (kind, hits) in sorted(flags.items()):
                print(f"  {tok!r}: {kind}, {len(hits)} time(s)")
            sys.exit("Stopped: resolve these first (run without --no-prompt, or edit your lists). Nothing was written.")
        replaced = set()
        order = sorted(flags.items())
        for n, (tok, (kind, hits)) in enumerate(order, 1):
            base = re.sub(r"['\u2019]s$", "", tok)
            if base in replaced:
                continue   # "Danna's" is settled by the answer for "Danna"
            print(f"\n  {n} of {len(order)}  {tok!r}: {kind}, {len(hits)} time(s)")
            for _, snip in hits[:3]:
                print(f"     ...{snip}...")
            while True:   # every flag must end resolved; nothing is written while one is open
                a = ask("  [s]ame as a listed person  [p]erson (new)  [u]nknown person  [t]erm  [a]llow always  "
                        "[k]eep this run  [q]uit: ", {"s", "p", "u", "t", "a", "k", "q"})
                if a == "q":
                    sys.exit("Stopped. Nothing was written.")
                if a == "s":
                    person = pick_person(lists)
                    if person:
                        if base in lists.shared_forms():
                            lists.run_names[base] = person["label"]   # shared short name: this run only
                        else:
                            lists.add_alias(base, person)
                        replaced.add(base)
                        break
                elif a == "p":
                    lab = ask_new_label(lists, base)
                    if lab:
                        lists.add_person(base, lab)
                        replaced.add(base)
                        break
                elif a == "u":
                    lists.run_names[base] = SOMEONE   # a real person, but who? This run only.
                    replaced.add(base)
                    break
                elif a == "t":
                    gen = input("    Generic word: ").strip()
                    if gen:
                        lists.add_term(base, gen)
                        replaced.add(base)
                        break
                elif a == "a":
                    lists.add_allow(tok)
                    break
                else:
                    lists.allow.add(tok)   # keep for this run only
                    break
    else:
        sys.exit("Stopped: the leak check did not settle after 20 rounds. Nothing was written.")
    rel = rel_times(turns)
    # Relative times count from the first turn, so restore needs that turn's clock time.
    if start:
        start = dt.datetime.combine(start.date(), turns[0]["clock"])
    out = []
    for t, s, txt in zip(turns, rel, texts):
        out.append({"label": speakers[t["who"]], "rel": s, "text": txt})
    return {"start": start, "turns": out, "title": out_title, "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "counts": counts, "speakers": speakers}


def write_outputs(res, lists, src, kind, home):
    run_id = new_run_id()
    st = res["start"]
    date = f"{st:%B} {st.day}, {st.year}" if st else "date not given"
    length = fmt_rel(res["turns"][-1]["rel"]) if res["turns"] else "0:00"
    stem = Path(src).with_suffix("")
    written = []
    if kind in ("trashcan", "both"):
        lines = [f"{res['title']} [{run_id}]", f"{date}, {length}"]
        for t in res["turns"]:
            lines += [f"{t['label']} {fmt_rel(t['rel'])}", t["text"]]
        p = Path(f"{stem}-sanitized.txt")
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(p)
    if kind in ("lab", "both"):
        lines = [f"# {res['title']}", "", f"- Source ID: S-{res['sha256'][:10]}", f"- SHA-256 of the original: {res['sha256']}",
                 f"- Date: {date}", f"- Sanitized by pm-sanitizer {VERSION}, run {run_id}", ""]
        for n, t in enumerate(res["turns"], 1):
            lines.append(f"L{n:03d} [{fmt_rel(t['rel'])}] {t['label']}: {t['text']}")
        p = Path(f"{stem}-lab.md")
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        written.append(p)
    con = db(home)
    words = sum(len(t["text"].split()) for t in res["turns"])
    con.execute("insert into runs values (?,?,?,?,?,?,?)", (run_id, dt.datetime.now().isoformat(timespec="seconds"),
                res["sha256"], res["start"].isoformat() if res["start"] else None, len(res["turns"]), words,
                json.dumps(res["counts"])))
    used = {t["label"] for t in res["turns"]}
    for p in lists.people:
        con.execute("insert into keymap values (?,?,?,?)", (run_id, "person", p["label"], p["name"]))
    for real, gen in lists.terms.items():
        con.execute("insert into keymap values (?,?,?,?)", (run_id, "term", gen, real))
    con.commit()
    print(f"\nRun {run_id}: {len(res['turns'])} turns, {words} words, {len(used)} speakers; "
          f"replaced {res['counts']['people']} name(s) and {res['counts']['terms']} term(s).")
    for p in written:
        print(f"  wrote {p}")
    print("Check the output once before copying it anywhere.")


def print_risky(bad):
    print(f"{len(bad)} role label(s) contain something that may name a system, program or organization:")
    for lab, hits in sorted(bad.items()):
        print(f"  {lab!r}: {', '.join(hits)}")


def cmd_meeting(a):
    home = home_dir()
    lists = Lists(home)
    shared = lists.shared_terms()
    if shared:
        print("Note: these generic words stand for more than one real term, so restore cannot tell them apart: "
              + "; ".join(f"{g!r}" for g in shared))
    bad = risky_labels(lists)
    if bad:
        print_risky(bad)
        sys.exit("Stopped: labels go into the output as they are. Change these in people.toml first, or add a "
                 "harmless abbreviation to allow.toml. Nothing was written.")
    res = sanitize(a.file, lists, a.no_prompt, a.title)
    write_outputs(res, lists, a.file, a.out, home)


def cmd_check(a):
    home = home_dir()
    lists = Lists(home)
    text = Path(a.file).read_text(encoding="utf-8-sig", errors="replace")
    _, turns = parse_teams_md(text)
    counts, amb = {"people": 0, "terms": 0}, set()
    texts = [replace_text(" ".join(t["lines"]), lists, counts, amb, turn=n) for n, t in enumerate(turns)]
    unknown = [w for w in dict.fromkeys(t["who"] for t in turns) if not lists.speaker_label(w)]
    flags = leak_check(texts, lists)
    print(f"{len(turns)} turns; {len(unknown)} speaker(s) not in your list; {len(flags)} leak-check item(s); "
          f"{len(amb)} first-name use(s) to decide (name or word). Nothing written.")
    for w in unknown:
        print(f"  speaker not in your list: {w!r}")
    for tok, (kind, hits) in sorted(flags.items()):
        print(f"  {tok!r}: {kind}, {len(hits)} time(s)")
    bad = risky_labels(lists)
    if bad:
        print_risky(bad)
    sys.exit(1 if (unknown or flags or amb or bad) else 0)


def neutral_title(title, orgs):
    """A role label from a roster title, without system, program and organization names."""
    t = re.sub(r"[^\w /&-]", "", title)
    for o in sorted(orgs, key=len, reverse=True):
        t = re.sub(r"(?<![\w-])" + re.escape(o) + r"(?![\w-])", " ", t, flags=re.I)
    for a in abbreviations(t):
        t = re.sub(r"(?<![A-Za-z0-9&])" + re.escape(a) + r"(?![A-Za-z0-9&])", " ", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"^[\s/&-]+|[\s/&-]+$", "", t)
    t = re.sub(r"\s*/[\s/&-]*", " / ", t)
    return t or "Participant"


def cmd_import_roster(a):
    home = home_dir()
    lists = Lists(home)
    text = Path(a.file).read_text(encoding="utf-8")
    head, rows = None, []
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("|") or re.match(r"^\|[\s:|-]+\|$", s):
            if not s.startswith("|"):
                head = None
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if head is None:
            head = [c.lower() for c in cells]
            continue
        rows.append(dict(zip(head, cells)))
    org_names = {x.strip() for r in rows for x in
                 re.split(r"\s+/\s+", re.sub(r"\s*\([^)]*\)", "", r.get("organization") or "")) if x.strip()}
    have = {p["name"] for p in lists.people}
    used = {p["label"] for p in lists.people}
    added, flagged, orgs = 0, [], {}
    for r in rows:
        name = (r.get("canonical form") or r.get("name") or "").strip()
        if not name or "name" not in r:
            continue
        title = (r.get("title / role") or r.get("title") or "").strip()
        org = (r.get("organization") or "").strip()
        for part in re.split(r"\s+/\s+", re.sub(r"\s*\([^)]*\)", "", org)):   # "Acme / AcmeTool (vendor)"
            part = part.strip()
            if part and part not in lists.terms and part not in orgs:
                n = len(orgs)
                while f"Organization {chr(ord('A') + n)}" in set(lists.terms.values()) | set(orgs.values()):
                    n += 1
                orgs[part] = f"Organization {chr(ord('A') + n)}"
        if name in have:
            continue
        unique = any(w in title.lower() for w in UNIQUE_TITLE_WORDS)
        base = "Executive" if unique else neutral_title(title, set(lists.terms) | org_names)
        label, k = base, 1
        while label in used:          # a second person with the same role: "Developer B", "Developer C"
            k += 1
            label = f"{base} {chr(ord('A') + k - 1)}"
        used.add(label)
        aliases = re.findall(r"[\"\u201c]([^\"\u201d]+)[\"\u201d]", r.get("notes", ""))
        # Only quoted text that looks like a name: one to three capitalised words.
        aliases = [x for x in aliases if re.fullmatch(r"[A-Z][\w.'-]*(?: [A-Z][\w.'-]*){0,2}", x)]
        if r.get("name") and r["name"] != name:
            aliases.append(r["name"])
        lists.add_person(name, label, sorted(set(aliases)))
        have.add(name)
        added += 1
        if unique:
            flagged.append(label)
    for org, gen in orgs.items():
        lists.add_term(org, gen)
    print(f"Added {added} people and {len(orgs)} organizations to {home}.")
    if flagged:
        print(f"{len(flagged)} title(s) that point to one person became 'Executive...'. Edit people.toml to pick "
              "generic roles you like (for example 'Security Lead').")
    lists = Lists(home)
    bad = risky_labels(lists)
    if bad:
        print_risky(bad)
        print("Change these in people.toml. The meeting command refuses to run until they are fixed.")
    print("Review people.toml and terms.toml before the first real run: give organizations generic words you can read "
          "(for example 'the partner agency') and check that every label is unique.")


def cmd_restore(a):
    home = home_dir()
    text = Path(a.file).read_text(encoding="utf-8", errors="replace")
    run = a.run or (RUN_RE.search(text).group(0) if RUN_RE.search(text) else None)
    if not run:
        sys.exit("No run ID found in the file. Pass --run R-... (see 'runs').")
    con = db(home)
    row = con.execute("select meeting_start from runs where run_id=?", (run,)).fetchone()
    if not row:
        sys.exit(f"No key for run {run} (purged, or made on another PC).")
    keys = con.execute("select kind, label, original from keymap where run_id=?", (run,)).fetchall()
    gen_count = {}
    for kind, lab, orig in keys:
        gen_count[(kind, lab.lower())] = gen_count.get((kind, lab.lower()), 0) + 1
    restored, skipped = 0, set()
    for kind, lab, orig in sorted(keys, key=lambda k: -len(k[1])):
        if gen_count[(kind, lab.lower())] > 1:
            skipped.add(lab)
            continue
        rx = re.compile(r"(?<![\w-])" + re.escape(lab) + r"(?![\w-])", re.I if kind == "term" else 0)
        text, n = rx.subn(orig, text)
        restored += n
    if a.clock and row[0]:
        start = dt.datetime.fromisoformat(row[0])

        def clock(m):
            parts = [int(x) for x in m.group(2).split(":")]
            secs = parts[-1] + 60 * parts[-2] + (3600 * parts[0] if len(parts) == 3 else 0)
            return m.group(1) + (start + dt.timedelta(seconds=secs)).strftime("%I:%M:%S %p").lstrip("0")
        text = re.sub(r"(@ |\[)(\d{1,2}:\d{2}(?::\d{2})?)(?=[\]\s\"])", clock, text)
    persons = [lab for kind, lab, _ in keys if kind == "person"]
    loose = sorted({w.lower() for lab in persons for w in lab.split()[-1:] if len(w) > 3}
                   & {w.lower() for w in re.findall(r"\b[a-z]+\b", text)})
    out = Path(a.file).with_name(Path(a.file).stem + "-restored" + Path(a.file).suffix)
    out.write_text(text, encoding="utf-8")
    print(f"Run {run}: restored {restored} label(s) -> {out}")
    print("This file contains real names again. Keep it on this PC.")
    if skipped:
        print(f"Not restored (one generic word for several real terms): {', '.join(sorted(skipped))}")
    if loose:
        print(f"Check by hand: role words used loosely in the text, maybe a reworded label: {', '.join(loose)}")


def cmd_runs(a):
    con = db(home_dir())
    for r in con.execute("select run_id, created, meeting_start, turns, words, counts from runs order by created"):
        print(f"{r[0]}  made {r[1]}  meeting {r[2] or '-'}  {r[3]} turns  {r[4]} words  {r[5]}")


def cmd_purge(a):
    m = re.fullmatch(r"(\d+)d", a.older_than)
    if not m:
        sys.exit("--older-than takes days, for example 180d")
    cut = (dt.datetime.now() - dt.timedelta(days=int(m.group(1)))).isoformat(timespec="seconds")
    con = db(home_dir())
    ids = [r[0] for r in con.execute("select run_id from runs where created <= ?", (cut,))]
    con.executemany("delete from keymap where run_id=?", [(i,) for i in ids])
    con.executemany("delete from runs where run_id=?", [(i,) for i in ids])
    con.commit()
    con.execute("vacuum")
    print(f"Deleted the keys of {len(ids)} run(s). Notes from those runs can no longer be restored.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pm_sanitizer.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("meeting", help="sanitize a meeting transcript")
    p.add_argument("file")
    p.add_argument("--out", choices=["trashcan", "lab", "both"], default="trashcan")
    p.add_argument("--title", default="", help="meeting title for the output (sanitized too); default 'Meeting'")
    p.add_argument("--no-prompt", action="store_true", help="never ask; stop if anything needs a decision")
    p.set_defaults(f=cmd_meeting)
    p = sub.add_parser("check", help="leak check only, writes nothing")
    p.add_argument("file")
    p.set_defaults(f=cmd_check)
    p = sub.add_parser("import-roster", help="add people and organizations from the Stakeholder Roster")
    p.add_argument("file")
    p.set_defaults(f=cmd_import_roster)
    p = sub.add_parser("restore", help="put real names back into model output")
    p.add_argument("file")
    p.add_argument("--run")
    p.add_argument("--clock", action="store_true", help="also turn relative times into clock times")
    p.set_defaults(f=cmd_restore)
    p = sub.add_parser("runs", help="list past runs")
    p.set_defaults(f=cmd_runs)
    p = sub.add_parser("purge", help="delete old keys")
    p.add_argument("--older-than", required=True)
    p.set_defaults(f=cmd_purge)
    a = ap.parse_args(argv)
    a.f(a)


if __name__ == "__main__":
    main()
