"""离线复现 GitHub 正式发行元数据、校验文件和下载中断。"""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import Request
import webbrowser

import pytest

from viewer import __version__, releases


LATEST = "https://api.github.com/repos/llbk-kevin/EtherCAT-Viewer/releases/latest"
RELEASES = "https://github.com/llbk-kevin/EtherCAT-Viewer/releases"
VERSION = "0.4.0"
CURRENT = "0.3.0"
TAG = f"v{VERSION}"
PAGE = f"{RELEASES}/tag/{TAG}"
NAME = f"EtherCAT-Viewer-{TAG}-windows-x64.exe"
EXE = f"{RELEASES}/download/{TAG}/{NAME}"
CHECKSUM = EXE + ".sha256"
PAYLOAD = b"MZ" + bytes(range(256)) * 1024
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
ERRORS = (ValueError, RuntimeError)


class Response(io.BytesIO):
    def __init__(self, data, *, interrupt=False):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}
        self.interrupt = interrupt

    def read(self, size=-1):
        if self.interrupt:
            if self.tell():
                raise ConnectionResetError("下载中断")
            return super().read(32)
        return super().read(size)


class GitHub:
    def __init__(self):
        self.requests = []
        self.interrupt = False
        self.payload = PAYLOAD
        # 与 build-windows.py 生成的校验文件一致。
        self.checksum = f"{DIGEST}  {NAME}\r\n".encode()
        self.exe = {"name": NAME, "size": len(self.payload), "browser_download_url": EXE}
        self.sha = {"name": NAME + ".sha256", "size": len(self.checksum), "browser_download_url": CHECKSUM}
        self.release = {
            "tag_name": TAG, "draft": False, "prerelease": False, "html_url": PAGE,
            "assets": [self.sha, self.exe],
        }

    def open(self, url):
        self.requests.append(url)
        if url == LATEST:
            return Response(json.dumps(self.release).encode())
        if url == CHECKSUM:
            return Response(self.checksum)
        if url == EXE:
            return Response(self.payload, interrupt=self.interrupt)
        pytest.fail(f"请求了未授权的地址 {url}")


@pytest.fixture
def github(monkeypatch):
    server = GitHub()
    monkeypatch.setattr(releases, "_open", server.open)

    def unexpected_launch(*args, **kwargs):
        pytest.fail("检查或下载更新不应启动外部程序")

    monkeypatch.setattr(os, "startfile", unexpected_launch, raising=False)
    monkeypatch.setattr(subprocess, "Popen", unexpected_launch)
    monkeypatch.setattr(webbrowser, "open", unexpected_launch)
    return server


@pytest.mark.parametrize("current, available", [
    (CURRENT, True), ("0.3.99", True), ("0.4.0.dev5", True),
    (VERSION, False), ("0.4.1.dev1", False), ("0.10.0", False), ("1.0.0", False),
])
def test_check_compares_numeric_versions_and_only_reads_metadata(github, current, available):
    update = releases.check_update(current)
    assert update["current"] == current
    assert update["version"] == VERSION
    assert update["available"] is available
    assert update["url"] == PAGE
    assert update["name"] == NAME
    assert update["size"] == len(PAYLOAD)
    assert github.requests == [LATEST]


def test_check_defaults_to_installed_version(github):
    assert releases.check_update()["current"] == __version__


def test_check_never_forwards_an_untrusted_page_link(github):
    github.release["html_url"] = "https://example.invalid/releases/tag/v0.4.0"
    try:
        update = releases.check_update(CURRENT)
    except ERRORS:
        return
    assert update["url"] == PAGE


@pytest.mark.parametrize("invalid", [
    {"draft": True}, {"prerelease": True}, {"tag_name": VERSION},
    {"tag_name": "v0.4.0-rc1"}, {"tag_name": "v0.4.0.dev5"}, {"tag_name": "v0.4"},
    {"tag_name": "v0.4.0/extra"}, {"tag_name": None}, {"assets": None}, {"assets": []},
])
def test_check_rejects_nonrelease_or_invalid_metadata(github, invalid):
    github.release.update(invalid)
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)
    assert github.requests == [LATEST]


@pytest.mark.parametrize("field", ["tag_name", "assets", "draft", "prerelease"])
def test_check_requires_release_fields(github, field):
    del github.release[field]
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)


@pytest.mark.parametrize("data", [b"{", b"null", b"[]", b'{"message":"Not Found"}'])
def test_check_rejects_bad_api_responses(github, monkeypatch, data):
    monkeypatch.setattr(releases, "_open", lambda url: Response(data))
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)


