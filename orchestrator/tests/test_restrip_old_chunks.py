"""#177: the re-strip replaces transcript chunks indexed before #176 that are mostly harness
text with what today's chunker makes from the same lines, and nothing else.

The store is built the pre-#176 way (strip_harness=False), as the old chunks were.
Needs sqlite_vec (the store's extension); skipped where it isn't installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "hooks"
sys.path.insert(0, str(HOOKS))
pytest.importorskip("sqlite_vec")

import embedder  # noqa: E402
import indexer  # noqa: E402
import restrip  # noqa: E402
from vectorstore import EMBEDDING_DIMS, VectorStore, _vec_to_blob  # noqa: E402


def vec(text: str) -> list[float]:
    d = hashlib.sha256(text.encode()).digest()
    return [((b % 251) + 1) / 252.0 for b in (d * (EMBEDDING_DIMS // len(d) + 1))][:EMBEDDING_DIMS]


class FakeEmbedder:
    def __init__(self, *a, zero_after: int | None = None, **k):
        self.stats = {"failed": 0}
        self.calls = 0
        self.texts: list[str] = []
        self.zero_after = zero_after

    def embed_batch(self, texts):
        self.calls += 1
        if self.zero_after is not None and self.calls > self.zero_after:
            self.stats["failed"] += 1
            return [[0.0] * EMBEDDING_DIMS for _ in texts]
        self.texts += texts
        return [vec(t) for t in texts]


def notice(n: int, size: int = 120) -> str:
    return ("<task-notification>\n<task-id>b%d</task-id>\n<output-file>/tmp/tasks/b%d.output</output-file>\n"
            "<status>completed</status>\n<summary>Background command %d completed</summary>\n%s\n"
            "</task-notification>") % (n, n, n, "status line " * size)


def user(content, **flags) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}, **flags}


def assistant(text: str) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


PEER = '<cross-session-message from="bridge:session_01X">\nPeer says the gate is green.\n</cross-session-message>'


def long_turn(src: Path) -> str:
    """A turn the chunker splits in two: a first piece of exactly the piece limit, then a short
    last piece, which is packed with the next line (so the two chunks share this line)."""
    body_limit = max(256, indexer.MAX_CHUNK_CHARS - (len(str(src)) + 80))
    avail = max(128, body_limit - len("[assistant]: "))
    lines: list[str] = []
    i = 0
    while len("\n".join(lines + [f"ZEBRA-{i:03d} keeps the long turn's place"])) <= avail:
        lines.append(f"ZEBRA-{i:03d} keeps the long turn's place")
        i += 1
    lines[-1] += "." * (avail - len("\n".join(lines)))  # the first piece is exactly avail
    tail = [f"ZEBRA-{j:03d} keeps the long turn's place" for j in range(i, i + 5)]
    return "\n".join(lines + tail)


def transcript(src: Path) -> list[dict]:
    return [
        user("A plain question about the gate."),
        assistant(long_turn(src)),            # split across two chunks
        user(notice(1, size=40)),             # dominated, in one chunk with the split turn's last piece
        user("Thanks, that is clear." + " More words from a person." * 60),
        assistant("Short reply."),
        user("<system-reminder>\n" + "reminder text " * 140 + "\n</system-reminder>\n" + PEER),
        assistant("Noted the peer."),
        user("Another plain message from a person." * 50),
        assistant("Reply to the plain message."),
        user("Skill body line one\n" + "skill text " * 150, isMeta=True),
        assistant("After the skill."),
        user("A person again." * 60),
        assistant("Middle reply."),
        user(notice(2)),                      # dominated, and the last indexed line
    ]


def build(tmp_path: Path, lines: list[dict] | None = None):
    src = tmp_path / "transcripts" / "s.jsonl"
    src.parent.mkdir(exist_ok=True)
    src.write_text("\n".join(json.dumps(o) for o in (lines or transcript(src))) + "\n")
    db = tmp_path / "vectors.db"
    store = VectorStore(db)
    store.init_schema()
    chunks = indexer.chunk_transcript(src.read_text(), str(src), strip_harness=False)
    store.upsert(chunks, [vec(c.text) for c in chunks])
    return src, db, store


def dump(db: Path) -> list[tuple]:
    st = VectorStore(db)
    conn = st._conn_or_init()
    rows = conn.execute("SELECT c.rowid, c.chunk_id, c.source_path, c.start_line, c.end_line, c.text, v.embedding "
                        "FROM chunks c JOIN vec_chunks v ON v.rowid = c.rowid ORDER BY c.rowid").fetchall()
    st.close()
    return rows


def rows_in(db: Path, s: int, e: int) -> Counter:
    """Every stored chunk that touches lines s..e, so a leftover old chunk can't hide."""
    return Counter((r[3], r[4], r[5]) for r in dump(db) if r[3] <= e and r[4] >= s)


