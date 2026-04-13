#!/usr/bin/env python3

import argparse
import json
import os
import re
import getpass
import subprocess
import sys
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib import error, parse, request

from platformdirs import user_config_dir


BRANCH_RE = re.compile(r"([A-Z][A-Z0-9]+-\d+)")
AUTOLOG_PREFIX = "[git-autolog]"
AUTOLOG_BRANCH_RE = re.compile(r"\[git-autolog\]\s+branch=(.+)$")

WORK_START_HOUR = 9
LUNCH_START_HOUR = 13
LUNCH_END_HOUR = 14
WORK_END_HOUR = 18

MINUTE_SECONDS = 60
JIRA_MAX_RESULTS = 100
JIRA_TIMEOUT_SECONDS = 30
MAX_PARALLEL_WORKERS = 12

APP_NAME = "jira-tempo-autolog"
CONFIG_DIR = Path(user_config_dir(APP_NAME))
CONFIG_PATH = CONFIG_DIR / "env"
CACHE_PATH = CONFIG_DIR / "cache.json"


# ---------------------------
# Logging
# ---------------------------

class Log:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    GRAY = "\033[90m"

    @staticmethod
    def _print(prefix: str, color: str, message: str) -> None:
        print("{0}{1}{2} {3}".format(color, prefix, Log.RESET, message))

    @staticmethod
    def banner(message: str) -> None:
        print("{0}{1}{2}".format(Log.BOLD + Log.CYAN, message, Log.RESET))

    @staticmethod
    def step(message: str) -> None:
        Log._print("→", Log.CYAN, message)

    @staticmethod
    def info(message: str) -> None:
        Log._print("•", Log.BLUE, message)

    @staticmethod
    def warn(message: str) -> None:
        Log._print("!", Log.YELLOW, message)

    @staticmethod
    def ok(message: str) -> None:
        Log._print("✓", Log.GREEN, message)

    @staticmethod
    def debug(message: str) -> None:
        Log._print("…", Log.GRAY, message)

    @staticmethod
    def decision(message: str) -> None:
        Log._print("◆", Log.MAGENTA, message)

    @staticmethod
    def error(message: str) -> None:
        print("{0}ERROR:{1} {2}".format(Log.RED, Log.RESET, message), file=sys.stderr)


def fail(message: str) -> None:
    Log.error(message)
    sys.exit(1)


# ---------------------------
# Config helpers
# ---------------------------

def load_env_file(path: Path = CONFIG_PATH) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()

        if not line or line.startswith("#"):
            continue

        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")

        if key and key not in os.environ:
            os.environ[key] = value


def getenv_required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        fail("Missing required config value: {0}".format(name))
    return value


