# Contributing

Keep changes focused and use synthetic repository names, reserved example domains, and non-working credentials in fixtures and documentation.

Before submitting a change, run:

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
bash tests/test-backup.sh
bash tests/test-restore.sh
python3 scripts/audit-publication.py --repo .
```

Behavior changes require a failing test first. Never attach real logs, Forgejo databases, restic data, GitHub CLI configuration, repository inventories, or generated state to an issue or pull request.
