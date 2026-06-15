#!/usr/bin/env python3
"""Monitor Gitea Actions jobs and rerun workflows with stalled logs."""

import argparse
import contextlib
import datetime as dt
import errno
import json
import logging
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - only unavailable outside Unix-like systems
    fcntl = None


UTC = dt.timezone.utc
STATE_VERSION = 1
CONTENT_RANGE_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$")
EMPTY_CONTENT_RANGE_RE = re.compile(r"^bytes\s+\*/0$")
INVALID_STARTED_AT = dt.datetime(1971, 1, 1, tzinfo=UTC)


class CiWatcherError(Exception):
    """Base class for expected ci-watcher errors."""


class ConfigError(CiWatcherError):
    """Configuration is missing or invalid."""


class StateError(CiWatcherError):
    """Persistent state cannot be safely used."""


class ApiError(CiWatcherError):
    """Gitea API request failed."""


class LogProbeError(ApiError):
    """A job log size could not be probed safely."""


class LockUnavailable(CiWatcherError):
    """Another watcher process already holds the lock."""


def utc_now():
    return dt.datetime.now(tz=UTC)


def isoformat(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_time(value):
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def valid_started_at(value):
    parsed = parse_time(value)
    if parsed is None or parsed < INVALID_STARTED_AT:
        return None
    return parsed


def default_state():
    return {"version": STATE_VERSION, "jobs": {}, "workflow_chains": {}}


def load_config(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError("cannot read config file {}: {}".format(path, exc)) from exc

    required = (
        "gitea_url",
        "token_env",
        "silent_minutes",
        "retention_days",
        "dry_run_warning_interval_minutes",
        "state_file",
        "lock_file",
        "log_file",
        "request_timeout_seconds",
    )
    missing = [key for key in required if key not in config]
    if missing:
        raise ConfigError("missing config keys: {}".format(", ".join(missing)))

    for key in (
        "silent_minutes",
        "retention_days",
        "dry_run_warning_interval_minutes",
        "request_timeout_seconds",
    ):
        if not isinstance(config[key], (int, float)) or config[key] <= 0:
            raise ConfigError("{} must be a positive number".format(key))

    config["gitea_url"] = config["gitea_url"].rstrip("/")
    return config


def load_token(config, environ=None):
    environ = os.environ if environ is None else environ
    token_env = config["token_env"]
    token = environ.get(token_env)
    if not token:
        raise ConfigError("environment variable {} is not set".format(token_env))
    return token


def load_state(path):
    if not os.path.exists(path):
        return default_state()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError("cannot safely load state file {}: {}".format(path, exc)) from exc
    if state.get("version") != STATE_VERSION:
        raise StateError("unsupported state version in {}".format(path))
    if not isinstance(state.get("jobs"), dict) or not isinstance(
        state.get("workflow_chains"), dict
    ):
        raise StateError("invalid state structure in {}".format(path))
    return state


def save_state(path, state):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_path = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, str(target))
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temporary_path)
        raise


