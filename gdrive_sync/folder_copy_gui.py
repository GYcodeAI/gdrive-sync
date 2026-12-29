"""PC 폴더 복사 창. 몇 시간 걸릴 수 있어 메인 창을 막지 않는(비모달) 창으로 띄운다."""

from __future__ import annotations

import logging
import os
import threading
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Callable, Optional

from gdrive_sync import folder_copy as fc
from gdrive_sync.sleep_inhibitor import SleepInhibitor

log = logging.getLogger(__name__)

MAX_SHOWN = 100     # 화면에는 이만큼만, 전체 목록은 보고서 파일에


def _fmt_time(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}시간 {m}분" if h else f"{m}분 {s}초" if m else f"{s}초"


class CopyPairDialog(tk.Toplevel):
    """원본·대상 폴더 한 쌍 입력. 결과는 self.result (CopyPair 또는 None)."""

    def __init__(self, parent, title: str, ok_text: str = "확인",
                 initial: Optional[fc.CopyPair] = None):
        super().__init__(parent)
        self.title(title)
        self.resizable(False, False)
        self.transient(parent)
        self.result: Optional[fc.CopyPair] = None

        main = ttk.Frame(self, padding=14)
        main.pack(fill="both", expand=True)
        self.source_var = tk.StringVar(value=initial.source if initial else "")
        self.target_var = tk.StringVar(value=initial.target if initial else "")
        for row, (label, var) in enumerate((
            ("원본 폴더 (여기서 읽기만 합니다)", self.source_var),
            ("대상 폴더 (원본 안의 내용이 이 폴더 안으로 들어갑니다)", self.target_var),
        )):
            ttk.Label(main, text=label).grid(row=row * 2, column=0, columnspan=2,
                                             sticky="w", pady=(0 if row == 0 else 10, 4))
            ttk.Entry(main, textvariable=var, width=64).grid(
                row=row * 2 + 1, column=0, sticky="ew", padx=(0, 6))
            ttk.Button(main, text="찾아보기...", width=12,
                       command=lambda v=var: self._browse(v)).grid(row=row * 2 + 1, column=1)
        btn = ttk.Frame(main)
        btn.grid(row=4, column=0, columnspan=2, sticky="e", pady=(16, 0))
        ttk.Button(btn, text=ok_text, width=12, command=self._on_ok).pack(side="left", padx=4)
        ttk.Button(btn, text="취소", width=10, command=self.destroy).pack(side="left")

        self.bind("<Return>", lambda e: self._on_ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self.update_idletasks()
        self.geometry(f"+{parent.winfo_rootx() + 40}+{parent.winfo_rooty() + 40}")
        self.grab_set()

    def _browse(self, var: tk.StringVar) -> None:
        cur = var.get().strip()
        picked = filedialog.askdirectory(
            parent=self, title="폴더 선택",
            initialdir=cur if os.path.isdir(cur) else str(Path.home()))
        if not picked:
            return
        picked = os.path.normpath(picked)
        var.set(picked)
        source = self.source_var.get().strip()
        if var is not self.target_var or not source:
            return
        # 탐색기 복사처럼 '원본 이름의 폴더째' 옮기려는 경우가 많다
        name = os.path.basename(os.path.normpath(source))
        if not name or os.path.basename(picked).lower() == name.lower():
            return
        if messagebox.askyesno(
            "대상 폴더",
            f"고른 폴더 안에 '{name}' 폴더를 만들어 그 안에 복사할까요?\n\n"
            f"예: {os.path.join(picked, name)}\n"
            f"아니요: {picked} 안에 바로 복사",
            parent=self,
        ):
            var.set(os.path.join(picked, name))

    def _on_ok(self) -> None:
        src, dst = self.source_var.get().strip(), self.target_var.get().strip()
        problem = fc.validate_pair(src, dst)
        if problem:
            messagebox.showwarning("폴더 확인", problem, parent=self)
            return
        self.result = fc.CopyPair(os.path.normpath(src), os.path.normpath(dst))
        self.destroy()


class FolderCopyWindow(tk.Toplevel):
    POLL_MS = 200

    def __init__(self, parent: tk.Misc, on_log: Optional[Callable[[str, str], None]] = None):
        super().__init__(parent)
        self.title("PC 폴더 복사")
        self.geometry("860x620")
        self.minsize(720, 520)
        self.on_log = on_log
        self.pairs = fc.load_copy_pairs()
        self._thread: Optional[threading.Thread] = None
        self._cancel = threading.Event()
        self._progress = fc.CopyProgress()
        self._outcome: list[tuple] = []         # 워커 → UI (append/pop 은 원자적)
        self._speed: deque[tuple[float, int]] = deque()
        self._close_when_done = False
        self._last_run: list[fc.CopyPair] = []
        self._inhibitor = SleepInhibitor()
        self._build()
        self._refresh()
        self.geometry(f"+{parent.winfo_rootx() + 30}+{max(0, parent.winfo_rooty())}")
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ── 화면 ──
    def _build(self) -> None:
        main = ttk.Frame(self, padding=12)
        main.pack(fill="both", expand=True)
        ttk.Label(main, justify="left", text=(
            "구글드라이브를 거치지 않고 이 PC의 폴더를 다른 폴더·드라이브로 복사합니다.\n"
            "원본과 대상 어느 쪽에서도 파일을 지우지 않으며, "
            "중단해도 다시 시작하면 끝난 파일은 건너뜁니다."
        )).pack(anchor="w", pady=(0, 8))

        # 하단부터 pack 해야 창을 줄여도 버튼이 잘리지 않는다
        bottom = ttk.Frame(main)
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        self.start_btn = ttk.Button(bottom, text="복사 시작", width=12, style="Accent.TButton",
                                    command=lambda: self._start_selected(False))
        self.preview_btn = ttk.Button(bottom, text="미리보기", width=12,
                                      command=lambda: self._start_selected(True))
        self.once_btn = ttk.Button(bottom, text="한 번만 복사...", width=14,
                                   command=self._on_once)
        self.retry_btn = ttk.Button(bottom, text="다시 시도", width=12, state="disabled",
                                    command=lambda: self._start(self._last_run, False))
        self.stop_btn = ttk.Button(bottom, text="중단", width=10, state="disabled",
                                   command=self._on_stop)
        for b in (self.start_btn, self.preview_btn, self.once_btn, self.retry_btn, self.stop_btn):
            b.pack(side="left", padx=(0, 4))
        ttk.Button(bottom, text="닫기", width=10, command=self.on_close).pack(side="right")

        self.compare_var = tk.BooleanVar(value=False)
        self.compare_chk = ttk.Checkbutton(
            main, variable=self.compare_var,
            text="복사 후 내용까지 비교 (양쪽을 모두 다시 읽어 시간이 더 걸림)")
        self.compare_chk.pack(side="bottom", anchor="w", pady=(8, 0))

        lst = ttk.LabelFrame(main, text="  저장된 폴더 쌍 (선택한 것만 복사, 선택이 없으면 전체)  ",
                             padding=8)
        lst.pack(fill="x")
        side = ttk.Frame(lst)
        side.pack(side="right", fill="y", padx=(8, 0))
        self.edit_btns = [
            ttk.Button(side, text=t, width=8, command=c)
            for t, c in (("추가", self._on_add), ("수정", self._on_edit), ("삭제", self._on_remove))
        ]
        for b in self.edit_btns:
            b.pack(pady=(0, 4))
        self.tree = ttk.Treeview(lst, columns=("source", "target"), show="headings", height=5)
        self.tree.heading("source", text="원본", anchor="w")
        self.tree.heading("target", text="대상", anchor="w")
        self.tree.column("source", width=330)
        self.tree.column("target", width=330)
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self._on_edit())

        self.status_var = tk.StringVar(value="준비됨")
        self.detail_var = tk.StringVar(value="")
        ttk.Label(main, textvariable=self.status_var).pack(anchor="w", pady=(10, 2))
        self.bar = ttk.Progressbar(main, mode="determinate", maximum=1000)
        self.bar.pack(fill="x")
        ttk.Label(main, textvariable=self.detail_var, foreground="#666").pack(
            anchor="w", pady=(2, 6))

        box = ttk.Frame(main)
        box.pack(fill="both", expand=True)
        self.text = tk.Text(box, height=8, wrap="word", state="disabled")
        bar = ttk.Scrollbar(box, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        for tag, color in (("info", "#333"), ("ok", "#0a7a2f"), ("warn", "#a65c00"),
                           ("err", "#c00")):
            self.text.tag_configure(tag, foreground=color)

    def _write(self, text: str, tag: str = "info") -> None:
        self.text.configure(state="normal")
        self.text.insert("end", text + "\n", tag)
        self.text.see("end")
        self.text.configure(state="disabled")

    def _refresh(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for i, p in enumerate(self.pairs):
            self.tree.insert("", "end", iid=str(i), values=(p.source, p.target))

    # ── 폴더 쌍 관리 ──
    def _save(self, pairs: list[fc.CopyPair]) -> None:
        try:
            fc.save_copy_pairs(pairs)
        except Exception as e:
            messagebox.showerror("저장 실패", f"설정 파일을 저장하지 못했습니다:\n{e}", parent=self)
            return
        self.pairs = pairs
        self._refresh()

    def _ask(self, title: str, **kw) -> Optional[fc.CopyPair]:
        dlg = CopyPairDialog(self, title, **kw)
        self.wait_window(dlg)
        return dlg.result

    def _on_add(self) -> None:
        p = self._ask("폴더 쌍 추가")
        if p:
            self._save([*self.pairs, p])

    def _on_edit(self) -> None:
        sel = self.tree.selection()
        if self.is_running() or len(sel) != 1:
            return
        i = int(sel[0])
        p = self._ask("폴더 쌍 수정", initial=self.pairs[i])
        if p:
            self._save([*self.pairs[:i], p, *self.pairs[i + 1:]])

    def _on_remove(self) -> None:
        sel = {int(i) for i in self.tree.selection()}
        if sel and messagebox.askyesno(
            "목록에서 삭제", f"{len(sel)}개를 목록에서 뺄까요?\n폴더와 파일은 그대로 남습니다.",
            parent=self,
        ):
            self._save([p for i, p in enumerate(self.pairs) if i not in sel])

    # ── 실행 ──
    def is_running(self) -> bool:
        return self._thread is not None

    def _on_once(self) -> None:
        p = self._ask("한 번만 복사", ok_text="복사 시작")
        if p:
            self._start([p], False)

    def _start_selected(self, preview: bool) -> None:
        sel = self.tree.selection()
        pairs = [self.pairs[int(i)] for i in sel] if sel else list(self.pairs)
        if not pairs:
            messagebox.showinfo("폴더 쌍 없음",
                                "[추가]로 폴더 쌍을 저장하거나 [한 번만 복사...]를 쓰세요.",
                                parent=self)
            return
        self._start(pairs, preview)

    def _start(self, pairs: list[fc.CopyPair], preview: bool) -> None:
        if self.is_running() or not pairs:
            return
        self._cancel.clear()
        self._outcome.clear()
        self._speed.clear()
        self._progress = fc.CopyProgress()
        if not preview:
            self._last_run = list(pairs)
            self._inhibitor.start()
        self._set_running(True)
        self._write(f"=== {'미리보기' if preview else '복사'} 시작 "
                    f"({time.strftime('%H:%M:%S')}, {len(pairs)}개 쌍) ===")
        self._thread = threading.Thread(
            target=self._work, args=(list(pairs), preview, self.compare_var.get()), daemon=True)
        self._thread.start()
        self.after(self.POLL_MS, self._poll)

    def _work(self, pairs: list[fc.CopyPair], preview: bool, compare: bool) -> None:
        for p in pairs:
            if self._cancel.is_set():
                break
            self._outcome.append(("begin", p, None))
            try:
                if preview:
                    problem = fc.validate_pair(p.source, p.target)
                    if problem:
                        self._outcome.append(("error", p, problem))
                        continue
                    self._progress.start_phase("파일 목록 확인")
                    plan = fc.build_plan(p.source, p.target, self._progress, self._cancel)
                    self._outcome.append(("plan", p, (plan, fc.free_space(p.target))))
                else:
                    r = fc.run_copy(p.source, p.target, compare_content=compare,
                                    progress=self._progress, cancel=self._cancel)
                    try:
                        report = fc.write_report(p, r)
                    except OSError:
                        log.exception("폴더 복사 보고서 저장 실패")
                        report = None
                    self._outcome.append(("result", p, (r, report)))
            except fc.CopyCancelled:
                self._outcome.append(("error", p, "중단했습니다."))
            except Exception as e:
                log.exception("폴더 복사 오류")
                self._outcome.append(("error", p, f"예상하지 못한 오류: {e}"))

    def _poll(self) -> None:
        # 살아있는지를 먼저 봐야 마지막 결과를 놓치지 않는다
        alive = self._thread is not None and self._thread.is_alive()
        try:
            while self._outcome:
                self._show(*self._outcome.pop(0))
            self._show_progress()
        except Exception:
            log.exception("폴더 복사 화면 갱신 오류")
        if alive:
            self.after(self.POLL_MS, self._poll)
            return
        self._thread = None
        self._inhibitor.stop()
        if self._close_when_done:
            self.destroy()
            return
        self._set_running(False)
        self.status_var.set("중단됨" if self._cancel.is_set() else "끝남")
        self.detail_var.set("")

    def _show_progress(self) -> None:
        s = self._progress.snapshot()
        if not s["phase"]:
            return
        cur = s["current"]
        if len(cur) > 90:
            cur = "…" + cur[-89:]
        self.detail_var.set(cur)
        if not s["files_total"]:
            self.status_var.set(f"{s['phase']} 중 · {s['files_done']:,}개 확인")
            self.bar["value"] = 0
            return
        now, done, total = time.monotonic(), s["bytes_done"], s["bytes_total"]
        if self._speed and done < self._speed[-1][1]:
            self._speed.clear()             # 단계가 바뀌었거나 실패분이 빠짐
        self._speed.append((now, done))
        while now - self._speed[0][0] > 15:
            self._speed.popleft()
        dt = now - self._speed[0][0]
        rate = (done - self._speed[0][1]) / dt if dt > 1 else 0
        frac = done / total if total else s["files_done"] / s["files_total"]
        self.bar["value"] = 1000 * min(1.0, frac)
        text = (f"{s['phase']} 중 · {s['files_done']:,}/{s['files_total']:,}개 · "
                f"{fc.format_size(done)} / {fc.format_size(total)} ({frac:.0%})")
        if rate > 0:
            text += (f" · 초당 {fc.format_size(rate)}"
                     f" · 약 {_fmt_time((total - done) / rate)} 남음")
        self.status_var.set(text)

    def _show_list(self, title: str, rows: list[str], tag: str) -> None:
        if not rows:
            return
        self._write(f"  {title}: {len(rows):,}개", tag)
        for r in rows[:MAX_SHOWN]:
            self._write(f"    · {r}", tag)
        if len(rows) > MAX_SHOWN:
            self._write(f"    · 외 {len(rows) - MAX_SHOWN:,}개", tag)

    def _show(self, kind: str, pair: fc.CopyPair, data) -> None:
        if kind == "begin":
            self._write(f"\n{pair.source}  →  {pair.target}")
            return
        if kind == "error":
            self._write(f"  {data}", "err")
            return
        report = None
        if kind == "plan":
            plan, free = data
            failed = plan.scan_errors
            self._write(f"  복사할 파일 {len(plan.to_copy):,}개 "
                        f"({fc.format_size(plan.bytes_to_copy)}), 이미 같음 {len(plan.same):,}개")
            enough = plan.space_needed <= free
            self._write(f"  대상 드라이브 여유 {fc.format_size(free)}"
                        + ("" if enough else " → 공간이 부족합니다"), "info" if enough else "err")
        else:
            r, report = data
            plan, failed = r.plan, r.failed
            self._show_result(pair, r)
        self._show_list("실패", [f"{rel} — {msg}" for rel, msg in failed], "err")
        self._show_list("대상이 더 새 파일이라 덮어쓰지 않음",
                        [i.rel for i in plan.target_newer], "warn")
        self._show_list("바로가기 폴더·링크라 복사하지 않음", plan.links, "warn")
        if report:
            self._write(f"  전체 기록: {report}")

    def _show_result(self, pair: fc.CopyPair, r: fc.CopyResult) -> None:
        summary = (f"복사 {r.copied:,}개 ({fc.format_size(r.copied_bytes)}), "
                   f"이미 같음 {len(r.plan.same):,}개, 걸린 시간 {_fmt_time(r.seconds)}")
        self._write(f"  {summary}")
        if r.aborted:
            self._write(f"  멈춤: {r.aborted}", "err")
        elif r.cancelled:
            self._write("  중단했습니다. [다시 시도]를 누르면 남은 파일부터 이어집니다.", "warn")
        elif r.ok:
            how = "내용까지 비교" if r.content_checked else "크기·수정시각 비교"
            self._write(f"  완료. {r.verified:,}개 파일을 확인했습니다 ({how}).", "ok")
        if self.on_log:
            state = f"멈춤: {r.aborted}" if r.aborted else "중단" if r.cancelled else "완료"
            self.on_log(f"PC 폴더 복사 {pair.source} → {pair.target}: {state}, {summary}, "
                        f"실패 {len(r.failed):,}개", "SUCCESS" if r.ok else "WARNING")

    def _set_running(self, on: bool) -> None:
        state = "disabled" if on else "normal"
        for b in (self.start_btn, self.preview_btn, self.once_btn, self.compare_chk,
                  *self.edit_btns):
            b.configure(state=state)
        self.retry_btn.configure(state="normal" if not on and self._last_run else "disabled")
        self.stop_btn.configure(state="normal" if on else "disabled")

    def _on_stop(self) -> None:
        self._cancel.set()
        self.stop_btn.configure(state="disabled")

    def on_close(self) -> None:
        if self.is_running():
            if messagebox.askyesno(
                "복사 진행 중",
                "복사를 중단하고 창을 닫을까요?\n다음에 다시 시작하면 끝난 파일은 건너뜁니다.",
                parent=self,
            ):
                self._close_when_done = True
                self._on_stop()
                if not self.is_running():   # 확인 창이 떠 있는 동안 끝난 경우
                    self.destroy()
            return
        self.destroy()

    def stop_and_wait(self, timeout: float = 5.0) -> None:
        """프로그램 종료 직전 호출 — 임시 파일을 치울 시간을 준다."""
        self._cancel.set()
        if self._thread is not None:
            self._thread.join(timeout)
        self._inhibitor.stop()
