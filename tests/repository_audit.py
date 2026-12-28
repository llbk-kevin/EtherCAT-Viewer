"""只读核算 Git 对象的原始字节。支持提交、暂存区和 PR 基线，不扫描用户的本地数据。"""
import argparse
from collections import Counter
import json
from pathlib import Path, PurePosixPath
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
MIB = 1024**2
COMPONENT_LIMIT, PR_LIMIT = 10*MIB, 20*MIB
VENDOR = ("viewer/native/third_party/", "viewer/static/vendor/")
ATTACHED = {"licenses/nlohmann-json-LICENSE.MIT": "nlohmann",
            "licenses/SOEM-LICENSE.txt": "soem", "licenses/GPL-2.0.txt": "soem",
            "viewer/static/vendor/LICENSE": "uplot"}


def git(*args, data=None):
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT, input=data)


def files(revision):
    staged = revision is None
    if staged:
        entries = git("ls-files", "--stage", "-z")
    else:
        tree = git("rev-parse", "--verify", "--end-of-options", revision+"^{tree}").decode("ascii").strip()
        entries = git("ls-tree", "-r", "-z", tree)
    objects = {}
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        head, path = entry.split(b"\t", 1)
        mode, second, third = head.split()
        if mode not in (b"100644", b"100755") or (staged and third != b"0"):
            raise ValueError("含链接、子模块或未解决的合并冲突，请单独核对")
        objects[path.decode("utf-8")] = second if staged else third
    batch = b"".join(oid+b"\n" for oid in objects.values())
    sizes = git("cat-file", "--batch-check=%(objectsize)", data=batch).splitlines()
    return {path: (oid, int(length)) for (path, oid), length in zip(objects.items(), sizes, strict=True)}


def component(path):
    if path in ATTACHED:
        return ATTACHED[path]
    for prefix in VENDOR:
        if path.startswith(prefix):
            return path[len(prefix):].split("/")[0]
    return None


def local_only(path):
    file = PurePosixPath(path.lower())
    if file.as_posix() == "tests/frontend/receipt-sequence.csv":
        return False  # 提交的合成教学样本。
    return (bool({"logs", "recordings", ".tooling", ".venv", "node_modules", "__pycache__",
                  ".pytest_cache"}.intersection(file.parts)) or file.parts[0] in {"build", "dist"}
            or file.name.startswith((".env", "settings.backup.", "settings-damaged-", "settings-before-"))
            or file.name == "settings.json"
            or file.suffix in {".csv", ".jsonl", ".pcap", ".pcapng", ".ecvt", ".etl", ".exe", ".msi",
                               ".zip", ".7z", ".rar", ".tar",
                               ".dll", ".pfx", ".p12", ".pem", ".key", ".dmp"})


def audit(current, base=None):
    counts, sizes, components, new = Counter(), Counter(), Counter(), Counter()
    review = []
    for path, (oid, length) in current.items():
        root, slash, _ = path.partition("/")
        directory = root if slash else "(root)"
        counts[directory] += 1
        sizes[directory] += length
        name = component(path)
        if name:
            components[name] += length
            if base is not None and (path not in base or base[path][0] != oid):
                new[name] += length
        if local_only(path):
            review.append(path)
    def totals(items):
        return dict(files=len(items), bytes=sum(size for _, size in items.values()))
    result = dict(total=totals(current),
                  directories={k: dict(files=counts[k], bytes=sizes[k]) for k in sorted(counts)},
                  subsets={folder: totals({p: v for p, v in current.items() if p.startswith(folder)})
                           for folder in ("viewer/native/third_party/", "docs/experiments/", "tests/experiments/")},
                  component_bytes=dict(components), local_paths=review)
    if base is not None:
        oversized = [k for k in new if components[k] > COMPONENT_LIMIT]
        result.update(base=totals(base), file_delta=len(current)-len(base),
                      byte_delta=result["total"]["bytes"]-totals(base)["bytes"],
                      new_vendor_bytes=dict(new), pr_vendor_bytes=sum(new.values()),
                      oversized=sorted(oversized), ask_first=bool(oversized or sum(new.values()) > PR_LIMIT))
    return result


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    source = cli.add_mutually_exclusive_group()
    source.add_argument("--head", default="HEAD", help="统计的 Git 修订，默认 HEAD")
    source.add_argument("--staged", action="store_true", help="按索引中的完整内容统计")
    cli.add_argument("--base", help="计算增量所用的 Git 修订，通常是 origin/main")
    args = cli.parse_args(argv)
    data = audit(files(None if args.staged else args.head), files(args.base) if args.base else None)
    print(json.dumps(data, indent=2, ensure_ascii=False))
    if data.get("ask_first"):
        print("::warning::第三方原件超过约定体积，请在提交或合并前核对用户同意记录。", file=sys.stderr)
    if data["local_paths"]:
        print("发现应留在本地的路径，请核对同步范围。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
