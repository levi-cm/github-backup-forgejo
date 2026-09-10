# Security model

## Credentials

GitHub CLI authentication belongs to the unprivileged `backup` service account under its private home. The scheduler asks `python-github-backup` to read the token from `gh`; it does not put a token in committed configuration. Git remote credentials are removed before any restic snapshot.

Forgejo keeps generated application secrets and administrator credentials in root-only locations. The synchronization token is passed to systemd as a credential file. It is an administrative token because synchronization must create and update repositories.

Human and agent accounts are restricted and have read-only repository, organization, and user scopes. Use one account per consumer so any credential can be revoked without disrupting others. Never reuse the administrator or synchronization credential for cloning.

## Network

The supplied installer configures HTTPS with a local certificate authority and binds Forgejo to all container interfaces on the configured high port. Its separate nftables table accepts that port from loopback and RFC1918 private networks and rejects other sources without changing the global input policy.

That policy is intentionally broad for a LAN service. Narrow the source CIDRs when the network contains untrusted clients. For access beyond a trusted LAN, use a properly configured reverse proxy or VPN and publicly trusted TLS; never expose the generated administrator interface directly to the Internet.

## Storage

Passwordless restic mode provides snapshots, integrity checking, deduplication, and recovery history, but not confidentiality from anyone who can read the repository. Protect the LXC, Proxmox storage, host backups, and any replicated restic target accordingly.

Snapshots are retained indefinitely by this project. No timer automatically forgets or prunes them. Monitor capacity and establish a reviewed retention policy before enabling deletion.

## Public-source hygiene

Runtime files are ignored by Git, and `scripts/audit-publication.py` scans both the index and every reachable historical blob. Run it with installation-specific `--forbid` values before publication. If a credential ever enters unpublished history, revoke it and rebuild the local Git history from a clean tree. If it reaches a remote, revoke it immediately; history rewriting alone does not make a credential safe again.
