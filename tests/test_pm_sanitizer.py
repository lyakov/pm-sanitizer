"""Tests for pm_sanitizer.py. Made-up data only. Run: python -m unittest -v"""
import builtins
import contextlib
import io
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import pm_sanitizer as ps  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
REAL_NAMES = ["Dana", "Okafor", "Dayna", "Marisol", "Vega", "Theo", "Lindqvist", "Brennan", "Tom", "Reyes",
              "Harbor City", "Bluestone"]


def run(*argv):
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out):
        try:
            ps.main(list(argv))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            if isinstance(e.code, str):
                out.write(e.code)
    return code, out.getvalue()


class Script:
    """Answers prompts like a user would. name_or_word: answers for each
    sentence-start first name, in order. flags: answer per flagged token."""
    def __init__(self, name_or_word=(), flags=None, label="", generic="the system", find=(), batch="o"):
        self.now = list(name_or_word)
        self.find = list(find)      # answers to "part of their name", then "Number"
        self.batch = batch
        self.labels = [label] if isinstance(label, str) else list(label)
        self.flags = flags or {}
        self.generic, self.current = generic, None
        self.real_print = builtins.print

    def print(self, *a, **k):
        m = re.match(r"\s+(?:\d+ of \d+  )?['\"](.+?)['\"]: ", " ".join(str(x) for x in a))
        if m:
            self.current = m.group(1)
        self.real_print(*a, **k)

    def input(self, prompt=""):
        if "the [n]ame or the [w]ord" in prompt:
            return self.now.pop(0)
        if "[p]erson" in prompt:
            return self.flags.get(self.current, "k")
        if "Role label" in prompt:
            return self.labels.pop(0) if len(self.labels) > 1 else self.labels[0]
        if "Part of their name" in prompt or prompt.strip().startswith("Number"):
            return self.find.pop(0)
        if "[a]llow all always" in prompt:
            return self.batch
        if "Generic word" in prompt:
            return self.generic
        raise AssertionError(f"unexpected prompt: {prompt!r}")

    def patch(self):
        st = contextlib.ExitStack()
        st.enter_context(mock.patch.object(builtins, "input", self.input))
        st.enter_context(mock.patch.object(builtins, "print", self.print))
        return st


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "private"
        os.environ["PM_SANITIZER_HOME"] = str(self.home)
        self.work = self.tmp / "work"
        self.work.mkdir()
        for f in FIX.iterdir():
            shutil.copy(f, self.work / f.name)

    def tearDown(self):
        shutil.rmtree(self.tmp)
        os.environ.pop("PM_SANITIZER_HOME", None)

    def import_roster(self):
        code, out = run("import-roster", str(self.work / "roster.md"))
        self.assertEqual(code, 0, out)
        return out


class TestRosterImport(Base):
    def test_people_terms_and_unique_titles(self):
        out = self.import_roster()
        self.assertIn("Added 5 people and 2 organizations", out)
        lists = ps.Lists(self.home)
        labels = {p["name"]: p["label"] for p in lists.people}
        self.assertEqual(labels["Tom Reyes"], "Executive")          # unique title -> generic role
        self.assertEqual(labels["Marisol Vega"], "Developer")
        self.assertEqual(labels["Theo Lindqvist"], "Developer B")   # same role -> unique label
        self.assertIn("Dayna", next(p for p in lists.people if p["name"] == "Dana Okafor")["aliases"])
        self.assertEqual(set(lists.terms), {"Harbor City Water Authority", "Bluestone Systems"})
        self.assertEqual(len(set(lists.terms.values())), 2)

    def test_import_cleans_labels_orgs_and_aliases(self):
        roster = self.work / "roster.md"
        roster.write_text(roster.read_text() + "\n## More\n\n| Name | Title / Role | Organization | Canonical Form | Notes |\n"
                          "|---|---|---|---|---|\n"
                          "| Pia Lund | TPX SME | Fernhill / FernTool (vendor) | Pia Lund | Was \"organizer / lead\" before |\n"
                          "| Ned Osei | R&Q / QXR-Data Integration | Fernhill | Ned Osei | |\n"
                          "| Ula Brandt | 727 Fernhill Support | Fernhill | Ula Brandt | |\n")
        self.import_roster()
        lists = ps.Lists(self.home)
        labels = {p["name"]: p["label"] for p in lists.people}
        self.assertEqual(labels["Pia Lund"], "SME")
        self.assertEqual(labels["Ned Osei"], "Data Integration")
        self.assertEqual(labels["Ula Brandt"], "Support")
        self.assertIn("Fernhill", lists.terms)
        self.assertIn("FernTool", lists.terms)
        self.assertEqual(next(p for p in lists.people if p["name"] == "Pia Lund")["aliases"], [])
        self.assertEqual(ps.risky_labels(lists), {})

    def test_reimport_keeps_labels(self):
        self.import_roster()
        before = {p["name"]: p["label"] for p in ps.Lists(self.home).people}
        out = self.import_roster()
        self.assertIn("Added 0 people", out)
        self.assertEqual(before, {p["name"]: p["label"] for p in ps.Lists(self.home).people})


