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
    def __init__(self, name_or_word=(), flags=None, label="", generic="the system"):
        self.now = list(name_or_word)
        self.flags = flags or {}
        self.label, self.generic, self.current = label, generic, None
        self.real_print = builtins.print

    def print(self, *a, **k):
        m = re.match(r"\s+'(.+?)': ", " ".join(str(x) for x in a))
        if m:
            self.current = m.group(1)
        self.real_print(*a, **k)

    def input(self, prompt=""):
        if "the [n]ame or the [w]ord" in prompt:
            return self.now.pop(0)
        if "[p]erson" in prompt:
            return self.flags.get(self.current, "k")
        if "Role label" in prompt:
            return self.label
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


if __name__ == "__main__":
    unittest.main()
