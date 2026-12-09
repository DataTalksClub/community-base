import io
import tarfile
from types import SimpleNamespace

import pytest
import requests
from django.test import override_settings

from community_base.content_sync.checkout import CheckoutError
from community_base.content_sync.github import (
    GitHubClient,
    GitHubClientError,
    _extract_archive,
    checkout_repository,
)

SHA = "a" * 40


class Response:
    def __init__(self, *, status=200, json_data=None, body=b"", headers=None):
        self.status_code = status
        self._json_data = json_data
        self.body = body
        self.headers = headers or {}

    def json(self):
        return self._json_data

    def iter_content(self, chunk_size):
        del chunk_size
        yield self.body


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def refs_body(sha=SHA, branch="main"):
    return (
        "001e# service=git-upload-pack\n"
        f"0000015a{sha} HEAD\0multi_ack symref=HEAD:refs/heads/{branch}\n"
        f"003f{sha} refs/heads/{branch}\n"
        f"003f{'b' * 40} refs/heads/other\n"
        "0000"
    ).encode()


def archive_bytes(entries):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        root = tarfile.TarInfo("owner-repo-sha")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        for name, body, kind in entries:
            info = tarfile.TarInfo(f"owner-repo-sha/{name}")
            if kind == "file":
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
            elif kind == "link":
                info.type = tarfile.SYMTYPE
                info.linkname = body.decode() if body else "elsewhere"
                archive.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = f"owner-repo-sha/{body.decode()}"
                archive.addfile(info)
            elif kind in {"fifo", "chr", "blk"}:
                info.type = {
                    "fifo": tarfile.FIFOTYPE,
                    "chr": tarfile.CHRTYPE,
                    "blk": tarfile.BLKTYPE,
                }[kind]
                archive.addfile(info)
    return payload.getvalue()


@override_settings(COMMUNITY_BASE={})
def test_checkout_resolves_head_then_reads_pinned_archive():
    body = archive_bytes([("content/item.md", b"hello", "file")])
    session = Session([Response(body=refs_body()), Response(body=body)])
    source = SimpleNamespace(repo_name="owner/repo", is_private=False, max_files=10)

    with checkout_repository(source, client=GitHubClient(session=session)) as checkout:
        assert checkout.commit_sha == SHA
        assert checkout.read_text("content/item.md") == "hello"

    # Anonymous public reads stay off the REST API and its 60/hour per-IP quota.
    assert session.calls[0][1] == (
        "https://github.com/owner/repo.git/info/refs?service=git-upload-pack"
    )
    assert session.calls[1][1] == f"https://codeload.github.com/owner/repo/tar.gz/{SHA}"
    assert all("Authorization" not in call[2]["headers"] for call in session.calls)


@override_settings(COMMUNITY_BASE={})
def test_anonymous_resolve_reads_branch_and_full_sha_without_requests():
    session = Session([Response(body=refs_body(branch="main"))])
    client = GitHubClient(session=session)

    assert client.resolve_commit("owner/repo", "other") == "b" * 40
    assert client.resolve_commit("owner/repo", "c" * 40) == "c" * 40
    assert len(session.calls) == 1


@override_settings(COMMUNITY_BASE={})
def test_anonymous_resolve_refuses_an_unknown_ref():
    client = GitHubClient(session=Session([Response(body=refs_body())]))

    with pytest.raises(GitHubClientError, match="no commit"):
        client.resolve_commit("owner/repo", "missing")


@override_settings(COMMUNITY_BASE={})
def test_rate_limit_failure_names_quota_reset_and_github_reason():
    response = Response(
        status=403,
        json_data={"message": "API rate limit exceeded for 203.0.113.9."},
        headers={
            "x-ratelimit-limit": "60",
            "x-ratelimit-remaining": "0",
            "x-ratelimit-resource": "core",
            "x-ratelimit-reset": "1796832701",
        },
    )
    client = GitHubClient(session=Session([response]))

    with pytest.raises(GitHubClientError) as captured:
        client.resolve_commit("owner/repo")

    assert str(captured.value) == (
        "GitHub request failed with status 403 (rate limited); quota 0/60 core; "
        "resets 2026-12-09T16:11:41Z; GitHub: API rate limit exceeded for 203.0.113.9."
    )


@override_settings(COMMUNITY_BASE={})
def test_permission_failure_is_not_reported_as_rate_limit():
    response = Response(
        status=403,
        json_data={"message": "Resource not accessible by integration"},
        headers={"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4999"},
    )
    client = GitHubClient(session=Session([response]))

    with pytest.raises(GitHubClientError, match=r"403 \(forbidden: credentials lack access\)"):
        client.resolve_commit("owner/repo")


@override_settings(COMMUNITY_BASE={})
def test_public_checkout_rejects_archive_links():
    body = archive_bytes([("content/link", b"", "link")])
    session = Session([Response(body=refs_body()), Response(body=body)])
    source = SimpleNamespace(repo_name="owner/repo", is_private=False, max_files=10)

    with pytest.raises(CheckoutError, match="link or special"):
        with checkout_repository(source, client=GitHubClient(session=session)):
            pass


