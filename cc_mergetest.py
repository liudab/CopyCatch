#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
图内同迁移簇合并测试（merge_shift_clusters）
==============================================
需求（2026-12-28）：图内识别出的重复片区，如果物理上有重叠，而且迁移方向
和距离一致，就合并成一个簇。

两层测试：
  A. 记录级：手工构造 verified 记录（多边形/矩阵/匹配抽样），直接断言
     合并/不合并的每条规则分支（同向、反向对齐、平手、阈值边界、链式不并、
     未过闸不并、传递成组、升采样坐标系的容差折算、并集多边形面积）。
  B. 端到端：合成图走完整 detect_whole（关掉 _dedupe_clusters 模拟"跨通道
     碎片"场景）——同一复制操作在各通道各报一簇、区域重叠、迁移一致，合并后
     应并为一簇；不同位移的两次复制不得串并；合并开关关闭时碎片原样保留；
     两次运行报告逐位一致（确定性）。

用法：python cc_mergetest.py  （端到端产物在 selftest_out/mergetest/）
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import selfdup_detect as sd  # noqa: E402

OUT = HERE / "selftest_out" / "mergetest"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"：{detail}" if detail else ""),
          flush=True)


def rect(x0: float, y0: float, x1: float, y1: float) -> list[list[float]]:
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def rec(cid: int, src: list, tgt: list, dx: float, dy: float, inliers: int = 50,
        verified: bool = True, variant: str = "direct", homography: bool = False,
        M=None, seed: int = 0, ncc: float = 0.93) -> dict:
    """手工记录：平移 (dx,dy) 的匹配抽样落在源多边形包围盒内。M 可显式
    覆盖（镜像等非平移变换用）。"""
    sx = [p[0] for p in src]
    sy = [p[1] for p in src]
    rng = np.random.default_rng(seed + cid)
    n = 40
    px = rng.uniform(min(sx), max(sx), n).astype(np.float32)
    py = rng.uniform(min(sy), max(sy), n).astype(np.float32)
    p1 = np.stack([px, py], 1)
    if M is None:
        M = ([[1, 0, dx], [0, 1, dy], [0, 0, 1]] if homography
             else [[1, 0, dx], [0, 1, dy]])
    p2 = sd.transform_points(np.asarray(M, np.float64), p1).astype(np.float32)
    ms = [[float(a[0]), float(a[1]), float(b[0]), float(b[1])]
          for a, b in zip(p1, p2)]
    return dict(cluster=cid, channel="G->G", variant=variant,
                model="homography" if homography else "affine-partial",
                matrix=[[float(v) for v in row] for row in M], inliers=inliers,
                ratio_threshold=0.8,
                dup_polygon_in_image=[[float(v) for v in p] for p in tgt],
                dup_polygon_mapped_back=[[float(v) for v in p] for p in src],
                dup_area_frac_of_image=0.01, region_grown=True,
                structure_ncc=ncc, structure_rank_ncc=ncc, verified=verified,
                matches_sample=ms)


def poly_area(poly) -> float:
    return sd.poly_area(np.asarray(poly, np.float32))


# ------------------------------------------------------------------ A. 记录级

