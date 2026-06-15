import datetime as dt
import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ci_watcher


UTC = dt.timezone.utc


def instant(hour=12, minute=0, second=0):
    return dt.datetime(2026, 6, 2, hour, minute, second, tzinfo=UTC)


def job(job_id=1144, run_id=791, name="build", started_at="2026-06-02T12:00:00Z"):
    return {
        "id": job_id,
        "run_id": run_id,
        "run_attempt": 1,
        "name": name,
        "status": "in_progress",
        "started_at": started_at,
        "url": "http://gitea.local/api/v1/repos/AI-CI/demo/actions/jobs/{}".format(job_id),
    }


def config(directory, silent_minutes=30):
    return {
        "gitea_url": "http://gitea.local",
        "token_env": "CI_WATCHER_GITEA_TOKEN",
        "silent_minutes": silent_minutes,
        "retention_days": 7,
        "dry_run_warning_interval_minutes": 30,
        "state_file": str(Path(directory) / "state.json"),
        "lock_file": str(Path(directory) / "ci-watcher.lock"),
        "log_file": str(Path(directory) / "ci-watcher.log"),
        "request_timeout_seconds": 15,
    }


class FakeClient:
    def __init__(self, jobs=None, sizes=None):
        self.jobs = [] if jobs is None else jobs
        self.sizes = {} if sizes is None else sizes
        self.reruns = []
        self.rerun_error = None

    def list_in_progress_jobs(self):
        return self.jobs

    def probe_log_size(self, owner, repo, job_id):
        value = self.sizes[job_id]
        if isinstance(value, Exception):
            raise value
        return value

    def rerun_workflow(self, owner, repo, run_id):
        if self.rerun_error:
            raise self.rerun_error
        self.reruns.append((owner, repo, run_id))


class LogHandler(BaseHTTPRequestHandler):
    status = 206
    content_range = "bytes 0-0/21016"
    observed_range = None

    def do_GET(self):
        type(self).observed_range = self.headers.get("Range")
        self.send_response(type(self).status)
        self.send_header("Content-Range", type(self).content_range)
        self.send_header("Content-Length", "1")
        self.end_headers()
        self.wfile.write(b"x")

    def log_message(self, format_string, *args):
        pass


class CiWatcherTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.directory = self.temporary_directory.name
        self.logger = logging.getLogger("ci-watcher-tests")
        self.logger.addHandler(logging.NullHandler())

    def read_state(self):
        return ci_watcher.load_state(config(self.directory)["state_file"])

    def test_load_config_and_token(self):
        path = Path(self.directory) / "config.json"
        expected = config(self.directory)
        path.write_text(json.dumps(expected), encoding="utf-8")

        loaded = ci_watcher.load_config(str(path))

        self.assertEqual(loaded, expected)
        self.assertEqual(
            ci_watcher.load_token(loaded, {"CI_WATCHER_GITEA_TOKEN": "secret"}), "secret"
        )

    def test_load_token_rejects_missing_environment_variable(self):
        with self.assertRaises(ci_watcher.ConfigError):
            ci_watcher.load_token(config(self.directory), {})

    def test_parse_content_range(self):
        self.assertEqual(ci_watcher.parse_content_range("bytes 0-0/21016"), 21016)
        with self.assertRaises(ci_watcher.LogProbeError):
            ci_watcher.parse_content_range("")

    def test_probe_log_size_requests_only_first_byte(self):
        server = HTTPServer(("127.0.0.1", 0), LogHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        LogHandler.status = 206
        LogHandler.content_range = "bytes 0-0/21016"
        LogHandler.observed_range = None
        client = ci_watcher.GiteaClient(
            "http://127.0.0.1:{}".format(server.server_port), "secret", 1
        )

        size = client.probe_log_size("AI-CI", "demo", 1144)

        self.assertEqual(size, 21016)
        self.assertEqual(LogHandler.observed_range, "bytes=0-0")

    def test_probe_log_size_rejects_full_log_response(self):
        server = HTTPServer(("127.0.0.1", 0), LogHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        LogHandler.status = 200
        LogHandler.content_range = ""
        client = ci_watcher.GiteaClient(
            "http://127.0.0.1:{}".format(server.server_port), "secret", 1
        )

        with self.assertRaises(ci_watcher.LogProbeError):
            client.probe_log_size("AI-CI", "demo", 1144)

    def test_repo_coordinates(self):
        self.assertEqual(ci_watcher.repo_coordinates(job()), ("AI-CI", "demo"))

    def test_new_empty_log_uses_started_at_as_silent_baseline(self):
        state = ci_watcher.new_job_state(job(), "AI-CI", "demo", instant(12, 20), 0)

        self.assertEqual(state["silent_seconds"], 20 * 60)
        self.assertEqual(state["last_log_growth_at"], "2026-06-02T12:00:00Z")

    def test_new_empty_log_with_invalid_started_at_uses_first_seen_time(self):
        state = ci_watcher.new_job_state(
            job(started_at="1970-01-01T00:00:00Z"), "AI-CI", "demo", instant(12, 20), 0
        )

        self.assertEqual(state["silent_seconds"], 0)
        self.assertEqual(state["last_log_growth_at"], "2026-06-02T12:20:00Z")

    def test_log_growth_resets_silent_seconds(self):
        state = ci_watcher.new_job_state(job(), "AI-CI", "demo", instant(12, 5), 100)
        state["silent_seconds"] = 300

        ci_watcher.update_job_state(state, job(), instant(12, 10), 101)

        self.assertEqual(state["silent_seconds"], 0)
        self.assertEqual(state["last_log_growth_at"], "2026-06-02T12:10:00Z")

    def test_probe_failure_pauses_silent_time(self):
        state = ci_watcher.new_job_state(job(), "AI-CI", "demo", instant(12, 0), 100)
        ci_watcher.update_job_state(state, job(), instant(12, 10), 100)
        ci_watcher.record_probe_failure(state, instant(12, 20))
        ci_watcher.update_job_state(state, job(), instant(12, 30), 100)

        self.assertEqual(state["silent_seconds"], 20 * 60)

    def test_multiple_stalled_jobs_rerun_workflow_once(self):
        jobs = [job(1144, name="build"), job(1145, name="test")]
        client = FakeClient(jobs, {1144: 100, 1145: 100})
        state = ci_watcher.default_state()
        candidates = {
            "AI-CI/demo/791": {
                "job": jobs[0],
                "job_states": [
                    dict(ci_watcher.new_job_state(jobs[0], "AI-CI", "demo", instant(), 100),
                         silent_seconds=1800),
                    dict(ci_watcher.new_job_state(jobs[1], "AI-CI", "demo", instant(), 100),
                         silent_seconds=1800),
                ],
            }
        }

        ci_watcher.process_stalled_workflows(
            client, state, candidates, instant(12, 30), config(self.directory), self.logger
        )

        self.assertEqual(client.reruns, [("AI-CI", "demo", 791)])
        self.assertTrue(state["workflow_chains"]["AI-CI/demo/791"]["rerun_consumed"])

    def test_rerun_failure_preserves_allowance_for_retry(self):
        source_job = job()
        client = FakeClient()
        client.rerun_error = ci_watcher.ApiError("temporary failure")
        state = ci_watcher.default_state()
        candidates = {
            "AI-CI/demo/791": {
                "job": source_job,
                "job_states": [
                    dict(ci_watcher.new_job_state(source_job, "AI-CI", "demo", instant(), 100),
                         silent_seconds=1800)
                ],
            }
        }

        ci_watcher.process_stalled_workflows(
            client, state, candidates, instant(12, 30), config(self.directory), self.logger
        )

        self.assertFalse(state["workflow_chains"]["AI-CI/demo/791"]["rerun_consumed"])

    def test_consumed_rerun_allowance_prevents_second_request(self):
        source_job = job()
        client = FakeClient()
        state = ci_watcher.default_state()
        state["workflow_chains"]["AI-CI/demo/791"] = {
            "root_run_id": 791,
            "owner": "AI-CI",
            "repo": "demo",
            "rerun_consumed": True,
            "rerun_succeeded_at": "2026-06-02T12:00:00Z",
            "last_dry_run_warning_at": None,
            "completed_at": None,
        }
        candidates = {
            "AI-CI/demo/791": {
                "job": source_job,
                "job_states": [
                    dict(ci_watcher.new_job_state(source_job, "AI-CI", "demo", instant(), 100),
                         silent_seconds=1800)
                ],
            }
        }

        ci_watcher.process_stalled_workflows(
            client, state, candidates, instant(12, 30), config(self.directory), self.logger
        )

        self.assertEqual(client.reruns, [])

    def test_existing_second_attempt_is_not_rerun_again_after_state_reset(self):
        source_job = job()
        source_job["run_attempt"] = 2
        client = FakeClient()
        state = ci_watcher.default_state()
        candidates = {
            "AI-CI/demo/791": {
                "job": source_job,
                "job_states": [
                    dict(ci_watcher.new_job_state(source_job, "AI-CI", "demo", instant(), 100),
                         silent_seconds=1800)
                ],
            }
        }

        ci_watcher.process_stalled_workflows(
            client, state, candidates, instant(12, 30), config(self.directory), self.logger
        )

        self.assertEqual(client.reruns, [])
        self.assertTrue(state["workflow_chains"]["AI-CI/demo/791"]["rerun_consumed"])

    def test_dry_run_does_not_rerun_or_consume_allowance_and_is_rate_limited(self):
        source_job = job()
        client = FakeClient()
        state = ci_watcher.default_state()
        candidates = {
            "AI-CI/demo/791": {
                "job": source_job,
                "job_states": [
                    dict(ci_watcher.new_job_state(source_job, "AI-CI", "demo", instant(), 100),
                         silent_seconds=1800)
                ],
            }
        }

        ci_watcher.process_stalled_workflows(
            client,
            state,
            candidates,
            instant(12, 30),
            config(self.directory),
            self.logger,
            dry_run=True,
        )
        chain = state["workflow_chains"]["AI-CI/demo/791"]
        first_warning = chain["last_dry_run_warning_at"]
        ci_watcher.process_stalled_workflows(
            client,
            state,
            candidates,
            instant(12, 45),
            config(self.directory),
            self.logger,
            dry_run=True,
        )

        self.assertEqual(client.reruns, [])
        self.assertFalse(chain["rerun_consumed"])
        self.assertEqual(chain["last_dry_run_warning_at"], first_warning)

    def test_run_persists_state(self):
        source_job = job()
        client = FakeClient([source_job], {1144: 10})

        ci_watcher.run(
            config(self.directory),
            "secret",
            self.logger,
            client=client,
            now=instant(12, 5),
            dry_run=True,
        )

        persisted = self.read_state()
        self.assertEqual(persisted["jobs"]["1144"]["log_size"], 10)

    def test_corrupt_state_file_is_rejected(self):
        path = Path(config(self.directory)["state_file"])
        path.write_text("{not json", encoding="utf-8")

        with self.assertRaises(ci_watcher.StateError):
            ci_watcher.load_state(str(path))

    def test_cleanup_removes_records_older_than_retention_period(self):
        state = ci_watcher.default_state()
        state["jobs"]["1"] = {"completed_at": "2026-05-20T12:00:00Z"}
        state["workflow_chains"]["AI-CI/demo/1"] = {"completed_at": "2026-05-20T12:00:00Z"}

        removed = ci_watcher.cleanup_state(state, set(), set(), instant(), 7)

        self.assertEqual(removed, (1, 1))
        self.assertEqual(state, ci_watcher.default_state())

    def test_save_state_replaces_file_without_leaving_temporary_file(self):
        path = Path(config(self.directory)["state_file"])

        ci_watcher.save_state(str(path), ci_watcher.default_state())

        self.assertTrue(path.exists())
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_lock_conflict_is_reported(self):
        fake_fcntl = mock.Mock()
        fake_fcntl.LOCK_EX = 1
        fake_fcntl.LOCK_NB = 2
        fake_fcntl.flock.side_effect = OSError(errno_value := 11, "busy")
        with mock.patch.object(ci_watcher, "fcntl", fake_fcntl):
            with self.assertRaises(ci_watcher.LockUnavailable):
                with ci_watcher.FileLock(config(self.directory)["lock_file"]):
                    pass
        self.assertEqual(errno_value, 11)


if __name__ == "__main__":
    unittest.main()