class FileLock:
    def __init__(self, path):
        self.path = path
        self.handle = None

    def __enter__(self):
        if fcntl is None:
            raise CiWatcherError("fcntl.flock is required on the deployment host")
        target = Path(self.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(target, "a+", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise LockUnavailable("another ci-watcher process is running") from exc
            raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.handle is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()
        return False


class GiteaClient:
    def __init__(self, base_url, token, timeout_seconds):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_seconds = timeout_seconds

    def _request(self, method, path, headers=None):
        request_headers = {
            "Accept": "application/json",
            "Authorization": "token {}".format(self.token),
            "User-Agent": "ci-watcher/1",
        }
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            self.base_url + path, method=method, headers=request_headers
        )
        return urllib.request.urlopen(request, timeout=self.timeout_seconds)

    def _json_request(self, method, path):
        try:
            with self._request(method, path) as response:
                payload = response.read()
        except urllib.error.HTTPError as exc:
            raise ApiError("{} {} returned HTTP {}".format(method, path, exc.code)) from exc
        except urllib.error.URLError as exc:
            raise ApiError("{} {} failed: {}".format(method, path, exc.reason)) from exc
        if not payload:
            return {}
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError("{} {} returned invalid JSON".format(method, path)) from exc

    def list_in_progress_jobs(self):
        page = 1
        limit = 50
        jobs = []
        while True:
            query = urllib.parse.urlencode(
                {"status": "in_progress", "page": page, "limit": limit}
            )
            payload = self._json_request("GET", "/api/v1/admin/actions/jobs?" + query)
            batch = payload.get("jobs", [])
            if not isinstance(batch, list):
                raise ApiError("jobs API returned an invalid jobs field")
            jobs.extend(batch)
            total_count = payload.get("total_count", len(jobs))
            if len(jobs) >= total_count or not batch:
                return jobs
            page += 1

    def probe_log_size(self, owner, repo, job_id):
        path = "/api/v1/repos/{}/{}/actions/jobs/{}/logs".format(
            urllib.parse.quote(owner, safe=""),
            urllib.parse.quote(repo, safe=""),
            job_id,
        )
        try:
            with self._request(
                "GET",
                path,
                headers={"Accept": "text/plain", "Range": "bytes=0-0"},
            ) as response:
                status = response.status
                content_range = response.headers.get("Content-Range", "")
                if status != 206:
                    raise LogProbeError(
                        "job {} log probe returned HTTP {}, expected 206".format(
                            job_id, status
                        )
                    )
                return parse_content_range(content_range)
        except urllib.error.HTTPError as exc:
            if exc.code == 416:
                content_range = exc.headers.get("Content-Range", "")
                if EMPTY_CONTENT_RANGE_RE.match(content_range):
                    return 0
            raise LogProbeError(
                "job {} log probe returned HTTP {}".format(job_id, exc.code)
            ) from exc
        except urllib.error.URLError as exc:
            raise LogProbeError(
                "job {} log probe failed: {}".format(job_id, exc.reason)
            ) from exc

    def rerun_workflow(self, owner, repo, run_id):
        path = "/api/v1/repos/{}/{}/actions/runs/{}/rerun".format(
            urllib.parse.quote(owner, safe=""),
            urllib.parse.quote(repo, safe=""),
            run_id,
        )
        self._json_request("POST", path)


def parse_content_range(value):
    match = CONTENT_RANGE_RE.match(value)
    if not match:
        raise LogProbeError("cannot parse Content-Range: {!r}".format(value))
    return int(match.group(1))


def repo_coordinates(job):
    try:
        path = urllib.parse.urlparse(job["url"]).path
    except (KeyError, TypeError) as exc:
        raise ApiError("job is missing its API URL") from exc
    match = re.search(r"/api/v1/repos/([^/]+)/([^/]+)/actions/jobs/\d+$", path)
    if not match:
        raise ApiError("cannot parse repository from job URL: {}".format(path))
    return tuple(urllib.parse.unquote(part) for part in match.groups())


def workflow_key(owner, repo, run_id):
    return "{}/{}/{}".format(owner, repo, run_id)


def new_job_state(job, owner, repo, now, log_size):
    started_at = valid_started_at(job.get("started_at"))
    baseline = started_at if started_at is not None and started_at <= now else now
    silent_seconds = max(0, int((now - baseline).total_seconds())) if log_size == 0 else 0
    return {
        "job_id": job["id"],
        "run_id": job["run_id"],
        "owner": owner,
        "repo": repo,
        "name": job.get("name", ""),
        "log_size": log_size,
        "first_seen_at": isoformat(now),
        "last_log_growth_at": isoformat(baseline if log_size == 0 else now),
        "last_probe_attempt_at": isoformat(now),
        "last_successful_probe_at": isoformat(now),
        "silent_seconds": silent_seconds,
        "completed_at": None,
    }


def update_job_state(existing, job, now, log_size):
    previous_attempt = parse_time(existing.get("last_probe_attempt_at")) or now
    delta_seconds = max(0, int((now - previous_attempt).total_seconds()))
    if log_size != existing.get("log_size"):
        existing["last_log_growth_at"] = isoformat(now)
        existing["silent_seconds"] = 0
    else:
        existing["silent_seconds"] = existing.get("silent_seconds", 0) + delta_seconds
    existing.update(
        {
            "name": job.get("name", existing.get("name", "")),
            "log_size": log_size,
            "last_probe_attempt_at": isoformat(now),
            "last_successful_probe_at": isoformat(now),
            "completed_at": None,
        }
    )
    return existing


def record_probe_failure(existing, now):
    if existing is not None:
        existing["last_probe_attempt_at"] = isoformat(now)


def cleanup_state(state, active_job_ids, active_workflow_keys, now, retention_days):
    cutoff = now - dt.timedelta(days=retention_days)
    removed_jobs = 0
    removed_workflows = 0

    for job_id, job_state in list(state["jobs"].items()):
        if job_id in active_job_ids:
            continue
        if not job_state.get("completed_at"):
            job_state["completed_at"] = isoformat(now)
        completed_at = parse_time(job_state.get("completed_at"))
        if completed_at is not None and completed_at < cutoff:
            del state["jobs"][job_id]
            removed_jobs += 1

    for key, chain in list(state["workflow_chains"].items()):
        if key in active_workflow_keys:
            continue
        if not chain.get("completed_at"):
            chain["completed_at"] = isoformat(now)
        completed_at = parse_time(chain.get("completed_at"))
        if completed_at is not None and completed_at < cutoff:
            del state["workflow_chains"][key]
            removed_workflows += 1

    return removed_jobs, removed_workflows


def should_emit_dry_run_warning(chain, now, interval_minutes):
    last_warning = parse_time(chain.get("last_dry_run_warning_at"))
    if last_warning is None:
        return True
    return now - last_warning >= dt.timedelta(minutes=interval_minutes)


def inspect_jobs(client, state, jobs, now, logger):
    active_job_ids = set()
    active_workflow_keys = set()
    stalled_by_workflow = {}

    for job in jobs:
        job_id = str(job["id"])
        active_job_ids.add(job_id)
        try:
            owner, repo = repo_coordinates(job)
        except ApiError as exc:
            logger.warning("skipping job %s: %s", job_id, exc)
            continue
        key = workflow_key(owner, repo, job["run_id"])
        active_workflow_keys.add(key)
        existing = state["jobs"].get(job_id)
        try:
            log_size = client.probe_log_size(owner, repo, job["id"])
        except LogProbeError as exc:
            record_probe_failure(existing, now)
            logger.warning("skipping job %s log probe: %s", job_id, exc)
            continue

        if existing is None:
            job_state = new_job_state(job, owner, repo, now, log_size)
            state["jobs"][job_id] = job_state
        else:
            job_state = update_job_state(existing, job, now, log_size)

        if job_state["silent_seconds"] >= 0:
            stalled_by_workflow.setdefault(key, {"job_states": [], "job": job})
            stalled_by_workflow[key]["job_states"].append(job_state)

    return active_job_ids, active_workflow_keys, stalled_by_workflow


def process_stalled_workflows(
    client, state, candidates, now, config, logger, dry_run=False
):
    silent_seconds = config["silent_minutes"] * 60
    for key, candidate in candidates.items():
        stalled_jobs = [
            item for item in candidate["job_states"] if item["silent_seconds"] >= silent_seconds
        ]
        if not stalled_jobs:
            continue
        source_job = candidate["job"]
        owner, repo = repo_coordinates(source_job)
        run_id = source_job["run_id"]
        chain = state["workflow_chains"].setdefault(
            key,
            {
                "root_run_id": run_id,
                "owner": owner,
                "repo": repo,
                "rerun_consumed": source_job.get("run_attempt", 0) > 1,
                "rerun_succeeded_at": None,
                "last_dry_run_warning_at": None,
                "completed_at": None,
            },
        )
        stalled_description = ", ".join(
            "#{} {}".format(item["job_id"], item["name"]) for item in stalled_jobs
        )

        if chain["rerun_consumed"]:
            logger.warning(
                "workflow %s is stalled again after its rerun allowance was consumed: %s",
                key,
                stalled_description,
            )
            continue

        if dry_run:
            if should_emit_dry_run_warning(
                chain, now, config["dry_run_warning_interval_minutes"]
            ):
                logger.warning(
                    "DRY-RUN: workflow %s would be rerun because stalled jobs: %s",
                    key,
                    stalled_description,
                )
                chain["last_dry_run_warning_at"] = isoformat(now)
            continue

        logger.warning("rerunning workflow %s because stalled jobs: %s", key, stalled_description)
        try:
            client.rerun_workflow(owner, repo, run_id)
        except ApiError as exc:
            logger.error("workflow %s rerun failed and will be retried: %s", key, exc)
            continue
        chain["rerun_consumed"] = True
        chain["rerun_succeeded_at"] = isoformat(now)
        logger.warning("workflow %s rerun request succeeded", key)


def configure_logging(log_file):
    target = Path(log_file)
    target.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(target, encoding="utf-8")],
    )
    return logging.getLogger("ci-watcher")


