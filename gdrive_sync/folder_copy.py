"""PC 폴더 → PC 폴더 복사 엔진 (Google Drive 와 무관, 삭제 없음).

원칙:
- 원본은 읽기만 한다. 대상에서도 아무것도 지우지 않는다.
- 임시 이름(~gdcopy_*.part)으로 복사한 뒤 완료된 것만 제 이름으로 바꾼다.
  → 언제 끊겨도 제 이름을 가진 파일은 항상 완전본이고, 다시 실행하면
    끝난 파일(크기·수정시각 동일)은 건너뛴다.
- 대상 파일이 원본보다 새것이면 덮어쓰지 않고 목록으로 알린다.

⚠ robocopy 를 쓰지 않는 이유 (2026-12-29 실측): 강제 중단된 파일은 크기가
원본과 같고 수정시각이 '지금'인 채 내용만 깨져 남는다. /XO(새 파일 보호)를 쓰면
/Z 여부와 무관하게 재실행 때 그 깨진 파일을 건너뛰고, /XO 를 빼면 대상의 새
파일을 덮어쓴다.
"""

from __future__ import annotations

import ctypes
import fnmatch
import hashlib
import logging
import os
import shutil
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from gdrive_sync.config import DEFAULT_CONFIG_DIR, DEFAULT_CONFIG_PATH

log = logging.getLogger(__name__)

# FAT/exFAT 의 수정시각 해상도가 2초라 그 이내는 같은 시각으로 본다
MTIME_TOLERANCE_SEC = 2.0
SMALL_FILE_WORKERS = 4
# 이보다 큰 파일은 한 개씩 — HDD 에서 큰 파일 동시 복사는 헤드 왕복으로 느려진다
LARGE_FILE_BYTES = 32 * 1024 * 1024
_CHUNK = 4 * 1024 * 1024

# 복사 대상에서 빼는 것: 오피스 잠금 파일, 썸네일 캐시, 이 프로그램의 동기화 상태
# (상태 파일이 따라가면 대상 폴더를 나중에 동기화 쌍으로 쓸 때 삭제로 오인될 수 있음)
EXCLUDE_FILES = ("~$*", "thumbs.db", ".gdrive_sync_*", "~gdcopy_*.part")
EXCLUDE_DIRS = ("$recycle.bin", "system volume information")

_LINK_TAGS = (0xA000000C, 0xA0000003)      # 심볼릭 링크, 정션
_FATAL_WINERRORS = (39, 112)               # 디스크 가득 참


class CopyCancelled(Exception):
    pass


class CopyAborted(Exception):
    """계속해도 의미가 없는 오류 (디스크 가득 참, 드라이브 분리 등)."""


@dataclass
class CopyPair:
    source: str
    target: str


@dataclass
class FileItem:
    rel: str
    size: int
    mtime: float


@dataclass
class CopyPlan:
    to_copy: list[FileItem] = field(default_factory=list)
    same: list[FileItem] = field(default_factory=list)
    target_newer: list[FileItem] = field(default_factory=list)
    dirs: list[tuple[str, float]] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    scan_errors: list[tuple[str, str]] = field(default_factory=list)
    bytes_to_copy: int = 0
    space_needed: int = 0


@dataclass
class CopyResult:
    plan: CopyPlan
    copied: int = 0
    copied_bytes: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    verified: int = 0
    content_checked: bool = False
    cancelled: bool = False
    aborted: str = ""
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not (self.failed or self.cancelled or self.aborted)


