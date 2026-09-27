#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 特征库（可无限扩展架构）
==================================
把现有算法的"局部特征"变成可检索的矩阵数据，实现入库图片的局部相似/局部
重复快速比对。算法层零改动：本模块只做【候选召回】，最终判定仍走
selfdup_detect 的 SIFT+RANSAC+双闸 NCC+区域增长（结论可信度与实时比对一致）。

架构（水平分片 map-reduce，容量只受磁盘限制）：
  db_dir/
    meta.sqlite          元数据（SQLite；SQL 文本固定 + ? 参数绑定，可平移 PostgreSQL）
    shards/shard_0000/   向量分片：vectors.f16（原始 fp16 追加写）+ ids.i64
    shards/shard_0001/   分片写满（SHARD_MAX 向量数）自动追加，数量无上限
  查询 = 逐分片并行 ANN（map）→ 按 image_id 投票聚合（reduce）→ top-K 复验

召回漏斗：
  ① SHA-256 精确重复（唯一索引 O(1)）
  ② 逐分片 ANN 余弦近邻 → 每图"局部特征命中票数"（局部复制天然贡献成簇票）
  ③ top-K 用现有管线终验（几何+像素双闸+区域增长+抽样连线数据）

跨换色召回：入库存 B/G/R 三通道描述子（各截响应前 MAX_PER_CHANNEL），
查询时同法提取后跨通道搜索；镜像在查询时对翻转图再搜一遍。
批量 id→行映射用临时表 JOIN（固定 SQL + executemany 绑定，零拼接）。
升级路径：分片超阈值后由 vectors.f16 原地重建 IVF-PQ 压缩索引（1/16 磁盘），
接口不变。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np

sys.stdout.reconfigure(encoding="utf-8")
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import selfdup_detect as sd  # noqa: E402

try:
    import faiss  # 可选：缺失时退化为 numpy 分块暴力（同一接口）
except ImportError:
    faiss = None

DIM = 128
SHARD_MAX = 2_000_000          # 每分片向量上限；超限自动开新分片
MAX_PER_CHANNEL = 3000         # 每图每通道入库描述子上限（按响应排序）
COS_THR = 0.90                 # ANN 命中判为同一局部特征的余弦阈值
MIN_VOTES = 8                  # 低于此票数不进终验候选


