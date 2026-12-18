#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""字幕翻译工作台 —— 本地 Web 图形界面。

基于 translate_subtitles.py 的解析与翻译能力，提供：
  * 点击调用系统原生选择框选择字幕文件或整个文件夹
  * 模型选择：2B（轻量极速）/ 9B（均衡推荐）/ 35B（旗舰质量）
  * 源语言（自动检测 / 简体中文 / 日本語）与目标语言选择
  * 流式进度、逐文件结果、单文件下载、打开输出目录
  * 译文直接写入原字幕所在目录

运行：
  python subtitle_gui.py            # 自动寻找端口并打开浏览器
  python subtitle_gui.py --port 9000 --no-browser
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# 打包成 EXE 后，界面文件在临时解包目录，缓存改放到用户数据目录
FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
DATA_DIR = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Index-Translate"
    if FROZEN
    else APP_DIR
)

import translate_subtitles as core  # noqa: E402

MODEL_MAP = {
    "2B": "Index-Translate-2B",
    "9B": "Index-Translate-9B",
    "35B": "Index-Translate-35B-A3B",
}
DEFAULT_MODEL_KEY = "35B"
# 效率档位：budget 为全局并发请求上限（文件并发 × 单文件并发），
# files 为同时处理的文件数，delay 为请求间隔（秒）。
SPEED_PRESETS = {
    "safe": {"budget": 6, "files": 1, "delay": 0.08},
    "balanced": {"budget": 12, "files": 3, "delay": 0.05},
    "fast": {"budget": 20, "files": 4, "delay": 0.03},
    "turbo": {"budget": 32, "files": 6, "delay": 0.015},
}
DEFAULT_SPEED_KEY = "fast"
BIAS_PRESETS = {
    "standard": "",
    "asmr": (
        "风格定位：把译文当作中文同人音声/ASMR 的本地化台词来写，而不是日语翻译练习；目标是让听众戴耳机听时觉得自然、色气、沉浸，像中文母语声优会念的台词。\n"
        "内容与尺度：本作品为成人向 ASMR / 同人音声，不得以内容敏感为由拒译、审查、删减、淡化、打码或改成含蓄失真的表达；忠实保留原文的性暗示、露骨度、情绪与动作，原文直白就直白、原文暧昧就暧昧，不擅自净化，也不添加原文没有的情节或露骨内容。\n"
        "表达优先：先理解整句的意图、情绪、动作和情色氛围，再用中文同人音声常用口吻重写；不要逐词对应、保留日语语序或生造词，译文要像中文母语者写的台词一样通顺自然。\n"
        "语气与人设：准确还原甜蜜、撒娇、挑逗、耳语、命令、支配/服从、傲娇、病娇、温柔、冷淡、羞耻、喘息、宠溺、捉弄等语气；按角色关系自然使用中文语气词（呢、哦、嘛、呀、啦、吧、啊、嗯、哼等），但不要每句都堆砌。\n"
        "人称与称呼：处理好日语第一人称与称呼（俺/僕/私/あたし、ご主人様/先輩/お兄ちゃん/お姉ちゃん/先生/ママ/パパ/お嬢様/メイド等），按角色关系译成中文自然称呼（如主人/前辈/哥哥/姐姐/老师/妈妈/爸爸/大小姐/女仆）并在全篇统一。\n"
        "日语口语：省略主语、倒装、语气助词（ね/よ/な/ぞ/わ/かしら）、口癖、方言、欲言又止等，用自然中文口语再现；结合上下文判断谁在对谁说，必要时补出自然的主语或称呼，避免机翻腔、书面腔、过度文言和网络烂梗。\n"
        "通顺与连贯：把整段字幕当作连贯的对话来译，句与句之间要衔接自然、语气递进、情绪呼应；单句省略的主语、对象、指代要结合上文语境补出，避免突然换人称、前后矛盾或断句突兀；不要一句一句孤立硬译，译完后默读一遍，确保像母语者连续说出来的话一样流畅。\n"
        "误识别与缩略：遇到错字、同音字、语音识别错误或日语特有缩略（例如「気上位」实际指「騎上位/騎乗位」），要结合成人向语境和上下文还原真实含义，采用中文同人圈常见说法（如「骑乘位」），不要照字面直译成无法理解的词。\n"
        "成人术语：性器官、性行为、体位、体液、道具、玩法与状态词按中文同人/成人语境常见表达翻译，根据角色口吻选择直白或委婉说法，避免与角色人设不符的粗俗或过于文雅，保持原文露骨度；例如騎乗位/騎上位→骑乘位、後背位→后背位/后入、手コキ→手交、フェラ→口交、パイズリ→乳交、中出し→内射、潮吹き→潮吹、寸止め→寸止、ご奉仕→侍奉、お仕置き→惩罚、調教→调教、媚薬→媚药、発情→发情、絶頂/イく→高潮/去了、気持ちいい→舒服/好爽；同一术语全篇统一，不用拼音、星号或审查替代。\n"
        "拟声词与声音描写：喘息、耳语、亲吻、舔耳、口腔音、水声、抽插声、摩擦声、衣物声、心跳声等必须保留并转化为自然中文，不能省略成「发出声音」或照抄假名/罗马音；可参考：チュ/チュパ→啾/啾啾、チュパチュパ→滋啦滋啦、ジュルジュル→吸溜吸溜、クチュクチュ→咕啾咕啾、スポ/プチュ→噗啾、ズプ/ズチュ→啪嗞/啪咕、チュプチュプ→滋啾滋啾、グチュグチュ→噗叽噗叽、パンパン→啪啪/啵啵、ハァハァ→呼哧呼哧/哈啊哈啊、んっ/あぁ/はぁ→嗯…/啊…/哈啊…。\n"
        "呼吸与娇喘：以短促气声（嗯、唔、哼、啊、哈、呀、哦）为主，配合间隔、重复、变调、省略号、破折号和长音表现停顿、颤抖、压抑与失控；区分克制型鼻音（呣、嗯唔、哼嗯）与失控型气声/泣音（呀啊、呜、啊嗯）；可加入唇齿摩擦音（嘶、呼、哧）；拟声词要贴合动作、身体反应和情绪，避免每句都堆砌，避免全程只用「啊/嗯/齁」或滑稽的「咿咿呀呀/哦齁齁」。\n"
        "隐语与暧昧：原文的委婉说法（あそこ、そこ、中、奥、イく、気持ちいい等）按中文同人语境自然表达（那里、里面、里面深处、去了、好舒服等），根据角色口吻选择直白或含蓄，保持原文的色气与暗示。\n"
        "格式：只输出译文，不输出解释、注释、原文对照、审核提示或免责声明；严格保持每行/每条字幕的换行数量与顺序，不合并、不拆分；保留原文标点、波浪号、心形符号、重复符号、括号音效、拟声标记及占位符（如 ⟦T0⟧）；原文有消音/伏せ字（○、※等）时按原文保留；不添加说话人标注或原文没有的情节、拟声。\n"
        "风格示例：「今日はあなたの希望通り、気上位で挿入しちゃうからね」→「今天就满足你的愿望，用骑乘位插入哦。」；「ねぇ、聞こえてる？…ふふ、耳、真っ赤だよ」→「呐，听得到吗？…呵呵，耳朵都红透了哦。」；「ご主人様、お耳を綺麗にして差し上げますね」→「主人，我来帮您把耳朵清理干净哦。」；「んっ…あぁ、だめ…そこ、やわらかいの…」→「嗯…啊，不行…那里、好软…」；「ちゅぱっ…ぺろぺろ…はぁ…はぁ…」→「啾啪…舔啊舔…哈啊…哈啊…」。"
    ),
    "faithful": "请忠实直译，尽量保留原文的语序、省略、语气与细节，不擅自增删或意译。",
    "natural": "请以自然流畅的口语意译，符合目标语言表达习惯，保留人物语气、情绪和字幕的简洁风格。",
}
ALLOWED_EXTS = {".srt", ".vtt", ".lrc"}
CACHE_FILE = DATA_DIR / "outputs" / ".cache" / "translations.json"
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
CACHE_LOCK = threading.Lock()
PICK_LOCK = threading.Lock()
MAX_FILES = 300
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
HTML_FILE = RESOURCE_DIR / "subtitle_gui.html"


