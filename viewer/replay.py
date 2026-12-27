"""本地打开独立回放页，此入口不导入生产服务，也不创建主站。"""
from pathlib import Path
import sys
import webbrowser

from . import __version__
from .paths import data_root, frontend_root


def replay_path() -> Path:
    source = frontend_root() / "replay.html"
    if not source.is_file():
        raise FileNotFoundError("请先构建前端，或在已构建的控制页下载独立回放页。")
    if not getattr(sys, "frozen", False):
        return source
    # PyInstaller 进程退出后会清除解包目录。只把离线文件复制到用户数据目录。
    target = data_root() / "replay" / f"EtherCAT-Viewer-{__version__}.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=target.parent, delete=False) as out:
        path = Path(out.name)
        out.write(source.read_bytes())
    try:
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)
    return target


def main():
    file = replay_path()
    print("独立离线回放页", file)
    return 0 if webbrowser.open_new_tab(file.as_uri()) else 1


if __name__ == "__main__":
    sys.exit(main())