class TestMeeting(Base):
    def test_clean_meeting_no_names_left(self):
        self.import_roster()
        # "Will do." is the word, "Will, send me..." is the name.
        with Script(name_or_word=["w", "n"]).patch():
            code, out = run("meeting", str(self.work / "meeting-clean.md"), "--out", "both")
        self.assertEqual(code, 0, out)
        txt = (self.work / "meeting-clean-sanitized.txt").read_text()
        lab = (self.work / "meeting-clean-lab.md").read_text()
        for name in REAL_NAMES:
            self.assertNotIn(name, txt, name)
            self.assertNotIn(name, lab, name)
        self.assertIn("Integration Lead 0:00", txt)                # relative time from the first turn
        self.assertIn("Executive 1:57", txt)
        self.assertIn("I will run the replica", txt)                # the verb "will" is untouched
        self.assertIn("Thanks Database Administrator", txt)         # mid-sentence name replaced
        self.assertIn("Will do. Database Administrator, send me", txt)
        self.assertRegex(txt.splitlines()[0], ps.RUN_RE)            # run ID in the title line
        self.assertIn("March 4, 2026, 2:25", txt)
        self.assertRegex(lab, r"L001 \[0:00\] Integration Lead: Good morning\.")
        self.assertIn("SHA-256 of the original:", lab)

    def test_leaky_meeting_is_stopped_without_prompt(self):
        self.import_roster()
        code, out = run("meeting", str(self.work / "meeting-leaky.md"), "--no-prompt")
        self.assertNotEqual(code, 0)
        self.assertIn("Speaker not in people.toml: 'Speaker 1'", out)
        self.assertFalse((self.work / "meeting-leaky-sanitized.txt").exists())

    def test_check_lists_every_leak_kind(self):
        self.import_roster()
        code, out = run("check", str(self.work / "meeting-leaky.md"))
        self.assertEqual(code, 1)
        for kind in ("email address", "phone number", "code with letters and digits", "Speaker 1",
                     "2 first-name use(s) to decide"):
            self.assertIn(kind, out)
        self.assertIn("'TidePortal'", out)

    def test_stops_on_name_or_word_without_prompt(self):
        self.import_roster()
        code, out = run("meeting", str(self.work / "meeting-clean.md"), "--no-prompt")
        self.assertNotEqual(code, 0)
        self.assertIn("first name that is also a word", out)

    def test_unknown_speaker_and_flags_interactive(self):
        self.import_roster()
        sc = Script(name_or_word=["w", "n"], label="",
                    flags={"TidePortal": "t", "PRJ-4471": "t", "dana.okafor@hcwa.example": "t",
                           "555-201-3344": "t"})
        with sc.patch():
            code, out = run("meeting", str(self.work / "meeting-leaky.md"))
        self.assertEqual(code, 0, out)
        txt = (self.work / "meeting-leaky-sanitized.txt").read_text()
        self.assertIn("Unknown Speaker 0:45", txt)              # one unknown: no number
        self.assertIn("the system", txt)
        self.assertNotIn("@", txt)
        self.assertNotIn("4471", txt)
        for name in REAL_NAMES:
            self.assertNotIn(name, txt, name)

    def test_refuses_lists_inside_git(self):
        repo = self.tmp / "repo"
        (repo / ".git").mkdir(parents=True)
        os.environ["PM_SANITIZER_HOME"] = str(repo / "lists")
        code, out = run("runs")
        self.assertNotEqual(code, 0)
        self.assertIn("inside a Git working tree", out)


