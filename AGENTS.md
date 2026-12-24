# AGENTS.md: rules for working on pm-sanitizer

This is a public repo. It holds the tool, its docs and made-up test data. Nothing else.

## Never commit

- Real names, organizations, systems, email addresses, phone numbers or IDs, from any meeting, roster or email.
- `people.toml`, `terms.toml`, `allow.toml`, `keys.sqlite`, or any sanitized, lab or restored output.
- Machine names, IP addresses or user paths from a real machine.

Run `git status` and read the diff before every commit.

## Test data

Every fixture in `tests/fixtures` is invented: invented people, invented organizations, invented systems, `.example` email domains, 555 phone numbers. When a real transcript shows a bug, write a new made-up fixture that reproduces it; never copy the real text.

## Code

- Python 3.11 or later, standard library only. The tool must work on a Windows PC with no installs and no network.
- One file, `pm_sanitizer.py`, until it clearly needs more.
- Fail closed: when the tool is unsure, it asks or stops. It never writes output while a leak-check item is open.
- Add or update a test for every change. Run `python -m unittest discover -s tests` before committing.

## Writing style

Plain words. Short sentences. No em-dashes. Avoid the words leverage, optimize, transform, seamless, innovative.
