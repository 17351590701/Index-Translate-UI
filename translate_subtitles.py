#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量字幕翻译脚本（基于 Index-Translate 免费公开 API）。

功能：
  * 支持 .srt / .vtt / .lrc（以及 --ext 指定的其它文本字幕后缀）
  * 批量扫描目录，输出到新文件，永不覆盖原字幕
  * 方向：zh-ja（简体中文→日语）、ja-zh（日语→简体中文，强制简体）、auto（按内容判断）
  * 处理 BOM / UTF-8 / GB18030 / Shift-JIS 等编码，保留空行与多行字幕块
  * 失败自动指数退避重试；最终失败保留原文并在结尾汇总
  * 仅使用 Python 标准库；若安装了 opencc / zhconv 会自动用于繁→简兜底

示例：
  python translate_subtitles.py ./subs -d ja-zh
  python translate_subtitles.py ./subs -d zh-ja -o ./out -r
  python translate_subtitles.py ./subs -d auto --dry-run
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

DEFAULT_API_BASE = "https://index-translate.bilibili.com/v1"
DEFAULT_MODEL = "Index-Translate-9B"
DEFAULT_EXTS = ("srt", "vtt", "lrc")
DIR_ZH_JA = "zh-ja"
DIR_JA_ZH = "ja-zh"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
@dataclass
class Config:
    api_base: str = DEFAULT_API_BASE
    model: str = DEFAULT_MODEL
    max_tokens: int = 4096
    temperature: float = 0.0
    timeout: int = 120
    max_retries: int = 4
    retry_base_delay: float = 2.0
    request_delay: float = 0.2
    instruction: str = ""
    glossary: str = ""


# ---------------------------------------------------------------------------
# 方向与输出命名
# ---------------------------------------------------------------------------
def normalize_direction(value: str) -> str:
    key = value.strip().lower().replace("_", "-").replace("－", "-")
    key = key.replace("-hans", "").replace("-hant", "")
    if key in ("zh-ja", "zh2ja", "zhja", "zh-cn-ja", "zhcn-ja", "s2j"):
        return DIR_ZH_JA
    if key in ("ja-zh", "ja2zh", "jazh", "ja-zh-cn", "ja-zhcn", "j2s"):
        return DIR_JA_ZH
    if key == "auto":
        return "auto"
    raise ValueError(f"不支持的翻译方向: {value!r}（可用: zh-ja / ja-zh / auto）")


def target_suffix(direction: str) -> str:
    return "ja" if direction == DIR_ZH_JA else "zh-Hans"


KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")


def detect_direction(text: str) -> str:
    """含假名则判定为日语→简体中文，否则视为简体中文→日语。"""
    return DIR_JA_ZH if KANA_RE.search(text) else DIR_ZH_JA


# ---------------------------------------------------------------------------
# 编码识别
# ---------------------------------------------------------------------------
def _plausibility(s: str) -> float:
    score = 0.0
    kana = cjk = bad = 0
    for ch in s:
        o = ord(ch)
        if ch in "\r\n\t":
            continue
        if 0x20 <= o <= 0x7E:
            score += 1
        elif 0x3040 <= o <= 0x30FF:
            kana += 1
        elif 0x4E00 <= o <= 0x9FFF:
            cjk += 1
        elif 0x3000 <= o <= 0x303F or 0xFF00 <= o <= 0xFFEF:
            score += 1
        elif o in (0x2026, 0x2014, 0x201C, 0x201D, 0x2018, 0x2019, 0x00B7):
            score += 1
        elif o < 0x20 or 0x7F <= o < 0xA0:
            bad += 1
    score += kana * 1.5 + cjk * 0.6
    score -= bad * 30
    return score