def _norm(desc: np.ndarray) -> np.ndarray:
    d = desc.astype(np.float32).copy()
    n = np.linalg.norm(d, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return d / n


# ---------------------------------------------------------------- 元数据（SQLite；SQL 文本全部固定 + ? 绑定）

_SCHEMA = """
CREATE TABLE IF NOT EXISTS images(
    image_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sha256 TEXT NOT NULL UNIQUE,
    name TEXT, path TEXT, src_file TEXT, src_kind TEXT,
    width INTEGER, height INTEGER, dhash INTEGER NOT NULL,
    n_desc INTEGER NOT NULL, shard INTEGER NOT NULL, added_at TEXT);
CREATE TABLE IF NOT EXISTS features(
    feature_id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL,
    x REAL, y REAL, scale REAL, response REAL, channel TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_features_image ON features(image_id);
CREATE TEMP TABLE IF NOT EXISTS tmp_ids(v INTEGER PRIMARY KEY);
"""

_COLS = ("image_id", "sha256", "name", "path", "src_file", "src_kind",
         "width", "height", "dhash", "n_desc", "shard")


class MetaDB:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.executescript(_SCHEMA)
        self.conn.commit()
        self._lock = threading.Lock()

    def add_image(self, rec: dict) -> int | None:
        with self._lock, self.conn:
            cur = self.conn.execute(
                "SELECT image_id FROM images WHERE sha256 = ?", (rec["sha256"],))
            row = cur.fetchone()
            if row:
                return None  # 已入库（幂等）
            cur = self.conn.execute(
                "INSERT INTO images(sha256,name,path,src_file,src_kind,width,height,"
                "dhash,n_desc,shard,added_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rec["sha256"], rec["name"], rec["path"], rec["src_file"],
                 rec["src_kind"], rec["width"], rec["height"], rec["dhash"],
                 rec["n_desc"], rec["shard"], rec["added_at"]))
            return int(cur.lastrowid)

    def add_features(self, image_id: int, kps: list[tuple], channel: str,
                     start_fid: int) -> None:
        with self._lock, self.conn:
            self.conn.executemany(
                "INSERT INTO features(feature_id,image_id,x,y,scale,response,channel)"
                " VALUES (?,?,?,?,?,?,?)",
                [(start_fid + i, image_id, float(k[0]), float(k[1]),
                  float(k[2]), float(k[3]), channel) for i, k in enumerate(kps)])

    def _fill_tmp(self, ids: list[int]) -> None:
        """把 id 集合灌进临时表（DELETE + executemany 占位符绑定）。"""
        self.conn.execute("DELETE FROM tmp_ids")
        self.conn.executemany("INSERT OR IGNORE INTO tmp_ids(v) VALUES (?)",
                              [(int(v),) for v in ids])

    def image_ids_for_features(self, fids: list[int]) -> dict[int, int]:
        with self._lock, self.conn:
            self._fill_tmp(fids)
            cur = self.conn.execute(
                "SELECT f.feature_id, f.image_id FROM features f "
                "JOIN tmp_ids t ON f.feature_id = t.v")
            return dict(cur.fetchall())

    def images_by_ids(self, ids: list[int]) -> dict[int, dict]:
        out: dict[int, dict] = {}
        with self._lock, self.conn:
            self._fill_tmp(ids)
            cur = self.conn.execute(
                "SELECT i.image_id, i.sha256, i.name, i.path, i.src_file, i.src_kind, "
                "i.width, i.height, i.dhash, i.n_desc, i.shard FROM images i "
                "JOIN tmp_ids t ON i.image_id = t.v")
            for row in cur.fetchall():
                out[row[0]] = dict(zip(_COLS, row))
        return out

    def sha256_hit(self, sha: str) -> dict | None:
        with self._lock:
            cur = self.conn.execute(
                "SELECT sha256, name, path, src_file, src_kind FROM images "
                "WHERE sha256 = ?", (sha,))
            row = cur.fetchone()
        return (dict(zip(("sha256", "name", "path", "src_file", "src_kind"), row))
                if row else None)

    def max_feature_id(self) -> int:
        with self._lock:
            cur = self.conn.execute(
                "SELECT COALESCE(MAX(feature_id), -1) FROM features")
            return int(cur.fetchone()[0])

    def update_ndesc(self, image_id: int, n: int):
        with self._lock, self.conn:
            self.conn.execute("UPDATE images SET n_desc = ? WHERE image_id = ?",
                              (n, image_id))


# ---------------------------------------------------------------- 向量分片

