#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 数据核查（Excel 数值痕迹检测）
=======================================
设计文档：docs/数据核查设计.md（2026-12-28 定稿）。

口径：**偏移参数**——一组数据在另一组基础上整体加/减一个固定常数，或沿行/列按
固定步长漂移。**不检测数据之间的计算关系**（加减派生 / 仿射 / 三元组 / 差值等差
已按用户要求删除，勿再加回）。

五层证据：
  L1 公式层  随机函数命中 / 公式套用概览 / 偏移公式佐证 / 公式与缓存值不一致 /
             公式链断点 / 合计与明细不符
  L2 偏移层  列对列常量偏移（B = A ± c）/ 完全重复列 / 行对行整行平移
  L3 序列层  等差漂移 / 近等差 / 相邻同后缀 / 同后缀+整步漂移 / 跨列小数尾数一致
  L4 分布层  末位数字集中 / 末位过度均匀 / 精度画像 / 物理常识精度 / 随机数弱指纹
  L5 结构层  重复序列（同种子复用，跨 sheet）/ 工作簿元数据

置信四级：强证据 / 中置信 / 弱线索 / info（事实记录，不报警）。
全程离线、确定性（无 RNG）；只用标准库 + numpy（不引入 openpyxl / scipy 进包）。
结论是"痕迹"，不是"造假判定"——强证据同样需要人工复核。
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import zipfile
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np

EXCEL_EXTS = {".xlsx", ".xlsm"}

LEVELS = ("强证据", "中置信", "弱线索", "info")
_LV = {lv: i for i, lv in enumerate(LEVELS)}

# ---------------------------------------------------------------- 默认配置
# 与 cc_config.DEFAULTS["excel"] 同源（那份是用户可配的权威；这里是独立可用兜底）

DEFAULT_CFG = {
    "enabled": True,
    "formats": ["xlsx", "xlsm"],
    "csv": False,                    # .csv 无公式/格式信息，只跑数值层
    "min_n_relation": 5,             # 关系类最小样本（列对/行对）
    "min_n_stats": 20,               # 统计检验最小样本（末位/指纹）
    "min_n_drift": 4,                # 漂移最小点数（≥3 个等差）
    "tol_mode": "display",           # display | stored
    "arith_r2": 0.999,               # 近等差 R² 下限
    "suffix_k": 2,                   # 后缀位数
    "suffix_min_run": 3,             # 连续同后缀最小长度
    "suffix_over_baseline": 3.0,     # 相邻同后缀对数须超基线倍数
    "frac_match_ratio": 0.8,         # 跨列小数尾数一致比例
    "frac_digits": 2,                # 小数尾数比较位数
    "digit_p": 0.001,                # 末位卡方显著性（BH 校正后）
    "digit_peak_ratio": 2.0,         # 主峰占比须 ≥ 期望(10%) × 此值
    "precision_modal_share": 0.95,   # 众数精度占比低于此 → 判列内不一致
    "total_check": True,             # 合计与明细一致性校验（可关）
    "max_findings_per_type": 20,     # 每类输出条数上限
    "fdr": 0.05,                     # BH-FDR（统计类检验用）
    "min_row_cols": 4,               # 行方向检查最少参与列
    "max_group_cols": 60,            # 同量纲组内两两比较的列数上限
    "max_rows": 20000,
    "max_cols": 500,
    # 语义白名单（降级用；用多字词避免"率/净/差"这类单字过匹配）
    "gradient_headers": ["时间", "日期", "周", "天", "小时", "分钟", "浓度", "稀释",
                         "梯度", "剂量", "年龄", "波长", "转速", "体积", "标准", "标曲",
                         "时间点", "time", "date", "week", "day", "dose",
                         "concentration", "dilution", "serial", "gradient",
                         "standard", "volume", "age", "wavelength", "rpm"],
    "derived_headers": ["校正", "换算", "空白", "基线", "差值", "变化量", "变化率",
                        "增长率", "净重", "净值", "合计", "总计", "小计", "平均",
                        "均值", "比率", "比例", "归一化", "标准化", "Δ", "delta",
                        "diff", "baseline", "corrected", "converted", "adjusted",
                        "offset", "total", "sum", "mean", "ratio", "change",
                        "normalized"],
    "simulation_headers": ["模拟", "随机", "抽样", "分组", "蒙特卡洛", "仿真", "示例",
                           "模板", "simulat", "random", "sample", "monte",
                           "bootstrap", "allocat", "template", "demo"],
    # 物理常识精度规则："组1&组2=上限"；组内用 | 分隔备选词，全部组都要命中
    "plausibility_rules": [
        "体重&小鼠|大鼠|动物|活体|mouse|rat=1",
        "体长|身长|长度|height|length=1",
        "计数|数量|只数|count=0",
        "温度|temperature=1",
        "百分比|百分率|percent|%=2",
    ],
}


def resolve_cfg(cfg: dict | None = None) -> dict:
    """用户配置 ← 内置默认。cfg 为 None 时取 cc_config.DEFAULTS['excel']。"""
    base = dict(DEFAULT_CFG)
    if cfg is None:
        try:
            import cc_config as ccc  # noqa: PLC0415  项目内权威默认
            base.update(ccc.DEFAULTS.get("excel") or {})
        except Exception:  # noqa: BLE001  独立使用时用兜底
            pass
    else:
        base.update(cfg)
    return base


# ---------------------------------------------------------------- 小工具

def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch.upper()) - 64)
    return n


def _col_letter(idx: int) -> str:
    s = ""
    while idx > 0:
        idx, r = divmod(idx - 1, 26)
        s = chr(65 + r) + s
    return s


_REF_RE = re.compile(r"(\$?)([A-Z]{1,3})(\$?)(\d+)")
_CELLREF_RE = re.compile(r"^([A-Z]{1,3})(\d+)$")
_STR_RE = re.compile(r'"[^"]*"')

_MISSING_TXT = {"", "na", "n/a", "nan", "null", "none", "nil", "-", "--", "—",
                "–", "－", "#n/a", "#value!", "#div/0!", "#ref!", "#name?",
                "#num!", "#null!"}

# 序号/ID 类表头（用多字词，避免"号""序"单字过匹配把"型号"之类的数值列误跳过）
_SEQ_KEYWORDS = ("序号", "编号", "样本号", "样品号", "管号", "孔号", "id", "no.",
                 "index", "idx")

_FULLWIDTH = {ord("０") + i: ord("0") + i for i in range(10)}
_FULLWIDTH[ord("．")] = ord(".")
_FULLWIDTH[ord("－")] = ord("-")
_FULLWIDTH[ord("＋")] = ord("+")


def _string_spans(f: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _STR_RE.finditer(f)]


def _in_spans(spans, i: int) -> bool:
    return any(s <= i < e for s, e in spans)


def _parse_text_number(s: str):
    """文本 → (值, 小数位, 是否百分比, 是否缺失)。非数字返回 None。"""
    t = (s or "").strip().translate(_FULLWIDTH)
    if t.lower() in _MISSING_TXT:
        return (None, None, False, True)
    t2 = t.replace(",", "").replace("，", "").replace(" ", "").replace("\u00a0", "")
    pct = t2.endswith("%")
    if pct:
        t2 = t2[:-1]
    if not t2:
        return None
    if re.search(r"[eE]", t2) and not re.fullmatch(r"[+-]?\d+(\.\d+)?[eE][+-]?\d+", t2):
        return None
    try:
        d = Decimal(t2)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    body = t2.lstrip("+-")
    dec = len(body.split(".", 1)[1]) if "." in body else 0
    return (float(d), dec, pct, False)


def _stored_decimals(v: float) -> int:
    s = repr(float(v))
    if "e" in s or "E" in s:
        return 17
    return len(s.split(".", 1)[1]) if "." in s else 0


def _tol(dec: int | None, stored: int | None) -> float:
    if dec is not None:
        return 0.5 * 10.0 ** (-dec)
    if stored is not None:
        return 0.5 * 10.0 ** (-min(int(stored), 12))
    return 1e-9


def _quant(v: float, dec: int) -> Decimal:
    return Decimal(repr(float(v))).quantize(Decimal(10) ** -dec, rounding=ROUND_HALF_UP)


def _chi2_sf(x: float, df: int) -> float:
    """卡方上尾概率（正则化不完全伽马 Q(df/2, x/2)）；不依赖 scipy。"""
    a, xx = df / 2.0, max(float(x), 0.0) / 2.0
    if xx <= 0:
        return 1.0
    lg = math.lgamma(a)
    if xx < a + 1.0:
        ap, s, d = a, 1.0 / a, 1.0 / a
        for _ in range(500):
            ap += 1.0
            d *= xx / ap
            s += d
            if abs(d) < abs(s) * 1e-15:
                break
        return max(0.0, min(1.0, 1.0 - s * math.exp(-xx + a * math.log(xx) - lg)))
    b, c, d = xx + 1.0 - a, 1e300, 1.0 / (xx + 1.0 - a)
    h = d
    for i in range(1, 500):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < 1e-300:
            d = 1e-300
        c = b + an / c
        if abs(c) < 1e-300:
            c = 1e-300
        d = 1.0 / d
        dl = d * c
        h *= dl
        if abs(dl - 1.0) < 1e-15:
            break
    return max(0.0, min(1.0, math.exp(-xx + a * math.log(xx) - lg) * h))


def _bh_adjust(ps: list[float]) -> list[float]:
    """BH-FDR 校正（多重比较）。"""
    n = len(ps)
    if n == 0:
        return []
    order = sorted(range(n), key=lambda i: ps[i])
    adj = [1.0] * n
    prev = 1.0
    for k in range(n - 1, -1, -1):
        i = order[k]
        v = min(prev, ps[i] * n / (k + 1))
        adj[i] = v
        prev = v
    return adj


def _has_kw(name: str | None, kws) -> bool:
    if not name:
        return False
    low = name.lower()
    return any(str(k).lower() in low for k in kws)


def _rng_str(letter: str, r1: int, r2: int) -> str:
    return f"{letter}{r1}:{letter}{r2}" if r2 > r1 else f"{letter}{r1}"


# ---------------------------------------------------------------- 单元格与读取层

