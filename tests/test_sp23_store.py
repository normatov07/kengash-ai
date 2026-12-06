"""SP23 store: review thread files and session holds."""

from datetime import UTC, datetime
from pathlib import Path

from kengash_ai.model import SessionHold, ThreadEntry
from kengash_ai.store import runtime, threads
from kengash_ai.store.paths import StorePaths


def _entry(n: int) -> ThreadEntry:
    return ThreadEntry(n=n, ts=datetime(2026, 12, 4, tzinfo=UTC), kind="comment", by="a", loop=1)


def test_thread_path_is_under_project_threads(tmp_path: Path) -> None:
    paths = StorePaths(tmp_path)
    assert paths.project("a").thread("abcd1234") == tmp_path / "projects/a/threads/abcd1234.jsonl"
    assert paths.project("a").threads == tmp_path / "projects/a/threads"


def test_thread_read_missing_file_is_empty(tmp_path: Path) -> None:
    assert threads.read(tmp_path / "none" / "x.jsonl") == []


def test_thread_append_then_read_keeps_order(tmp_path: Path) -> None:
    path = tmp_path / "threads" / "t.jsonl"
    threads.append(path, [_entry(1), _entry(2)])
    threads.append(path, [_entry(3)])
    assert [e.n for e in threads.read(path)] == [1, 2, 3]


def test_thread_read_skips_a_cut_last_line(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    threads.append(path, [_entry(1), _entry(2)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"n": 3, "kind')
    assert [e.n for e in threads.read(path)] == [1, 2]


def test_thread_read_skips_lines_that_are_not_entries(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    threads.append(path, [_entry(1)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"n": 0}\n\n')
    threads.append(path, [_entry(2)])
    assert [e.n for e in threads.read(path)] == [1, 2]


def test_hold_round_trip_and_drop(tmp_path: Path) -> None:
    paths = StorePaths(tmp_path)
    hold = SessionHold(ticket="abcd1234", project="a", key="k", pid=7, agent="claude", step="work")
    assert runtime.load_hold(paths, "abcd1234") is None
    runtime.save_hold(paths, hold)
    assert runtime.load_hold(paths, "abcd1234") == hold
    assert runtime.load_holds(paths) == [hold]
    assert (paths.holds / "abcd1234.json").stat().st_mode & 0o777 == 0o600
    runtime.drop_hold(paths, "abcd1234")
    assert runtime.load_hold(paths, "abcd1234") is None
    assert runtime.load_holds(paths) == []


def test_thread_append_after_a_cut_last_line_keeps_the_new_entry(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    threads.append(path, [_entry(1)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"n": 2, "kind')
    threads.append(path, [_entry(3)])
    assert [e.n for e in threads.read(path)] == [1, 3]


def test_damaged_hold_file_reads_as_no_hold(tmp_path: Path) -> None:
    paths = StorePaths(tmp_path)
    good = SessionHold(ticket="aaaa1111", project="a", key="k", pid=7, agent="claude", step="work")
    runtime.save_hold(paths, good)
    (paths.holds / "bbbb2222.json").write_text("{not json", encoding="utf-8")
    assert runtime.load_hold(paths, "bbbb2222") is None
    assert runtime.load_holds(paths) == [good]
