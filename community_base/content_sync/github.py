"""GitHub App client and safe immutable repository checkout."""

from __future__ import annotations

import re
import tarfile
import tempfile
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import jwt
import requests

from community_base.content_sync.checkout import (
    CheckoutError,
    ImmutableCheckout,
    is_skippable_link_path,
)
from community_base.kernel import conf

REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
# Public repositories without GitHub App credentials never touch the REST API:
# its anonymous quota is 60 requests an hour per IP address, shared by every
# process behind the same egress IP, so one noisy neighbour stops every sync
# (production incident 2026-12-09). The git smart-HTTP ref advertisement and
# codeload archives are what `git clone` and the web "Download ZIP" use and
# are not charged against that quota.
GIT_HOST_URL = "https://github.com"
CODELOAD_URL = "https://codeload.github.com"
MAX_REF_ADVERTISEMENT_BYTES = 5_000_000


class GitHubClientError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, *, session=None):
        self.api_url = str(conf.get("CONTENT_SYNC_GITHUB_API_URL")).rstrip("/")
        self.app_id = str(conf.get("CONTENT_SYNC_GITHUB_APP_ID"))
        self.installation_id = str(conf.get("CONTENT_SYNC_GITHUB_INSTALLATION_ID"))
        self.private_key = str(conf.get("CONTENT_SYNC_GITHUB_PRIVATE_KEY"))
        self.timeout = int(conf.get("CONTENT_SYNC_HTTP_TIMEOUT"))
        self.max_archive_bytes = int(conf.get("CONTENT_SYNC_MAX_ARCHIVE_BYTES"))
        self.session = session or requests.Session()

    def resolve_commit(self, repo_name, ref="HEAD", *, private=False):
        self._validate_repository(repo_name)
        token = self._installation_token(required=private)
        if not token:
            return self._resolve_commit_anonymously(repo_name, ref)
        response = self._request("GET", f"/repos/{repo_name}/commits/{ref}", token=token)
        try:
            commit_sha = response.json()["sha"]
        except (KeyError, TypeError, ValueError):
            raise GitHubClientError("GitHub returned an invalid commit response") from None
        if not isinstance(commit_sha, str) or not COMMIT_PATTERN.fullmatch(commit_sha):
            raise GitHubClientError("GitHub returned an invalid commit SHA")
        return commit_sha

    def _resolve_commit_anonymously(self, repo_name, ref):
        if COMMIT_PATTERN.fullmatch(ref):
            return ref
        # Preference order: a peeled annotated tag points at its commit.
        candidates = (
            ("HEAD",)
            if ref == "HEAD"
            else (f"refs/tags/{ref}^{{}}", f"refs/heads/{ref}", f"refs/tags/{ref}", ref)
        )
        response = self._get(
            f"{GIT_HOST_URL}/{repo_name}.git/info/refs?service=git-upload-pack", stream=True
        )
        advertisement = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            advertisement.extend(chunk or b"")
            if len(advertisement) > MAX_REF_ADVERTISEMENT_BYTES:
                raise GitHubClientError("GitHub ref advertisement exceeds size limit")
        refs = {}
        # pkt-lines: "<4 hex length><40 hex sha> <ref>[\0capabilities]\n".
        for line in bytes(advertisement).decode("utf-8", "replace").split("\n"):
            sha, _, name = line.split("\0", 1)[0].partition(" ")
            sha = sha[-40:]
            if name and COMMIT_PATTERN.fullmatch(sha):
                refs.setdefault(name.strip(), sha)
        for name in candidates:
            if name in refs:
                return refs[name]
        raise GitHubClientError("GitHub returned no commit for the requested ref")

    def download_archive(self, repo_name, commit_sha, destination, *, private=False):
        self._validate_repository(repo_name)
        if not COMMIT_PATTERN.fullmatch(commit_sha):
            raise GitHubClientError("Invalid GitHub commit SHA")
        token = self._installation_token(required=private)
        if token:
            response = self._request(
                "GET", f"/repos/{repo_name}/tarball/{commit_sha}", token=token, stream=True
            )
        else:
            response = self._get(f"{CODELOAD_URL}/{repo_name}/tar.gz/{commit_sha}", stream=True)
        size = 0
        with Path(destination).open("wb") as output:
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > self.max_archive_bytes:
                    raise CheckoutError("GitHub archive exceeds configured size limit")
                output.write(chunk)

    def _request(self, method, path, *, token, stream=False):
        headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"}
        return self._send(method, f"{self.api_url}{path}", headers=headers, stream=stream)

    def _get(self, url, *, stream=False):
        return self._send("GET", url, headers={}, stream=stream)

    def _send(self, method, url, *, headers, stream):
        try:
            response = self.session.request(
                method,
                url,
                headers=headers,
                timeout=self.timeout,
                stream=stream,
            )
        except requests.RequestException:
            raise GitHubClientError("GitHub request failed") from None
        if not 200 <= response.status_code < 300:
            raise GitHubClientError(describe_failure("GitHub request failed", response))
        return response

    def _installation_token(self, *, required):
        configured = (self.app_id, self.installation_id, self.private_key)
        if not all(configured):
            if required:
                raise GitHubClientError("GitHub App credentials are required for a private source")
            if any(configured):
                raise GitHubClientError("GitHub App credentials are incomplete")
            return ""
        now = int(time.time())
        app_token = jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": self.app_id},
            self.private_key,
            algorithm="RS256",
        )
        try:
            response = self.session.request(
                "POST",
                f"{self.api_url}/app/installations/{self.installation_id}/access_tokens",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {app_token}",
                },
                timeout=self.timeout,
            )
        except requests.RequestException:
            raise GitHubClientError("GitHub App authentication failed") from None
        if not 200 <= response.status_code < 300:
            raise GitHubClientError(describe_failure("GitHub App authentication failed", response))
        try:
            token = response.json()["token"]
        except (KeyError, TypeError, ValueError):
            raise GitHubClientError("GitHub App returned an invalid token response") from None
        if not isinstance(token, str) or not token:
            raise GitHubClientError("GitHub App returned an invalid token response")
        return token

    @staticmethod
    def _validate_repository(repo_name):
        if (
            not isinstance(repo_name, str)
            or not REPOSITORY_PATTERN.fullmatch(repo_name)
            or any(part in {".", ".."} for part in repo_name.split("/"))
        ):
            raise GitHubClientError("Invalid GitHub repository name")