def decode_bytes(data: bytes) -> Tuple[str, str]:
    """按 BOM → UTF-8 → 可选检测库 → 候选编码打分的顺序解码。"""
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError:
            pass
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        enc = "utf-32-le" if data.startswith(b"\xff\xfe\x00\x00") else "utf-32-be"
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            pass
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        enc = "utf-16-le" if data.startswith(b"\xff\xfe") else "utf-16-be"
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            pass

    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    # 可选：装了检测库就用（不引入硬依赖）
    try:
        from charset_normalizer import from_bytes  # type: ignore

        best = from_bytes(data).best()
        if best is not None:
            decoded = str(best)
            if decoded:
                return decoded, (best.encoding or "charset-normalizer")
    except Exception:
        pass

    candidates = ("gb18030", "big5", "shift_jis", "cp932", "euc_jp")
    best_text: Optional[str] = None
    best_enc = ""
    best_score = float("-inf")
    for enc in candidates:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        score = _plausibility(text)
        if score > best_score:
            best_score, best_text, best_enc = score, text, enc

    if best_text is not None:
        return best_text, best_enc
    return data.decode("utf-8", errors="replace"), "utf-8(replace)"


# ---------------------------------------------------------------------------
# 字幕解析
# ---------------------------------------------------------------------------
@dataclass
class Unit:
    id: int
    text: str
    indices: List[int] = None          # SRT / VTT：文本行在 lines 中的下标
    line_index: int = -1               # LRC：整行下标
    prefix: str = ""                   # LRC：时间标签及其后的空白


TIMING_RE = re.compile(
    r"^\s*(?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3}\s*-->\s*(?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3}"
)


def is_timing_line(line: str) -> bool:
    return "-->" in line and TIMING_RE.search(line) is not None


def parse_block_format(text: str) -> Tuple[List[str], List[Unit]]:
    """解析 SRT / VTT。只把紧跟时间轴行之后的文本当作可翻译块。"""
    lines = text.splitlines()
    units: List[Unit] = []
    uid = 0
    i = 0
    n = len(lines)

    while i < n:
        if not is_timing_line(lines[i]):
            i += 1
            continue

        # 找到时间轴行，往下收集该字幕块的文本行
        j = i + 1
        text_idx: List[int] = []
        while j < n:
            cur = lines[j]
            if cur.strip() == "":
                break
            if is_timing_line(cur):
                break
            # 下一条字幕的序号/标识行（其后紧跟时间轴）
            if j + 1 < n and is_timing_line(lines[j + 1]) and cur.strip():
                break
            text_idx.append(j)
            j += 1

        if text_idx:
            block_text = "\n".join(lines[k] for k in text_idx)
            if block_text.strip():
                units.append(Unit(uid, block_text, indices=list(text_idx)))
                uid += 1
        i = j

    return lines, units


LRC_TIME_LINE_RE = re.compile(
    r"^((?:\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\])+\s*)(.*)$"
)
LRC_META_RE = re.compile(r"^\[[a-zA-Z][a-zA-Z0-9_#-]*:[^\]]*\]\s*$")


def parse_lrc(text: str) -> Tuple[List[str], List[Unit]]:
    """解析 LRC。保留 [ti:] 等元数据行与时间标签，只翻译歌词文本。"""
    lines = text.splitlines()
    units: List[Unit] = []
    uid = 0

    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        m = LRC_TIME_LINE_RE.match(line)
        if m:
            prefix, rest = m.group(1), m.group(2)
            if rest.strip():
                units.append(Unit(uid, rest.strip(), line_index=idx, prefix=prefix))
                uid += 1
            continue
        if LRC_META_RE.match(line.strip()):
            continue
        # 没有时间标签的普通行，也作为歌词翻译
        units.append(Unit(uid, line.strip(), line_index=idx, prefix=""))
        uid += 1

    return lines, units


def render_block(lines: List[str], units: List[Unit], translations: Dict[int, str]) -> List[str]:
    out: List[str] = []
    by_start = {u.indices[0]: u for u in units}
    i = 0
    while i < len(lines):
        u = by_start.get(i)
        if u is not None:
            tr = translations.get(u.id, u.text)
            out.extend(str(tr).split("\n"))
            i = u.indices[-1] + 1
        else:
            out.append(lines[i])
            i += 1
    return out


