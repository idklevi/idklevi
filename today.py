"""Build the profile SVGs from GitHub data without replacing good output on failure."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests


ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "dark_mode.svg"
LIGHT = ROOT / "light_mode.svg"
CACHE_DIR = ROOT / "cache"
API = "https://api.github.com/graphql"
TIMEOUT = (5, 30)
MAX_EXECUTION_SECONDS = 480
HISTORY_PAGE_SIZE = 100
MAX_HISTORY_PAGES = 1000
CACHE_SCHEMA_VERSION = 2
INDIA = ZoneInfo("Asia/Kolkata")
SVG = "{http://www.w3.org/2000/svg}"

GRAPHQL_QUERIES = {
    "viewer": "query{viewer{login id createdAt followers{totalCount}}}",
    "repositories": (
        "query($login:String!,$cursor:String){user(login:$login){repositories("
        "first:100,after:$cursor,ownerAffiliations:[OWNER,COLLABORATOR,ORGANIZATION_MEMBER]){"
        "nodes{id nameWithOwner owner{login} isArchived stargazerCount "
        "defaultBranchRef{name target{... on Commit{oid}}}} "
        "pageInfo{hasNextPage endCursor}}}}"
    ),
    "diagnostic_history": (
        "query($owner:String!,$name:String!,$head:GitObjectID!,$author:CommitAuthor!) "
        "{ repository(owner:$owner,name:$name) { object(oid:$head) { ... on Commit { "
        "history(first:1,author:$author) { edges { node { oid } } "
        "pageInfo { hasNextPage } } } } } }"
    ),
    "repository_history": (
        "query($owner:String!,$name:String!,$head:GitObjectID!,$author:CommitAuthor!,"
        "$cursor:String,$pageSize:Int!) { repository(owner:$owner,name:$name) { "
        "object(oid:$head) { ... on Commit { history(first:$pageSize,after:$cursor,"
        "author:$author) { edges { node { oid additions deletions } } "
        "pageInfo { hasNextPage endCursor } } } } } }"
    ),
}


class GitHubRequestError(RuntimeError):
    pass


class GitHubTimeout(GitHubRequestError):
    pass


class GitHubPermissionError(GitHubRequestError):
    pass


class ExecutionDeadlineExceeded(GitHubTimeout):
    pass


def progress(message: str) -> None:
    print(message, flush=True)


def repository_label(repo: dict) -> str:
    if os.environ.get("PROFILE_README_CI") == "1":
        return hashlib.sha256(str(repo.get("id", "unknown")).encode()).hexdigest()[:12]
    return repo.get("nameWithOwner", "unknown repository")


def age_text(today: dt.date | None = None) -> str:
    today = today or dt.datetime.now(INDIA).date()
    born = dt.date(2005, 9, 17)
    years = today.year - born.year
    months = today.month - born.month
    days = today.day - born.day
    if days < 0:
        previous_month = today.replace(day=1) - dt.timedelta(days=1)
        days += previous_month.day
        months -= 1
    if months < 0:
        months += 12
        years -= 1
    birthday = " 🎂" if (today.month, today.day) == (9, 17) else ""
    return (f"{years} year{'s' if years != 1 else ''}, "
            f"{months} month{'s' if months != 1 else ''}, "
            f"{days} day{'s' if days != 1 else ''}{birthday}")


class GitHub:
    def __init__(self, token: str, login: str, session=None, sleep=time.sleep,
                 deadline_seconds: float = MAX_EXECUTION_SECONDS, verbose: bool = False):
        if not token:
            raise RuntimeError("ACCESS_TOKEN is required; existing SVGs were preserved")
        if not login:
            raise RuntimeError("USER_NAME is required; existing SVGs were preserved")
        self.login = login
        self.session = session or requests.Session()
        self.sleep = sleep
        self.started = time.monotonic()
        self.deadline = self.started + deadline_seconds
        self.verbose = verbose
        self.request_count = 0
        self.rate_remaining = "unknown"
        self.headers = {"Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json"}

    def query(self, query: str, variables: dict) -> dict:
        last_error = None
        terminal_error = None
        for attempt in range(3):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise ExecutionDeadlineExceeded("GitHub execution deadline reached")
            connect_timeout = min(TIMEOUT[0], remaining / 2)
            read_timeout = min(TIMEOUT[1], max(0.001, remaining - connect_timeout))
            request_timeout = (connect_timeout, read_timeout)
            started = time.monotonic()
            try:
                if self.verbose:
                    progress(f"GraphQL request attempt {attempt + 1}/3 ({len(query)} query characters)")
                response = self.session.post(API, json={"query": query, "variables": variables},
                                             headers=self.headers, timeout=request_timeout)
                elapsed = time.monotonic() - started
                self.request_count += 1
                self.rate_remaining = response.headers.get("X-RateLimit-Remaining", "unknown")
                progress(f"API response {self.request_count}: {elapsed:.2f}s; rate remaining "
                         f"{self.rate_remaining}; elapsed {time.monotonic() - self.started:.1f}s")
                if response.status_code == 401:
                    raise GitHubPermissionError("GitHub rejected request with HTTP 401")
                if response.status_code in (403, 429):
                    try:
                        detail = str(response.json()).lower()
                    except (ValueError, TypeError):
                        detail = ""
                    limited = (response.status_code == 429
                               or response.headers.get("X-RateLimit-Remaining") == "0"
                               or "rate limit" in detail or "abuse detection" in detail)
                    if limited:
                        retry_after = response.headers.get("Retry-After")
                        reset_at = response.headers.get("X-RateLimit-Reset")
                        wait = max(1, int(retry_after)) if retry_after else max(
                            1, int(reset_at) - int(time.time())) if reset_at else 1
                        last_error = GitHubRequestError(f"GitHub rate limit; retry after {wait}s")
                        if attempt < 2:
                            remaining = self.deadline - time.monotonic()
                            if remaining <= 0:
                                raise ExecutionDeadlineExceeded("GitHub execution deadline reached")
                            if wait >= remaining:
                                raise ExecutionDeadlineExceeded("GitHub rate-limit wait exceeds execution deadline")
                            progress(f"Rate limited; waiting {wait:.1f}s")
                            self.sleep(wait)
                            continue
                        break
                    if response.status_code in (400, 401, 403, 404, 422):
                        raise GitHubPermissionError(
                            f"GitHub rejected request with HTTP {response.status_code}")
                response.raise_for_status()
                payload = response.json()
                if payload.get("errors"):
                    messages = "; ".join(str(error.get("message", "unknown error"))
                                           for error in payload["errors"])
                    lowered = messages.lower()
                    if any(term in lowered for term in ("not authorized", "permission", "resource not accessible",
                                                         "bad credentials", "requires authentication")):
                        raise GitHubPermissionError("GitHub permission error: " + messages)
                    if "rate limit" in lowered:
                        last_error = GitHubRequestError("GitHub GraphQL rate limit")
                        if attempt < 2:
                            retry_after = response.headers.get("Retry-After")
                            reset_at = response.headers.get("X-RateLimit-Reset")
                            wait = max(1, int(retry_after)) if retry_after else max(
                                1, int(reset_at) - int(time.time())) if reset_at else 2 ** attempt
                            remaining = self.deadline - time.monotonic()
                            if wait >= remaining:
                                raise ExecutionDeadlineExceeded("GitHub rate-limit wait exceeds execution deadline")
                            progress(f"Rate limited; waiting {wait:.1f}s")
                            self.sleep(wait)
                            continue
                        break
                    terminal_error = GitHubRequestError("GitHub GraphQL error: " + messages)
                    break
                if not isinstance(payload.get("data"), dict):
                    raise GitHubRequestError("GitHub returned no GraphQL data")
                return payload["data"]
            except (GitHubPermissionError, GitHubRequestError):
                raise
            except requests.Timeout as exc:
                last_error = exc
                if attempt < 2:
                    progress(f"Request timed out; retry {attempt + 1}/2")
                    self.sleep(min(2 ** attempt, max(0, self.deadline - time.monotonic())))
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt < 2:
                    progress(f"Request failed; retry {attempt + 1}/2 ({type(exc).__name__})")
                    self.sleep(min(2 ** attempt, max(0, self.deadline - time.monotonic())))
        if isinstance(last_error, requests.Timeout):
            raise GitHubTimeout("GitHub request timed out after bounded retries") from last_error
        if terminal_error is not None:
            raise terminal_error
        if isinstance(last_error, requests.RequestException):
            response = getattr(last_error, "response", None)
            if response is not None and response.status_code in (400, 401, 403, 404, 422):
                raise GitHubPermissionError(f"GitHub rejected request with HTTP {response.status_code}") from last_error
            if response is not None and response.status_code in (500, 502, 503, 504):
                raise GitHubTimeout(f"GitHub server returned HTTP {response.status_code} after retries") from last_error
        raise GitHubRequestError(f"GitHub request failed after retries: {last_error}") from last_error

    def profile(self) -> dict:
        try:
            data = self.query(GRAPHQL_QUERIES["viewer"], {})
        except GitHubRequestError as exc:
            progress(f"Authentication: FAILED ({type(exc).__name__})")
            raise
        user = data.get("viewer")
        if not user:
            progress("Authentication: FAILED; GitHub returned no viewer")
            raise GitHubPermissionError("GitHub did not return authenticated viewer")
        if user.get("login", "").casefold() != self.login.casefold():
            progress("Authentication: FAILED; configured login does not match token identity")
            raise GitHubPermissionError("Authenticated GitHub account does not match USER_NAME")
        progress(f"Authentication: OK as {self.login}; rate remaining {self.rate_remaining}; "
                 f"elapsed {time.monotonic() - self.started:.1f}s")
        return user

    def repositories(self) -> list[dict]:
        repos, cursor, seen = [], None, set()
        while True:
            data = self.query(GRAPHQL_QUERIES["repositories"], {"login": self.login, "cursor": cursor})
            connection = (data.get("user") or {}).get("repositories")
            if connection is None:
                raise GitHubRequestError("GitHub returned no repository data")
            repos.extend(connection.get("nodes") or [])
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                progress(f"Repositories discovered: {len(repos)}; elapsed "
                         f"{time.monotonic() - self.started:.1f}s")
                return repos
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                raise GitHubRequestError("Invalid or repeated repository cursor")
            seen.add(cursor)

    def diagnostic_history(self, repo: dict, user_id: str) -> None:
        owner, name = repo["nameWithOwner"].split("/", 1)
        head = repo["defaultBranchRef"]["target"]["oid"]
        data = self.query(GRAPHQL_QUERIES["diagnostic_history"], {"owner": owner, "name": name, "head": head,
                                  "author": {"id": user_id}})
        repository = data.get("repository")
        if not repository:
            raise GitHubRequestError(f"Diagnostic repository query failed for {repo['nameWithOwner']}")
        history = ((repository.get("object") or {}).get("history"))
        progress(f"Diagnostic history query: OK for {repository_label(repo)}; authored commits found "
                 f"{len((history or {}).get('edges') or [])}")

    def repo_history(self, repo: dict, user_id: str, entry: dict, persist) -> dict[str, list[int]]:
        branch = repo.get("defaultBranchRef")
        if not branch or not (branch.get("target") or {}).get("oid"):
            entry.update({"head": None, "commits": {}, "order": [], "pending": None})
            persist()
            return {}
        owner, name = repo["nameWithOwner"].split("/", 1)
        pending = entry.get("pending")
        candidate = (pending or {}).get("head") or branch["target"]["oid"]
        if not pending or pending.get("head") != candidate:
            old_order, old_commits = entry.get("order") or [], entry.get("commits") or {}
            pending = {"head": candidate, "mode": "full",
                       "base_order": old_order, "base_commits": old_commits,
                       "order": [], "commits": {}, "cursor": None, "seen": [],
                       "page_size": HISTORY_PAGE_SIZE, "pages": 0}
            entry["pending"] = pending
            persist()
        cursors = set(pending.get("seen") or [])
        while True:
            cursor = pending.get("cursor")
            if cursor is not None and cursor in cursors:
                raise GitHubRequestError(f"Repeated history cursor for {repository_label(repo)}")
            variables = {"owner": owner, "name": name, "head": candidate,
                         "author": {"id": user_id},
                         "cursor": cursor, "pageSize": pending["page_size"]}
            if pending.get("pages", 0) >= MAX_HISTORY_PAGES:
                progress(f"{repository_label(repo)}: page budget reached; checkpoint saved for next run")
                persist()
                return pending["commits"]
            try:
                data = self.query(GRAPHQL_QUERIES["repository_history"], variables)
            except GitHubTimeout:
                if pending["page_size"] <= 10:
                    raise
                pending["page_size"] = max(10, pending["page_size"] // 2)
                progress(f"{repository_label(repo)}: reducing history page size to {pending['page_size']}")
                persist()
                continue
            if cursor is not None:
                cursors.add(cursor)
            repo_data = data.get("repository")
            history = ((repo_data or {}).get("object") or {}).get("history")
            if history is None:
                if not repo_data:
                    raise GitHubPermissionError(f"Repository is unavailable: {repository_label(repo)}")
                raise GitHubRequestError(f"Pinned commit is unavailable for {repository_label(repo)}")
            pending["pages"] = pending.get("pages", 0) + 1
            for edge in history.get("edges") or []:
                node = edge.get("node") or {}
                commit_key = hashlib.sha256(node["oid"].encode()).hexdigest()
                if commit_key in pending["commits"]:
                    continue
                if node.get("additions") is None or node.get("deletions") is None:
                    raise GitHubRequestError(f"GitHub returned incomplete commit stats for {repository_label(repo)}")
                pending["commits"][commit_key] = [int(node["additions"]), int(node["deletions"])]
                pending["order"].append(commit_key)
            progress(f"{repository_label(repo)}: history pages fetched {pending['pages']}; "
                     f"authored commits discovered {len(pending['order'])}; "
                     f"elapsed {time.monotonic() - self.started:.1f}s")
            page = history["pageInfo"]
            if not page["hasNextPage"]:
                entry.update({"head": candidate, "commits": pending["commits"],
                              "order": pending["order"], "pending": None})
                persist()
                progress(f"{repository_label(repo)}: history complete; "
                         f"{len(pending['order'])} authored commits")
                return entry["commits"]
            end_cursor = page["endCursor"]
            if not end_cursor or end_cursor == cursor or end_cursor in cursors:
                raise GitHubRequestError(f"Invalid or repeated history cursor for {repository_label(repo)}")
            pending["seen"] = list(cursors)
            pending["cursor"] = end_cursor
            entry["pending"] = pending
            persist()


def cache_path(login: str) -> Path:
    if os.environ.get("PROFILE_README_CI") == "1":
        return Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "profile-readme-cache" / "history.json"
    local_cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return local_cache / "profile-readme" / (hashlib.sha256(login.encode()).hexdigest() + ".json")


def read_cache(path: Path) -> dict:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(result, dict) or result.get("schema_version") != CACHE_SCHEMA_VERSION:
            return {}
        entries = result.get("repositories")
        if not isinstance(entries, dict):
            return {}
        valid = {}
        for repo_id, value in entries.items():
            if not isinstance(value, dict) or not isinstance(value.get("commits"), dict):
                continue
            commits = value["commits"]
            order = value.get("order")
            if not isinstance(order, list) or set(order) != set(commits):
                continue
            if any(not isinstance(stats, list) or len(stats) != 2
                   or any(not isinstance(number, int) or number < 0 for number in stats)
                   for stats in commits.values()):
                continue
            pending = value.get("pending")
            if pending:
                if (not isinstance(pending, dict) or not pending.get("head")
                        or not isinstance(pending.get("commits"), dict)
                        or not isinstance(pending.get("order"), list)
                        or set(pending["order"]) != set(pending["commits"])
                        or not isinstance(pending.get("cursor"), (str, type(None)))
                        or not isinstance(pending.get("pages"), int)
                        or not isinstance(pending.get("page_size"), int)):
                    continue
                if any(not isinstance(stats, list) or len(stats) != 2
                       or any(not isinstance(number, int) or number < 0 for number in stats)
                       for stats in pending["commits"].values()):
                    continue
            valid[str(repo_id)] = value
        return valid
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_cache(path: Path, repositories: dict) -> None:
    atomic_write(path, json.dumps({"schema_version": CACHE_SCHEMA_VERSION,
                                   "repositories": repositories},
                                  sort_keys=True, indent=2) + "\n")


def metrics_from_github(api: GitHub, today: dt.date | None = None) -> dict:
    user = api.profile()
    repos = api.repositories()
    cache_file = cache_path(api.login)
    cache = read_cache(cache_file)
    updated = dict(cache)
    active_repo_ids = set()
    owned_count = stars = 0
    for index, repo in enumerate(repos, start=1):
        if time.monotonic() >= api.deadline:
            raise ExecutionDeadlineExceeded("GitHub execution deadline reached")
            if not repo:
                raise GitHubRequestError("GitHub returned a null repository entry")
        label = repository_label(repo)
        repo_id = hashlib.sha256(str(repo["id"]).encode()).hexdigest()
        active_repo_ids.add(repo_id)
        branch_ref = repo.get("defaultBranchRef")
        if branch_ref is not None:
            oid = ((branch_ref.get("target") or {}).get("oid"))
            if not oid:
                raise GitHubRequestError(f"GitHub returned no default branch head for {repo['nameWithOwner']}")
            head = hashlib.sha256(oid.encode()).hexdigest()
        else:
            head = None
        existing = cache.get(repo_id, {})
        entry = dict(existing)
        updated[repo_id] = entry
        percentage = index * 100 / max(1, len(repos))
        if head is None:
            state = "hit" if "head" in entry and not entry.get("pending") else "miss"
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; empty repository; cache {state}")
            commit_stats = {}
            entry.update({"head": None, "commits": {}, "order": [], "pending": None})
        elif repo.get("isArchived"):
            commit_stats = existing.get("commits", {})
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; archived repository; cached history retained")
            if not entry:
                entry.update({"head": head, "commits": {}, "order": [], "branch": repo["defaultBranchRef"].get("name")})
        elif ("head" in entry and entry.get("head") == head and not entry.get("pending")
              and entry.get("branch") == repo["defaultBranchRef"].get("name")):
            commit_stats = existing.get("commits", {})
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; cache hit; {len(commit_stats)} authored commits; "
                     f"elapsed {time.monotonic() - api.started:.1f}s")
        else:
            pending_head = (entry.get("pending") or {}).get("head")
            state = "resume" if pending_head == repo["defaultBranchRef"]["target"]["oid"] else "miss"
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; cache {state}; elapsed {time.monotonic() - api.started:.1f}s")

            def persist() -> None:
                snapshot = {key: dict(value) for key, value in updated.items()}
                snapshot[repo_id] = entry
                write_cache(cache_file, snapshot)

            commit_stats = api.repo_history(repo, user["id"], entry, persist)
        # Publish only histories that reached a final page.
        if entry.get("pending"):
            commit_stats = {}
        else:
            entry.update({"head": head, "commits": commit_stats})
            if branch_ref is not None:
                entry["branch"] = branch_ref.get("name")
        updated[repo_id] = entry
        owner_login = (repo.get("owner") or {}).get("login")
        if not isinstance(owner_login, str):
            raise GitHubRequestError(f"GitHub returned no owner login for {repo['nameWithOwner']}")
        if owner_login.casefold() == user["login"].casefold():
            owned_count += 1
            if repo.get("stargazerCount") is None:
                raise GitHubRequestError("GitHub returned no repository star count")
            stars += int(repo["stargazerCount"])
    unique_commits = {}
    contributed_repo_ids = set()
    # Repositories absent from authenticated discovery may be deleted or inaccessible.
    # Remove them from current aggregate metrics and cache.
    for repo_id in list(updated):
        if repo_id not in active_repo_ids:
            del updated[repo_id]
    for repo_id, cached_repo in updated.items():
        if cached_repo.get("commits"):
            contributed_repo_ids.add(repo_id)
    # Deduplicate commits that also appear in repository forks.
    for cached_repo in updated.values():
        unique_commits.update(cached_repo.get("commits", {}))
    added = sum(stats[0] for stats in unique_commits.values())
    deleted = sum(stats[1] for stats in unique_commits.values())
    write_cache(cache_file, updated)
    return {"age_data": age_text(today), "repo_data": owned_count,
            "contrib_data": len(contributed_repo_ids), "commit_data": len(unique_commits),
            "star_data": stars, "follower_data": int(user["followers"]["totalCount"]),
            "loc_add": added, "loc_del": deleted, "loc_data": added - deleted}


def diagnose(api: GitHub) -> None:
    user = api.profile()
    repos = api.repositories()
    candidate = next((repo for repo in repos if repo and repo.get("defaultBranchRef")), None)
    if candidate is None:
        progress("Diagnostic stopped: no non-empty repository is available for a history query")
        return
    api.diagnostic_history(candidate, user["id"])
    progress(f"Diagnostic complete; elapsed {time.monotonic() - api.started:.1f}s")


def replace_text(root: ET.Element, element_id: str, value: str) -> None:
    element = root.find(f".//*[@id='{element_id}']")
    if element is None:
        raise ValueError(f"Required SVG element missing: {element_id}")
    element.text = value


def align_value(root: ET.Element, element_id: str, boundary: float) -> None:
    node = root.find(f".//*[@id='{element_id}']")
    if node is None:
        raise ValueError(f"Required SVG element missing: {element_id}")
    node.set("text-anchor", "end")
    node.set("x", f"{boundary:g}")


def render_svg(template: str, metrics: dict, theme: str) -> str:
    root = ET.fromstring(template)
    # Required fields must all exist; never silently produce partial statistics.
    fields = ("age_data", "repo_data", "contrib_data", "commit_data", "star_data",
              "follower_data", "loc_data", "loc_add", "loc_del")
    for key in fields:
        value = metrics[key]
        rendered = f"{value:,}" if isinstance(value, int) else str(value)
        value_node = root.find(f".//*[@id='{key}']")
        if value_node is None:
            raise ValueError(f"Required SVG element missing: {key}")
        replace_text(root, key, rendered)
    if root.find(f".//*[@id='loc_del_dots']") is None:
        raise ValueError("Required SVG element missing: loc_del_dots")
    replace_text(root, "loc_del_dots", " ")

    right = 1345
    advance = 9.6
    align_value(root, "age_data", right)
    for value_id in ("os_value", "host_value", "kernel_value", "programming_value", "real_value",
                     "build_value", "explore_value", "email_value", "linkedin_value", "discord_value",
                     "star_data", "follower_data"):
        if root.find(f".//*[@id='{value_id}']") is not None:
            align_value(root, value_id, right)

    # Fit separator dots using the complete row's fixed rendered text.
    rows = (("os_dots", "os_value"), ("uptime_dots", "age_data"),
            ("host_dots", "host_value"), ("kernel_dots", "kernel_value"),
            ("programming_dots", "programming_value"), ("real_dots", "real_value"),
            ("build_dots", "build_value"), ("explore_dots", "explore_value"),
            ("email_dots", "email_value"), ("linkedin_dots", "linkedin_value"),
            ("discord_dots", "discord_value"), ("star_data_dots", "star_data"),
            ("follower_data_dots", "follower_data"))
    minimum_width = right
    for dots_id, value_id in rows:
        dots = root.find(f".//*[@id='{dots_id}']")
        value = root.find(f".//*[@id='{value_id}']")
        if dots is None or value is None:
            continue
        owner = next(parent for parent in root.iter() if dots in list(parent))
        siblings = list(owner)
        dot_index, value_index = siblings.index(dots), siblings.index(value)
        row_start = max((i for i, node in enumerate(siblings[:dot_index]) if node.get("x") is not None), default=-1)
        prefix = ((owner.text or "") if row_start < 0 else "") + "".join(
            (s.text or "") + (s.tail or "") for s in siblings[row_start + 1:dot_index])
        suffix = "".join((s.text or "") + (s.tail or "") for s in siblings[dot_index + 1:value_index])
        minimum_width = max(minimum_width, 390 + (len(prefix) + len(suffix) + len(value.text or "") + 1) * advance)
    loc_dots = root.find(".//*[@id='loc_data_dots']")
    loc_row = next(text for text in root.findall(f"{SVG}text")
                   if any(node.get("id") == "loc_data_dots" for node in text.iter()))
    children = list(loc_row)
    loc_dot_index = children.index(loc_dots)
    close = root.find(".//*[@id='loc_close']")
    row_start = max((i for i, node in enumerate(children[:loc_dot_index]) if node.get("x") is not None), default=-1)
    loc_prefix = ((loc_row.text or "") if row_start < 0 else "") + "".join(
        (node.text or "") + (node.tail or "") for node in children[row_start + 1:loc_dot_index])
    loc_suffix = "".join((node.text or "") + (node.tail or "")
                          for node in children[loc_dot_index + 1:] if node is not close)
    close_length = len(close.text or "") if close is not None else 0
    minimum_width = max(minimum_width, 390 + (len(loc_prefix) + len(loc_suffix) + close_length + 1) * advance)
    right = max(right, math.ceil(minimum_width))
    for dots_id, value_id in rows:
        dots = root.find(f".//*[@id='{dots_id}']")
        value = root.find(f".//*[@id='{value_id}']")
        if dots is None or value is None:
            continue
        owner = next(parent for parent in root.iter() if dots in list(parent))
        siblings = list(owner)
        dot_index = siblings.index(dots)
        value_index = siblings.index(value)
        row_start = max((i for i, node in enumerate(siblings[:dot_index]) if node.get("x") is not None), default=-1)
        prefix = ((owner.text or "") if row_start < 0 else "") + "".join(
            (s.text or "") + (s.tail or "") for s in siblings[row_start + 1:dot_index])
        suffix = "".join((s.text or "") + (s.tail or "") for s in siblings[dot_index + 1:value_index])
        dots.text = "." * max(1, int((right - 390) / advance - len(prefix) - len(suffix)
                                     - len(value.text or "")))

    # Stretch each section rule to the same panel boundary.
    for separator_id, title in (("profile_separator", "idklevi "),
                                ("contact_separator", "- Contact "),
                                ("stats_separator", "- GitHub Stats ")):
        separator = root.find(f".//*[@id='{separator_id}']")
        if separator is not None:
            separator.text = "-" * max(1, int(round((right - 390) / advance)) - len(title))
            if separator.tail and separator.tail.startswith(" "):
                separator.tail = separator.tail[1:]

    # Reserve final edge for closing parenthesis and fit all dynamic LOC punctuation before it.
    if close is not None:
        close.set("x", str(right))
        close.set("text-anchor", "end")
    loc_dots.text = "." * max(1, int((right - 390) / advance - len(loc_prefix) - len(loc_suffix)
                                     - close_length))

    # Keep common panel edge inside rounded background with responsive SVG scaling.
    width = right + 35
    root.set("viewBox", f"0 0 {width:.0f} 530")
    root.set("width", f"{width:.0f}px")
    root.set("height", "530px")
    root.set("preserveAspectRatio", "xMinYMin meet")
    root.set("font-family", "'Courier New', Consolas, 'Liberation Mono', monospace")
    root.set("font-size", "16px")
    for text in root.findall(f"{SVG}text"):
        text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    background = root.find(f"{SVG}rect")
    if background is None:
        raise ValueError("Required SVG rounded background is missing")
    background.set("width", f"{width:.0f}px")
    palette = ({"#161b22": "#f6f8fa", "#c9d1d9": "#24292f", "#ffa657": "#953800",
                "#a5d6ff": "#0a3069", "#3fb950": "#1a7f37", "#f85149": "#cf222e",
                "#616e7f": "#57606a"} if theme == "light" else {})
    for node in root.iter():
        fill = node.get("fill")
        if fill in palette:
            node.set("fill", palette[fill])
        if node.text:
            for dark, light in palette.items():
                node.text = node.text.replace(dark, light)
    ET.register_namespace("", SVG[1:-1])
    output = ET.tostring(root, encoding="unicode", xml_declaration=True)
    ET.fromstring(output)
    return output + "\n"


def existing_metrics() -> dict:
    root = ET.parse(TEMPLATE).getroot()
    values = {}
    for key in ("age_data", "repo_data", "contrib_data", "commit_data", "star_data",
                "follower_data", "loc_data", "loc_add", "loc_del"):
        node = root.find(f".//*[@id='{key}']")
        if node is None or node.text is None:
            raise ValueError(f"Required SVG element missing: {key}")
        raw = node.text.strip()
        values[key] = raw if key == "age_data" else int(raw.replace(",", ""))
    return values


def canonical_templates() -> tuple[str, str]:
    dark = TEMPLATE.read_text(encoding="utf-8")
    dark = dark.replace("Windows 11, Android 16, Arch Linux", "macOS, Android 16, Arch Linux")
    root = ET.fromstring(dark)
    palette = {"#161b22": "#f6f8fa", "#c9d1d9": "#24292f", "#ffa657": "#953800",
               "#a5d6ff": "#0a3069", "#3fb950": "#1a7f37", "#f85149": "#cf222e",
               "#616e7f": "#57606a"}
    for node in root.iter():
        if node.get("fill") in palette:
            node.set("fill", palette[node.get("fill")])
        if node.text:
            for dark_color, light_color in palette.items():
                node.text = node.text.replace(dark_color, light_color)
    light = ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"
    return dark, light


def template_with_metrics(metrics: dict, theme: str) -> str:
    dark, _ = canonical_templates()
    rendered = render_svg(dark, metrics, "dark")
    if theme == "dark":
        return rendered
    root = ET.fromstring(rendered)
    palette = {"#161b22": "#f6f8fa", "#c9d1d9": "#24292f", "#ffa657": "#953800",
               "#a5d6ff": "#0a3069", "#3fb950": "#1a7f37", "#f85149": "#cf222e",
               "#616e7f": "#57606a"}
    for node in root.iter():
        if node.get("fill") in palette:
            node.set("fill", palette[node.get("fill")])
        if node.text:
            for dark_color, light_color in palette.items():
                node.text = node.text.replace(dark_color, light_color)
    ET.register_namespace("", SVG[1:-1])
    result = ET.tostring(root, encoding="unicode", xml_declaration=True)
    ET.fromstring(result)
    return result + "\n"


def generate(metrics: dict) -> None:
    outputs = {ROOT / "dark_mode.svg": template_with_metrics(metrics, "dark"),
               LIGHT: template_with_metrics(metrics, "light")}
    # Validate both complete files before touching either last-known-good SVG.
    for content in outputs.values():
        ET.fromstring(content)
    temporaries = {}
    originals = {path: path.read_bytes() if path.exists() else None for path in outputs}
    replaced = []
    try:
        for path, content in outputs.items():
            fd, name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(content)
            temporaries[path] = name
        for path, name in temporaries.items():
            os.replace(name, path)
            replaced.append(path)
    except OSError:
        for path in replaced:
            original = originals[path]
            if original is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, original.decode("utf-8"))
        raise
    finally:
        for name in temporaries.values():
            if os.path.exists(name):
                os.unlink(name)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true",
                        help="render current checked-in stats without GitHub credentials")
    parser.add_argument("--diagnose", action="store_true",
                        help="check authentication, repository discovery, and one authored history item")
    parser.add_argument("--verbose", action="store_true",
                        help="print each GraphQL request attempt")
    args = parser.parse_args()
    started = time.monotonic()
    try:
        if args.preview:
            progress("Preview mode: loading last-known-good statistics; network disabled")
            metrics = existing_metrics()
            metrics["age_data"] = age_text()
        else:
            token = os.environ.get("ACCESS_TOKEN", "")
            login = os.environ.get("USER_NAME", "")
            if not token and os.environ.get("USER_NAME"):
                if os.isatty(0):
                    import getpass
                    token = getpass.getpass("GitHub ACCESS_TOKEN (not echoed): ")
                elif os.environ.get("ACCESS_TOKEN_BASE64"):
                    token = base64.b64decode(os.environ["ACCESS_TOKEN_BASE64"]).decode("utf-8")
            if not token:
                progress("Authentication: FAILED; ACCESS_TOKEN is missing")
            if not login:
                progress("Authentication: FAILED; USER_NAME is missing")
            api = GitHub(token, login, verbose=args.verbose)
            if args.diagnose:
                diagnose(api)
                return
            metrics = metrics_from_github(api)
        progress("SVG generation: validating dark and light themes")
        generate(metrics)
        progress(f"SVG generation: complete; elapsed {time.monotonic() - started:.1f}s")
    except (GitHubRequestError, RuntimeError, OSError, ValueError) as exc:
        progress(f"Run failed: {exc}; last-known-good SVGs remain when generation did not complete")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
