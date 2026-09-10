# Architecture

The system has three deliberately separated layers.

1. `backup_scheduler.py` authenticates through GitHub CLI, discovers repositories, selects due work from locally calculated activity ratings, calls `python-github-backup` once per owner batch, sanitizes Git credentials, and coordinates restic snapshots. The live mirror and metadata tree is authoritative.
2. `activity_ratings.py` reads only local mirrors and metadata. It performs no GitHub requests and writes a daily rating table used by the scheduler.
3. `forgejo_sync.py` reads only repositories whose owner batch has a recorded successful backup. It creates private Forgejo organizations/repositories when necessary and pushes supported refs. Its state is independent, so a failed presentation-layer update never changes backup success.

A single `.backup.lock` serializes rating, backup, and Forgejo synchronization work. Repository state is replaced atomically. A success timestamp advances only after the complete owner batch and credential cleanup succeed.

## Data flow

```text
GitHub API + Git remotes
        |
        v
python-github-backup --> data/ + config/repository-state.tsv
        |                         |
        +--> restic snapshots     +--> Forgejo synchronization
                                           |
                                           v
                                  authenticated read-only UI/clone
```

Forgejo is intentionally reproducible from successful local mirrors. Its SQLite database and generated secrets are runtime state and are not included in the source repository or restic snapshot source list.

## Failure model

- A failed mandatory pre-snapshot prevents all selected GitHub updates.
- An incomplete owner batch remains due in full; prior backup files are preserved.
- A failed post-snapshot makes the run fail even when repository updates succeeded.
- A failed Forgejo push leaves only that repository due for the next synchronization pass.
- Lock contention exits with status 75 so systemd can retry.
- Low storage and exhausted API reserve stop growth before a batch is launched.
