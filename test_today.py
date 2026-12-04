import datetime as dt
import gzip
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import xml.etree.ElementTree as ET

import requests
from graphql import build_schema, parse, validate

import today


class FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self.payload = payload
        self.status_code = status
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError(str(self.status_code))
            error.response = SimpleNamespace(status_code=self.status_code)
            raise error

    def json(self):
        return self.payload


class QueueSession:
    def __init__(self, responses, get_responses=()):
        self.responses = iter(responses)
        self.calls = []
        self.get_responses = iter(get_responses)
        self.get_calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return next(self.responses)

    def get(self, *args, **kwargs):
        self.get_calls.append((args, kwargs))
        return next(self.get_responses)


class AgeTests(unittest.TestCase):
    def test_birthday_and_day_before(self):
        self.assertEqual(today.age_text(dt.date(2025, 9, 17)), "20 years, 0 months, 0 days 🎂")
        self.assertEqual(today.age_text(dt.date(2025, 9, 16)), "19 years, 11 months, 30 days")

    def test_leap_year_month_boundary(self):
        self.assertEqual(today.age_text(dt.date(2024, 2, 29)), "18 years, 5 months, 12 days")


class GitHubTests(unittest.TestCase):
    def test_viewer_authentication_verifies_configured_login(self):
        api = today.GitHub("token", "expected")
        with patch.object(api, "query", return_value={"viewer": {"id": "id", "login": "other"}}):
            with self.assertRaises(today.GitHubPermissionError):
                api.profile()

    def test_token_never_appears_in_progress_or_request_payload(self):
        token = "local-fixture-token-value"
        api = today.GitHub(token, "idklevi", QueueSession([FakeResponse({"data": {"ok": True}})]))
        with patch("builtins.print") as output:
            api.query("query{ok}", {})
        self.assertNotIn(token, repr(output.call_args_list))
        self.assertNotIn(token, repr(output.call_args_list))

    def test_cache_schema_and_corruption_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cache.json"
            path.write_text("{bad", encoding="utf-8")
            self.assertEqual(today.read_cache(path), {})
            path.write_text(json.dumps({"schema_version": today.CACHE_SCHEMA_VERSION - 1,
                                       "repositories": {"r": {}}}), encoding="utf-8")
            self.assertEqual(today.read_cache(path), {})

    def test_viewer_identity_mismatch_fails(self):
        api = today.GitHub("token", "expected")
        with patch.object(api, "query", return_value={"viewer": {"id": "id", "login": "other"}}):
            with self.assertRaises(today.GitHubPermissionError):
                api.profile()
    def test_private_repository_logs_are_anonymous_in_ci(self):
        api = today.GitHub("token", "idklevi")
        repo = {"nameWithOwner": "private-owner/secret-project",
                "defaultBranchRef": {"target": {"oid": "deadbeef"}}}
        with patch.dict(os.environ, {"PROFILE_README_CI": "1"}), \
                patch.object(api, "query", return_value={"repository": {"object": {"history": {
                    "edges": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}), \
                patch("builtins.print") as output:
            api.repo_history(repo, "user-id", {}, lambda: None)
        logged = " ".join(str(call.args[0]) for call in output.call_args_list)
        self.assertNotIn("secret-project", logged)
        self.assertNotIn("deadbeef", logged)

    def test_authenticated_repository_discovery_affiliations(self):
        api = today.GitHub("token", "idklevi")
        page = {"user": {"repositories": {"nodes": [],
                                            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}
        with patch.object(api, "query", return_value=page) as query:
            api.repositories()
        query_text = query.call_args.args[0]
        self.assertIn("OWNER,COLLABORATOR,ORGANIZATION_MEMBER", query_text)
        self.assertIn("owner{login}", query_text)
        self.assertNotIn("isOwnedByViewer", query_text)

    def test_graphql_errors_on_http_200_fail_without_using_partial_data(self):
        error = FakeResponse({"errors": [{"message": "bad query"}]})
        good = FakeResponse({"data": {"ok": True}})
        session = QueueSession([error, good])
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        with self.assertRaisesRegex(today.GitHubRequestError, "bad query"):
            api.query("query", {})
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][1]["timeout"], today.TIMEOUT)

    def test_unavailable_additions_error_returns_partial_graphql_data(self):
        payload = {"data": {"repository": {"object": {"history": {
            "edges": [{"cursor": "edge-1", "node": None}],
            "pageInfo": {"hasNextPage": False, "endCursor": "edge-1"}}}}},
            "errors": [{"message": "The additions count for this commit is unavailable.",
                        "path": ["repository", "object", "history", "edges", 0, "node", "additions"]},
                       {"message": "Cannot return null for non-nullable field Commit.additions.",
                        "path": ["repository", "object", "history", "edges", 0, "node"]}]}
        session = QueueSession([FakeResponse(payload)])
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        data = api.query("query", {})
        self.assertIsInstance(data, today.GraphQLData)
        self.assertIsNone(data["repository"]["object"]["history"]["edges"][0]["node"])
        self.assertIn("unavailable", data.errors[0]["message"])
        self.assertEqual(len(session.calls), 1)

    def test_graphql_error_details_are_sanitized_in_ci(self):
        payload = {"data": None, "errors": [{"message": "private-owner/private-project commit abc123"}]}
        api = today.GitHub("token", "idklevi", QueueSession([FakeResponse(payload)]))
        with patch.dict(os.environ, {"PROFILE_README_CI": "1"}):
            with self.assertRaises(today.GitHubRequestError) as caught:
                api.query("query", {})
        self.assertNotIn("private-owner", str(caught.exception))
        self.assertNotIn("abc123", str(caught.exception))

    def test_null_propagation_retries_page_without_statistics(self):
        oid = "commit-with-null-propagation"
        key = hashlib.sha256(oid.encode()).hexdigest()
        partial = today.GraphQLData({"repository": {"object": {"history": {
            "edges": [{"cursor": "edge-1", "node": None}],
            "pageInfo": {"hasNextPage": False, "endCursor": "edge-1"}}}}},
            [{"message": "The additions count for this commit is unavailable.",
              "path": ["repository", "object", "history", "edges", 0, "node", "additions"]}])
        identities = {"repository": {"object": {"history": {
            "edges": [{"cursor": "edge-1", "node": {"oid": oid}}],
            "pageInfo": {"hasNextPage": False, "endCursor": "edge-1"}}}}}
        api = today.GitHub("token", "idklevi")
        entry = {}
        with patch.object(api, "query", side_effect=[partial, identities]) as query, \
                patch.object(api, "commit_stats", return_value=None) as rest:
            result = api.repo_history({"nameWithOwner": "idklevi/repo",
                                       "defaultBranchRef": {"target": {"oid": "head"}}},
                                      "user", entry, lambda: None)
        self.assertIn("additions", query.call_args_list[0].args[0])
        self.assertNotIn("additions", query.call_args_list[1].args[0])
        self.assertNotIn("deletions", query.call_args_list[1].args[0])
        self.assertIn("author:$author", query.call_args_list[1].args[0])
        rest.assert_called_once_with("idklevi", "repo", oid)
        self.assertEqual(result, {key: [None, None]})
        self.assertEqual(entry["missing_stats"], {key: None})

    def test_missing_deletions_stay_null_and_cache_validates(self):
        oid = "commit-missing-deletions"
        key = hashlib.sha256(oid.encode()).hexdigest()
        partial = today.GraphQLData({"repository": {"object": {"history": {
            "edges": [{"cursor": "edge-1", "node":
                       {"oid": oid, "additions": 23, "deletions": None}}],
            "pageInfo": {"hasNextPage": False, "endCursor": "edge-1"}}}}},
            [{"message": "The deletions count for this commit is unavailable.",
              "path": ["repository", "object", "history", "edges", 0, "node", "deletions"]}])
        api = today.GitHub("token", "idklevi")
        entry = {}
        with patch.object(api, "query", return_value=partial), \
                patch.object(api, "commit_stats", return_value=None):
            result = api.repo_history({"nameWithOwner": "idklevi/repo",
                                       "defaultBranchRef": {"target": {"oid": "head"}}},
                                      "user", entry, lambda: None)
        self.assertEqual(result[key], [23, None])
        self.assertNotEqual(result[key], [23, 0])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cache.json"
            today.write_cache(path, {"repo": entry})
            loaded = today.read_cache(path)["repo"]
        self.assertEqual(loaded["commits"][key], [23, None])
        self.assertEqual(loaded["missing_stats"], {key: None})

    def test_rest_stats_fallback_is_bounded_and_rate_limit_aware(self):
        limited = FakeResponse({"message": "rate limit exceeded"}, 429, {"Retry-After": "2"})
        success = FakeResponse({"stats": {"additions": 12, "deletions": 5}}, 200,
                               {"X-RateLimit-Remaining": "4999"})
        session = QueueSession([], [limited, success])
        sleeps = []
        api = today.GitHub("token", "idklevi", session, sleep=sleeps.append)
        self.assertEqual(api.commit_stats("owner", "repo", "oid"), [12, 5])
        self.assertEqual(len(session.get_calls), 2)
        self.assertEqual(sleeps, [2])
        self.assertIn("/repos/owner/repo/commits/oid", session.get_calls[0][0][0])

    def test_unavailable_rest_stats_remain_unknown(self):
        session = QueueSession([], [FakeResponse({"stats": None})])
        api = today.GitHub("token", "idklevi", session)
        self.assertIsNone(api.commit_stats("owner", "repo", "oid"))
        self.assertEqual(api.rest_fallbacks, 1)

    def test_rest_not_found_is_missing_stats_but_permission_is_fatal(self):
        missing = QueueSession([], [FakeResponse({"message": "Not Found"}, 404)])
        api = today.GitHub("token", "idklevi", missing)
        self.assertIsNone(api.commit_stats("owner", "repo", "oid"))
        denied = QueueSession([], [FakeResponse({"message": "Resource not accessible"}, 403)])
        api = today.GitHub("token", "idklevi", denied)
        with self.assertRaises(today.GitHubPermissionError):
            api.commit_stats("owner", "repo", "oid")
        self.assertEqual(len(denied.get_calls), 1)

    def test_rest_transient_errors_stop_after_bounded_attempts(self):
        session = QueueSession([], [FakeResponse({}, 502), FakeResponse({}, 502), FakeResponse({}, 502)])
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        self.assertIsNone(api.commit_stats("owner", "repo", "oid"))
        self.assertEqual(len(session.get_calls), 3)

    def test_cached_missing_stats_can_resume_by_cursor_without_raw_oid_cache(self):
        oid = "cached-missing-stat-oid"
        key = hashlib.sha256(oid.encode()).hexdigest()
        entry = {"head": hashlib.sha256(b"head").hexdigest(), "branch": "main",
                 "order": [key], "commits": {key: [None, None]},
                 "missing_stats": {key: "cursor-before"}, "pending": None}
        repo = {"nameWithOwner": "idklevi/repo",
                "defaultBranchRef": {"target": {"oid": "head"}}}
        api = today.GitHub("token", "idklevi")
        identities = {"repository": {"object": {"history": {"edges": [
            {"cursor": "cursor-target", "node": {"oid": oid}}]}}}}
        persisted = []
        with patch.object(api, "query", return_value=identities) as query, \
                patch.object(api, "commit_stats", return_value=[8, 2]) as rest:
            api.retry_cached_stats(repo, "user", entry, lambda: persisted.append(True))
        self.assertEqual(query.call_args.args[1]["cursor"], "cursor-before")
        self.assertEqual(rest.call_args.args, ("idklevi", "repo", oid))
        self.assertEqual(entry["commits"][key], [8, 2])
        self.assertEqual(entry["missing_stats"], {})
        self.assertTrue(persisted)

    def test_partial_loc_does_not_block_independent_metrics(self):
        oid = "one-authored-commit"
        key = hashlib.sha256(oid.encode()).hexdigest()
        last_good = today.existing_metrics()

        class API:
            login = "idklevi"
            started = time.monotonic()
            deadline = float("inf")

            def profile(self):
                return {"id": "viewer", "login": "idklevi", "followers": {"totalCount": 17}}

            def repositories(self):
                return [{"id": "repo", "nameWithOwner": "idklevi/repo",
                         "owner": {"login": "idklevi"}, "stargazerCount": 9,
                         "defaultBranchRef": {"name": "main", "target": {"oid": "head"}}}]

            def repo_history(self, repo, user_id, entry, persist):
                entry.update({"head": "head", "branch": "main", "order": [key],
                              "commits": {key: [None, 5]}, "missing_stats": {key: None},
                              "pending": None})
                persist()
                return entry["commits"]

        with tempfile.TemporaryDirectory() as temp, patch.object(
                today, "cache_path", return_value=Path(temp) / "cache.json"):
            metrics = today.metrics_from_github(API(), dt.date(2025, 1, 1))
            cached = today.read_cache(Path(temp) / "cache.json")
        self.assertEqual((metrics["repo_data"], metrics["star_data"], metrics["follower_data"]), (1, 9, 17))
        self.assertEqual(metrics["commit_data"], 1)
        self.assertTrue(metrics["history_complete"])
        self.assertTrue(metrics["commit_count_exact"])
        self.assertFalse(metrics["loc_complete"])
        self.assertEqual(metrics["missing_stats_count"], 1)
        self.assertEqual((metrics["loc_add"], metrics["loc_del"], metrics["loc_data"]),
                         (last_good["loc_add"], last_good["loc_del"], last_good["loc_data"]))
        self.assertEqual(cached[hashlib.sha256(b"repo").hexdigest()]["missing_stats"], {key: None})

    def test_incomplete_history_preserves_last_good_history_and_loc_metrics(self):
        baseline = today.existing_metrics()

        class API:
            login = "idklevi"
            started = time.monotonic()
            deadline = float("inf")

            def __init__(self, failure):
                self.failure = failure

            def profile(self):
                return {"id": "viewer", "login": "idklevi", "followers": {"totalCount": 4}}

            def repositories(self):
                return [{"id": "repo", "nameWithOwner": "idklevi/repo",
                         "owner": {"login": "idklevi"}, "stargazerCount": 6,
                         "defaultBranchRef": {"name": "main", "target": {"oid": "new-head"}}}]

            def repo_history(self, repo, user_id, entry, persist):
                raise self.failure

        for failure in (today.GitHubHistoryUnavailable("missing"), today.GitHubTimeout("timeout")):
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as temp, \
                    patch.object(today, "cache_path", return_value=Path(temp) / "cache.json"):
                metrics = today.metrics_from_github(API(failure), dt.date(2025, 1, 1))
            self.assertEqual((metrics["repo_data"], metrics["star_data"], metrics["follower_data"]), (1, 6, 4))
            self.assertFalse(metrics["history_complete"])
            self.assertFalse(metrics["commit_count_exact"])
            self.assertEqual((metrics["commit_data"], metrics["contrib_data"]),
                             (baseline["commit_data"], baseline["contrib_data"]))
            self.assertEqual((metrics["loc_add"], metrics["loc_del"], metrics["loc_data"]),
                             (baseline["loc_add"], baseline["loc_del"], baseline["loc_data"]))

    def test_repository_pagination(self):
        first = {"data": {"user": {"repositories": {
            "nodes": [{"id": "1"}], "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}}}
        second = {"data": {"user": {"repositories": {
            "nodes": [{"id": "2"}], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        api = today.GitHub("token", "idklevi")
        with patch.object(api, "query", side_effect=[first["data"], second["data"]]) as query:
            self.assertEqual([r["id"] for r in api.repositories()], ["1", "2"])
            self.assertEqual(query.call_args_list[1].args[1]["cursor"], "next")

    def test_commit_history_pagination_counts_only_account_authors(self):
        first = {"repository": {"object": {"history": {
            "edges": [{"node": {"oid": "a", "author": {"user": {"id": "me"}},
                                  "additions": 5, "deletions": 2}}],
            "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}}}
        second = {"repository": {"object": {"history": {
            "edges": [{"node": {"oid": "b", "additions": 4, "deletions": 1}}],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        repo = {"nameWithOwner": "idklevi/example",
                "defaultBranchRef": {"target": {"oid": "head"}}}
        api = today.GitHub("token", "idklevi")
        with patch.object(api, "query", side_effect=[first, second]) as query:
            expected = {hashlib.sha256(b"a").hexdigest(): [5, 2],
                        hashlib.sha256(b"b").hexdigest(): [4, 1]}
            entry = {}
            self.assertEqual(api.repo_history(repo, "me", entry, lambda: None), expected)
            self.assertEqual(query.call_args_list[1].args[1]["cursor"], "next")
            self.assertIn("author:$author", query.call_args_list[0].args[0])
            self.assertEqual(query.call_args_list[0].args[1]["author"], {"id": "me"})

    def test_empty_repository_and_cache_invalidation(self):
        class API:
            login = "idklevi"

            def __init__(self, head):
                self.head = head
                self.scans = 0
                self.started = time.monotonic()
                self.deadline = float("inf")

            def profile(self):
                return {"id": "user", "login": "idklevi", "createdAt": "2005-01-01T00:00:00Z", "followers": {"totalCount": 9}}

            def repositories(self):
                return [
                    {"id": "empty", "nameWithOwner": "idklevi/empty", "owner": {"login": "IdKlEvI"},
                     "stargazerCount": 0, "defaultBranchRef": None},
                    {"id": "repo", "nameWithOwner": "idklevi/repo", "owner": {"login": "IDKLEVI"},
                     "stargazerCount": 2,
                     "defaultBranchRef": {"name": "main", "target": {"oid": self.head}}},
                ]

            def repo_history(self, repo, user_id, entry, persist):
                self.scans += 1
                time.sleep(0.02)  # Model network wait on cold history retrieval.
                commit = hashlib.sha256(b"abc").hexdigest()
                entry.update({"head": repo["defaultBranchRef"]["target"]["oid"], "commits": {commit: [10, 3]},
                              "order": [commit], "pending": None, "branch": "main"})
                persist()
                return {commit: [10, 3]}

        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "cache.json"
            with patch.object(today, "cache_path", return_value=cache):
                first = API("one")
                cold_started = time.perf_counter()
                m1 = today.metrics_from_github(first, dt.date(2025, 1, 1))
                cold_seconds = time.perf_counter() - cold_started
                cache_data = cache.read_text(encoding="utf-8")
                self.assertNotIn("idklevi/empty", cache_data)
                self.assertNotIn('"head": "one"', cache_data)
                second = API("one")
                warm_started = time.perf_counter()
                m2 = today.metrics_from_github(second, dt.date(2025, 1, 1))
                warm_seconds = time.perf_counter() - warm_started
                changed = API("two")
                m3 = today.metrics_from_github(changed, dt.date(2025, 1, 1))
            self.assertEqual(first.scans, 1)
            self.assertEqual(second.scans, 0)
            self.assertLess(warm_seconds, cold_seconds)
            self.assertEqual(changed.scans, 1)
            self.assertEqual((m1["repo_data"], m1["star_data"]), (2, 2))
            self.assertEqual((m1["commit_data"], m1["loc_add"], m1["loc_del"]), (1, 10, 3))
            self.assertEqual(m2, m1)
            self.assertEqual(m3["repo_data"], 2)

    def test_missing_token_fails(self):
        with self.assertRaisesRegex(RuntimeError, "ACCESS_TOKEN"):
            today.GitHub("", "idklevi")

    def test_rate_limit_retries(self):
        limited = FakeResponse({}, 429, {"Retry-After": "4"})
        ok = FakeResponse({"data": {"ok": 1}})
        session = QueueSession([limited, ok])
        slept = []
        api = today.GitHub("token", "idklevi", session, sleep=slept.append)
        self.assertEqual(api.query("query", {}), {"ok": 1})
        self.assertEqual(slept, [4])

    def test_http_401_authentication_failure_is_not_retried(self):
        denied = FakeResponse({"message": "Bad credentials"}, 401)
        session = QueueSession([denied, FakeResponse({"data": {"ok": True}})])
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        with self.assertRaisesRegex(today.GitHubPermissionError, "HTTP 401"):
            api.query("query", {})
        self.assertEqual(len(session.calls), 1)

    def test_permission_denial_is_permanent(self):
        denied = FakeResponse({"message": "Resource not accessible by integration"}, 403)
        session = QueueSession([denied, denied, denied])
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        with self.assertRaises(today.GitHubPermissionError):
            api.query("query", {})
        self.assertEqual(len(session.calls), 1)

    def test_timeout_retries_are_bounded_and_keep_request_timeout(self):
        class TimeoutSession:
            def __init__(self):
                self.calls = []

            def post(self, *args, **kwargs):
                self.calls.append(kwargs["timeout"])
                raise requests.Timeout("slow response")

        session = TimeoutSession()
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        with self.assertRaises(today.GitHubTimeout):
            api.query("query", {})
        self.assertEqual(len(session.calls), 3)
        self.assertTrue(all(timeout[1] <= today.TIMEOUT[1] for timeout in session.calls))

    def test_transient_server_errors_become_adaptive_timeouts(self):
        session = QueueSession([FakeResponse({}, 502), FakeResponse({}, 502), FakeResponse({}, 502)])
        api = today.GitHub("token", "idklevi", session, sleep=lambda _: None)
        with self.assertRaises(today.GitHubTimeout):
            api.query("query", {})
        self.assertEqual(len(session.calls), 3)

    def test_deadline_stops_before_network_request(self):
        session = QueueSession([])
        api = today.GitHub("token", "idklevi", session, deadline_seconds=-1)
        with self.assertRaises(today.ExecutionDeadlineExceeded):
            api.query("query", {})
        self.assertEqual(session.calls, [])

    def test_changed_head_rebuilds_instead_of_assuming_ancestry(self):
        digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        old_order = [digest("previous"), digest("older"), digest("ancient")]
        old_commits = {key: [n, 1] for n, key in enumerate(old_order, start=1)}
        response = {"repository": {"object": {"history": {
            "edges": [{"node": {"oid": "new", "additions": 7, "deletions": 2}},
                      {"node": {"oid": "previous", "additions": 1, "deletions": 1}}],
            "pageInfo": {"hasNextPage": True, "endCursor": "next"}}}}}
        response2 = {"repository": {"object": {"history": {
            "edges": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        api = today.GitHub("token", "idklevi")
        entry = {"head": hashlib.sha256(b"old-head").hexdigest(),
                 "order": old_order, "commits": old_commits}
        with patch.object(api, "query", side_effect=[response, response2]) as query:
            result = api.repo_history({"nameWithOwner": "idklevi/repo",
                                       "defaultBranchRef": {"target": {"oid": "new-head"}}},
                                      "user-id", entry, lambda: None)
        self.assertEqual(len(query.call_args_list), 2)
        self.assertEqual(entry["order"], [digest("new"), digest("previous")])
        self.assertEqual(len(result), 2)
        self.assertEqual(query.call_args_list[0].args[1]["head"], "new-head")

    def test_force_push_without_shared_history_replaces_cache(self):
        digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        response = {"repository": {"object": {"history": {
            "edges": [{"node": {"oid": "rewritten", "additions": 4, "deletions": 1}}],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        api = today.GitHub("token", "idklevi")
        entry = {"head": hashlib.sha256(b"old-head").hexdigest(),
                 "order": [digest("old")], "commits": {digest("old"): [100, 0]}}
        with patch.object(api, "query", return_value=response):
            result = api.repo_history({"nameWithOwner": "idklevi/repo",
                                       "defaultBranchRef": {"target": {"oid": "new-head"}}},
                                      "user-id", entry, lambda: None)
        self.assertEqual(result, {digest("rewritten"): [4, 1]})

    def test_force_push_discards_interrupted_cursor_from_old_head(self):
        response = {"repository": {"object": {"history": {
            "edges": [{"cursor": "new-cursor", "node":
                       {"oid": "new-authored", "additions": 3, "deletions": 1}}],
            "pageInfo": {"hasNextPage": False, "endCursor": "new-cursor"}}}}}
        api = today.GitHub("token", "idklevi")
        old_key = hashlib.sha256(b"old-partial").hexdigest()
        entry = {"head": hashlib.sha256(b"old-cached-head").hexdigest(), "commits": {}, "order": [],
                 "pending": {"head": "old-in-progress-head", "mode": "full",
                             "commits": {old_key: [10, 0]}, "order": [old_key],
                             "missing_stats": {}, "cursor": "old-cursor", "seen": [],
                             "pages": 1, "page_size": 100}}
        with patch.object(api, "query", return_value=response) as query:
            result = api.repo_history({"nameWithOwner": "idklevi/repo",
                                       "defaultBranchRef": {"target": {"oid": "new-head"}}},
                                      "user-id", entry, lambda: None)
        self.assertEqual(query.call_args.args[1]["head"], "new-head")
        self.assertIsNone(query.call_args.args[1]["cursor"])
        self.assertEqual(set(result), {hashlib.sha256(b"new-authored").hexdigest()})

    def test_page_budget_preserves_pending_cursor_for_next_run(self):
        api = today.GitHub("token", "idklevi")
        entry = {"head": "old", "commits": {}, "order": [],
                 "pending": {"head": "head", "mode": "full", "commits": {}, "order": [],
                             "cursor": "resume", "seen": [], "pages": today.MAX_HISTORY_PAGES,
                             "page_size": 10}}
        repo = {"nameWithOwner": "owner/repo", "defaultBranchRef": {"target": {"oid": "head"}}}
        with patch.object(api, "query") as query:
            api.repo_history(repo, "user-id", entry, lambda: None)
        query.assert_not_called()
        self.assertEqual(entry["pending"]["cursor"], "resume")

    def test_duplicate_commits_across_forks_count_once(self):
        class API:
            login = "idklevi"
            started = time.monotonic()
            deadline = float("inf")
            shared = hashlib.sha256(b"same-commit").hexdigest()

            def profile(self):
                return {"id": "user", "login": "idklevi", "followers": {"totalCount": 1}}

            def repositories(self):
                return [{"id": "r1", "nameWithOwner": "idklevi/one", "owner": {"login": "IDKLEVI"},
                         "stargazerCount": 1,
                         "defaultBranchRef": {"name":"main", "target": {"oid": "h1"}}},
                        {"id": "r2", "nameWithOwner": "idklevi/fork", "owner": {"login": "idklevi"},
                         "stargazerCount": 2,
                         "defaultBranchRef": {"name":"main", "target": {"oid": "h2"}}},
                        {"id": "collab", "nameWithOwner": "other/collab", "owner": {"login": "other"},
                         "stargazerCount": 50,
                         "defaultBranchRef": {"name":"main", "target": {"oid": "h3"}}}]

            def repo_history(self, repo, user_id, entry, persist):
                stats = {self.shared: [8, 3]}
                entry.update({"head": repo["defaultBranchRef"]["target"]["oid"], "commits": stats,
                              "order": [self.shared], "pending": None, "branch":"main"})
                persist()
                return stats

        with tempfile.TemporaryDirectory() as temp, patch.object(
                today, "cache_path", return_value=Path(temp) / "cache.json"):
            metrics = today.metrics_from_github(API(), dt.date(2025, 1, 1))
        self.assertEqual((metrics["repo_data"], metrics["star_data"]), (2, 3))
        self.assertEqual(metrics["commit_data"], 1)
        self.assertEqual((metrics["loc_add"], metrics["loc_del"]), (8, 3))
        self.assertEqual(metrics["contrib_data"], 3)

    def test_repeated_history_cursor_fails(self):
        page = {"repository": {"object": {"history": {
            "edges": [], "pageInfo": {"hasNextPage": True, "endCursor": "cursor"}}}}}
        api = today.GitHub("token", "idklevi")
        entry = {}
        repo = {"nameWithOwner": "idklevi/repo",
                "defaultBranchRef": {"target": {"oid": "head"}}}
        with patch.object(api, "query", side_effect=[page, page]):
            with self.assertRaisesRegex(today.GitHubRequestError, "repeated history cursor"):
                api.repo_history(repo, "user-id", entry, lambda: None)

    def test_diagnose_auth_repo_and_one_history_item_only(self):
        session = QueueSession([
            FakeResponse({"data": {"viewer": {"id": "user", "login": "idklevi", "createdAt": "2020-01-01",
                                              "followers": {"totalCount": 2}}}}),
            FakeResponse({"data": {"user": {"repositories": {
                "nodes": [{"id": "repo", "nameWithOwner": "idklevi/repo", "stargazerCount": 1,
                           "defaultBranchRef": {"target": {"oid": "head"}}}],
                "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}),
            FakeResponse({"data": {"repository": {"object": {"history": {
                "edges": [], "pageInfo": {"hasNextPage": False}}}}}}),
        ])
        api = today.GitHub("token", "idklevi", session)
        with patch.object(today, "generate") as generate:
            today.diagnose(api)
        self.assertEqual(len(session.calls), 3)
        self.assertIn("history(first:1", session.calls[2][1]["json"]["query"])
        self.assertFalse(generate.called)

    def test_preview_uses_local_stats_without_authentication(self):
        with patch("sys.argv", ["today.py", "--preview"]), \
                patch.object(today, "GitHub") as github, patch.object(today, "generate") as generate:
            today.main()
        github.assert_not_called()
        generate.assert_called_once()

    def test_interrupted_page_is_persisted_and_resumed(self):
        first = {"repository": {"object": {"history": {
            "edges": [{"node": {"oid": "first", "additions": 2, "deletions": 0}}],
            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-1"}}}}}
        second = {"repository": {"object": {"history": {
            "edges": [{"node": {"oid": "second", "additions": 3, "deletions": 1}}],
            "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        repo = {"nameWithOwner": "idklevi/repo",
                "defaultBranchRef": {"target": {"oid": "head"}}}
        entry = {}
        with tempfile.TemporaryDirectory() as temp:
            cache_file = Path(temp) / "cache.json"

            def persist():
                today.atomic_write(cache_file, json.dumps({"schema_version": today.CACHE_SCHEMA_VERSION,
                                                           "repositories": {"repo": entry}}))

            api = today.GitHub("token", "idklevi")
            with patch.object(api, "query", side_effect=[first, KeyboardInterrupt]):
                with self.assertRaises(KeyboardInterrupt):
                    api.repo_history(repo, "user-id", entry, persist)
            loaded = json.loads(cache_file.read_text(encoding="utf-8"))
            entry = loaded["repositories"]["repo"]
            self.assertEqual(entry["pending"]["cursor"], "cursor-1")
            resumed = today.GitHub("token", "idklevi")
            with patch.object(resumed, "query", return_value=second) as query:
                result = resumed.repo_history(repo, "user-id", entry, persist)
        self.assertEqual(query.call_args.args[1]["cursor"], "cursor-1")
        self.assertEqual(len(result), 2)

    def test_history_timeout_reduces_page_size(self):
        response = {"repository": {"object": {"history": {
            "edges": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        api = today.GitHub("token", "idklevi")
        entry = {}
        with patch.object(api, "query", side_effect=[today.GitHubTimeout("timeout"), response]) as query:
            api.repo_history({"nameWithOwner": "idklevi/repo",
                              "defaultBranchRef": {"target": {"oid": "head"}}},
                             "user-id", entry, lambda: None)
        self.assertEqual([call.args[1]["pageSize"] for call in query.call_args_list], [100, 50])


class GraphQLSchemaTests(unittest.TestCase):
    def test_all_operations_validate_against_current_github_public_schema(self):
        schema_path = today.ROOT / "tests/fixtures/github-schema.graphql.gz"
        schema_sdl = gzip.decompress(schema_path.read_bytes()).decode("utf-8")
        # GitHub's public SDL has unrelated interface deprecation inconsistencies.
        schema = build_schema(schema_sdl, assume_valid=True)
        for name, operation in today.GRAPHQL_QUERIES.items():
            with self.subTest(operation=name):
                self.assertEqual(validate(schema, parse(operation)), [])
        self.assertNotIn("isOwnedByViewer", "\n".join(today.GRAPHQL_QUERIES.values()))
        invalid = parse("query { viewer { repositories(first: 1) { nodes { isOwnedByViewer } } } }")
        errors = validate(schema, invalid)
        self.assertTrue(any("isOwnedByViewer" in error.message for error in errors))


class SvgTests(unittest.TestCase):
    def setUp(self):
        self.template = today.TEMPLATE.read_text(encoding="utf-8")
        self.metrics = today.existing_metrics()

    def test_xml_and_theme_parity_use_same_portrait_and_layout(self):
        dark = ET.fromstring(today.render_svg(self.template, self.metrics, "dark"))
        light = ET.fromstring(today.render_svg(self.template, self.metrics, "light"))
        self.assertEqual(dark.get("viewBox"), light.get("viewBox"))
        self.assertEqual([n.text for n in dark.findall(f"{today.SVG}text")[0]],
                         [n.text for n in light.findall(f"{today.SVG}text")[0]])
        self.assertEqual([n.get("x") for n in dark.iter() if n.tag.endswith("tspan")],
                         [n.get("x") for n in light.iter() if n.tag.endswith("tspan")])
        self.assertEqual([n.get("y") for n in dark.iter() if n.tag.endswith("tspan")],
                         [n.get("y") for n in light.iter() if n.tag.endswith("tspan")])
        reverse_palette = {"#f6f8fa": "#161b22", "#24292f": "#c9d1d9", "#953800": "#ffa657",
                           "#0a3069": "#a5d6ff", "#1a7f37": "#3fb950", "#cf222e": "#f85149",
                           "#57606a": "#616e7f"}
        for dark_node, light_node in zip(dark.iter(), light.iter()):
            self.assertEqual(dark_node.tag, light_node.tag)
            light_text = light_node.text or ""
            for light_color, dark_color in reverse_palette.items():
                light_text = light_text.replace(light_color, dark_color)
            self.assertEqual(dark_node.text, light_text or None)
            self.assertEqual(dark_node.tail, light_node.tail)
        self.assertEqual(dark.find(f"{today.SVG}rect").get("rx"), "15")

    def test_canonical_templates_use_macos_and_match_content(self):
        dark, light = today.canonical_templates()
        self.assertIn("macOS, Android 16, Arch Linux", dark)
        self.assertIn("macOS, Android 16, Arch Linux", light)
        self.assertNotIn("Windows 11", dark + light)
        dark_root, light_root = ET.fromstring(dark), ET.fromstring(light)
        self.assertEqual(dark_root.get("viewBox"), light_root.get("viewBox"))
        self.assertEqual(dark_root.find(f"{today.SVG}text").text,
                         light_root.find(f"{today.SVG}text").text)

    def test_generated_theme_text_and_layout_parity(self):
        dark = ET.fromstring(today.template_with_metrics(self.metrics, "dark"))
        light = ET.fromstring(today.template_with_metrics(self.metrics, "light"))
        self.assertEqual(dark.get("viewBox"), light.get("viewBox"))
        def normalized(root):
            return [(node.tag, (node.text or "").replace("#161b22", "#f6f8fa")
                     .replace("#c9d1d9", "#24292f").replace("#ffa657", "#953800")
                     .replace("#a5d6ff", "#0a3069").replace("#3fb950", "#1a7f37")
                     .replace("#f85149", "#cf222e").replace("#616e7f", "#57606a"), node.tail)
                    for node in root.iter()]
        self.assertEqual(normalized(dark), [(node.tag, node.text or "", node.tail) for node in light.iter()])

    def test_panel_values_and_section_rules_share_right_boundary(self):
        root = ET.fromstring(today.render_svg(self.template, self.metrics, "dark"))
        right = 1345.0
        for value_id in ("os_value", "age_data", "host_value", "kernel_value", "programming_value",
                         "real_value", "build_value", "explore_value", "email_value", "linkedin_value",
                         "discord_value", "star_data", "follower_data"):
            value = root.find(f".//*[@id='{value_id}']")
            self.assertEqual(value.get("text-anchor"), "end", value_id)
            self.assertEqual(float(value.get("x")), right, value_id)
        for rule_id in ("profile_separator", "contact_separator", "stats_separator"):
            rule = root.find(f".//*[@id='{rule_id}']")
            self.assertEqual(rule.text, "-" * len(rule.text))
        close = root.find(".//*[@id='loc_close']")
        self.assertEqual(float(close.get("x")), right)

    def test_alignment_reflows_for_short_long_and_changing_values(self):
        cases = [
            dict(self.metrics, age_data="1 day", repo_data=1, contrib_data=2, star_data=3,
                 commit_data=4, follower_data=5, loc_data=0, loc_add=0, loc_del=0),
            dict(self.metrics, age_data="123 years, 11 months, 30 days", repo_data=10**14,
                 contrib_data=10**13, star_data=10**15, commit_data=10**18, follower_data=10**12,
                 loc_data=10**20, loc_add=10**22, loc_del=10**21),
            dict(self.metrics, age_data="20 years, 10 months, 5 days", repo_data=123456,
                 contrib_data=765432, star_data=987654321, commit_data=123456789,
                 follower_data=54321, loc_data=1234567890, loc_add=1234567891, loc_del=1),
        ]
        for metrics in cases:
            root = ET.fromstring(today.render_svg(self.template, metrics, "dark"))
            for value_id in ("os_value", "age_data", "host_value", "kernel_value", "programming_value",
                             "real_value", "build_value", "explore_value", "email_value", "linkedin_value",
                             "discord_value", "star_data", "follower_data"):
                value = root.find(f".//*[@id='{value_id}']")
                self.assertEqual(float(value.get("x")), 1345.0)
            self.assertEqual(root.find(".//*[@id='loc_close']").get("text-anchor"), "end")
            self.assertTrue(root.find(".//*[@id='loc_data_dots']").text)

    def test_checked_in_dark_template_uses_macos(self):
        self.assertIn("macOS, Android 16, Arch Linux", self.template)
        self.assertNotIn("Windows 11", self.template)

    def test_readme_theme_source_and_fallback(self):
        readme = (today.ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn('media="(prefers-color-scheme: dark)"', readme)
        self.assertIn("dark_mode.svg", readme)
        self.assertIn("light_mode.svg", readme)

    def test_missing_required_svg_element_fails(self):
        with self.assertRaisesRegex(ValueError, "Required SVG element missing"):
            today.render_svg(self.template.replace('id="age_data"', 'id="missing"'), self.metrics, "dark")

    def test_large_values_expand_viewbox_and_validate_xml(self):
        baseline = ET.fromstring(today.render_svg(self.template, self.metrics, "dark"))
        metrics = dict(self.metrics, repo_data=1234567890, commit_data=9876543210123,
                       loc_add=10 ** 100)
        large = ET.fromstring(today.render_svg(self.template, metrics, "dark"))
        self.assertGreater(float(large.get("viewBox").split()[2]),
                           float(baseline.get("viewBox").split()[2]))
        self.assertEqual(large.find(".//*[@id='commit_data']").text, "9,876,543,210,123")
        self.assertEqual(float(large.find(".//*[@id='loc_close']").get("x")),
                         float(large.get("viewBox").split()[2]) - 35)

    def test_repeated_generation_is_byte_stable(self):
        metrics = dict(self.metrics, age_data="20 years, 2 months, 17 days")
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            template = folder / "template.svg"
            dark, light = folder / "dark_mode.svg", folder / "light_mode.svg"
            template.write_text(self.template, encoding="utf-8")
            with patch.object(today, "ROOT", folder), patch.object(today, "TEMPLATE", template), \
                    patch.object(today, "LIGHT", light):
                today.generate(metrics)
                before = dark.read_bytes(), light.read_bytes()
                today.generate(metrics)
                self.assertEqual((dark.read_bytes(), light.read_bytes()), before)

    def test_invalid_svg_keeps_both_last_known_good_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            dark = folder / "dark_mode.svg"
            light, template = folder / "light_mode.svg", folder / "template.svg"
            dark.write_text("old dark", encoding="utf-8")
            light.write_text("old light", encoding="utf-8")
            template.write_text(self.template.replace('id="age_data"', 'id="missing"'), encoding="utf-8")
            with patch.object(today, "ROOT", folder), patch.object(today, "TEMPLATE", template), \
                    patch.object(today, "LIGHT", light):
                with self.assertRaises(ValueError):
                    today.generate(self.metrics)
            self.assertEqual(dark.read_text(encoding="utf-8"), "old dark")
            self.assertEqual(light.read_text(encoding="utf-8"), "old light")


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = (today.ROOT / ".github/workflows/build.yaml").read_text(encoding="utf-8")

    def test_generation_is_read_only_and_publication_waits_for_success(self):
        generate = self.workflow.split("  publish:\n", 1)[0]
        publish = "  publish:\n" + self.workflow.split("  publish:\n", 1)[1]
        self.assertIn("  generate:\n", generate)
        self.assertIn("permissions:\n      contents: read", generate)
        self.assertIn("cache/requirements-test.txt", generate)
        self.assertLess(generate.index("- name: Run regression tests"),
                        generate.index("- name: Generate profile SVGs"))
        self.assertLess(generate.index("- name: Generate profile SVGs"),
                        generate.index("- name: Validate generated SVGs"))
        self.assertLess(generate.index("- name: Validate generated SVGs"),
                        generate.index("- name: Upload validated SVGs"))
        self.assertIn("needs: generate", publish)
        self.assertIn("if: needs.generate.result == 'success' &&", publish)
        self.assertIn("contents: write", publish)

    def test_publish_injects_token_and_commits_both_svgs_once(self):
        publish_step = self.workflow.split("- name: Publish both SVGs in one commit", 1)[1]
        self.assertIn("GH_TOKEN: ${{ github.token }}", publish_step)
        self.assertIn("git add dark_mode.svg light_mode.svg", publish_step)
        self.assertEqual(publish_step.count("git commit -m"), 1)
        self.assertEqual(publish_step.count("git push origin"), 1)
        self.assertNotIn("gh api --method PUT", publish_step)

    def test_deprecated_node20_action_major_versions_replaced(self):
        self.assertIn("actions/checkout@v7.0.1", self.workflow)
        self.assertIn("actions/setup-python@v7.1.0", self.workflow)
        self.assertNotIn("actions/checkout@v4", self.workflow)
        self.assertNotIn("actions/setup-python@v5", self.workflow)


if __name__ == "__main__":
    unittest.main()