def write_env_file(values: Dict[str, str], path: Path = CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["{0}={1}".format(key, value) for key, value in values.items()]
    path.write_text("\n".join(lines) + "\n")


REQUIRED_CONFIG_NAMES = ["JIRA_BASE_URL", "JIRA_API_TOKEN"]


def read_env_file(path: Path = CONFIG_PATH) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values

    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def current_config_values(path: Path = CONFIG_PATH) -> Dict[str, str]:
    values = read_env_file(path)
    for key in REQUIRED_CONFIG_NAMES:
        env_value = os.getenv(key, "").strip()
        if env_value:
            values[key] = env_value
    return values


def missing_required_config_names(path: Path = CONFIG_PATH) -> List[str]:
    values = current_config_values(path)
    return [name for name in REQUIRED_CONFIG_NAMES if not values.get(name, "").strip()]


def prompt_for_config(path: Path = CONFIG_PATH, rewrite_all: bool = False) -> Dict[str, str]:
    existing_values = read_env_file(path)

    Log.info("Config file: {0}".format(path))

    jira_base_url = os.getenv("JIRA_BASE_URL", existing_values.get("JIRA_BASE_URL", "")).strip()
    jira_api_token = os.getenv("JIRA_API_TOKEN", existing_values.get("JIRA_API_TOKEN", "")).strip()

    if rewrite_all or not jira_base_url:
        while True:
            prompt = "Jira base URL"
            if jira_base_url and rewrite_all:
                prompt += " [{0}]".format(jira_base_url)
            entered = input(prompt + ": ").strip().rstrip("/")
            if entered:
                jira_base_url = entered
                break
            if jira_base_url:
                break
            Log.warn("Jira base URL is required.")

    if rewrite_all or not jira_api_token:
        while True:
            prompt = "Jira API token"
            entered = getpass.getpass(prompt + ": ").strip()
            if entered:
                jira_api_token = entered
                break
            if jira_api_token:
                break
            Log.warn("Jira API token is required.")

    values = {
        "JIRA_BASE_URL": jira_base_url,
        "JIRA_API_TOKEN": jira_api_token,
    }

    write_env_file(values, path)
    for key, value in values.items():
        os.environ[key] = value

    Log.ok("Saved config to {0}".format(path))
    return values


def run_init(path: Path = CONFIG_PATH) -> None:
    if not sys.stdin.isatty():
        fail("Interactive setup requires a terminal.")
    Log.banner("\nAutolog setup")
    prompt_for_config(path=path, rewrite_all=True)


def ensure_required_config(path: Path = CONFIG_PATH, allow_prompt: bool = True) -> None:
    missing_names = missing_required_config_names(path)
    if not missing_names:
        return

    if allow_prompt and sys.stdin.isatty():
        Log.warn("Missing configuration: {0}".format(", ".join(missing_names)))
        answer = input("Run setup now? [Y/n]: ").strip().lower()
        if answer in ("", "y", "yes"):
            prompt_for_config(path=path, rewrite_all=False)
            still_missing = missing_required_config_names(path)
            if still_missing:
                fail("Missing required config values: {0}".format(", ".join(still_missing)))
            return

    fail(
        "Missing required config values: {0}. Run 'autolog init' or create {1}.".format(
            ", ".join(missing_names),
            path,
        )
    )


def print_config_path(path: Path = CONFIG_PATH) -> None:
    print(path)


def print_config_show(path: Path = CONFIG_PATH) -> None:
    values = current_config_values(path)
    shown = {
        "JIRA_BASE_URL": values.get("JIRA_BASE_URL", ""),
        "JIRA_API_TOKEN": "********" if values.get("JIRA_API_TOKEN", "") else "",
    }
    for key, value in shown.items():
        print("{0}={1}".format(key, value))


def run_doctor(path: Path = CONFIG_PATH) -> None:
    Log.banner("\nAutolog doctor")
    Log.info("Config path: {0}".format(path))
    Log.info("Config file exists: {0}".format("yes" if path.exists() else "no"))

    missing = missing_required_config_names(path)
    if missing:
        Log.warn("Missing config values: {0}".format(", ".join(missing)))
    else:
        Log.ok("Required config values are present")

    git_path = shutil.which("git")
    if git_path:
        Log.ok("git found: {0}".format(git_path))
    else:
        Log.warn("git not found in PATH")

    load_env_file(path)
    if not missing:
        try:
            myself = get_myself()
            username = myself.get("name") or myself.get("displayName") or "unknown"
            Log.ok("Jira auth works: {0}".format(username))
        except Exception as exc:
            Log.warn("Jira auth check failed: {0}".format(exc))


# ---------------------------
# Data models
# ---------------------------

@dataclass(order=True)
class Interval:
    start: datetime
    end: datetime

    @property
    def seconds(self) -> int:
        return max(0, int((self.end - self.start).total_seconds()))

    @property
    def full_minutes(self) -> int:
        return self.seconds // MINUTE_SECONDS

    def is_valid(self) -> bool:
        return self.end > self.start


@dataclass
class WorklogEntry:
    issue_key: str
    worklog_id: str
    started: datetime
    time_spent_seconds: int
    comment: str
    is_auto: bool
    branch_name: Optional[str] = None

    @property
    def ended(self) -> datetime:
        return self.started + timedelta(seconds=self.time_spent_seconds)

    @property
    def interval(self) -> Interval:
        return Interval(self.started, self.ended)


@dataclass(frozen=True)
class CommitEvent:
    commit_hash: str
    issue_key: str
    branch: str
    committed_at: datetime


@dataclass
class PlannedSegment:
    issue_key: str
    branch: str
    interval: Interval


# ---------------------------
# Time helpers
# ---------------------------

def local_now() -> datetime:
    return datetime.now().astimezone()


def day_dt(day: date, tzinfo, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=tzinfo)


def work_start(day: date, tzinfo) -> datetime:
    return day_dt(day, tzinfo, WORK_START_HOUR)


def lunch_start(day: date, tzinfo) -> datetime:
    return day_dt(day, tzinfo, LUNCH_START_HOUR)


def lunch_end(day: date, tzinfo) -> datetime:
    return day_dt(day, tzinfo, LUNCH_END_HOUR)


def work_end(day: date, tzinfo) -> datetime:
    return day_dt(day, tzinfo, WORK_END_HOUR)


def is_workday(day: date) -> bool:
    return day.weekday() < 5


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def fmt_interval(iv: Interval) -> str:
    return "{0}–{1} ({2}m)".format(fmt_dt(iv.start), fmt_dt(iv.end), iv.full_minutes)


def parse_jira_datetime(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


def format_jira_datetime(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.000%z")


def floor_to_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def ceil_to_minute(dt: datetime) -> datetime:
    floored = floor_to_minute(dt)
    if floored == dt:
        return dt
    return floored + timedelta(minutes=1)


def snap_interval_to_full_minutes(iv: Interval) -> Optional[Interval]:
    snapped = Interval(ceil_to_minute(iv.start), floor_to_minute(iv.end))
    if snapped.seconds < MINUTE_SECONDS:
        return None
    return snapped


def work_windows(day: date, tzinfo) -> List[Interval]:
    return [
        Interval(work_start(day, tzinfo), lunch_start(day, tzinfo)),
        Interval(lunch_end(day, tzinfo), work_end(day, tzinfo)),
    ]


# ---------------------------
# Interval helpers
# ---------------------------

def intersect(a: Interval, b: Interval) -> Optional[Interval]:
    start = max(a.start, b.start)
    end = min(a.end, b.end)
    if end <= start:
        return None
    return Interval(start, end)


def normalize_intervals(intervals: Iterable[Interval]) -> List[Interval]:
    valid = sorted(
        [iv for iv in intervals if iv.is_valid()],
        key=lambda x: (x.start, x.end),
    )
    if not valid:
        return []

    merged = [valid[0]]
    for cur in valid[1:]:
        prev = merged[-1]
        if cur.start <= prev.end:
            merged[-1] = Interval(prev.start, max(prev.end, cur.end))
        else:
            merged.append(cur)
    return merged


def subtract_interval(base: Interval, taken: Interval) -> List[Interval]:
    overlap = intersect(base, taken)
    if overlap is None:
        return [base]

    result = []
    if base.start < overlap.start:
        result.append(Interval(base.start, overlap.start))
    if overlap.end < base.end:
        result.append(Interval(overlap.end, base.end))
    return result


def subtract_intervals(bases: List[Interval], takens: List[Interval]) -> List[Interval]:
    result = normalize_intervals(bases)
    for taken in normalize_intervals(takens):
        next_result = []
        for base in result:
            next_result.extend(subtract_interval(base, taken))
        result = next_result
    return normalize_intervals(result)


def split_by_work_windows(iv: Interval, day: date, tzinfo) -> List[Interval]:
    pieces = []
    for window in work_windows(day, tzinfo):
        overlap = intersect(iv, window)
        if overlap is None:
            continue
        snapped = snap_interval_to_full_minutes(overlap)
        if snapped is not None:
            pieces.append(snapped)
    return normalize_intervals(pieces)


def intervals_equal(a: Interval, b: Interval) -> bool:
    return a.start == b.start and a.end == b.end


def intervals_from_logs(logs: List[WorklogEntry]) -> List[Interval]:
    return [log.interval for log in logs]


def total_seconds(intervals: Iterable[Interval]) -> int:
    return sum(iv.seconds for iv in intervals)


def total_display_minutes(intervals: Iterable[Interval]) -> int:
    return total_seconds(intervals) // MINUTE_SECONDS


# ---------------------------
# Git helpers
# ---------------------------

def run_git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        fail(result.stderr.strip() or "git {0} failed".format(" ".join(args)))
    return result.stdout.strip()


def extract_issue_key(branch: str) -> Optional[str]:
    match = BRANCH_RE.search(branch)
    return match.group(1) if match else None


def list_local_branches() -> List[str]:
    output = run_git("for-each-ref", "--format=%(refname:short)", "refs/heads")
    return [line.strip() for line in output.splitlines() if line.strip()]


def get_git_author_emails() -> List[str]:
    emails = []

    result = subprocess.run(
        ["git", "config", "user.email"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        email = result.stdout.strip().lower()
        if email:
            emails.append(email)

    alt = os.getenv("GIT_AUTHOR_EMAIL", "").strip().lower()
    if alt:
        emails.append(alt)

    deduped = []
    for item in emails:
        if item and item not in deduped:
            deduped.append(item)
    return deduped


def get_branch_commits_for_day(
    branch: str,
    day: date,
    tzinfo,
    author_emails: List[str],
) -> List[CommitEvent]:
    issue_key = extract_issue_key(branch)
    if not issue_key:
        return []

    since = day_dt(day, tzinfo, 0, 0).isoformat()
    until = day_dt(day, tzinfo, 23, 59).replace(second=59).isoformat()

    filters = []
    for email in author_emails:
        filters.extend(["--author", email])

    result = subprocess.run(
        [
            "git", "log", branch,
            "--since", since,
            "--until", until,
            "--format=%H%x09%cI",
            *filters,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        return []

    events = []
    for raw in result.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        commit_hash, committed_raw = parts
        try:
            committed_at = datetime.fromisoformat(committed_raw).astimezone(tzinfo)
        except Exception:
            continue
        events.append(
            CommitEvent(
                commit_hash=commit_hash,
                issue_key=issue_key,
                branch=branch,
                committed_at=committed_at,
            )
        )
    return events


def collect_commit_events_for_day(day: date, tzinfo) -> List[CommitEvent]:
    branches = list_local_branches()
    author_emails = get_git_author_emails()

    if not author_emails:
        raise RuntimeError("Could not determine git user email from git config user.email")

    Log.info("Using git author email(s): {0}".format(", ".join(author_emails)))
    Log.step("Scanning {0} local branches for commits on {1}".format(len(branches), day.isoformat()))

    raw_events = []

    max_workers = min(MAX_PARALLEL_WORKERS, max(1, len(branches)))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(get_branch_commits_for_day, branch, day, tzinfo, author_emails): branch
            for branch in branches
        }
        for future in as_completed(futures):
            branch = futures[future]
            events = future.result()
            if events:
                Log.debug("{0}: {1} commit(s)".format(branch, len(events)))
                raw_events.extend(events)

    deduped = {}
    collisions = {}
    for event in raw_events:
        existing = deduped.get(event.commit_hash)
        if existing is None:
            deduped[event.commit_hash] = event
            continue

        if existing.issue_key != event.issue_key or existing.branch != event.branch:
            collisions.setdefault(event.commit_hash, []).append(event)

    for commit_hash, colliding in collisions.items():
        kept = deduped[commit_hash]
        variants = ["{0}:{1}".format(kept.branch, kept.issue_key)] + [
            "{0}:{1}".format(item.branch, item.issue_key) for item in colliding
        ]
        Log.warn(
            "Commit {0} appeared in multiple branches; keeping first match {1}".format(
                commit_hash[:10], ", ".join(variants)
            )
        )

    events = list(deduped.values())
    events.sort(key=lambda x: (x.committed_at, x.commit_hash, x.branch))
    return events


# ---------------------------
# Jira helpers
# ---------------------------

def jira_request(
    method: str,
    path: str,
    params: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
) -> Any:
    jira_base_url = getenv_required("JIRA_BASE_URL").rstrip("/")
    jira_api_token = getenv_required("JIRA_API_TOKEN")

    url = "{0}{1}".format(jira_base_url, path)
    if params:
        query_string = parse.urlencode(
            {k: v for k, v in params.items() if v is not None},
            doseq=True,
        )
        if query_string:
            url = "{0}?{1}".format(url, query_string)

    headers = {
        "Authorization": "Bearer {0}".format(jira_api_token),
        "Accept": "application/json",
    }

    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")

    req = request.Request(url=url, data=data, headers=headers, method=method.upper())

    try:
        with request.urlopen(req, timeout=JIRA_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except error.HTTPError as e:
        error_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError("Jira API {0} {1} failed with {2}: {3}".format(method, path, e.code, error_body))
    except Exception as e:
        raise RuntimeError("Jira API {0} {1} failed: {2}".format(method, path, e))


def get_myself() -> Dict[str, Any]:
    response = jira_request("GET", "/rest/api/2/myself")
    if not isinstance(response, dict):
        raise RuntimeError("Unexpected response from /myself")
    return response


def get_issue(issue_key: str) -> Dict[str, Any]:
    response = jira_request(
        "GET",
        "/rest/api/2/issue/{0}".format(parse.quote(issue_key)),
        params={"fields": "key"},
    )
    if not isinstance(response, dict):
        raise RuntimeError("Unexpected response from issue {0}".format(issue_key))
    return response


def get_my_permissions(issue_key: str) -> Dict[str, Any]:
    response = jira_request(
        "GET",
        "/rest/api/2/mypermissions",
        params={"issueKey": issue_key},
    )
    if not isinstance(response, dict):
        raise RuntimeError("Unexpected response from mypermissions for {0}".format(issue_key))
    return response


def get_issue_loggability_error(issue_key: str) -> Optional[str]:
    try:
        Log.step("Prechecking whether work can be logged to {0}".format(issue_key))

        get_issue(issue_key)
        permissions = get_my_permissions(issue_key)
        perms = permissions.get("permissions", {})

        browse_projects = perms.get("BROWSE_PROJECTS", {})
        work_on_issues = perms.get("WORK_ON_ISSUES", {})

        if isinstance(browse_projects, dict) and not browse_projects.get("havePermission", False):
            return "You do not have Browse Projects permission for {0}".format(issue_key)

        if isinstance(work_on_issues, dict) and not work_on_issues.get("havePermission", False):
            return "You do not have Work On Issues permission for {0}".format(issue_key)

        Log.ok("Precheck passed for {0}".format(issue_key))
        return None

    except Exception as exc:
        return str(exc)


def ensure_issue_is_loggable(issue_key: str) -> None:
    error_message = get_issue_loggability_error(issue_key)
    if error_message is not None:
        raise RuntimeError(error_message)


def extract_author_identity(worklog: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    author = worklog.get("author") or {}
    if not isinstance(author, dict):
        return None, None
    return author.get("key"), author.get("name")


def extract_comment_text(worklog: Dict[str, Any]) -> str:
    comment = worklog.get("comment")
    if isinstance(comment, str):
        return comment
    if comment is None:
        return ""
    return str(comment)


def extract_branch_from_comment(comment: str) -> Optional[str]:
    match = AUTOLOG_BRANCH_RE.search(comment.strip())
    if not match:
        return None
    branch = match.group(1).strip()
    return branch or None


def comment_for_branch(branch: str) -> str:
    return "{0} branch={1}".format(AUTOLOG_PREFIX, branch)


def search_issues_with_worklogs_between(start_dt: datetime, end_dt: datetime) -> List[str]:
    issue_keys = []
    start_at = 0

    jql = 'worklogAuthor = currentUser() AND worklogDate >= "{0}" AND worklogDate <= "{1}"'.format(
        start_dt.strftime("%Y-%m-%d"),
        end_dt.strftime("%Y-%m-%d"),
    )

    while True:
        response = jira_request(
            "GET",
            "/rest/api/2/search",
            params={
                "jql": jql,
                "fields": "key",
                "startAt": start_at,
                "maxResults": JIRA_MAX_RESULTS,
            },
        )

        if not isinstance(response, dict):
            raise RuntimeError("Unexpected response from issue search")

        issues = response.get("issues", [])
        if not isinstance(issues, list):
            raise RuntimeError("Unexpected issues payload from issue search")

        for issue in issues:
            key = issue.get("key")
            if isinstance(key, str):
                issue_keys.append(key)

        total = response.get("total", len(issue_keys))
        fetched = len(issues)
        start_at += fetched

        if fetched == 0 or start_at >= total:
            break

    deduped = []
    for key in issue_keys:
        if key not in deduped:
            deduped.append(key)
    return deduped


def get_all_issue_worklogs(issue_key: str) -> List[Dict[str, Any]]:
    start_at = 0
    all_worklogs = []

    while True:
        response = jira_request(
            "GET",
            "/rest/api/2/issue/{0}/worklog".format(parse.quote(issue_key)),
            params={
                "startAt": start_at,
                "maxResults": JIRA_MAX_RESULTS,
            },
        )

        if not isinstance(response, dict):
            raise RuntimeError("Unexpected response from worklogs for issue {0}".format(issue_key))

        worklogs = response.get("worklogs", [])
        if not isinstance(worklogs, list):
            raise RuntimeError("Unexpected worklogs payload for issue {0}".format(issue_key))

        all_worklogs.extend(worklogs)

        total = response.get("total", len(all_worklogs))
        fetched = len(worklogs)
        start_at += fetched

        if fetched == 0 or start_at >= total:
            break

    return all_worklogs


def parse_issue_worklogs_for_user_in_range(
    issue_key: str,
    raw_worklogs: List[Dict[str, Any]],
    my_user_key: str,
    my_username: str,
    start_dt: datetime,
    end_dt: datetime,
) -> List[WorklogEntry]:
    parsed = []

    for raw in raw_worklogs:
        author_key, author_name = extract_author_identity(raw)
        if author_key != my_user_key and author_name != my_username:
            continue

        started_raw = raw.get("started")
        time_spent_seconds = raw.get("timeSpentSeconds")
        worklog_id = raw.get("id")
        comment = extract_comment_text(raw)

        if not isinstance(started_raw, str):
            continue
        if not isinstance(time_spent_seconds, int):
            continue
        if not isinstance(worklog_id, str):
            continue

        started = parse_jira_datetime(started_raw)
        if started < start_dt or started > end_dt:
            continue

        is_auto = AUTOLOG_PREFIX in comment
        parsed.append(
            WorklogEntry(
                issue_key=issue_key,
                worklog_id=worklog_id,
                started=started,
                time_spent_seconds=time_spent_seconds,
                comment=comment,
                is_auto=is_auto,
                branch_name=extract_branch_from_comment(comment) if is_auto else None,
            )
        )

    return parsed


def get_my_worklogs_between(
    my_user_key: str,
    my_username: str,
    start_dt: datetime,
    end_dt: datetime,
) -> List[WorklogEntry]:
    issue_keys = search_issues_with_worklogs_between(start_dt, end_dt)
    if not issue_keys:
        return []

    Log.info("Found {0} issues with your worklogs in selected range".format(len(issue_keys)))
    Log.step("Fetching issue worklogs in parallel")

    results = []
    max_workers = min(MAX_PARALLEL_WORKERS, max(1, len(issue_keys)))

    def fetch_one(issue_key: str) -> Tuple[str, List[WorklogEntry]]:
        raw = get_all_issue_worklogs(issue_key)
        parsed = parse_issue_worklogs_for_user_in_range(
            issue_key=issue_key,
            raw_worklogs=raw,
            my_user_key=my_user_key,
            my_username=my_username,
            start_dt=start_dt,
            end_dt=end_dt,
        )
        return issue_key, parsed

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(fetch_one, issue_key): issue_key for issue_key in issue_keys}
        for future in as_completed(futures):
            fetched_issue_key, parsed = future.result()
            results.extend(parsed)
            if parsed:
                Log.debug("{0}: {1} matching logs".format(fetched_issue_key, len(parsed)))

    results.sort(key=lambda x: (x.started, x.ended, x.issue_key, x.worklog_id))
    return results


def create_worklog(issue_key: str, started_at: datetime, ended_at: datetime, branch: str) -> Dict[str, Any]:
    started_at = ceil_to_minute(started_at)
    ended_at = floor_to_minute(ended_at)

    duration_seconds = int((ended_at - started_at).total_seconds())
    if duration_seconds < MINUTE_SECONDS:
        raise RuntimeError("Refusing to create sub-minute, zero, or negative duration worklog.")

    payload = {
        "started": format_jira_datetime(started_at),
        "timeSpentSeconds": duration_seconds,
        "comment": comment_for_branch(branch),
    }

    response = jira_request(
        "POST",
        "/rest/api/2/issue/{0}/worklog".format(parse.quote(issue_key)),
        body=payload,
    )

    if not isinstance(response, dict):
        raise RuntimeError("Unexpected response from create worklog")
    return response


def delete_worklog(issue_key: str, worklog_id: str) -> None:
    jira_request(
        "DELETE",
        "/rest/api/2/issue/{0}/worklog/{1}".format(parse.quote(issue_key), parse.quote(worklog_id)),
    )


# ---------------------------
# Cache helpers
# ---------------------------

def load_cache(path: Path = CACHE_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
        return raw if isinstance(raw, dict) else {}
    except Exception:
        Log.warn("Cache file is invalid JSON, starting with empty cache")
        return {}


def save_cache(cache: Dict[str, Any], path: Path = CACHE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache, indent=2, sort_keys=True))


def get_day_cache(cache: Dict[str, Any], target_day: date) -> Dict[str, Any]:
    day_key = target_day.isoformat()
    value = cache.get(day_key)
    return value if isinstance(value, dict) else {}


def update_day_cache(cache: Dict[str, Any], target_day: date, latest_event: Optional[CommitEvent]) -> None:
    if latest_event is None:
        return
    normalized_time = ceil_to_minute(latest_event.committed_at)
    cache[target_day.isoformat()] = {
        "last_processed_commit_time": normalized_time.isoformat(),
        "last_processed_commit_hash": latest_event.commit_hash,
    }


def parse_cached_boundary(day_cache: Dict[str, Any], tzinfo) -> Tuple[Optional[datetime], Optional[str]]:
    raw_time = day_cache.get("last_processed_commit_time")
    raw_hash = day_cache.get("last_processed_commit_hash")

    parsed_time = None
    if isinstance(raw_time, str) and raw_time.strip():
        try:
            parsed_time = datetime.fromisoformat(raw_time).astimezone(tzinfo)
        except Exception:
            parsed_time = None

    parsed_hash = raw_hash if isinstance(raw_hash, str) and raw_hash.strip() else None
    return parsed_time, parsed_hash


# ---------------------------
# Planning helpers
# ---------------------------

def merge_segments(segments: List[PlannedSegment]) -> List[PlannedSegment]:
    if not segments:
        return []

    ordered = sorted(segments, key=lambda s: (s.interval.start, s.interval.end, s.issue_key, s.branch))
    merged = [ordered[0]]

    for cur in ordered[1:]:
        prev = merged[-1]
        same_owner = prev.issue_key == cur.issue_key and prev.branch == cur.branch
        touching = cur.interval.start <= prev.interval.end

        if same_owner and touching:
            merged[-1] = PlannedSegment(
                issue_key=prev.issue_key,
                branch=prev.branch,
                interval=Interval(prev.interval.start, max(prev.interval.end, cur.interval.end)),
            )
        else:
            merged.append(cur)
    return merged


def segments_from_logs(logs: List[WorklogEntry]) -> List[PlannedSegment]:
    segments = []
    for log in logs:
        segments.append(
            PlannedSegment(
                issue_key=log.issue_key,
                branch=log.branch_name or log.issue_key,
                interval=log.interval,
            )
        )
    return merge_segments(segments)


def split_segment_by_work_windows(segment: PlannedSegment, day: date, tzinfo) -> List[PlannedSegment]:
    pieces = []
    for iv in split_by_work_windows(segment.interval, day, tzinfo):
        pieces.append(PlannedSegment(issue_key=segment.issue_key, branch=segment.branch, interval=iv))
    return pieces


def build_segments_from_commit_events(
    day: date,
    tzinfo,
    events: List[CommitEvent],
    start_boundary: Optional[datetime] = None,
) -> List[PlannedSegment]:
    if not events:
        return []

    boundary = start_boundary or work_start(day, tzinfo)
    end_of_day = work_end(day, tzinfo)

    ordered = sorted(events, key=lambda x: (x.committed_at, x.commit_hash, x.branch))
    result = []
    previous_point = boundary

    for event in ordered:
        event_time = ceil_to_minute(event.committed_at)
        if event_time < previous_point:
            event_time = previous_point

        raw = PlannedSegment(
            issue_key=event.issue_key,
            branch=event.branch,
            interval=Interval(previous_point, event_time),
        )
        result.extend(split_segment_by_work_windows(raw, day, tzinfo))
        previous_point = event_time

    last_event = ordered[-1]
    tail = PlannedSegment(
        issue_key=last_event.issue_key,
        branch=last_event.branch,
        interval=Interval(previous_point, end_of_day),
    )
    result.extend(split_segment_by_work_windows(tail, day, tzinfo))
    return merge_segments(result)


def subtract_manual_from_segments(segments: List[PlannedSegment], manual_intervals: List[Interval]) -> List[PlannedSegment]:
    if not segments:
        return []

    result = []
    taken = normalize_intervals(manual_intervals)
    for segment in segments:
        remaining = subtract_intervals([segment.interval], taken)
        for iv in remaining:
            snapped = snap_interval_to_full_minutes(iv)
            if snapped is None:
                continue
            result.append(
                PlannedSegment(
                    issue_key=segment.issue_key,
                    branch=segment.branch,
                    interval=snapped,
                )
            )
    return merge_segments(result)


def clip_segments_before_boundary(segments: List[PlannedSegment], boundary: datetime) -> List[PlannedSegment]:
    result = []
    for segment in segments:
        iv = segment.interval
        if iv.end <= boundary:
            result.append(segment)
            continue
        if iv.start < boundary < iv.end:
            clipped = snap_interval_to_full_minutes(Interval(iv.start, boundary))
            if clipped is not None:
                result.append(PlannedSegment(segment.issue_key, segment.branch, clipped))
    return merge_segments(result)


def find_owner_at_time(segments: List[PlannedSegment], point: datetime) -> Optional[PlannedSegment]:
    candidate = None
    for segment in segments:
        if segment.interval.start <= point < segment.interval.end:
            return segment
        if segment.interval.end == point:
            candidate = segment
    return candidate


def existing_log_matches_segment(log: WorklogEntry, segment: PlannedSegment) -> bool:
    return log.issue_key == segment.issue_key and intervals_equal(log.interval, segment.interval)


def reconcile_auto_logs(
    existing_auto_logs: List[WorklogEntry],
    desired_segments: List[PlannedSegment],
) -> Tuple[List[WorklogEntry], List[PlannedSegment]]:
    remaining_logs = list(existing_auto_logs)
    segments_to_create = []

    for segment in desired_segments:
        matched_index = None
        for idx, log in enumerate(remaining_logs):
            if existing_log_matches_segment(log, segment):
                matched_index = idx
                break

        if matched_index is not None:
            remaining_logs.pop(matched_index)
        else:
            segments_to_create.append(segment)

    logs_to_delete = remaining_logs
    return logs_to_delete, segments_to_create


def delete_auto_logs(auto_logs: List[WorklogEntry]) -> None:
    if not auto_logs:
        return

    Log.step("Deleting {0} outdated auto worklog(s)".format(len(auto_logs)))
    for log in sorted(auto_logs, key=lambda x: (x.started, x.issue_key, x.worklog_id)):
        Log.step("Deleting {0}: {1}".format(log.issue_key, fmt_interval(log.interval)))
        delete_worklog(log.issue_key, log.worklog_id)


def create_segments(segments: List[PlannedSegment]) -> int:
    created_total = 0
    for segment in segments:
        Log.step("Creating {0}: {1}".format(segment.issue_key, fmt_interval(segment.interval)))
        create_worklog(
            segment.issue_key,
            segment.interval.start,
            segment.interval.end,
            segment.branch,
        )
        created_total += segment.interval.full_minutes
    return created_total


def prompt_for_issue_key(target_day: date) -> Optional[str]:
    while True:
        try:
            value = input(
                "No commits found for {0}. Enter Jira ticket to log the whole day (blank to skip): ".format(
                    target_day.isoformat()
                )
            ).strip().upper()
        except EOFError:
            return None
        if not value:
            return None
        match = BRANCH_RE.fullmatch(value)
        if match:
            return match.group(1)
        Log.warn("That does not look like a Jira key. Example: TASK-123")


def prompt_for_replacement_issue_key(blocked_issue_key: str, reason: str) -> Optional[str]:
    if not sys.stdin.isatty():
        return None

    Log.warn("{0}".format(reason))

    while True:
        try:
            value = input(
                "Ticket {0} cannot be logged. Enter replacement Jira ticket "
                "(blank to skip/auto-redistribute): ".format(blocked_issue_key)
            ).strip().upper()
        except EOFError:
            return None

        if not value:
            return None

        match = BRANCH_RE.fullmatch(value)
        if not match:
            Log.warn("That does not look like a Jira key. Example: TASK-123")
            continue

        replacement = match.group(1)
        replacement_error = get_issue_loggability_error(replacement)
        if replacement_error is None:
            return replacement

        Log.warn(replacement_error)


def resolve_unloggable_segments(segments: List[PlannedSegment]) -> List[PlannedSegment]:
    if not segments:
        return []

    result: List[PlannedSegment] = []
    loggability_cache: Dict[str, Optional[str]] = {}

    def get_error(issue_key: str) -> Optional[str]:
        if issue_key not in loggability_cache:
            loggability_cache[issue_key] = get_issue_loggability_error(issue_key)
        return loggability_cache[issue_key]

    for index, segment in enumerate(segments):
        current_error = get_error(segment.issue_key)
        if current_error is None:
            result.append(segment)
            continue

        Log.warn(
            "Cannot log {0} for {1}: {2}".format(
                segment.issue_key,
                fmt_interval(segment.interval),
                current_error,
            )
        )

        fallback_issue_key = None

        for prev in reversed(result):
            if get_error(prev.issue_key) is None:
                fallback_issue_key = prev.issue_key
                Log.decision(
                    "Falling back to previous valid ticket {0} for {1}".format(
                        fallback_issue_key,
                        fmt_interval(segment.interval),
                    )
                )
                break

        if fallback_issue_key is None:
            for next_segment in segments[index + 1:]:
                if get_error(next_segment.issue_key) is None:
                    fallback_issue_key = next_segment.issue_key
                    Log.decision(
                        "Falling back to next valid ticket {0} for {1}".format(
                            fallback_issue_key,
                            fmt_interval(segment.interval),
                        )
                    )
                    break

        if fallback_issue_key is None:
            replacement = prompt_for_replacement_issue_key(segment.issue_key, current_error)
            if replacement:
                fallback_issue_key = replacement
                loggability_cache[fallback_issue_key] = None
                Log.decision(
                    "Using user-provided replacement ticket {0} for {1}".format(
                        fallback_issue_key,
                        fmt_interval(segment.interval),
                    )
                )

        if fallback_issue_key is None:
            Log.warn(
                "Skipping interval {0} because no loggable replacement ticket was found.".format(
                    fmt_interval(segment.interval)
                )
            )
            continue

        result.append(
            PlannedSegment(
                issue_key=fallback_issue_key,
                branch=segment.branch,
                interval=segment.interval,
            )
        )

    return merge_segments(result)


def print_commit_timeline(events: List[CommitEvent]) -> None:
    if not events:
        Log.info("No current commit events found")
        return
    Log.step("Commit timeline used for planning")
    for event in events:
        Log.debug(
            "{0} | {1} | {2} | {3}".format(
                fmt_dt(event.committed_at),
                event.issue_key,
                event.branch,
                event.commit_hash[:10],
            )
        )


def print_segments(title: str, segments: List[PlannedSegment]) -> None:
    if not segments:
        Log.info("{0}: empty".format(title))
        return
    Log.step(title)
    for segment in segments:
        Log.debug("{0} ({1}) -> {2}".format(segment.issue_key, segment.branch, fmt_interval(segment.interval)))


# ---------------------------
# CLI helpers
# ---------------------------

def current_week_days(today: date) -> List[date]:
    monday = today - timedelta(days=today.weekday())
    days = []
    current = monday
    while current <= today:
        if is_workday(current):
            days.append(current)
        current += timedelta(days=1)
    return days


def resolve_target_days(args: argparse.Namespace, today: date) -> List[date]:
    if args.week:
        return current_week_days(today)
    return [today]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="autolog",
        description="Auto-log Jira worklogs from git branch activity.",
    )

    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="Run autologging.")
    run_group = run_parser.add_mutually_exclusive_group()
    run_group.add_argument(
        "--today",
        action="store_true",
        help="Reconcile auto logs for today (default).",
    )
    run_group.add_argument(
        "--week",
        action="store_true",
        help="Reconcile auto logs for all workdays of the current week up to today.",
    )

    init_parser = subparsers.add_parser("init", help="Interactive first-time setup.")
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Prompt for all values again even if they already exist.",
    )

    config_parser = subparsers.add_parser("config", help="Inspect local configuration.")
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)
    config_subparsers.add_parser("path", help="Print config file path.")
    config_subparsers.add_parser("show", help="Show current config with token masked.")

    subparsers.add_parser("doctor", help="Check config, git, and Jira connectivity.")

    parser.add_argument(
        "--today",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--week",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    args = parser.parse_args()
    if args.command is None:
        args.command = "run"
    return args


# ---------------------------
# Day runner
# ---------------------------

def plan_with_existing_baseline(
    day: date,
    tzinfo,
    auto_logs: List[WorklogEntry],
    manual_intervals: List[Interval],
    current_events: List[CommitEvent],
    cached_boundary_time: Optional[datetime],
    cached_boundary_hash: Optional[str],
) -> List[PlannedSegment]:
    baseline_segments = segments_from_logs(auto_logs)

    if not current_events:
        Log.decision("No current commits found. Keeping existing auto timeline as baseline.")
        return subtract_manual_from_segments(baseline_segments, manual_intervals)

    if cached_boundary_time is None:
        Log.decision("No cache boundary for this day. Rebuilding from all visible commits.")
        rebuilt = build_segments_from_commit_events(day, tzinfo, current_events)
        return subtract_manual_from_segments(rebuilt, manual_intervals)

    new_events = []
    for event in current_events:
        if event.committed_at < cached_boundary_time:
            continue
        if event.committed_at == cached_boundary_time and cached_boundary_hash and event.commit_hash == cached_boundary_hash:
            continue
        if event.committed_at == cached_boundary_time and cached_boundary_hash and event.commit_hash != cached_boundary_hash:
            new_events.append(event)
            continue
        if event.committed_at > cached_boundary_time:
            new_events.append(event)

    if not new_events:
        Log.decision("No commits after cached boundary. Preserving existing auto timeline.")
        return subtract_manual_from_segments(baseline_segments, manual_intervals)

    Log.decision(
        "Found {0} new commit(s) after cached boundary {1}. Rebuilding only the tail.".format(
            len(new_events),
            fmt_dt(cached_boundary_time),
        )
    )

    head = clip_segments_before_boundary(baseline_segments, cached_boundary_time)
    tail = build_segments_from_commit_events(
        day=day,
        tzinfo=tzinfo,
        events=new_events,
        start_boundary=cached_boundary_time,
    )

    owner_at_boundary = find_owner_at_time(baseline_segments, cached_boundary_time)
    if owner_at_boundary is not None:
        Log.debug(
            "Boundary owner from Tempo baseline: {0} ({1})".format(
                owner_at_boundary.issue_key,
                owner_at_boundary.branch,
            )
        )

    combined = merge_segments(head + tail)
    return subtract_manual_from_segments(combined, manual_intervals)


def process_single_day(
    target_day: date,
    tzinfo,
    my_user_key: str,
    my_username: str,
    cache: Dict[str, Any],
) -> None:
    Log.banner("\n=== {0} ===".format(target_day.isoformat()))

    if not is_workday(target_day):
        Log.warn("{0} is weekend, but logging is allowed".format(target_day.isoformat()))

    day_start = day_dt(target_day, tzinfo, 0, 0)
    day_end = day_dt(target_day, tzinfo, 23, 59).replace(second=59)

    all_logs = get_my_worklogs_between(
        my_user_key=my_user_key,
        my_username=my_username,
        start_dt=day_start,
        end_dt=day_end,
    )

    manual_logs = [log for log in all_logs if not log.is_auto]
    auto_logs = [log for log in all_logs if log.is_auto]

    manual_intervals = normalize_intervals(intervals_from_logs(manual_logs))
    auto_intervals = normalize_intervals(intervals_from_logs(auto_logs))

    Log.info("Manual logged: {0} min".format(total_display_minutes(manual_intervals)))
    Log.info("Existing auto logged: {0} min".format(total_display_minutes(auto_intervals)))

    current_events = collect_commit_events_for_day(target_day, tzinfo)
    print_commit_timeline(current_events)

    day_cache = get_day_cache(cache, target_day)
    cached_boundary_time, cached_boundary_hash = parse_cached_boundary(day_cache, tzinfo)
    if cached_boundary_time is not None:
        Log.info(
            "Cached last processed commit: {0}{1}".format(
                cached_boundary_time.isoformat(),
                " ({0})".format(cached_boundary_hash[:10]) if cached_boundary_hash else "",
            )
        )
    else:
        Log.info("No cache boundary stored for this day yet")

    desired_segments = []

    if current_events:
        if auto_logs:
            desired_segments = plan_with_existing_baseline(
                day=target_day,
                tzinfo=tzinfo,
                auto_logs=auto_logs,
                manual_intervals=manual_intervals,
                current_events=current_events,
                cached_boundary_time=cached_boundary_time,
                cached_boundary_hash=cached_boundary_hash,
            )
        else:
            Log.decision("No existing auto logs. Building fresh timeline from current commits.")
            desired_segments = subtract_manual_from_segments(
                build_segments_from_commit_events(target_day, tzinfo, current_events),
                manual_intervals,
            )
    else:
        if auto_logs:
            Log.decision("No commits today, but existing auto logs are present. Keeping them.")
            desired_segments = subtract_manual_from_segments(segments_from_logs(auto_logs), manual_intervals)
        else:
            Log.decision("No commits and no auto logs for this day.")
            issue_key = prompt_for_issue_key(target_day)
            if issue_key:
                error_message = get_issue_loggability_error(issue_key)
                if error_message is not None:
                    replacement = prompt_for_replacement_issue_key(issue_key, error_message)
                    if replacement is None:
                        Log.warn("Skipped because no loggable Jira key was provided.")
                        return
                    issue_key = replacement

                full_day = [
                    PlannedSegment(issue_key=issue_key, branch=issue_key, interval=window)
                    for window in work_windows(target_day, tzinfo)
                ]
                desired_segments = subtract_manual_from_segments(full_day, manual_intervals)
            else:
                Log.warn("Skipped because no Jira key was entered.")
                return

    desired_segments = merge_segments(desired_segments)
    desired_segments = resolve_unloggable_segments(desired_segments)
    desired_segments = merge_segments(desired_segments)

    if not desired_segments:
        Log.warn("No loggable segments remain for {0}".format(target_day.isoformat()))
        return

    print_segments("Desired auto timeline", desired_segments)

    logs_to_delete, segments_to_create = reconcile_auto_logs(auto_logs, desired_segments)

    if not logs_to_delete and not segments_to_create:
        Log.ok("No changes needed for {0}".format(target_day.isoformat()))
    else:
        delete_auto_logs(logs_to_delete)
        created_total = create_segments(segments_to_create)
        Log.ok(
            "Done for {0}. Deleted {1} outdated auto log(s), created {2} minute(s).".format(
                target_day.isoformat(),
                len(logs_to_delete),
                created_total,
            )
        )

    latest_event = current_events[-1] if current_events else None
    update_day_cache(cache, target_day, latest_event)
    if latest_event is not None:
        Log.info(
            "Updated cache boundary to {0} ({1})".format(
                ceil_to_minute(latest_event.committed_at).isoformat(),
                latest_event.commit_hash[:10],
            )
        )


# ---------------------------
# Main
# ---------------------------

def main() -> None:
    try:
        args = parse_args()
        load_env_file()

        if args.command == "init":
            if getattr(args, "force", False):
                prompt_for_config(rewrite_all=True)
            else:
                run_init()
            return

        if args.command == "config":
            if args.config_command == "path":
                print_config_path()
                return
            if args.config_command == "show":
                print_config_show()
                return

        if args.command == "doctor":
            run_doctor()
            return

        ensure_required_config()

        now = local_now()
        today = now.date()
        tzinfo = now.tzinfo

        Log.banner("\nJira Tempo Autolog")
        Log.step("Starting autolog")

        myself = get_myself()
        my_user_key = myself.get("key")
        my_username = myself.get("name")

        if not isinstance(my_user_key, str) or not my_user_key:
            raise RuntimeError("Could not determine Jira user key from /myself")
        if not isinstance(my_username, str) or not my_username:
            raise RuntimeError("Could not determine Jira username from /myself")

        Log.ok("Authenticated as {0}".format(my_username))

        target_days = resolve_target_days(args, today)
        cache = load_cache()

        if args.week:
            Log.info("Mode: current week")
        else:
            Log.info("Mode: today")

        Log.info("Target days: {0}".format(", ".join([d.isoformat() for d in target_days])))

        for target_day in target_days:
            process_single_day(
                target_day=target_day,
                tzinfo=tzinfo,
                my_user_key=my_user_key,
                my_username=my_username,
                cache=cache,
            )

        save_cache(cache)
        Log.ok("All done.")

    except KeyboardInterrupt:
        fail("Interrupted by user")
    except Exception as e:
        fail(str(e))


if __name__ == "__main__":
    main()