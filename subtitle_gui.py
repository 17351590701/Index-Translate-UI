#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""字幕翻译工作台 —— 本地 Web 图形界面。

基于 translate_subtitles.py 的解析与翻译能力，提供：
  * 点击 / 拖拽上传字幕文件或整个文件夹
  * 模型选择：2B（轻量极速）/ 9B（均衡推荐）/ 35B（旗舰质量）
  * 源语言（自动检测 / 简体中文 / 日本語）与目标语言选择
  * 流式进度、逐文件结果、单文件下载、ZIP 打包下载、打开输出目录

运行：
  python subtitle_gui.py            # 自动寻找端口并打开浏览器
  python subtitle_gui.py --port 9000 --no-browser
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, quote, urlsplit

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import translate_subtitles as core  # noqa: E402

MODEL_MAP = {
    "2B": "Index-Translate-2B",
    "9B": "Index-Translate-9B",
    "35B": "Index-Translate-35B-A3B",
}
ALLOWED_EXTS = {".srt", ".vtt", ".lrc"}
OUTPUT_ROOT = APP_DIR / "outputs"
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
MAX_FILES = 300
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
HTML_FILE = APP_DIR / "subtitle_gui.html"


class ClientGone(Exception):
    """浏览器中途断开了流式连接。"""


_ZH_ALIASES = {"zh", "zh-hans", "zh-cn", "zhcn", "chs", "simplified", "简体中文", "中文"}
_JA_ALIASES = {"ja", "jp", "jpn", "japanese", "日本語", "日语"}


def resolve_direction(source: object, target: object) -> str:
    """把界面上的源语言/目标语言映射为 zh-ja 或 ja-zh。"""
    s = str(source if source is not None else "auto").strip().lower()
    t = str(target if target is not None else "zh").strip().lower()

    if s in ("", "auto", "自动", "自动检测"):
        s = "auto"
    elif s in _ZH_ALIASES:
        s = "zh"
    elif s in _JA_ALIASES:
        s = "ja"
    else:
        raise ValueError("不支持的源语言")

    if t in _ZH_ALIASES:
        t = "zh"
    elif t in _JA_ALIASES:
        t = "ja"
    else:
        raise ValueError("不支持的目标语言")

    if s != "auto" and s == t:
        raise ValueError("源语言与目标语言不能相同")

    return core.DIR_ZH_JA if t == "ja" else core.DIR_JA_ZH


_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def safe_relative_path(raw: str, fallback: str = "subtitle.srt") -> Path:
    """清洗浏览器传来的相对路径，防止目录穿越与非法文件名。"""
    raw = (raw or "").replace("\\", "/")
    parts: list[str] = []
    for part in PurePosixPath(raw).parts:
        if part in ("", ".", "/"):
            continue
        if re.fullmatch(r"[A-Za-z]:", part):
            continue
        cleaned = _BAD_CHARS.sub("_", part).strip()
        if not cleaned or cleaned in (".", ".."):
            continue
        parts.append(cleaned)
    if not parts:
        parts = [_BAD_CHARS.sub("_", fallback) or "subtitle.srt"]
    return Path(*parts[-8:])


