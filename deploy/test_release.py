import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

import ev_release as deploy


class ReleaseChecks(unittest.TestCase):
    @patch.object(deploy.urllib.request, "urlopen")
    def test_health_requires_authentication_error(self, open_url):
        headers = {"WWW-Authenticate": "Bearer"}
        old = {"response": {"n": 0, "status": "error"}}
        open_url.side_effect = deploy.urllib.error.HTTPError(
            "http://localhost",
            401,
            "Unauthorized",
            headers,
            io.BytesIO(json.dumps(old).encode()),
        )
        self.assertTrue(deploy.healthy())
        open_url.side_effect = None
        for code, expected in [(401, True), (403, False), (503, False), (None, False)]:
            reply = io.BytesIO(
                json.dumps({"response": {**old["response"], "code": code}}).encode()
            )
            reply.code = 200
            reply.headers = headers
            open_url.return_value = reply
            self.assertEqual(deploy.healthy(), expected)

    def test_archive_and_unpack_real_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            app = Path(tmp) / "app"
            app.mkdir()
            deploy.run("git", "init", "-q", str(repo), cwd=tmp)
            with patch.object(deploy, "APP", repo):
                payload = bytes(range(256)) * 1024
                (repo / "asset.bin").write_bytes(payload)
                deploy.git("add", "asset.bin")
                deploy.git(
                    "-c",
                    "user.name=CI",
                    "-c",
                    "user.email=ci@example.com",
                    "-c",
                    "commit.gpgsign=false",
                    "commit",
                    "-qm",
                    "fixture",
                )
                sha = deploy.git("rev-parse", "HEAD")
                self.assertRegex(sha, r"^[0-9a-f]{40}$")
                (repo / "asset.bin").write_bytes(b"uncommitted edit")
                deploy.unpack(sha, lambda *args, **kw: deploy.run(*args, cwd=app, **kw))
                self.assertEqual((app / "asset.bin").read_bytes(), payload)

    @patch.object(deploy, "run")
    def test_migration_policy(self, run):
        release = Path("candidate")
        deploy.database_check(release, False)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[-3:], ("migrate", "--check", "--noinput"))
        run.reset_mock()
        deploy.database_check(release, True)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(
            run.call_args_list[0].args[-3:], ("manage.py", "migrate", "--noinput")
        )
        self.assertEqual(
            run.call_args_list[1].args[-3:], ("migrate", "--check", "--noinput")
        )

    @patch.object(deploy, "CURRENT")
    @patch.object(deploy, "run")
    @patch.object(deploy, "approved", return_value=True)
    @patch.object(deploy, "tip", return_value="candidate")
    @patch.object(deploy, "git", return_value="candidate")
    @patch.object(deploy, "build", return_value="release")
    @patch.object(deploy, "publish")
    @patch.object(deploy.shutil, "rmtree")
    @patch.object(
        deploy, "database_check", side_effect=RuntimeError("migration failed")
    )
    def test_migration_failure_keeps_running_release(
        self, check, remove, publish, *mocks
    ):
        with self.assertRaisesRegex(RuntimeError, "migration failed"):
            deploy.update(True)
        check.assert_called_once_with("release", True)
        publish.assert_not_called()
        remove.assert_called_once_with("release")

    def test_only_trusted_main_run(self):
        run = dict(
            head_sha="abc",
            head_branch="main",
            path=deploy.WORKFLOW,
            event="push",
            head_repository=dict(full_name=deploy.REPOSITORY),
            id=1,
            status="completed",
            conclusion="success",
        )
        self.assertTrue(deploy.passed([run], "abc"))
        self.assertFalse(deploy.passed([], "abc"))
        for diff in [
            dict(head_sha="def"),
            dict(head_branch="other"),
            dict(event="pull_request"),
            dict(head_repository=None),
            dict(path="other.yml"),
            dict(status="in_progress"),
            dict(conclusion="failure"),
        ]:
            self.assertFalse(deploy.passed([{**run, **diff}], "abc"))
        self.assertFalse(
            deploy.passed([run, {**run, "id": 2, "conclusion": "failure"}], "abc")
        )

    @patch.object(deploy, "restart", side_effect=[RuntimeError("health"), None])
    @patch.object(deploy, "link")
    @patch.object(deploy, "CURRENT")
    def test_failed_health_restores_previous(self, current, link, restart):
        with self.assertRaisesRegex(RuntimeError, "health"):
            deploy.publish("candidate")
        self.assertEqual(
            link.call_args_list,
            [call("candidate", current), call(current.resolve.return_value, current)],
        )
        self.assertEqual(restart.call_count, 2)

    @patch.object(deploy, "CURRENT")
    @patch.object(deploy, "run")
    @patch.object(deploy, "approved", return_value=False)
    @patch.object(deploy, "tip", return_value="candidate")
    def test_skip_failed_ci(self, tip, approved, run, current):
        deploy.update()
        run.assert_not_called()

    @patch.object(deploy, "CURRENT")
    @patch.object(deploy, "run")
    @patch.object(deploy, "approved", return_value=True)
    @patch.object(deploy, "tip", side_effect=["candidate", "newer"])
    @patch.object(deploy, "git", return_value="candidate")
    @patch.object(deploy, "build", return_value="release")
    @patch.object(deploy, "publish")
    @patch.object(deploy.shutil, "rmtree")
    def test_branch_advanced(
        self, remove, publish, build, git, tip, approved, run, current
    ):
        deploy.update()
        publish.assert_not_called()
        remove.assert_called_once_with("release")
