# pm-sanitizer

Makes Microsoft Teams meeting transcripts safe to process on personal machines, and puts real names back into the notes afterwards.

It runs on the Windows PC where the original transcripts are. It replaces people with stable role labels (for example "Integration Lead"), organizations and systems with generic words, checks the result for anything that still looks like a name, an email address, a phone number or an ID, and only then writes the sanitized copy. The real names, the lists and the keys never leave the PC.

Outputs work with:

- [trashcan-ai](https://github.com/lyakov/trashcan-ai) (Teams text format for `notes-pipeline.sh`)
- [mac-mini-ai-lab](https://github.com/lyakov/mac-mini-ai-lab) (numbered Markdown with a source ID and SHA-256)

The design and the reasons behind each rule are in [DESIGN.md](DESIGN.md).

## What you need

- Python 3.11 or later (`python --version` in PowerShell). Standard library only; nothing to install, no network use.
- A Teams transcript saved as Markdown (the export with `**Last, First (Org)** (1:01:23 PM):` speaker lines).

## Setup (once)

1. Download `pm_sanitizer.py` to a folder outside OneDrive, for example `C:\Tools\pm-sanitizer`.
2. Draft your lists from a roster file (Markdown tables with Name, Title / Role and Organization columns):

   ```powershell
   cd C:\Tools\pm-sanitizer
   python pm_sanitizer.py import-roster C:\path\to\roster.md
   ```

   This writes `people.toml` and `terms.toml` to `%USERPROFILE%\.pm-sanitizer`. Open them in Notepad and check them: every label must be unique and must not name a system or organization (the tool refuses to run otherwise), organizations should get words you can read ("the partner agency" reads better than "Organization A"), and titles that point to one person should be generic.

   ```powershell
   notepad $env:USERPROFILE\.pm-sanitizer\people.toml
   notepad $env:USERPROFILE\.pm-sanitizer\terms.toml
   ```

The tool refuses to keep its lists inside a Git working tree, so they cannot be committed by accident. Set `PM_SANITIZER_HOME` to use another folder.

## Sanitize a meeting

```powershell
python pm_sanitizer.py check   C:\path\to\meeting.md          # leak check only, writes nothing
python pm_sanitizer.py meeting C:\path\to\meeting.md --out both --title "Weekly sync"
```

The tool stops and asks when it finds:

- a speaker who is not in `people.toml`: type a new role label, `s` if it is someone already listed under another spelling, or press Enter for "Unknown Speaker" (numbered if there is more than one);
- a first name that is also a word ("Will") at the start of a sentence: it shows the use between `>>` and `<<`, you answer name or word;
- capitalised words that also appear in lower case in the same meeting ("Council" and "council"): it lists them together, and you allow them all or go one by one;
- anything else the leak check flags. Your choices:
  - `s` same as a listed person: for a misheard or short name ("Danna", "Bo"). It is saved as an alias, so it is replaced in every later meeting. A short name that two listed people share ("Lund") is only used for this run, and you are asked again next time;
  - `u` a real person you cannot identify: becomes "a colleague" in this run;
  - `p` a new person, with a role label no one else has (the label may not contain the name);
  - `t` a term, with a generic word (systems, programs, organizations);
  - `a` allow always (saved in `allow.toml`), `k` keep for this run only (the word stays in the output), `q` quit.

Nothing is written until every item is resolved. `--no-prompt` stops instead of asking.

Outputs go next to the input: `meeting-sanitized.txt` (trashcan-ai) and `meeting-lab.md` (mac-mini-ai-lab). Times are relative to the first turn (`0:00`, `1:57`). The title line holds the run ID, for example `[R-20261224-120049-987f]`. Read the output once before copying it anywhere. The check cannot see misheard names written in lower case; if you find one, add it to that person's `aliases` in `people.toml` and run the meeting again.

## First run on real data

Expect the first real meeting to take 15 to 30 minutes of answers. Many items come up: real names, names the transcription misheard, ordinary words with capitals, and abbreviations.

Every answer except "keep this run" is saved in your private folder, so the next meeting from the same group asks far fewer questions. Tips:

- Run `check` first to see the full list without answering anything.
- Add the people you meet often to the roster and run `import-roster` again before the first meeting. That is quicker than labelling them one at a time.
- When a misheard name ("Danna", "Dena") is a listed person, use `s`. When it is a real person but you are not sure who, use `u`. Do not use `k` for a name: `k` leaves the word in the output.
- Allow harmless abbreviations always (`a`). Make system and program names terms (`t`), because they can identify your organization.

## Put real names back

When the notes come back from the model, keep the run ID line in them and run:

```powershell
python pm_sanitizer.py restore C:\path\to\notes.md --clock
```

This writes `notes-restored.md` with real names, organizations and (with `--clock`) wall-clock times in place of relative ones. It also lists role words the model used loosely ("the developer") that it could not map to one person. The restored file holds real names: keep it on the PC.

## Housekeeping

```powershell
python pm_sanitizer.py runs                       # past runs
python pm_sanitizer.py purge --older-than 180d    # delete old keys
```

After a purge, notes from those runs can no longer be restored.

## Tests

```powershell
python -m unittest discover -s tests -v
```

All test data in `tests/fixtures` is made up.

## License

MIT