def unit_tests():
    W, H = 2000, 2000
    # 同一复制操作的两块碎片：源区 [100,500]×[100,500] 与 [300,700]×[100,500]，
    # 同一位移 (600, 0) → 重复区同样重叠
    a = rec(1, rect(100, 100, 500, 500), rect(700, 100, 1100, 500), 600, 0, inliers=80)
    b = rec(2, rect(300, 100, 700, 500), rect(900, 100, 1300, 500), 600, 0, inliers=20,
            seed=7)

    out, merges = sd.merge_shift_clusters([a, b], W, H)
    check("A1 同位移+重叠 → 合并为一簇", len(out) == 1 and len(merges) == 1,
          f"records={len(out)} merges={len(merges)}")
    m = out[0]
    check("A2 主簇=内点多者（簇1），内点求和 100",
          m["cluster"] == 1 and m["inliers"] == 100 and m["channel"] == "G->G",
          f"cluster={m['cluster']} inliers={m['inliers']}")
    check("A3 merged_from 记录被并入成员（同向对齐）",
          len(m["merged_from"]) == 1 and m["merged_from"][0]["cluster"] == 2
          and m["merged_from"][0]["orientation"] == "same",
          json.dumps(m.get("merged_from"), ensure_ascii=False))
    # 并集 = 两个 400×400 方块错开 200px：160000×2 − 200×400 = 240000
    ua, ub = poly_area(m["dup_polygon_mapped_back"]), poly_area(m["dup_polygon_in_image"])
    check("A4 并集多边形面积 ≈ 240000（源/重复两侧）",
          abs(ua - 240000) / 240000 < 0.03 and abs(ub - 240000) / 240000 < 0.03,
          f"src={ua:.0f} tgt={ub:.0f}")
    check("A5 连线抽样拼接（40+40=80 条）",
          len(m["matches_sample"]) == 80, f"n={len(m['matches_sample'])}")
    check("A6 面积占比按并集重算", abs(m["dup_area_frac_of_image"] - ub / (W * H)) < 1e-3,
          f"{m['dup_area_frac_of_image']}")
    check("A7 矩阵沿用主簇", m["matrix"] == a["matrix"] and m["model"] == a["model"])

    # 位移不同（差 10px，> 6px 容差）→ 不合并
    c = rec(3, rect(300, 100, 700, 500), rect(900, 110, 1300, 510), 600, 10, inliers=20,
            seed=9)
    out, merges = sd.merge_shift_clusters([a, c], W, H)
    check("A8 位移差 10px → 不合并", len(out) == 2 and not merges)

    # 位移差 4px（< 6px 容差）→ 合并
    d = rec(4, rect(300, 100, 700, 500), rect(900, 104, 1300, 504), 600, 4, inliers=20,
            seed=11)
    out, merges = sd.merge_shift_clusters([a, d], W, H)
    check("A9 位移差 4px（容差内）→ 合并", len(out) == 1 and len(merges) == 1)

    # 同位移但不重叠 → 不合并
    e = rec(5, rect(1500, 1500, 1900, 1900), rect(100, 1500, 500, 1900), -1400, 0,
            inliers=20, seed=13)
    out, merges = sd.merge_shift_clusters([a, e], W, H)
    check("A10 同位移但区域不重叠 → 不合并", len(out) == 2 and not merges)

    # 重叠但位移不同（网格复用面板的典型：x 位移同、y 位移差 50px）→ 不合并
    f = rec(6, rect(300, 100, 700, 500), rect(900, 150, 1300, 550), 600, 50, inliers=20,
            seed=17)
    out, merges = sd.merge_shift_clusters([a, f], W, H)
    check("A11 重叠但 y 位移差 50px → 不合并", len(out) == 2 and not merges)

    # 反向对齐：同一对区域以 B→A 报出（M 为逆）
    g = rec(7, rect(700, 100, 1100, 500), rect(100, 100, 500, 500), -600, 0, inliers=20,
            seed=19)
    out, merges = sd.merge_shift_clusters([a, g], W, H)
    check("A12 反向重复（B→A）→ 按反向对齐合并", len(out) == 1 and len(merges) == 1
          and merges[0]["absorbed"][0]["orientation"] == "inverse")
    m = out[0]
    check("A13 反向合并后源区/重复区未串位",
          abs(poly_area(m["dup_polygon_mapped_back"]) - 160000) / 160000 < 0.03
          and abs(poly_area(m["dup_polygon_in_image"]) - 160000) / 160000 < 0.03,
          f"src={poly_area(m['dup_polygon_mapped_back']):.0f} "
          f"tgt={poly_area(m['dup_polygon_in_image']):.0f}")

    # 链式复制 A→B、B→C 同位移：只在交叉角色重叠 → 不合并
    h = rec(8, rect(700, 100, 1100, 500), rect(1300, 100, 1700, 500), 600, 0, inliers=20,
            seed=23)
    out, merges = sd.merge_shift_clusters([a, h], W, H)
    check("A14 链式复制（A→B 与 B→C 同位移）→ 不合并", len(out) == 2 and not merges)

    # 未过闸簇不参与合并（即使重叠且位移一致）
    rej = rec(9, rect(300, 100, 700, 500), rect(900, 100, 1300, 500), 600, 0, inliers=20,
              verified=False, seed=29)
    out, merges = sd.merge_shift_clusters([a, rej], W, H)
    check("A15 未过闸簇不参与合并、原样保留",
          len(out) == 2 and not merges and out[1] is rej)

    # 传递成组：A~B、B~C（A 与 C 不重叠），单链并为一组，并集连成一片
    b2 = rec(2, rect(300, 100, 700, 500), rect(900, 100, 1300, 500), 600, 0, inliers=20,
             seed=7)
    c2 = rec(10, rect(500, 100, 900, 500), rect(1100, 100, 1500, 500), 600, 0, inliers=5,
             seed=31)
    out, merges = sd.merge_shift_clusters([a, b2, c2], W, H)
    ua = poly_area(out[0]["dup_polygon_mapped_back"]) if out else 0
    check("A16 传递成组（A~B、B~C）→ 一簇，并集 800×400 连片",
          len(out) == 1 and len(merges) == 1 and len(out[0]["merged_from"]) == 2
          and abs(ua - 320000) / 320000 < 0.03,
          f"records={len(out)} area={ua:.0f}")
    # 处理顺序无关：打乱输入顺序结果相同（按簇号比对）
    out2, _ = sd.merge_shift_clusters([c2, a, b2], W, H)
    check("A17 结果与输入顺序无关",
          [(r["cluster"], r["inliers"]) for r in out] ==
          [(r["cluster"], r["inliers"]) for r in out2]
          and np.allclose(out[0]["dup_polygon_in_image"], out2[0]["dup_polygon_in_image"]))

    # 内点平手：取双向较小残差；主簇取簇号小者
    p = rec(20, rect(100, 100, 500, 500), rect(700, 100, 1100, 500), 600, 0, inliers=30,
            seed=37)
    q = rec(21, rect(300, 100, 700, 500), rect(900, 100, 1300, 500), 602, 0, inliers=30,
            seed=41)
    out, merges = sd.merge_shift_clusters([q, p], W, H)
    check("A18 内点平手 → 主簇取簇号小者，残差取双向较小",
          len(out) == 1 and out[0]["cluster"] == 20 and out[0]["inliers"] == 60)

    # 升采样坐标系：scale=2 时输出坐标容差 = 6/2 = 3px → 差 4px 不再合并
    out, merges = sd.merge_shift_clusters([a, d], W, H, scale=2.0)
    check("A19 升采样 2× 时输出坐标容差折半（差 4px 不合并）",
          len(out) == 2 and not merges)

    # 跨模型类型：单应主簇 + 仿射碎片 → 仍合并，矩阵沿用主簇（单应）
    ah = rec(30, rect(100, 100, 500, 500), rect(700, 100, 1100, 500), 600, 0, inliers=80,
             homography=True, seed=43)
    bh = rec(31, rect(300, 100, 700, 500), rect(900, 100, 1300, 500), 600, 0, inliers=20,
             seed=47)
    out, merges = sd.merge_shift_clusters([ah, bh], W, H)
    check("A20 单应主簇 + 仿射碎片 → 合并，沿用单应矩阵",
          len(out) == 1 and out[0]["model"] == "homography"
          and len(out[0]["matrix"]) == 3)

    # 镜像：同一镜像复制的两块碎片（同一反射变换）→ 合并；镜像 vs 直检 → 不合并
    Fh = [[-1, 0, 1000], [0, 1, 0], [0, 0, 1]]      # 关于 x=500 的竖直镜像
    m1 = rec(40, rect(100, 100, 400, 500), rect(600, 100, 900, 500), 0, 0, inliers=80,
             variant="mirror_h", M=Fh, seed=53)
    m2 = rec(41, rect(250, 100, 550, 500), rect(450, 100, 750, 500), 0, 0, inliers=20,
             variant="mirror_h", M=Fh, seed=59)
    out, merges = sd.merge_shift_clusters([m1, m2], W, H)
    check("A21 同一镜像变换的两块碎片 → 合并", len(out) == 1 and len(merges) == 1,
          f"records={len(out)}")
    out, merges = sd.merge_shift_clusters([m1, a], W, H)
    check("A22 镜像簇与直检簇 → 不合并", len(out) == 2 and not merges)

    # 连线抽样上限 300：两个各 200 条的成员合并后等距抽到 ≤300
    big1 = rec(50, rect(100, 100, 500, 500), rect(700, 100, 1100, 500), 600, 0,
               inliers=900, seed=61)
    big2 = rec(51, rect(300, 100, 700, 500), rect(900, 100, 1300, 500), 600, 0,
               inliers=300, seed=67)
    for r_ in (big1, big2):
        pts = np.asarray(r_["matches_sample"], np.float32)
        reps = np.vstack([pts] * 5)
        r_["matches_sample"] = [[float(v) for v in row] for row in reps]
    out, merges = sd.merge_shift_clusters([big1, big2], W, H)
    check("A23 连线抽样拼接后 ≤300 条", len(out[0]["matches_sample"]) <= 300,
          f"n={len(out[0]['matches_sample'])}")

    # 关闭合并（阈值 ≥1）：全部原样
    out, merges = sd.merge_shift_clusters([a, b2], W, H, overlap_thr=1.0)
    check("A24 overlap_thr ≥1 → 合并关闭，记录原样", len(out) == 2 and not merges
          and out[0] is a and out[1] is b2)