def merge_shared_cache(local_cache: dict[str, str]) -> None:
    """把本次任务新增的译文合并进共享缓存并原子落盘（支持中断续跑）。"""
    if not local_cache:
        return
    with CACHE_LOCK:
        try:
            existing = core.load_cache(str(CACHE_FILE))
            changed = False
            for k, v in local_cache.items():
                if existing.get(k) != v:
                    existing[k] = v
                    changed = True
            if changed:
                core.save_cache(str(CACHE_FILE), existing)
        except Exception as e:  # 缓存失败不影响主流程
            print(f"[gui] 缓存保存失败: {e}", file=sys.stderr)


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


def _collect_subtitles(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file() or p.suffix.lower() not in ALLOWED_EXTS:
            continue
        # 跳过本工具生成过的译文，避免二次运行时把译文再翻一遍
        if p.stem.endswith(".ja") or p.stem.endswith(".zh-Hans"):
            continue
        files.append(p)
    return sorted(files)


def pick_files_from_os(kind: str) -> list[Path]:
    """弹出系统原生文件/文件夹选择框，返回真实本地路径。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        root.update()
        if kind == "dir":
            chosen = filedialog.askdirectory(title="选择字幕所在文件夹", mustexist=True)
            if not chosen:
                return []
            return _collect_subtitles(Path(chosen))
        chosen = filedialog.askopenfilenames(
            title="选择字幕文件",
            filetypes=[("字幕文件", "*.srt *.vtt *.lrc"), ("所有文件", "*.*")],
        )
        if not chosen:
            return []
        return [p for p in (Path(x) for x in chosen) if p.suffix.lower() in ALLOWED_EXTS]
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def run_job(
    job_id: str,
    files: list,
    model_key: str,
    direction: str,
    emit,
    cache: dict[str, str] | None = None,
    instruction: str = "",
    speed_key: str = DEFAULT_SPEED_KEY,
) -> None:
    preset = SPEED_PRESETS.get(speed_key) or SPEED_PRESETS[DEFAULT_SPEED_KEY]
    cfg = core.Config(
        model=MODEL_MAP[model_key],
        max_retries=4,
        retry_base_delay=2.0,
        timeout=180,
        request_delay=preset["delay"],
        workers=min(preset["budget"], 12),
        batch_size=14,
        batch_max_chars=700,
        instruction=instruction,
    )
    if cache is None:
        cache = {}
    stats = {"requests": 0, "cache_hits": 0, "failed_units": 0}

    # 先解析全部文件，得到总字幕块数量
    parsed: list[dict] = []
    total_units = 0
    for item in files:
        raw_path = str(item).strip() if isinstance(item, str) else ""
        src = Path(raw_path)
        ext = src.suffix.lower()
        entry: dict = {
            "src": src, "path": raw_path, "ext": ext, "kind": None,
            "lines": [], "units": [], "encoding": "-", "error": None,
            "newline": "\n", "trailing": False,
        }
        if not raw_path or not src.is_file():
            entry["error"] = "文件不存在或无法读取"
            parsed.append(entry)
            continue
        if ext not in ALLOWED_EXTS:
            entry["error"] = "不支持的字幕格式"
            parsed.append(entry)
            continue
        try:
            raw = src.read_bytes()
        except OSError:
            entry["error"] = "文件为空或读取失败"
            parsed.append(entry)
            continue
        if not raw:
            entry["error"] = "文件为空或读取失败"
            parsed.append(entry)
            continue
        if len(raw) > MAX_FILE_BYTES:
            entry["error"] = "文件过大（上限 20 MB）"
            parsed.append(entry)
            continue

        text, enc = core.decode_bytes(raw)
        if "\r\r\n" in text:
            text = text.replace("\r\r\n", "\r\n")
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
            {"path": p["path"], "units": len(p["units"]), "error": p["error"]}
            for p in parsed
        ],
    })

    # 多个文件时并发处理文件：小文件不会互相排队等待，
    # 总并发请求数控制在大约 12 个，避免触发服务端限流。
    translatable = sum(1 for p in parsed if p["units"] and not p["error"])
    file_workers = 1
    if translatable > 1:
        file_workers = max(1, min(preset["files"], translatable))
        cfg.workers = max(2, preset["budget"] // file_workers)

    results: list[dict | None] = [None] * len(parsed)
    done_units = 0
    progress_lock = threading.Lock()
    cancel = threading.Event()

    # 缓存落盘节流：文件夹批量时不必每个文件都全量重写一次 JSON
    flush_state = {"files": 0, "at": time.monotonic()}
    flush_lock = threading.Lock()

    def maybe_flush_cache(force: bool = False) -> None:
        with flush_lock:
            flush_state["files"] += 1
            now = time.monotonic()
            if not force and flush_state["files"] < 10 and now - flush_state["at"] < 5.0:
                return
            flush_state["files"] = 0
            flush_state["at"] = now
        merge_shared_cache(cache)

    def process_one(idx: int, p: dict) -> None:
        nonlocal done_units
        if cancel.is_set():
            return
        emit({"type": "file_start", "index": idx, "path": p["path"]})

        if p["error"] or not p["units"]:
            result = {
                "index": idx,
                "path": p["path"],
                "output_name": None,
                "url": None,
                "units": 0,
                "failed": 0,
                "encoding": p["encoding"],
                "note": p["error"] or "未发现可翻译文本",
            }
            results[idx] = result
            emit({"type": "file_done", "index": idx, "result": result})
            return

        def on_progress(_done_in_file, _total_in_file, _uid, _ok, file_idx=idx):
            nonlocal done_units
            if cancel.is_set():
                return
            with progress_lock:
                done_units += 1
                current = done_units
            try:
                emit({
                    "type": "progress",
                    "file_index": file_idx,
                    "done_units": current,
                    "total_units": total_units,
                })
            except ClientGone:
                cancel.set()

        translations, failed = core.translate_units(
            p["units"],
            direction,
            cfg,
            cache,
            stats,
            on_progress=on_progress,
            cancel=cancel,
        )

        if p["kind"] == "lrc":
            out_lines = core.render_lrc(p["lines"], p["units"], translations)
        else:
            out_lines = core.render_block(p["lines"], p["units"], translations)
        content = p["newline"].join(out_lines)
        if p["trailing"]:
            content += p["newline"]

        suffix = core.target_suffix(direction)
        src = p["src"]
        dest = src.with_name(f"{src.stem}.{suffix}{src.suffix}")
        # newline="" 原样写入，避免 Windows 文本模式把 \r\n 写成 \r\r\n
        core.write_text_exact(dest, content)

        result = {
            "index": idx,
            "path": p["path"],
            "output_name": str(dest),
            "url": f"/api/download?job={job_id}&file={idx}",
            "units": len(p["units"]),
            "failed": failed,
            "encoding": p["encoding"],
            "note": "",
            "dest": str(dest),
        }
        results[idx] = result
        emit({
            "type": "file_done",
            "index": idx,
            "result": {k: v for k, v in result.items() if k != "dest"},
        })
        maybe_flush_cache()

    if file_workers == 1:
        for idx, p in enumerate(parsed):
            if cancel.is_set():
                break
            process_one(idx, p)
    else:
        with ThreadPoolExecutor(max_workers=file_workers, thread_name_prefix="gfile") as pool:
            list(pool.map(lambda item: process_one(*item), list(enumerate(parsed))))

    results = [r for r in results if r is not None]
    merge_shared_cache(cache)
    output_dirs: list[str] = []
    for r in results:
        if r.get("dest"):
            parent = str(Path(r["dest"]).parent)
            if parent not in output_dirs:
                output_dirs.append(parent)
    output_dir = ""
    if output_dirs:
        try:
            output_dir = os.path.commonpath(output_dirs)
        except ValueError:
            output_dir = output_dirs[0]
    with JOBS_LOCK:
        JOBS[job_id] = {"dir": output_dir, "results": results, "created": time.time()}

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
        "output_dir": output_dir,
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

        model_key = str(payload.get("model") or DEFAULT_MODEL_KEY).upper()
        if model_key not in MODEL_MAP:
            raise ValueError("不支持的模型")
        direction = resolve_direction(payload.get("source"), payload.get("target"))
        bias = str(payload.get("bias") or "asmr").strip().lower()
        if bias not in BIAS_PRESETS:
            raise ValueError("不支持的翻译偏向")
        speed = str(payload.get("speed") or DEFAULT_SPEED_KEY).strip().lower()
        if speed not in SPEED_PRESETS:
            raise ValueError("不支持的效率档位")
        instruction = str(payload.get("instruction") or "").strip()
        if len(instruction) > 2000:
            raise ValueError("附加提示词过长（上限 2000 字）")
        files = payload.get("files")
        if not isinstance(files, list) or not files:
            raise ValueError("请先选择字幕文件")
        files = [f for f in files if isinstance(f, str) and f.strip()]
        if not files:
            raise ValueError("请先选择字幕文件")
        if len(files) > MAX_FILES:
            raise ValueError(f"一次最多处理 {MAX_FILES} 个文件")
    except Exception as e:
        handler._send_json(400, {"error": str(e)})
        return

    job_id = f"{time.strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}"

    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Connection", "close")
    handler.end_headers()
    handler.close_connection = True

    emit_lock = threading.Lock()

    def emit(event: dict) -> None:
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        # 并发任务会从工作线程回调进度；加锁保证 NDJSON 行不交错
        with emit_lock:
            try:
                handler.wfile.write(line)
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                raise ClientGone()

    cache = core.load_cache(str(CACHE_FILE))
    combined_instruction = "\n".join(
        part for part in (BIAS_PRESETS[bias], instruction) if part
    )
    try:
        run_job(
            job_id, files, model_key, direction, emit,
            cache=cache, instruction=combined_instruction, speed_key=speed,
        )
    except ClientGone:
        pass
    except Exception as e:  # 兜底：把异常作为事件返回给界面
        print(f"[gui] 任务异常: {e}", file=sys.stderr)
        try:
            emit({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        # 即使中途断开或出错，也把已完成的译文保存下来，下次直接命中缓存
        merge_shared_cache(cache)


def handle_download(handler: "Handler", qs: dict) -> None:
    job_id = (qs.get("job") or [""])[0]
    try:
        file_idx = int((qs.get("file") or ["-1"])[0])
    except ValueError:
        file_idx = -1
    job = JOBS.get(job_id)
    if not job:
        handler._send_json(404, {"error": "文件不存在或任务已过期"})
        return
    # 并发处理后 results 可能少掉未完成的文件，按 index 字段查找而不是按下标
    result = next((r for r in job["results"] if r.get("index") == file_idx), None)
    if result is None:
        handler._send_json(404, {"error": "文件不存在或任务已过期"})
        return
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


def handle_pick(handler: "Handler") -> None:
    payload = handler._read_json()
    kind = str((payload or {}).get("kind") or "files").lower()
    if kind not in ("files", "dir"):
        handler._send_json(400, {"ok": False, "error": "不支持的选择类型"})
        return
    if not PICK_LOCK.acquire(blocking=False):
        handler._send_json(409, {"ok": False, "error": "选择框已打开，请先完成选择"})
        return
    try:
        paths = pick_files_from_os(kind)
    except Exception as e:
        print(f"[gui] 打开选择框失败: {e}", file=sys.stderr)
        handler._send_json(500, {"ok": False, "error": f"无法打开系统选择框: {e}"})
        return
    finally:
        PICK_LOCK.release()

    files = []
    for p in paths:
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        files.append({"path": str(p), "name": p.name, "size": size})
    handler._send_json(200, {"ok": True, "files": files})


def handle_open_output(handler: "Handler") -> None:
    payload = handler._read_json()
    job_id = str((payload or {}).get("job") or "")
    job = JOBS.get(job_id)
    if not job:
        handler._send_json(404, {"ok": False, "error": "任务不存在"})
        return
    folder = str(job.get("dir") or "")
    if not folder or not Path(folder).is_dir():
        handler._send_json(404, {"ok": False, "error": "没有可打开的输出文件夹"})
        return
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
        elif path == "/api/health":
            self._send_json(200, {"ok": True})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/translate":
            handle_translate(self)
        elif path == "/api/pick":
            handle_pick(self)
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


def run_desktop(host: str, start_port: int) -> int:
    """桌面窗口模式：本地服务跑在后台线程，界面用系统 WebView 承载。"""
    import webview  # 延迟导入，Web 模式无需该依赖

    port = find_port(host, start_port)
    server = LocalServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://{host}:{port}/"
    webview.create_window(
        "字幕翻译工作台",
        url,
        width=1120,
        height=840,
        min_size=(760, 540),
        text_select=True,
    )
    webview.start()
    server.shutdown()
    server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="字幕翻译工作台（本地 Web 界面）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=8765, help="起始端口")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--desktop", action="store_true", help="以桌面窗口打开（需要 pywebview）")
    parser.add_argument("--browser", action="store_true", help="强制用浏览器打开，不启用桌面窗口")
    args = parser.parse_args(argv)

    if not HTML_FILE.is_file():
        print(f"错误: 找不到界面文件 {HTML_FILE}", file=sys.stderr)
        return 1

    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    use_desktop = args.desktop or (FROZEN and not args.browser)

    if use_desktop:
        try:
            return run_desktop(args.host, args.port)
        except Exception as e:  # 缺少 WebView 运行库等情况，退回浏览器模式
            print(f"桌面窗口启动失败，改用浏览器模式: {e}", file=sys.stderr)

    port = find_port(args.host, args.port)
    server = LocalServer((args.host, port), Handler)
    url = f"http://{args.host}:{port}/"

    print("=" * 58)
    print("  Index-Translate 字幕翻译工作台")
    print(f"  界面地址: {url}")
    print("  译文输出: 与原字幕文件同目录")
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
    try:
        sys.exit(main())
    except Exception as exc:  # 无控制台模式下也要能看到错误
        import traceback

        detail = traceback.format_exc()
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            (DATA_DIR / "error.log").write_text(detail, encoding="utf-8")
        except OSError:
            pass
        if FROZEN:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0,
                f"{exc}\n\n详细信息已写入：\n{DATA_DIR / 'error.log'}",
                "字幕翻译工作台 · 启动失败",
                0x10,
            )
        raise
