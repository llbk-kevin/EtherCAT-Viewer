"""启动器和只读环境检查共用的 Windows Python 运行依赖锁。"""
import re
from pathlib import Path


def runtime_versions(path: Path):
    versions = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        locked = re.fullmatch(r"([a-z0-9.-]+)==([^\s]+) --hash=sha256:[0-9a-f]{64}", line)
        if not locked or locked[1] in versions:
            raise ValueError(f"{path.name} 第 {number} 行缺少版本或 SHA-256，或依赖名重复")
        versions[locked[1]] = locked[2]
    if not versions:
        raise ValueError(f"{path.name} 未列出运行依赖")
    return versions