class Cell:
    __slots__ = ("row", "col", "v", "txt", "f", "dec", "date", "pct", "hidden")

    def __init__(self, row, col, v=None, txt=None, f=None, dec=None,
                 date=False, pct=False, hidden=False):
        self.row, self.col = row, col
        self.v, self.txt, self.f = v, txt, f
        self.dec, self.date, self.pct, self.hidden = dec, date, pct, hidden

    @property
    def is_formula(self) -> bool:
        return self.f is not None

    @property
    def is_num(self) -> bool:
        return self.v is not None


class SheetRaw:
    def __init__(self, name):
        self.name = name
        self.cells: dict[tuple[int, int], Cell] = {}
        self.hidden_rows: set[int] = set()
        self.hidden_cols: set[int] = set()


_BUILTIN_FMT = {
    0: (None, False, False), 1: (0, False, False), 2: (2, False, False),
    3: (0, False, False), 4: (2, False, False), 5: (0, False, False),
    6: (0, False, False), 7: (0, False, False), 8: (0, False, False),
    9: (0, False, True), 10: (2, False, True),
    11: (0, False, False), 12: (0, False, False), 13: (0, False, False),
    14: (None, True, False), 15: (None, True, False), 16: (None, True, False),
    17: (None, True, False), 18: (None, True, False), 19: (None, True, False),
    20: (None, True, False), 21: (None, True, False), 22: (None, True, False),
    37: (0, False, False), 38: (0, False, False), 39: (0, False, False),
    40: (0, False, False), 45: (None, True, False), 46: (None, True, False),
    47: (None, True, False), 48: (0, False, False), 49: (None, False, False),
}


def _fmt_info(numfmt_id: int, code: str | None):
    """(小数位, 是否日期, 是否百分比)。General → 小数位 None（未知）。"""
    if code is None:
        return _BUILTIN_FMT.get(numfmt_id, (None, False, False))
    t = re.sub(r'"[^"]*"', "", code)
    t = re.sub(r"\[[^\]]*\]", "", t)
    t = re.sub(r"\\.", "", t).replace("_", "").replace("*", "")
    pct = "%" in t
    has_digit = bool(re.search(r"[0#]", t))
    has_date = bool(re.search(r"[ymdhs]", t, re.I))
    if has_date:
        return (None, True, pct)
    m = re.search(r"[0#]*\.[0#]+", t)
    if m:
        return (len(re.sub(r"[^0#]", "", m.group(0).split(".", 1)[1])), False, pct)
    if has_digit:
        return (0, False, pct)
    return (None, False, pct)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_styles(data: bytes):
    numfmts: dict[int, str] = {}
    xf: list[int] = []
    root = ET.fromstring(data)
    for el in root.iter():
        ln = _local(el.tag)
        if ln == "numFmt":
            try:
                numfmts[int(el.get("numFmtId"))] = el.get("formatCode") or ""
            except (TypeError, ValueError):
                pass
        elif ln == "cellXfs":
            for x in el:
                if _local(x.tag) == "xf":
                    try:
                        xf.append(int(x.get("numFmtId") or 0))
                    except (TypeError, ValueError):
                        xf.append(0)
    return numfmts, xf


def _parse_sst(data: bytes) -> list[str]:
    root = ET.fromstring(data)
    out = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        out.append("".join(t.text or "" for t in si.iter() if _local(t.tag) == "t"))
    return out


def _parse_rels(data: bytes) -> dict[str, str]:
    root = ET.fromstring(data)
    out = {}
    for el in root:
        if _local(el.tag) == "Relationship":
            out[el.get("Id") or ""] = el.get("Target") or ""
    return out


def _parse_workbook(data: bytes):
    root = ET.fromstring(data)
    sheets, calc, date1904 = [], {}, False
    rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    for el in root.iter():
        ln = _local(el.tag)
        if ln == "sheet":
            sheets.append((el.get("name") or "", el.get(rel_ns) or ""))
        elif ln == "calcPr":
            calc = {k: v for k, v in el.attrib.items()}
        elif ln == "workbookPr":
            date1904 = el.get("date1904") in ("1", "true")
    return sheets, calc, date1904


def _parse_props(data: bytes) -> dict:
    out = {}
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return out
    for el in root.iter():
        ln = _local(el.tag)
        if ln in ("Application", "AppVersion", "creator", "lastModifiedBy",
                  "created", "modified", "Company", "TitlesOfParts"):
            txt = (el.text or "").strip()
            if txt:
                out[ln] = txt[:200]
    return out


def _translate(f: str, dr: int, dc: int) -> str:
    """共享公式：把主格公式平移到目标格（只动相对引用）。"""
    if dr == 0 and dc == 0:
        return f
    spans = _string_spans(f)
    out, pos = [], 0
    for m in _REF_RE.finditer(f):
        if _in_spans(spans, m.start()):
            continue
        if m.end() < len(f) and f[m.end()] == "(":      # 函数名（如 LOG10）不是引用
            continue
        if m.start() > 0 and (f[m.start() - 1].isalnum() or f[m.start() - 1] == "_"):
            continue
        ad, col, ar, row = m.group(1), m.group(2), m.group(3), m.group(4)
        ci, ri = _col_idx(col), int(row)
        if not ad:
            ci += dc
        if not ar:
            ri += dr
        out.append(f[pos:m.start()])
        out.append(m.group(0) if (ci < 1 or ri < 1) else f"{ad}{_col_letter(ci)}{ar}{ri}")
        pos = m.end()
    out.append(f[pos:])
    return "".join(out)


def _to_r1c1(f: str, row: int, col: int) -> str:
    """公式模板归一化：相对引用写 R[dr]C[dc]，绝对写 RnCm。"""
    spans = _string_spans(f)
    out, pos = [], 0
    for m in _REF_RE.finditer(f):
        if _in_spans(spans, m.start()):
            continue
        if m.end() < len(f) and f[m.end()] == "(":
            continue
        if m.start() > 0 and (f[m.start() - 1].isalnum() or f[m.start() - 1] == "_"):
            continue
        ad, cl, ar, rw = m.group(1), m.group(2), m.group(3), m.group(4)
        ci, ri = _col_idx(cl), int(rw)
        out.append(f[pos:m.start()])
        out.append(f"R{ri}C{ci}" if (ad and ar) else
                   (f"R{ri}C[{ci - col}]" if ad else
                    (f"R[{ri - row}]C{ci}" if ar else f"R[{ri - row}]C[{ci - col}]")))
        pos = m.end()
    out.append(f[pos:])
    return "".join(out)


def _parse_sheet_xml(data: bytes, sst, xf, numfmts, name: str,
                     max_rows: int, max_cols: int) -> SheetRaw:
    sh = SheetRaw(name)
    root = ET.fromstring(data)
    shared: dict[str, tuple[int, int, str]] = {}
    for el in root.iter():
        ln = _local(el.tag)
        if ln == "col":
            if el.get("hidden") in ("1", "true"):
                try:
                    lo, hi = int(el.get("min") or 0), int(el.get("max") or 0)
                    sh.hidden_cols.update(range(lo, min(hi, max_cols) + 1))
                except (TypeError, ValueError):
                    pass
            continue
        if ln != "row":
            continue
        try:
            r = int(el.get("r"))
        except (TypeError, ValueError):
            continue
        if el.get("hidden") in ("1", "true"):
            sh.hidden_rows.add(r)
        if r > max_rows:
            continue
        col = 0
        for c_el in el:
            if _local(c_el.tag) != "c":
                continue
            ref = (c_el.get("r") or "").upper()
            m = _CELLREF_RE.match(ref)
            if m:
                col = _col_idx(m.group(1))
                row = int(m.group(2))
            else:
                col += 1
                row = r
            if col > max_cols or row > max_rows:
                continue
            t = c_el.get("t") or "n"
            s_idx = c_el.get("s")
            try:
                nfid = xf[int(s_idx)] if s_idx is not None and int(s_idx) < len(xf) else 0
            except (TypeError, ValueError):
                nfid = 0
            dec, is_date, is_pct = _fmt_info(nfid, numfmts.get(nfid))
            f_txt = v_txt = inline = None
            for ch in c_el:
                cl = _local(ch.tag)
                if cl == "f":
                    raw = (ch.text or "").strip()
                    if ch.get("t") == "shared":
                        si = ch.get("si") or ""
                        if raw:
                            shared[si] = (row, col, raw)
                            f_txt = raw
                        else:
                            mst = shared.get(si)
                            f_txt = _translate(mst[2], row - mst[0], col - mst[1]) if mst else None
                    else:
                        f_txt = raw or None
                elif cl == "v":
                    v_txt = ch.text
                elif cl == "is":
                    inline = "".join(x.text or "" for x in ch.iter() if _local(x.tag) == "t")
            value, text = None, None
            if t == "s":
                try:
                    text = sst[int(v_txt)] if v_txt is not None else None
                except (TypeError, ValueError, IndexError):
                    text = None
            elif t == "inlineStr":
                text = inline
            elif t in ("str", "e", "d"):
                text = v_txt
            elif t == "b":
                value = 1.0 if v_txt == "1" else 0.0
            elif v_txt is not None:
                try:
                    value = float(v_txt)
                except (TypeError, ValueError):
                    text = v_txt
            if text is not None:
                parsed = _parse_text_number(text)
                if parsed is not None:
                    pv, pdec, ppct, missing = parsed
                    if missing:
                        value = None
                    else:
                        # 显示精度优先取 numFmt；numFmt 未知（General）才用文本小数位
                        value = pv
                        dec = pdec if dec is None else dec
                        is_pct = is_pct or ppct
                        if is_date:
                            dec = None
            if value is None and text is None and f_txt is None:
                continue
            sh.cells[(row, col)] = Cell(row, col, v=value, txt=text, f=f_txt,
                                        dec=dec, date=is_date, pct=is_pct,
                                        hidden=(row in sh.hidden_rows or col in sh.hidden_cols))
    return sh


