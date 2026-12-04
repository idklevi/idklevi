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
from urllib.parse import quote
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
MAX_REST_STATS_FALLBACKS = 10
MAX_MISSING_STATS_RECHECKS = 10
REST_API = "https://api.github.com"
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
    "history_identities": (
        "query($owner:String!,$name:String!,$head:GitObjectID!,$author:CommitAuthor!,"
        "$cursor:String,$pageSize:Int!){repository(owner:$owner,name:$name){object(oid:$head){"
        "... on Commit{history(first:$pageSize,after:$cursor,author:$author){"
        "edges{cursor node{oid}} pageInfo{hasNextPage endCursor}}}}}}"
    ),
    "repository_history": (
        "query($owner:String!,$name:String!,$head:GitObjectID!,$author:CommitAuthor!,"
        "$cursor:String,$pageSize:Int!) { repository(owner:$owner,name:$name) { "
        "object(oid:$head) { ... on Commit { history(first:$pageSize,after:$cursor,"
        "author:$author) { edges { cursor node { oid additions deletions } } "
        "pageInfo { hasNextPage endCursor } } } } } }"
    ),
}


class GraphQLData(dict):
    def __init__(self, data: dict, errors: list[dict]):
        super().__init__(data)
        self.errors = errors


def is_commit_stats_error(error: dict) -> bool:
    path = error.get("path") or []
    message = str(error.get("message", "")).casefold()
    return (any(part in ("additions", "deletions") for part in path)
            or (("addition" in message or "deletion" in message)
                and any(term in message for term in
                        ("unavailable", "not available", "cannot return null", "non-nullable"))))

def error_edge_indexes(errors: list[dict]) -> set[int]:
    indexes = set()
    for error in errors:
        path = error.get("path") or []
        for index, part in enumerate(path[:-1]):
            if part == "edges" and isinstance(path[index + 1], int):
                indexes.add(path[index + 1])
    return indexes


def safe_api_error(message: str) -> str:
    if os.environ.get("PROFILE_README_CI") == "1":
        return "GitHub GraphQL request failed"
    return message


class GitHubRequestError(RuntimeError):
    pass


class GitHubTimeout(GitHubRequestError):
    pass


class GitHubPermissionError(GitHubRequestError):
    pass