def expected(src: Path, s: int, e: int) -> Counter:
    lines = src.read_text().split("\n")[s - 1:e]
    return Counter(restrip._stored_form(c) for c in
                   indexer.chunk_transcript("\n".join(lines), str(src), start_line_offset=s - 1))


def run_apply(tmp_path, db, monkeypatch, fake=None):
    fake = fake or FakeEmbedder()
    monkeypatch.setattr(embedder, "Embedder", lambda *a, **k: fake)
    snap = tmp_path / "backups" / "vectors.db.pre-177"
    assert restrip.main(["--apply", "--db", str(db), "--snapshot", str(snap),
                         "--staging", str(tmp_path / "staging.db")]) == 0
    return snap, fake


def test_the_fixture_has_what_the_tests_need(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    assert len(ok) >= 2 and [g.skip for g in groups if g.skip] == ["holds the last indexed line"]
    split = next(g for g in ok if g.start <= 3 <= g.end)
    assert (split.start, split.end, len(split.rows)) == (2, 3, 2)  # the notice shares a chunk with the split turn
    assert sum(restrip.notice_dominated(r.text) for r in split.rows) == 1


def test_a_dry_run_changes_nothing(tmp_path):
    src, db, store = build(tmp_path)
    before = dump(db)
    assert restrip.main(["--dry-run", "--db", str(db)]) == 0
    assert dump(db) == before
    assert not (tmp_path / "vectors.db.restrip-177").exists()


def test_apply_puts_todays_chunks_in_each_group_and_leaves_the_rest(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    in_groups = {r.rowid for g in ok for r in g.rows}
    before = dump(db)
    last = store.max_end_line_for_source(str(src))
    store.close()

    snap, _ = run_apply(tmp_path, db, monkeypatch)

    after = dump(db)
    for g in ok:
        assert rows_in(db, g.start, g.end) == expected(src, g.start, g.end)
        assert not any(restrip.notice_dominated(t) for (_, _, t) in rows_in(db, g.start, g.end))
    kept = [r for r in before if r[0] not in in_groups]
    assert [r for r in after if r[0] in {k[0] for k in kept}] == kept  # same rowid, id, text, vector
    assert VectorStore(db).max_end_line_for_source(str(src)) == last
    for r in after:  # every vector is the one for its own text, through the rowid bridge
        assert r[6] == _vec_to_blob(vec(r[5]))
    assert dump(snap) == before  # the snapshot is the store as it was


def test_a_split_turn_is_indexed_once(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    store.close()
    run_apply(tmp_path, db, monkeypatch)
    text = "\n".join(r[5] for r in dump(db))
    tokens = [ln.split()[0] for ln in long_turn(src).split("\n")]
    assert len(tokens) > 40
    for t in tokens:
        assert text.count(t + " ") == 1


def test_a_peer_message_and_a_persons_words_survive(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    store.close()
    run_apply(tmp_path, db, monkeypatch)
    text = "\n".join(r[5] for r in dump(db))
    assert text.count(PEER) == 1
    assert "[system reminder]" in text and "reminder text reminder" not in text
    assert "Thanks, that is clear." in text


def test_the_group_with_the_last_line_is_left_alone(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    tail = next(g for g in restrip.plan(store._conn_or_init()) if g.skip)
    store.close()
    run_apply(tmp_path, db, monkeypatch)
    assert rows_in(db, tail.start, tail.end) == Counter((r.start, r.end, r.text) for r in tail.rows)


def test_a_chunk_this_chunker_did_not_make_is_left_alone(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    g = next(g for g in restrip.plan(store._conn_or_init()) if not g.skip)
    conn = store._conn_or_init()
    conn.execute("UPDATE chunks SET text = text || ' [an older format]' WHERE rowid = ?", (g.rows[0].rowid,))
    conn.commit()
    again = next(x for x in restrip.plan(conn) if x.start == g.start)
    assert again.skip == "the stored chunks aren't what this chunker made from these lines"
    before = rows_in(db, g.start, g.end)
    store.close()
    run_apply(tmp_path, db, monkeypatch)
    assert rows_in(db, g.start, g.end) == before


def test_a_failed_embed_swaps_nothing_and_a_rerun_resumes(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    before = dump(db)
    staging = tmp_path / "staging.db"
    bad = FakeEmbedder(zero_after=1)
    with pytest.raises(restrip.EmbedFailed):
        restrip.embed_into_staging(store, bad, groups, staging, batch=1)
    assert dump(db) == before
    staged = sqlite3.connect(staging).execute("SELECT COUNT(*) FROM staged_group").fetchone()[0]
    assert staged == 1

    good = FakeEmbedder()
    restrip.embed_into_staging(store, good, groups, staging, batch=1)
    only_first = {restrip._stored_form(c)[2] for c in ok[0].new} - {
        restrip._stored_form(c)[2] for g in ok[1:] for c in g.new}
    assert only_first and not only_first & set(good.texts)  # the staged group isn't embedded again
    assert restrip.swap(store, groups, staging) == {"swapped": len(ok), "stale": 0, "staged_mismatch": 0}
    for g in ok:
        assert rows_in(db, g.start, g.end) == expected(src, g.start, g.end)


def test_a_group_changed_after_it_was_read_is_left_alone(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    staging = tmp_path / "staging.db"
    restrip.embed_into_staging(store, FakeEmbedder(), groups, staging)
    conn = store._conn_or_init()
    changed = ok[0].rows[0]
    conn.execute("UPDATE chunks SET chunk_id = 'changed-by-another-pass' WHERE rowid = ?", (changed.rowid,))
    conn.commit()
    before = rows_in(db, ok[0].start, ok[0].end)
    assert restrip.swap(store, groups, staging) == {"swapped": len(ok) - 1, "stale": 1, "staged_mismatch": 0}
    assert rows_in(db, ok[0].start, ok[0].end) == before
    for g in ok[1:]:
        assert rows_in(db, g.start, g.end) == expected(src, g.start, g.end)


def test_an_error_mid_swap_rolls_everything_back(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    before = dump(db)
    batch = [(g.old, g.new, [vec(c.text) for c in g.new]) for g in ok]
    batch[-1] = (batch[-1][0], batch[-1][1], [[1.0] * 3 for _ in batch[-1][1]])  # wrong size: sqlite-vec raises
    with pytest.raises(Exception):
        store.replace_groups(batch)
    assert dump(db) == before


def test_apply_never_overwrites_a_snapshot(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    store.close()
    snap = tmp_path / "taken.db"
    snap.write_text("an earlier snapshot")
    before = dump(db)
    monkeypatch.setattr(embedder, "Embedder", FakeEmbedder)
    with pytest.raises(SystemExit):
        restrip.main(["--apply", "--db", str(db), "--snapshot", str(snap)])
    assert snap.read_text() == "an earlier snapshot" and dump(db) == before
    with pytest.raises(FileExistsError):
        restrip.snapshot(VectorStore(db), snap)


def test_apply_needs_a_snapshot(tmp_path):
    src, db, store = build(tmp_path)
    with pytest.raises(SystemExit):
        restrip.main(["--apply", "--db", str(db)])


def test_lines_are_numbered_as_the_indexer_numbers_them(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_bytes(b'{"a": 1}\r\n{"b": 2}\r{"c": 3}\n\n{"d": "\\r"}\n{"e": 5}')
    want = p.read_text().split("\n")
    got = restrip.read_line_ranges(p, [(1, 2), (4, 6)])
    assert got == {(1, 2): want[0:2], (4, 6): want[3:6]}


def test_the_measure_pattern_matches_the_re_measures():
    assert restrip.notice_dominated(notice(1))
    assert not restrip.notice_dominated("[user]: " + "a person's words " * 20 + notice(1)[:40])
    assert restrip.notice_dominated("<system-reminder>" + "x" * 50)  # unclosed: runs to the end


# ---------------------------------------------------------------------------
# Round 1 review (#178): the turn guard, a peer split across chunks, interrupts, staging
# integrity, vector reuse, read-only dry runs, and the failure guards one by one.
# ---------------------------------------------------------------------------

PEER_BODY = "\n".join(f"peer line {i:03d} reports the gate status in detail" for i in range(70))
LONG_PEER = f'<cross-session-message from="bridge:session_01Y">\n{PEER_BODY}\n</cross-session-message>'


def peer_split_transcript(src: Path) -> list[dict]:
    """A user turn holding a notice and a peer message long enough to be split across chunks."""
    return [
        user("A plain question about the gate."),
        assistant("A plain answer."),
        user(notice(3, size=150) + "\n" + LONG_PEER),
        assistant("Thanks for the update."),
        user("Another plain message from a person." * 40),
        assistant("The last reply."),
    ]


def build_with(tmp_path: Path, make):
    src = tmp_path / "transcripts" / "s.jsonl"
    src.parent.mkdir(exist_ok=True)
    return build(tmp_path, make(src))


def test_a_peer_message_split_across_chunks_is_swapped_intact(tmp_path, monkeypatch):
    src, db, store = build_with(tmp_path, peer_split_transcript)
    groups = restrip.plan(store._conn_or_init())
    g = next(g for g in groups if g.start <= 3 <= g.end)
    assert not g.skip and len([r for r in g.rows if r.start <= 3 <= r.end]) >= 2  # split over chunks
    store.close()
    run_apply(tmp_path, db, monkeypatch)
    text = "\n".join(r[5] for r in dump(db))
    for i in range(70):
        assert text.count(f"peer line {i:03d} reports") == 1
    assert "status line status line" not in text  # the notice itself went


def test_a_group_whose_strip_would_drop_a_peer_message_is_left_alone(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    real = indexer._strip_harness_text
    monkeypatch.setattr(indexer, "_strip_harness_text",
                        lambda c: real(c).replace(PEER, ""))  # a stripping bug that loses the peer
    groups = restrip.plan(store._conn_or_init())
    g = next(g for g in groups if any("cross-session-message" in r.text for r in g.rows))
    assert g.skip == restrip.SKIP_PEER
    assert restrip.report(store._conn_or_init(), groups, out=open(os.devnull, "w"))["skipped"][restrip.SKIP_PEER] == 1


def test_a_group_whose_strip_would_change_an_assistant_turn_is_left_alone(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    real = indexer._extract_turn

    def changed(obj, line_num, strip_harness=True):
        t = real(obj, line_num, strip_harness=strip_harness)
        if t and strip_harness and t["role"] == "assistant":
            t = {**t, "content": t["content"] + " (changed)"}
        return t
    monkeypatch.setattr(indexer, "_extract_turn", changed)
    groups = restrip.plan(store._conn_or_init())
    assert any(g.skip == restrip.SKIP_ASSISTANT for g in groups)
    assert not any(not g.skip for g in groups if any(
        json.loads(l)["type"] == "assistant" for l in src.read_text().split("\n")[g.start - 1:g.end] if l))


def test_a_group_with_nothing_to_strip_is_left_alone(tmp_path, monkeypatch):
    def unclosed(src):
        return [user("A question."), assistant("An answer."),
                user("<system-reminder>" + "typed by a person, never closed " * 60),
                assistant("Reply."), user("A person again." * 60), assistant("End.")]
    src, db, store = build_with(tmp_path, unclosed)
    groups = restrip.plan(store._conn_or_init())
    g = next(g for g in groups if g.start <= 3 <= g.end)
    assert g.skip == restrip.SKIP_UNCHANGED
    before = dump(db)
    store.close()
    run_apply(tmp_path, db, monkeypatch)
    assert dump(db) == before


def test_the_last_group_spanning_several_lines_is_left_alone(tmp_path):
    def tail_split(src):
        return transcript(src)[:-1] + [assistant(long_turn(src)), user(notice(9, size=40))]
    src, db, store = build_with(tmp_path, tail_split)
    last = store.max_end_line_for_source(str(src))
    tail = [g for g in restrip.plan(store._conn_or_init()) if g.end == last]
    assert len(tail) == 1 and tail[0].start < last and tail[0].skip == restrip.SKIP_TAIL


def test_ctrl_c_mid_swap_leaves_the_store_unchanged_and_a_rerun_completes(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    staging = tmp_path / "staging.db"
    restrip.embed_into_staging(store, FakeEmbedder(), groups, staging)
    before = dump(db)
    real = VectorStore._insert
    calls = {"n": 0}

    def interrupted(conn, chunk, vec, now):
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return real(conn, chunk, vec, now)
    monkeypatch.setattr(VectorStore, "_insert", staticmethod(interrupted))
    with pytest.raises(KeyboardInterrupt):
        restrip.swap(store, groups, staging)
    assert not store._conn_or_init().in_transaction
    assert dump(db) == before
    monkeypatch.setattr(VectorStore, "_insert", staticmethod(real))
    ok = [g for g in groups if not g.skip]
    assert restrip.swap(store, groups, staging)["swapped"] == len(ok)


def test_replace_groups_refuses_an_open_transaction(tmp_path):
    src, db, store = build(tmp_path)
    conn = store._conn_or_init()
    conn.execute("UPDATE chunks SET last_seen_at = last_seen_at")  # opens an implicit transaction
    assert conn.in_transaction
    with pytest.raises(RuntimeError):
        store.replace_groups([])
    conn.rollback()


def test_replace_groups_takes_the_write_lock_first(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    g = next(g for g in groups if not g.skip)
    seen: list[str] = []
    store._conn_or_init().set_trace_callback(seen.append)
    store.replace_groups([(g.old, g.new, [vec(c.text) for c in g.new])])
    store._conn_or_init().set_trace_callback(None)
    assert seen[0] == "BEGIN IMMEDIATE"


def test_tampered_staged_text_is_not_swapped(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    staging = tmp_path / "staging.db"
    restrip.embed_into_staging(store, FakeEmbedder(), groups, staging)
    st = sqlite3.connect(staging)
    st.execute("UPDATE staged_chunk SET text = text || ' XTAMPERX' WHERE key = ? AND idx = 0", (ok[0].key,))
    st.commit()
    st.close()
    before = rows_in(db, ok[0].start, ok[0].end)
    counts = restrip.swap(store, groups, staging)
    assert counts == {"swapped": len(ok) - 1, "stale": 0, "staged_mismatch": 1}
    assert rows_in(db, ok[0].start, ok[0].end) == before
    assert "XTAMPERX" not in "\n".join(r[5] for r in dump(db))


def test_a_missing_staged_chunk_stops_the_swap(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    staging = tmp_path / "staging.db"
    restrip.embed_into_staging(store, FakeEmbedder(), groups, staging)
    st = sqlite3.connect(staging)
    st.execute("DELETE FROM staged_chunk WHERE key = ? AND idx = 0", (ok[0].key,))
    st.commit()
    st.close()
    before = dump(db)
    with pytest.raises(RuntimeError):
        restrip.swap(store, groups, staging)
    assert dump(db) == before


def test_a_row_waiting_on_a_rescrub_is_embedded_fresh(tmp_path):
    src, db, store = build(tmp_path)
    conn = store._conn_or_init()
    g = next(g for g in restrip.plan(conn) if not g.skip and g.reuse)
    rowid = next(iter(g.reuse.values()))
    conn.execute("CREATE TABLE _rescrub_pending (rowid INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO _rescrub_pending(rowid) VALUES (?)", (rowid,))
    conn.commit()
    again = next(x for x in restrip.plan(conn) if x.key == g.key)
    assert rowid not in again.reuse.values()


@pytest.mark.parametrize("fault", ["zero_vector", "failed_count", "short_batch"])
def test_each_embed_failure_guard_stops_the_run_on_its_own(tmp_path, fault):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())

    class Faulty(FakeEmbedder):
        def embed_batch(self, texts):
            vecs = super().embed_batch(texts)
            if fault == "zero_vector":
                vecs[0] = [0.0] * EMBEDDING_DIMS
            elif fault == "failed_count":
                self.stats["failed"] += 1
            else:
                vecs = vecs[:-1]
            return vecs
    before = dump(db)
    with pytest.raises(restrip.EmbedFailed):
        restrip.embed_into_staging(store, Faulty(), groups, tmp_path / "staging.db")
    assert dump(db) == before


# ---------------------------------------------------------------------------
# Round 2 review (#178)
# ---------------------------------------------------------------------------

def long_turn3(src: Path) -> str:
    """A turn split in three: two pieces of exactly the piece limit, then a short last piece."""
    body_limit = max(256, indexer.MAX_CHUNK_CHARS - (len(str(src)) + 80))
    avail = max(128, body_limit - len("[assistant]: "))
    out: list[str] = []
    i = 0
    for _ in range(2):
        block: list[str] = []
        while len("\n".join(block + [f"YAK-{i:03d} keeps the three-piece turn's place"])) <= avail:
            block.append(f"YAK-{i:03d} keeps the three-piece turn's place")
            i += 1
        block[-1] += "." * (avail - len("\n".join(block)))
        out.append("\n".join(block))
    out.append("\n".join(f"YAK-{j:03d} keeps the three-piece turn's place" for j in range(i, i + 4)))
    return "\n".join(out)


def test_reuse_maps_each_unchanged_chunk_to_its_own_row(tmp_path):
    def three(src):
        return [user("A question."), assistant(long_turn3(src)), user(notice(4, size=40)),
                user("A person again." * 60), assistant("End.")]
    src, db, store = build_with(tmp_path, three)
    g = next(g for g in restrip.plan(store._conn_or_init()) if not g.skip)
    assert len(g.rows) >= 3 and len(g.reuse) >= 2
    rows = {r.rowid: r for r in g.rows}
    for i, rowid in g.reuse.items():  # the middle piece too, not just the first row
        assert (rows[rowid].start, rows[rowid].end, rows[rowid].text) == restrip._stored_form(g.new[i])
    assert len(set(g.reuse.values())) == len(g.reuse)
    fake = FakeEmbedder()
    staging = tmp_path / "staging.db"
    restrip.embed_into_staging(store, fake, [g], staging)
    conn = store._conn_or_init()
    for i, rowid in g.reuse.items():
        staged = sqlite3.connect(staging).execute(
            "SELECT vec FROM staged_chunk WHERE key = ? AND idx = ?", (g.key, i)).fetchone()[0]
        own = conn.execute("SELECT embedding FROM vec_chunks WHERE rowid = ?", (rowid,)).fetchone()[0]
        assert staged == own and rows[rowid].text not in fake.texts


def many_notices(src: Path) -> list[dict]:
    out = []
    for i in range(8):
        out += [user(f"Plain message {i} from a person." * 40), assistant(f"Reply {i}."), user(notice(10 + i, size=60))]
    return out + [assistant("Last.")]


def test_the_dry_run_lists_every_group_it_leaves_alone(tmp_path, capsys):
    src, db, store = build_with(tmp_path, many_notices)
    conn = store._conn_or_init()
    for g in restrip.plan(conn):
        conn.execute("UPDATE chunks SET text = text || ' [older]' WHERE rowid = ?", (g.rows[0].rowid,))
    conn.commit()
    groups = restrip.plan(conn)
    restrip.report(conn, groups)
    shown = capsys.readouterr().out
    left = [g for g in groups if g.skip]
    assert len(left) >= 6
    assert shown.count("left alone:") == len(left)
    for g in left:
        assert f"{g.source} lines {g.start}-{g.end}" in shown


def test_the_dry_run_connection_cannot_write(tmp_path):
    src, db, store = build(tmp_path)
    store.close()
    conn = restrip.open_read_only(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE chunks SET last_seen_at = 0")
    conn.close()
    missing = tmp_path / "typo.db"
    with pytest.raises(SystemExit):
        restrip.main(["--dry-run", "--db", str(missing)])
    assert not missing.exists()


def test_a_store_under_an_odd_path_is_read_read_only(tmp_path):
    odd = tmp_path / ("a#bc%41d" if os.name == "nt" else "a#b?c%41d")  # Windows names can't hold "?"
    odd.mkdir()
    src, db, store = build(odd)
    store.close()
    sibling = tmp_path / "aAd"  # what %41 would decode to, if the path were taken as a URI
    before = sorted(p.name for p in odd.iterdir())
    assert restrip.main(["--dry-run", "--db", str(db)]) == 0
    assert sorted(p.name for p in odd.iterdir()) == before
    assert not sibling.exists() and not (tmp_path / "a").exists()
    conn = restrip.open_read_only(db)
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] > 0


def test_a_group_staged_under_another_plan_is_staged_again_and_swapped(tmp_path):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    ok = [g for g in groups if not g.skip]
    staging = tmp_path / "staging.db"
    restrip.embed_into_staging(store, FakeEmbedder(), groups, staging)
    st = sqlite3.connect(staging)
    st.execute("UPDATE staged_group SET plan_hash = 'an older plan' WHERE key = ?", (ok[0].key,))
    st.execute("UPDATE staged_chunk SET text = text || ' XOLDX' WHERE key = ? AND idx = 0", (ok[1].key,))
    st.commit()
    st.close()
    again = FakeEmbedder()
    restrip.embed_into_staging(store, again, groups, staging)
    assert again.calls >= 1  # both altered groups were embedded again
    assert restrip.swap(store, groups, staging) == {"swapped": len(ok), "stale": 0, "staged_mismatch": 0}
    for g in ok:
        assert rows_in(db, g.start, g.end) == expected(src, g.start, g.end)


def test_a_group_the_stream_never_reaches_is_never_swapped(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    real = restrip.iter_line_ranges

    def stops_early(path, ranges):  # a reader that misses the last range (an iterator bug)
        items = list(real(path, ranges))
        yield from items[:-1]
    monkeypatch.setattr(restrip, "iter_line_ranges", stops_early)
    groups = restrip.plan(store._conn_or_init())
    assert any(g.skip == restrip.SKIP_UNREAD for g in groups)
    assert all(g.new for g in groups if not g.skip)
    before = dump(db)
    store.close()
    monkeypatch.setattr(embedder, "Embedder", lambda *a, **k: FakeEmbedder())
    snap = tmp_path / "snap.db"
    restrip.main(["--apply", "--db", str(db), "--snapshot", str(snap), "--staging", str(tmp_path / "st.db")])
    unread = [g for g in groups if g.skip == restrip.SKIP_UNREAD]
    after = dump(db)
    for g in unread:
        assert Counter((r[3], r[4], r[5]) for r in after if g.start <= r[3] and r[4] <= g.end) == \
            Counter((r[3], r[4], r[5]) for r in before if g.start <= r[3] and r[4] <= g.end)


def test_a_truncated_transcript_leaves_the_cut_group_alone(tmp_path, monkeypatch):
    src, db, store = build(tmp_path)
    groups = restrip.plan(store._conn_or_init())
    g = max((g for g in groups if not g.skip), key=lambda g: g.end)
    lines = src.read_text().split("\n")
    src.write_text("\n".join(lines[:g.start - 1]))  # cut just before the group's first line
    again = next(x for x in restrip.plan(store._conn_or_init()) if x.key == g.key)
    assert again.skip == restrip.SKIP_SHORT and not again.new


def test_a_dropped_copy_of_a_repeated_peer_message_is_caught(tmp_path, monkeypatch):
    def twice(src):
        return [user("A question."), assistant("An answer."),
                user(notice(5, size=60) + "\n" + PEER + "\n" + PEER),
                assistant("Noted twice."), user("A person again." * 60), assistant("End.")]
    src, db, store = build_with(tmp_path, twice)
    real = indexer._strip_harness_text
    monkeypatch.setattr(indexer, "_strip_harness_text", lambda c: real(c).replace(PEER, "", 1))
    g = next(g for g in restrip.plan(store._conn_or_init()) if g.start <= 3 <= g.end)
    assert g.skip == restrip.SKIP_PEER