def _read_ooxml(path: Path, cfg: dict) -> tuple[list[SheetRaw], dict, list[str]]:
    notes: list[str] = []
    meta: dict = {"format": path.suffix.lower().lstrip(".")}
    sheets: list[SheetRaw] = []
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        meta["vba_project"] = any(n.lower().endswith("vbaproject.bin") for n in names)
        sst: list[str] = []
        if "xl/sharedStrings.xml" in names:
            try:
                sst = _parse_sst(z.read("xl/sharedStrings.xml"))
            except (ET.ParseError, KeyError):
                sst = []
        numfmts: dict[int, str] = {}
        xf: list[int] = []
        if "xl/styles.xml" in names:
            try:
                numfmts, xf = _parse_styles(z.read("xl/styles.xml"))
            except (ET.ParseError, KeyError):
                pass
        sheet_defs, calc, date1904 = [], {}, False
        rels: dict[str, str] = {}
        if "xl/workbook.xml" in names:
            try:
                sheet_defs, calc, date1904 = _parse_workbook(z.read("xl/workbook.xml"))
            except ET.ParseError:
                notes.append("workbook.xml 解析失败")
        if "xl/_rels/workbook.xml.rels" in names:
            try:
                rels = _parse_rels(z.read("xl/_rels/workbook.xml.rels"))
            except ET.ParseError:
                pass
        meta["calc"] = {k: v for k, v in calc.items() if k in ("calcMode", "fullCalcOnLoad", "calcId")}
        meta["date1904"] = date1904
        for prop in ("docProps/app.xml", "docProps/core.xml"):
            if prop in names:
                try:
                    meta.update(_parse_props(z.read(prop)))
                except (ET.ParseError, KeyError):
                    pass
        targets: list[tuple[str, str]] = []
        for sname, rid in sheet_defs:
            target = rels.get(rid, "")
            if not target:
                continue
            member = target[1:] if target.startswith("/") else f"xl/{target}"
            if member in names:
                targets.append((sname, member))
        if not targets:      # 兜底：rels 缺失/路径异常时按文件名枚举
            for member in sorted(n for n in names
                                 if n.startswith("xl/worksheets/") and n.endswith(".xml")):
                targets.append((Path(member).stem, member))
        for sname, member in targets:
            try:
                sh = _parse_sheet_xml(z.read(member), sst, xf, numfmts, sname,
                                      int(cfg["max_rows"]), int(cfg["max_cols"]))
            except ET.ParseError:
                notes.append(f"工作表 {sname} 解析失败")
                continue
            sheets.append(sh)
    return sheets, meta, notes


def _read_csv(path: Path, cfg: dict) -> tuple[list[SheetRaw], dict, list[str]]:
    raw = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "gbk", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    sh = SheetRaw(path.stem)
    max_rows, max_cols = int(cfg["max_rows"]), int(cfg["max_cols"])
    for ri, row in enumerate(csv.reader(io.StringIO(text)), start=1):
        if ri > max_rows:
            break
        for ci, txt in enumerate(row, start=1):
            if ci > max_cols or not (txt or "").strip():
                continue
            parsed = _parse_text_number(txt)
            v = dec = None
            if parsed is not None and not parsed[3]:
                v, dec = parsed[0], parsed[1]
            sh.cells[(ri, ci)] = Cell(ri, ci, v=v, txt=txt, dec=dec,
                                      pct=bool(parsed and parsed[2]))
    meta = {"format": "csv", "note": "无公式与格式信息，只跑数值层"}
    return [sh], meta, []


# ---------------------------------------------------------------- 预处理

class Col:
    __slots__ = ("idx", "letter", "name", "unit", "group", "gsrc", "kind",
                 "cells", "vals", "cvals", "fcells", "dec", "tol", "grid",
                 "grid_coarse", "frac_gcd", "frac_distinct", "n", "uniq",
                 "formula_share", "stored_dec", "stored_uniform", "hidden")

    def __init__(self, idx, name, unit, group, gsrc=None):
        self.idx, self.letter = idx, _col_letter(idx)
        self.name, self.unit, self.group, self.gsrc = name, unit, group, gsrc
        self.kind = "empty"
        self.cells: list[tuple[int, Cell | None]] = []
        self.vals: list[tuple[int, float, Cell]] = []
        self.cvals: list[tuple[int, float, Cell]] = []
        self.fcells: list[Cell] = []
        self.dec: int | None = None
        self.stored_dec: int | None = None
        self.stored_uniform = False
        self.tol = 1e-9
        self.grid: float | None = None
        self.grid_coarse = False
        self.frac_gcd = 1
        self.frac_distinct = 0
        self.n = 0
        self.uniq = 0
        self.formula_share = 0.0
        self.hidden = False


class Block:
    __slots__ = ("r0", "r1", "c0", "c1", "header_row", "cols", "rows")

    def __init__(self, r0, r1, c0, c1):
        self.r0, self.r1, self.c0, self.c1 = r0, r1, c0, c1
        self.header_row: int | None = None
        self.cols: list[Col] = []
        self.rows: list[int] = []

    def range_str(self) -> str:
        return f"{_col_letter(self.c0)}{self.r0}:{_col_letter(self.c1)}{self.r1}"


class Sheet:
    def __init__(self, name, raw: SheetRaw):
        self.name = name
        self.raw = raw
        self.blocks: list[Block] = []
        self.cols: list[Col] = []
        self.row_num: dict[int, list[tuple[int, float]]] = {}
        self.n_cells = len(raw.cells)
        self.n_formula = sum(1 for c in raw.cells.values() if c.is_formula)
        self.n_numeric = sum(1 for c in raw.cells.values() if c.is_num)
        self.n_nocache = sum(1 for c in raw.cells.values()
                             if c.is_formula and c.v is None)


def _runs(idxs: list[int]) -> list[tuple[int, int]]:
    if not idxs:
        return []
    out, s, p = [], idxs[0], idxs[0]
    for i in idxs[1:]:
        if i != p + 1:
            out.append((s, p))
            s = i
        p = i
    out.append((s, p))
    return out


def _unit_of(name: str | None) -> str | None:
    if not name:
        return None
    m = re.search(r"[(（\[【]([^)）\]】]{1,20})[)）\]】]", name)
    return m.group(1).strip() if m else None


def _norm_name(name: str | None) -> str | None:
    if not name:
        return None
    t = re.sub(r"[(（\[【][^)）\]】]{0,20}[)）\]】]", "", name)
    t = re.sub(r"\s+", "", t).lower()
    return t or None


def _classify(col: Col, cfg: dict) -> None:
    nums = col.vals
    col.n = len(nums)
    if not nums:
        col.kind = "empty" if not col.cells else "text"
        return
    vals = [v for _, v, _ in nums]
    col.uniq = len({round(v, 9) for v in vals})
    col.formula_share = len(col.fcells) / max(1, len(nums))
    decs = [c.dec for _, _, c in nums if c.dec is not None]
    col.dec = max(set(decs), key=decs.count) if decs else None
    sdecs = sorted(_stored_decimals(v) for v in vals)
    col.stored_dec = sdecs[len(sdecs) // 2]
    col.stored_uniform = sdecs[0] == sdecs[-1]
    col.tol = _tol(col.dec, col.stored_dec)
    dates = sum(1 for _, _, c in nums if c.date)
    if dates >= 0.5 * len(nums):
        col.kind = "date"
        return
    if col.uniq == 1:
        col.kind = "const"
        return
    if col.uniq < 4:
        col.kind = "lowcard"
        return
    if _has_kw(col.name, _SEQ_KEYWORDS):
        col.kind = "seq"
        return
    ints = all(abs(v - round(v)) <= 1e-9 for v in vals)
    if ints and len(vals) >= 5:
        sv = sorted(vals)
        if all(abs((sv[i + 1] - sv[i]) - 1.0) <= 1e-9 for i in range(len(sv) - 1)) \
                and col.uniq == len(vals):
            col.kind = "seq"
            return
    col.kind = "numeric"
    dec_used = col.dec if col.dec is not None else min(col.stored_dec or 0, 12)
    col.grid = _grid(vals, dec_used)
    # 小数部分格点：粗格点（0.05/0.1/0.25 这类取整）会让末位 0/5 偏好与后缀碰撞变成必然。
    # 但"小数部分只有 1–2 种取值"是异常本身（同后缀），不能当量化跳过。
    col.frac_gcd, col.frac_distinct = _frac_lattice(vals, dec_used)
    col.grid_coarse = col.frac_gcd >= 5 and col.frac_distinct >= 3


def _frac_lattice(vals: list[float], dec: int | None) -> tuple[int, int]:
    """小数部分的格点：返回 (gcd, 不同取值数)。

    gcd ≥ 5（且取值数 ≥3）表示数据落在比显示分辨率粗的格点上（0.05 / 0.1 / 0.25
    取整），末位 0/5 偏好与相邻同后缀都是量化必然，不算异常。
    """
    if dec is None or dec <= 0:
        return 1, 0
    scale = 10 ** min(int(dec), 12)
    ints = {int(round(abs(v) * scale)) % scale for v in vals}
    distinct = len(ints)
    g = 0
    for i in ints:
        g = math.gcd(g, i)
        if g == 1:
            break
    return (g if g else 1), distinct


def _grid(vals: list[float], dec: int | None) -> float | None:
    """有效分辨率：排序去重后相邻差的 GCD（识别 0.5 / 0.1 / 0.05 这类取整网格）。"""
    u = sorted({round(v, 9) for v in vals})
    if len(u) < 3:
        return None
    scale = 10.0 ** min(int(dec if dec is not None else 6), 12)
    ints = [int(round(v * scale)) for v in u]
    g = 0
    for a, b in zip(ints, ints[1:]):
        g = math.gcd(g, abs(b - a))
        if g == 1:
            break
    if g <= 0:
        return None
    return g / scale


def _build_sheet(raw: SheetRaw, cfg: dict) -> Sheet:
    sh = Sheet(raw.name, raw)
    cells = raw.cells
    if not cells:
        return sh
    rows = sorted({r for r, _ in cells})
    for r0, r1 in _runs(rows):
        colset = sorted({c for (r, c) in cells if r0 <= r <= r1})
        for c0, c1 in _runs(colset):
            blk = Block(r0, r1, c0, c1)
            if not any((r, c) in cells for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)):
                continue
            sh.blocks.append(blk)
    for blk in sh.blocks:
        # 表头候选：前 3 行里文本格占比 ≥50% 的行，取文本格最多的一行
        # （首行常是单个合并标题行，真实表头在下一行）
        best, best_n = None, 0
        for r in range(blk.r0, min(blk.r0 + 3, blk.r1 + 1)):
            present = [cells.get((r, c)) for c in range(blk.c0, blk.c1 + 1)]
            present = [c for c in present if c is not None]
            if not present:
                continue
            txt = sum(1 for c in present if c.v is None and c.txt)
            if txt >= 0.5 * len(present) and txt > best_n:
                best, best_n = r, txt
        header = best
        blk.header_row = header
        blk.rows = [r for r in range((header + 1) if header else blk.r0, blk.r1 + 1)]
        if not blk.rows:
            continue
        for ci in range(blk.c0, blk.c1 + 1):
            hc = cells.get((header, ci)) if header else None
            name = (hc.txt or "").strip() if hc and hc.txt else None
            unit = _unit_of(name)
            nm = _norm_name(name)
            # 量纲组：单位优先（"对照组体重(g)"与"处理组体重(g)"名字不同但同量纲），
            # 无单位用表头名，两者皆无则按同表块兜底（表头缺失的数值列）
            if unit:
                group, gsrc = unit.strip().lower(), "unit"
            elif nm:
                group, gsrc = nm, "name"
            else:
                group, gsrc = f"block:{blk.r0}:{blk.c0}", "block"
            col = Col(ci, name, unit, group, gsrc)
            col.hidden = ci in raw.hidden_cols
            for r in blk.rows:
                c = cells.get((r, ci))
                col.cells.append((r, c))
                if c is None:
                    continue
                if c.is_formula:
                    col.fcells.append(c)
                if c.is_num:
                    col.vals.append((r, c.v, c))
                    if not c.is_formula:
                        col.cvals.append((r, c.v, c))
            _classify(col, cfg)
            blk.cols.append(col)
            sh.cols.append(col)
    for col in sh.cols:
        if col.kind != "numeric":
            continue
        for r, v, c in col.cvals:
            sh.row_num.setdefault(r, []).append((col.idx, v))
    return sh