class CopyProgress:
    """워커 스레드가 갱신하고 UI 가 읽는 진행 상태."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.phase = ""
        self.current = ""
        self.files_done = self.files_total = 0
        self.bytes_done = self.bytes_total = 0

    def start_phase(self, phase: str, files: int = 0, size: int = 0) -> None:
        with self._lock:
            self.phase, self.current = phase, ""
            self.files_done, self.files_total = 0, files
            self.bytes_done, self.bytes_total = 0, size

    def add(self, size: int = 0, files: int = 0, current: str = "") -> None:
        with self._lock:
            self.bytes_done += size
            self.files_done += files
            if current:
                self.current = current

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {k: v for k, v in self.__dict__.items() if k != "_lock"}


# ──────────────────────────────────────────────────────────
# 경로·검사
# ──────────────────────────────────────────────────────────

def _long(path: str) -> str:
    """Windows 260자 제한을 피하는 확장 경로."""
    path = os.path.abspath(path)
    if sys.platform != "win32" or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _is_same_or_inside(child: str, parent: str) -> bool:
    """child 가 parent 자신이거나 그 하위인지. 문자열이 아니라 samefile 로 판정."""
    cur = os.path.realpath(child)
    while True:
        try:
            if os.path.samefile(cur, parent):
                return True
        except OSError:
            pass                # 아직 없는 대상 폴더 → 상위로
        up = os.path.dirname(cur)
        if up == cur:
            return False
        cur = up


def validate_pair(source: str, target: str) -> Optional[str]:
    """문제가 있으면 사용자에게 보일 문장, 없으면 None."""
    if not source.strip() or not target.strip():
        return "원본 폴더와 대상 폴더를 모두 지정하세요."
    if not (os.path.isabs(source) and os.path.isabs(target)):
        return "폴더는 드라이브 이름을 포함한 전체 경로로 지정하세요."
    if not os.path.isdir(source):
        return f"원본 폴더를 찾을 수 없습니다:\n{source}"
    anchor = Path(target).anchor
    if anchor and not os.path.exists(anchor):
        return f"대상 드라이브를 찾을 수 없습니다: {anchor}"
    if os.path.exists(target) and not os.path.isdir(target):
        return f"대상이 폴더가 아닙니다:\n{target}"
    if _is_same_or_inside(target, source):
        return "대상 폴더가 원본과 같거나 원본 안에 있습니다."
    if _is_same_or_inside(source, target):
        return "원본 폴더가 대상 폴더 안에 있습니다."
    return None


def _matches(name: str, patterns: tuple[str, ...]) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, p) for p in patterns)


def _check(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise CopyCancelled()


def _err_text(e: BaseException) -> str:
    code = getattr(e, "winerror", None)
    known = {
        5: "접근 권한 없음", 32: "다른 프로그램에서 사용 중", 33: "다른 프로그램에서 사용 중",
        39: "디스크 공간 부족", 112: "디스크 공간 부족", 23: "디스크 읽기 오류(CRC)",
        223: "파일이 너무 큼(FAT32는 4GB 미만만 가능)",
        1117: "디스크 입출력 오류",
    }
    if code in known:
        return known[code]
    return getattr(e, "strerror", None) or str(e) or type(e).__name__


def build_plan(source: str, target: str, progress: Optional[CopyProgress] = None,
               cancel: Optional[threading.Event] = None) -> CopyPlan:
    """원본을 훑어 복사할 것 / 이미 같은 것 / 대상이 더 새것을 나눈다. 쓰기 없음."""
    plan = CopyPlan()
    src_root, dst_root = _long(source), _long(target)
    biggest_replaced = 0
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        _check(cancel)
        try:
            with os.scandir(os.path.join(src_root, rel_dir)) as it:
                entries = list(it)
        except OSError as e:
            plan.scan_errors.append((rel_dir or ".", _err_text(e)))
            continue
        # 대상은 폴더 단위로 한 번에 읽는다 (파일마다 stat 하면 HDD 에서 느림)
        existing: dict[str, os.stat_result] = {}
        try:
            with os.scandir(os.path.join(dst_root, rel_dir)) as it:
                for d in it:
                    try:
                        existing[os.path.normcase(d.name)] = d.stat(follow_symlinks=False)
                    except OSError:
                        pass
        except OSError:
            pass
        for e in entries:
            rel = os.path.join(rel_dir, e.name)
            try:
                st = e.stat(follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in _LINK_TAGS:
                    plan.links.append(rel)
                    continue
                if e.is_dir(follow_symlinks=False):
                    if not _matches(e.name, EXCLUDE_DIRS):
                        plan.dirs.append((rel, st.st_mtime))
                        stack.append(rel)
                    continue
                if not stat.S_ISREG(st.st_mode) or _matches(e.name, EXCLUDE_FILES):
                    continue
            except OSError as ex:
                plan.scan_errors.append((rel, _err_text(ex)))
                continue
            item = FileItem(rel, st.st_size, st.st_mtime)
            old = existing.get(os.path.normcase(e.name))
            if old is None or not stat.S_ISREG(old.st_mode):
                plan.space_needed += item.size
            elif old.st_mtime > item.mtime + MTIME_TOLERANCE_SEC:
                plan.target_newer.append(item)
                continue
            elif (old.st_size == item.size
                  and abs(old.st_mtime - item.mtime) <= MTIME_TOLERANCE_SEC):
                plan.same.append(item)
                continue
            else:
                plan.space_needed += max(0, item.size - old.st_size)
                biggest_replaced = max(biggest_replaced, item.size)
            plan.to_copy.append(item)
            plan.bytes_to_copy += item.size
        if progress:
            progress.add(files=len(entries), current=rel_dir)
    plan.space_needed += biggest_replaced       # 교체 순간엔 옛 파일과 임시본이 공존
    return plan


def free_space(target: str) -> int:
    cur = os.path.abspath(target)
    while not os.path.exists(cur):
        up = os.path.dirname(cur)
        if up == cur:
            break
        cur = up
    return shutil.disk_usage(cur).free


# ──────────────────────────────────────────────────────────
# 파일 1개 복사
# ──────────────────────────────────────────────────────────

if sys.platform == "win32":
    from ctypes import wintypes

    _PROGRESS_ROUTINE = ctypes.WINFUNCTYPE(
        wintypes.DWORD,
        ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong, ctypes.c_longlong,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.LPVOID,
    )
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CopyFileExW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, _PROGRESS_ROUTINE,
        wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD,
    ]
    _k32.CopyFileExW.restype = wintypes.BOOL
    _k32.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]


def _copy_data(src: str, tmp: str, on_bytes: Callable[[int], None],
               cancel: Optional[threading.Event]) -> None:
    if sys.platform == "win32":
        last = 0

        def routine(_total, done, *_rest):
            nonlocal last
            on_bytes(done - last)
            last = done
            return 1 if cancel is not None and cancel.is_set() else 0   # 1=PROGRESS_CANCEL

        if not _k32.CopyFileExW(src, tmp, _PROGRESS_ROUTINE(routine), None, None, 0):
            code = ctypes.get_last_error()
            on_bytes(-last)
            _check(cancel)
            raise ctypes.WinError(code)
        return
    done = 0
    try:
        with open(src, "rb") as r, open(tmp, "wb") as w:
            while True:
                _check(cancel)
                buf = r.read(_CHUNK)
                if not buf:
                    break
                w.write(buf)
                done += len(buf)
                on_bytes(len(buf))
        shutil.copystat(src, tmp)
    except BaseException:
        on_bytes(-done)
        raise


def _tmp_path(dst: str) -> str:
    folder, name = os.path.split(dst)
    digest = hashlib.sha1(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return os.path.join(folder, f"~gdcopy_{digest}.part")


def _remove_tmp(tmp: str) -> None:
    try:
        os.chmod(tmp, stat.S_IWRITE | stat.S_IREAD)
        os.remove(tmp)
    except OSError:
        pass


def copy_one(src: str, dst: str, on_bytes: Callable[[int], None] = lambda n: None,
             cancel: Optional[threading.Event] = None) -> None:
    """임시 이름으로 복사 후 교체. 실패·중단 시 기존 대상 파일은 그대로 남는다."""
    tmp = _tmp_path(dst)
    try:
        _copy_data(src, tmp, on_bytes, cancel)
        try:
            os.replace(tmp, dst)
        except PermissionError:
            # 읽기 전용 대상은 Windows 에서 교체가 거부된다
            if not os.path.isfile(dst) or os.access(dst, os.W_OK):
                raise
            os.chmod(dst, stat.S_IWRITE | stat.S_IREAD)
            os.replace(tmp, dst)
    except BaseException:
        _remove_tmp(tmp)
        raise


# ──────────────────────────────────────────────────────────
# 실행
# ──────────────────────────────────────────────────────────

def _same_bytes(a: str, b: str, progress: CopyProgress,
                cancel: Optional[threading.Event]) -> bool:
    with open(a, "rb") as fa, open(b, "rb") as fb:
        while True:
            _check(cancel)
            x, y = fa.read(_CHUNK), fb.read(_CHUNK)
            if x != y:
                return False
            if not x:
                return True
            progress.add(size=len(x))


def _copy_items(items: list[FileItem], src_root: str, dst_root: str,
                result: CopyResult, progress: CopyProgress,
                cancel: threading.Event) -> list[tuple[FileItem, str]]:
    failed: list[tuple[FileItem, str]] = []
    lock = threading.Lock()
    fatal: list[str] = []

    def work(item: FileItem) -> None:
        if cancel.is_set() or fatal:
            return
        progress.add(current=item.rel)
        try:
            copy_one(os.path.join(src_root, item.rel), os.path.join(dst_root, item.rel),
                     lambda n: progress.add(size=n), cancel)
        except CopyCancelled:
            return
        except OSError as e:
            with lock:
                failed.append((item, _err_text(e)))
                if getattr(e, "winerror", None) in _FATAL_WINERRORS or e.errno == 28:
                    fatal.append("대상 디스크 공간이 부족해 멈췄습니다.")
                elif not os.path.isdir(dst_root):
                    fatal.append("대상 폴더에 접근할 수 없어 멈췄습니다. 드라이브 연결을 확인하세요.")
                elif not os.path.isdir(src_root):
                    fatal.append("원본 폴더에 접근할 수 없어 멈췄습니다. 드라이브 연결을 확인하세요.")
            return
        with lock:
            result.copied += 1
            result.copied_bytes += item.size
        progress.add(files=1)

    small = [i for i in items if i.size < LARGE_FILE_BYTES]
    with ThreadPoolExecutor(SMALL_FILE_WORKERS, thread_name_prefix="copy") as pool:
        list(pool.map(work, small))
    for item in items:
        if item.size >= LARGE_FILE_BYTES:
            work(item)
    if fatal:
        result.failed.extend((i.rel, m) for i, m in failed)
        raise CopyAborted(fatal[0])
    _check(cancel)
    return failed


def _finish_dirs(plan: CopyPlan, created: set[str], src_root: str, dst_root: str) -> None:
    """하위 폴더의 숨김 등 속성과 수정시각을 맞춘다 (깊은 곳부터). 실패는 무시."""
    for rel, mtime in sorted(plan.dirs, key=lambda d: d[0].count(os.sep), reverse=True):
        dst = os.path.join(dst_root, rel)
        try:
            os.utime(dst, (mtime, mtime))
            if sys.platform == "win32" and rel in created:
                attrs = os.stat(os.path.join(src_root, rel)).st_file_attributes
                _k32.SetFileAttributesW(dst, attrs & 0x7)   # 읽기전용·숨김·시스템
        except OSError:
            pass


def _verify(source: str, target: str, result: CopyResult, compare_content: bool,
            progress: CopyProgress, cancel: threading.Event) -> None:
    """원본을 다시 훑어 대상에 다 있는지 확인. 복사 때의 기록을 믿지 않는다."""
    progress.start_phase("결과 확인")
    after = build_plan(source, target, progress, cancel)
    known = {rel for rel, _ in result.failed}
    for rel, msg in after.scan_errors:
        if rel not in known:
            result.failed.append((rel, msg))
            known.add(rel)
    for item in after.to_copy:
        if item.rel not in known:
            result.failed.append((item.rel, "복사하는 동안 원본이 바뀌었거나 대상에 없음"))
    result.verified = len(after.same)
    if not compare_content:
        return
    progress.start_phase("내용 비교", len(after.same), sum(i.size for i in after.same))
    src_root, dst_root = _long(source), _long(target)
    good = 0
    for item in after.same:
        _check(cancel)
        progress.add(current=item.rel)
        try:
            same = _same_bytes(os.path.join(src_root, item.rel),
                               os.path.join(dst_root, item.rel), progress, cancel)
            if same:
                good += 1
            else:
                result.failed.append((item.rel, "크기·시각은 같지만 내용이 다름"))
        except OSError as e:
            result.failed.append((item.rel, f"내용 비교 실패: {_err_text(e)}"))
        progress.add(files=1)
    result.verified = good
    result.content_checked = True


def run_copy(source: str, target: str, *, compare_content: bool = False,
             progress: Optional[CopyProgress] = None,
             cancel: Optional[threading.Event] = None,
             retry_wait: float = 2.0) -> CopyResult:
    """계획 → 복사 → 실패분 1회 재시도 → 결과 확인. 예외 대신 CopyResult 로 알린다."""
    progress = progress or CopyProgress()
    cancel = cancel or threading.Event()
    started = time.monotonic()
    result = CopyResult(plan=CopyPlan())
    try:
        problem = validate_pair(source, target)
        if problem:
            raise CopyAborted(problem)
        progress.start_phase("파일 목록 확인")
        plan = result.plan = build_plan(source, target, progress, cancel)
        free = free_space(target)
        if plan.space_needed > free:
            raise CopyAborted(
                f"대상 디스크 공간이 부족합니다. 필요 {format_size(plan.space_needed)}, "
                f"여유 {format_size(free)}")
        src_root, dst_root = _long(source), _long(target)
        os.makedirs(dst_root, exist_ok=True)
        created: set[str] = set()
        for rel, _ in plan.dirs:            # build_plan 은 상위 폴더를 먼저 넣는다
            _check(cancel)
            path = os.path.join(dst_root, rel)
            if not os.path.isdir(path):
                try:
                    os.makedirs(path, exist_ok=True)
                    created.add(rel)
                except OSError as e:
                    result.failed.append((rel, f"폴더 생성 실패: {_err_text(e)}"))
        progress.start_phase("복사", len(plan.to_copy), plan.bytes_to_copy)
        failed = _copy_items(plan.to_copy, src_root, dst_root, result, progress, cancel)
        if failed:
            if cancel.wait(retry_wait):
                raise CopyCancelled()
            failed = _copy_items([i for i, _ in failed], src_root, dst_root,
                                 result, progress, cancel)
        result.failed.extend((i.rel, m) for i, m in failed)
        _finish_dirs(plan, created, src_root, dst_root)
        _verify(source, target, result, compare_content, progress, cancel)
    except CopyCancelled:
        result.cancelled = True
    except CopyAborted as e:
        result.aborted = str(e)
    except OSError as e:
        result.aborted = _err_text(e)
    result.seconds = time.monotonic() - started
    return result


# ──────────────────────────────────────────────────────────
# 설정·보고서
# ──────────────────────────────────────────────────────────

def format_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024:
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def _load_raw(path: Path) -> dict[str, Any]:
    import yaml
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    from gdrive_sync.config import default_config_template
    raw = default_config_template()
    raw["sync_pairs"] = []      # 예시 동기화 쌍이 실제 설정으로 저장되지 않게
    return raw


def load_copy_pairs(path: Path = DEFAULT_CONFIG_PATH) -> list[CopyPair]:
    if not path.exists():
        return []
    return [CopyPair(str(p["source"]), str(p["target"]))
            for p in (_load_raw(path).get("copy_pairs") or [])]


def save_copy_pairs(pairs: list[CopyPair], path: Path = DEFAULT_CONFIG_PATH) -> None:
    from gdrive_sync.config import save_config
    raw = _load_raw(path)
    raw["copy_pairs"] = [{"source": p.source, "target": p.target} for p in pairs]
    save_config(raw, path)


def write_report(pair: CopyPair, result: CopyResult,
                 folder: Path = DEFAULT_CONFIG_DIR / "copy_reports") -> Path:
    """실패·보류 목록 전체를 텍스트로 남긴다 (메모장·엑셀에서 열리게 BOM 포함)."""
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%y%m%d_%H%M%S")
    path = folder / f"폴더 복사_{stamp}.txt"
    n = 2
    while path.exists():
        path = folder / f"폴더 복사_{stamp}_{n}.txt"
        n += 1
    p = result.plan
    state = (f"중단됨: {result.aborted}" if result.aborted else
             "사용자가 중단함" if result.cancelled else
             "완료" if result.ok else "일부 실패")
    lines = [
        f"원본: {pair.source}", f"대상: {pair.target}", f"결과: {state}",
        f"복사 {result.copied}개 ({format_size(result.copied_bytes)}), "
        f"이미 같음 {len(p.same)}개, 확인됨 {result.verified}개"
        + (" (내용 비교)" if result.content_checked else ""),
    ]
    for title, rows in (
        ("실패", [f"{r}\t{m}" for r, m in result.failed]),
        ("대상이 더 새 파일이라 덮어쓰지 않음", [i.rel for i in p.target_newer]),
        ("바로가기 폴더·링크라 복사하지 않음", p.links),
    ):
        if rows:
            lines += ["", f"[{title}] {len(rows)}개", *rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig", errors="replace")
    return path
