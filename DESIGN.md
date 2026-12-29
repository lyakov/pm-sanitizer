# pm-sanitizer: design note (draft for review, 2026-12-22)

Turns real meeting transcripts (later email threads) into sanitized copies that are safe to process on personal machines. Runs on the Windows PC where the originals are. Used first by [trashcan-ai](https://github.com/lyakov/trashcan-ai) (notes pipeline) and [mac-mini-ai-lab](https://github.com/lyakov/mac-mini-ai-lab) (chapter 11 workflow). Public repository, MIT license.

## Rules

1. Originals never leave the PC and are never changed. The tool reads them and writes a new file.
2. The repository holds code, documentation and made-up test data only. No real names, agency, vendor or system names, and no private lists, not even as examples.
3. The private lists live outside the repository (default `%USERPROFILE%\.pm-sanitizer\`), and the tool refuses to read lists from inside a Git working tree.
4. Nothing is written until the leak check passes or every flag is accepted by the user.
5. Reports contain counts only, never the replaced words.
6. Python standard library only (Python 3.12, run with `uv run` or plain `python`). No network access.

## Input formats

| Format | Status |
|---|---|
| Teams Markdown export (`**Last, First (Org)** (1:01:23 PM):` then `> ` lines) | First |
| Teams text (`Name 0:05` then text), `.vtt` | Second |
| Email `.eml` (one message or a thread) | Later |

## Private lists (TOML, one file per kind)

- `people.toml`: each person maps to a role, with every spelling the transcript tool produces (`aliases = ["Dayna", "Dana O."]`). First names, last names and "Last, First (Org)" forms are matched.
- `terms.toml`: agency, vendor, system and project names to generic words (`"TidePortal" = "the field system"`), case-insensitive, whole words, longest match first.
- `allow.toml`: capitalized words that are fine to keep (job titles, weekdays, product-neutral words), so the leak check stays quiet about them.

## Steps

1. Parse the input into turns: speaker, time, text.
2. Replace speakers by role, then names and terms in the text (longest match first, whole words).
3. Leak check on the result: capitalized words not in the role list, allow list or a dictionary of common words; email addresses; phone numbers; long digit runs (ID-like); URLs. Each flag shows the line and the word, on screen only.
4. The user resolves each flag: add it to a list (it is then replaced on every future run), allow it, or stop.
5. Write the output and a short report: turns, words, replacements by list (counts), flags resolved.

## Outputs

| Target | Format |
|---|---|
| `trashcan` | Teams text the trashcan-ai cleaner reads: title, date, then `Role M:SS` and text, times from the first turn |
| `lab` | UTF-8 Markdown for mac-mini-ai-lab: source ID, SHA-256 of the original, date, then numbered lines `L001 [0:05] Role: text` |

## Command (proposed)

```powershell
uv run pm-sanitizer.py meeting "C:\path\to\export.md" --out trashcan
uv run pm-sanitizer.py check   "C:\path\to\export.md"      # leak check only, writes nothing
```

## Tests

Made-up transcripts with: names in speaker lines and in text, misspellings, a "Last, First (Org)" speaker, an email address, a phone number, an ID-like number, a repeated block, and an unknown capitalized name that must be flagged. Each test checks the output and that no listed real-looking name survives.

## Restore (real names back, on the PC only)

`pm-sanitizer restore notes.md` puts real names back into model output, using the key saved for that run. The restored file contains real names, so it stays on the PC and is never copied to a lab machine or a repository.

- Labels must map back to exactly one person and one term per run: two people with the same role get "Partner Analyst A" and "Partner Analyst B"; two real terms never share one generic term ("System A", "System B").
- Tables and evidence tags use the exact labels (built by script), so they restore completely. Narrative text written by a model may reword a label ("the coordinator"); anything that looks like a reworded label is listed for the user to fix.
- Relative times are turned back into clock times from the stored meeting start.

## Storage on the PC

| Data | Where | Why |
|---|---|---|
| People and terms lists | TOML files in `%USERPROFILE%\.pm-sanitizer\` | Edited by hand; easy to read and correct |
| Per-run keys and run history | SQLite file in the same folder (`sqlite3`, no server) | Machine-written; used by `restore`, `runs`, `purge` |

Commands: `runs` (list past runs), `restore` (finds the key from the run ID in the notes header), `purge --older-than 180d` (deletes old keys; old notes can then no longer be restored). Keep the folder outside OneDrive or any synced folder; rely on BitLocker for encryption at rest.

## Import from the Stakeholder Roster

`pm-sanitizer import-roster roster.md` reads the roster file (saved on the PC) and writes draft `people.toml` and `terms.toml`: every name form seen in transcripts ("Last, First (Org)", "First Last", first name, last name, known misspellings), organizations as generic terms. Re-running keeps hand edits and existing labels, and adds new people. Short first names that are also English words ("Will") are replaced when capitalised mid-sentence; at the start of a sentence the tool shows each use and asks "name or word?". Any roster name that survives sanitizing blocks the output.

## Owner decisions (2026-12-22)

| Question | Decision |
|---|---|
| Speaker not in the lists | Stop and ask. If the owner does not know the person: "Unknown Speaker", numbered ("Unknown Speaker 1", "Unknown Speaker 2") when there is more than one in the meeting |
| Labels across meetings | Stable: the same person keeps the same label in every meeting. Labels live in `people.toml` on the PC (see below) |
| Titles that identify one person (CIO, CISO, a unique director) | Generic role ("Executive", "Security Lead"); functional roles ("Developer", "Business Analyst") stay |
| Time format | Relative: "0:00" at the first turn, as Teams shows it; `restore` turns it back into clock time on the PC |

**Where stable labels live:** in the local `people.toml`, not in the Stakeholder Roster. The roster is stored in Claude and already holds real names; adding labels there would put a second copy of the name-to-label key outside the PC. `import-roster` keeps a person's label unchanged on every re-import, which is what makes labels stable.

**Risk accepted with stable labels:** anyone holding several sanitized notes can tell that "Partner Integration Lead" is the same person in all of them, without the key. Real names still need the key.

All design questions are decided. Next: build, with made-up test transcripts, in the public `lyakov/pm-sanitizer` repository.

## Changes in 0.2

| Change | Why |
|---|---|
| `s` (same as a listed person) in the leak check and at the speaker prompt; saved as `[[alias]]` entries appended to `people.toml` | Misheard names ("Danna") and other spellings of a speaker can be tied to one person once, without breaking unique labels. Appending keeps hand edits. |
| A short name two listed people share ("Lund") is never replaced by a guess; the user picks the person for this run only | A guess could put words in the wrong person's mouth in the restored notes. |
| Capitalised words also seen in lower case in the same meeting are offered as one batch | First runs flagged many ordinary words one at a time. Names such as "Will" are never in the batch. |
| Capitalised words at the start of a sentence are now checked: flagged unless they are common sentence starters or appear in lower case elsewhere | 0.1 skipped them, so "Hugh said..." would have passed. Found while building 0.2. |
| New labels may not be taken and may not contain the person's name | A label with the name would leave the name in the output and loop the check. |
| AI, SME, SMEs, FAQ always allowed | Common and harmless. |

## Changes in 0.2.1

| Change | Why |
|---|---|
| **Leak fixed:** words inside role labels and generic words are no longer treated as safe in the meeting text. Only the whole inserted phrase is skipped. | In 0.2.0 a label such as "TPX SME" made "TPX" pass the leak check anywhere in the meeting. |
| The meeting command refuses to run while a label contains an abbreviation, a number or a listed organization | Labels go into the output as they are. 0.2.0 only warned at import. |
| `import-roster` removes such parts from new labels ("TPX SME" becomes "SME"), splits "Company / Product (vendor)" into separate terms, and takes only name-like quoted text as an alias | Less hand editing, and organization names now match the way people say them. |
| Names such as eTool and B2Tool are flagged | The old pattern needed a capital first letter. |
| The default title "Meeting" is not flagged; a title you give is still checked | It asked a pointless question on every run. |

## Changes in 0.2.2

| Change | Why |
|---|---|
| `u`: a real person the user cannot identify becomes "a colleague" for this run | The only quick answer was `k`, which leaves the name in the output. The README wrongly advised it. |
| Context lines show the inserted labels, and mark the word with `>>` and `<<` | 0.2.1 showed `xxxx` in place of labels. |
| "Name" and "Name's" are one question; an alias is saved without the 's | Fewer questions. |
| A misheard first and last name side by side give one label | "Lead Lead" read badly. |