def render_lrc(lines: List[str], units: List[Unit], translations: Dict[int, str]) -> List[str]:
    out = list(lines)
    for u in units:
        tr = str(translations.get(u.id, u.text))
        one_line = " ".join(part.strip() for part in tr.splitlines() if part.strip())
        out[u.line_index] = u.prefix + one_line
    return out


# ---------------------------------------------------------------------------
# 标签/占位符保护
# ---------------------------------------------------------------------------
MARKUP_RE = re.compile(r"<[^>\n]+>|\{[^}\n]*\}|\\N")


def protect_markup(text: str) -> Tuple[str, Dict[str, str]]:
    mapping: Dict[str, str] = {}

    def repl(m: re.Match) -> str:
        token = f"⟦T{len(mapping)}⟧"
        mapping[token] = m.group(0)
        return token

    return MARKUP_RE.sub(repl, text), mapping


def restore_markup(text: str, mapping: Dict[str, str]) -> str:
    for token, original in mapping.items():
        text = text.replace(token, original)
    return text


# ---------------------------------------------------------------------------
# 简体化兜底
# ---------------------------------------------------------------------------
_T2S_PAIRS = (
    "愛爱 礙碍 辦办 幫帮 寶宝 報报 幣币 畢毕 邊边 變变 標标 別别 賓宾 補补 財财 參参 層层 產产 "
    "長长 償偿 廠厂 車车 徹彻 塵尘 陳陈 稱称 懲惩 遲迟 衝冲 醜丑 處处 觸触 傳传 創创 純纯 詞词 "
    "從从 叢丛 錯错 達达 帶带 貸贷 擔担 單单 膽胆 彈弹 當当 黨党 導导 燈灯 敵敌 遞递 點点 電电 "
    "東东 動动 凍冻 鬥斗 獨独 讀读 斷断 對对 隊队 噸吨 奪夺 兒儿 爾尔 發发 罰罚 煩烦 範范 飯饭 "
    "訪访 飛飞 廢废 費费 紛纷 奮奋 憤愤 豐丰 風风 婦妇 復复 複复 該该 蓋盖 幹干 岡冈 剛刚 鋼钢 "
    "個个 給给 溝沟 構构 購购 夠够 顧顾 關关 觀观 館馆 慣惯 廣广 歸归 龜龟 規规 國国 過过 漢汉 "
    "號号 後后 壺壶 護护 華华 劃划 畫画 懷怀 壞坏 歡欢 環环 還还 換换 喚唤 黃黄 揮挥 輝辉 毀毁 "
    "匯汇 會会 賄贿 渾浑 獲获 貨货 禍祸 擊击 雞鸡 積积 極极 級级 擠挤 幾几 劑剂 濟济 計计 記记 "
    "際际 繼继 價价 駕驾 監监 堅坚 間间 艱艰 檢检 減减 薦荐 鑒鉴 見见 艦舰 鍵键 講讲 醬酱 膠胶 "
    "驕骄 嬌娇 攪搅 繳缴 較较 階阶 節节 潔洁 結结 屆届 緊紧 錦锦 僅仅 謹谨 進进 盡尽 勁劲 經经 "
    "驚惊 競竞 舊旧 劇剧 據据 懼惧 覺觉 決决 絕绝 開开 凱凯 課课 懇恳 誇夸 塊块 虧亏 擴扩 闊阔 "
    "蠟蜡 萊莱 來来 賴赖 蘭兰 攔拦 欄栏 爛烂 勞劳 樂乐 壘垒 類类 淚泪 離离 裡里 禮礼 麗丽 厲厉 "
    "勵励 歷历 聯联 連连 憐怜 練练 煉炼 糧粮 兩两 輛辆 療疗 遼辽 獵猎 臨临 鄰邻 靈灵 嶺岭 領领 "
    "劉刘 龍龙 樓楼 蘆芦 盧卢 爐炉 陸陆 驢驴 亂乱 輪轮 羅罗 蘿萝 絡络 媽妈 馬马 買买 賣卖 邁迈 "
    "麥麦 滿满 蠻蛮 貓猫 麼么 門门 悶闷 們们 夢梦 謎谜 彌弥 廟庙 滅灭 鳴鸣 銘铭 畝亩 納纳 難难 "
    "撓挠 腦脑 惱恼 鬧闹 擬拟 釀酿 鳥鸟 寧宁 農农 齊齐 豈岂 啟启 氣气 棄弃 遷迁 簽签 謙谦 錢钱 "
    "淺浅 譴谴 槍枪 牆墙 橋桥 僑侨 竅窍 親亲 輕轻 傾倾 請请 慶庆 窮穷 瓊琼 區区 驅驱 權权 勸劝 "
    "卻却 讓让 擾扰 熱热 認认 榮荣 軟软 銳锐 灑洒 傘伞 喪丧 掃扫 澀涩 殺杀 設设 誰谁 審审 聲声 "
    "聖圣 師师 時时 實实 識识 勢势 適适 釋释 飾饰 視视 試试 壽寿 獸兽 書书 術术 樹树 帥帅 雙双 "
    "順顺 說说 碩硕 絲丝 蘇苏 訴诉 歲岁 孫孙 損损 縮缩 鎖锁 臺台 態态 攤摊 貪贪 談谈 嘆叹 湯汤 "
    "濤涛 討讨 騰腾 題题 體体 條条 鐵铁 聽听 廳厅 頭头 圖图 團团 窪洼 襪袜 彎弯 灣湾 頑顽 萬万 "
    "網网 韋韦 違违 圍围 為为 維维 偉伟 偽伪 衛卫 溫温 聞闻 穩稳 問问 烏乌 無无 霧雾 務务 誤误 "
    "犧牺 習习 戲戏 細细 蝦虾 峽峡 俠侠 狹狭 嚇吓 鮮鲜 纖纤 鹹咸 賢贤 顯显 現现 獻献 縣县 憲宪 "
    "鄉乡 詳详 響响 項项 蕭萧 銷销 曉晓 協协 攜携 脅胁 諧谐 寫写 瀉泻 謝谢 興兴 鏽锈 繡绣 虛虚 "
    "須须 許许 緒绪 續续 軒轩 懸悬 選选 絢绚 學学 詢询 尋寻 訓训 訊讯 遜逊 壓压 鴉鸦 鴨鸭 啞哑 "
    "亞亚 訝讶 煙烟 鹽盐 嚴严 顏颜 艷艳 厭厌 陽阳 楊杨 揚扬 養养 癢痒 樣样 謠谣 搖摇 遙遥 藥药 "
    "爺爷 頁页 業业 葉叶 醫医 儀仪 遺遗 億亿 憶忆 義义 議议 譯译 異异 陰阴 銀银 飲饮 隱隐 櫻樱 "
    "嬰婴 鷹鹰 瑩莹 螢萤 營营 蠅蝇 贏赢 穎颖 喲哟 擁拥 憂忧 優优 郵邮 猶犹 遊游 誘诱 於于 輿舆 "
    "魚鱼 娛娱 與与 嶼屿 語语 鬱郁 譽誉 淵渊 園园 員员 圓圆 緣缘 遠远 願愿 約约 躍跃 鑰钥 嶽岳 "
    "粵粤 悅悦 閱阅 雲云 勻匀 隕陨 運运 韻韵 雜杂 災灾 載载 贊赞 贓赃 臟脏 鑿凿 棗枣 責责 擇择 "
    "則则 澤泽 賊贼 贈赠 紮扎 張张 漲涨 帳帐 賬账 脹胀 趙赵 這这 針针 偵侦 診诊 鎮镇 陣阵 掙挣 "
    "睜睁 鄭郑 證证 織织 職职 執执 紙纸 摯挚 擲掷 幟帜 質质 鐘钟 終终 種种 眾众 晝昼 驟骤 豬猪 "
    "諸诸 燭烛 囑嘱 貯贮 鑄铸 築筑 駐驻 專专 轉转 賺赚 樁桩 莊庄 裝装 妝妆 壯壮 狀状 錐锥 贅赘 "
    "墜坠 綴缀 準准 濁浊 茲兹 資资 漬渍 蹤踪 綜综 總总 縱纵 詛诅 組组 鑽钻 "
    "話话 應应 沒没 嗎吗 吳吴 週周 線线 機机 場场 驗验 債债 濕湿 涼凉 曆历 戀恋 傷伤 癒愈 "
    "諾诺 髮发 隻只 噹当 囉啰 嘍喽 喫吃 妳你 祕秘 佔占 峯峰 恆恒 慾欲 攢攒 癡痴 盃杯 睏困 "
    "砲炮 穀谷 綑捆 纔才 舖铺 葯药 虯虬 詫诧 讚赞 貝贝 負负 貢贡 貧贫 販贩 貫贯 貴贵 貿贸 "
    "賀贺 賃赁 賈贾 賂赂 賄贿 賊贼"
).split()
T2S_FALLBACK: Dict[str, str] = {p[0]: p[1] for p in _T2S_PAIRS if len(p) == 2}