def describe_failure(prefix, response):
    """Say why GitHub refused, without echoing request credentials.

    A 403 is either a rate limit or a credential/permission problem and the two
    need different fixes, so the message names which one it is, the quota
    left, when it resets and GitHub's own explanation.
    """
    status = response.status_code
    headers = getattr(response, "headers", None) or {}
    remaining = headers.get("x-ratelimit-remaining")
    reset = headers.get("x-ratelimit-reset")
    retry_after = headers.get("retry-after")
    github_message = ""
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("message"), str):
        github_message = " ".join(payload["message"].split())[:200]
    rate_limited = (
        status == 429
        or remaining == "0"
        or (status == 403 and "rate limit" in github_message.lower())
    )
    if rate_limited:
        reason = "rate limited"
    elif status == 401:
        reason = "credentials rejected"
    elif status == 403:
        reason = "forbidden: credentials lack access"
    elif status == 404:
        reason = "not found or not visible to these credentials"
    else:
        reason = "unexpected response"
    parts = [f"{prefix} with status {status} ({reason})"]
    if headers.get("x-ratelimit-limit") or remaining is not None:
        parts.append(
            f"quota {remaining}/{headers.get('x-ratelimit-limit')}"
            f" {headers.get('x-ratelimit-resource') or 'core'}"
        )
    if reset and str(reset).isdigit():
        parts.append(
            "resets " + datetime.fromtimestamp(int(reset), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
    if retry_after:
        parts.append(f"retry after {retry_after}s")
    if github_message:
        parts.append(f"GitHub: {github_message}")
    return "; ".join(parts)


@contextmanager
def checkout_repository(source, *, client=None, commit_sha=None):
    client = client or GitHubClient()
    commit_sha = commit_sha or client.resolve_commit(source.repo_name, private=source.is_private)
    if not COMMIT_PATTERN.fullmatch(commit_sha):
        raise GitHubClientError("Invalid GitHub commit SHA")
    with ExitStack() as stack:
        workspace = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="cb-github-")))
        archive = workspace / "source.tar.gz"
        extracted = workspace / "repository"
        extracted.mkdir()
        client.download_archive(
            source.repo_name,
            commit_sha,
            archive,
            private=source.is_private,
        )
        archive_skipped = _extract_archive(
            archive,
            extracted,
            max_files=source.max_files,
            max_bytes=client.max_archive_bytes,
        )
        checkout = stack.enter_context(
            ImmutableCheckout(extracted, commit_sha=commit_sha, max_files=source.max_files)
        )
        checkout.skipped_links = tuple(sorted({*archive_skipped, *checkout.skipped_links}))
        yield checkout


def _extract_archive(archive_path, destination, *, max_files, max_bytes):
    """Extract a GitHub tarball and return the skipped symlink paths.

    Symlink members follow the ``ImmutableCheckout`` rule: inside a top-level
    dot-directory they are skipped (never written), elsewhere they refuse.
    Hard links and every other special member refuse everywhere.
    """
    file_count = 0
    skipped = []
    extracted_bytes = 0
    try:
        archive = tarfile.open(archive_path, mode="r:gz")
    except (OSError, tarfile.TarError):
        raise CheckoutError("GitHub returned an invalid repository archive") from None
    with archive:
        members = archive.getmembers()
        paths = [PurePosixPath(member.name) for member in members if member.name]
        if any(path.is_absolute() for path in paths):
            raise CheckoutError("GitHub archive contains an unsafe path")
        roots = {path.parts[0] for path in paths}
        if len(roots) != 1:
            raise CheckoutError("GitHub archive must contain one repository root")
        for member in members:
            parts = PurePosixPath(member.name).parts
            relative_parts = parts[1:]
            if not relative_parts:
                if not member.isdir():
                    raise CheckoutError("GitHub archive has an invalid repository root")
                continue
            if any(part in {"", ".", ".."} for part in relative_parts):
                raise CheckoutError("GitHub archive contains an unsafe path")
            target = Path(destination).joinpath(*relative_parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if member.issym() and is_skippable_link_path(PurePosixPath(*relative_parts)):
                skipped.append(PurePosixPath(*relative_parts).as_posix())
                continue
            if not member.isfile():
                raise CheckoutError("GitHub archive contains a link or special file")
            file_count += 1
            if file_count > max_files:
                raise CheckoutError(f"Checkout exceeds max_files={max_files}")
            extracted_bytes += member.size
            if extracted_bytes > max_bytes:
                raise CheckoutError("GitHub archive exceeds configured size limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            stream = archive.extractfile(member)
            if stream is None:
                raise CheckoutError("GitHub archive contains an unreadable file")
            with target.open("wb") as output:
                while chunk := stream.read(64 * 1024):
                    output.write(chunk)
    return tuple(skipped)