class TestLabelLeaks(Base):
    """0.2.0 treated every word of every label as safe in the meeting text."""

    def write(self, label, text):
        lists = ps.Lists(self.home if self.home.exists() else ps.home_dir())
        lists.add_person("Pia Lund", label)
        f = self.work / "m.md"
        f.write_text("**Meeting Start:** 3/4/2026, 9:59:40 AM\n\n**Lund, Pia** (10:00:05 AM):\n> " + text + "\n")
        return str(f)

    def test_words_inside_labels_stay_checked(self):
        f = self.write("TPX SME", "We moved the TPX server. Then Pia agreed.")
        code, out = run("check", f)
        self.assertEqual(code, 1)
        self.assertIn("'TPX': abbreviation", out)
        self.assertIn("'TPX SME': TPX", out)

    def test_meeting_refuses_risky_label(self):
        f = self.write("TPX SME", "All good here.")
        code, out = run("meeting", f)
        self.assertNotEqual(code, 0)
        self.assertIn("Nothing was written", out)
        self.assertFalse((self.work / "m-sanitized.txt").exists())

    def test_label_with_organization_name_is_risky(self):
        self.import_roster()
        f = self.write("Bluestone Systems Lead", "All good here.")
        code, out = run("meeting", f)
        self.assertNotEqual(code, 0)
        self.assertIn("'Bluestone Systems Lead': Bluestone Systems", out)

    def test_inserted_labels_and_default_title_are_not_flagged(self):
        f = self.write("Release Manager", "I asked Pia about it. We agreed.")
        code, out = run("meeting", f, "--no-prompt")
        self.assertEqual(code, 0, out)
        self.assertIn("I asked Release Manager about it.", (self.work / "m-sanitized.txt").read_text())

    def test_given_title_is_checked(self):
        f = self.write("Release Manager", "All good here.")
        code, out = run("meeting", f, "--no-prompt", "--title", "Notes on TidePortal")
        self.assertNotEqual(code, 0)
        self.assertIn("'TidePortal'", out)

    def test_inner_capitals_and_digit_names(self):
        f = self.write("Release Manager", "We use eTidePool and B2Tide daily.")
        code, out = run("check", f)
        self.assertIn("'eTidePool'", out)
        self.assertIn("'B2Tide'", out)


class TestAnswers(Base):
    """0.2.2: unknown person, possessives, readable context, doubled names."""

    def go(self, text, **kw):
        self.import_roster()
        f = self.work / "m.md"
        f.write_text("**Meeting Start:** 3/4/2026, 9:59:40 AM\n\n**Okafor, Dana** (10:00:05 AM):\n> " + text + "\n")
        with Script(**kw).patch():
            code, out = run("meeting", str(f))
        self.assertEqual(code, 0, out)
        return out, (self.work / "m-sanitized.txt").read_text()

    def test_unknown_person_is_replaced_for_this_run_only(self):
        out, txt = self.go("I spoke with Fenwick and saw Fenwick's plan.", flags={"Fenwick": "u"})
        self.assertIn("I spoke with a colleague and saw a colleague's plan.", txt)
        self.assertNotIn("\"Fenwick's\": ", out)                  # settled by the first answer
        code, out = run("check", str(self.work / "m.md"))
        self.assertIn("'Fenwick'", out)

    def test_possessive_alone_becomes_an_alias_without_s(self):
        out, txt = self.go("We used Danna's notes.", flags={"Danna's": "s"}, find=["okafor", "1"])
        self.assertIn("We used Integration Lead's notes.", txt)
        dana = next(p for p in ps.Lists(self.home).people if p["name"] == "Dana Okafor")
        self.assertIn("Danna", dana["aliases"])

    def test_context_shows_labels_and_marks_the_word(self):
        out, _ = self.go("Then Marisol asked Fenwick about it.", flags={"Fenwick": "u"})
        self.assertIn("Then Developer asked >>Fenwick<< about it.", out)

    def test_two_misheard_names_give_one_label(self):
        _, txt = self.go("I asked Danna Okkafor about it.", flags={"Danna": "s", "Okkafor": "s"},
                         find=["okafor", "1", "okafor", "1"])
        self.assertIn("I asked Integration Lead about it.", txt)


