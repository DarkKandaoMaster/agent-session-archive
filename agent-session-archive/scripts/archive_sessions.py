r"""在 Windows 上归档 Claude Code 和 Codex 旧会话，保留相对路径。
    python archive_sessions.py plan --home C:\Users\me --dest E:\me --days 30
    python archive_sessions.py move --home C:\Users\me --dest E:\me --days 30 --manifest archive.csv --yes
    python archive_sessions.py verify --home C:\Users\me --dest E:\me --manifest archive.csv
"""

import argparse
import csv
import ctypes as ct
import datetime as dt
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import time
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from pathlib import Path

if os.name != "nt":
    sys.exit("此脚本需要 Windows。")

import msvcrt

try:
    import zstandard as zstd
except ImportError:
    zstd = None

UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
ROLLOUT = re.compile(r"rollout-.*\.jsonl(?:\.zst)?")
CATEGORIES = ("Claude projects", "Claude file-history", "Codex sessions", "Codex archived_sessions")
INDEX_FILES = {"state_5.sqlite", "thread_history_1.sqlite", "session_index.jsonl", "history.jsonl"}
WINDOWS_EPOCH = 116444736000000000
BLOCK = 1024 * 1024
PREFIX = "\\\\?\\"
INVALID_HANDLE = ct.c_void_p(-1).value
kernel = ct.WinDLL("kernel32", use_last_error=True)
ktm = ct.WinDLL("ktmw32", use_last_error=True)