_OPENCC = None
_OPENCC_READY = False
_ZHCONV = None
_ZHCONV_READY = False


def to_simplified(text: str) -> str:
    """繁→简兜底。优先 opencc，其次 zhconv，最后用内置常用字表。"""
    global _OPENCC, _OPENCC_READY, _ZHCONV, _ZHCONV_READY
    if not _OPENCC_READY:
        _OPENCC_READY = True
        try:
            from opencc import OpenCC  # type: ignore

            _OPENCC = OpenCC("t2s")
        except Exception:
            _OPENCC = None
    if _OPENCC is not None:
        try:
            return _OPENCC.convert(text)
        except Exception:
            pass

    if not _ZHCONV_READY:
        _ZHCONV_READY = True
        try:
            import zhconv  # type: ignore

            _ZHCONV = zhconv
        except Exception:
            _ZHCONV = None
    if _ZHCONV is not None:
        try:
            return _ZHCONV.convert(text, "zh-cn")
        except Exception:
            pass

    return "".join(T2S_FALLBACK.get(ch, ch) for ch in text)


# ---------------------------------------------------------------------------
# 术语表
# ---------------------------------------------------------------------------
def parse_glossary_terms(glossary_input: str) -> List[str]:
    if not glossary_input:
        return []
    glossary_input = glossary_input.strip()

    if Path(glossary_input).is_file():
        try:
            data = json.loads(Path(glossary_input).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return [f"{k.strip()}→{str(v).strip()}" for k, v in data.items()]
        except Exception as e:
            print(f"[warn] 术语表文件读取失败: {e}", file=sys.stderr)

    if glossary_input.startswith("{") and glossary_input.endswith("}"):
        try:
            data = json.loads(glossary_input)
            if isinstance(data, dict):
                return [f"{k.strip()}→{str(v).strip()}" for k, v in data.items()]
        except Exception:
            pass

    terms: List[str] = []
    for item in glossary_input.replace("，", ",").split(","):
        item = item.strip()
        if not item:
            continue
        for sep in ("->", "→", ":", "："):
            if sep in item:
                k, v = item.split(sep, 1)
                terms.append(f"{k.strip()}→{v.strip()}")
                break
        else:
            terms.append(item)
    return terms


# ---------------------------------------------------------------------------
# Prompt 与 API
# ---------------------------------------------------------------------------
def build_prompt(text: str, direction: str, cfg: Config) -> str:
    if direction == DIR_ZH_JA:
        head = "请将以下简体中文字幕文本翻译为自然、口语化的日语。"
        rules = [
            "只输出译文，不要输出任何解释、注释、原文或多余前缀。",
            "严格保持原文的换行数量与顺序，不要合并或拆分句子。",
            "原文中的占位符（形如 ⟦T0⟧）必须原样保留，不要翻译、改写或删除。",
            "保留字幕的简洁风格、语气与省略号等标点。",
        ]
    else:
        head = "请将以下日语字幕文本翻译为简体中文。"
        rules = [
            "只输出译文，不要输出任何解释、注释、原文或多余前缀。",
            "严格保持原文的换行数量与顺序，不要合并或拆分句子。",
            "原文中的占位符（形如 ⟦T0⟧）必须原样保留，不要翻译、改写或删除。",
            "译文必须使用中国大陆规范的简体中文，严禁出现繁体字。",
            "保留字幕的简洁风格、语气与省略号等标点。",
        ]

    if cfg.instruction and cfg.instruction.strip():
        rules.append(cfg.instruction.strip())

    terms = parse_glossary_terms(cfg.glossary)
    if terms:
        rules.append("专名/术语必须按以下对照翻译：" + "、".join(terms))

    rule_text = "\n".join(f"{i + 1}. {r}" for i, r in enumerate(rules))
    return f"{head}\n\n【翻译要求】\n{rule_text}\n\n【源文】\n{text}\n\n只输出译文。"


def strip_think(text: str) -> str:
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    if text.startswith("<think>"):
        text = text[len("<think>"):]
    return text.strip()


def clean_translation(text: str) -> str:
    text = strip_think(text).strip()
    for prefix in ("译文：", "译文:", "翻译：", "翻译:", "Translation:", "Translation："):
        if text.startswith(prefix):
            text = text[len(prefix):].lstrip()
            break
    return text.strip()


def call_api(prompt: str, cfg: Config) -> str:
    url = cfg.api_base.rstrip("/") + "/chat/completions"
    payload = {
        "model": cfg.model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "stream": False,
        # 关闭思考，避免 CoT 文本挤占译文
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Index-Translate-SubtitleBatch/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"API 未返回 choices: {str(data)[:300]}")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    if not content:
        raise RuntimeError("API 返回空译文")
    return clean_translation(str(content))


def api_translate(text: str, direction: str, cfg: Config, stats: Dict[str, int]) -> str:
    prompt = build_prompt(text, direction, cfg)
    last_err = ""
    for attempt in range(cfg.max_retries + 1):
        try:
            stats["requests"] += 1
            result = call_api(prompt, cfg)
            if not result:
                raise RuntimeError("空译文")
            return result
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {body}"
            retryable = e.code in (408, 409, 425, 429) or 500 <= e.code < 600
            if not retryable:
                break
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"

        if attempt < cfg.max_retries:
            wait = cfg.retry_base_delay * (2 ** attempt) + random.uniform(0, 0.5)
            print(
                f"    [重试 {attempt + 1}/{cfg.max_retries}] {last_err}；{wait:.1f}s 后重试",
                file=sys.stderr,
            )
            time.sleep(wait)

    raise RuntimeError(last_err or "未知错误")


def _translate_masked(
    text: str, direction: str, cfg: Config, cache: Dict[str, str], stats: Dict[str, int]
) -> str:
    masked, mapping = protect_markup(text)
    key = f"{direction}\u241f{masked}"
    if key in cache:
        stats["cache_hits"] += 1
        translated = cache[key]
    else:
        translated = api_translate(masked, direction, cfg, stats)
        cache[key] = translated
        if cfg.request_delay > 0:
            time.sleep(cfg.request_delay)
    return restore_markup(translated, mapping).strip()


def translate_block_text(
    text: str, direction: str, cfg: Config, cache: Dict[str, str], stats: Dict[str, int]
) -> str:
    """翻译一个字幕块。多行块优先整块翻译；行数不一致时回退逐行，保证行结构。"""
    src_lines = text.split("\n")
    if len(src_lines) == 1:
        return _translate_masked(text, direction, cfg, cache, stats)

    try:
        whole = _translate_masked(text, direction, cfg, cache, stats)
        if len(whole.split("\n")) == len(src_lines):
            return whole
    except Exception:
        pass

    out: List[str] = []
    for line in src_lines:
        if not line.strip():
            out.append(line)
        else:
            out.append(_translate_masked(line, direction, cfg, cache, stats))
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 缓存
# ---------------------------------------------------------------------------
def load_cache(path: Optional[str]) -> Dict[str, str]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, str)}
    except Exception as e:
        print(f"[warn] 缓存读取失败，已忽略: {e}", file=sys.stderr)
    return {}


