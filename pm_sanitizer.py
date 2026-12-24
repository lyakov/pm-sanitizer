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

VERSION = "0.1.0"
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
}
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
        self.people = load_toml(home / "people.toml").get("person", [])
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

    def forms(self):
        """(text form, label, ambiguous) for every way a person can appear, longest first."""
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
        return sorted(out, key=lambda x: -len(x[0]))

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


def label_words(lists):
    words = set()
    for p in lists.people:
        words |= set(p["label"].split())
    for g in lists.terms.values():
        words |= set(g.split())
    words |= {"Unknown", "Speaker"}
    return words


def leak_check(turn_texts, lists):
    """Return {token: (kind, [(turn index, snippet)])} for anything that may identify someone."""
    ok = BUILTIN_ALLOW | lists.allow | label_words(lists)
    flags = {}

    def add(tok, kind, i, text, pos):
        snip = text[max(0, pos - 40):pos + len(tok) + 40].replace("\n", " ")
        flags.setdefault(tok, (kind, []))[1].append((i, snip))

    names = {f for f, _, _ in lists.forms()}
    kept = sorted((t for t in lists.allow if not t.isalpha()), key=len, reverse=True)
    for i, text in enumerate(turn_texts):
        for t in kept:   # a kept code like "AB-12" must not raise "AB" again
            text = word_re(t).sub(lambda m: " " * len(m.group(0)), text)
        for f in names:
            for m in word_re(f).finditer(text):
                if f.lower() not in AMBIGUOUS_NAMES:
                    add(f, "listed name still present", i, text, m.start())
        for kind, rx in LEAK_PATTERNS:
            for m in rx.finditer(text):
                if m.group(0) not in ok:
                    add(m.group(0), kind, i, text, m.start())
        for m in re.finditer(r"\b[A-Z]{2,8}s?\b", text):
            if m.group(0) not in ok:
                add(m.group(0), "abbreviation (agency, system or project?)", i, text, m.start())
        for m in re.finditer(r"\b[A-Z][a-z]+[A-Z][A-Za-z]*\b", text):      # TidePortal, McKenzie
            if m.group(0) not in ok:
                add(m.group(0), "word with inner capitals (a product or a name?)", i, text, m.start())
        for m in re.finditer(r"\b[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?\b", text):
            w = m.group(0)
            if w in ok or sentence_start(text, m.start()):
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
        a = input("  Role label for this person (Enter = Unknown Speaker): ").strip()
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
    title = title or "Meeting"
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
        flags = leak_check([out_title] + texts, lists)
        if not flags:
            break
        print(f"\nLeak check: {len(flags)} item(s) to resolve (shown here only, never saved).")
        if no_prompt:
            for tok, (kind, hits) in sorted(flags.items()):
                print(f"  {tok!r}: {kind}, {len(hits)} time(s)")
            sys.exit("Stopped: resolve these first (run without --no-prompt, or edit your lists). Nothing was written.")
        for tok, (kind, hits) in sorted(flags.items()):
            print(f"\n  {tok!r}: {kind}, {len(hits)} time(s)")
            for _, snip in hits[:3]:
                print(f"     ...{snip}...")
            while True:   # every flag must end resolved; nothing is written while one is open
                a = ask("  [p]erson  [t]erm  [a]llow always  [k]eep this run  [q]uit: ", {"p", "t", "a", "k", "q"})
                if a == "q":
                    sys.exit("Stopped. Nothing was written.")
                if a == "p":
                    lab = input("    Role label: ").strip()
                    if lab:
                        lists.add_person(tok, lab)
                        break
                elif a == "t":
                    gen = input("    Generic word: ").strip()
                    if gen:
                        lists.add_term(tok, gen)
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


def cmd_meeting(a):
    home = home_dir()
    lists = Lists(home)
    shared = lists.shared_terms()
    if shared:
        print("Note: these generic words stand for more than one real term, so restore cannot tell them apart: "
              + "; ".join(f"{g!r}" for g in shared))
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
    sys.exit(1 if (unknown or flags or amb) else 0)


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
    have = {p["name"] for p in lists.people}
    used = {p["label"] for p in lists.people}
    added, flagged, orgs = 0, [], {}
    for r in rows:
        name = (r.get("canonical form") or r.get("name") or "").strip()
        if not name or "name" not in r:
            continue
        title = (r.get("title / role") or r.get("title") or "").strip()
        org = (r.get("organization") or "").strip()
        if org and org not in lists.terms and org not in orgs:
            orgs[org] = f"Organization {chr(ord('A') + len(orgs))}"
        if name in have:
            continue
        unique = any(w in title.lower() for w in UNIQUE_TITLE_WORDS)
        base = "Executive" if unique else (re.sub(r"[^\w /&-]", "", title).strip() or "Participant")
        label, k = base, 1
        while label in used:          # a second person with the same role: "Developer B", "Developer C"
            k += 1
            label = f"{base} {chr(ord('A') + k - 1)}"
        used.add(label)
        aliases = re.findall(r"[\"\u201c]([^\"\u201d]+)[\"\u201d]", r.get("notes", ""))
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
