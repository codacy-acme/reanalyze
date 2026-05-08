#!/usr/bin/env python3
"""Trigger Codacy reanalysis for the latest default-branch commit in each repo."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


DEFAULT_BASE_URL = "https://app.codacy.com/api/v3"
TOKEN_ENV_VAR = "CODACY_API_TOKEN"


class CodacyApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class RepoCommit:
    repository: str
    branch: str
    commit_sha: str


class CodacyClient:
    def __init__(self, base_url: str, api_token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._request("GET", path, params=params)

    def post(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        return self._request("POST", path, params=params, body=body)

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"

        data = None
        headers = {
            "Accept": "application/json",
            "api-token": self.api_token,
        }

        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(url, data=data, headers=headers, method=method)

        try:
            with urlopen(request, timeout=60) as response:
                content = response.read()
                if not content:
                    return None
                return json.loads(content.decode("utf-8"))
        except HTTPError as error:
            message = error.read().decode("utf-8", errors="replace")
            raise CodacyApiError(
                f"{method} {url} failed with HTTP {error.code}: {message}"
            ) from error
        except URLError as error:
            raise CodacyApiError(f"{method} {url} failed: {error.reason}") from error
        except json.JSONDecodeError as error:
            raise CodacyApiError(f"{method} {url} returned invalid JSON") from error


def path_part(value: str) -> str:
    return quote(value, safe="")


def paginated_data(
    client: CodacyClient,
    path: str,
    params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()

    while True:
        page_params = dict(params or {})
        if cursor:
            page_params["cursor"] = cursor

        response = client.get(path, page_params)
        if not isinstance(response, dict):
            raise CodacyApiError(f"Expected object response from {path}")

        data = response.get("data", [])
        if not isinstance(data, list):
            raise CodacyApiError(f"Expected list data from {path}")
        results.extend(data)

        pagination = response.get("pagination") or {}
        next_cursor = pagination.get("cursor")
        if not next_cursor or next_cursor in seen_cursors:
            break

        seen_cursors.add(next_cursor)
        cursor = next_cursor

    return results


def list_repositories(
    client: CodacyClient,
    provider: str,
    organization: str,
    repository_filter: str,
    limit: int,
) -> list[dict[str, Any]]:
    path = (
        f"/organizations/{path_part(provider)}/"
        f"{path_part(organization)}/repositories"
    )
    return paginated_data(
        client,
        path,
        {"filter": repository_filter, "limit": limit},
    )


def get_default_branch(
    client: CodacyClient,
    provider: str,
    organization: str,
    repository: str,
    repository_payload: dict[str, Any],
    limit: int,
) -> dict[str, Any] | None:
    default_branch = repository_payload.get("defaultBranch")
    if isinstance(default_branch, dict) and default_branch.get("name"):
        return default_branch

    branches_path = (
        f"/organizations/{path_part(provider)}/"
        f"{path_part(organization)}/repositories/"
        f"{path_part(repository)}/branches"
    )
    branches = paginated_data(client, branches_path, {"limit": limit})
    for branch in branches:
        if branch.get("isDefault") is True:
            return branch
    return None


def get_latest_commit_sha(
    client: CodacyClient,
    provider: str,
    organization: str,
    repository: str,
    branch: dict[str, Any],
    limit: int,
) -> str | None:
    last_commit = branch.get("lastCommit")
    if isinstance(last_commit, str) and last_commit:
        return last_commit

    branch_name = branch.get("name")
    if not isinstance(branch_name, str) or not branch_name:
        return None

    commits_path = (
        f"/analysis/organizations/{path_part(provider)}/"
        f"{path_part(organization)}/repositories/"
        f"{path_part(repository)}/commits"
    )
    response = client.get(commits_path, {"branch": branch_name, "limit": min(limit, 1)})
    data = response.get("data", []) if isinstance(response, dict) else []
    if not data:
        return None

    commit = data[0].get("commit") if isinstance(data[0], dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    return sha if isinstance(sha, str) and sha else None


def discover_repo_commits(
    client: CodacyClient,
    provider: str,
    organization: str,
    repository_filter: str,
    limit: int,
) -> tuple[list[RepoCommit], list[str]]:
    repo_commits: list[RepoCommit] = []
    skipped: list[str] = []

    for repository_payload in list_repositories(
        client, provider, organization, repository_filter, limit
    ):
        repository = repository_payload.get("name")
        if not isinstance(repository, str) or not repository:
            skipped.append("<unknown repository>: missing repository name")
            continue

        branch = get_default_branch(
            client, provider, organization, repository, repository_payload, limit
        )
        if not branch:
            skipped.append(f"{repository}: no default branch found")
            continue

        branch_name = branch.get("name")
        if not isinstance(branch_name, str) or not branch_name:
            skipped.append(f"{repository}: default branch has no name")
            continue

        commit_sha = get_latest_commit_sha(
            client, provider, organization, repository, branch, limit
        )
        if not commit_sha:
            skipped.append(f"{repository}: no latest commit found for {branch_name}")
            continue

        repo_commits.append(RepoCommit(repository, branch_name, commit_sha))

    return repo_commits, skipped


def reanalyze_commit(
    client: CodacyClient,
    provider: str,
    organization: str,
    repo_commit: RepoCommit,
    clean_cache: bool,
) -> None:
    path = (
        f"/organizations/{path_part(provider)}/"
        f"{path_part(organization)}/repositories/"
        f"{path_part(repo_commit.repository)}/reanalyzeCommit"
    )
    client.post(
        path,
        {"commitUuid": repo_commit.commit_sha, "cleanCache": clean_cache},
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "List Codacy organization repositories, find each default branch's "
            "latest commit, and trigger reanalysis for that commit."
        )
    )
    parser.add_argument("organization", help="Remote organization name in Codacy")
    parser.add_argument(
        "--provider",
        default="gh",
        help="Git provider key used by Codacy, for example gh, ghe, gl, gle, or bb",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print repo -> branch -> commit without triggering reanalysis",
    )
    parser.add_argument(
        "--repository-filter",
        default="Synced",
        choices=("Synced", "AllSynced", "NotSynced"),
        help="Codacy repository filter for the organization repository list",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=100,
        help="Page size for Codacy list endpoints",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="Codacy API base URL",
    )
    parser.add_argument(
        "--clean-cache",
        action="store_true",
        help="Ask Codacy to clean cache before reanalyzing each commit",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    token = os.environ.get(TOKEN_ENV_VAR)
    if not token:
        print(f"error: {TOKEN_ENV_VAR} is not set", file=sys.stderr)
        return 2

    client = CodacyClient(args.base_url, token)

    try:
        repo_commits, skipped = discover_repo_commits(
            client,
            args.provider,
            args.organization,
            args.repository_filter,
            args.limit,
        )

        for repo_commit in repo_commits:
            print(
                f"{repo_commit.repository} -> "
                f"{repo_commit.branch} -> "
                f"{repo_commit.commit_sha}"
            )
            if not args.dry_run:
                reanalyze_commit(
                    client,
                    args.provider,
                    args.organization,
                    repo_commit,
                    args.clean_cache,
                )
                print(f"  reanalysis triggered")

        if skipped:
            print("\nSkipped:", file=sys.stderr)
            for reason in skipped:
                print(f"  {reason}", file=sys.stderr)

        return 0
    except CodacyApiError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
