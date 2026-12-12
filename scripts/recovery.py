"""MediaFlow 离线备份、校验与恢复到新 data 目录。仅使用 Python 标准库。"""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DB = "mediaflow.db"


def version(root):
    source = (root / "app/config.py").read_text(encoding="utf-8-sig")
    match = re.search(r'(?m)^VERSION\s*=\s*["\']([\d.]+)', source)
    if not match:
        raise ValueError("无法确认目标源码版本")
    return "v" + match[1]


def digest(path):
    with path.open("rb") as f:
        h = sha256()
        for part in iter(lambda: f.read(1024 * 1024), b""):
            h.update(part)
        return h.hexdigest()


def inventory(root):
    if not root.is_dir():
        raise ValueError("找不到数据目录")
    items = {}
    for p in root.rglob("*"):
        if p.is_symlink() or getattr(p.lstat(), "st_file_attributes", 0) & 0x400:
            raise ValueError("不跨越链接或目录联接，请使用独立数据目录")
        if p.is_file():
            if p.name == ".env":
                raise ValueError("请单独保管 .env，勿将它放进数据目录")
            key = p.relative_to(root).as_posix()
            if key not in {DB + suffix for suffix in ("-shm", "-wal", "-journal")}:
                items[key] = digest(p)
    if DB not in items or (root / DB).stat().st_size == 0:
        raise ValueError("缺少有效的 mediaflow.db，已停止")
    return items


def check_db(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite 快速检查未通过")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"tasks", "season_records"} <= tables:
            raise ValueError("文件不含 MediaFlow 所需的基础表")


def ensure_new(src, dest):
    if dest == src or src in dest.parents or dest.exists():
        raise ValueError("目标必须是尚不存在的新目录，且不得放在源目录内")
    dest.mkdir(parents=True, exist_ok=False)


def backup(data, out, source):
    ver = version(source)
    files = inventory(data)
    if ROOT == out or ROOT in out.parents or source == out or source in out.parents:
        raise ValueError("备份包含私人数据，请使用项目目录以外的位置")
    ensure_new(data, out)
    target = out / "data"
    target.mkdir()
    # SQLite backup API 会包含已提交的 WAL 页。源文件仅以只读方式打开。
    with closing(sqlite3.connect((data / DB).as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(target / DB)) as dst:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
    check_db(target / DB)
    for key in files:
        if key != DB:
            (target / key).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(data / key, target / key)
    saved = inventory(target)
    if any(saved.get(k) != h for k, h in files.items() if k != DB) or inventory(data) != files:
        raise ValueError("数据发生变化，请停服后备份到另一个新目录")
    revision = ""
    try:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source,
                                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8").strip()
    except (OSError, subprocess.CalledProcessError):
        pass
    manifest = {"format": 1, "version": ver, "commit": revision, "sha256": saved}
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    verify(out)


def verify(folder):
    meta = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    data = folder / "data"
    if any((data / (DB + ext)).exists() for ext in ("-wal", "-shm", "-journal")):
        raise ValueError("备份被打开或有未核实的数据库附属文件，请换用未运行过的备份")
    if meta.get("format") != 1 or inventory(data) != meta.get("sha256"):
        raise ValueError("备份清单或文件校验不一致")
    check_db(data / DB)
    print("校验通过", meta["version"], meta.get("commit", ""), "文件数", len(meta["sha256"]))
    return meta


def restore(folder, dest, source):
    meta = verify(folder)
    if meta["version"] != version(source):
        raise ValueError("快照与目标软件版本不同，请先取回匹配源码，再从匹配版本升级")
    ensure_new(folder, dest)
    for key in meta["sha256"]:
        (dest / key).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(folder / "data" / key, dest / key)
    if inventory(dest) != meta["sha256"]:
        raise ValueError("恢复后的文件校验未通过，请勿启动")
    check_db(dest / DB)
    print("已恢复至", dest, "。请单独核对配置、挂载和端口后再启动。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    b = commands.add_parser("backup", help="停服后备份到项目外的新目录")
    b.add_argument("--data", type=Path, required=True)
    b.add_argument("--out", type=Path, required=True)
    v = commands.add_parser("verify", help="验证备份")
    v.add_argument("folder", type=Path)
    r = commands.add_parser("restore", help="从匹配版本的备份恢复到新目录")
    r.add_argument("folder", type=Path)
    r.add_argument("--data", type=Path, required=True)
    for sub in (r, b):
        sub.add_argument("--source", type=Path, default=ROOT, help="对应版本源码根目录")
    a = parser.parse_args()
    if a.action == "backup":
        backup(a.data.resolve(), a.out.resolve(), a.source.resolve())
    elif a.action == "verify":
        verify(a.folder.resolve())
    else:
        restore(a.folder.resolve(), a.data.resolve(), a.source.resolve())


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, KeyError) as exc:
        sys.exit(f"操作未完成，请保留原件并检查路径。{exc}")
