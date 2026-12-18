"""把字幕翻译工作台打包成单文件 EXE（输出到项目根目录）。

用法：python build_exe.py
产物：Index-Translate.exe
"""

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NAME = "Index-Translate"
EXE = ROOT / f"{NAME}.exe"
ICON = ROOT / "app.ico"
WORK_DIR = ROOT / "build"


def main() -> int:
    missing = []
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        missing.append("pyinstaller")
    try:
        import webview  # noqa: F401
    except ImportError:
        missing.append("pywebview")
    if missing:
        print("缺少依赖，请先执行：pip install " + " ".join(missing))
        return 1
    if not ICON.is_file():
        print(f"缺少图标文件: {ICON}")
        return 1

    # 清理上次产物（EXE 正在运行时会删除失败）
    for path in (EXE, ROOT / "dist"):
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            try:
                path.unlink()
            except OSError as e:
                print(f"无法覆盖 {path.name}，请先关闭正在运行的程序：{e}")
                return 1
    shutil.rmtree(WORK_DIR, ignore_errors=True)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile", "--windowed",
        "--name", NAME,
        "--icon", str(ICON),
        "--add-data", f"{ROOT / 'subtitle_gui.html'};.",
        "--collect-all", "webview",
        "--hidden-import", "clr",
        "--distpath", str(ROOT),
        "--workpath", str(WORK_DIR),
        "--specpath", str(WORK_DIR),
        str(ROOT / "subtitle_gui.py"),
    ]
    print("执行:", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=ROOT)
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    if result.returncode != 0 or not EXE.is_file():
        print("打包失败")
        return result.returncode or 1

    print(f"打包完成: {EXE}")
    print(f"文件大小: {EXE.stat().st_size / 1024 / 1024:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
