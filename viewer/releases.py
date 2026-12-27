"""正式发行通道。只读固定仓库，下载到独立目录，不执行、覆盖或停止运行中的程序。"""
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .settings import settings_path


REPOSITORY = "llbk-kevin/EtherCAT-Viewer"
RELEASES = f"https://github.com/{REPOSITORY}/releases"
LATEST = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
_MAX_EXE = 256 * 1024 * 1024
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_DIGEST = re.compile(r"sha256:([a-fA-F0-9]{64})")
_CDN = {"release-assets.githubusercontent.com", "objects.githubusercontent.com", "github-releases.githubusercontent.com"}
_busy = Lock()


def _version(value, *, installed=False):
    # 正式版排在相同数字的开发版之后。开发版不能从网上下载安装。
    if not isinstance(value, str):
        raise ValueError("版本必须为字符串")
    plain = re.sub(r"\.dev[0-9]+\Z","",value) if installed else value
    match = _VERSION.fullmatch(plain)
    if not match:
        raise ValueError("无法识别版本，请使用正式版的三段数字版本号")
    return (*map(int,match.groups()), plain == value)


class _ReleaseRedirect(HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if req.full_url == LATEST or url.scheme != "https" or url.netloc not in _CDN:
            raise ValueError("已拒绝不属于 GitHub 发布资源的重定向")
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def _open(url):
    request = Request(url, headers={"User-Agent":"EtherCAT-Viewer/"+__version__,
                       "Accept":"application/vnd.github+json" if url == LATEST else "application/octet-stream"})
    return build_opener(_ReleaseRedirect).open(request, timeout=12)


def _blocks(url, limit, expected=None):
    deadline = monotonic() + (180 if limit==_MAX_EXE else 20)
    try:
        with _open(url) as source:
            size = source.headers.get("Content-Length")
            if size is not None and (not size.isdigit() or int(size)>limit or
                                      expected is not None and int(size)!=expected):
                raise ValueError("发布文件声明大小与预期不符")
            total = 0
            while True:
                block = source.read(min(128*1024,limit-total+1))
                if monotonic()>deadline:
                    raise RuntimeError("读取 GitHub 发布文件超时")
                if not block:
                    break
                total += len(block)
                if total>limit or expected is not None and total>expected:
                    raise ValueError("下载大小超过预期，已取消")
                yield block
            if expected is not None and total!=expected:
                raise ValueError("下载被截断，请重试")
    except HTTPError as exc:
        raise RuntimeError(f"GitHub 返回 HTTP {exc.code}，请稍后重试或打开发布页") from None
    except (URLError, OSError, HTTPException) as exc:
        raise RuntimeError(f"无法读取 GitHub 发布信息（{type(exc).__name__}），请检查网络后重试") from None


def _asset(assets, tag, name, maximum):
    matches = [a for a in assets if isinstance(a,dict) and a.get("name")==name]
    if len(matches)!=1:
        raise ValueError(f"正式版缺少唯一的 {name}")
    asset = matches[0]
    if asset.get("browser_download_url") != f"{RELEASES}/download/{tag}/{name}":
        raise ValueError("下载地址与版本或仓库不符")
    if asset.get("state","uploaded") != "uploaded":
        raise ValueError("发布资源尚未就绪")
    if type(asset.get("size")) is not int or not 0 < asset["size"] <= maximum:
        raise ValueError("发布资源大小无效")
    digest = asset.get("digest")
    if digest is not None and (not isinstance(digest,str) or not _DIGEST.fullmatch(digest)):
        raise ValueError("GitHub 资源摘要无效")
    return asset


def _latest(current):
    local = _version(current, installed=True)
    try:
        release = json.loads(b"".join(_blocks(LATEST,2*1024*1024)))
    except (json.JSONDecodeError,UnicodeError,RecursionError):
        raise ValueError("GitHub 返回了无法识别的发布信息") from None
    if not isinstance(release,dict) or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError("未找到可用的正式版本")
    tag, assets = release.get("tag_name"), release.get("assets")
    if not isinstance(tag,str) or not tag.startswith("v") or not isinstance(assets,list):
        raise ValueError("发布标签或资源清单不完整")
    target = _version(tag[1:])
    name = f"EtherCAT-Viewer-{tag}-windows-x64.exe"
    exe = _asset(assets,tag,name,_MAX_EXE)
    checksum = _asset(assets,tag,name+".sha256",4096)
    info = dict(current=current, version=tag[1:], available=target>local, url=f"{RELEASES}/tag/{tag}",
                name=name,size=exe["size"])
    return info, exe, checksum


def check_update(current=__version__):
    return _latest(current)[0]


def _verify_asset(asset, digest):
    if asset.get("digest") and asset["digest"].lower() != "sha256:" + digest:
        raise ValueError("文件与 GitHub 发布资源摘要不符")


def download_update(version: str, directory: Path, current=__version__):
    _version(version)
    info, exe, checksum = _latest(current)
    if info["version"]!=version or not info["available"]:
        raise ValueError("所选版本已变化或不高于当前版本，请重新检查")
    raw = b"".join(_blocks(checksum["browser_download_url"],4096,checksum["size"]))
    _verify_asset(checksum,sha256(raw).hexdigest())
    record = re.fullmatch(r"([a-fA-F0-9]{64})  "+re.escape(info["name"])+r"(?:\r?\n)?", raw.decode("ascii"))
    if not record:
        raise ValueError("SHA-256 校验文件必须只包含本安装包的一条记录")
    expected = record[1].lower()
    _verify_asset(exe,expected)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / info["name"]
    digest = sha256()
    temporary = None
    try:
        with NamedTemporaryFile(dir=directory,prefix=".download-",suffix=".part",delete=False) as out:
            temporary = Path(out.name)
            for block in _blocks(exe["browser_download_url"],_MAX_EXE,exe["size"]):
                out.write(block)
                digest.update(block)
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest()!=expected:
            raise ValueError("SHA-256 不一致，下载文件已丢弃")
        with temporary.open("rb") as stream:
            if stream.read(2)!=b"MZ":
                raise ValueError("下载内容不是 Windows 可执行文件")
        temporary.replace(target)
        return dict(info,sha256=expected,path=str(target))
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def update_command(action, version=None):
    if not _busy.acquire(blocking=False):
        raise ValueError("已有更新任务正在执行")
    try:
        folder = settings_path().parent / "updates"
        if action=="check_update":
            return check_update()
        if action=="download_update":
            return download_update(version,folder)
        if action=="show_update" and folder.is_dir():
            os.startfile(str(folder))
            return {}
        raise ValueError("尚未下载更新")
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    finally:
        _busy.release()
