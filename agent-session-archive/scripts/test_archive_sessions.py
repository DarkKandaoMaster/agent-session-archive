"""在临时目录（%TEMP%\\agent-session-archive-test\\<随机名>）里造一套假的 home 和 dest，
运行 archive_sessions.py 的 plan/move/verify 并逐项断言。不碰真实会话；跑完不删沙箱，需要时手动清理。
改过 archive_sessions.py 后必须重跑：python test_archive_sessions.py"""

import csv
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path

import zstandard

SCRIPT = Path(__file__).resolve().with_name("archive_sessions.py")
ROOT = Path(tempfile.gettempdir()) / "agent-session-archive-test" / uuid.uuid4().hex[:12]
OLD = "2026-09-10T12:00:00Z"
NEW = "2026-11-01T12:00:00Z"
FIXED_MTIME = 1780000000123456700
checks = 0


def run(mode, home, dest, *options, code=0):
    command = [sys.executable, "-B", "-X", "utf8", str(SCRIPT), mode,
               "--home", str(home), "--dest", str(dest), *map(str, options)]
    if mode in {"plan", "move"}:
        command += ["--before", "2026-10-27"]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=90)
    assert result.returncode == code, (result.returncode, code, result.stdout, result.stderr)
    return result.stdout


def check(message, condition):
    global checks
    assert condition, message
    checks += 1
    print(f"通过 {checks:02d} | {message}", flush=True)


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def line(kind, timestamp=None, **extra):
    data = {"type": kind, **extra}
    if timestamp is not None:
        data["timestamp"] = timestamp
    return (json.dumps(data) + "\n").encode()


def archive_pair(name):
    home, dest = ROOT / name / "home", ROOT / name / "dest"
    home.mkdir(parents=True)
    dest.mkdir()
    return home, dest


def manifest_rows(path):
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def inventory(root):
    return [(str(p.relative_to(root)), p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))]