# ---------------------------------------------------------------- 公式求值（简单四则）

_TOK_RE = re.compile(r"""
    (?P<rng>\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)
  | (?P<fn>[A-Z][A-Z0-9_.]*(?=\())
  | (?P<ref>\$?[A-Z]{1,3}\$?\d+)
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<op>[+\-*/(),])
  | (?P<ws>\s+)
""", re.X)

_EVAL_FNS = {"ROUND", "SUM", "AVERAGE", "ABS", "MIN", "MAX"}
_VOLATILE = {"RAND", "RANDBETWEEN", "RANDARRAY", "NOW", "TODAY", "OFFSET",
             "INDIRECT", "RND", "RANDOMIZE"}


def _tokenize(f: str):
    toks, pos = [], 0
    while pos < len(f):
        m = _TOK_RE.match(f, pos)
        if not m or m.end() == pos:
            return None
        pos = m.end()
        if m.lastgroup == "ws":
            continue
        toks.append((m.lastgroup, m.group(0)))
    return toks


class _Parser:
    def __init__(self, toks, cells):
        self.t, self.cells, self.i = toks, cells, 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def eat(self, val=None):
        tk = self.peek()
        if val is not None and tk[1] != val:
            return False
        self.i += 1
        return True

    def expr(self):
        v = self.term()
        if v is None:
            return None
        while self.peek()[1] in ("+", "-"):
            op = self.t[self.i][1]
            self.i += 1
            r = self.term()
            if r is None:
                return None
            v = v + r if op == "+" else v - r
        return v

    def term(self):
        v = self.factor()
        if v is None:
            return None
        while self.peek()[1] in ("*", "/"):
            op = self.t[self.i][1]
            self.i += 1
            r = self.factor()
            if r is None or (op == "/" and abs(r) < 1e-300):
                return None
            v = v * r if op == "*" else v / r
        return v

    def factor(self):
        tk = self.peek()
        if tk[1] in ("+", "-"):
            self.i += 1
            v = self.factor()
            return None if v is None else (-v if tk[1] == "-" else v)
        return self.primary()

    def primary(self):
        kind, txt = self.peek()
        if kind == "num":
            self.i += 1
            return float(txt)
        if kind == "ref":
            self.i += 1
            m = _REF_RE.fullmatch(txt)
            c = self.cells.get((int(m.group(4)), _col_idx(m.group(2))))
            return c.v if (c is not None and c.v is not None) else None
        if kind == "fn":
            name = txt.upper().split(".")[-1]
            self.i += 1
            if not self.eat("("):
                return None
            args = []
            while True:
                if self.peek()[1] == ")":
                    break
                a = self.arg()
                if a is None:
                    return None
                args.append(a)
                if self.peek()[1] == ",":
                    self.i += 1
                    continue
                break
            if not self.eat(")"):
                return None
            return self._call(name, args)
        if txt == "(":
            self.i += 1
            v = self.expr()
            return v if self.eat(")") else None
        return None

    def arg(self):
        kind, txt = self.peek()
        if kind == "rng":
            self.i += 1
            a, b = txt.split(":")
            ma, mb = _REF_RE.fullmatch(a), _REF_RE.fullmatch(b)
            r1, c1 = int(ma.group(4)), _col_idx(ma.group(2))
            r2, c2 = int(mb.group(4)), _col_idx(mb.group(2))
            r1, r2 = min(r1, r2), max(r1, r2)
            c1, c2 = min(c1, c2), max(c1, c2)
            vals = []
            for r in range(r1, r2 + 1):
                for c in range(c1, c2 + 1):
                    cell = self.cells.get((r, c))
                    if cell is None:
                        continue
                    if cell.is_formula and cell.v is None:
                        return None          # 缓存值缺失 → 不可靠，不判
                    if cell.v is not None:
                        vals.append(cell.v)
            return ("range", vals)
        v = self.expr()
        return None if v is None else ("val", v)

    def _call(self, name, args):
        if name not in _EVAL_FNS:
            return None
        flat = []
        for kind, v in args:
            if kind == "range":
                flat.extend(v)
            else:
                flat.append(v)
        if name == "ABS":
            return abs(flat[0]) if len(flat) == 1 else None
        if name == "ROUND":
            if len(flat) != 2:
                return None
            return float(Decimal(repr(flat[0])).quantize(
                Decimal(10) ** -int(round(flat[1])), rounding=ROUND_HALF_UP))
        if not flat:
            return None
        if name == "SUM":
            return float(sum(flat))
        if name == "AVERAGE":
            return float(sum(flat)) / len(flat)
        if name == "MIN":
            return float(min(flat))
        if name == "MAX":
            return float(max(flat))
        return None


def _eval_formula(f: str, cells) -> float | None:
    """可求值则返回值；含易变函数/外部引用/不支持语法 → None。"""
    if not f or any(ch in f for ch in '!["%'):
        return None
    up = f.upper()
    for fn in _VOLATILE:
        if re.search(rf"\b{fn}\s*\(", up):
            return None
    toks = _tokenize(f)
    if not toks:
        return None
    if any(k == "fn" and t.upper().split(".")[-1] not in _EVAL_FNS for k, t in toks):
        return None
    p = _Parser(toks, cells)
    try:
        v = p.expr()
    except (ZeroDivisionError, OverflowError, ValueError, IndexError):
        return None
    if v is None or p.i != len(toks):
        return None
    return float(v)


def _top_fn(f: str) -> str | None:
    m = re.match(r"^\s*=?\s*([A-Z][A-Z0-9_.]*)\s*\(", (f or "").upper())
    return m.group(1).split(".")[-1] if m else None


def _disp(f: str | None) -> str:
    """公式展示文本（XML 里 <f> 不带前导 '='）。"""
    if not f:
        return ""
    return f if f.startswith("=") else "=" + f


def _ranges_of(f: str):
    out = []
    for m in re.finditer(r"(\$?[A-Z]{1,3}\$?\d+):(\$?[A-Z]{1,3}\$?\d+)", (f or "").upper()):
        ma, mb = _REF_RE.fullmatch(m.group(1)), _REF_RE.fullmatch(m.group(2))
        out.append((int(ma.group(4)), _col_idx(ma.group(2)),
                    int(mb.group(4)), _col_idx(mb.group(2))))
    return out


# ---------------------------------------------------------------- 结果收集

class _Out:
    def __init__(self):
        self.items: list[dict] = []

    def add(self, typ: str, level: str, cells: str, detail: str, evidence: dict | None = None):
        self.items.append(dict(type=typ, level=level, cells=cells,
                               detail=detail, evidence=evidence or {}))


def _finalize(items: list[dict], cfg: dict) -> list[dict]:
    by_type: dict[str, list[dict]] = {}
    for f in items:
        by_type.setdefault(f["type"], []).append(f)
    out: list[dict] = []
    cap = int(cfg["max_findings_per_type"])
    for typ, lst in by_type.items():
        lst.sort(key=lambda f: (_LV[f["level"]],
                                -int(f.get("evidence", {}).get("n", 0) or 0),
                                f.get("cells", "")))
        out.extend(lst[:cap])
    out.sort(key=lambda f: (_LV[f["level"]], f["type"], f.get("cells", "")))
    return out


# ---------------------------------------------------------------- L1 公式层

_RAND_RE = re.compile(r"\b(RAND|RANDBETWEEN|RANDARRAY|RND|RANDOMIZE)\s*\(?", re.I)
_PERTURB_RE = re.compile(r"[+\-]\s*(?:_XLFN\.)?(?:RAND|RANDBETWEEN|RANDARRAY)\s*\(", re.I)
_OFFSET_FORMULA_RE = re.compile(
    r"^\s*=?\s*(?:ROUND\s*\(\s*)?(\$?[A-Z]{1,3}\$?\d+)\s*([+\-])\s*\(?\s*(\d+(?:\.\d+)?)\s*\)?"
    r"(?:\s*,\s*\d+\s*\))?\s*$", re.I)


