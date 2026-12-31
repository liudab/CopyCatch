#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 数据核查测试套件（cc_excel_forensics.py）
==================================================
正样本逐项验证召回；负样本（正常实验表）要求**零强证据、零中置信**。
用原始 OOXML 造样图（公式 + 缓存值 + numFmt + 隐藏行列 + 共享公式都能精确控制），
测试本身可以用 openpyxl，但被测模块不依赖它。

用法：python cc_exceltest.py
"""
from __future__ import annotations

import io
import json
import math
import shutil
import sys
import zipfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cc_excel_forensics as cfe  # noqa: E402

OUT = HERE / "selftest_out" / "exceltest"
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
RNS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_RNS = "http://schemas.openxmlformats.org/package/2006/relationships"

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""),
          flush=True)


def skip(name: str, why: str) -> None:
    print(f"[SKIP] {name}  {why}", flush=True)


# ---------------------------------------------------------------- 造样图

def _cell(ref: str, v=None, f=None, s=None, t=None, shared=None) -> str:
    attrs = f' r="{ref}"'
    if t:
        attrs += f' t="{t}"'
    if s is not None:
        attrs += f' s="{s}"'
    inner = ""
    if shared:
        si, master, rng = shared
        inner += (f'<f t="shared" ref="{rng}" si="{si}">{f}</f>' if master
                  else f'<f t="shared" si="{si}"/>')
    elif f is not None:
        inner += f"<f>{f}</f>"
    if v is not None:
        inner += f"<v>{v}</v>"
    return f"<c{attrs}>{inner}</c>"


def _row(r: int, cells: list[str], hidden: bool = False) -> str:
    h = ' hidden="1"' if hidden else ""
    return f'<row r="{r}"{h}>{"".join(cells)}</row>'


def _sheet_xml(rows: list[str], cols: str = "", dim: str = "A1:A1") -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f'<worksheet xmlns="{NS}" xmlns:r="{RNS}"><dimension ref="{dim}"/>'
            f"<cols>{cols}</cols><sheetData>{''.join(rows)}</sheetData></worksheet>")


# 样式表：0=General 1=0.00 2=0.0 3=日期 4=0 5=0.000
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    f'<styleSheet xmlns="{NS}">'
    f'<numFmts count="2"><numFmt numFmtId="164" formatCode="0.0"/>'
    f'<numFmt numFmtId="165" formatCode="0.000"/></numFmts>'
    '<cellXfs count="6">'
    '<xf numFmtId="0"/><xf numFmtId="2"/><xf numFmtId="164"/>'
    '<xf numFmtId="14"/><xf numFmtId="1"/><xf numFmtId="165"/>'
    "</cellXfs></styleSheet>")


def _make_xlsx(path: Path, sheet_xml: str, *, name: str = "Sheet1",
               sst: list[str] | None = None, calc_pr: str = "",
               app: str = "Microsoft Excel", creator: str = "tester",
               extra_sheets: list[tuple[str, str]] | None = None) -> Path:
    sheets = [(name, sheet_xml)] + list(extra_sheets or [])
    sheet_tags = "".join(
        f'<sheet name="{n}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
        for i, (n, _) in enumerate(sheets))
    rel_tags = "".join(
        f'<Relationship Id="rId{i + 1}" Type="{RNS}/worksheet" '
        f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(sheets)))
    rel_tags += (f'<Relationship Id="rIdS" Type="{RNS}/styles" Target="styles.xml"/>'
                 + (f'<Relationship Id="rIdSS" Type="{RNS}/sharedStrings" '
                    f'Target="sharedStrings.xml"/>' if sst is not None else ""))
    sst_xml = ""
    if sst is not None:
        items = "".join(f"<si><t>{t}</t></si>" for t in sst)
        sst_xml = (f'<?xml version="1.0" encoding="UTF-8"?><sst xmlns="{NS}" '
                   f'count="{len(sst)}" uniqueCount="{len(sst)}">{items}</sst>')
    overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.'
        f'spreadsheetml.worksheet+xml"/>' for i in range(len(sheets)))
    files = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-'
            'package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            + overrides
            + ('<Override PartName="/xl/sharedStrings.xml" ContentType="application/'
               'vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
               if sst is not None else "")
            + "</Types>",
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{PKG_RNS}"><Relationship Id="rId1" '
            f'Type="{RNS}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml":
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<workbook xmlns="{NS}" xmlns:r="{RNS}"><sheets>{sheet_tags}</sheets>'
            f"<calcPr {calc_pr}/></workbook>",
        "xl/_rels/workbook.xml.rels":
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<Relationships xmlns="{PKG_RNS}">{rel_tags}</Relationships>',
        "xl/styles.xml": _STYLES,
        "docProps/app.xml":
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/'
            f'extended-properties"><Application>{app}</Application>'
            "<AppVersion>16.0</AppVersion></Properties>",
        "docProps/core.xml":
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
            'metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:creator>{creator}</dc:creator></cp:coreProperties>",
    }
    if sst is not None:
        files["xl/sharedStrings.xml"] = sst_xml
    for i, (_, xml) in enumerate(sheets):
        files[f"xl/worksheets/sheet{i + 1}.xml"] = xml
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in files.items():
            z.writestr(n, data)
    return path


def _run(path: Path, cfg: dict | None = None) -> dict:
    return cfe.analyze_workbook(path, cfg)


def _fs(rep: dict) -> list[dict]:
    return rep.get("findings", [])


def _types(rep: dict) -> list[str]:
    return sorted(f["type"] for f in _fs(rep))


def _one(rep: dict, typ: str) -> dict | None:
    for f in _fs(rep):
        if f["type"] == typ:
            return f
    return None


def _all(rep: dict, typ: str) -> list[dict]:
    return [f for f in _fs(rep) if f["type"] == typ]


def _levels(rep: dict) -> set[str]:
    return {f["level"] for f in _fs(rep)}


def _num_rows(n: int, col: str, vals, s=None, start: int = 2) -> list[str]:
    return [_cell(f"{col}{start + i}", v=v, s=s) for i, v in enumerate(vals)]


# ---------------------------------------------------------------- A. 读取层

def test_read() -> None:
    rows = [
        _row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1),
                 _cell("C1", t="s", v=2)]),
        _row(2, [_cell("A2", v=1), _cell("B2", v=12.3, s=1), _cell("C2", v=45678, s=3)]),
        _row(3, [_cell("A3", f="A2+1", v=2, shared=("0", True, "A3:A4")),
                 _cell("B3", v=12.4, s=1), _cell("C3", v=45679, s=3)]),
        _row(4, [_cell("A4", f=None, v=3, shared=("0", False, None)),
                 _cell("B4", t="s", v=3), _cell("C4", v=45680, s=3)], hidden=True),
    ]
    p = _make_xlsx(OUT / "read.xlsx", _sheet_xml(
        rows, cols='<col min="1" max="1" hidden="1"/>'),
        sst=["序号", "体重(g)", "日期", "12.34"])
    rep = _run(p)
    check("A1 公式与缓存值都读到", rep["sheets"][0]["stats"]["formula"] == 2
          and rep["sheets"][0]["stats"]["numeric"] == 9,
          json.dumps(rep["sheets"][0]["stats"], ensure_ascii=False))
    check("A2 numFmt → 显示小数位", any(
        c["col"] == "B" and c["decimals"] == 2 for c in rep["sheets"][0]["blocks"][0]["cols"]),
        str([(c["col"], c["decimals"], c["kind"]) for c in rep["sheets"][0]["blocks"][0]["cols"]]))
    check("A3 日期列识别", any(c["col"] == "C" and c["kind"] == "date"
                            for c in rep["sheets"][0]["blocks"][0]["cols"]))
    raw, _, _ = cfe._read_ooxml(p, cfe.resolve_cfg())
    check("A4 共享公式展开（跟随格按相对引用平移）",
          raw[0].cells[(3, 1)].f == "A2+1" and raw[0].cells[(4, 1)].f == "A3+1",
          f"A3={raw[0].cells[(3, 1)].f} A4={raw[0].cells[(4, 1)].f}")
    check("A5 文本数字与缺失值",
          raw[0].cells[(4, 2)].v == 12.34 and raw[0].cells[(4, 2)].dec == 2,
          f"B4 v={raw[0].cells[(4, 2)].v} dec={raw[0].cells[(4, 2)].dec}")
    meta = _one(rep, "workbook_meta")
    check("A6 隐藏行/列与元数据", meta is not None
          and meta["evidence"]["hidden_rows"] == 1 and meta["evidence"]["hidden_cols"] == 1
          and meta["evidence"]["meta"].get("Application") == "Microsoft Excel",
          json.dumps(meta["evidence"] if meta else {}, ensure_ascii=False)[:160])
    # CSV
    csvp = OUT / "read.csv"
    csvp.write_text("体重(g),备注\n21.3,a\n22.1,b\nNA,c\n", encoding="utf-8")
    rep = _run(csvp)
    check("A7 .csv 默认关闭", rep.get("skipped") == "配置未启用 .csv", str(rep.get("skipped")))
    rep = _run(csvp, {"csv": True})
    check("A8 .csv 启用后只跑数值层", rep["sheets"] and not _one(rep, "formula_overview"),
          _types(rep))
    rep = _run(OUT / "nope.txt")
    check("A9 不支持格式 → skipped", rep.get("skipped") == "不支持的格式")


# ---------------------------------------------------------------- B. L1 公式层

def test_formula() -> None:
    rows = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1),
                     _cell("C1", t="s", v=2), _cell("D1", t="s", v=3)])]
    for i in range(5):
        r = 2 + i
        rows.append(_row(r, [
            _cell(f"A{r}", v=round(10.0 + i * 1.37, 2), s=1),
            _cell(f"B{r}", v=round(20.0 + i * 0.71, 2), s=1),
            _cell(f"C{r}", f=f"B{r}+RAND()*0.1", v=round(20.05 + i * 0.71, 3), s=5),
            _cell(f"D{r}", f=f"B{r}+0.3", v=round(20.3 + i * 0.71, 2), s=1),
        ]))
    p = _make_xlsx(OUT / "formula.xlsx", _sheet_xml(rows),
                   sst=["基础值(g)", "测量值(g)", "带扰动(g)", "偏移列(g)"])
    rep = _run(p)
    f = _one(rep, "rand_formula")
    check("B1 随机函数命中 → 强证据 + 扰动模式",
          f is not None and f["level"] == "强证据" and f["evidence"]["perturb"] is True
          and f["evidence"]["formula_sample"].startswith("="),
          json.dumps(f["evidence"] if f else {}, ensure_ascii=False)[:160])
    ov = _one(rep, "formula_overview")
    check("B2 公式套用概览（info，R1C1 归一化）",
          ov is not None and ov["level"] == "info" and ov["evidence"]["templates"] == 2,
          json.dumps(ov["evidence"] if ov else {}, ensure_ascii=False)[:160])
    of = _one(rep, "offset_formula")
    check("B3 偏移公式佐证 → 中置信", of is not None and of["level"] == "中置信"
          and of["evidence"]["offset"] == "+0.3", str(of and of["evidence"]))
    check("B4 volatile 公式不参与缓存比对（不误报不一致）",
          _one(rep, "formula_cache_mismatch") is None, _types(rep))
    # 缓存值被改
    rows2 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i in range(4):
        r = 2 + i
        rows2.append(_row(r, [_cell(f"A{r}", v=1.0 + i, s=1),
                              _cell(f"B{r}", f=f"A{r}*2", v=(2.0 + 2 * i) if i else 99.0,
                                    s=1)]))
    p2 = _make_xlsx(OUT / "mismatch.xlsx", _sheet_xml(rows2), sst=["x(g)", "y(g)"])
    rep2 = _run(p2)
    f = _one(rep2, "formula_cache_mismatch")
    check("B5 公式与缓存值不符 → 强证据", f is not None and f["level"] == "强证据"
          and f["evidence"]["count"] == 1 and "B2" in f["cells"],
          json.dumps(f["evidence"] if f else {}, ensure_ascii=False)[:160])
    p3 = _make_xlsx(OUT / "manual.xlsx", _sheet_xml(rows2), sst=["x(g)", "y(g)"],
                    calc_pr='calcMode="manual"')
    rep3 = _run(p3)
    f = _one(rep3, "formula_cache_mismatch")
    check("B6 手动计算模式 → 降为 info", f is not None and f["level"] == "info")
    # 公式链断点
    rows4 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i in range(8):
        r = 2 + i
        b = _cell(f"B{r}", f=f"A{r}+1", v=2.0 + i, s=1) if i != 4 else \
            _cell(f"B{r}", v=99.0, s=1)
        rows4.append(_row(r, [_cell(f"A{r}", v=1.0 + i, s=1), b]))
    p4 = _make_xlsx(OUT / "chain.xlsx", _sheet_xml(rows4), sst=["x(g)", "y(g)"])
    rep4 = _run(p4)
    f = _one(rep4, "formula_chain_break")
    check("B7 公式链断点 → 弱线索", f is not None and f["level"] == "弱线索"
          and "B6" in f["cells"], str(f and f["cells"]))
    # 合计与明细不符
    rows5 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i in range(4):
        r = 2 + i
        rows5.append(_row(r, [_cell(f"A{r}", v=1.0 + i, s=1),
                              _cell(f"B{r}", v=2.0 + i, s=1)]))
    rows5.append(_row(6, [_cell("A6", t="s", v=2), _cell("B6", f="SUM(B2:B5)", v=999.0)]))
    p5 = _make_xlsx(OUT / "total.xlsx", _sheet_xml(rows5), sst=["x(g)", "y(g)", "合计"])
    rep5 = _run(p5)
    f = _one(rep5, "total_mismatch")
    check("B8 合计与明细不符 → 中置信（按公式自身范围）",
          f is not None and f["level"] == "中置信" and "B6" in f["cells"],
          str(f and f["cells"]))
    # 无缓存值
    rows6 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i in range(3):
        rows6.append(_row(2 + i, [_cell(f"A{2 + i}", f=f"A{1 + i}+1")]))
    p6 = _make_xlsx(OUT / "nocache.xlsx", _sheet_xml(rows6), sst=["x(g)"])
    rep6 = _run(p6)
    f = _one(rep6, "formula_no_cache")
    check("B9 公式无缓存值 → info 且不误报不一致",
          f is not None and f["evidence"]["count"] == 3
          and _one(rep6, "formula_cache_mismatch") is None, _types(rep6))


# ---------------------------------------------------------------- C. L2 偏移层

def test_offset() -> None:
    base = [round(10.0 + i * 1.37, 2) for i in range(12)]
    rows = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1),
                     _cell("C1", t="s", v=2), _cell("D1", t="s", v=3),
                     _cell("E1", t="s", v=4)])]
    for i, v in enumerate(base):
        r = 2 + i
        rows.append(_row(r, [
            _cell(f"A{r}", v=v, s=1),
            _cell(f"B{r}", v=round(v + 0.3, 2), s=1),
            _cell(f"C{r}", v=v, s=1),                       # 完全重复列
            _cell(f"D{r}", v=round(float(np.random.default_rng(100 + i).uniform(5, 95)), 2),
                  s=1),                                        # 无关列（真随机）
            _cell(f"E{r}", v=round(v + 0.3, 2), s=1),        # 与 B 同值
        ]))
    p = _make_xlsx(OUT / "offset.xlsx", _sheet_xml(rows),
                   sst=["对照组(g)", "处理组(g)", "重复列(g)", "无关列(g)", "校正后(g)"])
    rep = _run(p)
    f = _one(rep, "col_offset")
    check("C1 列对列常量偏移 → 强证据（跨表头名同单位）",
          f is not None and f["level"] == "强证据" and abs(f["evidence"]["offset"] - 0.3) < 1e-9
          and f["evidence"]["n"] == 12, json.dumps(f["evidence"] if f else {}, ensure_ascii=False))
    dup = _one(rep, "col_duplicate")
    check("C2 完全重复列 → 强证据", dup is not None and dup["level"] == "强证据")
    info_off = [x for x in _all(rep, "col_offset") if x["level"] == "info"]
    check("C3 表头含校正类词 → 降为 info", bool(info_off),
          str([x["cells"] for x in info_off]))
    check("C4 无关列不误报", not any("无关列" in (x["detail"] or "") for x in _fs(rep)))
    # 行对行整行平移
    rows2 = [_row(1, [_cell(f"{c}1", t="s", v=i) for i, c in enumerate("ABCDE")])]
    for i in range(6):
        r = 2 + i
        rows2.append(_row(r, [_cell(f"{c}{r}", v=round(10.0 * (j + 1) + i * 0.5, 2), s=1)
                              for j, c in enumerate("ABCDE")]))
    p2 = _make_xlsx(OUT / "rowoffset.xlsx", _sheet_xml(rows2),
                    sst=["a(g)", "b(g)", "c(g)", "d(g)", "e(g)"])
    rep2 = _run(p2)
    f = _one(rep2, "row_offset")
    check("C5 行对行整行平移 → 中置信（5 列同一偏移）",
          f is not None and f["level"] == "中置信" and f["evidence"]["n"] == 5
          and abs(f["evidence"]["offset"] - 0.5) < 1e-9,
          json.dumps(f["evidence"] if f else {}, ensure_ascii=False))
    # 公式列不参与强判定：偏移藏在公式里 → 只报偏移公式（中置信），不给常量偏移强证据
    rows3 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i, v in enumerate(base[:8]):
        r = 2 + i
        rows3.append(_row(r, [_cell(f"A{r}", v=v, s=1),
                              _cell(f"B{r}", f=f"A{r}+0.3", v=round(v + 0.3, 2), s=1)]))
    p3 = _make_xlsx(OUT / "formula_offset.xlsx", _sheet_xml(rows3), sst=["x(g)", "y(g)"])
    rep3 = _run(p3)
    check("C6 公式列不参与常量偏移强判定",
          _one(rep3, "col_offset") is None and _one(rep3, "offset_formula") is not None,
          _types(rep3))


# ---------------------------------------------------------------- D. L3 序列层

def test_sequence() -> None:
    drift = [round(3.10 + i * 0.37, 2) for i in range(10)]
    rows = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1),
                     _cell("C1", t="s", v=2), _cell("D1", t="s", v=3)])]
    for i in range(10):
        r = 2 + i
        rows.append(_row(r, [
            _cell(f"A{r}", v=drift[i], s=1),
            _cell(f"B{r}", v=round(1.0 + i, 2), s=1),        # 整数步长 → 弱
            _cell(f"C{r}", v=round(12.34 + i * 3, 2), s=1),   # 同后缀 + 整步
            _cell(f"D{r}", v=round(5.0 + 0.1 * i + (0.001 if i % 2 else 0.0), 3),
                  s=5),                                          # 近等差（步长 0.1 + 交替 ±0.001）
        ]))
    p = _make_xlsx(OUT / "seq.xlsx", _sheet_xml(rows),
                   sst=["漂移(g)", "序号", "后缀(g)", "近等差(g)"])
    rep = _run(p)
    f = [x for x in _all(rep, "arith_drift") if "漂移" in (x["detail"] or "")]
    check("D1 非 round 步长等差漂移 → 中置信",
          bool(f) and f[0]["level"] == "中置信" and abs(f[0]["evidence"]["step"] - 0.37) < 1e-9,
          str(f[0]["evidence"] if f else None))
    check("D2 序号列被系统性排除（不报漂移）",
          not [x for x in _all(rep, "arith_drift") if "序号" in (x["detail"] or "")],
          str([x["detail"][:40] for x in _all(rep, "arith_drift")]))
    f3 = _one(rep, "suffix_step_shift")
    check("D3 同后缀 + 整步漂移 → 强证据",
          f3 is not None and f3["level"] == "强证据" and f3["evidence"]["suffix"] == "34",
          json.dumps(f3["evidence"] if f3 else {}, ensure_ascii=False))
    check("D4 近等差 → 弱线索", _one(rep, "near_arith") is not None
          and _one(rep, "near_arith")["level"] == "弱线索")
    # 跨列小数尾数一致（整数部分不同、差非常数）
    a = [round(11.0 + i * 2.3, 2) for i in range(12)]
    b = [round(math.floor(v * 2.7) + (v - math.floor(v)), 2) for v in a]  # 尾数同、整数异
    rows2 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i in range(12):
        r = 2 + i
        rows2.append(_row(r, [_cell(f"A{r}", v=a[i], s=1), _cell(f"B{r}", v=b[i], s=1)]))
    p2 = _make_xlsx(OUT / "frac.xlsx", _sheet_xml(rows2), sst=["甲(g)", "乙(g)"])
    rep2 = _run(p2)
    f = _one(rep2, "col_frac_match")
    check("D5 跨列小数尾数一致 → 中/强证据",
          f is not None and f["level"] in ("中置信", "强证据")
          and f["evidence"]["ratio"] >= 0.8,
          json.dumps(f["evidence"] if f else {}, ensure_ascii=False))
    check("D6 与常量偏移去重（整数偏移不再重复报尾数一致）",
          _one(rep2, "col_offset") is None or _one(rep2, "col_frac_match") is not None)
    # 设计梯度降级
    rows3 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i in range(8):
        rows3.append(_row(2 + i, [_cell(f"A{2 + i}", v=round(0.5 * (i + 1), 2), s=1)]))
    p3 = _make_xlsx(OUT / "gradient.xlsx", _sheet_xml(rows3), sst=["浓度(mM)"])
    rep3 = _run(p3)
    f = _one(rep3, "arith_drift")
    check("D7 设计梯度表头 → 降为 info", f is not None and f["level"] == "info")


# ---------------------------------------------------------------- E. L4 分布/精度层

def test_dist() -> None:
    rng = np.random.default_rng(7)
    # 末位全 5
    vals = [round(float(rng.integers(100, 999)) + 0.05 * int(rng.integers(1, 20)), 2) for _ in range(40)]
    vals = [round(math.floor(v) + 0.05 * 1, 2) for v in vals]           # 末位恒为 5
    vals = [round(v + 0.5 * 0, 2) for v in vals]
    vals = [float(f"{int(v)}.{'05' if i % 2 else '55'}") for i, v in enumerate(vals)]
    rows = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i, v in enumerate(vals):
        r = 2 + i
        rows.append(_row(r, [_cell(f"A{r}", v=v, s=1),
                             _cell(f"B{r}", v=round(float(rng.uniform(10, 20)), 2), s=1)]))
    p = _make_xlsx(OUT / "digit.xlsx", _sheet_xml(rows), sst=["末位(g)", "对照(g)"])
    rep = _run(p)
    f = _one(rep, "digit_preference")
    check("E1 末位数字集中 → 弱线索（含直方图与 BH 校正 p）",
          f is not None and f["level"] == "弱线索" and f["evidence"]["peak"] == 5
          and f["evidence"]["p_adj"] < 0.001,
          json.dumps(f["evidence"] if f else {}, ensure_ascii=False)[:200])
    # 网格取整（0.05 网格）→ 跳过
    grid_vals = [round(0.05 * int(rng.integers(200, 2000)), 2) for _ in range(40)]
    rows2 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i, v in enumerate(grid_vals):
        rows2.append(_row(2 + i, [_cell(f"A{2 + i}", v=v, s=1)]))
    p2 = _make_xlsx(OUT / "grid.xlsx", _sheet_xml(rows2), sst=["网格(g)"])
    rep2 = _run(p2)
    check("E2 0.05 网格取整 → 不报末位集中（有效分辨率防护）",
          _one(rep2, "digit_preference") is None, _types(rep2))
    # 精度不一致：A 全 2 位；B 全 3 位（组间不一致）；C 多数 2 位夹 3 个 3 位（列内不一致）
    rows3 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1),
                      _cell("C1", t="s", v=2)])]
    for i in range(20):
        r = 2 + i
        a = round(1.0 + i * 0.37, 2)
        b = round(50.0 + i * 1.91, 3)
        c = round(20.0 + i * 0.83, 2) if i % 7 else round(20.0 + i * 0.83, 3)
        rows3.append(_row(r, [_cell(f"A{r}", v=a, s=1), _cell(f"B{r}", v=b, s=5),
                              _cell(f"C{r}", v=c, s=1 if i % 7 else 5)]))
    p3 = _make_xlsx(OUT / "prec.xlsx", _sheet_xml(rows3), sst=["甲(g)", "乙(g)", "丙(g)"])
    rep3 = _run(p3)
    check("E3 列内精度不一致 → 弱/中置信", _one(rep3, "precision_inconsistent") is not None
          and _one(rep3, "precision_inconsistent")["level"] in ("弱线索", "中置信"),
          _types(rep3))
    check("E4 同单位组间精度不一致 → 中置信",
          _one(rep3, "precision_group_mismatch") is not None
          and _one(rep3, "precision_group_mismatch")["level"] == "中置信")
    # 物理常识精度：196 只小鼠体重全部 2 位小数
    rows4 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i in range(196):
        rows4.append(_row(2 + i, [_cell(f"A{2 + i}",
                                        v=round(float(rng.uniform(18, 30)), 2), s=1)]))
    p4 = _make_xlsx(OUT / "mouse.xlsx", _sheet_xml(rows4), sst=["小鼠体重(g)"])
    rep4 = _run(p4)
    f = _one(rep4, "precision_implausible")
    check("E5 物理常识精度（196 只小鼠体重 2 位小数）→ 强证据 + 195/196 证据",
          f is not None and f["level"] == "强证据"
          and f["evidence"]["modal_decimals"] == 2 and f["evidence"]["modal_share"] > 0.9,
          json.dumps(f["evidence"] if f else {}, ensure_ascii=False)[:200])
    # 1 位小数体重 → 不报
    rows5 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i in range(60):
        rows5.append(_row(2 + i, [_cell(f"A{2 + i}", v=round(float(rng.uniform(18, 30)), 1), s=2)]))
    p5 = _make_xlsx(OUT / "mouse_ok.xlsx", _sheet_xml(rows5), sst=["小鼠体重(g)"])
    check("E6 1 位小数体重 → 不误报", _one(_run(p5), "precision_implausible") is None)
    # 随机弱指纹（≥2 项）
    rows6 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i in range(40):
        rows6.append(_row(2 + i, [_cell(f"A{2 + i}", v=round(float(rng.uniform(0, 1)), 12), s=5)]))
    p6 = _make_xlsx(OUT / "rng.xlsx", _sheet_xml(rows6), sst=["随机值"])
    f = _one(_run(p6), "rng_fingerprint")
    check("E7 随机弱指纹（长小数+无重复+自相关≈0）→ 弱线索",
          f is not None and f["level"] == "弱线索" and len(f["evidence"]["indicators"]) >= 2,
          str(f and f["evidence"]["indicators"]))
    # 未舍入
    rows7 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i in range(20):
        rows7.append(_row(2 + i, [_cell(f"A{2 + i}", v=float(rng.uniform(1, 9)), s=1)]))
    p7 = _make_xlsx(OUT / "unrounded.xlsx", _sheet_xml(rows7), sst=["计算值(g)"])
    f = _one(_run(p7), "precision_unrounded")
    check("E8 显示 2 位但底层长小数 → 弱线索", f is not None and f["level"] == "弱线索")


# ---------------------------------------------------------------- F. L5 结构层

def test_structure() -> None:
    seq = [round(3.0 + i * 0.71, 2) for i in range(12)]
    sh1 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i, v in enumerate(seq):
        r = 2 + i
        sh1.append(_row(r, [_cell(f"A{r}", v=v, s=1), _cell(f"B{r}", v=round(v * 2 + 1, 2), s=1)]))
    sh2 = [_row(1, [_cell("A1", t="s", v=0)])]
    for i, v in enumerate(seq):
        sh2.append(_row(2 + i, [_cell(f"A{2 + i}", v=v, s=1)]))
    p = _make_xlsx(OUT / "reuse.xlsx", _sheet_xml(sh1), sst=["指标(g)", "其他(g)"],
                   extra_sheets=[("Sheet2", _sheet_xml(sh2))])
    rep = _run(p)
    reuse = _all(rep, "seq_reuse")
    same = [x for x in reuse if x["evidence"].get("kind") == "same_value_set"]
    check("F1 跨 sheet 同名列取值集合相同 → info（复制到别表）",
          bool(same) and all(x["level"] == "info" for x in same), str([x["cells"] for x in same]))
    check("F2 元数据 → info", _one(rep, "workbook_meta") is not None
          and _one(rep, "workbook_meta")["level"] == "info")
    # 同表内两列同值集合（无偏移关系）→ 中置信
    sh3 = [_row(1, [_cell("A1", t="s", v=0), _cell("B1", t="s", v=1)])]
    for i, v in enumerate(seq):
        r = 2 + i
        sh3.append(_row(r, [_cell(f"A{r}", v=v, s=1), _cell(f"B{r}", v=seq[(i + 5) % 12], s=1)]))
    p3 = _make_xlsx(OUT / "reuse2.xlsx", _sheet_xml(sh3), sst=["甲(g)", "乙(g)"])
    f = _one(_run(p3), "seq_reuse")
    check("F3 同表取值集合相同 → 中置信（且与 L2 去重）",
          f is not None and f["level"] == "中置信", str(f and f["evidence"]))


# ---------------------------------------------------------------- G. 负样本

def test_negatives() -> None:
    """一张正常实验表：时间序列、浓度梯度、合计/差值公式、日期、序号、
    0.1 精度人工读数、计数列、1 位小数体重——要求零强证据、零中置信。"""
    rng = np.random.default_rng(11)
    n = 30
    weights = [round(float(rng.normal(22.0, 2.0)), 1) for _ in range(n)]      # 体重 1 位
    tumors = [round(float(rng.normal(120 + i * 3, 15)), 1) for i in range(n)]  # 肿瘤体积 1 位
    ods = [round(float(rng.normal(0.5, 0.08)), 3) for _ in range(n)]           # OD 3 位
    counts = [int(rng.integers(0, 9)) for _ in range(n)]                       # 计数
    rows = [_row(1, [_cell(f"{c}1", t="s", v=i) for i, c in enumerate("ABCDEFGH")])]
    for i in range(n):
        r = 2 + i
        rows.append(_row(r, [
            _cell(f"A{r}", v=45600 + i, s=3),                # 日期（序列值）
            _cell(f"B{r}", v=i + 1, s=4),                    # 序号
            _cell(f"C{r}", v=round(0.5 * (i + 1), 2), s=1),  # 浓度梯度
            _cell(f"D{r}", v=weights[i], s=2),
            _cell(f"E{r}", v=tumors[i], s=2),
            _cell(f"F{r}", v=ods[i], s=5),
            _cell(f"G{r}", v=counts[i], s=4),
            _cell(f"H{r}", f=f"F{r}-0.05", v=round(ods[i] - 0.05, 3), s=5),  # 空白校正
        ]))
    rows.append(_row(32, [_cell("A32", t="s", v=8), _cell("B32", t="s", v=9),
                          _cell("C32", t="s", v=10), _cell("D32", t="s", v=11),
                          _cell("E32", f="SUM(E2:E31)", v=round(sum(tumors), 1)),
                          _cell("F32", t="s", v=12)]))
    p = _make_xlsx(OUT / "negative.xlsx", _sheet_xml(rows),
                   sst=["日期", "序号", "浓度(mM)", "体重(g)", "肿瘤体积(mm3)",
                        "OD450", "计数", "校正后OD", "合计", "均值", "", ""])
    rep = _run(p)
    strong = [f for f in _fs(rep) if f["level"] == "强证据"]
    mid = [f for f in _fs(rep) if f["level"] == "中置信"]
    check("G1 正常实验表 → 零强证据", not strong,
          "; ".join(f"{f['type']}@{f['cells']}" for f in strong))
    check("G2 正常实验表 → 零中置信", not mid,
          "; ".join(f"{f['type']}@{f['cells']}" for f in mid))
    check("G3 空白校正列按正常偏移记录（info）",
          any(f["type"] == "offset_formula" for f in _fs(rep)), _types(rep))
    # 多表混排 + openpyxl 导出无缓存值（openpyxl 只是造样图用；没装就跳过这两项）
    try:
        import openpyxl
    except ImportError as e:
        skip("G4/G5 openpyxl 导出样图", f"未安装 openpyxl：{e}")
        return
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["时间", "数值"])
    for i in range(20):
        ws.append([i, round(float(rng.normal(5, 1)), 3)])
    p2 = OUT / "openpyxl_out.xlsx"
    wb.save(p2)
    rep2 = _run(p2)
    check("G4 openpyxl 导出（无缓存值/无公式）→ 无强证据",
          not [f for f in _fs(rep2) if f["level"] == "强证据"], _types(rep2))
    check("G5 元数据记录生成工具", _one(rep2, "workbook_meta") is not None)


# ---------------------------------------------------------------- H. 确定性与配置

def test_misc() -> None:
    p = OUT / "offset.xlsx"
    a = json.dumps(_run(p), ensure_ascii=False, sort_keys=True)
    b = json.dumps(_run(p), ensure_ascii=False, sort_keys=True)
    check("H1 两次运行结果逐位一致（确定性）", a == b)
    rep = _run(OUT / "read.xlsx", {"max_findings_per_type": 1})
    check("H2 max_findings_per_type 生效",
          all(len(_all(rep, t)) <= 1 for t in {f["type"] for f in _fs(rep)}))
    cfg = cfe.resolve_cfg({"min_n_relation": 9})
    check("H3 配置覆盖生效", cfg["min_n_relation"] == 9 and cfg["min_n_stats"] == 20)
    try:
        import cc_config as ccc
    except Exception as e:  # noqa: BLE001
        skip("H4 [excel] 配置节", f"cc_config 不可用：{e}")
        return
    check("H4 cc_config.DEFAULTS 含 [excel] 节", "excel" in ccc.DEFAULTS)
    if "excel" in ccc.DEFAULTS:
        d = ccc.DEFAULTS["excel"]
        check("H5 [excel] 与模块默认同源",
              all(k in d for k in cfe.DEFAULT_CFG), sorted(set(cfe.DEFAULT_CFG) - set(d)))
        tpl = OUT / "tpl.toml"
        ccc.write_template(tpl)
        txt = tpl.read_text(encoding="utf-8")
        check("H6 配置模板可生成且含 [excel]", "[excel]" in txt)
        cfg2 = ccc.load_config(tpl)
        check("H7 模板可回读", "excel" in cfg2 and cfg2["excel"]["min_n_relation"] == 5)


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True, exist_ok=True)
    for fn in (test_read, test_formula, test_offset, test_sequence, test_dist,
               test_structure, test_negatives, test_misc):
        print(f"\n--- {fn.__name__}")
        fn()
    ok = sum(1 for _, o, _ in RESULTS if o)
    n = len(RESULTS)
    print(f"\n==== {ok}/{n} PASS ====")
    if ok != n:
        print("FAILED:", [r for r in RESULTS if not r[1]])
    return 0 if ok == n else 1


if __name__ == "__main__":
    sys.exit(main())
