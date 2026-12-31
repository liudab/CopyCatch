# -*- coding: utf-8 -*-
"""汇报用算法示意图 —— 全部基于真实引擎输出（run_gpu/results.json）复绘。
用法: python make_figs.py [names...]   → 输出 <WORK>/figs/*.png（文字说明留给 PPT）
"""
import json, os, sys
from pathlib import Path
import numpy as np
import cv2
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Polygon as MplPoly, Rectangle, FancyArrowPatch
from matplotlib.colors import hsv_to_rgb

sys.path.insert(0, r"D:\CodeWork\copycatch")
W = Path(r"C:\Users\liuda\AppData\Local\Temp\cc_ppt")
OUT = W / "figs"; OUT.mkdir(exist_ok=True)
RES = json.load(open(W / "run_gpu" / "results.json", encoding="utf-8"))
ASSETS = {a["asset_id"]: a for a in RES["assets"]}
BG = np.array([0x13, 0x0D, 0x0A], np.float32)          # #0a0d13（与应用查看器底色一致）
NAVY, BLUE, RED, GREEN, AMBER, PURPLE, MUTED = "#16233F", "#4F8CFF", "#FF5D73", "#37C98B", "#FFC53D", "#B07CFF", "#5C6A80"
plt.rcParams["font.family"] = ["Microsoft YaHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
DPI = 200
dump = lambda name, obj: json.dump(obj, open(OUT / name, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def rd(p):
    return cv2.imdecode(np.fromfile(str(p), np.uint8), cv2.IMREAD_UNCHANGED)


def read_bgr(p):
    """读媒体 PNG：RGBA 合成到应用查看器底色（与界面截图观感一致），返回 BGR uint8。"""
    im = rd(p)
    if im.ndim == 2:
        im = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR)
    if im.shape[2] == 4:
        bgr = im[..., :3].astype(np.float32); al = im[..., 3:4].astype(np.float32) / 255
        im = (bgr * al + BG * (1 - al)).astype(np.uint8)
    return im


def rgb(im):
    return cv2.cvtColor(im, cv2.COLOR_BGR2RGB)


def asset(prefix):
    return next(a for a in RES["assets"] if a["name"].startswith(prefix))


def M34(m):
    M = np.array(m["geometry"]["matrix"], np.float64)
    return np.vstack([M, [0, 0, 1]]) if M.shape == (2, 3) else M


def hue(i):
    return hsv_to_rgb([((i * 47 + 13) % 360) / 360, 0.88, 0.62])


def save(fig, name, transparent=False):
    fig.savefig(OUT / name, dpi=DPI, bbox_inches="tight", pad_inches=0.02, facecolor="none" if transparent else "white")
    plt.close(fig)
    print("fig", name)


def fit_axes(fig, cell, aspect):
    """在归一化 cell (x0,y0,x1,y1) 内放一个宽高比=aspect 的坐标系（居中）。"""
    x0, y0, x1, y1 = cell; cw, ch = x1 - x0, y1 - y0
    fw, fh = fig.get_size_inches()
    if (cw * fw) / (ch * fh) > aspect:
        w, h = ch * aspect * fh / fw, ch; x, y = x0 + (cw - w) / 2, y0
    else:
        w, h = cw, cw * fw / aspect / fh; x, y = x0, y0 + (ch - h) / 2
    ax = fig.add_axes([x, y, w, h]); ax.axis("off")
    return ax


def draw_pair(ax, A, B, m, color, max_lines=150, poly_alpha=0.26, lw=0.5, flip=False):
    """A 左 B 右（原生像素坐标），连线 + 双侧多边形。flip=True 时 A 在右。"""
    ha, wa = A.shape[:2]; hb, wb = B.shape[:2]
    gap = 0.06 * max(ha, hb)
    xa, xb = (wb + gap, 0) if flip else (0, wa + gap)
    ax.imshow(rgb(A), extent=(xa, xa + wa, ha, 0), interpolation="antialiased")
    ax.imshow(rgb(B), extent=(xb, xb + wb, hb, 0), interpolation="antialiased")
    ms = np.array(m["evidence"]["matches_sample"], float).reshape(-1, 4)
    step = max(1, len(ms) // max_lines)
    for x1, y1, x2, y2 in ms[::step]:
        ax.plot([xa + x1, xb + x2], [y1, y2], color=color, lw=lw, alpha=0.6, solid_capstyle="round")
    for poly, dx in ((m["regions"]["poly_a"], xa), (m["regions"]["poly_b"], xb)):
        p = np.array(poly, float) + [dx, 0]
        ax.add_patch(MplPoly(p, closed=True, facecolor=color, edgecolor=color, alpha=poly_alpha, linewidth=0))
        ax.add_patch(MplPoly(p, closed=True, facecolor="none", edgecolor=color, linewidth=1.3))
    ax.set_xlim(min(xa, xb) - 4, max(xa + wa, xb + wb) + 4)
    ax.set_ylim(max(ha, hb) + 4, -4)
    return (max(xa + wa, xb + wb) - min(xa, xb) + 8) / (max(ha, hb) + 8)


def channel(img, c):
    return img[..., "BGR".index(c)].astype(np.float32) if c in "BGR" else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)


def struct_pixels(warp, target, poly):
    """§3.7 的复算：σ=1 双侧模糊 → 目标图 |Laplacian| P90 结构像素 → Pearson NCC。"""
    wa = cv2.GaussianBlur(warp, (0, 0), 1.0); tb = cv2.GaussianBlur(target, (0, 0), 1.0)
    mask = np.zeros(target.shape, np.uint8); cv2.fillPoly(mask, [np.round(np.array(poly)).astype(np.int32)], 255)
    mask = cv2.erode(mask, np.ones((5, 5), np.uint8)) > 0
    lap = np.abs(cv2.Laplacian(tb, cv2.CV_32F, ksize=3))
    if mask.sum() < 50:
        return None
    tau = max(3.0, float(np.percentile(lap[mask], 90))); st = mask & (lap > tau)
    if st.sum() < 30:
        return dict(ncc=None, n=int(st.sum()), tau=tau, mask=mask, struct=st, wblur=wa, bblur=tb)
    return dict(ncc=float(np.corrcoef(wa[st], tb[st])[0, 1]), n=int(st.sum()), tau=tau, mask=mask, struct=st, wblur=wa, bblur=tb)


# ---------------------------------------------------------------- 1. 自然图像掩膜（逐行输出）
def fig_mask():
    import cc_features as ccf
    import cc_masktest as cmt
    rows = [("mask_row1", "Fig3_文献对比图", "文献对比图：白底 + 文字 + 线框"),
            ("mask_row2", "Fig1_荧光网格", "荧光网格拼图"),
            ("mask_row3", None, "合成柱状图（项目掩膜测试夹具）")]
    info = []
    for name, pref, title in rows:
        if pref:
            a = asset(pref); raw = rd(a["path"]); im = read_bgr(a["path"])
            alpha = raw[..., 3] if raw.ndim == 3 and raw.shape[2] == 4 else None
        else:
            im = cmt.synth_bar_chart(); alpha = None
        res = ccf.natural_mask(im, alpha)
        keep, over, flat = (res[k].astype(bool) for k in ("keep", "overlay", "flat"))   # 引擎返回 uint8 0/255
        neutral = ccf._canvas_neutral(im, alpha)
        canvas = ~keep & neutral
        flat = flat & ~keep & ~over & ~neutral          # 仅非画布色的平坦区
        other = ~keep & ~over & ~flat & ~canvas
        base = (im.astype(np.float32) * 0.22 + 40).clip(0, 255)
        vis = base.copy(); vis[keep] = im[keep]
        for msk, bgr, al in ((over, (60, 165, 255), 0.9), (flat, (255, 150, 90), 0.8), (canvas, (60, 60, 60), 1.0), (other, (150, 150, 150), 0.9)):
            if msk.any():
                vis[msk] = (vis[msk] * (1 - al) + np.array(bgr, np.float32) * al).astype(np.uint8)
        h, w = im.shape[:2]; ar = w / h; H = 3.0; wid = H * ar + 0.12
        fig = plt.figure(figsize=(2 * wid, H)); fw = fig.get_size_inches()[0]
        for k, img in enumerate((rgb(im), rgb(vis.astype(np.uint8)))):
            ax = fit_axes(fig, (k * wid / fw, 0, (k * wid + H * ar) / fw, 1), ar)
            ax.imshow(img, interpolation="antialiased")
            ax.add_patch(Rectangle((0, 0), w - 1, h - 1, fill=False, ec="#C9D1DE", lw=0.8))
        fig.savefig(OUT / f"{name}.png", dpi=DPI, facecolor="white"); plt.close(fig)
        rt = res["ratios"]
        info.append(dict(name=name, title=title, low_info=bool(res["low_info"]), **{k: rt[k] for k in ("natural_ratio", "content_ratio", "overlay_ratio", "flat_ratio", "strong_px")},
                         px=dict(keep=int(keep.sum()), overlay=int(over.sum()), flat=int(flat.sum()), canvas=int(canvas.sum()), other=int(other.sum()), total=h * w)))
        print("mask", name, info[-1])
    dump("fig_mask.json", info)


# ---------------------------------------------------------------- 2. 图内重复总览
def fig_intra(pref, name, res=None, max_lines=70):
    R = res or RES
    a = next(x for x in R["assets"] if x["name"].startswith(pref))
    im = read_bgr(a["path"]); H0, W0 = im.shape[:2]
    k = min(1.0, 2600 / max(H0, W0))
    if k < 1:
        im = cv2.resize(im, (int(W0 * k), int(H0 * k)), interpolation=cv2.INTER_AREA)
    h, w = im.shape[:2]
    ms = sorted([m for m in R["matches"] if m["kind"] == "intra" and m["verdict"]["level"] == "verified" and m["side_a"]["asset_id"] == a["asset_id"]],
                key=lambda m: -m["geometry"]["inliers"])
    fig = plt.figure(figsize=(w / 200, h / 200)); ax = fig.add_axes([0, 0, 1, 1]); ax.axis("off")
    ax.imshow(rgb(im), extent=(0, w, h, 0), interpolation="antialiased")
    for i, m in enumerate(ms):
        c = hue(i)
        s = np.array(m["evidence"]["matches_sample"], float).reshape(-1, 4) * k
        for x1, y1, x2, y2 in s[::max(1, len(s) // max_lines)]:
            ax.plot([x1, x2], [y1, y2], color=c, lw=0.45, alpha=0.55)
        for poly in (m["regions"]["poly_a"], m["regions"]["poly_b"]):
            p = np.array(poly, float) * k
            ax.add_patch(MplPoly(p, closed=True, facecolor=c, edgecolor=c, alpha=0.24, linewidth=0))
            ax.add_patch(MplPoly(p, closed=True, facecolor="none", edgecolor=c, linewidth=1.4))
    save(fig, name, transparent=True)
    stats = [dict(cluster=m.get("cluster"), inl=m["geometry"]["inliers"], ncc=m["similarity"]["ncc"], var=m["geometry"]["variant"], ch=m.get("channel"),
                  mirror=m["geometry"]["transform_type"] in ("mirror_h", "mirror_v"), ov=m["regions"]["overlap_frac_a"]) for m in ms]
    dump(name.replace(".png", ".json"), stats)
    return len(ms)


# ---------------------------------------------------------------- 3. 变换鲁棒性（图间）
def fig_robust():
    items = [("Fig2_DAPI", "Fig6_DAPI", "水平镜像"), ("Fig1_荧光网格", "Fig9_荧光网格", "旋转 90°"),
             ("Fig3_文献对比图", "Fig7_文献对比图", "0.7× 缩放 + JPEG"), ("Fig1_荧光网格", "Fig10_荧光网格", "通道换色"),
             ("Fig3_文献对比图", "Fig8_局部复用", "局部裁剪贴图")]
    stats = []
    for i, (pa, pb, lab) in enumerate(items):
        a, b = asset(pa), asset(pb)
        A, B = read_bgr(a["path"]), read_bgr(b["path"])
        ms = [m for m in RES["matches"] if m["kind"] == "cross" and m["verdict"]["level"] == "verified"
              and {m["side_a"]["asset_id"], m["side_b"]["asset_id"]} == {a["asset_id"], b["asset_id"]}]
        m = max(ms, key=lambda m: m["geometry"]["inliers"])
        first = A if m["side_a"]["asset_id"] == a["asset_id"] else B     # side_a 在左
        second = B if m["side_a"]["asset_id"] == a["asset_id"] else A
        hm = max(first.shape[0], second.shape[0])
        ar = (first.shape[1] + second.shape[1] + 0.06 * hm + 8) / (hm + 8)
        fig = plt.figure(figsize=(2.2 * ar, 2.2)); ax = fig.add_axes([0, 0, 1, 1]); ax.axis("off")
        draw_pair(ax, first, second, m, AMBER, max_lines=60, lw=0.4)
        fig.savefig(OUT / f"robust_{i + 1}.png", dpi=DPI, transparent=True, bbox_inches="tight", pad_inches=0.01); plt.close(fig)
        stats.append(dict(label=lab, file=f"robust_{i + 1}.png", a=a["name"], b=b["name"], transform=m["geometry"]["transform_type"], variant=m["geometry"]["variant"],
                          inl=m["geometry"]["inliers"], ncc=m["similarity"]["ncc"], ov_b=m["regions"]["overlap_frac_b"]))
    for s in stats:
        print("robust", s)
    dump("fig_robust.json", stats)


# ---------------------------------------------------------------- 4. 像素级双闸：结构像素 → 三态
def fig_gate():
    picks = []
    for level in ("verified", "candidate", "rejected"):
        ms = [m for m in RES["matches"] if m["kind"] == "intra" and m["verdict"]["level"] == level
              and m["similarity"]["ncc"] is not None and ASSETS[m["side_a"]["asset_id"]]["name"].startswith(("Fig2_DAPI", "Fig1_荧光网格"))]
        if level == "verified":
            m = max(ms, key=lambda m: m["geometry"]["inliers"] * (1 if ASSETS[m["side_a"]["asset_id"]]["name"].startswith("Fig2_DAPI") else 0))
        else:
            m = max(ms, key=lambda m: m["geometry"]["inliers"])
        picks.append(m)
    rows = []
    for m in picks:
        im = read_bgr(ASSETS[m["side_a"]["asset_id"]]["path"])
        c1, c2 = (m.get("channel") or "gray->gray").split("->")
        warp = cv2.warpPerspective(channel(im, c1), M34(m), (im.shape[1], im.shape[0]))
        g = struct_pixels(warp, channel(im, c2), m["regions"]["poly_b"])
        x, y, w, h = cv2.boundingRect(np.array(m["regions"]["poly_b"], np.int32)); pad = 14
        x0, y0 = max(0, x - pad), max(0, y - pad); x1, y1 = min(im.shape[1], x + w + pad), min(im.shape[0], y + h + pad)
        rows.append((m, g, x0, y0, x1, y1, ASSETS[m["side_a"]["asset_id"]]["name"]))
        print("gate", m["verdict"]["level"], rows[-1][6], "inl", m["geometry"]["inliers"], "ncc", m["similarity"]["ncc"], "rank", m["similarity"]["rank_ncc"], "ch", m.get("channel"), "recomputed", None if g is None else round(g["ncc"], 3), "struct", None if g is None else g["n"])
    COLW, GAP = 4.0, 0.12                                   # 每行列宽 4.0in；行高随裁剪区宽高比
    ars = [(x1 - x0) / (y1 - y0) for (_m, _g, x0, y0, x1, y1, _n) in rows]
    rhs = [COLW / ar for ar in ars]
    fig = plt.figure(figsize=(3 * COLW + 2 * GAP + 0.04, sum(rhs) + 2 * 0.14 + 0.04)); fw, fh = fig.get_size_inches()
    yb = fh - 0.02                                   # 从顶部向下排（verified 在最上）
    for r, (m, g, x0, y0, x1, y1, nm) in enumerate(rows):
        ar = ars[r]; rh = rhs[r]
        crops = (g["wblur"][y0:y1, x0:x1], g["bblur"][y0:y1, x0:x1])
        ov = np.repeat((g["bblur"][y0:y1, x0:x1, None] * 0.35).astype(np.uint8), 3, axis=2)
        st = g["struct"][y0:y1, x0:x1]; ov[st] = (255, 60, 80)
        imgs = (crops[0], crops[1], ov)
        for c in range(3):
            xa = 0.02 + c * (COLW + GAP)
            ax = fit_axes(fig, (xa / fw, (yb - rh) / fh, (xa + COLW) / fw, yb / fh), ar)
            if c < 2:
                ax.imshow(imgs[c], cmap="gray", vmin=0, vmax=255)
            else:
                ax.imshow(imgs[c])
            ax.add_patch(Rectangle((0, 0), x1 - x0 - 1, y1 - y0 - 1, fill=False, ec="#C9D1DE", lw=0.8))
        yb -= rh + 0.14
    save(fig, "fig_gate.png")
    dump("fig_gate.json", [dict(level=m["verdict"]["level"], name=nm, inl=m["geometry"]["inliers"], ncc=m["similarity"]["ncc"], rank=m["similarity"]["rank_ncc"], ch=m.get("channel"),
                                 mine=None if g is None else round(g["ncc"], 3), struct=None if g is None else g["n"], reason=m["verdict"]["reason"]) for (m, g, *_x, nm) in rows])


# ---------------------------------------------------------------- 5. 区域增长：凸包 → 真实边界
def fig_grow():
    a = asset("Fig1_荧光网格"); im = read_bgr(a["path"])
    ms = [m for m in RES["matches"] if m["kind"] == "intra" and m["verdict"]["level"] == "verified" and m["side_a"]["asset_id"] == a["asset_id"] and m["regions"].get("region_grown")]
    m = max(ms, key=lambda m: m["regions"]["overlap_frac_a"])
    s = np.array(m["evidence"]["matches_sample"], float).reshape(-1, 4)
    polys = (m["regions"]["poly_a"], m["regions"]["poly_b"]); pts = (s[:, :2], s[:, 2:])
    pad = 22; boxes = []
    for poly in polys:
        x, y, w, h = cv2.boundingRect(np.array(poly, np.int32))
        boxes.append((max(0, x - pad), max(0, y - pad), min(im.shape[1], x + w + pad), min(im.shape[0], y + h + pad)))
    ar = [(b[2] - b[0]) / (b[3] - b[1]) for b in boxes]
    H = 2.9; fig = plt.figure(figsize=(H * (ar[0] + ar[1]) + 0.3, H)); ratio = []; xs = 0.0; fw = fig.get_size_inches()[0]
    for k in range(2):
        ax = fit_axes(fig, (xs / fw, 0, (xs + H * ar[k]) / fw, 1), ar[k]); xs += H * ar[k] + 0.3
        x0, y0, x1, y1 = boxes[k]; hull = cv2.convexHull(pts[k].astype(np.int32)).reshape(-1, 2)
        ax.imshow(rgb(im[y0:y1, x0:x1]), extent=(x0, x1, y1, y0), interpolation="antialiased")
        P = np.array(polys[k], float); Hl = hull.astype(float)
        ax.add_patch(MplPoly(P, closed=True, facecolor=BLUE, edgecolor=BLUE, alpha=0.20, linewidth=0))
        ax.add_patch(MplPoly(P, closed=True, facecolor="none", edgecolor="#7FB0FF", linewidth=2.2))
        ax.add_patch(MplPoly(Hl, closed=True, facecolor="none", edgecolor=AMBER, linewidth=1.8, linestyle=(0, (4, 3))))
        ax.scatter(pts[k][:, 0], pts[k][:, 1], s=4, c=AMBER, linewidths=0, alpha=0.85)
        ra = abs(cv2.contourArea(np.array(polys[k], np.float32))); rh = abs(cv2.contourArea(Hl.astype(np.float32))); ratio.append(ra / rh)
    save(fig, "fig_grow.png")
    print("grow", m["geometry"]["inliers"], m["similarity"]["ncc"], "area ratio", [round(r, 2) for r in ratio])
    dump("fig_grow.json", dict(inl=m["geometry"]["inliers"], ncc=m["similarity"]["ncc"], ratio=ratio, overlap=m["regions"]["overlap_frac_a"], n_sample=len(s)))


# ---------------------------------------------------------------- 6. 图间验证区：整幅足迹 vs 内点凸包
def fig_cross_region():
    a8, a3 = asset("Fig8_局部复用"), asset("Fig3_文献对比图")
    C, F = read_bgr(a8["path"]), read_bgr(a3["path"])          # C=复用图（裁剪拼图） F=被复用全图
    m = max((x for x in RES["matches"] if x["kind"] == "cross" and {x["side_a"]["asset_id"], x["side_b"]["asset_id"]} == {a8["asset_id"], a3["asset_id"]}), key=lambda x: x["geometry"]["inliers"])
    s = np.array(m["evidence"]["matches_sample"], float).reshape(-1, 4)
    if m["side_a"]["asset_id"] == a3["asset_id"]:
        pf, pc, Mf2c = s[:, :2], s[:, 2:], M34(m)
    else:
        pc, pf = s[:, :2], s[:, 2:]; Mf2c = np.linalg.inv(M34(m))
    Mf2c /= Mf2c[2, 2]
    hF, wF = F.shape[:2]; hC, wC = C.shape[:2]
    corners = cv2.perspectiveTransform(np.array([[[0, 0]], [[wF, 0]], [[wF, hF]], [[0, hF]]], np.float32), Mf2c.astype(np.float32)).reshape(-1, 2)
    hull = cv2.convexHull(pc.astype(np.int32)).reshape(-1, 2).astype(float)
    warp = cv2.warpPerspective(channel(F, "gray"), Mf2c.astype(np.float32), (wC, hC))
    tgt = channel(C, "gray")
    full = np.array([[0, 0], [wC, 0], [wC, hC], [0, hC]], np.float32)
    grow = lambda k: hull + np.sign(hull - hull.mean(0)) * k
    res = []
    for lab, poly in (("整幅足迹", full), ("凸包", hull), ("+4px", grow(4)), ("+8px", grow(8)), ("+16px", grow(16)), ("+32px", grow(32))):
        g = struct_pixels(warp, tgt, poly); res.append((lab, None if g is None else round(g["ncc"], 3), 0 if g is None else g["n"]))
    print("cross region", m["geometry"]["inliers"], m["similarity"]["ncc"], res)
    fig = plt.figure(figsize=(12.6, 4.5))
    axF = fit_axes(fig, (0.0, 0.1, 0.21, 0.98), wF / hF)
    axF.imshow(rgb(F), extent=(0, wF, hF, 0), interpolation="antialiased")
    fp = np.array(m["regions"]["poly_a"] if m["side_a"]["asset_id"] == a3["asset_id"] else m["regions"]["poly_b"], float)
    axF.add_patch(MplPoly(fp, closed=True, facecolor=BLUE, alpha=0.25, edgecolor="#7FB0FF", linewidth=1.6))
    axF.add_patch(Rectangle((0, 0), wF - 1, hF - 1, fill=False, ec="#C9D1DE", lw=0.8))
    ext = 150
    axC = fit_axes(fig, (0.225, 0.0, 0.70, 1.0), (wC + 2 * ext) / (hC + 1.5 * ext))
    axC.imshow(rgb(C), extent=(0, wC, hC, 0), interpolation="antialiased")
    axC.add_patch(Rectangle((0, 0), wC - 1, hC - 1, fill=False, ec="#C9D1DE", lw=0.8))
    axC.add_patch(MplPoly(corners, closed=True, facecolor=RED, alpha=0.13, edgecolor=RED, linewidth=1.6, linestyle=(0, (5, 3))))
    axC.add_patch(MplPoly(grow(4), closed=True, facecolor=GREEN, alpha=0.30, edgecolor="none"))
    axC.add_patch(MplPoly(hull, closed=True, facecolor="none", edgecolor=GREEN, linewidth=1.8))
    axC.scatter(pc[::3, 0], pc[::3, 1], s=2.5, c="white", linewidths=0, alpha=0.7)
    axC.set_xlim(-ext, wC + ext); axC.set_ylim(hC + ext, -ext * 0.5)
    ax = fig.add_axes([0.735, 0.12, 0.26, 0.78])
    vals = [r[1] or 0 for r in res]
    ax.bar(range(len(res)), vals, color=[RED if v < 0.8 else GREEN for v in vals], width=0.62)
    ax.axhline(0.8, color=NAVY, lw=1, linestyle=(0, (3, 2)))
    for i, (lab, v, n) in enumerate(res):
        ax.text(i, 0.03, "—" if v is None else f"{v:.2f}", ha="center", fontsize=9, color="white", fontweight="bold")
        ax.text(i, -0.075, lab, ha="center", fontsize=7.5, color=NAVY)
    ax.text(len(res) - 0.45, 0.83, "NCC 闸 0.80", fontsize=7.5, color=NAVY, ha="right")
    ax.set_ylim(0, 1.08); ax.set_xlim(-0.6, len(res) - 0.4); ax.set_xticks([]); ax.set_yticks([0, 0.5, 1.0]); ax.tick_params(labelsize=7.5, length=0, colors=MUTED)
    for sp in ax.spines.values():
        sp.set_visible(False)
    fig.savefig(OUT / "fig_cross_region.png", dpi=DPI, bbox_inches="tight", pad_inches=0.04, facecolor="white"); plt.close(fig)
    dump("fig_cross_region.json", dict(inl=m["geometry"]["inliers"], ncc=m["similarity"]["ncc"], res=res))


# ---------------------------------------------------------------- 7. 3 通道 × 3 变体
def fig_channels():
    a = asset("Fig1_荧光网格"); im = read_bgr(a["path"])
    crop = im[653:774, 425:682]                          # Merge/CUMS 面板（三色）
    h, w = crop.shape[:2]; ar = w / h; U = 2.2
    fig = plt.figure(figsize=(3 * U * ar + 0.2, 3 * U + 0.2)); fw, fh = fig.get_size_inches()
    for r, ch in enumerate("BGR"):
        for c, v in enumerate((crop, cv2.flip(crop, 1), cv2.flip(crop, 0))):
            x = 0.1 + c * (U * ar + 0.05); y = fh - 0.1 - (r + 1) * U - r * 0.05
            ax = fit_axes(fig, (x / fw, y / fh, (x + U * ar) / fw, (y + U) / fh), ar)
            tint = np.zeros((h, w, 3), np.float32); tint[..., r] = channel(v, ch)
            ax.imshow(tint.astype(np.uint8)[:, :, ::-1] / 255, vmin=0, vmax=1, interpolation="antialiased")
            ax.add_patch(Rectangle((0, 0), w - 1, h - 1, fill=False, ec="#C9D1DE", lw=0.6))
    save(fig, "fig_channels.png")


# ---------------------------------------------------------------- 8. 库检索：局部裁剪 → 溯源 32MP 原图
def fig_lib_trace(qdir="run_q_C"):
    R = json.load(open(W / qdir / "results.json", encoding="utf-8"))
    q = R["assets"][0]; Q = read_bgr(q["path"])
    best = max((m for m in R["matches"] if m["verdict"]["level"] == "verified" and m["side_b"]["asset"]["width"] > 5000), key=lambda m: m["geometry"]["inliers"])
    lib = best["side_b"]["asset"]; L = read_bgr(lib["path"]); hL, wL = L.shape[:2]
    sc = 1500 / max(hL, wL); Ls = cv2.resize(L, (int(wL * sc), int(hL * sc)), interpolation=cv2.INTER_AREA)
    s = np.array(best["evidence"]["matches_sample"], float).reshape(-1, 4)
    pa = np.array(best["regions"]["poly_a"], float); pb = np.array(best["regions"]["poly_b"], float) * sc
    hq, wq = Q.shape[:2]
    H = 4.2; wq_in = H * wq / hq; wL_in = H * (wL / hL); GAP = 0.9
    fig = plt.figure(figsize=(wq_in + GAP + wL_in, H)); fw, fh = fig.get_size_inches()
    axq = fit_axes(fig, (0.0, 0, wq_in / fw, 1), wq / hq)
    axl = fit_axes(fig, ((wq_in + GAP) / fw, 0, (wq_in + GAP + wL_in) / fw, 1), wL / hL)
    axq.imshow(rgb(Q), extent=(0, wq, hq, 0), interpolation="antialiased")
    axl.imshow(rgb(Ls), extent=(0, wL * sc, hL * sc, 0), interpolation="antialiased")
    axl.add_patch(MplPoly(pb, closed=True, facecolor=AMBER, alpha=0.14, edgecolor="none"))
    axl.add_patch(MplPoly(pb, closed=True, facecolor="none", edgecolor=AMBER, linewidth=1.8))
    x, y, w, h = cv2.boundingRect(pb.astype(np.int32)); mg = 46
    axl.add_patch(Rectangle((x - mg, y - mg), w + 2 * mg, h + 2 * mg, fill=False, ec="white", lw=1.0, linestyle=(0, (2, 2))))
    fig.canvas.draw()
    def to_fig(ax, px, py):
        bb = ax.get_window_extent(); xmin, xmax = ax.get_xlim(); ymin, ymax = ax.get_ylim()
        return bb.x0 + (px - xmin) / (xmax - xmin) * bb.width, bb.y0 + (py - ymin) / (ymax - ymin) * bb.height
    step = max(1, len(s) // 36)
    for x1, y1, x2, y2 in s[::step]:
        (xa, ya), (xb, yb) = to_fig(axq, x1, y1), to_fig(axl, x2 * sc, y2 * sc)
        fig.add_artist(plt.Line2D([xa / (fw * DPI), xb / (fw * DPI)], [ya / (fh * DPI), yb / (fh * DPI)], transform=fig.transFigure, color=AMBER, lw=0.6, alpha=0.55))
    save(fig, "fig_lib_trace.png")
    info = dict(q=f"{q['width']}×{q['height']}", lib=f"{wL}×{hL}", inl=best["geometry"]["inliers"], ncc=best["similarity"]["ncc"], votes=best["similarity"]["votes"],
                ov_b=best["regions"]["overlap_frac_b"], ann_ms=R["stats"]["ann_ms"], took_ms=R["stats"]["took_ms"], n_match=len(R["matches"]),
                n_verified=sum(1 for m in R["matches"] if m["verdict"]["level"] == "verified"))
    print("lib trace", info); dump("fig_lib_trace.json", info)


# ---------------------------------------------------------------- 9. 投影退化（扇形塌缩）示意
def fig_degenerate():
    rng = np.random.default_rng(7)
    fig = plt.figure(figsize=(9.6, 3.7)); ax = fig.add_axes([0, 0, 1, 1]); ax.axis("off")
    ax.set_xlim(0, 9.6); ax.set_ylim(3.7, 0)
    src = np.column_stack([rng.uniform(0.7, 3.5, 46), rng.uniform(0.7, 3.1, 46)])
    cen = np.array([7.5, 1.9]); tgt = cen + rng.normal(0, [0.2, 0.15], (46, 2))
    for (x, y) in ((0.35, 0.45), (5.45, 0.45)):
        ax.add_patch(Rectangle((x, y), 3.5, 2.9, fc="#EEF2F8", ec="#C9D1DE", lw=1.2))
    ax.add_patch(MplPoly(cv2.convexHull(tgt.astype(np.float32)).reshape(-1, 2), closed=True, fc=RED, alpha=0.14, ec=RED, lw=1.4))
    dens = cen + rng.normal(0, [0.5, 0.42], (520, 2))
    ax.scatter(dens[:, 0], dens[:, 1], s=3, c="#B9C3D4", zorder=1, linewidths=0)
    for p, q in zip(src, tgt):
        ax.add_patch(FancyArrowPatch(p, q, arrowstyle="-", color="#9AA8BF", lw=0.7, alpha=0.75, connectionstyle="arc3,rad=0.08", shrinkA=3, shrinkB=2))
    ax.scatter(src[:, 0], src[:, 1], s=16, c=BLUE, zorder=3, linewidths=0)
    ax.scatter(tgt[:, 0], tgt[:, 1], s=16, c=RED, zorder=3, linewidths=0)
    save(fig, "fig_degenerate.png")


# ---------------------------------------------------------------- 10. 取证证据图拼接（引擎直接输出）
def fig_forensic():
    a = asset("Fig8_局部复用"); ev = W / "run_gpu" / "evidence"
    ims = [read_bgr(a["path"]), rd(ev / f"ela_{a['asset_id']}.png"), rd(ev / f"noise_{a['asset_id']}.png")]
    h = 420; tiles = []
    for im in ims:
        if im.shape[2] == 4:
            im = cv2.cvtColor(im, cv2.COLOR_BGRA2BGR)
        tiles.append(cv2.resize(im, (int(im.shape[1] * h / im.shape[0]), h), interpolation=cv2.INTER_AREA if im.shape[0] > h else cv2.INTER_CUBIC))
    out = np.full((h, sum(t.shape[1] for t in tiles) + 24 * (len(tiles) - 1), 3), 255, np.uint8); x = 0
    for t in tiles:
        out[:, x:x + t.shape[1]] = t; x += t.shape[1] + 24
    cv2.imencode(".png", out)[1].tofile(str(OUT / "fig_forensic.png"))
    fl = [f for f in RES["flags"] if f["asset_id"] == a["asset_id"]][0]["flags"]
    dump("fig_forensic.json", dict(name=a["name"], flags=fl)); print("forensic", [(f["type"], f["confidence"]) for f in fl])


if __name__ == "__main__":
    which = sys.argv[1:] or ["mask", "robust", "gate", "grow", "cross", "channels", "degenerate", "lib", "forensic"]
    if "mask" in which:
        fig_mask()
    print("intra clusters", fig_intra("Fig1_荧光网格", "fig_intra.png"))
    if os.path.exists(W / "run_img1" / "results.json"):
        print("img1 clusters", fig_intra("图片1", "fig_intra_big.png", json.load(open(W / "run_img1" / "results.json", encoding="utf-8")), max_lines=45))
    for k, fn in (("robust", fig_robust), ("gate", fig_gate), ("grow", fig_grow), ("cross", fig_cross_region), ("channels", fig_channels),
                  ("degenerate", fig_degenerate), ("lib", fig_lib_trace), ("forensic", fig_forensic)):
        if k in which:
            fn()
