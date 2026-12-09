#!/usr/bin/env python3
"""Behavior and policy checks for the Forgejo deployment assets."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


class ForgejoAssetTests(unittest.TestCase):
    def test_shell_entrypoints_are_syntactically_valid(self) -> None:
        for relative in ("scripts/install-forgejo.sh", "scripts/forgejo-user.sh"):
            result = run("bash", "-n", str(ROOT / relative))
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_installer_renders_locked_authenticated_https_config(self) -> None:
        result = run(
            str(ROOT / "scripts/install-forgejo.sh"),
            "--render-app-ini",
            "--public-host",
            "backup.example.test",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        ini = result.stdout
        expected = (
            "PROTOCOL = https",
            "HTTP_PORT = 48731",
            "ROOT_URL = https://backup.example.test:48731/",
            "DISABLE_SSH = true",
            "INSTALL_LOCK = true",
            "DISABLE_WEBHOOKS = true",
            "JWT_SECRET = render-only-oauth2-jwt-secret",
            "MIN_PASSWORD_LENGTH = 6",
            "DISABLE_REGISTRATION = true",
            "REQUIRE_SIGNIN_VIEW = true",
            "MAX_CREATION_LIMIT = 0",
            "DEFAULT_ALLOW_CREATE_ORGANIZATION = false",
            "DEFAULT_PRIVATE = private",
            "DISABLED_REPO_UNITS = repo.issues,repo.ext_issues,repo.pulls,repo.wiki,repo.ext_wiki,repo.projects,repo.packages,repo.actions",
            "DEFAULT_REPO_UNITS = repo.code",
            "ENABLED = false",
        )
        for setting in expected:
            self.assertIn(setting, ini)

    def test_release_policy_pins_binary_hash_and_signing_fingerprint(self) -> None:
        values: dict[str, str] = {}
        for raw_line in (ROOT / "config/forgejo.conf.example").read_text().splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key] = value.strip('"')
        self.assertEqual(values["FORGEJO_VERSION"], "16.0.3")
        self.assertEqual(
            values["FORGEJO_SHA256"],
            "90afc533a9025a0d916543f8aca79e65c8df141cfe51f298197789e78d5af97d",
        )
        self.assertEqual(
            values["FORGEJO_SIGNING_FINGERPRINT"],
            "EB114F5E6C0DC2BCDD183550A4B61A2DC5923710",
        )

    def test_sync_identity_is_an_idempotently_repaired_local_administrator(self) -> None:
        installer = (ROOT / "scripts/install-forgejo.sh").read_text()
        settings = (ROOT / "config/forgejo.conf.example").read_text()
        self.assertIn('FORGEJO_ADMIN_USERNAME="backup-admin"', settings)
        self.assertIn(
            'create_bootstrap_user "$FORGEJO_ADMIN_USERNAME"', installer
        )
        self.assertIn(
            'generate_token_if_missing "$FORGEJO_ADMIN_USERNAME"', installer
        )
        self.assertIn(
            "create_bootstrap_user forgejo-sync forgejo-sync@localhost admin",
            installer,
        )
        self.assertIn("ensure_sync_admin", installer)
        self.assertIn('"admin":true', installer)
        self.assertIn("/api/v1/admin/users/forgejo-sync", installer)

    def test_installer_revalidates_tokens_before_reusing_root_files(self) -> None:
        installer = (ROOT / "scripts/install-forgejo.sh").read_text()
        self.assertIn("token_is_valid", installer)
        self.assertIn("/api/v1/user", installer)
        self.assertIn('"$token_name-$(date +%s%N)"', installer)
        self.assertIn('generate secret JWT_SECRET', installer)
        self.assertIn('generate secret LFS_JWT_SECRET', installer)
        self.assertIn('generate secret SECRET_KEY', installer)
        self.assertIn('generate secret INTERNAL_TOKEN', installer)
        self.assertIn("write:admin,write:organization,write:repository,read:user", installer)
        self.assertIn("write:organization,write:repository,read:user", installer)

    def test_valid_existing_token_can_be_reused_twice_without_return_trap_leak(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            installer = (ROOT / "scripts/install-forgejo.sh").read_text()
            functions = installer.partition("\ninstall_dependencies\n")[0]
            harness = tmp / "token-rerun.sh"
            harness.write_text(
                functions
                + "\ngenerate_token_if_missing forgejo-admin bootstrap read:user \"$TEST_TOKEN\"\n"
                + "generate_token_if_missing forgejo-admin bootstrap read:user \"$TEST_TOKEN\"\n"
            )
            token = tmp / "token"
            token.write_text("valid-token\n")
            os.chmod(token, 0o600)
            fake_curl = tmp / "curl"
            fake_curl.write_text("#!/bin/sh\nprintf '%s\\n' '{\"login\":\"forgejo-admin\"}'\n")
            fake_curl.chmod(0o755)
            fake_id = tmp / "id"
            fake_id.write_text(
                "#!/bin/sh\n"
                "if [ \"${1-}\" = -u ]; then printf '0\\n'; else exec /usr/bin/id \"$@\"; fi\n"
            )
            fake_id.chmod(0o755)

            result = run(
                "bash",
                str(harness),
                env=os.environ
                | {
                    "CURL_BIN": str(fake_curl),
                    "TEST_TOKEN": str(token),
                    "FORGEJO_CA_FILE": str(tmp / "ca.crt"),
                    "FORGEJO_INSTALL_CONFIG": str(ROOT / "config/forgejo.conf.example"),
                    "PATH": str(tmp) + os.pathsep + os.environ.get("PATH", ""),
                },
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("unbound variable", result.stderr)

    def test_installer_reissues_tls_for_host_or_key_ca_mismatch(self) -> None:
        installer = (ROOT / "scripts/install-forgejo.sh").read_text()
        self.assertIn("ca_is_current", installer)
        self.assertIn("basicConstraints=critical,CA:TRUE", installer)
        self.assertIn("keyUsage=critical,keyCertSign,cRLSign", installer)
        self.assertIn("certificate_is_current", installer)
        self.assertIn("openssl x509 -checkip", installer)
        self.assertIn("openssl x509 -checkhost", installer)
        self.assertIn("openssl verify -CAfile", installer)
        self.assertIn("openssl pkey -pubout", installer)

    def test_installer_allows_all_private_ipv4_networks_without_a_global_policy(self) -> None:
        result = run(str(ROOT / "scripts/install-forgejo.sh"), "--render-firewall")
        self.assertEqual(result.returncode, 0, result.stderr)
        rules = result.stdout
        self.assertIn("destroy table inet forgejo_guard", rules)
        self.assertIn(
            "ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } "
            "tcp dport 48731 accept",
            rules,
        )
        self.assertIn('iifname "lo" tcp dport 48731 accept', rules)
        self.assertIn("tcp dport 48731 reject with tcp reset", rules)
        self.assertIn("policy accept", rules)
        self.assertNotIn("flush ruleset", rules)
        installer = (ROOT / "scripts/install-forgejo.sh").read_text()
        self.assertIn("systemctl reload-or-restart forgejo-firewall.service", installer)
        self.assertNotIn("ExecStartPre=-/usr/sbin/nft delete table", installer)

    def test_service_sandbox_hides_home_and_grants_only_forgejo_write_paths(self) -> None:
        unit = (ROOT / "systemd/forgejo.service").read_text()
        self.assertIn("User=forgejo", unit)
        self.assertIn("ProtectHome=true", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("NoNewPrivileges=true", unit)
        self.assertIn("ReadWritePaths=/var/lib/forgejo /var/log/forgejo", unit)
        self.assertIn("BindsTo=forgejo-firewall.service", unit)
        self.assertIn("After=network-online.target forgejo-firewall.service", unit)
        self.assertNotIn("/home/", unit)

    def test_sync_unit_uses_systemd_credential_and_shared_backup_identity(self) -> None:
        unit = (ROOT / "systemd/github-forgejo-sync.service").read_text()
        self.assertIn(
            "LoadCredential=forgejo-token:/etc/github-backup-forgejo/forgejo-sync.token", unit
        )
        self.assertIn("Environment=FORGEJO_TOKEN_FILE=%d/forgejo-token", unit)
        self.assertIn("Environment=FORGEJO_URL=https://127.0.0.1:48731", unit)
        self.assertIn("Environment=FORGEJO_CA_FILE=/etc/github-backup-forgejo/forgejo-ca.crt", unit)
        self.assertIn("User=backup", unit)
        self.assertIn("ExecStart=/opt/github-backup-forgejo/scripts/forgejo-sync.sh", unit)
        self.assertIn("/opt/github-backup-forgejo/.backup.lock", unit)

    def test_sync_timer_runs_every_ten_minutes_and_is_persistent(self) -> None:
        timer = (ROOT / "systemd/github-forgejo-sync.timer").read_text()
        self.assertIn("OnCalendar=*:05/10", timer)
        self.assertIn("Persistent=true", timer)

    def test_reader_create_stores_secrets_privately_and_adds_read_team(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            bin_dir = tmp / "bin"
            secrets_dir = tmp / "readers"
            bin_dir.mkdir()
            forgejo_log = tmp / "forgejo.log"
            curl_log = tmp / "curl.log"
            token_file = tmp / "sync.token"
            token_file.write_text("sync-secret-token\n")
            os.chmod(token_file, 0o600)

            fake_forgejo = bin_dir / "forgejo"
            fake_forgejo.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >>\"$FAKE_FORGEJO_LOG\"\n"
                "case \"$*\" in\n"
                "  *'admin user list'*) printf 'ID Username Email\\n' ;;\n"
                "  *'generate-access-token'*) printf '%s\\n' 'reader-secret-token' ;;\n"
                "esac\n"
            )
            fake_curl = bin_dir / "curl"
            fake_curl.write_text(
                "#!/bin/sh\n"
                "printf '%s\\n' \"$*\" >>\"$FAKE_CURL_LOG\"\n"
                "case \"$*\" in\n"
                "  *'/orgs/example-owner/teams'*) printf '%s\\n' '[{\"id\":23,\"name\":\"Readers\"}]' ;;\n"
                "esac\n"
            )
            fake_forgejo.chmod(0o755)
            fake_curl.chmod(0o755)

            env = os.environ.copy()
            env.update(
                {
                    "FORGEJO_BIN": str(fake_forgejo),
                    "CURL_BIN": str(fake_curl),
                    "FORGEJO_RUN_USER": str(os.getuid()),
                    "FORGEJO_READER_SECRETS_DIR": str(secrets_dir),
                    "FORGEJO_SYNC_TOKEN_FILE": str(token_file),
                    "FORGEJO_CA_FILE": str(tmp / "ca.crt"),
                    "FAKE_FORGEJO_LOG": str(forgejo_log),
                    "FAKE_CURL_LOG": str(curl_log),
                }
            )
            result = run(
                str(ROOT / "scripts/forgejo-user.sh"),
                "create",
                "agent-one",
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("reader-secret-token", result.stdout + result.stderr)

            credential = secrets_dir / "agent-one.env"
            self.assertTrue(credential.is_file())
            self.assertEqual(stat.S_IMODE(credential.stat().st_mode), 0o600)
            contents = credential.read_text()
            self.assertIn("FORGEJO_USERNAME=agent-one", contents)
            self.assertIn("FORGEJO_TOKEN=reader-secret-token", contents)

            forgejo_calls = forgejo_log.read_text()
            self.assertIn("--restricted", forgejo_calls)
            self.assertIn("--must-change-password=false", forgejo_calls)
            self.assertIn(
                "--scopes read:repository,read:organization,read:user", forgejo_calls
            )
            curl_calls = curl_log.read_text()
            self.assertIn("/teams/23/members/agent-one", curl_calls)
            self.assertIn("-X PUT", curl_calls)

            second = run(
                str(ROOT / "scripts/forgejo-user.sh"),
                "create",
                "agent-one",
                env=env,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(
                forgejo_log.read_text().count("generate-access-token"), 1,
                "an idempotent rerun must not leak or create another token",
            )
            self.assertEqual(
                curl_log.read_text().count("/teams/23/members/agent-one"), 2,
                "an idempotent rerun must repair missing team membership",
            )

    def test_reader_create_failure_does_not_leave_sync_token_in_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            bin_dir = tmp / "bin"
            scratch = tmp / "scratch"
            bin_dir.mkdir()
            scratch.mkdir()
            token_file = tmp / "sync.token"
            token_file.write_text("sync-secret-token\n")
            os.chmod(token_file, 0o600)
            fake_forgejo = bin_dir / "forgejo"
            fake_forgejo.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'admin user list'*) printf 'ID Username Email\\n' ;;\n"
                "esac\n"
            )
            fake_curl = bin_dir / "curl"  # Readers team is missing: create dies.
            fake_curl.write_text("#!/bin/sh\nprintf '%s\\n' '[]'\n")
            fake_forgejo.chmod(0o755)
            fake_curl.chmod(0o755)
            env = os.environ.copy()
            env.update(
                {
                    "FORGEJO_BIN": str(fake_forgejo),
                    "CURL_BIN": str(fake_curl),
                    "FORGEJO_RUN_USER": str(os.getuid()),
                    "FORGEJO_READER_SECRETS_DIR": str(tmp / "readers"),
                    "FORGEJO_SYNC_TOKEN_FILE": str(token_file),
                    "FORGEJO_CA_FILE": str(tmp / "ca.crt"),
                    "TMPDIR": str(scratch),
                }
            )
            result = run(str(ROOT / "scripts/forgejo-user.sh"), "create", "agent-one", env=env)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("Readers team not found", result.stderr)
            self.assertEqual(list(scratch.iterdir()), [])

    def test_reader_revoke_deletes_account_and_local_secret(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            bin_dir = tmp / "bin"
            secrets_dir = tmp / "readers"
            bin_dir.mkdir()
            secrets_dir.mkdir()
            credential = secrets_dir / "agent-one.env"
            credential.write_text("FORGEJO_TOKEN=reader-secret-token\n")
            os.chmod(credential, 0o600)
            forgejo_log = tmp / "forgejo.log"
            curl_log = tmp / "curl.log"
            token_file = tmp / "sync-token"
            token_file.write_text("sync-token\n")
            os.chmod(token_file, 0o600)
            fake_forgejo = bin_dir / "forgejo"
            fake_curl = bin_dir / "curl"
            fake_forgejo.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$*\" >>\"$FAKE_FORGEJO_LOG\"\n"
            )
            fake_curl.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$*\" >>\"$FAKE_CURL_LOG\"\nprintf 204\n"
            )
            fake_forgejo.chmod(0o755)
            fake_curl.chmod(0o755)
            env = os.environ.copy()
            env.update(
                {
                    "FORGEJO_BIN": str(fake_forgejo),
                    "FORGEJO_RUN_USER": str(os.getuid()),
                    "FORGEJO_READER_SECRETS_DIR": str(secrets_dir),
                    "FORGEJO_SYNC_TOKEN_FILE": str(token_file),
                    "CURL_BIN": str(fake_curl),
                    "FAKE_FORGEJO_LOG": str(forgejo_log),
                    "FAKE_CURL_LOG": str(curl_log),
                }
            )
            result = run(
                str(ROOT / "scripts/forgejo-user.sh"),
                "revoke",
                "agent-one",
                env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(credential.exists())
            self.assertIn(
                "admin user delete --username agent-one", forgejo_log.read_text()
            )
            self.assertIn(
                "/api/v1/orgs/example-owner/members/agent-one", curl_log.read_text()
            )

    def test_reader_revoke_failure_preserves_local_secret_and_reports_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            secrets_dir = tmp / "readers"
            secrets_dir.mkdir()
            credential = secrets_dir / "agent-one.env"
            credential.write_text("FORGEJO_TOKEN=still-live\n")
            os.chmod(credential, 0o600)
            fake_forgejo = tmp / "forgejo"
            fake_forgejo.write_text(
                "#!/bin/sh\n"
                "case \"$*\" in\n"
                "  *'admin user delete'*) exit 1 ;;\n"
                "  *'admin user list'*) printf 'ID Username Email\\n1 agent-one agent@invalid\\n' ;;\n"
                "esac\n"
            )
            fake_forgejo.chmod(0o755)
            fake_curl = tmp / "curl"
            fake_curl.write_text("#!/bin/sh\nprintf 204\n")
            fake_curl.chmod(0o755)
            token_file = tmp / "sync-token"
            token_file.write_text("sync-token\n")
            os.chmod(token_file, 0o600)
            env = os.environ | {
                "FORGEJO_BIN": str(fake_forgejo),
                "CURL_BIN": str(fake_curl),
                "FORGEJO_RUN_USER": str(os.getuid()),
                "FORGEJO_READER_SECRETS_DIR": str(secrets_dir),
                "FORGEJO_SYNC_TOKEN_FILE": str(token_file),
            }

            result = run(
                str(ROOT / "scripts/forgejo-user.sh"),
                "revoke",
                "agent-one",
                env=env,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(credential.exists())
            self.assertNotIn("Revoked", result.stdout)


if __name__ == "__main__":
    unittest.main()