def save_cache(path: Optional[str], cache: Dict[str, str]) -> None:
    if not path:
        return
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        print(f"[warn] 缓存写入失败: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# 批量处理
# ---------------------------------------------------------------------------
def collect_files(input_dir: Path, exts: Iterable[str], recursive: bool) -> List[Path]:
    pattern = "**/*" if recursive else "*"
    files: List[Path] = []
    for f in input_dir.glob(pattern):
        if not f.is_file() or f.suffix.lower() not in exts:
            continue
        stem = f.stem
        # 跳过本脚本生成过的译文，避免二次运行时把译文再翻一遍
        if stem.endswith(".ja") or stem.endswith(".zh-Hans"):
            continue
        files.append(f)
    return sorted(files)


def build_output_path(
    src: Path, suffix: str, output_dir: Optional[Path], overwrite: bool
) -> Path:
    base = output_dir if output_dir is not None else src.parent
    dest = base / f"{src.stem}.{suffix}{src.suffix}"
    if overwrite or not dest.exists():
        return dest
    i = 1
    while True:
        cand = base / f"{src.stem}.{suffix}.{i}{src.suffix}"
        if not cand.exists():
            return cand
        i += 1


def process_file(
    src: Path,
    direction: str,
    cfg: Config,
    cache: Dict[str, str],
    stats: Dict[str, int],
    output_dir: Optional[Path],
    overwrite: bool,
    dry_run: bool = False,
) -> Dict[str, object]:
    text, encoding = decode_bytes(src.read_bytes())
    newline = "\r\n" if "\r\n" in text else "\n"
    trailing_newline = text.endswith(("\n", "\r"))
    ext = src.suffix.lower()

    if ext == ".lrc":
        lines, units = parse_lrc(text)
        kind = "lrc"
    else:
        lines, units = parse_block_format(text)
        kind = "block"

    resolved = direction
    if resolved == "auto":
        sample = "\n".join(u.text for u in units) or text
        resolved = detect_direction(sample)

    result: Dict[str, object] = {
        "src": src,
        "encoding": encoding,
        "direction": resolved,
        "units": len(units),
        "failed": 0,
        "dest": None,
    }

    if dry_run:
        stats["units"] += len(units)
        return result
    if not units:
        return result

    suffix = target_suffix(resolved)
    dest = build_output_path(src, suffix, output_dir, overwrite)
    translations: Dict[int, str] = {}
    failed = 0

    for u in units:
        try:
            translated = translate_block_text(u.text, resolved, cfg, cache, stats)
            if resolved == DIR_JA_ZH:
                translated = to_simplified(translated)
            if not translated.strip():
                raise RuntimeError("空译文")
            translations[u.id] = translated
        except Exception as e:
            failed += 1
            stats["failed_units"] += 1
            translations[u.id] = u.text
            print(f"    [失败] 块 #{u.id}: {e}", file=sys.stderr)

    out_lines = (
        render_lrc(lines, units, translations)
        if kind == "lrc"
        else render_block(lines, units, translations)
    )
    content = newline.join(out_lines)
    if trailing_newline:
        content += newline

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")

    stats["files"] += 1
    stats["units"] += len(units)
    result["dest"] = dest
    result["failed"] = failed
    return result


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="批量字幕翻译：简体中文→日语 / 日语→简体中文（输出简体中文）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("input_dir", nargs="?", default=".", help="字幕所在目录")
    ap.add_argument(
        "-d", "--direction", default="auto", help="翻译方向: zh-ja | ja-zh | auto"
    )
    ap.add_argument("-o", "--output-dir", default=None, help="译文输出目录（默认与原文同目录）")
    ap.add_argument("--ext", default="srt,vtt,lrc", help="扫描的字幕扩展名，逗号分隔")
    ap.add_argument("-r", "--recursive", action="store_true", help="递归扫描子目录")
    ap.add_argument("--overwrite", action="store_true", help="允许覆盖已有译文（永不覆盖原文件）")
    ap.add_argument("--dry-run", action="store_true", help="只解析统计，不调用 API、不写文件")
    ap.add_argument("--api-base", default=DEFAULT_API_BASE, help="API Base URL")
    ap.add_argument("-m", "--model", default=DEFAULT_MODEL, help="模型名")
    ap.add_argument("--max-tokens", type=int, default=4096, help="单次生成最大 token 数")
    ap.add_argument("--temperature", type=float, default=0.0, help="采样温度")
    ap.add_argument("--timeout", type=int, default=120, help="单次请求超时（秒）")
    ap.add_argument("--max-retries", type=int, default=4, help="失败最大重试次数")
    ap.add_argument("--retry-delay", type=float, default=2.0, help="重试基础等待秒数（指数退避）")
    ap.add_argument("--delay", type=float, default=0.2, help="API 请求之间的间隔秒数")
    ap.add_argument("--instruction", default="", help="附加翻译指令")
    ap.add_argument(
        "--glossary",
        default="",
        help="术语表：'原文:译文' 逗号分隔、JSON 字符串或 JSON 文件路径",
    )
    ap.add_argument("--cache-file", default=None, help="翻译缓存 JSON 路径（便于中断后续跑）")
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)

    try:
        direction = normalize_direction(args.direction)
    except ValueError as e:
        print(f"错误: {e}", file=sys.stderr)
        return 2

    input_dir = Path(args.input_dir)
    if not input_dir.is_dir():
        print(f"错误: 输入目录不存在: {input_dir}", file=sys.stderr)
        return 2

    exts = {
        "." + e.strip().lower().lstrip(".")
        for e in args.ext.split(",")
        if e.strip()
    }
    files = collect_files(input_dir, exts, args.recursive)
    if not files:
        print(f"在 {input_dir} 中没有找到字幕文件（{', '.join(sorted(exts))}）。")
        return 0

    cfg = Config(
        api_base=args.api_base,
        model=args.model,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        timeout=args.timeout,
        max_retries=args.max_retries,
        retry_base_delay=args.retry_delay,
        request_delay=args.delay,
        instruction=args.instruction,
        glossary=args.glossary,
    )
    cache = load_cache(args.cache_file)
    output_dir = Path(args.output_dir) if args.output_dir else None
    stats: Dict[str, int] = {
        "files": 0,
        "units": 0,
        "failed_units": 0,
        "requests": 0,
        "cache_hits": 0,
    }

    print(f"发现 {len(files)} 个字幕文件 | 方向: {direction} | 模型: {cfg.model}")
    print("-" * 60)

    for idx, src in enumerate(files, 1):
        rel = src
        try:
            rel = src.relative_to(input_dir)
        except ValueError:
            pass
        print(f"[{idx}/{len(files)}] {rel}")
        try:
            res = process_file(
                src=src,
                direction=direction,
                cfg=cfg,
                cache=cache,
                stats=stats,
                output_dir=output_dir,
                overwrite=args.overwrite,
                dry_run=args.dry_run,
            )
        except Exception as e:
            print(f"  [跳过] 处理失败: {e}", file=sys.stderr)
            continue

        enc = res["encoding"]
        resolved = res["direction"]
        units = res["units"]
        if args.dry_run:
            print(f"  编码={enc} 方向={resolved} 字幕块={units}（dry-run，未调用 API）")
        elif units == 0:
            print(f"  编码={enc} 方向={resolved} 未发现可翻译文本，已跳过")
        else:
            dest = res["dest"]
            failed = res["failed"]
            status = "OK" if not failed else f"部分失败({failed})"
            print(f"  编码={enc} 方向={resolved} 块={units} -> {dest} [{status}]")

    save_cache(args.cache_file, cache)

    print("-" * 60)
    if args.dry_run:
        print(
            f"dry-run 完成: 文件 {len(files)}，可翻译字幕块 {stats['units']}，"
            f"未调用 API。"
        )
    else:
        print(
            f"完成: 输出文件 {stats['files']}/{len(files)}，字幕块 {stats['units']}，"
            f"失败块 {stats['failed_units']}，API 请求 {stats['requests']}，"
            f"缓存命中 {stats['cache_hits']}"
        )
    return 0 if stats["failed_units"] == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        sys.exit(130)