def _l1_formula(sh: Sheet, cfg: dict, out: _Out) -> None:
    cells = sh.raw.cells
    fcells = [c for c in cells.values() if c.is_formula]
    if not fcells:
        return
    # 1.1 随机函数
    hits: dict[int, list[Cell]] = {}
    perturb: dict[int, int] = {}
    for c in fcells:
        body = _STR_RE.sub('""', c.f or "")
        if not _RAND_RE.search(body):
            continue
        hits.setdefault(c.col, []).append(c)
        if _PERTURB_RE.search(body):
            perturb[c.col] = perturb.get(c.col, 0) + 1
    col_by_idx = {c.idx: c for c in sh.cols}
    for ci in sorted(hits):
        lst = sorted(hits[ci], key=lambda c: c.row)
        col = col_by_idx.get(ci)
        name = col.name if col else None
        n_col = col.n if col else len(lst)
        share = len(lst) / max(1, n_col)
        sim = _has_kw(name, cfg["simulation_headers"])
        level = "info" if sim else "强证据"
        kind = "基础值+随机扰动" if perturb.get(ci) else "随机函数"
        out.add("rand_formula", level, _rng_str(_col_letter(ci), lst[0].row, lst[-1].row),
                f"{_col_letter(ci)} 列（{name or '无表头'}）{len(lst)} 格使用{kind}"
                f"（如 {_disp(lst[0].f)}），占该列数值格 {share:.0%}"
                + ("；表头含模拟/随机/抽样/分组类词，按用途记录不报警" if sim else
                   "；若该列声明为实测原始数据则高度可疑（RAND 每次重算都会变，缓存值只是某一次结果）"),
                dict(column=_col_letter(ci), header=name, cells=len(lst),
                     share=round(share, 4), formula_sample=_disp(lst[0].f),
                     perturb=bool(perturb.get(ci))))
    # 1.2 公式套用概览（info）
    templates: dict[str, int] = {}
    for c in fcells:
        key = _to_r1c1(c.f or "", c.row, c.col)
        templates[key] = templates.get(key, 0) + 1
    top = sorted(templates.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    out.add("formula_overview", "info", "",
            f"公式格 {len(fcells)} 个（占数值格 {len(fcells) / max(1, sh.n_numeric):.0%}），"
            f"去重模板 {len(templates)} 种；最常见：" +
            "；".join(f"{t} ×{n}" for t, n in top),
            dict(formula_cells=len(fcells), templates=len(templates),
                 top=[dict(template=t, count=n) for t, n in top]))
    # 1.3 偏移公式佐证
    off: dict[tuple[int, str], list[Cell]] = {}
    for c in fcells:
        m = _OFFSET_FORMULA_RE.match(_STR_RE.sub('""', c.f or ""))
        if not m:
            continue
        const = float(m.group(3))
        if abs(const) < 1e-12:
            continue
        sign = 1.0 if m.group(2) == "+" else -1.0
        off.setdefault((c.col, f"{sign * const:+.6g}"), []).append(c)
    for (ci, delta), lst in sorted(off.items()):
        lst.sort(key=lambda c: c.row)
        col = col_by_idx.get(ci)
        derived = _has_kw(col.name if col else None, cfg["derived_headers"])
        out.add("offset_formula", "info" if derived else "中置信",
                _rng_str(_col_letter(ci), lst[0].row, lst[-1].row),
                f"{_col_letter(ci)} 列（{col.name if col else '无表头'}）{len(lst)} 格为"
                f"「引用{delta}」型偏移公式（如 {_disp(lst[0].f)}）"
                + ("；表头含校正/换算/空白类词，按正常偏移记录" if derived
                   else "——与数值层常量偏移互证"),
                dict(column=_col_letter(ci), offset=delta, cells=len(lst),
                     derived=bool(derived), formula_sample=_disp(lst[0].f)))
    # 1.4 / 1.6 公式与缓存值不一致（合计类单列）
    mism, total_mism, nocache, unsupported = [], [], 0, 0
    for c in sorted(fcells, key=lambda c: (c.row, c.col)):
        if c.v is None:
            nocache += 1
            continue
        calc = _eval_formula(c.f or "", cells)
        if calc is None:
            unsupported += 1
            continue
        tol = _tol(c.dec, _stored_decimals(c.v))
        if abs(calc - c.v) <= max(tol, 1e-9 * max(1.0, abs(c.v))):
            continue
        fn = _top_fn(c.f)
        is_total = fn in ("SUM", "AVERAGE") and any(
            not (min(r1, r2) <= c.row <= max(r1, r2) and min(c1, c2) <= c.col <= max(c1, c2))
            for r1, c1, r2, c2 in _ranges_of(c.f))
        (total_mism if (is_total and cfg["total_check"]) else mism).append(
            (c, calc, c.v))
    manual = str(getattr(sh, "_calc_mode", "") or "") == "manual"
    if mism:
        lvl = "info" if manual else "强证据"
        sample = mism[:5]
        out.add("formula_cache_mismatch", lvl,
                "、".join(f"{_col_letter(c.col)}{c.row}" for c, _, _ in mism[:10]),
                f"{len(mism)} 个可求值公式的缓存值与按当前数据重算的结果不符"
                f"（如 {_col_letter(sample[0][0].col)}{sample[0][0].row}：公式 {_disp(sample[0][0].f)}，"
                f"重算 {sample[0][1]:.6g}，缓存 {sample[0][2]:.6g}）"
                + ("；工作簿为手动计算模式，可能是未重算而非改数" if manual else ""),
                dict(count=len(mism),
                     samples=[dict(cell=f"{_col_letter(c.col)}{c.row}", formula=_disp(c.f),
                                   recomputed=round(calc, 10), cached=round(v, 10))
                              for c, calc, v in sample]))
    if total_mism:
        sample = total_mism[:5]
        out.add("total_mismatch", "中置信",
                "、".join(f"{_col_letter(c.col)}{c.row}" for c, _, _ in total_mism[:10]),
                f"{len(total_mism)} 个合计/平均公式与其自身引用范围的明细不符"
                f"（如 {_col_letter(sample[0][0].col)}{sample[0][0].row}：公式 {_disp(sample[0][0].f)}，"
                f"重算 {sample[0][1]:.6g}，缓存 {sample[0][2]:.6g}）——按公式自身引用范围核对，"
                f"未考虑筛选/隐藏行",
                dict(count=len(total_mism),
                     samples=[dict(cell=f"{_col_letter(c.col)}{c.row}", formula=_disp(c.f),
                                   recomputed=round(calc, 10), cached=round(v, 10))
                              for c, calc, v in sample]))
    if nocache:
        out.add("formula_no_cache", "info", "",
                f"{nocache} 个公式格没有缓存值（脚本生成或未在 Excel 重算）——"
                f"数值层对这些格不可用",
                dict(count=nocache, unsupported=unsupported))
    # 1.5 公式链断点
    for col in sh.cols:
        if len(col.fcells) < 5 or col.formula_share < 0.8:
            continue
        tpl: dict[str, int] = {}
        for c in col.fcells:
            k = _to_r1c1(c.f or "", c.row, c.col)
            tpl[k] = tpl.get(k, 0) + 1
        main = max(tpl.items(), key=lambda kv: (kv[1], kv[0]))[0]
        if tpl[main] < 0.8 * len(col.fcells):
            continue
        rows_f = sorted(c.row for c in col.fcells)
        span = range(rows_f[0], rows_f[-1] + 1)
        breaks = [(r, c) for r, c in col.cells
                  if r in span and c is not None and c.is_num and not c.is_formula]
        if not breaks:
            continue
        out.add("formula_chain_break", "弱线索",
                "、".join(f"{col.letter}{r}" for r, _ in breaks[:10]),
                f"{col.letter} 列（{col.name or '无表头'}）公式填充链中夹着 {len(breaks)} 个常量格"
                f"（模板 {main}）——可能未重算或手动改值",
                dict(column=col.letter, breaks=len(breaks), template=main,
                     samples=[f"{col.letter}{r}" for r, _ in breaks[:10]]))


# ---------------------------------------------------------------- L2 偏移参数层

def _aligned(a: Col, b: Col):
    da = {r: v for r, v, _ in a.cvals}
    db = {r: v for r, v, _ in b.cvals}
    rows = sorted(set(da) & set(db))
    return rows, np.array([da[r] for r in rows], dtype=float), np.array([db[r] for r in rows], dtype=float)


def _pair_groups(sh: Sheet, cfg: dict):
    groups: dict[str, list[Col]] = {}
    for col in sh.cols:
        if col.kind != "numeric" or not col.group:
            continue
        groups.setdefault(col.group, []).append(col)
    for g, cols in sorted(groups.items()):
        if len(cols) < 2:
            continue
        if len(cols) > int(cfg["max_group_cols"]):
            cols = cols[: int(cfg["max_group_cols"])]
        for i in range(len(cols)):
            for j in range(i + 1, len(cols)):
                yield cols[i], cols[j]


def _l2_offset(sh: Sheet, cfg: dict, out: _Out) -> dict[tuple[int, int], float]:
    """返回已命中的列对 → 偏移量（供 L3 去重）。"""
    found: dict[tuple[int, int], float] = {}
    min_n = int(cfg["min_n_relation"])
    for a, b in _pair_groups(sh, cfg):
        rows, A, B = _aligned(a, b)
        n = len(rows)
        if n < min_n:
            continue
        if len(set(A.tolist())) < 4 or len(set(B.tolist())) < 4:
            continue
        d = B - A
        c = float(np.median(d))
        tol = max(a.tol, b.tol)
        if not bool(np.all(np.abs(d - c) <= tol)):
            continue
        found[(a.idx, b.idx)] = c
        cells = f"{_rng_str(a.letter, rows[0], rows[-1])} ↔ {_rng_str(b.letter, rows[0], rows[-1])}"
        derived = _has_kw(a.name, cfg["derived_headers"]) or _has_kw(b.name, cfg["derived_headers"])
        if abs(c) <= tol:
            out.add("col_duplicate", "强证据", cells,
                    f"列 {a.letter}（{a.name}）与列 {b.letter}（{b.name}）逐行完全相同"
                    f"（{n}/{n} 行）——两列独立测量不应逐位一致",
                    dict(n=n, tol=tol, offset=0.0))
        else:
            lvl = "info" if derived else "强证据"
            note = ("；两列均无表头，按同表块数值列比较（量纲未知）"
                    if a.gsrc == "block" else "")
            out.add("col_offset", lvl, cells,
                    f"列 {b.letter}（{b.name}）= 列 {a.letter}（{a.name}）{c:+.6g}，"
                    f"逐行精确成立（{n}/{n} 行，容差 {tol:g}）"
                    + ("；表头含校正/换算/空白/差值类词，按正常偏移记录" if derived else
                       "——实测数据出现恒定偏移属人为痕迹") + note,
                    dict(n=n, offset=round(c, 10), tol=tol,
                         header_a=a.name, header_b=b.name))
    # 行对行整行平移
    min_cols = int(cfg["min_row_cols"])
    tol_by_idx = {col.idx: col.tol for col in sh.cols}
    rows_sorted = sorted(sh.row_num)
    for r1, r2 in zip(rows_sorted, rows_sorted[1:]):
        if r2 != r1 + 1:
            continue
        d1 = dict(sh.row_num[r1])
        d2 = dict(sh.row_num[r2])
        common = sorted(set(d1) & set(d2))
        if len(common) < min_cols:
            continue
        diffs = np.array([d2[c] - d1[c] for c in common], dtype=float)
        c = float(np.median(diffs))
        tol = max([tol_by_idx.get(i, 1e-9) for i in common] + [1e-9])
        if not bool(np.all(np.abs(diffs - c) <= tol)):
            continue
        cells = f"{_col_letter(common[0])}{r1}:{_col_letter(common[-1])}{r2}"
        if abs(c) <= tol:
            out.add("row_duplicate", "中置信", cells,
                    f"第 {r2} 行与第 {r1} 行在 {len(common)} 列上完全相同——"
                    f"可能是技术重复或复制粘贴",
                    dict(n=len(common), offset=0.0, tol=tol))
        else:
            out.add("row_offset", "中置信", cells,
                    f"第 {r2} 行 = 第 {r1} 行 {c:+.6g}（{len(common)} 列同一偏移，容差 {tol:g}）"
                    f"——整行平移属人为痕迹",
                    dict(n=len(common), offset=round(c, 10), tol=tol))
    return found


# ---------------------------------------------------------------- L3 序列/后缀层

def _runs_of(flags: list[bool]) -> list[tuple[int, int]]:
    out, s = [], None
    for i, f in enumerate(flags):
        if f and s is None:
            s = i
        if (not f) and s is not None:
            out.append((s, i - 1))
            s = None
    if s is not None:
        out.append((s, len(flags) - 1))
    return out


def _drift_runs(vals: list[float], tol: float, min_n: int):
    """返回 [(起始值下标, 结束值下标, 步长)]：相邻差恒定（链式判等）的极长连续段。

    链式：d[i+1]≈d[i] 连续成立才算一段（不是全列都等于第一个差），
    这样一段漂移之后步长变了也能各自检出。
    """
    if len(vals) < min_n:
        return []
    d = np.diff(np.asarray(vals, dtype=float))
    if len(d) < 2:
        return []
    eq = (np.abs(np.diff(d)) <= tol).tolist()
    res = []
    for s, e in _runs_of(eq):
        n_vals = (e - s + 1) + 2          # 涉及 d[s..e+1] 共 e-s+2 个差
        if n_vals >= min_n:
            res.append((s, s + n_vals - 1, float(d[s])))
    return res


def _is_round_step(step: float, dec: int | None = None) -> bool:
    """步长是否是"人类常用的整数"（1 / 2 / 2.5 / 5 × 10^k）。

    注意不能按"是不是显示最小单位的整数倍"判——固定小数位的数据，步长天然就是
    最小单位的整数倍（0.37 也是 0.01 的 37 倍），那样会把所有等差序列都降级。
    """
    a = abs(float(step))
    if a <= 0:
        return True
    e = math.floor(math.log10(a))
    m = a / (10.0 ** e)
    return any(abs(m - nice) <= 1e-6 * max(1.0, m) for nice in (1.0, 2.0, 2.5, 5.0))


def _suffix_of(v: float, dec: int | None, k: int, use_frac: bool):
    if use_frac:
        if dec is None or dec < k:
            return None
        s = format(_quant(v, dec), "f")
        frac = s.split(".", 1)[1] if "." in s else ""
        return frac.ljust(dec, "0")[-k:]
    iv = abs(int(round(v)))
    return str(iv)[-k:] if iv >= 10 ** (k - 1) else None


def _frac_str(v: float, k: int) -> str:
    """小数点后 k 位（四舍五入后），不足补零。"""
    s = format(_quant(v, k), "f")
    frac = s.split(".", 1)[1] if "." in s else ""
    return frac.ljust(k, "0")[:k]


def _l3_sequence(sh: Sheet, cfg: dict, out: _Out, offsets: dict) -> None:
    min_n = int(cfg["min_n_drift"])
    k = int(cfg["suffix_k"])
    min_run = int(cfg["suffix_min_run"])
    over = float(cfg["suffix_over_baseline"])
    for col in sh.cols:
        if col.kind != "numeric":
            continue
        cv = col.cvals
        if len(cv) < min_n:
            continue
        rows = [r for r, _, _ in cv]
        vals = [v for _, v, _ in cv]
        grad = _has_kw(col.name, cfg["gradient_headers"])
        # 3.1 等差漂移
        for s, e, step in _drift_runs(vals, col.tol, min_n):
            if abs(step) <= col.tol:
                continue
            lvl = "info" if grad else ("弱线索" if _is_round_step(step, col.dec) else "中置信")
            out.add("arith_drift", lvl, _rng_str(col.letter, rows[s], rows[e]),
                    f"{col.letter} 列（{col.name or '无表头'}）{rows[s]}–{rows[e]} 行为等差序列，"
                    f"步长 {step:+.6g}，连续 {e - s + 1} 格"
                    + ("；表头含时间/浓度/梯度类词，可能是设计梯度" if grad else ""),
                    dict(n=e - s + 1, step=round(step, 10), tol=col.tol))
        # 3.2 近等差
        if len(vals) >= 6:
            L = 5
            y = np.lib.stride_tricks.sliding_window_view(np.asarray(vals, dtype=float), L)
            x = np.arange(L, dtype=float)
            xm, ym = x.mean(), y.mean(axis=1, keepdims=True)
            sxx = float(((x - xm) ** 2).sum())
            sxy = ((x - xm) * (y - ym)).sum(axis=1)
            slope = sxy / sxx
            inter = ym[:, 0] - slope * xm
            pred = slope[:, None] * x[None, :] + inter[:, None]
            resid = np.abs(y - pred).max(axis=1)
            sst = ((y - ym) ** 2).sum(axis=1)
            ssr = ((y - pred) ** 2).sum(axis=1)
            r2 = np.where(sst > 0, 1.0 - ssr / np.maximum(sst, 1e-300), 0.0)
            ok = (r2 >= float(cfg["arith_r2"])) & (resid <= 2 * col.tol)
            exact = set()
            for s, e, _ in _drift_runs(vals, col.tol, min_n):
                exact.update(range(s, e))
            for s, e in _runs_of(ok.tolist()):
                if e - s + 1 < 2:          # 至少两个重叠窗口（≥6 个值）
                    continue
                if all(i in exact for i in range(s, e + L - 1)):
                    continue                # 已被等差漂移覆盖
                i0, i1 = s, e + L - 1
                out.add("near_arith", "弱线索", _rng_str(col.letter, rows[i0], rows[i1]),
                        f"{col.letter} 列（{col.name or '无表头'}）{rows[i0]}–{rows[i1]} 行"
                        f"高度线性（R²≥{float(cfg['arith_r2']):g}，最大残差 ≤{2 * col.tol:g}）"
                        f"——像「基准 + 固定步长 + 小噪声」",
                        dict(n=i1 - i0 + 1, r2=round(float(r2[s]), 6),
                             max_resid=round(float(resid[s]), 10)))
        # 3.3 / 3.4 同后缀
        if len(vals) >= 8 and not (col.frac_gcd >= 5 and col.frac_distinct >= 2):
            use_frac = col.dec is not None and col.dec >= k
            if use_frac:
                space = 10.0 ** k
            else:
                ints = [abs(int(round(v))) for v in vals]
                span = max(ints) - min(ints) + 1
                if span < 2 * 10 ** (k - 1):
                    continue        # 值域太窄：末 k 位≈数值本身，碰撞无信息
                space = float(min(10 ** k, span))
            sufs = [_suffix_of(v, col.dec, k, use_frac) for v in vals]
            pairs = [(i, i + 1) for i in range(len(vals) - 1)
                     if sufs[i] is not None and sufs[i] == sufs[i + 1]
                     and abs(vals[i + 1] - vals[i]) > col.tol]
            if pairs:
                # 基线 = 后缀空间内均匀随机时的期望碰撞对数（空间大小：小数后缀 10^k，
                # 整数后缀取 min(10^k, 实际整数跨度)）。
                # 不能用该列的经验分布：后缀几乎恒定时经验基线≈1，"超基线 N 倍"永远不过。
                expected = max(1e-9, (len(vals) - 1) / space)
                if len(pairs) >= 3 and len(pairs) >= over * expected:
                    flags = [False] * (len(vals) - 1)
                    for i, _ in pairs:
                        flags[i] = True
                    for s, e in _runs_of(flags):
                        if e - s + 2 < min_run:
                            continue
                        i0, i1 = s, e + 1
                        steps = [vals[i + 1] - vals[i] for i in range(i0, i1)]
                        int_step = all(abs(st - round(st)) <= col.tol and abs(round(st)) > 0
                                       for st in steps)
                        if not int_step and not use_frac:
                            continue    # 整数后缀只报"同后缀+整步"：纯碰撞在趋势数据里
                                        # 很常见（相邻值本就接近），单报没有信息量
                        lvl = "强证据" if int_step else "中置信"
                        out.add("suffix_step_shift" if int_step else "suffix_match", lvl,
                                _rng_str(col.letter, rows[i0], rows[i1]),
                                f"{col.letter} 列（{col.name or '无表头'}）{rows[i0]}–{rows[i1]} 行"
                                f"小数/末位后缀同为「{sufs[i0]}」，连续 {i1 - i0 + 1} 格"
                                + (f"，且相邻差均为整数（步长 {round(steps[0]):+g}）——"
                                   f"同基数整步平移" if int_step else ""),
                                dict(n=i1 - i0 + 1, suffix=sufs[i0],
                                     step=round(steps[0], 10) if int_step else None,
                                     observed_pairs=len(pairs),
                                     expected_pairs=round(expected, 3),
                                     suffix_space=space))
    # 3.5 跨列小数尾数一致
    fk = int(cfg["frac_digits"])
    ratio_min = float(cfg["frac_match_ratio"])
    for a, b in _pair_groups(sh, cfg):
        if (a.idx, b.idx) in offsets and abs(offsets[(a.idx, b.idx)] -
                                             round(offsets[(a.idx, b.idx)])) <= max(a.tol, b.tol):
            continue                                   # 整数偏移已被 L2 覆盖
        rows, A, B = _aligned(a, b)
        n = len(rows)
        if n < int(cfg["min_n_relation"]):
            continue
        ca = [_frac_str(v, fk) for v in A.tolist()]
        cb = [_frac_str(v, fk) for v in B.tolist()]
        if len(set(ca)) < 5 or len(set(cb)) < 5:
            continue
        ratio = sum(1 for x, y in zip(ca, cb) if x == y) / n
        if ratio < ratio_min:
            continue
        pa = {x: ca.count(x) / n for x in set(ca)}
        pb = {x: cb.count(x) / n for x in set(cb)}
        base = sum(pa.get(x, 0.0) * pb.get(x, 0.0) for x in set(pa) | set(pb))
        if base > ratio / 2:
            continue
        derived = _has_kw(a.name, cfg["derived_headers"]) or _has_kw(b.name, cfg["derived_headers"])
        lvl = "info" if derived else ("强证据" if (ratio >= 0.95 and base < 0.05) else "中置信")
        cells = f"{_rng_str(a.letter, rows[0], rows[-1])} ↔ {_rng_str(b.letter, rows[0], rows[-1])}"
        out.add("col_frac_match", lvl, cells,
                f"列 {a.letter}（{a.name or '无表头'}）与列 {b.letter}（{b.name or '无表头'}）"
                f"小数点后 {fk} 位在 {ratio:.0%} 的行上完全一致（{n} 行，随机基线 {base:.1%}）"
                f"——两列独立测量不应尾数雷同"
                + ("；两列均无表头，按同表块数值列比较（量纲未知）" if a.gsrc == "block" else ""),
                dict(n=n, ratio=round(ratio, 4), baseline=round(base, 4),
                     header_a=a.name, header_b=b.name))


# ---------------------------------------------------------------- L4 分布/精度层

def _l4_dist(sh: Sheet, cfg: dict, out: _Out) -> None:
    min_stats = int(cfg["min_n_stats"])
    # 4.1 末位数字集中（先算全部列，再 BH 校正 + 跨组对比）
    tests = []
    for col in sh.cols:
        if col.kind != "numeric":
            continue
        src = col.cvals if len(col.cvals) >= min_stats else None   # 公式格不参与统计判定
        if src is None:
            continue
        if col.grid_coarse:
            continue                                   # 网格取整（如 0.05）→ 0/5 偏好正常
        dec = col.dec if col.dec is not None else (col.stored_dec if col.stored_uniform else None)
        if dec is None or dec > 12:
            continue                                   # 精度未知且不统一 → 末位无定义
        digits = []
        for _, v, _ in src:
            s = format(_quant(v, max(0, int(dec))), "f")
            digits.append(int(s[-1]))
        if len(digits) < min_stats:
            continue
        cnt = [digits.count(d) for d in range(10)]
        n = len(digits)
        exp = n / 10.0
        chi2 = sum((o - exp) ** 2 / exp for o in cnt)
        tests.append(dict(col=col, cnt=cnt, n=n, chi2=chi2,
                          p=_chi2_sf(chi2, 9), dec=int(dec),
                          digits=len([c for c in cnt if c])))
    if tests:
        adj = _bh_adjust([t["p"] for t in tests])
        for t, padj in zip(tests, adj):
            t["padj"] = padj
        # 跨组对比：全表普遍 0/5 偏好 = 记录习惯
        pref = [t for t in tests if (t["cnt"][0] + t["cnt"][5]) / t["n"] >= 0.4]
        habit = len(tests) >= 3 and len(pref) >= 0.6 * len(tests)
        for t in tests:
            col = t["col"]
            peak = max(range(10), key=lambda d: t["cnt"][d])
            share = t["cnt"][peak] / t["n"]
            only05 = t["digits"] <= 2 and set(
                d for d in range(10) if t["cnt"][d]) <= {0, 5}
            trig = (t["padj"] < float(cfg["digit_p"])
                    and share >= float(cfg["digit_peak_ratio"]) * 0.1
                    and t["digits"] <= 6) or only05
            if not trig:
                continue
            lvl = "info" if habit else "弱线索"
            quant = ("；小数部分只有 %d 种取值且落在粗格点上（可能是 0.05/0.1 量化，"
                     "也可能是末位被固定）" % col.frac_distinct
                     if col.frac_gcd >= 5 else "")
            out.add("digit_preference", lvl, _rng_str(col.letter, col.cells[0][0], col.cells[-1][0]),
                    f"{col.letter} 列（{col.name or '无表头'}）末位数字集中在 {peak}"
                    f"（占比 {share:.0%}，期望 10%），只出现 {t['digits']} 种数字，"
                    f"BH 校正后 p={t['padj']:.2g}"
                    + ("；全表普遍偏好 0/5，属记录习惯" if habit else
                       "——人工读数也偏好 0/5，需结合精度与物理常识判断") + quant,
                    dict(n=t["n"], hist=t["cnt"], peak=peak, share=round(share, 4),
                         p=round(t["p"], 10), p_adj=round(t["padj"], 10),
                         grid=col.grid, decimals=t["dec"],
                         frac_gcd=col.frac_gcd, frac_distinct=col.frac_distinct))
    # 4.2 末位过度均匀 + 4.5 随机弱指纹
    for col in sh.cols:
        if col.kind != "numeric":
            continue
        src = col.cvals if len(col.cvals) >= min_stats else None
        if src is None:
            continue
        vals = [v for _, v, _ in src]
        n = len(vals)
        long_dec = sum(1 for v in vals if _stored_decimals(v) >= 6) / n
        few_rep = len({round(v, 9) for v in vals}) / n
        ind = []
        if long_dec >= 0.8 and few_rep >= 0.95:
            ind.append("长小数且几乎无重复值")
        if all(abs(v - round(v)) <= 1e-9 for v in vals):
            lo, hi = min(vals), max(vals)
            if lo == round(lo) and hi == round(hi) and \
                    abs((hi - lo + 1) - len({round(v, 9) for v in vals})) <= 1e-9:
                ind.append(f"值域贴整边界且铺满（{lo:g}–{hi:g}）")
        if n >= min_stats:
            a = np.asarray(vals, dtype=float)
            if a.std() > 0:
                r = float(np.corrcoef(a[:-1], a[1:])[0, 1])
                if abs(r) < 0.1:
                    ind.append("相邻自相关≈0")
        dec = col.dec if col.dec is not None else (col.stored_dec if col.stored_uniform else None)
        if dec is not None and dec <= 12:
            digits = [int(format(_quant(v, max(0, int(dec))), "f")[-1]) for v in vals]
            cnt = [digits.count(d) for d in range(10)]
            exp = n / 10.0
            chi2 = sum((o - exp) ** 2 / exp for o in cnt)
            if _chi2_sf(chi2, 9) > 0.99 and long_dec >= 0.8:
                ind.append("末位分布过于均匀")
        if len(ind) >= 2:
            out.add("rng_fingerprint", "弱线索",
                    _rng_str(col.letter, col.cells[0][0], col.cells[-1][0]),
                    f"{col.letter} 列（{col.name or '无表头'}）同时出现 {len(ind)} 项随机数弱指纹："
                    + "、".join(ind) + "——仪器读数/均匀设计也会像随机数，需结合公式层判断",
                    dict(n=n, indicators=ind, long_decimal_share=round(long_dec, 4),
                         unique_share=round(few_rep, 4)))
    # 4.3 精度画像
    for col in sh.cols:
        if col.kind != "numeric" or col.n < 5:
            continue
        decs = [c.dec for _, _, c in col.vals if c.dec is not None]
        if not decs:
            continue
        modal = max(set(decs), key=decs.count)
        share = decs.count(modal) / len(decs)
        hist: dict[int, int] = {}
        for d in decs:
            hist[d] = hist.get(d, 0) + 1
        skip = _has_kw(col.name, ("均值", "平均", "比率", "比例", "百分", "mean", "ratio", "percent"))
        if share < float(cfg["precision_modal_share"]):
            odd = [d for d in decs if d != modal]      # 忽长忽短：多一位少一位都算
            if odd and not skip:
                lvl = "中置信" if len(odd) >= 3 else "弱线索"
                if col.formula_share > 0.5:
                    lvl = "info"
                out.add("precision_inconsistent", lvl,
                        _rng_str(col.letter, col.cells[0][0], col.cells[-1][0]),
                        f"{col.letter} 列（{col.name or '无表头'}）小数位不统一：众数 {modal} 位"
                        f"（占 {share:.0%}），另有 {len(odd)} 格为 {min(odd)}–{max(odd)} 位"
                        f"（精度忽长忽短）"
                        + ("；公式列，按计算输出记录" if col.formula_share > 0.5 else
                           "——可能手工贴入或改动"),
                        dict(n=len(decs), modal=modal, modal_share=round(share, 4),
                             hist={str(k): v for k, v in sorted(hist.items())}))
        if col.dec is not None and not skip:
            bad = sum(1 for _, v, _ in col.vals
                      if _stored_decimals(v) >= col.dec + 4)
            if bad >= 0.5 * col.n:
                out.add("precision_unrounded", "弱线索",
                        _rng_str(col.letter, col.cells[0][0], col.cells[-1][0]),
                        f"{col.letter} 列（{col.name or '无表头'}）显示 {col.dec} 位小数，"
                        f"但 {bad}/{col.n} 格底层值有 ≥{col.dec + 4} 位小数——计算输出未舍入，"
                        f"不像实测记录",
                        dict(n=col.n, display=col.dec, unrounded=bad))
    groups: dict[str, list[Col]] = {}
    for col in sh.cols:
        if col.kind == "numeric" and col.group and col.dec is not None and col.n >= 5:
            groups.setdefault(col.group, []).append(col)
    for g, cols in sorted(groups.items()):
        if len(cols) < 2:
            continue
        modals = {c.dec for c in cols}
        if len(modals) < 2:
            continue
        desc = "、".join(f"{c.letter}（{c.name or '无表头'}）{c.dec} 位×{c.n}" for c in cols)
        src = cols[0].gsrc
        what = (f"同单位「{cols[0].unit}」各列" if src == "unit" else
                (f"同指标「{cols[0].name}」各列" if src == "name" else "同表块各数值列"))
        out.add("precision_group_mismatch", "中置信",
                "、".join(c.letter for c in cols),
                f"{what}小数位不一致：{desc}——同量纲数据应有统一测量精度",
                dict(n=sum(c.n for c in cols), group_source=src,
                     cols=[dict(col=c.letter, decimals=c.dec, n=c.n) for c in cols]))
    # 4.4 物理常识精度
    for col in sh.cols:
        if col.kind != "numeric" or col.dec is None or col.n < 5:
            continue
        label = f"{col.name or ''} {col.unit or ''}"
        for rule in cfg["plausibility_rules"]:
            try:
                cond, lim = str(rule).rsplit("=", 1)
                limit = int(lim)
            except ValueError:
                continue
            ok = True
            for grp in cond.split("&"):
                if not any(k.strip() and k.strip().lower() in label.lower()
                           for k in grp.split("|")):
                    ok = False
                    break
            if not ok or col.dec <= limit:
                continue
            decs = [c.dec for _, _, c in col.vals if c.dec is not None]
            modal = max(set(decs), key=decs.count)
            share = decs.count(modal) / len(decs)
            if share < 0.9:
                continue
            out.add("precision_implausible", "强证据",
                    _rng_str(col.letter, col.cells[0][0], col.cells[-1][0]),
                    f"{col.letter} 列（{col.name or '无表头'}）{decs.count(modal)}/{len(decs)} 个值"
                    f"统一保留 {modal} 位小数，超出规则上限 {limit} 位（规则：{rule}）"
                    f"——测量精度超出常识，需人工核实（不同实验规程/仪器可能例外）",
                    dict(n=len(decs), rule=str(rule), modal_decimals=modal,
                         modal_share=round(share, 4), limit=limit))
            break


# ---------------------------------------------------------------- L5 结构/元数据层

def _l5_reuse(all_cols: list[tuple[str, Col]], cfg: dict, out: _Out,
              skip_pairs: set[tuple[int, int]] | None = None) -> None:
    """跨列/跨 sheet 的重复序列与同种子复用。

    skip_pairs：同表内已被 L2（完全重复/常量偏移）覆盖的列对，避免重复报告。
    """
    skip_pairs = skip_pairs or set()
    L = 5
    min_n = max(8, int(cfg["min_n_drift"]) * 2)
    groups: dict[str, list[tuple[str, Col]]] = {}
    for sname, col in all_cols:
        if col.kind != "numeric" or not col.group or len(col.cvals) < min_n:
            continue
        vals = [v for _, v, _ in col.cvals]
        if len({round(v, 9) for v in vals}) < 4:
            continue
        groups.setdefault(col.group, []).append((sname, col))
    for g, items in sorted(groups.items()):
        if len(items) < 2 or len(items) > int(cfg["max_group_cols"]):
            continue
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                (sa, a), (sb, b) = items[i], items[j]
                if sa == sb and (min(a.idx, b.idx), max(a.idx, b.idx)) in skip_pairs:
                    continue          # 已被 L2 的完全重复/常量偏移覆盖
                va = [v for _, v, _ in a.cvals]
                vb = [v for _, v, _ in b.cvals]
                tag = f"{sa}!{a.letter} ↔ {sb}!{b.letter}"
                cross = sa != sb
                if sorted(round(v, 9) for v in va) == sorted(round(v, 9) for v in vb):
                    lvl = "info" if cross else "中置信"
                    out.add("seq_reuse", lvl, tag,
                            f"「{a.name}」两列（{tag}）排序后取值集合完全相同（{len(va)} 个值）"
                            + ("——跨表同名列，多为同一数据复制到别表绘图，按事实记录"
                               if cross else "——像同一批随机数被复制或同种子重生成"),
                            dict(n=len(va), kind="same_value_set", cross_sheet=cross))
                    continue
                ha: dict[tuple, int] = {}
                for p in range(len(va) - L + 1):
                    key = tuple(round(v, 6) for v in va[p:p + L])
                    ha[key] = ha.get(key, 0) + 1
                hb: dict[tuple, int] = {}
                for p in range(len(vb) - L + 1):
                    key = tuple(round(v, 6) for v in vb[p:p + L])
                    hb[key] = hb.get(key, 0) + 1
                common = sorted(set(ha) & set(hb))
                if not common:
                    continue
                best = max(common, key=lambda k: (ha[k] + hb[k], k))
                out.add("seq_reuse", "info" if cross else "中置信", tag,
                        f"「{a.name}」两列（{tag}）存在长度 {L} 的相同连续子序列"
                        f"（如 {list(best)}，共 {len(common)} 段）"
                        + ("——跨表，多为同一数据复制，按事实记录" if cross
                           else "——像同种子随机序列复用"),
                        dict(n=len(common), kind="common_subsequence", length=L,
                             cross_sheet=cross))


def _l5_meta(meta: dict, sheets: list[Sheet], out: _Out) -> None:
    bits = []
    for k in ("Application", "AppVersion", "creator", "lastModifiedBy", "created",
              "modified", "Company"):
        if meta.get(k):
            bits.append(f"{k}={meta[k]}")
    calc = meta.get("calc") or {}
    if calc:
        bits.append("calcPr=" + ",".join(f"{k}={v}" for k, v in sorted(calc.items())))
    if meta.get("vba_project"):
        bits.append("含 vbaProject.bin（宏工程）")
    hidden = sum(len(s.raw.hidden_rows) for s in sheets)
    hidden_c = sum(len(s.raw.hidden_cols) for s in sheets)
    if hidden or hidden_c:
        bits.append(f"隐藏行 {hidden} / 隐藏列 {hidden_c}")
    nocache = sum(s.n_nocache for s in sheets)
    if nocache:
        bits.append(f"公式格无缓存值 {nocache} 个")
    out.add("workbook_meta", "info", "",
            "工作簿元数据：" + ("；".join(bits) if bits else "无有效元数据")
            + "——仅事实记录，不影响结论（仪器软件/脚本导出/WPS 保存都是常见来源）",
            dict(meta={k: v for k, v in meta.items() if k != "calc"},
                 calc=calc, hidden_rows=hidden, hidden_cols=hidden_c,
                 formula_no_cache=nocache))


# ---------------------------------------------------------------- 编排

def _analyze_sheet(sh: Sheet, cfg: dict, out: _Out) -> tuple[dict, dict]:
    offsets = _l2_offset(sh, cfg, out)
    _l1_formula(sh, cfg, out)
    _l3_sequence(sh, cfg, out, offsets)
    _l4_dist(sh, cfg, out)
    rep = dict(sheet=sh.name,
               blocks=[dict(range=b.range_str(), header_row=b.header_row,
                            rows=len(b.rows),
                            cols=[dict(col=c.letter, header=c.name, kind=c.kind,
                                       n=c.n, decimals=c.dec)
                                  for c in b.cols]) for b in sh.blocks],
               stats=dict(cells=sh.n_cells, numeric=sh.n_numeric,
                          formula=sh.n_formula, formula_no_cache=sh.n_nocache))
    return rep, offsets


def analyze_workbook(path, cfg: dict | None = None) -> dict:
    """单个工作簿 → 证据结构（见 docs/数据核查设计.md §5）。"""
    cfg = resolve_cfg(cfg)
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".csv":
        if not cfg.get("csv"):
            return dict(file=str(p), format="csv", skipped="配置未启用 .csv",
                        sheets=[], findings=[], notes=[])
        raw_sheets, meta, notes = _read_csv(p, cfg)
    elif ext in EXCEL_EXTS:
        try:
            raw_sheets, meta, notes = _read_ooxml(p, cfg)
        except (zipfile.BadZipFile, OSError, ET.ParseError) as e:
            return dict(file=str(p), format=ext.lstrip("."), error=f"{type(e).__name__}: {e}",
                        sheets=[], findings=[], notes=[])
    else:
        return dict(file=str(p), format=ext.lstrip("."), skipped="不支持的格式",
                    sheets=[], findings=[], notes=[])
    sheets = [_build_sheet(r, cfg) for r in raw_sheets]
    out = _Out()
    sheet_reports = []
    dup_pairs: set[tuple[int, int]] = set()
    for sh in sheets:
        sh._calc_mode = str((meta.get("calc") or {}).get("calcMode") or "")
        rep, offsets = _analyze_sheet(sh, cfg, out)
        sheet_reports.append(rep)
        dup_pairs.update((min(i, j), max(i, j)) for i, j in offsets)
    all_cols = [(sh.name, col) for sh in sheets for col in sh.cols]
    _l5_reuse(all_cols, cfg, out, dup_pairs)
    _l5_meta(meta, sheets, out)
    findings = _finalize(out.items, cfg)
    return dict(file=str(p), format=meta.get("format"), meta=meta,
                sheets=sheet_reports, findings=findings, notes=notes)


def analyze_files(paths, cfg: dict | None = None) -> dict:
    """多文件聚合 → results.json 的 excel_checks 段。"""
    cfg = resolve_cfg(cfg)
    files = [analyze_workbook(p, cfg) for p in paths]
    summary = {lv: 0 for lv in LEVELS}
    for f in files:
        for it in f.get("findings", []):
            summary[it["level"]] = summary.get(it["level"], 0) + 1
    return dict(files=files, summary=summary,
                stats=dict(files=len(files),
                           sheets=sum(len(f.get("sheets", [])) for f in files),
                           findings=sum(len(f.get("findings", [])) for f in files)))


def _main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="CopyCatch 数据核查（Excel 数值痕迹检测）")
    ap.add_argument("inputs", nargs="+", help=".xlsx / .xlsm（.csv 需配置启用）")
    ap.add_argument("--json", help="结果写入 JSON 文件")
    ap.add_argument("--config", help="TOML 配置（读 [excel] 节）")
    args = ap.parse_args()
    cfg = None
    if args.config:
        import cc_config as ccc  # noqa: PLC0415
        cfg = ccc.load_config(args.config)["excel"]
    rep = analyze_files(args.inputs, cfg)
    for f in rep["files"]:
        print(f"\n=== {f['file']}  [{f.get('format')}]"
              + (f"  跳过：{f['skipped']}" if f.get("skipped") else "")
              + (f"  错误：{f['error']}" if f.get("error") else ""))
        for it in f.get("findings", []):
            print(f"  [{it['level']}] {it['type']} {it['cells']}")
            print(f"      {it['detail']}")
    print("\n汇总：", json.dumps(rep["summary"], ensure_ascii=False))
    if args.json:
        Path(args.json).write_text(json.dumps(rep, ensure_ascii=False, indent=1),
                                   encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
