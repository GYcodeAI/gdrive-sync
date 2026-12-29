"""python -m gdrive_sync 실행 엔트리포인트."""

import sys


def _show_startup_error(e: BaseException) -> None:
    """pythonw 는 stderr 가 없어 시작 오류가 보이지 않는다 → 창으로 알린다."""
    if sys.platform != "win32" or sys.stderr is not None:
        return
    import ctypes
    ctypes.windll.user32.MessageBoxW(
        None,
        f"gdrive-sync 를 시작하지 못했습니다.\n\n{type(e).__name__}: {e}\n\n"
        f"Python: {sys.executable}\n"
        "프로그램 폴더의 launch-gui-debug.bat 를 실행하면 자세한 내용을 볼 수 있습니다.",
        "gdrive-sync 오류", 0x10,
    )


try:
    from gdrive_sync.cli import main
except Exception as e:
    _show_startup_error(e)
    raise

if __name__ == "__main__":
    main()