@pytest.mark.parametrize("failure", [
    URLError("signed-query-test"), HTTPError(LATEST, 429, "signed-query-test", {}, None),
])
def test_api_errors_do_not_forward_transport_details(github, monkeypatch, failure):
    monkeypatch.setattr(releases, "_open", Mock(side_effect=failure))
    with pytest.raises(RuntimeError) as error:
        releases.check_update(CURRENT)
    assert "signed-query-test" not in str(error.value)


@pytest.mark.parametrize("asset", ["exe", "sha"])
@pytest.mark.parametrize("field", ["name", "browser_download_url"])
def test_check_requires_both_named_assets_with_urls(github, asset, field):
    del getattr(github, asset)[field]
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)


@pytest.mark.parametrize("asset", ["exe", "sha"])
def test_check_rejects_wrong_asset_even_with_correct_version(github, asset):
    entry = getattr(github, asset)
    entry["name"] = entry["name"].replace("x64", "arm64")
    entry["browser_download_url"] = entry["browser_download_url"].replace("x64", "arm64")
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)


@pytest.mark.parametrize("asset", ["exe", "sha"])
@pytest.mark.parametrize("problem", ["duplicate", "incomplete", "invalid_digest"])
def test_check_rejects_ambiguous_or_unfinished_assets(github, asset, problem):
    entry = getattr(github, asset)
    if problem == "duplicate":
        github.release["assets"].append(dict(entry))
    elif problem == "incomplete":
        entry["state"] = "starter"
    else:
        entry["digest"] = "sha256:invalid"
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)
    assert github.requests == [LATEST]


@pytest.mark.parametrize("asset", ["exe", "sha"])
@pytest.mark.parametrize("replacement", [
    ("https://", "http://"), ("github.com/", "github.com.example.invalid/"),
    ("llbk-kevin/", "other/"), (f"/{TAG}/", "/v0.3.0/"),
])
def test_download_refuses_substituted_asset_sources(github, tmp_path, asset, replacement):
    entry = getattr(github, asset)
    entry["browser_download_url"] = entry["browser_download_url"].replace(*replacement)
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert github.requests == [LATEST]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("source, target", [
    (LATEST, "https://release-assets.githubusercontent.com/metadata"),
    (EXE, "https://example.invalid/file"),
    (EXE, "https://release-assets.githubusercontent.com.example.invalid/file"),
    (CHECKSUM, "http://release-assets.githubusercontent.com/file"),
    (CHECKSUM, "https://user@objects.githubusercontent.com/file"),
    (CHECKSUM, "https://objects.githubusercontent.com:9999/file"),
])
def test_redirect_restricts_origin_and_https_cdn(source, target):
    with pytest.raises(ValueError):
        releases._ReleaseRedirect().redirect_request(Request(source), None, 302, "", {}, target)


def test_asset_redirect_keeps_signed_github_download_url():
    target = "https://release-assets.githubusercontent.com/file?signature=test%2Bvalue"
    request = releases._ReleaseRedirect().redirect_request(Request(EXE), None, 302, "", {}, target)
    assert request.full_url == target


@pytest.mark.parametrize("size", [0, -1, True, "1234", None, 256 * 1024**2 + 1])
def test_check_rejects_invalid_executable_size(github, size):
    github.exe["size"] = size
    with pytest.raises(ERRORS):
        releases.check_update(CURRENT)
    assert github.requests == [LATEST]


def test_check_accepts_exact_limit_without_fetching_large_binary(github):
    github.exe["size"] = 256 * 1024**2
    assert releases.check_update(CURRENT)["size"] == 256 * 1024**2
    assert github.requests == [LATEST]


def test_download_rechecks_latest_and_publishes_verified_file(github, tmp_path):
    directory = tmp_path / "中文 下载"
    directory.mkdir()
    update = releases.check_update(CURRENT)
    result = releases.download_update(update["version"], directory, CURRENT)
    assert github.requests[:2] == [LATEST, LATEST]
    assert sorted(github.requests[2:]) == [EXE, CHECKSUM]
    assert result["name"] == NAME
    assert result["sha256"] == DIGEST
    assert Path(result["path"]) == directory / NAME
    assert (directory / NAME).read_bytes() == PAYLOAD
    assert list(directory.iterdir()) == [directory / NAME]