class GitHubHistoryUnavailable(GitHubRequestError):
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
        self.rest_fallbacks = 0
        self.rest_budget_logged = False
        self.stats_rechecks = 0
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
                        raise GitHubTimeout("GitHub rate limit retries exhausted")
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
                        raise GitHubPermissionError("GitHub permission error: " + safe_api_error(messages))
                    if "rate limit" in lowered:
                        last_error = GitHubRequestError("GitHub GraphQL rate limit")
                        retry_after = response.headers.get("Retry-After")
                        reset_at = response.headers.get("X-RateLimit-Reset")
                        wait = max(1, int(retry_after)) if retry_after else max(
                            1, int(reset_at) - int(time.time())) if reset_at else 2 ** attempt
                        if attempt < 2:
                            remaining = self.deadline - time.monotonic()
                            if wait >= remaining:
                                raise ExecutionDeadlineExceeded("GitHub rate-limit wait exceeds execution deadline")
                            progress(f"Rate limited; waiting {wait:.1f}s")
                            self.sleep(wait)
                            continue
                        raise GitHubTimeout("GitHub GraphQL rate limit retries exhausted")
                    if all(is_commit_stats_error(error) for error in payload["errors"]):
                        return GraphQLData(payload.get("data") or {}, payload["errors"])
                    terminal_error = GitHubRequestError("GitHub GraphQL error: " + safe_api_error(messages))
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

    def commit_stats(self, owner: str, name: str, oid: str) -> list[int] | None:
        if self.rest_fallbacks >= MAX_REST_STATS_FALLBACKS:
            if not self.rest_budget_logged:
                progress("REST commit-stat fallback budget reached; remaining LOC stats stay incomplete")
                self.rest_budget_logged = True
            return None
        self.rest_fallbacks += 1
        url = f"{REST_API}/repos/{quote(owner, safe='')}/{quote(name, safe='')}/commits/{quote(oid, safe='')}"
        for attempt in range(3):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                progress("REST commit-stat fallback stopped at execution deadline")
                return None
            started = time.monotonic()
            try:
                response = self.session.get(url, headers=self.headers,
                                            timeout=(min(TIMEOUT[0], remaining / 2),
                                                     min(TIMEOUT[1], remaining / 2)))
                elapsed = time.monotonic() - started
                self.request_count += 1
                self.rate_remaining = response.headers.get("X-RateLimit-Remaining", "unknown")
                progress(f"API response {self.request_count}: {elapsed:.2f}s; rate remaining "
                         f"{self.rate_remaining}; elapsed {time.monotonic() - self.started:.1f}s")
                status = response.status_code
                if status == 401:
                    raise GitHubPermissionError("GitHub rejected REST commit-stat request with HTTP 401")
                if status in (403, 429):
                    try:
                        detail = str(response.json()).lower()
                    except (ValueError, TypeError):
                        detail = ""
                    limited = (status == 429 or response.headers.get("X-RateLimit-Remaining") == "0"
                               or "rate limit" in detail or "abuse detection" in detail)
                    if not limited:
                        raise GitHubPermissionError("GitHub rejected REST commit-stat request with HTTP 403")
                    retry_after = response.headers.get("Retry-After")
                    reset_at = response.headers.get("X-RateLimit-Reset")
                    wait = max(1, int(retry_after)) if retry_after else max(
                        1, int(reset_at) - int(time.time())) if reset_at else 2 ** attempt
                    if attempt == 2 or wait >= self.deadline - time.monotonic():
                        progress("REST commit-stat fallback stopped by rate limit")
                        return None
                    self.sleep(wait)
                    continue
                if status in (404, 422):
                    return None
                if status in (500, 502, 503, 504):
                    if attempt < 2:
                        self.sleep(min(2 ** attempt, max(0, self.deadline - time.monotonic())))
                        continue
                    progress("REST commit-stat fallback failed after server retries")
                    return None
                if 400 <= status < 500:
                    raise GitHubRequestError(
                        f"GitHub rejected REST commit-stat request with HTTP {status}")
                if status >= 400:
                    response.raise_for_status()
                payload = response.json()
                stats = payload.get("stats") or {}
                additions, deletions = stats.get("additions"), stats.get("deletions")
                if (isinstance(additions, int) and additions >= 0
                        and isinstance(deletions, int) and deletions >= 0):
                    return [additions, deletions]
                return None
            except GitHubPermissionError:
                raise
            except requests.Timeout:
                if attempt < 2:
                    self.sleep(min(2 ** attempt, max(0, self.deadline - time.monotonic())))
                    continue
                progress("REST commit-stat fallback timed out")
                return None
            except (requests.RequestException, ValueError):
                if attempt < 2:
                    self.sleep(min(2 ** attempt, max(0, self.deadline - time.monotonic())))
                    continue
                progress("REST commit-stat fallback failed after request retries")
                return None
        return None

    def retry_cached_stats(self, repo: dict, user_id: str, entry: dict, persist) -> None:
        owner, name = repo["nameWithOwner"].split("/", 1)
        head = repo["defaultBranchRef"]["target"]["oid"]
        for commit_key, after in list((entry.get("missing_stats") or {}).items()):
            if self.stats_rechecks >= MAX_MISSING_STATS_RECHECKS:
                progress("Cached missing-stat recheck budget reached")
                return
            self.stats_rechecks += 1
            if time.monotonic() >= self.deadline:
                return
            variables = {"owner": owner, "name": name, "head": head, "author": {"id": user_id},
                         "cursor": after, "pageSize": 1}
            data = self.query(GRAPHQL_QUERIES["history_identities"], variables)
            history = (((data.get("repository") or {}).get("object") or {}).get("history") or {})
            node = ((history.get("edges") or [{}])[0].get("node") or {})
            oid = node.get("oid")
            if not oid or hashlib.sha256(oid.encode()).hexdigest() != commit_key:
                continue
            stats = self.commit_stats(owner, name, oid)
            if stats is not None:
                entry["commits"][commit_key] = stats
                entry["missing_stats"].pop(commit_key, None)
                persist()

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
            raise GitHubRequestError(f"Diagnostic repository query failed for {repository_label(repo)}")
        history = ((repository.get("object") or {}).get("history"))
        progress(f"Diagnostic history query: OK for {repository_label(repo)}; authored commits found "
                 f"{len((history or {}).get('edges') or [])}")

    def repo_history(self, repo: dict, user_id: str, entry: dict, persist) -> dict[str, list[int | None]]:
        branch = repo.get("defaultBranchRef")
        if not branch or not (branch.get("target") or {}).get("oid"):
            entry.update({"head": None, "commits": {}, "order": [], "missing_stats": {}, "pending": None})
            persist()
            return {}
        owner, name = repo["nameWithOwner"].split("/", 1)
        pending = entry.get("pending")
        candidate = branch["target"]["oid"]
        if not pending or pending.get("head") != candidate:
            old_order, old_commits = entry.get("order") or [], entry.get("commits") or {}
            pending = {"head": candidate, "mode": "full", "base_order": old_order,
                       "base_commits": old_commits, "order": [], "commits": {},
                       "missing_stats": {}, "cursor": None, "seen": [],
                       "page_size": HISTORY_PAGE_SIZE, "pages": 0}
            entry["pending"] = pending
            persist()
        pending.setdefault("missing_stats", {})
        cursors = set(pending.get("seen") or [])
        while True:
            cursor = pending.get("cursor")
            if cursor is not None and cursor in cursors:
                raise GitHubRequestError(f"Repeated history cursor for {repository_label(repo)}")
            variables = {"owner": owner, "name": name, "head": candidate,
                         "author": {"id": user_id}, "cursor": cursor,
                         "pageSize": pending["page_size"]}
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
            errors = getattr(data, "errors", [])
            full_edges = (history or {}).get("edges") or []
            must_retry_light = (history is None or any(
                not isinstance(edge, dict) or not isinstance(edge.get("node"), dict)
                or not edge["node"].get("oid") for edge in full_edges))
            if must_retry_light:
                progress(f"{repository_label(repo)}: retrying page without commit statistics")
                identity_data = self.query(GRAPHQL_QUERIES["history_identities"], variables)
                identity_repo = identity_data.get("repository")
                identity_history = (((identity_repo or {}).get("object") or {}).get("history"))
                if identity_history is None:
                    raise GitHubHistoryUnavailable(
                        f"Commit identities unavailable for {repository_label(repo)}")
                identity_edges = identity_history.get("edges") or []
                page = identity_history.get("pageInfo")
                if not identity_edges and (history is None or errors or full_edges):
                    raise GitHubHistoryUnavailable(
                        f"Commit identities unavailable for {repository_label(repo)}")
                if full_edges and len(identity_edges) != len(full_edges):
                    raise GitHubHistoryUnavailable(
                        f"History page changed during retry for {repository_label(repo)}")
            else:
                identity_edges = full_edges
                page = history.get("pageInfo")
            if page is None:
                raise GitHubHistoryUnavailable(f"History pagination unavailable for {repository_label(repo)}")
            pending["pages"] = pending.get("pages", 0) + 1
            previous_cursor = cursor
            missing_count = 0
            error_indexes = error_edge_indexes(errors)
            for index, edge in enumerate(identity_edges):
                node = edge.get("node") if isinstance(edge, dict) else None
                oid = node.get("oid") if isinstance(node, dict) else None
                if not isinstance(oid, str) or not oid:
                    raise GitHubHistoryUnavailable(
                        f"Commit identity missing for {repository_label(repo)}")
                commit_key = hashlib.sha256(oid.encode()).hexdigest()
                full_node = None
                if index < len(full_edges) and isinstance(full_edges[index], dict):
                    candidate_node = full_edges[index].get("node")
                    if isinstance(candidate_node, dict) and candidate_node.get("oid") == oid:
                        full_node = candidate_node
                stats = []
                for field in ("additions", "deletions"):
                    value = (full_node or {}).get(field)
                    stats.append(value if isinstance(value, int) and value >= 0 else None)
                incomplete = any(value is None for value in stats)
                should_fallback = (incomplete and (not errors or not error_indexes
                                    or index in error_indexes or full_node is None))
                if should_fallback:
                    rest_stats = self.commit_stats(owner, name, oid)
                    if rest_stats is not None:
                        stats = rest_stats
                        incomplete = False
                if commit_key in pending["commits"]:
                    previous = pending["commits"][commit_key]
                    stats = [new if new is not None else old for old, new in zip(previous, stats)]
                    incomplete = any(value is None for value in stats)
                pending["commits"][commit_key] = stats
                if commit_key not in pending["order"]:
                    pending["order"].append(commit_key)
                if incomplete:
                    pending["missing_stats"][commit_key] = previous_cursor
                    missing_count += 1
                else:
                    pending["missing_stats"].pop(commit_key, None)
                edge_cursor = edge.get("cursor") if isinstance(edge, dict) else None
                if isinstance(edge_cursor, str):
                    previous_cursor = edge_cursor
            progress(f"{repository_label(repo)}: history pages fetched {pending['pages']}; "
                     f"authored commits discovered {len(pending['order'])}; "
                     f"missing stats on page {missing_count}; "
                     f"elapsed {time.monotonic() - self.started:.1f}s")
            if not page["hasNextPage"]:
                entry.update({"head": candidate, "commits": pending["commits"],
                              "order": pending["order"], "missing_stats": pending["missing_stats"],
                              "pending": None})
                persist()
                progress(f"{repository_label(repo)}: history complete; "
                         f"{len(pending['order'])} authored commits; "
                         f"missing stats {len(pending['missing_stats'])}")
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
    def valid_stats(stats) -> bool:
        return (isinstance(stats, list) and len(stats) == 2
                and all(number is None or isinstance(number, int) and number >= 0
                        for number in stats))

    def valid_missing(missing, commits) -> bool:
        return (isinstance(missing, dict) and set(missing) <= set(commits)
                and all(cursor is None or isinstance(cursor, str) for cursor in missing.values()))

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
            missing = value.get("missing_stats", {})
            if (not isinstance(order, list) or set(order) != set(commits)
                    or any(not valid_stats(stats) for stats in commits.values())
                    or not valid_missing(missing, commits)):
                continue
            for key, stats in commits.items():
                if any(number is None for number in stats):
                    missing.setdefault(key, None)
            value["missing_stats"] = missing
            pending = value.get("pending")
            if pending:
                if (not isinstance(pending, dict) or not pending.get("head")
                        or not isinstance(pending.get("commits"), dict)
                        or not isinstance(pending.get("order"), list)
                        or set(pending["order"]) != set(pending["commits"])
                        or not isinstance(pending.get("cursor"), (str, type(None)))
                        or not isinstance(pending.get("pages"), int)
                        or not isinstance(pending.get("page_size"), int)
                        or not valid_missing(pending.get("missing_stats", {}), pending["commits"])
                        or any(not valid_stats(stats) for stats in pending["commits"].values())):
                    continue
                pending_missing = pending.setdefault("missing_stats", {})
                for key, stats in pending["commits"].items():
                    if any(number is None for number in stats):
                        pending_missing.setdefault(key, None)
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
    last_good = existing_metrics()
    cache_file = cache_path(api.login)
    cache = read_cache(cache_file)
    updated = dict(cache)
    active_repo_ids = set()
    owned_count = stars = 0
    history_complete = True
    for index, repo in enumerate(repos, start=1):
        if not repo:
            raise GitHubRequestError("GitHub returned a null repository entry")
        label = repository_label(repo)
        repo_id = hashlib.sha256(str(repo["id"]).encode()).hexdigest()
        active_repo_ids.add(repo_id)
        branch_ref = repo.get("defaultBranchRef")
        if branch_ref is not None:
            oid = ((branch_ref.get("target") or {}).get("oid"))
            if not oid:
                raise GitHubRequestError(f"GitHub returned no default branch head for {label}")
            head = hashlib.sha256(oid.encode()).hexdigest()
        else:
            head = None
        existing = cache.get(repo_id, {})
        entry = dict(existing)
        updated[repo_id] = entry
        percentage = index * 100 / max(1, len(repos))

        def persist() -> None:
            snapshot = {key: dict(value) for key, value in updated.items()}
            snapshot[repo_id] = entry
            write_cache(cache_file, snapshot)

        if head is None:
            state = "hit" if "head" in entry and not entry.get("pending") else "miss"
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; empty repository; cache {state}")
            entry.update({"head": None, "commits": {}, "order": [], "missing_stats": {}, "pending": None})
        elif repo.get("isArchived"):
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; archived repository; cached history retained")
            if not entry:
                history_complete = False
                entry.update({"head": head, "commits": {}, "order": [], "missing_stats": {},
                              "branch": branch_ref.get("name")})
        elif ("head" in entry and entry.get("head") == head and not entry.get("pending")
              and entry.get("branch") == branch_ref.get("name")):
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; cache hit; {len(entry.get('order') or [])} authored commits; "
                     f"elapsed {time.monotonic() - api.started:.1f}s")
            if entry.get("missing_stats"):
                try:
                    api.retry_cached_stats(repo, user["id"], entry, persist)
                except GitHubTimeout:
                    progress(f"{label}: cached missing-stat retry timed out; retaining prior LOC total")
        elif time.monotonic() >= api.deadline:
            history_complete = False
            progress(f"{label}: execution deadline reached; history remains incomplete")
        else:
            pending_head = (entry.get("pending") or {}).get("head")
            state = "resume" if pending_head == branch_ref["target"]["oid"] else "miss"
            progress(f"Repository {index}/{len(repos)} ({percentage:.1f}%): "
                     f"{label}; cache {state}; elapsed {time.monotonic() - api.started:.1f}s")
            try:
                api.repo_history(repo, user["id"], entry, persist)
            except (GitHubHistoryUnavailable, GitHubTimeout):
                history_complete = False
                progress(f"{label}: history incomplete; preserving last-known-good history metrics")
        if entry.get("pending"):
            history_complete = False
        elif head is not None:
            entry["head"] = head
            entry["branch"] = branch_ref.get("name")
        updated[repo_id] = entry

        owner_login = (repo.get("owner") or {}).get("login")
        if not isinstance(owner_login, str):
            raise GitHubRequestError(f"GitHub returned no owner login for {label}")
        if owner_login.casefold() == user["login"].casefold():
            owned_count += 1
            if repo.get("stargazerCount") is None:
                raise GitHubRequestError("GitHub returned no repository star count")
            stars += int(repo["stargazerCount"])

    for repo_id in list(updated):
        if repo_id not in active_repo_ids:
            del updated[repo_id]

    unique_commits = {}
    contributed_repo_ids = set()
    stats_conflicts = set()
    for repo_id, cached_repo in updated.items():
        if cached_repo.get("pending"):
            continue
        if cached_repo.get("order"):
            contributed_repo_ids.add(repo_id)
        for key, stats in (cached_repo.get("commits") or {}).items():
            previous = unique_commits.get(key)
            if previous is None:
                unique_commits[key] = list(stats)
                continue
            for component, value in enumerate(stats):
                if value is None:
                    continue
                if previous[component] is not None and previous[component] != value:
                    stats_conflicts.add(key)
                elif previous[component] is None:
                    previous[component] = value

    missing_count = sum(any(value is None for value in stats) for stats in unique_commits.values())
    missing_count += len(stats_conflicts)
    if not history_complete:
        commit_count, contribution_count = last_good["commit_data"], last_good["contrib_data"]
    else:
        commit_count, contribution_count = len(unique_commits), len(contributed_repo_ids)
    loc_complete = history_complete and missing_count == 0
    if loc_complete:
        added = sum(stats[0] for stats in unique_commits.values())
        deleted = sum(stats[1] for stats in unique_commits.values())
        net = added - deleted
    else:
        added, deleted, net = last_good["loc_add"], last_good["loc_del"], last_good["loc_data"]
        reason = "history incomplete" if not history_complete else f"stats missing for {missing_count} commits"
        progress(f"LOC totals incomplete ({reason}); preserving last-known-good LOC totals")
    write_cache(cache_file, updated)
    return {"age_data": age_text(today), "repo_data": owned_count,
            "contrib_data": contribution_count, "commit_data": commit_count,
            "star_data": stars, "follower_data": int(user["followers"]["totalCount"]),
            "loc_add": added, "loc_del": deleted, "loc_data": net,
            "loc_complete": loc_complete, "history_complete": history_complete,
            "missing_stats_count": missing_count, "commit_count_exact": history_complete}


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