def api(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


create_transaction = api(ktm, "CreateTransaction", wt.HANDLE, ct.c_void_p, ct.c_void_p,
                         wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPWSTR)
commit_transaction = api(ktm, "CommitTransaction", wt.BOOL, wt.HANDLE)
rollback_transaction = api(ktm, "RollbackTransaction", wt.BOOL, wt.HANDLE)
close_handle = api(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
create_file = api(kernel, "CreateFileTransactedW", wt.HANDLE, wt.LPCWSTR, wt.DWORD,
                  wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE,
                  wt.HANDLE, ct.c_void_p, ct.c_void_p)
open_file = api(kernel, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD,
                ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
set_information = api(kernel, "SetFileInformationByHandle", wt.BOOL, wt.HANDLE,
                      ct.c_int, ct.c_void_p, wt.DWORD)
set_file_time = api(kernel, "SetFileTime", wt.BOOL, wt.HANDLE, ct.c_void_p,
                    ct.c_void_p, ct.POINTER(wt.FILETIME))
get_file_time = api(kernel, "GetFileTime", wt.BOOL, wt.HANDLE, ct.c_void_p,
                    ct.c_void_p, ct.POINTER(wt.FILETIME))
get_volume = api(kernel, "GetVolumeInformationW", wt.BOOL, wt.LPCWSTR, ct.c_void_p,
                 wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p, ct.c_void_p,
                 ct.c_void_p, wt.DWORD)


class Stop(Exception):
    pass


class Skip(Exception):
    pass


class Transaction:
    def __enter__(self):
        self.handle = create_transaction(None, None, 0, 0, 0, 0, None)
        if self.handle == INVALID_HANDLE:
            raise ct.WinError(ct.get_last_error())
        self.committed = False
        return self

    def __exit__(self, *_):
        if not self.committed:
            rollback_transaction(self.handle)
        close_handle(self.handle)

    def commit(self):
        if not commit_transaction(self.handle):
            raise ct.WinError(ct.get_last_error())
        self.committed = True

    def open(self, path, writing=False, updating=False, deleting=False):
        access = 0x40000000 if writing or updating else 0x80000000
        if deleting:
            access |= 0x10000  # DELETE
        share = 0 if writing or updating else 1 if deleting else 5
        handle = create_file(long(path), access, share, None, 1 if writing else 3,
                             0x08200080, None, self.handle, None, None)
        if handle == INVALID_HANDLE:
            error = ct.WinError(ct.get_last_error())
            raise OSError(error.errno, error.strerror, str(path), error.winerror)
        return handle_stream(handle, writing or updating)


def set_delete(stream):
    disposition = wt.BOOL(1)
    if not set_information(msvcrt.get_osfhandle(stream.fileno()), 4, ct.byref(disposition),
                           ct.sizeof(disposition)):
        raise ct.WinError(ct.get_last_error())


def stream_mtime(stream):
    value = wt.FILETIME()
    if not get_file_time(msvcrt.get_osfhandle(stream.fileno()), None, None, ct.byref(value)):
        raise ct.WinError(ct.get_last_error())
    return (((value.dwHighDateTime << 32) | value.dwLowDateTime) - WINDOWS_EPOCH) * 100


def stamp_stream(stream, modified):
    ticks = modified // 100 + WINDOWS_EPOCH
    value = wt.FILETIME(ticks & 0xffffffff, ticks >> 32)
    if not set_file_time(msvcrt.get_osfhandle(stream.fileno()), None, None, ct.byref(value)):
        raise ct.WinError(ct.get_last_error())



class StreamData(ct.Structure):
    _fields_ = [("size", ct.c_longlong), ("name", ct.c_wchar * 296)]


stream_args = (wt.LPCWSTR, ct.c_int, ct.POINTER(StreamData), wt.DWORD)
first_stream = api(kernel, "FindFirstStreamW", wt.HANDLE, *stream_args)
first_tx_stream = api(kernel, "FindFirstStreamTransactedW", wt.HANDLE, *stream_args, wt.HANDLE)
next_stream = api(kernel, "FindNextStreamW", wt.BOOL, wt.HANDLE, ct.POINTER(StreamData))
find_close = api(kernel, "FindClose", wt.BOOL, wt.HANDLE)
volume_path = api(kernel, "GetVolumePathNameW", wt.BOOL, wt.LPCWSTR, wt.LPWSTR, wt.DWORD)


def named_streams(path, transaction=None):
    data = StreamData()
    args = (long(path), 0, ct.byref(data), 0)
    handle = first_tx_stream(*args, transaction.handle) if transaction else first_stream(*args)
    if handle == INVALID_HANDLE:
        # ERROR_HANDLE_EOF is the documented "no streams found" result.
        if ct.get_last_error() == 38:
            return {}
        raise ct.WinError(ct.get_last_error())
    result = {}
    try:
        while True:
            name = data.name
            if name != "::$DATA":
                if not re.fullmatch(r":[^:\\/\x00]+:\$DATA", name):
                    raise Skip(f"无法识别数据流 {path}{name}")
                result[name[1:-6]] = data.size
            if not next_stream(handle, ct.byref(data)):
                if ct.get_last_error() != 38:
                    raise ct.WinError(ct.get_last_error())
                return result
    finally:
        find_close(handle)


def long(path):
    value = str(path)
    if value.startswith(PREFIX):
        return value
    if value.startswith("\\\\"):
        return PREFIX + "UNC\\" + value[2:]
    return PREFIX + value


def absolute(path):
    value = os.fspath(path)
    if value.startswith(PREFIX + "UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith(PREFIX):
        value = value[4:]
    return Path(os.path.abspath(value))


def metadata(path):
    return os.stat(long(path), follow_symlinks=False)


def checked(path, directory):
    meta = metadata(path)
    mode_ok = stat.S_ISDIR(meta.st_mode) if directory else stat.S_ISREG(meta.st_mode)
    if not mode_ok or meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise Skip(f"路径类型不符或为重解析点 {path}")
    return meta


def check_parents(path):
    for parent in reversed((path, *path.parents)):
        checked(parent, True)


def entries(path, missing_ok=False):
    try:
        checked(path, True)
        with os.scandir(long(path)) as scan:
            return sorted(scan, key=lambda item: item.name.casefold())
    except FileNotFoundError:
        if not missing_ok:
            raise
        return []


def tree(path, protect=False):
    meta = metadata(path)
    if meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise Skip(f"遇到重解析点 {path}")
    directory = stat.S_ISDIR(meta.st_mode)
    name = path.name.casefold()
    if protect and ((name == "memory" and directory) or name in INDEX_FILES):
        raise Skip(f"会话内含受保护路径 {path}")
    if not directory and not stat.S_ISREG(meta.st_mode):
        raise Skip(f"不是普通文件 {path}")
    yield path, meta, directory
    if directory:
        for item in entries(path):
            yield from tree(path / item.name, protect)


def uuid_prefix(name):
    match = UUID.match(name)
    return match[0].lower() if match else None


@dataclass(frozen=True)
class File:
    path: Path
    category: int
    size: int
    mtime: int
    inode: int


@dataclass(frozen=True)
class Group:
    category: int
    name: str
    path: Path
    files: tuple
    dirs: tuple
    has_history: bool = False


def file_info(path, category, meta):
    return File(path, category, meta.st_size, meta.st_mtime_ns, meta.st_ino)


def collect(roots, category):
    files, dirs = [], []
    for root in roots:
        for path, meta, directory in tree(root, protect=True):
            if directory:
                dirs.append(path)
            else:
                files.append(file_info(path, category, meta))
    return tuple(files), tuple(dirs)


def claude_root(root):
    base = root / ".claude"
    try:
        checked(base, True)
    except FileNotFoundError:
        return None
    return base


def claude_groups(root):
    base = claude_root(root)
    if base is None:
        return
    for item in entries(base / "projects", missing_ok=True):
        if not item.is_dir(follow_symlinks=False):
            continue
        project = base / "projects" / item.name
        by_id = {}
        for child in entries(project):
            if session := uuid_prefix(child.name):
                by_id.setdefault(session, []).append(project / child.name)
        for session, paths in by_id.items():
            yield project, session, paths


def running(home):
    active = set()
    base = claude_root(home)
    if base is None:
        return active
    folder = base / "sessions"
    for item in entries(folder, missing_ok=True):
        if not item.name.lower().endswith(".json"):
            continue
        path = folder / item.name
        for attempt in range(3):
            try:
                checked(path, False)
                with open(long(path), encoding="utf-8-sig") as stream:
                    record = json.load(stream)
                if not isinstance(record, dict):
                    raise ValueError("登记记录不是 JSON 对象")
                session = record.get("sessionId")
                if isinstance(session, str):
                    active.add(session.lower())
                break
            except FileNotFoundError:
                break
            except (OSError, ValueError, Skip) as exc:
                if attempt == 2:
                    raise Stop(f"无法读取运行中会话登记 {path}：{exc}") from exc
                time.sleep(0.05)
    return active


def claude_files(home, project, session, roots):
    files, dirs = collect(roots, 0)
    history_base = home / ".claude" / "file-history"
    has_history = False
    try:
        checked(history_base, True)
        checked(history_base / session, True)
    except FileNotFoundError:
        pass
    else:
        extra_files, extra_dirs = collect((history_base / session,), 1)
        files += extra_files
        dirs += extra_dirs
        has_history = True
    return Group(0, session, project, files, dirs, has_history)


def codex_files(root):
    base = root / ".codex"
    try:
        checked(base, True)
    except FileNotFoundError:
        return
    for category, name, levels in ((2, "sessions", (4, 2, 2)), (3, "archived_sessions", ())):
        folders = [base / name]
        for width in levels:
            folders = [folder / item.name for folder in folders
                       for item in entries(folder, missing_ok=True)
                       if re.fullmatch(r"[0-9]{" + str(width) + "}", item.name)
                       and item.is_dir(follow_symlinks=False)]
        for folder in folders:
            for item in entries(folder, missing_ok=True):
                if ROLLOUT.fullmatch(item.name) and item.is_file(follow_symlinks=False):
                    yield category, folder / item.name


def epoch_ns(timestamp):
    utc = timestamp.astimezone(dt.timezone.utc).replace(tzinfo=None)
    delta = utc - dt.datetime(1970, 1, 1)
    return (delta.days * 86400 + delta.seconds) * 10**9 + delta.microseconds * 1000


def timestamp_ns(value):
    if not isinstance(value, str):
        raise ValueError("时间戳不是字符串")
    fraction = re.search(r"[.,]([0-9]+)", value)
    iso = value[:-1] + "+00:00" if value.endswith("Z") else value
    if fraction:
        iso = iso[:fraction.start()] + "." + fraction[1][:6].ljust(6, "0") + iso[fraction.end():]
    timestamp = dt.datetime.fromisoformat(iso)
    if timestamp.tzinfo is None:
        raise ValueError(f"时间戳缺少时区 {value}")
    result = epoch_ns(timestamp)
    if fraction:
        result += int(fraction[1][6:9].ljust(3, "0"))
    return result


def format_mtime(ns):
    stamp = dt.datetime.fromtimestamp(ns // 10**9, dt.timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S") + f".{ns % 10**9:09d}Z"


def compressed_chunks(source):
    # stream_reader can reach EOF without reporting a truncated final frame.
    decoder = None
    found = False
    while chunk := source.read(1024):
        pending = chunk
        while pending:
            if decoder is None:
                decoder = zstd.ZstdDecompressor().decompressobj()
            data = decoder.decompress(pending)
            if data:
                yield data
            pending = decoder.unused_data
            if decoder.eof:
                found = True
                decoder = None
    if decoder is not None or not found:
        raise ValueError("zstd 帧不完整")


def chunk_lines(chunks):
    partial = bytearray()
    for chunk in chunks:
        cut = chunk.rfind(b"\n")
        if cut < 0:
            partial.extend(chunk)
            continue
        complete = chunk[:cut].split(b"\n")
        partial.extend(complete[0])
        yield bytes(partial)
        yield from complete[1:]
        partial = bytearray(chunk[cut + 1:])
    if partial:
        yield bytes(partial)


def activity_lines(lines):
    for line in lines:
        if b'"timestamp"' not in line and b'\\u' not in line:
            continue
        record = json.loads(line)
        if isinstance(record, dict) and "timestamp" in record:
            yield record.get("type"), record["timestamp"]


def claude_old(files, cutoff):
    last_dialogue = last_any = None
    for file in files:
        if file.path.suffix.lower() != ".jsonl":
            continue
        with open(long(file.path), "rb") as source:
            for kind, timestamp in activity_lines(source):
                if not isinstance(timestamp, str) or not timestamp.endswith("Z"):
                    continue
                stamp = timestamp_ns(timestamp)
                if kind in ("user", "assistant"):
                    if stamp >= cutoff:
                        return False
                    last_dialogue = stamp if last_dialogue is None else max(last_dialogue, stamp)
                last_any = stamp if last_any is None else max(last_any, stamp)
    activity = last_dialogue if last_dialogue is not None else last_any
    if activity is None:
        activity = max(file.mtime for file in files)
    return activity < cutoff


def codex_old(file, cutoff):
    compressed = file.path.suffix == ".zst"
    if compressed and zstd is None:
        return file.mtime < cutoff
    try:
        with open(long(file.path), "rb") as source:
            lines = chunk_lines(compressed_chunks(source)) if compressed else source
            last = None
            found = False
            for _, last in activity_lines(lines):
                found = True
        if found:
            return timestamp_ns(last) < cutoff
    except (OSError, ValueError, *ZSTD_ERRORS) as exc:
        print(f"警告：读取时间戳失败，改用 mtime | {file.path} | {exc}")
    return file.mtime < cutoff


ZSTD_ERRORS = (zstd.ZstdError,) if zstd is not None else ()


def snapshot(home, cutoff, selected, excluded):
    groups = []
    errors = 0
    if "claude" in selected:
        active = running(home)
        units = list(claude_groups(home))
        counts = Counter(session for _, session, _ in units)
        for project, session, roots in units:
            if session in active or session in excluded:
                print(f"跳过 {'正在运行' if session in active else '被排除'} | {roots[0]}")
                continue
            try:
                group = claude_files(home, project, session, roots)
                conversation = [file for file in group.files if file.category == 0]
                if conversation and claude_old(conversation, cutoff):
                    if group.has_history and counts[session] > 1:
                        raise Skip("同一 UUID 出现在多个项目，无法独立搬运共享 file-history")
                    groups.append(group)
            except (OSError, ValueError, Skip) as exc:
                errors += 1
                print(f"跳过 {roots[0]} | {exc}")
    if "codex" in selected:
        for category, path in codex_files(home):
            key = path.name.removesuffix(".zst").removesuffix(".jsonl")
            match = re.search(UUID.pattern[1:] + "$", key, re.I)
            if key.lower() in excluded or path.name.lower() in excluded or (match and match[0].lower() in excluded):
                print(f"跳过 被排除 | {path}")
                continue
            try:
                file = file_info(path, category, checked(path, False))
                if codex_old(file, cutoff):
                    groups.append(Group(category, path.name, path, (file,), ()))
            except (OSError, Skip) as exc:
                errors += 1
                print(f"跳过 {path} | {exc}")
    return groups, errors


def totals(label, groups):
    sessions, files, sizes = Counter(), Counter(), Counter()
    for group in groups:
        sessions[group.category] += 1
        if group.has_history:
            sessions[1] += 1
        for file in group.files:
            files[file.category] += 1
            sizes[file.category] += file.size
    for index, category in enumerate(CATEGORIES):
        print(f"{label} {category} | {sessions[index]} 会话 | {files[index]} 文件 | {sizes[index]} 字节", flush=True)


@contextmanager
def pinned(path):
    # Deny writes and deletion while independently reading the committed target.
    handle = open_file(long(path), 0x80000000, 1, None, 3, 0x08200080, None)
    if handle == INVALID_HANDLE:
        raise ct.WinError(ct.get_last_error())
    with handle_stream(handle) as stream:
        yield stream


def handle_stream(handle, writing=False):
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_WRONLY if writing else os.O_RDONLY))
    except BaseException:
        close_handle(handle)
        raise
    return os.fdopen(fd, "wb" if writing else "rb", buffering=0)


def fingerprint(source, target=None):
    size = 0
    digest = hashlib.sha256()
    while block := source.read(BLOCK):
        size += len(block)
        digest.update(block)
        if target is not None:
            if target.write(block) != len(block):
                raise OSError("未完整写入数据块")
    return size, digest.hexdigest()


def stream_path(path, name):
    return str(path) + ":" + name + ":$DATA"


def volume_identity(path):
    root = ct.create_unicode_buffer(32768)
    if not volume_path(long(path), root, len(root)):
        raise Stop(f"无法访问卷 {path}：{ct.WinError(ct.get_last_error())}")
    serial = wt.DWORD()
    filesystem = ct.create_unicode_buffer(32)
    if not get_volume(root.value, None, 0, ct.byref(serial), None, None, filesystem, len(filesystem)):
        raise Stop(f"无法读取卷信息 {path}：{ct.WinError(ct.get_last_error())}")
    return root.value, serial.value, filesystem.value


def require_volume(dest, identity):
    if volume_identity(dest) != identity:
        raise Stop(f"目标卷已断开或更换 {dest}")
    check_parents(dest)


def ensure_directory(dest, folder):
    if folder == dest:
        return
    ensure_directory(dest, folder.parent)
    try:
        os.mkdir(long(folder))
    except FileExistsError:
        pass
    checked(folder, True)


def refresh(home, group):
    if group.category == 0:
        if group.name in running(home):
            raise Skip("skipped_running")
        roots = [group.path / item.name for item in entries(group.path)
                 if uuid_prefix(item.name) == group.name]
        if claude_files(home, group.path, group.name, roots) != group:
            raise Skip("skipped_changed")
    else:
        file = group.files[0]
        check_parents(file.path.parent)
        if file_info(file.path, file.category, checked(file.path, False)) != file:
            raise Skip("skipped_changed")


def expected_sizes(streams):
    return {name: size for name, (size, _) in streams.items()}


def read_fingerprints(stream, path, stack, open_stream, enumerate_streams):
    named = enumerate_streams(path)
    primary = fingerprint(stream)
    streams = {}
    for name, size in named.items():
        data = stack.enter_context(open_stream(stream_path(path, name)))
        streams[name] = fingerprint(data)
        if streams[name][0] != size:
            raise Skip(f"读取数据流时大小变化 {path}:{name}")
    return primary, streams


def copy_file(file, source, streams, target, transaction):
    with transaction.open(target, writing=True) as output:
        primary = fingerprint(source, output)
        os.fsync(output.fileno())
    if primary[0] != file.size:
        raise Skip(f"复制默认流时大小不符 {file.path}")
    hashes = {}
    for name, (size, stream) in streams.items():
        with transaction.open(stream_path(target, name), writing=True) as output:
            actual = fingerprint(stream, output)
            os.fsync(output.fileno())
        if actual[0] != size:
            raise Skip(f"复制数据流时大小不符 {file.path}:{name}")
        hashes[name] = actual
    with transaction.open(target, updating=True) as output:
        stamp_stream(output, file.mtime)
        os.fsync(output.fileno())
    with ExitStack() as checks:
        copied = checks.enter_context(transaction.open(target))
        observed = read_fingerprints(copied, target, checks, transaction.open,
                                     lambda path: named_streams(path, transaction))
        if observed != (primary, hashes) or stream_mtime(copied) != file.mtime:
            raise Skip(f"复制后大小、时间或 SHA-256 不符 {target}")
    return primary, hashes


class Conflict(Skip):
    pass


def move_group(home, dest, identity, group):
    require_volume(dest, identity)
    refresh(home, group)
    results = []
    with Transaction() as source_tx, ExitStack() as source_handles, ExitStack() as target_handles:
        pending = []
        sources = []
        for file in group.files:
            check_parents(file.path.parent)
            source = source_handles.enter_context(source_tx.open(file.path, deleting=True))
            sources.append(source)
            if (os.fstat(source.fileno()).st_size, stream_mtime(source)) != (file.size, file.mtime):
                raise Skip("skipped_changed")
            streams = {}
            for name, size in named_streams(file.path, source_tx).items():
                stream = source_handles.enter_context(source_tx.open(stream_path(file.path, name)))
                streams[name] = (size, stream)
            target = dest / file.path.relative_to(home)
            try:
                check_parents(target.parent)
                checked(target, False)
            except FileNotFoundError:
                pending.append((file, target, source, streams))
                results.append(None)
                continue
            except Skip as exc:
                raise Conflict(str(exc)) from exc
            committed = target_handles.enter_context(pinned(target))
            if os.fstat(committed.fileno()).st_size != file.size or named_streams(target) != {
                name: size for name, (size, _) in streams.items()
            }:
                raise Conflict(str(target))
            primary = fingerprint(source)
            hashes = {name: fingerprint(stream) for name, (_, stream) in streams.items()}
            observed = read_fingerprints(committed, target, target_handles, pinned, named_streams)
            if observed != (primary, hashes):
                raise Conflict(str(target))
            results.append((primary, hashes, stream_mtime(committed), "already_moved"))

        if pending:
            new_files = {}
            with Transaction() as dest_tx:
                for file, target, source, streams in pending:
                    require_volume(dest, identity)
                    ensure_directory(dest, target.parent)
                    try:
                        new_files[file] = copy_file(file, source, streams, target, dest_tx)
                    except FileExistsError as exc:
                        raise Conflict(str(target)) from exc
                require_volume(dest, identity)
                dest_tx.commit()
            for index, file in enumerate(group.files):
                if file not in new_files:
                    continue
                target = dest / file.path.relative_to(home)
                committed = target_handles.enter_context(pinned(target))
                primary, hashes = new_files[file]
                # Keep the verified streams locked until the source transaction commits.
                observed = read_fingerprints(committed, target, target_handles, pinned, named_streams)
                if observed != (primary, hashes) or stream_mtime(committed) != file.mtime:
                    raise Skip(f"提交后目标内容或时间变化 {target}")
                results[index] = (primary, hashes, file.mtime, "moved")

        refresh(home, group)
        for file, (_, streams, _, _) in zip(group.files, results):
            target = dest / file.path.relative_to(home)
            if named_streams(file.path, source_tx) != expected_sizes(streams):
                raise Skip(f"源数据流已变化 {file.path}")
            if named_streams(target) != expected_sizes(streams):
                raise Skip(f"目标数据流已变化 {target}")
        for folder in group.dirs:
            ensure_directory(dest, dest / folder.relative_to(home))
        # Stage every source deletion before committing any of them.
        for source in sources:
            set_delete(source)
        source_handles.close()
        require_volume(dest, identity)
        source_tx.commit()
    return results


def prune(group):
    folders = list(reversed(group.dirs))
    if group.category == 2:
        day = group.path.parent
        folders.extend((day, day.parent))
    for folder in folders:
        try:
            check_parents(folder)
            os.rmdir(long(folder))
        except FileNotFoundError:
            pass
        except OSError as exc:
            if exc.winerror != 145:
                print(f"警告：空目录清理失败 {folder} | {exc}")
        except Skip as exc:
            print(f"警告：空目录清理失败 {folder} | {exc}")


def streams_json(streams):
    return json.dumps([{"name": name, "size": size, "sha256": digest}
                       for name, (size, digest) in sorted(streams.items())], ensure_ascii=False)


def execute(home, dest, groups, manifest):
    if not dest.exists():
        check_parents(dest.parent)
        os.mkdir(long(dest))
    check_parents(dest)
    identity = volume_identity(dest)
    if identity[2] != "NTFS" or volume_identity(home)[2] != "NTFS":
        raise Stop("事务和备用数据流要求源、目标均为 NTFS")
    moved = []
    errors = 0
    with open(long(manifest), "x", encoding="utf-8-sig", newline="") as report:
        rows = csv.writer(report)
        rows.writerow(("tool", "source", "dest", "size", "mtime", "status", "sha256", "streams"))
        for group in groups:
            tool = "Claude" if group.category == 0 else "Codex"
            try:
                results = move_group(home, dest, identity, group)
            except (OSError, Skip, Stop) as exc:
                if isinstance(exc, Conflict):
                    status = "conflict"
                elif str(exc) in {"skipped_running", "skipped_changed"}:
                    status = str(exc)
                elif isinstance(exc, FileNotFoundError):
                    status = "skipped_changed"
                elif getattr(exc, "winerror", None) in {5, 32, 33, 303, 6800}:
                    status = "skipped_locked"
                else:
                    status = "error"
                print(f"{status} | {group.path} | {group.name} | {exc}", flush=True)
                for file in group.files:
                    rows.writerow((tool, file.path, dest / file.path.relative_to(home), file.size,
                                   format_mtime(file.mtime), status, "", ""))
                report.flush()
                errors += 1
                require_volume(dest, identity)
                if isinstance(exc, Stop) or getattr(exc, "winerror", None) in {15, 19, 21, 23, 29, 31, 39, 112, 1117, 1167, 1392} or getattr(exc, "errno", None) == errno.ENOSPC:
                    raise Stop(f"搬运中止：{exc}") from exc
            else:
                moved.append(group)
                for file, ((size, digest), streams, mtime, status) in zip(group.files, results):
                    rows.writerow((tool, file.path, dest / file.path.relative_to(home), size, format_mtime(mtime),
                                   status, digest, streams_json(streams)))
                report.flush()
                os.fsync(report.fileno())
                prune(group)
    totals("已搬", moved)
    return errors


def reject_constant(token):
    raise ValueError(f"非法 JSON 常量 {token}")


def audit_content(path):
    def blocks(source):
        nonzero = False
        length = 0
        while block := source.read(BLOCK):
            length += len(block)
            nonzero |= block.count(0) < len(block)
            yield block
        if length and not nonzero:
            raise ValueError("全零文件")

    def parse_lines(lines):
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                json.loads(line, parse_constant=reject_constant)
            except ValueError as exc:
                raise ValueError(f"第 {number} 行 JSON 无效：{exc}") from exc

    name = path.name.lower()
    with open(long(path), "rb") as source:
        if name.endswith(".json"):
            json.load(source, parse_constant=reject_constant)
        elif name.endswith(".jsonl"):
            parse_lines(chunk_lines(blocks(source)))
        elif name.endswith(".zst") and zstd is not None:
            parse_lines(chunk_lines(compressed_chunks(source)))
        else:
            for _ in blocks(source):
                pass


def audit_manifest(home, dest, manifests, actual, issue):
    checked_rows = 0
    hashes = {}
    for manifest in manifests:
        try:
            check_parents(manifest.parent)
            checked(manifest, False)
            with open(long(manifest), encoding="utf-8-sig", newline="") as stream:
                rows = csv.DictReader(stream)
                fields = set(rows.fieldnames or [])
                if not {"tool", "source", "dest", "size", "mtime", "status"}.issubset(fields):
                    raise ValueError("清单列不完整")
                if "sha256" not in fields:
                    print(f"警告：无哈希，只能核对大小和时间 | {manifest}")
                for row in rows:
                    if row["status"] not in {"moved", "already_moved"}:
                        continue
                    checked_rows += 1
                    try:
                        source, target = absolute(row["source"]), absolute(row["dest"])
                        if not source.is_relative_to(home) or target != dest / source.relative_to(home):
                            raise ValueError("清单源和目标路径不符合镜像规则")
                        if metadata_exists(source):
                            issue(f"清单源文件仍存在 {source}")
                        if target not in actual:
                            raise ValueError("清单目标文件缺失")
                        meta = actual[target]
                        if meta.st_size != int(row["size"]):
                            issue(f"大小不符 {target}")
                        if meta.st_mtime_ns // 100 != timestamp_ns(row["mtime"]) // 100:
                            issue(f"mtime 不符 {target}")
                        if "sha256" in fields:
                            if target not in hashes:
                                with open(long(target), "rb") as copied:
                                    hashes[target] = fingerprint(copied)[1]
                            if hashes[target] != row["sha256"]:
                                issue(f"SHA-256 不符 {target}")
                        if "streams" in fields:
                            data = json.loads(row["streams"])
                            if not isinstance(data, list):
                                raise ValueError("streams 列应为 JSON 数组")
                            expected = {item["name"]: int(item["size"]) for item in data}
                            if len(expected) != len(data):
                                raise ValueError("清单存在重复流名")
                            if named_streams(target) != expected:
                                issue(f"备用数据流名称或大小不符 {target}")
                            for item in data:
                                name = item["name"]
                                if not re.fullmatch(r"[^:\\/\x00]+", name):
                                    raise ValueError("备用数据流名称无效")
                                with open(long(stream_path(target, name)), "rb") as copied:
                                    if fingerprint(copied) != (int(item["size"]), item["sha256"]):
                                        issue(f"备用数据流 SHA-256 或大小不符 {target}:{name}")
                    except (OSError, ValueError, Skip, TypeError, KeyError) as exc:
                        issue(f"{manifest}:{rows.line_num} | {row['dest']} | {exc}")
        except (OSError, ValueError, Skip, csv.Error) as exc:
            issue(f"无法读取清单 {manifest} | {exc}")
    return checked_rows


def metadata_exists(path):
    try:
        metadata(path)
    except FileNotFoundError:
        return False
    return True


def history_keys(root):
    base = claude_root(root)
    if base is None:
        return set()
    return {item.name.casefold() for item in entries(base / "file-history", missing_ok=True)
            if uuid_prefix(item.name) == item.name.casefold() and item.is_dir(follow_symlinks=False)}


def audit_units(home, dest, issue):
    def keys(root):
        claude = {(project.name.casefold(), session) for project, session, _ in claude_groups(root)}
        codex = {str(path.relative_to(root)).casefold().removesuffix(".zst")
                 for _, path in codex_files(root)}
        return claude, history_keys(root), codex

    source_units, target_units = keys(home), keys(dest)
    for label, source, target in zip(("Claude 会话", "Claude file-history", "Codex rollout"),
                                    source_units, target_units):
        overlap = source & target
        print(f"{label} | 源 {len(source)} | 目标 {len(target)} | 两边重复 {len(overlap)}")
        for unit in sorted(overlap):
            issue(f"{label} 同时存在于源和目标 {unit}")
    for left, right in ((source_units, target_units), (target_units, source_units)):
        only_here = {session for _, session in left[0]} - {session for _, session in right[0]}
        for session in sorted(only_here & right[1] - left[1]):
            issue(f"Claude 会话与 file-history 分处源和目标 {session}")


def db_signature(db):
    result = []
    for name in (str(db), str(db) + "-wal"):
        try:
            meta = checked(Path(name), False)
        except FileNotFoundError:
            result.append(None)
        else:
            result.append((meta.st_ino, meta.st_size, meta.st_mtime_ns))
    return result


def wal_checksum(data, order, checksum=(0, 0)):
    left, right = checksum
    for a, b in struct.iter_unpack(order + "II", data):
        left = (left + a + right) & 0xFFFFFFFF
        right = (right + b + left) & 0xFFFFFFFF
    return left, right


def sqlite_snapshot(db):
    # Read the main file and committed WAL frames without opening SQLite's shared-memory index.
    with open(long(db), "rb") as stream:
        image = bytearray(stream.read())
    try:
        with open(long(str(db) + "-wal"), "rb") as stream:
            wal = stream.read()
    except FileNotFoundError:
        wal = b""
    if len(wal) >= 32:
        magic, version, page_size, _, salt1, salt2, a, b = struct.unpack_from(">8I", wal)
        if (magic not in {0x377F0682, 0x377F0683} or version != 3007000
                or not 512 <= page_size <= 65536 or page_size & (page_size - 1)):
            raise ValueError("Codex SQLite WAL 文件头无效")
        order = "<" if magic == 0x377F0682 else ">"
        checksum = wal_checksum(wal[:24], order)
        if checksum != (a, b):
            raise ValueError("Codex SQLite WAL 文件头校验和不符")
        pending = {}
        frames = memoryview(wal)
        for offset in range(32, len(wal) - page_size - 23, page_size + 24):
            page, committed, salt_a, salt_b, a, b = struct.unpack_from(">6I", wal, offset)
            if not page or (salt_a, salt_b) != (salt1, salt2):
                break
            data = frames[offset + 24:offset + 24 + page_size]
            checksum = wal_checksum(data, order, wal_checksum(frames[offset:offset + 8], order, checksum))
            if checksum != (a, b):
                break
            pending[page] = data
            if committed:
                length = committed * page_size
                if length > len(image) + len(wal):
                    raise ValueError("Codex SQLite WAL 提交大小无效")
                del image[length:]
                if len(image) < length:
                    image.extend(bytes(length - len(image)))
                for page_number, contents in pending.items():
                    if page_number <= committed:
                        start = (page_number - 1) * page_size
                        image[start:start + page_size] = contents
                pending.clear()
    if not image.startswith(b"SQLite format 3\x00"):
        raise ValueError("Codex SQLite 文件头无效")
    # The committed pages are now a standalone in-memory database.
    image[18:20] = b"\x01\x01"
    return bytes(image)


THREAD_QUERY = "SELECT id, rollout_path FROM threads"


def read_threads(image):
    with closing(sqlite3.connect(":memory:")) as con:
        if hasattr(con, "deserialize"):
            con.deserialize(image)
            return con.execute(THREAD_QUERY).fetchall()
    # Python 3.10 does not expose Connection.deserialize. Use its bundled SQLite DLL.
    library = ct.CDLL("sqlite3.dll")
    connect = api(library, "sqlite3_open", ct.c_int, ct.c_char_p, ct.POINTER(ct.c_void_p))
    close = api(library, "sqlite3_close", ct.c_int, ct.c_void_p)
    deserialize = api(library, "sqlite3_deserialize", ct.c_int, ct.c_void_p, ct.c_char_p,
                      ct.c_void_p, ct.c_int64, ct.c_int64, ct.c_uint)
    callback = ct.CFUNCTYPE(ct.c_int, ct.c_void_p, ct.c_int, ct.POINTER(ct.c_char_p), ct.c_void_p)
    execute = api(library, "sqlite3_exec", ct.c_int, ct.c_void_p, ct.c_char_p,
                  callback, ct.c_void_p, ct.c_void_p)
    error = api(library, "sqlite3_errmsg", ct.c_char_p, ct.c_void_p)
    handle = ct.c_void_p()
    buffer = ct.create_string_buffer(image)
    rows = []

    @callback
    def row(_, count, values, __):
        rows.append(tuple(values[i].decode("utf-8") if values[i] is not None else None for i in range(count)))
        return 0

    try:
        if (connect(b":memory:", ct.byref(handle))
                or deserialize(handle, b"main", buffer, len(image), len(image), 4)
                or execute(handle, THREAD_QUERY.encode(), row, None, None)):
            raise sqlite3.OperationalError(error(handle).decode("utf-8", "replace"))
        return rows
    finally:
        if handle:
            close(handle)


def audit_threads(home, dest, issue):
    db = home / ".codex" / "state_5.sqlite"
    if not metadata_exists(db):
        print("未找到 Codex state_5.sqlite，跳过线程索引校验")
        return
    check_parents(db.parent)
    for attempt in range(3):
        before = db_signature(db)
        try:
            image = sqlite_snapshot(db)
        except (OSError, ValueError):
            if attempt == 2 or db_signature(db) == before:
                raise
        else:
            if db_signature(db) == before:
                threads = read_threads(image)
                break
    else:
        raise Stop("读取时 Codex 数据库持续变化，无法校验线程索引")
    locations = Counter()
    for thread, value in threads:
        if not isinstance(value, str) or not value or not Path(value.removeprefix(PREFIX)).is_absolute():
            issue(f"Codex 线程的 rollout 路径无效 {thread} | {value}")
            locations["missing"] += 1
            continue
        path = absolute(value)
        if not path.is_relative_to(home):
            issue(f"Codex 线程的 rollout 路径不在源目录 {thread} | {value}")
            locations["missing"] += 1
            continue
        relative = str(path.relative_to(home)).removesuffix(".zst")
        for label, root in (("home", home), ("dest", dest)):
            candidates = (root / relative, root / (relative + ".zst"))
            if any(regular_file(candidate) for candidate in candidates):
                locations[label] += 1
                break
        else:
            issue(f"Codex 线程缺少 rollout {thread} | {value}")
            locations["missing"] += 1
    print(f"Codex 线程 {len(threads)} | 源 {locations['home']} | 目标 {locations['dest']} | 缺失 {locations['missing']}")


def regular_file(path):
    try:
        check_parents(path.parent)
        checked(path, False)
    except FileNotFoundError:
        return False
    return True


def verify(home, dest, manifests):
    check_parents(dest)
    errors = 0

    def issue(message):
        nonlocal errors
        errors += 1
        print(f"校验失败 | {message}", flush=True)

    actual = {}
    for root in (dest / ".claude", dest / ".codex"):
        if not metadata_exists(root):
            continue
        check_parents(root)
        for path, meta, directory in tree(root):
            if not directory:
                actual[path] = meta
                try:
                    audit_content(path)
                except (OSError, ValueError, *ZSTD_ERRORS) as exc:
                    issue(f"{path} | {exc}")
    print(f"已扫描目标镜像文件 {len(actual)}")
    audit_units(home, dest, issue)
    rows = audit_manifest(home, dest, manifests, actual, issue)
    print(f"已核对清单中的已搬文件 {rows}")
    audit_threads(home, dest, issue)
    print(f"校验{'通过' if not errors else '失败'} | {errors} 项问题")
    return 1 if errors else 0


def parse_args(argv):
    parser = argparse.ArgumentParser(description="归档 Claude Code 和 Codex 旧会话")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("plan", "move", "verify"):
        sub = commands.add_parser(command)
        sub.add_argument("--home", required=True, type=absolute)
        sub.add_argument("--dest", required=True, type=absolute)
        if command == "verify":
            sub.add_argument("--manifest", action="extend", nargs="+", type=absolute, default=[])
            continue
        dates = sub.add_mutually_exclusive_group(required=True)
        dates.add_argument("--days", type=int)
        dates.add_argument("--before", type=dt.date.fromisoformat)
        sub.add_argument("--tools", default="claude,codex")
        sub.add_argument("--exclude", action="extend", nargs="+", default=[])
        if command == "move":
            sub.add_argument("--manifest", required=True, type=absolute)
            sub.add_argument("--yes", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    home, dest = args.home, args.dest
    if home.is_relative_to(dest) or dest.is_relative_to(home):
        raise Stop("源和目标目录不能重叠")
    check_parents(home)
    if os.path.exists(long(dest)):
        check_parents(dest)
    if zstd is None:
        if args.command == "verify":
            print("警告：缺少 zstandard，跳过 .zst 解压和 JSON 行检查")
        elif "codex" in args.tools.split(","):
            print("警告：缺少 zstandard，压缩 rollout 改用 mtime 判断")
    if args.command == "verify":
        return verify(home, dest, args.manifest)
    selected = set(args.tools.split(","))
    if not selected <= {"claude", "codex"}:
        raise Stop("--tools 只接受 claude、codex 或 claude,codex")
    if args.days is not None and args.days < 0:
        raise Stop("--days 不能为负数")
    date = args.before or dt.date.today() - dt.timedelta(days=args.days)
    cutoff = epoch_ns(dt.datetime.combine(date, dt.time()).astimezone())
    print(f"截止时间 {date} 00:00（本地）", flush=True)
    groups, errors = snapshot(home, cutoff, selected, {value.lower() for value in args.exclude})
    totals("计划", groups)
    if args.command == "move" and args.yes:
        manifest = args.manifest
        if any(manifest.is_relative_to(root) for root in (dest, home / ".claude", home / ".codex")):
            raise Stop("清单须放在目标目录及源会话目录之外")
        check_parents(manifest.parent)
        if metadata_exists(manifest):
            if groups:
                raise Stop(f"清单已存在，请指定新路径 {manifest}")
            print(f"没有待搬会话，保留现有清单 {manifest}")
            return 1 if errors else 0
        errors += execute(home, dest, groups, manifest)
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, Stop, Skip, ValueError, OverflowError, sqlite3.Error) as exc:
        print(f"停止 | {exc}", file=sys.stderr, flush=True)
        sys.exit(2)

