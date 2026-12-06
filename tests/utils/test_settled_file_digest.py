"""``file_cache_version(always_digest=True)`` reuses the digest of a file whose signature has settled.

The per-turn skills manifest hashes every SKILL.md; once a file is older than the racy window its stat
signature is the change key (``racy_content_digest`` already trusts it), so re-reading it each turn only
costs time. A racy file is still hashed on every call, and any change to the signature hashes again."""
import utils.files as files


def _clock(monkeypatch, racy: bool):
    """A fresh file's ctime is "now" on every host (creation time on Windows, the utime on POSIX), so the
    racy window is decided here rather than by waiting it out."""
    monkeypatch.setattr(files, "mtime_is_racy", lambda _ns: racy)


def _count_reads(monkeypatch):
    calls = []
    real = files._file_digest

    def counting(path):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr(files, "_file_digest", counting)
    return calls


def test_a_settled_file_is_hashed_once(tmp_path, monkeypatch):
    path = tmp_path / "SKILL.md"
    path.write_text("first", encoding="utf-8")
    _clock(monkeypatch, racy=False)
    calls = _count_reads(monkeypatch)
    first = files.file_cache_version(path, always_digest=True)
    second = files.file_cache_version(path, always_digest=True)
    assert first == second
    assert len(calls) == 1


def test_a_changed_file_is_hashed_again(tmp_path, monkeypatch):
    path = tmp_path / "SKILL.md"
    path.write_text("first", encoding="utf-8")
    _clock(monkeypatch, racy=False)
    before = files.file_cache_version(path, always_digest=True)
    path.write_text("second, longer", encoding="utf-8")
    after = files.file_cache_version(path, always_digest=True)
    assert before[-1] != after[-1]


def test_a_racy_file_is_hashed_on_every_call(tmp_path, monkeypatch):
    path = tmp_path / "SKILL.md"
    path.write_text("fresh", encoding="utf-8")
    _clock(monkeypatch, racy=True)
    calls = _count_reads(monkeypatch)
    files.file_cache_version(path, always_digest=True)
    files.file_cache_version(path, always_digest=True)
    assert len(calls) == 2