@override_settings(COMMUNITY_BASE={"CONTENT_SYNC_MAX_ARCHIVE_BYTES": 3})
def test_archive_size_is_bounded(tmp_path):
    client = GitHubClient(session=Session([Response(body=b"four")]))

    with pytest.raises(CheckoutError, match="size limit"):
        client.download_archive("owner/repo", SHA, tmp_path / "archive", private=False)


@override_settings(COMMUNITY_BASE={})
def test_private_source_requires_complete_app_credentials():
    client = GitHubClient(session=Session([]))

    with pytest.raises(GitHubClientError, match="credentials are required"):
        client.resolve_commit("owner/repo", private=True)


@override_settings(COMMUNITY_BASE={})
def test_transport_error_does_not_expose_request_details():
    client = GitHubClient(session=Session([requests.ConnectionError("secret-token")]))

    with pytest.raises(GitHubClientError) as captured:
        client.resolve_commit("owner/repo")

    assert str(captured.value) == "GitHub request failed"


@override_settings(
    COMMUNITY_BASE={
        "CONTENT_SYNC_GITHUB_APP_ID": "123",
        "CONTENT_SYNC_GITHUB_INSTALLATION_ID": "456",
        "CONTENT_SYNC_GITHUB_PRIVATE_KEY": "private-key",
    }
)
def test_private_checkout_uses_installation_token(monkeypatch):
    monkeypatch.setattr(
        "community_base.content_sync.github.jwt.encode", lambda *args, **kwargs: "app"
    )
    session = Session(
        [
            Response(json_data={"token": "installation-token"}),
            Response(json_data={"sha": SHA}),
        ]
    )
    client = GitHubClient(session=session)

    assert client.resolve_commit("owner/repo", private=True) == SHA
    assert session.calls[0][1].endswith("/app/installations/456/access_tokens")
    assert session.calls[1][2]["headers"]["Authorization"] == "Bearer installation-token"


@override_settings(COMMUNITY_BASE={})
def test_repository_name_must_be_owner_and_name():
    client = GitHubClient(session=Session([]))

    with pytest.raises(GitHubClientError, match="repository name"):
        client.resolve_commit("https://github.com/owner/repo")


@override_settings(COMMUNITY_BASE={})
def test_checkout_skips_archive_symlinks_inside_top_level_dot_directories():
    body = archive_bytes(
        [
            ("faq/item.md", b"hello", "file"),
            (".agents/skills/skill.md", b"skill", "file"),
            (".claude/skills", b"../.agents/skills", "link"),
            (".claude/x.md", b"../faq/item.md", "link"),
            (".github/workflows/ci.yml", b"on: push", "file"),
        ]
    )
    session = Session([Response(body=refs_body()), Response(body=body)])
    source = SimpleNamespace(repo_name="owner/repo", is_private=False, max_files=3)

    with checkout_repository(source, client=GitHubClient(session=session)) as checkout:
        assert {path.as_posix() for path in checkout.files()} == {
            "faq/item.md",
            ".agents/skills/skill.md",
            ".github/workflows/ci.yml",
        }
        assert checkout.skipped_links == (".claude/skills", ".claude/x.md")
        with pytest.raises(CheckoutError):
            checkout.read_bytes(".claude/skills/skill.md")


@pytest.mark.parametrize("name", ["images/x.png", "link", "faq/.hidden/link", ".claude"])
def test_extract_archive_still_refuses_symlinks_outside_dot_directories(tmp_path, name):
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(archive_bytes([(name, b"../../etc/passwd", "link")]))
    destination = tmp_path / "out"
    destination.mkdir()

    with pytest.raises(CheckoutError, match="link or special"):
        _extract_archive(archive, destination, max_files=10, max_bytes=1000)
    assert not any(path.is_symlink() for path in destination.rglob("*"))


@pytest.mark.parametrize("kind", ["hardlink", "fifo", "chr", "blk"])
@pytest.mark.parametrize("name", [".claude/entry", "faq/entry", "entry"])
def test_extract_archive_refuses_hard_links_and_special_members_everywhere(tmp_path, kind, name):
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(
        archive_bytes([("faq/item.md", b"hello", "file"), (name, b"faq/item.md", kind)])
    )
    destination = tmp_path / "out"
    destination.mkdir()

    with pytest.raises(CheckoutError, match="link or special"):
        _extract_archive(archive, destination, max_files=10, max_bytes=1000)


def test_extract_archive_writes_nothing_for_skipped_links(tmp_path):
    archive = tmp_path / "source.tar.gz"
    archive.write_bytes(
        archive_bytes(
            [
                ("README.md", b"readme", "file"),
                (".claude/skills", b"/etc", "link"),
                (".vscode/z", b"../../../outside", "link"),
            ]
        )
    )
    destination = tmp_path / "out"
    destination.mkdir()

    skipped = _extract_archive(archive, destination, max_files=1, max_bytes=1000)

    assert skipped == (".claude/skills", ".vscode/z")
    extracted = sorted(path.relative_to(destination).as_posix() for path in destination.rglob("*"))
    assert extracted == ["README.md"]
    assert not (tmp_path / "outside").exists()