@pytest.mark.parametrize("asset", ["exe", "sha"])
def test_download_requires_consistent_github_and_checksum_digests(github, tmp_path, asset):
    getattr(github, asset)["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert github.requests == [LATEST, CHECKSUM]
    assert not list(tmp_path.iterdir())


def test_download_accepts_matching_github_digests(github, tmp_path):
    github.sha["digest"] = "sha256:" + hashlib.sha256(github.checksum).hexdigest()
    github.exe["digest"] = "sha256:" + DIGEST.upper()
    update = releases.download_update(VERSION, tmp_path, CURRENT)
    assert update["sha256"] == DIGEST
    assert (tmp_path / NAME).read_bytes() == PAYLOAD


def test_download_rejects_non_executable_even_with_valid_hash(github, tmp_path):
    github.payload = b"PK" + PAYLOAD[2:]
    github.checksum = github.checksum.replace(DIGEST.encode(), hashlib.sha256(github.payload).hexdigest().encode())
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert EXE in github.requests
    assert not list(tmp_path.iterdir())


def test_download_rechecks_release_status_after_user_confirmation(github, tmp_path):
    update = releases.check_update(CURRENT)
    github.release["draft"] = True
    with pytest.raises(ERRORS):
        releases.download_update(update["version"], tmp_path, CURRENT)
    assert github.requests == [LATEST, LATEST]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("requested, current", [
    (VERSION, VERSION), (VERSION, "0.4.1"), (VERSION, "0.5.0.dev3"),
    ("0.3.1", CURRENT), ("1.0.0", CURRENT), ("https://example.invalid/update.exe", CURRENT),
])
def test_download_requires_exact_newer_release(github, tmp_path, requested, current):
    with pytest.raises(ERRORS):
        releases.download_update(requested, tmp_path, current)
    assert set(github.requests) <= {LATEST}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("record", [
    f"{'0' * 64}  {NAME}\n", f"{'g' * 64}  {NAME}\n", f"{DIGEST}  unrelated.exe\n",
    f"{DIGEST}  {NAME}\n{'0' * 64}  {NAME}\n", "",
])
def test_download_requires_matching_unambiguous_checksum(github, tmp_path, record):
    github.checksum = record.encode()
    github.sha["size"] = len(github.checksum)
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", [-1, 1])
def test_download_checks_size_even_when_digest_matches(github, tmp_path, change):
    github.exe["size"] += change
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert EXE in github.requests
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", [-1, 1])
def test_streaming_without_content_length_enforces_actual_byte_count(github, tmp_path, monkeypatch, change):
    github.exe["size"] += change

    def stream(url):
        response = github.open(url)
        response.headers.clear()
        return response

    monkeypatch.setattr(releases, "_open", stream)
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert EXE in github.requests
    assert not list(tmp_path.iterdir())


def test_download_deadline_cleans_up_even_if_bytes_keep_arriving(github, tmp_path, monkeypatch):
    now = 0

    def stream(url):
        nonlocal now
        if url == EXE:
            now += 181
        return github.open(url)

    monkeypatch.setattr(releases, "monotonic", lambda: now)
    monkeypatch.setattr(releases, "_open", stream)
    with pytest.raises(RuntimeError):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert EXE in github.requests
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("interrupted", [False, True], ids=["corrupt", "interrupted"])
def test_download_cleans_partial_file_without_removing_other_files(github, tmp_path, interrupted):
    existing = tmp_path / "先前下载.exe"
    existing.write_bytes(b"keep")
    if interrupted:
        github.interrupt = True
    else:
        github.payload = PAYLOAD[:-1] + b"!"
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert EXE in github.requests
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_bytes() == b"keep"


def test_failed_verification_preserves_existing_target(github, tmp_path):
    target = tmp_path / NAME
    target.write_bytes(b"old file")
    github.payload = PAYLOAD[:-1] + b"!"
    with pytest.raises(ERRORS):
        releases.download_update(VERSION, tmp_path, CURRENT)
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"old file"


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_disk_failure_preserves_target_and_discards_temporary_file(github, tmp_path, monkeypatch, step):
    target = tmp_path / NAME
    target.write_bytes(b"old file")
    failure = Mock(side_effect=OSError("无法提交文件"))
    monkeypatch.setattr(os if step == "fsync" else Path, step, failure)
    with pytest.raises((OSError, ValueError, RuntimeError)):
        releases.download_update(VERSION, tmp_path, CURRENT)
    failure.assert_called_once()
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"old file"
