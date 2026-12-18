#!/usr/bin/env python3
"""PersonalFiction BooksList：同步月度索引并校验格式。

用法：
  python .github/scripts/bookslist.py --validate-only
  python .github/scripts/bookslist.py --before <旧提交SHA> --after <新提交SHA>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

OWNER = "LiueCreater"
REPO = "PersonalFiction"
BRANCH = "main"
RAW_BASE = f"https://raw.githubusercontent.com/{OWNER}/{REPO}/refs/heads/{BRANCH}/"

SCHEMA_VERSION = 1
TIMEZONE = "Asia/Shanghai"
TIMEZONE_NOTE = "北京时间（UTC+8）"
BJ = timezone(timedelta(hours=8))

ALLOWED_EXTS = {".txt", ".epub", ".azw3", ".pdf", ".html", ".mobi", ".md"}
MONTH_RE = re.compile(r"^List(\d{4})(0[1-9]|1[0-2])\.json$")
TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")

TOP_KEYS = ["schemaVersion", "timezone", "timezoneNote", "month", "items"]
ITEM_KEYS = ["filename", "size", "location", "rawlink", "uploadtime", "updatetime"]

ROOT = Path.cwd()
BOOKS_DIR = ROOT / "BooksList"


class BooksListError(Exception):
    pass


def run_git(*args: str) -> bytes:
    proc = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        message = proc.stderr.decode("utf-8", "replace").strip()
        raise BooksListError(f"git {' '.join(args)} 失败：{message}")
    return proc.stdout


def git_text(*args: str) -> str:
    return run_git(*args).decode("utf-8", "replace").strip()


def to_beijing(value: str) -> str:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def parse_record_time(value: str) -> datetime:
    if not isinstance(value, str) or not TIME_RE.match(value):
        raise BooksListError(f"时间格式错误：{value!r}")
    dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S+08:00").replace(tzinfo=BJ)
    if dt.strftime("%Y-%m-%dT%H:%M:%S+08:00") != value:
        raise BooksListError(f"时间不合法：{value!r}")
    return dt


def is_valid_rel_path(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if value.startswith("/") or value.startswith("./") or "\\" in value:
        return False
    if value.endswith("/"):
        return False
    if PurePosixPath(value).as_posix() != value:
        return False
    parts = value.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def raw_link(location: str) -> str:
    return RAW_BASE + quote(location, safe="/")


def actual_file_size(path: Path) -> int:
    """返回原文件字节数；LFS 指针文件读取其中的 size 字段。"""
    stat_size = path.stat().st_size
    data = b""
    if 0 < stat_size <= 1024:
        with path.open("rb") as fh:
            data = fh.read(1024)
    if data.startswith(b"version https://git-lfs.github.com/spec/v1"):
        for line in data.splitlines():
            if line.startswith(b"size "):
                try:
                    return int(line.split()[1])
                except (IndexError, ValueError) as exc:
                    raise BooksListError(f"无法解析 LFS 指针：{path}") from exc
        raise BooksListError(f"LFS 指针缺少 size：{path}")
    return stat_size


def load_bookdirs() -> list[str]:
    path = BOOKS_DIR / "bookdirs.json"
    if not path.is_file():
        raise BooksListError("缺少 BooksList/bookdirs.json")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BooksListError(f"bookdirs.json 不是合法 JSON：{exc}") from exc
    if not isinstance(doc, dict):
        raise BooksListError("bookdirs.json 顶层必须是对象")
    expected = {"schemaVersion", "timezone", "timezoneNote", "directories"}
    if set(doc.keys()) != expected:
        raise BooksListError(f"bookdirs.json 字段必须为：{sorted(expected)}")
    if doc["schemaVersion"] != SCHEMA_VERSION:
        raise BooksListError("bookdirs.json 的 schemaVersion 必须为 1")
    if doc["timezone"] != TIMEZONE or doc["timezoneNote"] != TIMEZONE_NOTE:
        raise BooksListError("bookdirs.json 的时区必须为北京时间（Asia/Shanghai）")
    dirs = doc["directories"]
    if not isinstance(dirs, list) or not dirs:
        raise BooksListError("bookdirs.json 的 directories 必须是非空数组")
    seen: set[str] = set()
    for item in dirs:
        if not isinstance(item, str) or not is_valid_rel_path(item):
            raise BooksListError(f"书籍目录路径不合法：{item!r}")
        if item == "BooksList" or item.startswith("BooksList/"):
            raise BooksListError("BooksList 目录本身不能登记为书籍目录")
        if item in seen:
            raise BooksListError(f"书籍目录重复：{item}")
        seen.add(item)
        target = ROOT / item
        if not target.is_dir():
            raise BooksListError(f"书籍目录不存在：{item}")
    return dirs


def under_bookdir(location: str, dirs: list[str]) -> bool:
    return any(location.startswith(d + "/") for d in dirs)


def is_book_location(location: str, dirs: list[str]) -> bool:
    if not is_valid_rel_path(location) or not under_bookdir(location, dirs):
        return False
    if Path(location).suffix.lower() not in ALLOWED_EXTS:
        return False
    return (ROOT / location).is_file()


def iter_book_files(dirs: list[str]) -> list[str]:
    found: list[str] = []
    for directory in dirs:
        base = ROOT / directory
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(ROOT).as_posix()
            if path.suffix.lower() in ALLOWED_EXTS:
                found.append(rel)
    return sorted(set(found))


def empty_document(month: str) -> dict:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "timezone": TIMEZONE,
        "timezoneNote": TIMEZONE_NOTE,
        "month": month,
        "items": [],
    }


def month_key_from_file(path: Path) -> str:
    match = MONTH_RE.match(path.name)
    if not match:
        raise BooksListError(f"非法月度索引文件名：{path.name}")
    return f"{match.group(1)}-{match.group(2)}"


def month_file(month: str) -> Path:
    return BOOKS_DIR / f"List{month.replace('-', '')}.json"


def item_sort_key(item: dict) -> tuple[str, str]:
    return (item["filename"], item["location"])


class IndexStore:
    def __init__(self) -> None:
        self.files: dict[str, dict] = {}
        self.loc_to_month: dict[str, str] = {}
        self.dirty: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not BOOKS_DIR.is_dir():
            BOOKS_DIR.mkdir(parents=True, exist_ok=True)
        for path in sorted(BOOKS_DIR.iterdir()):
            if not path.is_file() or not MONTH_RE.match(path.name):
                continue
            month = month_key_from_file(path)
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise BooksListError(f"{path.name} 不是合法 JSON：{exc}") from exc
            if not isinstance(doc, dict):
                raise BooksListError(f"{path.name} 顶层必须是对象")
            if set(doc.keys()) != set(TOP_KEYS):
                raise BooksListError(f"{path.name} 的头部字段不合法")
            if doc.get("month") != month:
                raise BooksListError(f"{path.name} 的 month 与文件名不一致")
            if doc.get("schemaVersion") != SCHEMA_VERSION:
                raise BooksListError(f"{path.name} 的 schemaVersion 必须为 1")
            if doc.get("timezone") != TIMEZONE or doc.get("timezoneNote") != TIMEZONE_NOTE:
                raise BooksListError(f"{path.name} 的时区必须为北京时间（Asia/Shanghai）")
            items = doc.get("items")
            if not isinstance(items, list):
                raise BooksListError(f"{path.name} 的 items 必须是数组")
            self.files[month] = doc
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("location"), str):
                    raise BooksListError(f"{path.name} 中存在非法条目")
                loc = item["location"]
                if loc in self.loc_to_month:
                    raise BooksListError(f"location 重复：{loc}")
                self.loc_to_month[loc] = month

    def ensure_month(self, month: str) -> None:
        if month not in self.files:
            self.files[month] = empty_document(month)
            self.dirty.add(month)

    def add_item_to_month(self, item: dict, month: str) -> None:
        self.ensure_month(month)
        if item["location"] in self.loc_to_month:
            raise BooksListError(f"location 重复：{item['location']}")
        self.files[month]["items"].append(item)
        self.loc_to_month[item["location"]] = month
        self.dirty.add(month)

    def remove_location(self, location: str) -> dict | None:
        month = self.loc_to_month.pop(location, None)
        if month is None:
            return None
        doc = self.files[month]
        removed = None
        kept = []
        for item in doc["items"]:
            if item.get("location") == location and removed is None:
                removed = item
            else:
                kept.append(item)
        doc["items"] = kept
        self.dirty.add(month)
        return removed

    def touch_location(self, location: str, updatetime: str, size: int) -> None:
        month = self.loc_to_month.get(location)
        if month is None:
            return
        for item in self.files[month]["items"]:
            if item.get("location") == location:
                item["size"] = size
                item["updatetime"] = updatetime
                self.dirty.add(month)
                return

    def write_dirty(self) -> list[str]:
        written: list[str] = []
        for month in sorted(self.dirty):
            doc = self.files[month]
            doc["items"] = sorted(doc["items"], key=item_sort_key)
            path = month_file(month)
            text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            old = path.read_text(encoding="utf-8") if path.exists() else None
            if old != text:
                path.write_text(text, encoding="utf-8")
                written.append(path.name)
        return written


def make_item(location: str, uploadtime: str, updatetime: str) -> dict:
    filename = PurePosixPath(location).name
    return {
        "filename": filename,
        "size": actual_file_size(ROOT / location),
        "location": location,
        "rawlink": raw_link(location),
        "uploadtime": uploadtime,
        "updatetime": updatetime,
    }


def git_commit_author_time(sha: str) -> str:
    value = git_text("show", "-s", "--format=%aI", sha)
    if not value:
        raise BooksListError(f"无法读取提交时间：{sha}")
    return to_beijing(value.splitlines()[0])


def last_touch_time(location: str, after: str) -> str:
    out = git_text("--literal-pathspecs", "log", "-1", "--format=%aI", after, "--", location)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return to_beijing(lines[0]) if lines else git_commit_author_time(after)


def first_upload_time(location: str, after: str) -> str:
    out = git_text("--literal-pathspecs", "log", "--follow", "--format=%aI", after, "--", location)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return to_beijing(lines[-1]) if lines else git_commit_author_time(after)


def get_diff_events(before: str, after: str) -> list[tuple[str, str, str | None]]:
    if not before or set(before.strip()) == {"0"}:
        return []
    raw = run_git("diff", "--name-status", "-z", "-M", "--no-ext-diff", before, after)
    parts = raw.split(b"\0")
    events: list[tuple[str, str, str | None]] = []
    i = 0
    while i < len(parts):
        token = parts[i]
        i += 1
        if not token:
            continue
        status = token.decode("utf-8", "surrogateescape")
        code = status[0]
        if code in ("R", "C"):
            if i + 1 >= len(parts):
                raise BooksListError("无法解析 git diff 输出")
            old = parts[i].decode("utf-8", "surrogateescape")
            new = parts[i + 1].decode("utf-8", "surrogateescape")
            i += 2
            events.append((code, old, new))
        else:
            if i >= len(parts):
                raise BooksListError("无法解析 git diff 输出")
            path = parts[i].decode("utf-8", "surrogateescape")
            i += 1
            events.append((code, path, None))
    return events


def add_new_location(store: IndexStore, location: str, after: str) -> None:
    upload = first_upload_time(location, after)
    update = last_touch_time(location, after)
    if parse_record_time(update) < parse_record_time(upload):
        update = upload
    item = make_item(location, upload, update)
    store.add_item_to_month(item, upload[:7])


def process_events(store: IndexStore, dirs: list[str], events: list[tuple[str, str, str | None]], after: str) -> None:
    for code, old, new in events:
        if code == "R":
            assert new is not None
            if is_book_location(new, dirs):
                old_item = store.remove_location(old)
                if old_item is not None:
                    if new in store.loc_to_month:
                        store.remove_location(new)
                    month = old_item["uploadtime"][:7]
                    update = last_touch_time(new, after)
                    if parse_record_time(update) < parse_record_time(old_item["uploadtime"]):
                        update = old_item["uploadtime"]
                    store.add_item_to_month(
                        make_item(new, old_item["uploadtime"], update), month
                    )
                else:
                    if new not in store.loc_to_month:
                        add_new_location(store, new, after)
            else:
                store.remove_location(old)
        elif code == "C":
            assert new is not None
            if is_book_location(new, dirs) and new not in store.loc_to_month:
                add_new_location(store, new, after)
        elif code == "A":
            location = old
            if is_book_location(location, dirs):
                if location in store.loc_to_month:
                    store.touch_location(
                        location,
                        last_touch_time(location, after),
                        actual_file_size(ROOT / location),
                    )
                else:
                    add_new_location(store, location, after)
            else:
                store.remove_location(location)
        elif code in ("M", "T"):
            location = old
            if is_book_location(location, dirs):
                if location in store.loc_to_month:
                    store.touch_location(
                        location,
                        last_touch_time(location, after),
                        actual_file_size(ROOT / location),
                    )
                else:
                    add_new_location(store, location, after)
            else:
                store.remove_location(location)
        elif code == "D":
            store.remove_location(old)
        else:
            raise BooksListError(f"不支持的 git diff 状态：{code}")


def reconcile_all(store: IndexStore, dirs: list[str], after: str) -> None:
    current = set(iter_book_files(dirs))
    for location in list(store.loc_to_month):
        if location not in current:
            store.remove_location(location)
    for location in sorted(current):
        if location not in store.loc_to_month:
            add_new_location(store, location, after)


def validate_all(dirs: list[str]) -> None:
    seen: dict[str, str] = {}
    month_paths = [
        p for p in sorted(BOOKS_DIR.iterdir())
        if p.is_file() and MONTH_RE.match(p.name)
    ] if BOOKS_DIR.is_dir() else []
    for path in month_paths:
        month = month_key_from_file(path)
        raw = path.read_text(encoding="utf-8")
        if raw.startswith("\ufeff"):
            raise BooksListError(f"{path.name} 不能包含 BOM")
        if not raw.endswith("\n"):
            raise BooksListError(f"{path.name} 文件末尾必须保留换行")
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BooksListError(f"{path.name} 不是合法 JSON：{exc}") from exc
        if not isinstance(doc, dict):
            raise BooksListError(f"{path.name} 顶层必须是对象")
        if list(doc.keys()) != TOP_KEYS:
            raise BooksListError(f"{path.name} 的头部字段或字段顺序不正确")
        if doc["schemaVersion"] != SCHEMA_VERSION:
            raise BooksListError(f"{path.name} 的 schemaVersion 必须为 1")
        if doc["timezone"] != TIMEZONE or doc["timezoneNote"] != TIMEZONE_NOTE:
            raise BooksListError(f"{path.name} 的时区必须为北京时间（Asia/Shanghai）")
        if doc["month"] != month:
            raise BooksListError(f"{path.name} 的 month 与文件名不一致")
        items = doc["items"]
        if not isinstance(items, list):
            raise BooksListError(f"{path.name} 的 items 必须是数组")
        last_key = None
        for idx, item in enumerate(items):
            label = f"{path.name} 第 {idx + 1} 项"
            if not isinstance(item, dict):
                raise BooksListError(f"{label} 必须是对象")
            if list(item.keys()) != ITEM_KEYS:
                raise BooksListError(f"{label} 字段必须依次为 {ITEM_KEYS}")
            filename = item["filename"]
            size = item["size"]
            location = item["location"]
            link = item["rawlink"]
            upload = item["uploadtime"]
            update = item["updatetime"]
            if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename:
                raise BooksListError(f"{label} 的 filename 不合法")
            if not is_valid_rel_path(location):
                raise BooksListError(f"{label} 的 location 不合法：{location!r}")
            if not under_bookdir(location, dirs):
                raise BooksListError(f"{label} 的文件不在已登记书籍目录：{location}")
            if PurePosixPath(location).name != filename:
                raise BooksListError(f"{label} 的 filename 与 location 不一致：{location}")
            ext = PurePosixPath(location).suffix.lower()
            if ext not in ALLOWED_EXTS:
                raise BooksListError(f"{label} 扩展名不在允许列表：{location}")
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise BooksListError(f"{label} 的 size 必须是非负整数：{size!r}")
            disk = ROOT / location
            if not disk.is_file():
                raise BooksListError(f"{label} 文件不存在：{location}")
            real_size = actual_file_size(disk)
            if size != real_size:
                raise BooksListError(f"{label} 的 size={size} 与实际大小 {real_size} 不一致")
            if link != raw_link(location):
                raise BooksListError(f"{label} 的 rawlink 与 location 不一致")
            upload_dt = parse_record_time(upload)
            update_dt = parse_record_time(update)
            if update_dt < upload_dt:
                raise BooksListError(f"{label} 的 uploadtime 晚于 updatetime")
            upload_month = upload_dt.astimezone(BJ).strftime("%Y-%m")
            if upload_month != month:
                raise BooksListError(f"{label} 的 uploadtime 不属于 {month}")
            if location in seen:
                raise BooksListError(f"location 在多个索引中重复：{location}")
            seen[location] = path.name
            key = item_sort_key(item)
            if last_key is not None and key < last_key:
                raise BooksListError(f"{path.name} 的 items 排序不正确（filename 后 location 升序）")
            last_key = key
    current = set(iter_book_files(dirs))
    missing = sorted(current - set(seen))
    if missing:
        raise BooksListError("以下书籍尚未收录进索引：" + "、".join(missing))
    extra = sorted(set(seen) - current)
    if extra:
        raise BooksListError("索引中存在仓库里不存在的文件：" + "、".join(extra))


def main() -> int:
    global ROOT, BOOKS_DIR
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--before", default=os.environ.get("BEFORE_SHA", ""))
    parser.add_argument("--after", default=os.environ.get("AFTER_SHA", "HEAD"))
    parser.add_argument("--root", default=os.environ.get("GITHUB_WORKSPACE", os.getcwd()))
    args = parser.parse_args()

    ROOT = Path(args.root).resolve()
    BOOKS_DIR = ROOT / "BooksList"
    if not BOOKS_DIR.is_dir():
        raise BooksListError(f"找不到 BooksList 目录：{BOOKS_DIR}")

    after = args.after or "HEAD"
    dirs = load_bookdirs()

    if args.validate_only:
        validate_all(dirs)
        print("BooksList 校验通过。")
        return 0

    store = IndexStore()
    events = get_diff_events(args.before, after)
    if events:
        process_events(store, dirs, events, after)
    reconcile_all(store, dirs, after)
    written = store.write_dirty()
    validate_all(dirs)
    if written:
        print("已更新：" + "、".join(written))
    else:
        print("BooksList 无内容变化，校验通过。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BooksListError as exc:
        print(f"BooksList 处理失败：{exc}", file=sys.stderr)
        sys.exit(1)
