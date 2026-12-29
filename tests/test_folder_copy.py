"""PC 폴더 복사 엔진 — 이어하기·보호·실패 처리."""

import os
import subprocess
import sys
import threading
import time

import pytest

from gdrive_sync import folder_copy as fc


@pytest.fixture
def pair(tmp_path):
    src = tmp_path / "원본"
    (src / "하위" / "빈 폴더").mkdir(parents=True)
    (src / "a.txt").write_text("A")
    (src / "하위" / "문서 ʻ1ʼ.hwp").write_bytes(b"x" * 5000)
    os.utime(src / "a.txt", (1.6e9, 1.6e9))
    return src, tmp_path / "대상"


def run(pair, **kw):
    kw.setdefault("retry_wait", 0)
    return fc.run_copy(str(pair[0]), str(pair[1]), **kw)


def parts(root):
    return list(root.rglob("~gdcopy_*"))


def test_copies_everything_and_keeps_times(pair):
    src, dst = pair
    r = run(pair, compare_content=True)
    assert r.ok and r.copied == 2 and r.verified == 2 and r.content_checked
    assert (dst / "하위" / "빈 폴더").is_dir()
    assert (dst / "하위" / "문서 ʻ1ʼ.hwp").read_bytes() == b"x" * 5000
    assert abs((dst / "a.txt").stat().st_mtime - 1.6e9) < 2
    assert not parts(dst)


def test_rerun_skips_done_and_copies_only_changes(pair):
    src, dst = pair
    run(pair)
    (src / "a.txt").write_text("A2")
    r = run(pair)
    assert (r.copied, len(r.plan.same)) == (1, 1)
    assert (dst / "a.txt").read_text() == "A2"


def test_never_deletes_and_keeps_newer_target(pair):
    src, dst = pair
    dst.mkdir()
    (dst / "대상에만.txt").write_text("keep")
    (dst / "a.txt").write_text("newer")
    r = run(pair)
    assert r.ok and [i.rel for i in r.plan.target_newer] == ["a.txt"]
    assert (dst / "a.txt").read_text() == "newer"
    assert (dst / "대상에만.txt").read_text() == "keep"
    assert (src / "a.txt").read_text() == "A"


def test_excludes_lock_and_state_files(pair):
    src, dst = pair
    for n in ("~$보고서.docx", "Thumbs.db", ".gdrive_sync_state.json"):
        (src / n).write_text("x")
    assert run(pair).ok
    assert sorted(p.name for p in dst.iterdir()) == ["a.txt", "하위"]


def test_cancel_mid_file_leaves_no_partial_and_resumes(pair):
    src, dst = pair
    (src / "큰.bin").write_bytes(os.urandom(1 << 20) * 64)
    cancel = threading.Event()

    class P(fc.CopyProgress):
        def add(self, size=0, files=0, current=""):
            super().add(size, files, current)
            if self.phase == "복사" and self.bytes_done > 8 << 20:
                cancel.set()

    r = run(pair, progress=P(), cancel=cancel)
    assert r.cancelled and not (dst / "큰.bin").exists() and not parts(dst)
    r = run(pair, compare_content=True)
    assert r.ok and r.copied == 1 and r.verified == 3


def test_killed_process_never_leaves_broken_file_under_real_name(pair):
    """프로세스 강제 종료(정전 유사): 제 이름의 파일은 없거나 완전본이어야 한다."""
    src, dst = pair
    big = src / "큰.bin"
    big.write_bytes(os.urandom(1 << 20) * 300)
    code = ("import sys,os,threading\nfrom gdrive_sync import folder_copy as fc\n"
            "class P(fc.CopyProgress):\n"
            "  def add(self,size=0,files=0,current=''):\n"
            "    super().add(size,files,current)\n"
            "    if self.phase=='복사' and self.bytes_done>50<<20: os._exit(9)\n"
            "fc.run_copy(sys.argv[1],sys.argv[2],progress=P())\n")
    env = {**os.environ, "PYTHONPATH": os.getcwd(), "PYTHONUTF8": "1"}
    p = subprocess.run([sys.executable, "-c", code, str(src), str(dst)], env=env)
    assert p.returncode == 9
    assert parts(dst) and not (dst / "큰.bin").exists()
    r = run(pair, compare_content=True)
    assert r.ok and not parts(dst)
    assert (dst / "큰.bin").read_bytes() == big.read_bytes()