class Shard:
    """单个向量分片：vectors.f16 / ids.i64 追加写（O(1) 追加、memmap 读）。
    faiss 可用则内存建 IndexIDMap2+FlatIP（精确）；否则 numpy 分块暴力。
    分片目录由 FeatureStore 校验（必位于库 shards/ 之下）后创建。"""

    def __init__(self, sdir: Path, root: Path):
        sdir = sdir.resolve()
        root = root.resolve()
        if root not in sdir.parents:
            raise ValueError(f"分片路径越界: {sdir}")
        self.dir = sdir
        self.vfile = sdir / "vectors.f16"
        self.ifile = sdir / "ids.i64"
        sdir.mkdir(parents=True, exist_ok=True)
        self.vfile.touch(exist_ok=True)
        self.ifile.touch(exist_ok=True)
        self.count = self.ifile.stat().st_size // 8
        self._vecs_mm = (np.memmap(self.vfile, dtype=np.float16, mode="r",
                                   shape=(self.count, DIM)) if self.count else None)
        self._ids = (np.fromfile(self.ifile, dtype=np.int64) if self.count
                     else np.zeros(0, np.int64))
        self._findex = None
        if faiss is not None and self.count:
            self._findex = faiss.IndexIDMap2(faiss.IndexFlatIP(DIM))
            self._findex.add_with_ids(
                np.ascontiguousarray(self._vecs_mm, dtype=np.float32), self._ids)

    def append(self, vecs: np.ndarray, ids: np.ndarray) -> int:
        assert len(vecs) == len(ids)
        with open(self.vfile, "ab") as f:
            f.write(vecs.astype(np.float16).tobytes())
        with open(self.ifile, "ab") as f:
            f.write(ids.astype(np.int64).tobytes())
        if self._findex is not None:
            self._findex.add_with_ids(np.ascontiguousarray(vecs, dtype=np.float32),
                                      ids.astype(np.int64))
        elif faiss is not None:
            self._findex = faiss.IndexIDMap2(faiss.IndexFlatIP(DIM))
            self._findex.add_with_ids(np.ascontiguousarray(vecs, dtype=np.float32),
                                      ids.astype(np.int64))
        self.count += len(ids)
        self._ids = np.concatenate([self._ids, ids.astype(np.int64)])
        return len(ids)

    def search(self, q: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        """返回 (余弦分一维, feature_id 一维)。q 需已归一化。"""
        if self.count == 0:
            return np.zeros(0, np.float32), np.zeros(0, np.int64)
        if self._findex is not None:
            D, I = self._findex.search(q, min(k, self.count))
            return D.ravel(), I.ravel()
        out_d, out_i = [], []
        q32 = q.astype(np.float32)
        step = 65536
        for s in range(0, self.count, step):
            blk = np.asarray(self._vecs_mm[s:s + step], dtype=np.float32)
            sim = q32 @ blk.T
            kk = min(k, blk.shape[0])
            idx = np.argpartition(-sim, kk - 1, axis=1)[:, :kk]
            val = np.take_along_axis(sim, idx, axis=1)
            out_d.append(val.ravel())
            out_i.append(self._ids[s:s + step][idx].ravel())
        return (np.concatenate(out_d), np.concatenate(out_i))


class FeatureStore:
    def __init__(self, db_dir: Path):
        self.dir = Path(db_dir).resolve()
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "shards").mkdir(exist_ok=True)
        self.meta = MetaDB(self.dir / "meta.sqlite")
        self.shards: list[Shard] = []
        self._scan_shards()
        self._lock = threading.Lock()

    def _scan_shards(self):
        root = self.dir / "shards"
        for p in sorted(root.glob("shard_*")):
            if p.is_dir():
                self.shards.append(Shard(p, root))   # 越界即抛错
        if not self.shards:
            self.shards.append(Shard(root / "shard_0000", root))

    def _writable_shard(self) -> Shard:
        with self._lock:
            last = self.shards[-1]
            if last.count < SHARD_MAX:
                return last
            new = Shard(self.dir / "shards" / f"shard_{len(self.shards):04d}",
                        self.dir / "shards")
            self.shards.append(new)
            return new

    # ------------------------------------------------------------ 入库

    def add_file(self, src: Path) -> int:
        """图片或文档（复用引擎抽图）→ 局部特征入库。幂等（SHA-256 去重）。"""
        import copycatch_engine as ce
        src = Path(src).resolve()
        if not src.is_file():
            raise SystemExit(f"入库路径不存在: {src}")
        n = 0
        for rec in ce.extract_images(src, self.dir / "_tmp"):
            if self.add_image_record(rec):
                n += 1
        return n

    def add_image_record(self, rec: dict) -> bool:
        img = sd._imread_with_alpha(Path(rec["path"]))[0]
        if img is None:
            return False
        sha = hashlib.sha256(img.tobytes()).hexdigest()
        if self.meta.sha256_hit(sha):
            return False
        import copycatch_engine as ce
        sift = cv2.SIFT_create(nfeatures=8000, contrastThreshold=0.012,
                               edgeThreshold=12)
        keep = sd.exclusion_mask(img)
        chans = [(c, img[:, :, i]) for i, c in enumerate("BGR")
                 if img[:, :, i].std() >= 5]
        row = dict(sha256=sha, name=rec["name"], path=rec["path"],
                   src_file=rec["src_file"], src_kind=rec["src_kind"],
                   width=rec["width"], height=rec["height"],
                   dhash=ce._dhash(img), n_desc=0, shard=0,
                   added_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        shard = self._writable_shard()
        row["shard"] = self.shards.index(shard)
        image_id = self.meta.add_image(row)
        if image_id is None:
            return False
        fid = self.meta.max_feature_id() + 1
        segs = []  # (cname, kps, vecs)
        for cname, ch in chans:
            kp, de = sift.detectAndCompute(ch, None)
            if de is None or len(kp) < 4:
                continue
            sel = [i for i, k in enumerate(kp)
                   if keep[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
            if len(sel) < 4:
                continue
            sel.sort(key=lambda i: -kp[i].response)
            sel = sel[:MAX_PER_CHANNEL]
            segs.append((cname,
                         [(kp[i].pt[0], kp[i].pt[1], kp[i].size, kp[i].response)
                          for i in sel],
                         _norm(de[sel])))
        if segs:
            vecs = np.vstack([s[2] for s in segs])
            f0 = fid
            ids = np.arange(f0, f0 + len(vecs), dtype=np.int64)
            shard.append(vecs, ids)
            off = 0
            for cname, kps, vv in segs:
                self.meta.add_features(image_id, kps, cname, f0 + off)
                off += len(kps)
            self.meta.update_ndesc(image_id, int(len(vecs)))
        return True

    # ------------------------------------------------------------ 查询

    def _query_features(self, img: np.ndarray) -> list[tuple[str, np.ndarray]]:
        """查询图特征：三通道 + 水平镜像（镜像召回靠查询侧翻转重提取）。"""
        keep = sd.exclusion_mask(img)
        sift = cv2.SIFT_create(nfeatures=8000, contrastThreshold=0.012,
                               edgeThreshold=12)
        out = []
        for variant, im in (("d", img), ("m", cv2.flip(img, 1))):
            km = keep if variant == "d" else cv2.flip(keep, 1)
            for cname in ("B", "G", "R"):
                ch = im[:, :, "BGR".index(cname)]
                if ch.std() < 5:
                    continue
                kp, de = sift.detectAndCompute(ch, None)
                if de is None or len(kp) < 4:
                    continue
                sel = [i for i, k in enumerate(kp)
                       if km[int(k.pt[1] + 0.5), int(k.pt[0] + 0.5)]]
                if len(sel) < 4:
                    continue
                sel.sort(key=lambda i: -kp[i].response)
                sel = sel[:MAX_PER_CHANNEL]
                out.append((variant + cname, _norm(de[sel])))
        return out

    def search(self, query_path: Path, top_k: int = 10, verify: bool = True) -> dict:
        """以图查重：SHA 精确 → 分片 ANN 投票 → 现有管线终验。"""
        t0 = time.perf_counter()
        qpath = Path(query_path).resolve()
        img = sd._imread_with_alpha(qpath)[0]
        if img is None:
            raise SystemExit(f"无法读取查询图: {qpath}")
        result = dict(query=str(qpath), width=int(img.shape[1]),
                      height=int(img.shape[0]), exact=[], candidates=[],
                      verified=[], ann_ms=None, took_ms=None)
        sha = hashlib.sha256(img.tobytes()).hexdigest()
        hit = self.meta.sha256_hit(sha)
        if hit:
            result["exact"].append(hit)

        qfeats = self._query_features(img)
        nq = sum(len(q) for _, q in qfeats)
        qmat = np.vstack([q for _, q in qfeats])

        # map：逐分片并行 ANN
        def _one(shard: Shard):
            d, i = shard.search(qmat, 24)
            ok = d >= COS_THR
            return i[ok]
        with ThreadPoolExecutor(max_workers=min(8, len(self.shards))) as ex:
            hits = [r for r in ex.map(_one, self.shards) if len(r)]
        fid_hits = np.concatenate(hits) if hits else np.zeros(0, np.int64)
        votes: dict[int, set] = {}
        if len(fid_hits):
            fmap = self.meta.image_ids_for_features([int(v) for v in fid_hits])
            for fid in fid_hits:
                iid = fmap.get(int(fid))
                if iid is not None:
                    votes.setdefault(iid, set()).add(int(fid))
        scored = sorted(((len(v), iid) for iid, v in votes.items()), reverse=True)
        result["ann_ms"] = round((time.perf_counter() - t0) * 1000)
        imgs = self.meta.images_by_ids([iid for _, iid in scored[:top_k * 2]])
        for nv, iid in scored[:top_k * 2]:
            r = imgs.get(iid)
            if not r:
                continue
            result["candidates"].append(dict(
                image_id=iid, name=r["name"], src_file=r["src_file"],
                src_kind=r["src_kind"], votes=nv,
                score=round(nv / max(min(nq, r["n_desc"] or 1), 1), 3)))

        # reduce：top-K 终验（几何+像素双闸+区域增长，算法零改动）
        if verify:
            for cand in result["candidates"]:
                if cand["votes"] < MIN_VOTES or len(result["verified"]) >= top_k:
                    continue
                cimg = sd._imread_with_alpha(Path(imgs[cand["image_id"]]["path"]))[0]
                if cimg is None:
                    continue
                res = _verify_pair(img, cimg)
                if res:
                    res.update(image_id=cand["image_id"], name=cand["name"],
                               path=imgs[cand["image_id"]]["path"],
                               src_file=cand["src_file"], src_kind=cand["src_kind"],
                               votes=cand["votes"])
                    result["verified"].append(res)
        result["took_ms"] = round((time.perf_counter() - t0) * 1000)
        return result


def _verify_pair(imgA: np.ndarray, imgB: np.ndarray) -> dict | None:
    """两图终验：与引擎 similar_pair 同一套闸（RANSAC+双闸 NCC+区域增长）。"""
    sift = cv2.SIFT_create(nfeatures=20000, contrastThreshold=0.012,
                           edgeThreshold=12)
    ca, cb = sd.best_channel(imgA), sd.best_channel(imgB)
    kp, de = sift.detectAndCompute(ca, None)
    kp2, de2 = sift.detectAndCompute(cb, None)
    if de is None or de2 is None or len(kp) < 16 or len(kp2) < 16:
        return None
    hA, wA = ca.shape[:2]
    hB, wB = cb.shape[:2]
    ptsA = np.float32([k.pt for k in kp])
    ptsB = np.float32([k.pt for k in kp2])
    min_dist = max(16.0, 0.015 * float(np.hypot(wA, hA)))
    ia, ib, rt = sd._cross_self_match(de, ptsA, de2, ptsB, min_dist)
    cls = sd._extract_clusters(ia, ib, rt, ptsA, ptsB, (hA, wA), wB, hB,
                               'direct', float(np.hypot(wA, hA)), 16)
    for c in cls:
        if c["inliers"] < 16:
            continue
        cornersA = np.array([[0, 0], [wA, 0], [wA, hA], [0, hA]], np.float32)
        cornersB = np.array([[0, 0], [wB, 0], [wB, hB], [0, hB]], np.float32)
        Minv = sd.invert_model(c["M"])
        if Minv is None:
            continue
        polyB = sd.clip_poly_rect(sd.transform_points(c["M"], cornersA), wB, hB)
        polyA = sd.clip_poly_rect(sd.transform_points(Minv, cornersB), wA, hA)
        if polyA is None or polyB is None:
            continue
        ncc, rank = sd.structure_correlations(ca, cb, c["M"], polyB)
        ok = ((ncc is not None and ncc >= 0.8)
              or (rank is not None and rank >= 0.85
                  and ncc is not None and ncc >= 0.5))
        if not ok:
            continue
        pgB = sd.grow_region(ca, cb, c["M"], polyB)
        pgA = sd.grow_region(cb, ca, Minv, polyA)
        if pgB is not None:
            polyB = pgB
        if pgA is not None:
            polyA = pgA
        step = max(1, len(c["p1"]) // 300)
        return dict(inliers=int(c["inliers"]), model=c["model"],
                    variant="direct",
                    ncc=None if ncc is None else round(ncc, 4),
                    rank=None if rank is None else round(rank, 4),
                    overlap_a=round(sd.poly_area(polyA) / (wA * hA), 4),
                    overlap_b=round(sd.poly_area(polyB) / (wB * hB), 4),
                    poly_a=[[float(v) for v in p] for p in polyA],
                    poly_b=[[float(v) for v in p] for p in polyB],
                    matches_sample=[[float(a[0]), float(a[1]),
                                     float(b[0]), float(b[1])]
                                    for a, b in zip(c["p1"][::step],
                                                    c["p2"][::step])][:300])
    return None


# ---------------------------------------------------------------- CLI

def main():
    ap = argparse.ArgumentParser(description="CopyCatch 特征库（可扩展检索）")
    ap.add_argument("--db", required=True, help="库目录")
    ap.add_argument("--add", help="入库：图片或文档路径/目录")
    ap.add_argument("--query", help="以图查重：图片路径")
    ap.add_argument("--top-k", type=int, default=8)
    ap.add_argument("--json-out", help="查询结果写入的 JSON 路径")
    args = ap.parse_args()
    store = FeatureStore(Path(args.db))
    if args.add:
        from copycatch_engine import IMG_EXTS, ZIP_DOC_EXTS
        exts = IMG_EXTS | set(ZIP_DOC_EXTS) | {".pdf", ".doc", ".ppt", ".xls"}
        p = Path(args.add).resolve()
        srcs = [q for q in sorted(p.rglob("*"))
                if q.is_file() and q.suffix.lower() in exts] if p.is_dir() else [p]
        n = 0
        for i, s in enumerate(srcs, 1):
            got = store.add_file(s)
            n += got
            print(f"[入库 {i}/{len(srcs)}] {s.name}: 新增 {got} 张图", flush=True)
        print(f"[完成] 共新增 {n} 张图（SHA 重复自动跳过）")
    if args.query:
        r = store.search(Path(args.query), args.top_k)
        text = json.dumps(r, ensure_ascii=False, indent=1)
        print(text)
        if args.json_out:
            Path(args.json_out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