class TestRestore(Base):
    def sanitize(self):
        self.import_roster()
        with Script(name_or_word=["w", "n"]).patch():
            code, out = run("meeting", str(self.work / "meeting-clean.md"))
        self.assertEqual(code, 0, out)
        return ps.RUN_RE.search((self.work / "meeting-clean-sanitized.txt").read_text()).group(0)

    def test_restore_names_and_clock(self):
        rid = self.sanitize()
        notes = self.work / "notes.md"
        notes.write_text(f"| Meeting Title | Meeting [{rid}] |\n"
                         "| A1 | Confirm the window with Organization A | Integration Lead | today | "
                         'L005 [Evidence: Executive @ 1:57 "please confirm the window"] |\n'
                         "The developer said the build is ready [A1].\n")
        code, out = run("restore", str(notes), "--clock")
        self.assertEqual(code, 0, out)
        r = (self.work / "notes-restored.md").read_text()
        self.assertIn("Dana Okafor", r)
        self.assertIn("Tom Reyes @ 10:02:02 AM", r)
        self.assertIn("Harbor City Water Authority", r)
        self.assertIn("contains real names", out)
        self.assertIn("developer", out)                         # loosely used role word is reported

    def test_runs_and_purge(self):
        self.sanitize()
        code, out = run("runs")
        self.assertRegex(out, ps.RUN_RE)
        code, out = run("purge", "--older-than", "0d")
        self.assertIn("Deleted the keys of 1 run", out)
        con = sqlite3.connect(self.home / "keys.sqlite")
        self.assertEqual(con.execute("select count(*) from keymap").fetchone()[0], 0)


class TestV2(Base):
    """Same-as answers, shared short names, the ordinary-words batch, sentence starts."""

    def setUp(self):
        super().setUp()
        self.import_roster()
        lists = ps.Lists(self.home)
        lists.add_person("Ada Kim", "Analyst")
        lists.add_person("Bo Kim", "Tester")

    def test_check_flags_v2_items(self):
        code, out = run("check", str(self.work / "meeting-v2.md"))
        self.assertEqual(code, 1)
        self.assertIn("'Brennan, William (Harbor City Water Authority)'", out)
        self.assertIn("'Fenwick': capitalised word at the start of a sentence", out)   # was missed in 0.1
        self.assertIn("'Danna': capitalised word at the start of a sentence", out)
        self.assertIn("'Kim': name shared by 2 listed people (Analyst, Tester)", out)
        self.assertIn("'Council': capitalised word mid-sentence", out)
        self.assertNotIn("'AI'", out)
        self.assertNotIn("'SMEs'", out)

    def test_same_as_batch_and_shared_name(self):
        sc = Script(batch="a",
                    flags={"Danna": "s", "Fenwick": "p", "Kim": "s"},
                    label=["unused"],
                    find=["brennan", "1", "okafor", "1", "Bo", "1"])
        # Speaker prompt: "s" -> pick Brennan. Fenwick: "Database Administrator" is taken, so
        # the tool asks again; "Fenwick Lead" holds the name, so it asks again and gets "Grants Lead".
        sc.labels = ["s", "Database Administrator", "Fenwick Lead", "Grants Lead"]
        with sc.patch():
            code, out = run("meeting", str(self.work / "meeting-v2.md"))
        self.assertEqual(code, 0, out)
        self.assertIn("is already Will Brennan's label", out)
        txt = (self.work / "meeting-v2-sanitized.txt").read_text()
        self.assertIn("Database Administrator 0:40", txt)                  # speaker matched by alias
        self.assertIn("Integration Lead here", txt)                        # misheard name -> alias
        self.assertIn("contains part of the name", out)
        self.assertIn("Grants Lead asked about the AI pilot", txt)
        self.assertIn("Tester said the replica is slow. I think Tester means", txt)
        self.assertIn("the Youth Council today", txt)                      # allowed in the batch
        # Aliases are saved for next time; the shared short name is not.
        lists = ps.Lists(self.home)
        brennan = next(p for p in lists.people if p["name"] == "Will Brennan")
        self.assertIn("Brennan, William (Harbor City Water Authority)", brennan["aliases"])
        dana = next(p for p in lists.people if p["name"] == "Dana Okafor")
        self.assertIn("Danna", dana["aliases"])
        self.assertEqual(lists.run_names, {})
        self.assertIn("Council", lists.allow)
        code, out = run("check", str(self.work / "meeting-v2.md"))
        self.assertIn("'Kim': name shared by 2", out)                     # asked again next run
        self.assertNotIn("'Danna'", out)
        self.assertNotIn("Brennan, William", out)


if __name__ == "__main__":
    unittest.main()