# ------------------------------------------------------------------ B. 端到端

def texture(h: int, w: int, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    acc = np.zeros((h, w), np.float32)
    for scale in (3, 7, 15, 31):
        small = rng.random((max(4, h // scale), max(4, w // scale))).astype(np.float32)
        img = cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC)
        acc += cv2.GaussianBlur(img, (0, 0), scale / 4) * (scale ** 0.5)
    acc -= acc.min()
    acc /= max(acc.max(), 1e-6)
    return (acc * 255).astype(np.uint8)


def make_canvas() -> np.ndarray:
    """两次复制：① 纹理块 A 平移 (430, 60) 到 A'；② 纹理块 B 平移 (160,-220)
    到 B'。A' 与 B 的包围盒交叉重叠（迁移不同，不得串并）。"""
    A = texture(360, 360, 101)
    B = texture(360, 360, 202)
    canvas = np.zeros((900, 1200, 3), np.uint8)
    canvas[80:440, 60:420] = cv2.cvtColor(A, cv2.COLOR_GRAY2BGR)
    canvas[140:500, 490:850] = cv2.cvtColor(A, cv2.COLOR_GRAY2BGR)       # A' (430, 60)
    canvas[520:880, 600:960] = cv2.cvtColor(B, cv2.COLOR_GRAY2BGR)
    canvas[300:660, 760:1120] = cv2.cvtColor(B, cv2.COLOR_GRAY2BGR)      # B' (160,-220)
    return canvas


def _shifts(pairs):
    out = []
    for p in pairs:
        ms = np.asarray(p["matches_sample"], np.float32).reshape(-1, 4)
        if len(ms):
            out.append(tuple(np.median(ms[:, 2:4] - ms[:, 0:2], axis=0).round(0)))
    return out


def _canon_shift(s):
    """位移方向无关（自匹配的源/重复角色可互换）：取字典序较大的方向。"""
    return max(tuple(float(v) for v in s), tuple(-float(v) for v in s))


def _cover_frac(union, member) -> float:
    """成员多边形栅格中被合并后多边形覆盖的比例（面积守恒的直接证据）。"""
    union = np.asarray(union, np.float64)
    member = np.asarray(member, np.float64)
    x0 = int(np.floor(min(union[:, 0].min(), member[:, 0].min()))) - 1
    y0 = int(np.floor(min(union[:, 1].min(), member[:, 1].min()))) - 1
    x1 = int(np.ceil(max(union[:, 0].max(), member[:, 0].max()))) + 2
    y1 = int(np.ceil(max(union[:, 1].max(), member[:, 1].max()))) + 2
    a = np.zeros((y1 - y0, x1 - x0), np.uint8)
    b = np.zeros((y1 - y0, x1 - x0), np.uint8)
    cv2.fillPoly(a, [np.round(union - [x0, y0]).astype(np.int32)], 1)
    cv2.fillPoly(b, [np.round(member - [x0, y0]).astype(np.int32)], 1)
    n = int(b.sum())
    return float((a & b).sum()) / n if n else 1.0


def e2e_tests():
    OUT.mkdir(parents=True, exist_ok=True)
    p = OUT / "merge_case.png"
    sd.imwrite_cn(p, make_canvas())

    orig = sd._dedupe_clusters
    sd._dedupe_clusters = lambda clusters, reproj=3.0: clusters   # 模拟跨通道碎片
    try:
        rep_off = sd.detect_whole(p, OUT / "off", min_inliers=16, make_views=False,
                                  device="cpu", merge=False)
        rep_on = sd.detect_whole(p, OUT / "on", min_inliers=16, make_views=True,
                                 device="cpu", merge=True)
        rep_on2 = sd.detect_whole(p, OUT / "on2", min_inliers=16, make_views=True,
                                  device="cpu", merge=True)
    finally:
        sd._dedupe_clusters = orig

    v_off = [r for r in rep_off["pairs"] if r["verified"]]
    v_on = [r for r in rep_on["pairs"] if r["verified"]]
    sh_off, sh_on = _shifts(v_off), _shifts(v_on)
    canon_off = sorted({_canon_shift(s) for s in sh_off})
    canon_on = sorted({_canon_shift(s) for s in sh_on})
    check("B1 关闭合并：跨通道碎片并存（verified >2，迁移只有两种）",
          len(v_off) > 2 and len(canon_off) == 2,
          f"verified={len(v_off)} shifts={canon_off}")
    check("B2 开启合并：每次复制并为一簇（verified == 2，位移各一种）",
          len(v_on) == 2 and len(set(sh_on)) == 2, f"verified={len(v_on)} shifts={canon_on}")
    check("B3 两种迁移互不串并（(430,60) 与 (160,-220) 各一簇）",
          canon_on == [(160.0, -220.0), (430.0, 60.0)], f"{canon_on}")
    merged = [r for r in v_on if r.get("merged_from")]
    off_by = {r["cluster"]: r for r in v_off}
    check("B4 合并簇带 merged_from 明细，内点 = 主簇 + 各成员之和", len(merged) >= 1
          and all(r["inliers"] == off_by[r["cluster"]]["inliers"]
                  + sum(x["inliers"] for x in r["merged_from"]) for r in merged),
          f"merged={[(r['cluster'], [x['cluster'] for x in r['merged_from']]) for r in merged]}")
    check("B5 未过闸簇不受合并影响",
          sum(1 for r in rep_off["pairs"] if not r["verified"]) ==
          sum(1 for r in rep_on["pairs"] if not r["verified"]))
    check("B6 两次运行报告逐位一致（确定性）",
          json.dumps(rep_on["pairs"], sort_keys=True) ==
          json.dumps(rep_on2["pairs"], sort_keys=True))
    check("B7 report.method 标注合并",
          "same-shift cluster merge" in rep_on["method"]
          and "same-shift cluster merge" not in rep_off["method"])
    # 合并后逐簇可视化文件已按合并记录重绘、被并入簇的旧图已删
    cids = {r["cluster"] for r in v_on}
    absorbed = {x["cluster"] for r in v_on for x in r.get("merged_from", [])}
    files = {f.name for f in (OUT / "on").glob("整图*簇*.png")}
    want = {f"整图连线_簇{c}.png" for c in cids} | {f"整图重复区域_簇{c}.png" for c in cids}
    check("B8 逐簇视图 = 合并后簇集合", want <= files and not any(
        f"簇{c}." in fn for fn in files for c in absorbed),
          f"cids={sorted(cids)} absorbed={sorted(absorbed)} files={len(files)}")
    # 面积守恒：合并后多边形须覆盖每个成员（含主簇）按对齐方向取的原始区域
    # （≥97%，余量化简容差），且不超出成员面积之和太多（≤ Σ成员面积×1.03+8px²）
    worst, worst_id = 1.0, None
    for r in v_on:
        if not r.get("merged_from"):
            continue
        poly_u, poly_s = r["dup_polygon_in_image"], r["dup_polygon_mapped_back"]
        for x in [dict(cluster=r["cluster"], orientation="same")] + r["merged_from"]:
            o = off_by[x["cluster"]]
            inv = x["orientation"] == "inverse"
            m_tgt = o["dup_polygon_mapped_back"] if inv else o["dup_polygon_in_image"]
            m_src = o["dup_polygon_in_image"] if inv else o["dup_polygon_mapped_back"]
            c_ = min(_cover_frac(poly_u, m_tgt), _cover_frac(poly_s, m_src))
            if c_ < worst:
                worst, worst_id = c_, x["cluster"]
        ids = [r["cluster"]] + [x["cluster"] for x in r["merged_from"]]
        members_sum = sum(poly_area(off_by[c]["dup_polygon_in_image"])
                          + poly_area(off_by[c]["dup_polygon_mapped_back"]) for c in ids)
        tot = poly_area(poly_u) + poly_area(poly_s)
        check(f"B9 簇{r['cluster']} 并集不超出成员面积之和（{tot:.0f} ≤ {members_sum:.0f}）",
              tot <= members_sum * 1.03 + 8)
    check("B10 合并后多边形覆盖每个成员的原始区域 ≥97%",
          worst >= 0.97, f"worst={worst:.3f}（簇{worst_id}）")


def main():
    unit_tests()
    e2e_tests()
    n = len(RESULTS)
    ok = sum(1 for _, o, _ in RESULTS if o)
    print(f"\n==== MERGE TEST {ok}/{n} PASS ====", flush=True)
    if ok != n:
        print("FAILED:", [r for r in RESULTS if not r[1]], flush=True)
    sys.exit(0 if ok == n else 1)


if __name__ == "__main__":
    main()