def run_job(
    job_id: str,
    job_dir: Path,
    files: list,
    model_key: str,
    direction: str,
    emit,
) -> None:
    cfg = core.Config(
        model=MODEL_MAP[model_key],
        max_retries=4,
        retry_base_delay=2.0,
        timeout=120,
        request_delay=0.05,
    )
    cache: dict[str, str] = {}
    stats = {"requests": 0, "cache_hits": 0, "failed_units": 0}

    # 先解析全部文件，得到总字幕块数量
    parsed: list[dict] = []
    total_units = 0
    for idx, item in enumerate(files):
        if not isinstance(item, dict):
            continue
        rel = safe_relative_path(
            str(item.get("path") or item.get("name") or ""), f"subtitle_{idx + 1}.srt"
        )
        ext = rel.suffix.lower()
        entry: dict = {
            "rel": rel, "ext": ext, "kind": None, "lines": [], "units": [],
            "encoding": "-", "error": None, "newline": "\n", "trailing": False,
        }
        if ext not in ALLOWED_EXTS:
            entry["error"] = "不支持的字幕格式"
            parsed.append(entry)
            continue
        try:
            raw = base64.b64decode(str(item.get("data") or ""), validate=False)
        except Exception:
            raw = b""
        if not raw:
            entry["error"] = "文件为空或读取失败"
            parsed.append(entry)
            continue
        if len(raw) > MAX_FILE_BYTES:
            entry["error"] = "文件过大（上限 20 MB）"
            parsed.append(entry)
            continue

        text, enc = core.decode_bytes(raw)
        entry["encoding"] = enc
        entry["newline"] = "\r\n" if "\r\n" in text else "\n"
        entry["trailing"] = text.endswith(("\n", "\r"))
        if ext == ".lrc":
            lines, units = core.parse_lrc(text)
            entry["kind"] = "lrc"
        else:
            lines, units = core.parse_block_format(text)
            entry["kind"] = "block"
        entry["lines"] = lines
        entry["units"] = units
        total_units += len(units)
        parsed.append(entry)

    emit({
        "type": "plan", "job": job_id,
        "total_files": len(parsed), "total_units": total_units,
        "files": [
            {"path": p["rel"].as_posix(), "units": len(p["units"]), "error": p["error"]}
            for p in parsed
        ],
    })

    results: list[dict] = []
    done_units = 0

    for idx, p in enumerate(parsed):
        emit({"type": "file_start", "index": idx, "path": p["rel"].as_posix()})

        if p["error"] or not p["units"]:
            result = {
                "index": idx,
                "path": p["rel"].as_posix(),
                "output_name": None,
                "url": None,
                "units": 0,
                "failed": 0,
                "encoding": p["encoding"],
                "note": p["error"] or "未发现可翻译文本",
            }
            results.append(result)
            emit({"type": "file_done", "index": idx, "result": result})
            continue

        translations: dict[int, str] = {}
        failed = 0
        for u in p["units"]:
            try:
                translated = core.translate_block_text(u.text, direction, cfg, cache, stats)
                if direction == core.DIR_JA_ZH:
                    translated = core.to_simplified(translated)
                if not translated.strip():
                    raise RuntimeError("空译文")
                translations[u.id] = translated
            except Exception as e:
                failed += 1
                stats["failed_units"] += 1
                translations[u.id] = u.text
                print(
                    f"[gui] {p['rel'].as_posix()} 块 #{u.id} 失败: {e}",
                    file=sys.stderr,
                )
            done_units += 1
            emit({
                "type": "progress",
                "file_index": idx,
                "done_units": done_units,
                "total_units": total_units,
            })

        if p["kind"] == "lrc":
            out_lines = core.render_lrc(p["lines"], p["units"], translations)
        else:
            out_lines = core.render_block(p["lines"], p["units"], translations)
        content = p["newline"].join(out_lines)
        if p["trailing"]:
            content += p["newline"]

        suffix = core.target_suffix(direction)
        out_rel = p["rel"].with_name(f"{p['rel'].stem}.{suffix}{p['rel'].suffix}")
        dest = job_dir / out_rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")

        result = {
            "index": idx,
            "path": p["rel"].as_posix(),
            "output_name": out_rel.as_posix(),
            "url": f"/api/download?job={job_id}&file={idx}",
            "units": len(p["units"]),
            "failed": failed,
            "encoding": p["encoding"],
            "note": "",
            "dest": str(dest),
        }
        results.append(result)
        emit({
            "type": "file_done",
            "index": idx,
            "result": {k: v for k, v in result.items() if k != "dest"},
        })

    with JOBS_LOCK:
        JOBS[job_id] = {"dir": job_dir, "results": results, "created": time.time()}

    output_files = sum(1 for r in results if r.get("output_name"))
    emit({
        "type": "done",
        "job": job_id,
        "total_files": len(parsed),
        "output_files": output_files,
        "total_units": total_units,
        "failed_units": stats["failed_units"],
        "requests": stats["requests"],
        "cache_hits": stats["cache_hits"],
        "zip_url": f"/api/zip?job={job_id}",
        "output_dir": str(job_dir),
        "results": [{k: v for k, v in r.items() if k != "dest"} for r in results],
    })


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------
def handle_translate(handler: "Handler") -> None:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
        if length <= 0:
            raise ValueError("请求体为空")
        if length > MAX_TOTAL_BYTES * 2:
            raise ValueError("上传内容过大")
        payload = json.loads(handler.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("请求格式错误")

        model_key = str(payload.get("model") or "9B").upper()
        if model_key not in MODEL_MAP:
            raise ValueError("不支持的模型")
        direction = resolve_direction(payload.get("source"), payload.get("target"))
        files = payload.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("请先选择字幕文件")
        if len(files) > MAX_FILES:
            raise ValueError(f"一次最多处理 {MAX_FILES} 个文件")
    except Exception as e:
        handler._send_json(400, {"error": str(e)})
        return

    job_id = f"{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"
    job_dir = OUTPUT_ROOT / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True

    def emit(event: dict) -> None:
        try:
            handler.wfile.write(
                (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
            )
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            raise ClientGone()

    try:
        run_job(job_id, job_dir, files, model_key, direction, emit)
    except ClientGone:
        pass
    except Exception as e:  # 兜底：把异常作为事件返回给界面
        print(f"[gui] 任务异常: {e}", file=sys.stderr)
        try:
            emit({"type": "error", "message": str(e)})
        except Exception:
            pass


def handle_download(handler: "Handler", qs: dict) -> None:
    job_id = (qs.get("job") or [""])[0]
    try:
        file_idx = int((qs.get("file") or ["-1"])[0])
    except ValueError:
        file_idx = -1
    job = JOBS.get(job_id)
    if not job or not (0 <= file_idx < len(job["results"])):
        handler._send_json(404, {"error": "文件不存在或任务已过期"})
        return
    result = job["results"][file_idx]
    dest = Path(result.get("dest") or "")
    if not result.get("output_name") or not dest.is_file():
        handler._send_json(404, {"error": "文件不存在"})
        return
    try:
        data = dest.read_bytes()
    except OSError as e:
        handler._send_json(500, {"error": str(e)})
        return

    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header(
        "Content-Disposition",
        "attachment; filename=\"subtitle\"; "
        f"filename*=UTF-8''{quote(dest.name)}",
    )
    handler.end_headers()
    handler.wfile.write(data)


def handle_zip(handler: "Handler", qs: dict) -> None:
    job_id = (qs.get("job") or [""])[0]
    job = JOBS.get(job_id)
    if not job:
        handler._send_json(404, {"error": "任务不存在或已过期"})
        return
    buf = io.BytesIO()
    added = 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for r in job["results"]:
            if not r.get("output_name"):
                continue
            dest = Path(r.get("dest") or "")
            if dest.is_file():
                zf.write(dest, arcname=r["output_name"])
                added += 1
    if added == 0:
        handler._send_json(404, {"error": "没有可下载的译文"})
        return
    data = buf.getvalue()

    handler.send_response(200)
    handler.send_header("Content-Type", "application/zip")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header(
        "Content-Disposition",
        f"attachment; filename=\"subtitles_{job_id}.zip\"",
    )
    handler.end_headers()
    handler.wfile.write(data)


def handle_open_output(handler: "Handler") -> None:
    payload = handler._read_json()
    job_id = str((payload or {}).get("job") or "")
    job = JOBS.get(job_id)
    if not job:
        handler._send_json(404, {"ok": False, "error": "任务不存在"})
        return
    folder = str(job["dir"])
    try:
        if sys.platform.startswith("win"):
            os.startfile(folder)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder])
        else:
            subprocess.Popen(["xdg-open", folder])
        handler._send_json(200, {"ok": True})
    except Exception as e:
        handler._send_json(500, {"ok": False, "error": f"无法打开文件夹: {e}"})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默默认访问日志
        pass

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > MAX_TOTAL_BYTES * 2:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _serve_html(self) -> None:
        try:
            body = HTML_FILE.read_bytes()
        except OSError as e:
            self._send_json(500, {"error": f"界面文件读取失败: {e}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self._serve_html()
        elif path == "/api/download":
            handle_download(self, qs)
        elif path == "/api/zip":
            handle_zip(self, qs)
        elif path == "/api/health":
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/translate":
            handle_translate(self)
        elif path == "/api/open-output":
            handle_open_output(self)
        else:
            self._send_json(404, {"error": "not found"})


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True


def find_port(host: str, start: int) -> int:
    # 先尝试起始端口及附近 20 个；Windows 上部分端口段可能被系统保留，
    # 都不可用时退回让系统分配临时端口。
    for port in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, 0))
            return int(sock.getsockname()[1])
        except OSError as e:
            raise RuntimeError(f"找不到可用端口，请用 --port 手动指定: {e}") from e


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="字幕翻译工作台（本地 Web 界面）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=8765, help="起始端口")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)

    if not HTML_FILE.is_file():
        print(f"错误: 找不到界面文件 {HTML_FILE}", file=sys.stderr)
        return 1

    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    port = find_port(args.host, args.port)
    server = LocalServer((args.host, port), Handler)
    url = f"http://{args.host}:{port}/"

    print("=" * 58)
    print("  Index-Translate 字幕翻译工作台")
    print(f"  界面地址: {url}")
    print(f"  输出目录: {OUTPUT_ROOT}")
    print("  按 Ctrl+C 停止服务")
    print("=" * 58, flush=True)

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
