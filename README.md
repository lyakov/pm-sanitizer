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

   This writes `people.toml` and `terms.toml` to `%USERPROFILE%\.pm-sanitizer`. Open them in Notepad and check them: every label must be unique, organizations should get words you can read ("the partner agency" reads better than "Organization A"), and titles that point to one person should be generic.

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

- a speaker who is not in `people.toml`: type a role label, or press Enter for "Unknown Speaker" (numbered if there is more than one);
- a first name that is also a word ("Will") at the start of a sentence: it shows the use between `>>` and `<<`, you answer name or word;
- anything the leak check flags: make it a person, a term (with a generic word), allow it always, or keep it for this run only.

Nothing is written until every item is resolved. `--no-prompt` stops instead of asking.

Outputs go next to the input: `meeting-sanitized.txt` (trashcan-ai) and `meeting-lab.md` (mac-mini-ai-lab). Times are relative to the first turn (`0:00`, `1:57`). The title line holds the run ID, for example `[R-20261224-120049-987f]`. Read the output once before copying it anywhere.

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