def test_archive():
    home, dest = archive_pair("archive")
    project = home / ".claude" / "projects" / "project"
    history = home / ".claude" / "file-history"
    old, recent, sub, running, excluded, solo, fallback, ads = [str(uuid.uuid4()) for _ in range(8)]
    stamp = lambda session: project / f"{session}.jsonl"
    old_file = put(stamp(old), line("user", OLD, text="abc") + line("custom-title") + line("metadata", NEW))
    os.utime(old_file, ns=(1795000000000000000, 1795000000000000000))
    desktop = put(project / f"{old}.desktop-released.json", b"{}")
    old_history = put(history / old / "snapshot", b"saved")
    empty = project / old / "empty"
    empty.mkdir(parents=True)
    recent_file = put(stamp(recent), line("assistant", NEW) + line("user", OLD))
    os.utime(recent_file, ns=(FIXED_MTIME, FIXED_MTIME))
    sub_file = put(stamp(sub), line("user", OLD))
    child = put(project / sub / "subagents" / "agent.jsonl", line("assistant", NEW))
    running_file = put(stamp(running), line("user", OLD))
    pid_file = put(home / ".claude" / "sessions" / "01.json", json.dumps({"sessionId": running}).encode())
    excluded_file = put(stamp(excluded), line("assistant", OLD))
    memory = put(project / "memory" / "keep.json", b"{}")
    unowned = put(project / "keep.txt", b"keep")
    solo_file = put(project.with_name("solo") / f"{solo}.jsonl", line("user", OLD))
    fallback_file = put(stamp(fallback), line("metadata", OLD))
    os.utime(fallback_file, ns=(1795000000000000000, 1795000000000000000))
    ads_file = put(stamp(ads), line("user", OLD))
    streams = {"Zone.Identifier": b"[ZoneTransfer]\r\nZoneId=3\r\n", "test-stream": b"custom"}
    for name, data in streams.items():
        Path(f"{ads_file}:{name}").write_bytes(data)
    os.utime(ads_file, ns=(FIXED_MTIME, FIXED_MTIME))
    codex = home / ".codex"
    date = codex / "sessions" / "2026" / "09"
    compressor = zstandard.ZstdCompressor()
    old_rollout = put(date / "01" / "rollout-old.jsonl.zst",
                      compressor.compress(line("event", "malformed") + line("event", NEW)) + compressor.compress(line("event", OLD)))
    new_rollout = put(date / "02" / "rollout-new.jsonl.zst", compressor.compress(line("event", NEW)))
    os.utime(new_rollout, ns=(FIXED_MTIME, FIXED_MTIME))
    os.utime(old_rollout, ns=(1795000000000000000, 1795000000000000000))
    magpie = put(date / "02" / ".magpie-rollout", b"temp")
    month_only = put(codex / "sessions" / "2026" / "08" / "01" / "rollout-old.jsonl", line("event", OLD))
    archived = put(codex / "archived_sessions" / "rollout-archived.jsonl", line("event", OLD))
    index = put(codex / "session_index.jsonl", line("index"))
    local = put(home / ".claude" / "claude-code-sessions" / "x" / "local_example.json", b"{}")
    db = sqlite3.connect(codex / "state_5.sqlite")
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE threads(id, rollout_path)")
        db.executemany("INSERT INTO threads VALUES (?,?)", (
            ("home", str(new_rollout).removesuffix(".zst")),
            ("archive", str(old_rollout).removesuffix(".zst")),
        ))
        db.commit()
        manifest = home.parent / "manifest.csv"
        dry = inventory(home), inventory(dest)
        out = run("move", home, dest, "--exclude", excluded, "--manifest", manifest)
        check("无 --yes 时只预览，源、目标和清单均未变", not manifest.exists() and dry == (inventory(home), inventory(dest)))
        check("计划列出运行中及显式排除的会话", "正在运行" in out and running in out and "被排除" in out and excluded in out)
        run("move", home, dest, "--exclude", excluded, "--manifest", manifest, "--yes")
        mirrored = lambda path: dest / path.relative_to(home)
        check("老对话追加无时间戳元数据，且 mtime 很新，仍整体搬走", not old_file.exists() and mirrored(old_file).exists() and not desktop.exists() and mirrored(desktop).exists())
        check("最近有对话的会话保留", recent_file.exists() and not mirrored(recent_file).exists())
        check("主文件虽老，近期 subagent 对话仍保留整组", sub_file.exists() and child.exists() and not mirrored(sub_file).exists())
        check("运行中老会话及登记保留", running_file.exists() and pid_file.exists() and not mirrored(running_file).exists())
        check("memory、非 UUID 文件、显式排除项及索引保留", all(p.exists() and not mirrored(p).exists() for p in (memory, unowned, excluded_file, index, local)))
        check("无 memory 的项目搬空后仍在", solo_file.parent.is_dir() and not any(solo_file.parent.iterdir()) and mirrored(solo_file).exists())
        check("file-history 随会话搬走并清理空会话目录", not old_history.parent.exists() and mirrored(old_history).read_bytes() == b"saved")
        check("会话自带的空子目录也按原路径归档", not empty.parent.exists() and mirrored(empty).is_dir())
        check("Codex 老压缩记录已搬，新压缩记录及 .magpie 留在源目录", not old_rollout.exists() and mirrored(old_rollout).exists() and new_rollout.exists() and magpie.exists())
        check("Codex 空日和月目录清理，年份及容器保留", not old_rollout.parent.exists() and not month_only.parent.parent.exists() and month_only.parent.parent.parent.exists() and archived.parent.exists())
        check("无真实对话时采用任意条目时间戳", not fallback_file.exists() and mirrored(fallback_file).exists())
        check("保留 100ns mtime，两个 ADS 在目标可读", mirrored(ads_file).stat().st_mtime_ns == FIXED_MTIME and all(Path(f"{mirrored(ads_file)}:{name}").read_bytes() == data for name, data in streams.items()))
        rows = manifest_rows(manifest)
        check("新清单含默认流和两条命名流的 SHA-256", all(len(row["sha256"]) == 64 for row in rows)
              and {item["name"] for row in rows for item in json.loads(row["streams"])} == set(streams))
        out = run("verify", home, dest, "--manifest", manifest)
        check("正式搬运后审计全部通过，含 WAL 中两个线程", "校验通过" in out and "Codex 线程 2 | 源 1 | 目标 1 | 缺失 0" in out)
        manifest_bytes = manifest.read_bytes()
        run("move", home, dest, "--exclude", excluded, "--manifest", manifest, "--yes")
        assert manifest.read_bytes() == manifest_bytes
        repeat = home.parent / "repeat.csv"
        before = inventory(dest)
        run("move", home, dest, "--exclude", excluded, "--manifest", repeat, "--yes")
        check("重复执行幂等，目标没变且没有新搬运记录", inventory(dest) == before and manifest_rows(repeat) == [])
        target = mirrored(old_file)
        original = target.read_bytes()
        previous = target.stat()
        target.write_bytes(original.replace(b"abc", b"xbc"))
        os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        out = run("verify", home, dest, "--manifest", manifest, code=1)
        check("目标单字节变更且大小与 mtime 不变，审计报告 SHA-256 失败",
              target.stat().st_size == previous.st_size and target.stat().st_mtime_ns == previous.st_mtime_ns and "SHA-256 不符" in out)
        target.write_bytes(original)
        os.utime(target, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        target = mirrored(ads_file)
        Path(f"{target}:test-stream").write_bytes(b"Custom")
        os.utime(target, ns=(FIXED_MTIME, FIXED_MTIME))
        out = run("verify", home, dest, "--manifest", manifest, code=1)
        check("命名流单字节变更，审计报告该流 SHA-256 失败", "备用数据流 SHA-256 或大小不符" in out and ":test-stream" in out)
    finally:
        db.close()


def test_conflicts():
    home, dest = archive_pair("conflicts")
    project = Path(".claude/projects/project")
    ids = [str(uuid.uuid4()) for _ in range(4)]
    paths = [project / f"{session}.jsonl" for session in ids]
    contents = line("user", OLD, text="source")
    for path in paths:
        put(home / path, contents)
        os.utime(home / path, ns=(FIXED_MTIME, FIXED_MTIME))
    extra = put(home / project / ids[0] / "subagents" / "agent.jsonl", line("user", OLD))
    put(dest / paths[0], contents + line("event"))
    other = put(dest / paths[1], contents.replace(b"source", b"target"))
    os.utime(other, ns=(FIXED_MTIME, FIXED_MTIME))
    put(dest / paths[2], contents)
    with_ads = put(dest / paths[3], contents)
    Path(f"{with_ads}:different").write_bytes(b"exists in target only")
    out = run("move", home, dest, "--manifest", home.parent / "manifest.csv", "--yes", code=1)
    rows = manifest_rows(home.parent / "manifest.csv")
    check("不同大小的目标冲突保留整组源文件，目标字节不变", (home / paths[0]).exists() and extra.exists() and not (dest / extra.relative_to(home)).exists() and (dest / paths[0]).read_bytes() == contents + line("event"))
    check("同大小、同 mtime、不同内容仍报 conflict 并保留源目标", (home / paths[1]).exists() and other.read_bytes() != contents and other.stat().st_mtime_ns == (home / paths[1]).stat().st_mtime_ns and other.stat().st_size == len(contents))
    check("完全相同的目标计为 already_moved，只移走源文件", not (home / paths[2]).exists() and (dest / paths[2]).read_bytes() == contents and Counter(row["status"] for row in rows)["already_moved"] == 1)
    check("默认流相同但命名流不同仍报冲突", (home / paths[3]).exists() and Path(f"{with_ads}:different").read_bytes() == b"exists in target only" and out.count("conflict |") == 3)
    out = run("verify", home, dest, "--manifest", home.parent / "manifest.csv", code=1)
    check("审计能报告同一个 Claude 会话横跨源和目标", out.count("Claude 会话 同时存在于源和目标") == 3)


def test_validation():
    home, dest = archive_pair("validation")
    dest_mirror = dest / ".codex" / "archived_sessions"
    put(dest_mirror / "truncated.jsonl.zst", zstandard.ZstdCompressor().compress(line("event", OLD))[:-1])
    put(dest_mirror / "bad.jsonl", line("event", OLD) + b'{"cut":')
    put(dest_mirror / "bad.json", b'{"invalid": NaN}')
    put(dest_mirror / "zeros.bin", bytes(16))
    out = run("verify", home, dest, code=1)
    check("审计拒绝截断 zstd、异常 JSON 行与全零文件",
          all(name in out for name in ("truncated.jsonl.zst", "bad.jsonl", "bad.json", "zeros.bin")))


if __name__ == "__main__":
    test_archive()
    test_conflicts()
    test_validation()
    print(f"全部通过，共 {checks} 项。")