def run(config, token, logger, client=None, now=None, dry_run=False):
    now = utc_now() if now is None else now
    client = (
        GiteaClient(config["gitea_url"], token, config["request_timeout_seconds"])
        if client is None
        else client
    )
    state = load_state(config["state_file"])
    jobs = client.list_in_progress_jobs()
    logger.info("found %s in_progress jobs", len(jobs))
    active_job_ids, active_workflow_keys, candidates = inspect_jobs(
        client, state, jobs, now, logger
    )
    process_stalled_workflows(client, state, candidates, now, config, logger, dry_run)
    removed_jobs, removed_workflows = cleanup_state(
        state,
        active_job_ids,
        active_workflow_keys,
        now,
        config["retention_days"],
    )
    if removed_jobs or removed_workflows:
        logger.info(
            "cleaned up %s expired jobs and %s expired workflow chains",
            removed_jobs,
            removed_workflows,
        )
    save_state(config["state_file"], state)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", default="/etc/ci-watcher/config.json", help="path to JSON configuration"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="detect and log stalls without rerunning workflows"
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        config = load_config(args.config)
        token = load_token(config)
        logger = configure_logging(config["log_file"])
        logger.info("ci-watcher started%s", " in dry-run mode" if args.dry_run else "")
        with FileLock(config["lock_file"]):
            run(config, token, logger, dry_run=args.dry_run)
        logger.info("ci-watcher finished")
        return 0
    except LockUnavailable as exc:
        logging.getLogger("ci-watcher").warning("%s; exiting", exc)
        return 0
    except CiWatcherError as exc:
        logging.getLogger("ci-watcher").error("%s", exc)
        return 1
    except Exception:
        logging.getLogger("ci-watcher").exception("unhandled error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