def test_failure_is_reported_others_continue_and_retry_succeeds(pair, monkeypatch, tmp_path):
    src, dst = pair
    real, bad = fc._copy_data, {"on": True}

    def fake(s, *a):
        if bad["on"] and s.endswith("a.txt"):
            raise PermissionError(13, "사용 중")
        return real(s, *a)

    monkeypatch.setattr(fc, "_copy_data", fake)
    r = run(pair)
    assert not r.ok and r.copied == 1 and r.failed == [("a.txt", "사용 중")]
    rep = fc.write_report(fc.CopyPair(str(src), str(dst)), r, tmp_path / "rep")
    assert "a.txt\t사용 중" in rep.read_text(encoding="utf-8-sig")
    bad["on"] = False
    r = run(pair)
    assert r.ok and r.copied == 1


def test_disk_full_aborts(pair, monkeypatch):
    def full(*a):
        raise OSError(28, "No space")
    monkeypatch.setattr(fc, "_copy_data", full)
    assert "공간" in run(pair).aborted


def test_not_enough_space_stops_before_writing(pair, monkeypatch):
    monkeypatch.setattr(fc, "free_space", lambda t: 10)
    r = run(pair)
    assert "공간이 부족" in r.aborted and not pair[1].exists()


def test_content_compare_catches_silent_corruption(pair):
    src, dst = pair
    run(pair)
    f = dst / "a.txt"
    t = f.stat().st_mtime
    f.write_text("B")
    os.utime(f, (t, t))
    assert run(pair).ok
    r = run(pair, compare_content=True)
    assert [x[0] for x in r.failed] == ["a.txt"]


def test_replaces_readonly_target(pair):
    src, dst = pair
    run(pair)
    os.chmod(dst / "a.txt", 0o444)
    (src / "a.txt").write_text("새 내용")
    assert run(pair).ok
    assert (dst / "a.txt").read_text() == "새 내용"


def test_validate_rejects_nested_same_missing(pair, tmp_path):
    src, dst = map(str, pair)
    assert fc.validate_pair(src, dst) is None
    for s, t in ((src, src), (src, os.path.join(src, "x", "y")), (src, str(tmp_path)),
                 (str(tmp_path / "없음"), dst), ("", dst), ("상대", dst)):
        assert fc.validate_pair(s, t), (s, t)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 전용")
def test_windows_long_path_junction_and_sharing_violation(pair):
    import ctypes
    from ctypes import wintypes
    src, dst = pair
    deep = os.path.join(fc._long(str(src)), *["긴이름" * 20] * 5)
    os.makedirs(deep)
    with open(os.path.join(deep, "깊은.txt"), "w") as f:
        f.write("deep")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(src / "정션"), str(src / "하위")],
                   check=True, capture_output=True)
    k = ctypes.WinDLL("kernel32")
    k.CreateFileW.restype = wintypes.HANDLE
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.CreateFileW(str(src / "a.txt"), 0x80000000, 0, None, 3, 0, None)
    try:
        r = run(pair)
    finally:
        k.CloseHandle(h)
    assert r.plan.links == ["정션"] and not (dst / "정션").exists()
    assert r.failed == [("a.txt", "다른 프로그램에서 사용 중")]
    assert os.path.isfile(os.path.join(fc._long(str(dst)), *["긴이름" * 20] * 5, "깊은.txt"))


def test_config_roundtrip_preserves_other_sections(tmp_path):
    import yaml
    path = tmp_path / "config.yaml"
    path.write_text("sync_pairs:\n- {local_path: C:/a, remote_path: b}\nlog_level: DEBUG\n",
                    encoding="utf-8")
    fc.save_copy_pairs([fc.CopyPair("D:\\업무", "E:\\업무")], path)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["log_level"] == "DEBUG" and raw["sync_pairs"][0]["remote_path"] == "b"
    assert fc.load_copy_pairs(path) == [fc.CopyPair("D:\\업무", "E:\\업무")]
    new = tmp_path / "new.yaml"
    fc.save_copy_pairs([], new)
    assert yaml.safe_load(new.read_text(encoding="utf-8"))["sync_pairs"] == []
