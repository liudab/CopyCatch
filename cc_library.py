#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CopyCatch 特征库 v2：来源单元分区（ARCHITECTURE.md §3.1，迁移阶段 4）
======================================================================
库目录布局（来源单元物理隔离——删除来源 = 删目录 + 清哈希行，其他来源
零接触）：

  <library_root>/
    library.json            # 清单缓存：来源摘要 + next_image_id（权威：
                           #   image_id 单调分配不回收，删除来源后也不复用；
                           #   丢失时 verify() 以 max(seen)+1 重建，极端情况
                           #   下 id 复用只影响审计不影响正确性）
    global/hashes.sqlite    # 唯一跨来源文件：(sha256, source_id) 联合唯一
                           #   ——跨来源同图并存（不同文献引用同一图本身
                           #   是有价值的命中）；精确查询/幂等判定用
    sources/
      <source_id>/
        source.json         # 来源元数据 + 图片清单（ImageAsset + ProbeLocator
                           #   含 page/media_name/byte_span + low_info + media 路径）
        vectors/shard_NNNN/ # vectors.f16 + imgids.i64（特征向量 → 全局 image_id
                           #   直接映射；投票聚合无需查表，取代旧版 sqlite
                           #   features 表）
        media/              # 像素副本（保 alpha PNG）——库自足，原文件移走
                           #   仍可终验与渲染；随来源删除一起消失

一次导入 = 一个来源单元（或向既有来源追加）；入库只做解析+掩膜+特征，
不做匹配。检索漏斗：哈希精确（全部来源）→ 逐来源分片 ANN 投票 →
共享管线终验（cc_features 掩膜 + copycatch_engine.similar_pair）→
MatchResult(kind=library)，命中侧带完整追溯链 source_unit → 文件 →
位置 → 区域。低信息图入库只存哈希/全局层（n_desc=0），exact 仍可命中。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import cv2

import selfdup_detect as sd
import cc_model as ccm
import cc_config as ccc
import cc_features as ccf
import cc_perf as ccp
import cc_diskcache as ccd

try:
    import faiss  # 可选：缺失退化为 numpy 分块暴力（同一接口）
except ImportError:
    faiss = None

DIM = 128
LIB_VERSION = "2.0"


def _emit(stage: str, progress: float, message: str = ""):
    """进度走引擎的 stdout JSON-lines 协议（引擎进程内可见）；独立 CLI
    调用时静默降级为 print。"""
    try:
        import copycatch_engine as ce
        ce.emit(stage, progress, message)
    except Exception:                                  # noqa: BLE001
        print(f"[{stage}] {message}", flush=True)


# ---------------------------------------------------------------- 向量分片

class Shard:
    """单来源的向量分片：vectors.f16 + imgids.i64 追加写（O(1) 追加、
    memmap 读）。faiss 可用则内存 IndexIDMap2+FlatIP（精确余弦，id=全局
    image_id）；缺失退化 numpy 分块暴力。分片属于单个来源单元。"""

    def __init__(self, sdir: Path):
        self.dir = sdir
        self.vfile = sdir / "vectors.f16"
        self.ifile = sdir / "imgids.i64"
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

    def append(self, vecs: np.ndarray, imgids: np.ndarray) -> int:
        assert len(vecs) == len(imgids)
        if not len(vecs):
            return 0
        with open(self.vfile, "ab") as f:
            f.write(vecs.astype(np.float16).tobytes())
        with open(self.ifile, "ab") as f:
            f.write(imgids.astype(np.int64).tobytes())
        self.count += len(imgids)
        self._ids = (np.concatenate([self._ids, imgids.astype(np.int64)])
                     if self._ids.size else imgids.astype(np.int64))
        # memmap 不会自动扩展——必须重开（否则 numpy 兜底路径读不到新向量，
        # 旧版 copycatch_db 的潜伏 bug，此处修掉）
        self._vecs_mm = np.memmap(self.vfile, dtype=np.float16, mode="r",
                                  shape=(self.count, DIM))
        if self._findex is not None:
            self._findex.add_with_ids(
                np.ascontiguousarray(vecs, dtype=np.float32),
                imgids.astype(np.int64))
        elif faiss is not None:
            self._findex = faiss.IndexIDMap2(faiss.IndexFlatIP(DIM))
            self._findex.add_with_ids(
                np.ascontiguousarray(self._vecs_mm, dtype=np.float32),
                self._ids)
        return len(vecs)

    def close(self):
        """释放 memmap（Windows 下未释放的 memmap 会锁住文件，删除来源
        时 rmtree 直接 PermissionError——实测教训）。"""
        self._vecs_mm = None
        self._findex = None

    def search(self, q: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        """返回 (余弦分, 全局 image_id)，形状 (nq, k)；q 需已 L2 归一化。
        numpy 兜底路径多块时跨块取 top-k，保证输出形状一致（投票按
        (查询特征, 图) 对去重，形状规整是前提）。"""
        nq = q.shape[0]
        if self.count == 0 or nq == 0:
            return np.zeros((nq, 0), np.float32), np.zeros((nq, 0), np.int64)
        kk = min(k, self.count)
        if self._findex is not None:
            D, I = self._findex.search(q, kk)
            return D, I
        q32 = q.astype(np.float32)
        best_d = None
        best_i = None
        step = 65536
        for s in range(0, self.count, step):
            blk = np.asarray(self._vecs_mm[s:s + step], dtype=np.float32)
            sim = q32 @ blk.T
            kb = min(kk, blk.shape[0])
            idx = np.argpartition(-sim, kb - 1, axis=1)[:, :kb]
            val = np.take_along_axis(sim, idx, axis=1)
            ids = self._ids[s:s + step][idx]
            if best_d is None:
                best_d, best_i = val, ids
            else:
                best_d = np.concatenate([best_d, val], axis=1)
                best_i = np.concatenate([best_i, ids], axis=1)
                sel = np.argpartition(-best_d, kk - 1, axis=1)[:, :kk]
                best_d = np.take_along_axis(best_d, sel, axis=1)
                best_i = np.take_along_axis(best_i, sel, axis=1)
        return best_d, best_i


# ---------------------------------------------------------------- 来源单元

class Source:
    """一个来源单元：source.json + vectors/ + media/。追加导入 = 源内
    追加分片/新开分片 + source.json 增行，不动其他来源。"""

    def __init__(self, sdir: Path, root: Path):
        sdir = sdir.resolve()
        if root.resolve() not in sdir.parents:
            raise ValueError(f"来源路径越界: {sdir}")
        self.dir = sdir
        self.meta_path = sdir / "source.json"
        if self.meta_path.exists():
            self.meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
        else:
            self.meta = dict(source_id=sdir.name, name=sdir.name, note="",
                             created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                             updated_at="", imports=[], images=[])
        (sdir / "media").mkdir(parents=True, exist_ok=True)
        self.shards: list[Shard] = []
        for p in sorted((sdir / "vectors").glob("shard_*")) if (sdir / "vectors").exists() else []:
            if p.is_dir():
                self.shards.append(Shard(p))
        if not self.shards:
            self.shards.append(Shard(sdir / "vectors" / "shard_0000"))

    @property
    def source_id(self) -> str:
        return self.meta["source_id"]

    def save(self):
        self.meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.meta, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(self.meta_path)

    def writable_shard(self, shard_max: int) -> Shard:
        last = self.shards[-1]
        if last.count < shard_max:
            return last
        self.shards.append(Shard(self.dir / "vectors"
                                 / f"shard_{len(self.shards):04d}"))
        return self.shards[-1]

    def append_features(self, image_id: int, segs: list, shard_max: int) -> int:
        if not segs:
            return 0
        vecs = np.vstack([s[2] for s in segs])
        imgids = np.full(len(vecs), image_id, np.int64)
        self.writable_shard(shard_max).append(vecs, imgids)
        return len(vecs)

    def close(self):
        for sh in self.shards:
            sh.close()


# ---------------------------------------------------------------- 库

class Library:
    def __init__(self, root: Path, cfg: dict | None = None):
        self.cfg = ccc.load_config(cfg)
        self.dir = Path(root).resolve()
        (self.dir / "sources").mkdir(parents=True, exist_ok=True)
        (self.dir / "global").mkdir(exist_ok=True)
        self.meta_path = self.dir / "library.json"
        self._lock = threading.Lock()
        self._hash_conn = sqlite3.connect(str(self.dir / "global/hashes.sqlite"),
                                          check_same_thread=False)
        self._hash_conn.executescript(
            "CREATE TABLE IF NOT EXISTS hashes("
            " sha256 TEXT NOT NULL, source_id TEXT NOT NULL, "
            " image_id INTEGER NOT NULL, PRIMARY KEY(sha256, source_id));"
            "CREATE INDEX IF NOT EXISTS idx_sha ON hashes(sha256);")
        self._hash_conn.commit()
        self.sources: dict[str, Source] = {}
        self.manifest: dict = dict(version=LIB_VERSION, next_image_id=1,
                                   sources={})
        self._scan()
        self._load_manifest()

    # ------------------------------------------------------------ 结构

    def _scan(self):
        for p in sorted((self.dir / "sources").iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                src = Source(p, self.dir / "sources")
                self.sources[src.source_id] = src

    def _load_manifest(self):
        if self.meta_path.exists():
            try:
                self.manifest = json.loads(self.meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.verify(quiet=True)
        else:
            self.verify(quiet=True)
        # next_image_id 权威性：绝不小于已见 image_id+1
        seen = [im["image_id"] for s in self.sources.values()
                for im in s.meta["images"]]
        self.manifest["next_image_id"] = max(
            int(self.manifest.get("next_image_id", 1)),
            (max(seen) + 1) if seen else 1)

    def _save_manifest(self):
        self.manifest["sources"] = {
            sid: dict(name=s.meta["name"],
                      images=len(s.meta["images"]),
                      features=sum(sh.count for sh in s.shards),
                      updated_at=s.meta["updated_at"])
            for sid, s in self.sources.items()}
        tmp = self.meta_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.manifest, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(self.meta_path)

    def _alloc_image_id(self) -> int:
        with self._lock:
            iid = int(self.manifest["next_image_id"])
            self.manifest["next_image_id"] = iid + 1
            return iid

    def _image_index(self) -> dict[int, tuple[Source, dict]]:
        out = {}
        for s in self.sources.values():
            for im in s.meta["images"]:
                out[im["image_id"]] = (s, im)
        return out

    # ------------------------------------------------------------ 建库（builder）

    def import_input(self, input_path, name: str | None = None,
                     target_source_id: str | None = None) -> dict:
        """一次导入 = 新建来源单元（或向 target_source_id 追加）。
        幂等：(sha, source) 已存在则跳过；跨来源同图并存。"""
        import copycatch_engine as ce
        src_path = Path(input_path).resolve()
        if not src_path.exists():
            raise SystemExit(f"导入路径不存在: {src_path}")
        exts = (ce.IMG_EXTS | set(ce.ZIP_DOC_EXTS)
                | {".pdf", ".doc", ".ppt", ".xls"})
        files = ([q for q in sorted(src_path.rglob("*"))
                  if q.is_file() and q.suffix.lower() in exts]
                 if src_path.is_dir() else [src_path])

        if target_source_id:
            source = self.sources.get(target_source_id)
            if source is None:
                raise SystemExit(f"目标来源不存在: {target_source_id}")
        else:
            sid = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            source = Source(self.dir / "sources" / sid, self.dir / "sources")
            source.meta["name"] = name or src_path.name
            self.sources[source.source_id] = source
            source.save()

        tmp = source.dir / ".tmp_import"
        if tmp.exists():
            shutil.rmtree(tmp)
        added, import_rec = 0, dict(path=str(src_path),
                                    timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
                                    files=len(files), images_added=0)
        existing_shas = {im["sha256"] for im in source.meta["images"]}
        threads = self.cfg["perf"]["threads"] or ccp.auto_threads()
        shard_max = self.cfg["db"]["shard_max"]
        for fi, f in enumerate(files, 1):
            _emit("stage", fi / (len(files) + 1), f"入库 {fi}/{len(files)}: {f.name}")
            recs = ce.extract_images(f, tmp)
            # 计算趟（掩膜+特征+dhash）逐图并行——cv2/numpy 释放 GIL、逐记录
            # 独立无 RNG；像素只在线程内使用即释放。写入趟串行保序：image_id
            # 分配、分片追加、sqlite 与 source.json 的顺序与串行版一致。
            snapshot_shas = set(existing_shas)

            def _prep(rec):
                img, alpha = sd._imread_with_alpha(Path(rec["path"]))
                if img is None:
                    return None
                sha = hashlib.sha256(img.tobytes()).hexdigest()
                if sha in snapshot_shas:   # 来源内幂等；跨来源并存（不查全局）
                    return None
                mi = ccf.natural_mask(img, alpha, self.cfg)
                segs = ccf.local_for_index(img, alpha, self.cfg,
                                           mirror=False, mi=mi)
                return dict(rec=rec, sha=sha, mi=mi, segs=segs,
                            dhash=ccf.dhash(img))
            preps = [p for p in ccp.map_lim(_prep, recs, threads) if p]
            for prep in preps:
                rec, sha = prep["rec"], prep["sha"]
                mi, segs = prep["mi"], prep["segs"]
                image_id = self._alloc_image_id()
                # 媒体副本落位：image_id 命名防冲突，tmp 清理防孤儿
                stem = Path(rec["name"]).stem or f"img{image_id:05d}"
                media_name = f"img{image_id:05d}_{stem}.png"
                media_dst = source.dir / "media" / media_name
                Path(rec["path"]).replace(media_dst)
                n_desc = source.append_features(image_id, segs, shard_max)
                source.meta["images"].append(dict(
                    image_id=image_id, sha256=sha, name=rec["name"],
                    src_kind=rec["src_kind"], width=rec["width"],
                    height=rec["height"], dhash=prep["dhash"],
                    n_desc=n_desc, low_info=mi["low_info"],
                    natural_ratio=mi["ratios"]["natural_ratio"],
                    locator=rec["locator"], media="media/" + media_name,
                    fkey=rec.get("fkey")))
                with self._hash_conn:
                    self._hash_conn.execute(
                        "INSERT OR IGNORE INTO hashes(sha256, source_id, image_id) "
                        "VALUES (?,?,?)", (sha, source.source_id, image_id))
                existing_shas.add(sha)
                added += 1
        import_rec["images_added"] = added
        source.meta["imports"].append(import_rec)
        source.save()
        if tmp.exists():
            shutil.rmtree(tmp)
        self._save_manifest()
        return dict(source_id=source.source_id, name=source.meta["name"],
                    added=added, **self.stats())

    def close(self):
        """释放全部来源的 memmap（删除单个来源前只需 close 该来源）。"""
        for s in self.sources.values():
            s.close()

    # ------------------------------------------------------------ 管理（manager）

    def remove_source(self, source_id: str) -> dict:
        """删除来源 = 删目录 + 清哈希行。其他来源文件零接触（物理隔离）。
        删除前先释放该来源全部 memmap（Windows 文件锁），删除失败时
        恢复注册并报错（不留半删状态）。"""
        source = self.sources.get(source_id)
        if source is None:
            raise SystemExit(f"来源不存在: {source_id}")
        source.close()
        try:
            shutil.rmtree(source.dir)
        except PermissionError as e:
            # 恢复内存注册（磁盘未动，状态一致），交由上层报错
            raise SystemExit(f"删除来源失败（文件被占用，关闭占用进程后重试）: {e}")
        del self.sources[source_id]
        with self._hash_conn:
            self._hash_conn.execute("DELETE FROM hashes WHERE source_id = ?",
                                    (source_id,))
        self._save_manifest()
        return dict(removed=source_id, **self.stats())

    def stats(self) -> dict:
        return dict(sources=len(self.sources),
                    images=sum(len(s.meta["images"]) for s in self.sources.values()),
                    features=sum(sh.count for s in self.sources.values()
                                 for sh in s.shards),
                    next_image_id=self.manifest["next_image_id"])

    def list_sources(self) -> list[dict]:
        out = []
        for s in self.sources.values():
            out.append(dict(source_id=s.source_id, name=s.meta["name"],
                            note=s.meta["note"],
                            created_at=s.meta["created_at"],
                            updated_at=s.meta["updated_at"],
                            files=len({(im["locator"] or {}).get("file_path")
                                       for im in s.meta["images"]}),
                            images=len(s.meta["images"]),
                            low_info=sum(1 for im in s.meta["images"]
                                         if im.get("low_info")),
                            features=sum(sh.count for sh in s.shards),
                            disk_mb=round(sum(
                                f.stat().st_size for f in s.dir.rglob("*")
                                if f.is_file()) / 1e6, 1)))
        return out

    def source_detail(self, source_id: str) -> dict:
        """来源详情：图片网格数据（追溯链 + 媒体路径，GUI 缩略图用）。"""
        s = self.sources.get(source_id)
        if s is None:
            raise SystemExit(f"来源不存在: {source_id}")
        images = []
        for im in s.meta["images"]:
            d = self._asset_inline(s, im) | dict(
                n_desc=im["n_desc"], dhash=im["dhash"], media=im["media"])
            images.append(d)
        return dict(source_id=s.source_id, name=s.meta["name"],
                    note=s.meta["note"], created_at=s.meta["created_at"],
                    imports=s.meta["imports"], images=images)

    def verify(self, quiet: bool = False) -> dict:
        """一致性校验：由扫描重建 manifest 摘要；哈希表 ↔ source.json 对账。"""
        problems = []
        seen = []
        for s in self.sources.values():
            for im in s.meta["images"]:
                seen.append(im["image_id"])
                if not (s.dir / im["media"]).is_file():
                    problems.append(f"媒体缺失: {s.source_id}/{im['media']}")
        rows = self._hash_conn.execute(
            "SELECT sha256, source_id, image_id FROM hashes").fetchall()
        by_source = {(sha, sid): iid for sha, sid, iid in rows}
        for s in self.sources.values():
            for im in s.meta["images"]:
                if by_source.get((im["sha256"], s.source_id)) != im["image_id"]:
                    problems.append(
                        f"哈希表不一致: {s.source_id} img{im['image_id']}")
        known = {(im["sha256"], s.source_id)
                 for s in self.sources.values() for im in s.meta["images"]}
        orphans = [r for r in rows if (r[0], r[1]) not in known]
        for sha, sid, iid in orphans:
            problems.append(f"孤儿哈希行: {sid} img{iid}")
        if not quiet:
            _emit("info", 0, f"校验完成：{len(problems)} 个问题"
                  + ("" if problems else "（一致）"))
        return dict(ok=not problems, problems=problems,
                    rebuilt_next_image_id=max(seen) + 1 if seen else 1,
                    **self.stats())

    # ------------------------------------------------------------ 检索（searcher）

    def _asset_inline(self, source: Source, im: dict) -> dict:
        loc = dict(im["locator"] or {})
        loc["source_unit_id"] = source.source_id
        return dict(asset_id=None, name=im["name"],
                    path=str(source.dir / im["media"]),
                    width=im["width"], height=im["height"],
                    sha256=im["sha256"], low_info=im.get("low_info"),
                    natural_ratio=im.get("natural_ratio"),
                    locator=loc, src_file=loc.get("file_path"),
                    src_kind=loc.get("file_kind"),
                    source_name=source.meta["name"])

    def search(self, query_path, top_k: int | None = None,
               verify: bool = True, ncc_thr: float | None = None,
               min_inliers: int | None = None) -> dict:
        """以图查重：哈希精确（全部来源）→ 逐来源 ANN 投票 → 共享终验。
        输出 schema v2（kind=library），命中侧内联资产带完整追溯链。"""
        import copycatch_engine as ce
        top_k = top_k or self.cfg["candidates"]["top_k"]
        v = self.cfg["verify"]
        ncc_thr = v["ncc_thr"] if ncc_thr is None else ncc_thr
        min_inliers = v["min_inliers"] if min_inliers is None else min_inliers
        rank_offset, cos_thr = v["rank_offset"], self.cfg["db"]["cos_thr"]
        min_votes, ann_k = self.cfg["db"]["min_votes"], self.cfg["db"]["ann_k"]
        t0 = time.perf_counter()
        qpath = Path(query_path).resolve()
        img, alpha = sd._imread_with_alpha(qpath)
        if img is None:
            raise SystemExit(f"无法读取查询图: {qpath}")
        sha = hashlib.sha256(img.tobytes()).hexdigest()
        qasset = dict(asset_id=0, name=qpath.name, path=str(qpath),
                      width=int(img.shape[1]), height=int(img.shape[0]),
                      sha256=sha, low_info=None, natural_ratio=None,
                      locator=ccm.make_locator(str(qpath), "image"),
                      src_file=str(qpath), src_kind="image")
        side_q = ccm.make_side(0)
        matches: list[dict] = []
        candidates: list[dict] = []

        # ① 哈希精确：同图在多个来源 → 每来源一条身份命中
        idx = self._image_index()
        for _sha, sid, iid in self._hash_conn.execute(
                "SELECT sha256, source_id, image_id FROM hashes WHERE sha256 = ?",
                (sha,)):
            source, im = idx.get(iid, (None, None))
            if source is None:
                continue
            matches.append(ccm.make_exact_match(
                "library", side_q,
                ccm.make_side(None, self._asset_inline(source, im)),
                qasset["width"], qasset["height"], im["width"], im["height"],
                self_hit=True, result_id=f"l{len(matches)}"))

        # ② 查询特征（含镜像变体；低信息查询图 segs=[]，仅哈希层可用）
        mi = ccf.natural_mask(img, alpha, self.cfg)
        segs = ccf.local_for_index(img, alpha, self.cfg, mirror=True, mi=mi)
        nq = sum(len(s[2]) for s in segs)
        qmat = np.vstack([s[2] for s in segs]) if segs else np.zeros((0, DIM), np.float32)

        # ③ map：逐来源并行 ANN → 按全局 image_id 合并计票。
        #    每票 = 一个查询特征（(查询特征, 图) 对去重——与旧版"每特征
        #    一票"语义一致，防单特征多向量灌票）
        nq_all = int(qmat.shape[0])

        def _one(source: Source):
            # 投票段向量化（P1-E）：旧版每个分片做
            #   np.stack([qidx, imgid], axis=1) → np.unique(axis=0)（二维 lexsort）
            #   → np.unique(imgid, return_counts) 的逐图 Python 循环。
            # 新版把 (查询特征, 图) 对编码成一维复合键 qidx*stride+imgid 做
            # np.unique（一维排序），再 np.unique(..., return_counts) 逐图计数：
            # 集合与计数语义逐位一致（每查询特征对每图最多 1 票），去掉二维
            # 去重排序；对源/分片数量大的库可线性扩展。image_id 全局唯一且
            # 非负（manifest 顺序分配），stride=int(max)+1 保证键单射；
            # qidx*stride 在 int64 范围内（nq 通常 ≤1e5、image_id ≤1e7）。
            votes: dict[int, int] = {}
            if nq_all == 0:
                return votes
            qall = np.arange(nq_all, dtype=np.int64)
            for sh in source.shards:
                if sh.count == 0:
                    continue
                d, i = sh.search(qmat, ann_k)      # (nq, k)
                ok = d >= cos_thr
                if not ok.any():
                    continue
                iid_ok = i[ok].astype(np.int64, copy=False)
                qidx = np.broadcast_to(qall[:, None], i.shape)[ok]
                stride = int(iid_ok.max()) + 1
                uniq = np.unique(qidx * stride + iid_ok)
                imgids, counts = np.unique(uniq % stride, return_counts=True)
                for imgid, cnt in zip(imgids.tolist(), counts.tolist()):
                    votes[int(imgid)] = votes.get(int(imgid), 0) + int(cnt)
            return votes
        all_votes: dict[int, int] = {}
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(self.sources)))) as ex:
            for votes in ex.map(_one, list(self.sources.values())):
                for iid, nv in votes.items():
                    all_votes[iid] = all_votes.get(iid, 0) + nv
        # 候选排序/tie 语义保持：票数降序；同票按 image_id 降序（reverse=True）。
        scored = sorted(((nv, iid) for iid, nv in all_votes.items()), reverse=True)
        ann_ms = round((time.perf_counter() - t0) * 1000)
        for nv, iid in scored[:top_k * 2]:
            source, im = idx.get(iid, (None, None))
            if source is None:
                continue
            candidates.append(dict(
                image_id=iid, source_id=source.source_id,
                source_name=source.meta["name"], name=im["name"],
                votes=nv, score=round(nv / max(min(nq, im["n_desc"] or 1), 1), 3)))

        # ④ reduce：top-K 终验（与单批同一套闸与掩膜）。分块并行：块内
        # 候选各自终验（互相独立；像素/特征缓存线程安全、GPU KNN 锁内
        # 串行、RANSAC 重启进进程池逐作业种子复位），块边界按候选序做
        # votes/n_verified 闸门与 matches 追加——输出与串行版逐位一致
        # （超闸候选的计算白做即弃，上限一个块）。
        n_verified = sum(1 for m in matches
                         if m["verdict"]["level"] == ccm.VERIFIED
                         and m["geometry"]["transform_type"] != "identity")
        if verify and qmat.shape[0]:
            perf = self.cfg["perf"]
            threads = perf["threads"] or ccp.auto_threads()
            use_cuda = ccp.use_cuda(perf["device"])
            runner = sd.dispatch_pair_restart
            disk = ccd.DiskFeatCache.open_default(
                perf["feat_disk_cache"], perf["disk_cache_mb"],
                perf["cache_dir"])
            feat_ns = ccf.cache_ns(self.cfg)
            pair_cache = ccf.PairFeatureCache(
                int(perf["feat_cache_mb"]) * 1_000_000,
                disk=disk, ns=feat_ns)
            qfkey = ccd.file_sha256(qpath)
            fa = ccf.pair_gate(img, self.cfg, mi, pair_cache, str(qpath),
                               fkey=qfkey)
            _fkeys: dict[str, str] = {}

            def _media_fkey(mkey: str, im: dict) -> str | None:
                fk = im.get("fkey")
                if fk:
                    return fk
                if mkey not in _fkeys:
                    try:
                        _fkeys[mkey] = ccd.file_sha256(mkey)
                    except OSError:
                        return None
                return _fkeys[mkey]

            def _one(cand):
                source, im = idx[cand["image_id"]]
                mkey = str(Path(source.dir) / im["media"])
                cimg, calpha = ccp.pixels(Path(mkey))
                if cimg is None or im.get("low_info"):
                    return None
                # 媒体副本保 RGBA：掩膜必须带 alpha（T28c——不带 alpha 时透明
                # 像素的 RGB 残值会让 natural_mask 把真区域 keep 打到 0，
                # 图片1 媒体副本实测 0.000 vs 0.350、真簇 159 内点消失）
                fb = ccf.pair_gate(
                    cimg, self.cfg, mi=ccf.natural_mask(cimg, calpha, self.cfg),
                    pair_cache=pair_cache, key=mkey, fkey=_media_fkey(mkey, im))
                if fa is None or fb is None:
                    return None
                up = 2 if (img.shape[0] * img.shape[1] < 400_000
                           and im["width"] * im["height"] < 400_000) else 1
                pairfeats = (pair_cache.bundle(str(qpath), img, fa[1], up,
                                               fkey=qfkey),
                             pair_cache.bundle(mkey, cimg, fb[1], up,
                                               fkey=_media_fkey(mkey, im)))
                payloads = ce.similar_pair_multi(
                    fa, fb, min_inliers, ncc_thr, rank_offset,
                    imgA=img, imgB=cimg, pairfeats=pairfeats,
                    use_cuda=use_cuda, runner=runner, threads=threads)
                built = []
                rej_taken = False
                produced = False
                for payload in payloads:
                    match = ccm.make_match(
                        "library", side_q,
                        ccm.make_side(None, self._asset_inline(source, im)),
                        model=payload["model"], variant=payload["variant"],
                        matrix=payload["matrix"], inliers=payload["inliers"],
                        ncc=payload["ncc"], rank_ncc=payload["rank"],
                        votes=cand["votes"],
                        poly_a=payload["poly_a"], poly_b=payload["poly_b"],
                        overlap_frac_a=payload["overlap_a"],
                        overlap_frac_b=payload["overlap_b"],
                        region_grown=payload["region_grown"],
                        matches_sample=payload["matches_sample"],
                        self_hit=(im["sha256"] == sha),
                        ncc_thr=ncc_thr, rank_offset=rank_offset,
                        extra={"verify_path": payload.get("verify_path", "")})
                    if match["verdict"]["level"] == ccm.VERIFIED:
                        built.append(("v", match))
                        produced = True
                    elif match["verdict"]["level"] == ccm.CANDIDATE:
                        built.append(("c", match))  # 候选同源：几何一致、相关中等
                        produced = True
                    elif not rej_taken:
                        rej_taken = True  # 每对只保留最优一条近失证据
                        built.append(("r", match))
                # 粗扫候选层（T28e）：SIFT 尺度范围外的高保真缩放副本
                # （≥4× 裁剪放大，重打分 ≥0.75）。注意：重度降采样的重
                # 渲染（如图片2 灰框 ~100px 同视野）与无关点云在像素层
                # 不可分（0.53 vs 0.5-0.6，模板/星座均无判别力），属语义
                # 层工作，本层有意不放行——宁缺毋滥。
                cs = None
                if not produced and cand["votes"] >= min_votes:
                    cs = _coarse_scan(img, cimg)
                return built, cs, cand, source, im

            def _append(res):
                built, cs, cand, source, im = res
                for _tag, match in built:
                    match["result_id"] = f"l{len(matches)}"
                    matches.append(match)
                    if _tag == "v":
                        n_verified_local[0] += 1
                if cs is not None:
                    wa = img.shape[0] * img.shape[1]
                    wb = im["width"] * im["height"]
                    pa = cs["poly_a"]
                    pb = cs["poly_b"]
                    m = ccm.make_match(
                        "library", side_q,
                        ccm.make_side(None, self._asset_inline(source, im)),
                        model="homography", variant="direct",
                        matrix=cs["matrix"].tolist(), inliers=0,
                        ncc=round(cs["score"], 4), rank_ncc=None,
                        votes=cand["votes"],
                        poly_a=[[float(v[0]), float(v[1])] for v in pa],
                        poly_b=[[float(v[0]), float(v[1])] for v in pb],
                        overlap_frac_a=round(float(
                            abs(pa[:, 0].max()-pa[:, 0].min())
                            * abs(pa[:, 1].max()-pa[:, 1].min()) / wa), 4),
                        overlap_frac_b=round(float(
                            abs(pb[:, 0].max()-pb[:, 0].min())
                            * abs(pb[:, 1].max()-pb[:, 1].min()) / wb), 4),
                        region_grown=False,
                        matches_sample=[],
                        self_hit=(im["sha256"] == sha),
                        ncc_thr=ncc_thr, rank_offset=rank_offset,
                        force_level=ccm.CANDIDATE,
                        reason=(f"低分辨率粗扫同源候选：模糊匹配相关 "
                                f"{cs['score']:.2f}（尺度≈"
                                f"{1/max(cs['matrix'][0][0], 1e-6):.1f}× "
                                f"{'放大' if cs['matrix'][0][0] > 1 else '缩小'}"
                                f"重渲染特征）——几何层无法成簇的高倍缩放"
                                f"副本，建议人工复核"))
                    m["result_id"] = f"l{len(matches)}"
                    matches.append(m)

            n_verified_local = [n_verified]
            chunk = max(1, threads)
            for start in range(0, len(candidates), chunk):
                seg = candidates[start:start + chunk]
                # map 保位（跳过者为 None 占位）；闸门与追加按候选序进行，
                # n_verified 演进与串行版一致
                for cand, res in zip(seg, ccp.map_lim(_one, seg, threads)):
                    if res is None:
                        continue
                    if cand["votes"] < min_votes or n_verified_local[0] >= top_k:
                        continue
                    _append(res)
                if n_verified_local[0] >= top_k:
                    break
            n_verified = n_verified_local[0]

        env = ccm.envelope(
            "library-search", qpath,
            config_snapshot=ccc.snapshot(
                self.cfg | {"verify": self.cfg["verify"] | {
                    "ncc_thr": ncc_thr, "min_inliers": min_inliers},
                    "candidates": self.cfg["candidates"] | {"top_k": top_k}}),
            assets=[qasset], matches=matches)
        env["candidates"] = candidates
        env["stats"].update(ccm.match_stats(matches))
        env["stats"].update(ann_ms=ann_ms,
                            took_ms=round((time.perf_counter() - t0) * 1000),
                            query_features=nq,
                            sources_searched=len(self.sources))
        return env


# ---------------------------------------------------------------- 粗扫候选层

def _coarse_scan(qimg: np.ndarray, bimg: np.ndarray,
                 small: int = 256, score_thr: float = 0.75) -> dict | None:
    """低分辨率定位 + 全分辨率重打分的粗扫候选层（T28e）。定位 SIFT 尺度
    范围（约 ≤3×）之外的高保真缩放副本（≥4×：裁剪放大/跨文档缩放）。
    两段式：① 256px 阶梯尺度扫描（整幅+左右半幅，每尺度取 NMS 前 2 峰）
    定位——此分辨率无判别力只取位置；② 回全分辨率 σ=3 匹配模糊度重算
    Pearson——判别数在这里。实测校准：高保真 1:1 截取 0.85；重度降采样
    重渲染（图片2 灰框 ~100×80px）0.53、无关点云图 0.5-0.6——**模糊重
    渲染与无关点云在像素层不可分（模板/星座两法均无判别力），为语义层
    工作**，阈值 0.75 只放高保真档。只作 candidate 证据，不冒充像素级。"""
    gq = cv2.cvtColor(qimg, cv2.COLOR_BGR2GRAY) if qimg.ndim == 3 else qimg
    gb = cv2.cvtColor(bimg, cv2.COLOR_BGR2GRAY) if bimg.ndim == 3 else bimg
    gq = gq.astype(np.float32)
    gb = gb.astype(np.float32)
    kq = small / max(gq.shape)
    kb = small / max(gb.shape)
    sq = cv2.resize(gq, (int(gq.shape[1] * kq), int(gq.shape[0] * kq)),
                    interpolation=cv2.INTER_AREA)
    sb = cv2.resize(gb, (int(gb.shape[1] * kb), int(gb.shape[0] * kb)),
                    interpolation=cv2.INTER_AREA)
    H, W = sq.shape
    tiles = [("whole", sq, np.array([[0, 0], [W, 0], [W, H], [0, H]], np.float32))]
    tiles.append(("half_L", sq[:, :W // 2],
                  np.array([[0, 0], [W // 2, 0], [W // 2, H], [0, H]], np.float32)))
    tiles.append(("half_R", sq[:, W // 2:],
                  np.array([[W // 2, 0], [W, 0], [W, H], [W // 2, H]], np.float32)))
    aligns = []
    for name, t0, box in tiles:
        for s in np.geomspace(0.08, 1.7, 24):
            t = cv2.resize(t0, (max(10, int(t0.shape[1] * s)),
                                max(10, int(t0.shape[0] * s))),
                           interpolation=cv2.INTER_AREA)
            if t.shape[0] >= sb.shape[0] or t.shape[1] >= sb.shape[1]:
                continue
            r = cv2.matchTemplate(sb, t, cv2.TM_CCOEFF_NORMED).copy()
            # 每尺度取抑制邻域后的前 2 个峰——此分辨率无绝对判别力
            # （处处 0.7+），真对齐未必是全局最大，只保证在峰列表里
            for _ in range(2):
                _, mx, _, loc = cv2.minMaxLoc(r)
                if mx < 0.5:
                    break
                aligns.append((float(mx), name, box, float(s), loc,
                               (int(t.shape[1]), int(t.shape[0]))))
                cv2.rectangle(r, (loc[0] - 12, loc[1] - 12),
                              (loc[0] + 12, loc[1] + 12), -2.0, -1)
    best = None
    for _mx, name, box, s, (x0, y0), (tw, th) in aligns:   # 全部重打分
        # 库内矩形（原图坐标）与查询 tile（原图坐标）
        rx0, ry0 = x0 / kb, y0 / kb
        rx1, ry1 = (x0 + tw) / kb, (y0 + th) / kb
        qa = box / kq
        qx0, qy0 = float(qa[:, 0].min()), float(qa[:, 1].min())
        qx1, qy1 = float(qa[:, 0].max()), float(qa[:, 1].max())
        rw, rh = max(8, int(rx1 - rx0)), max(8, int(ry1 - ry0))
        lib_patch = gb[int(ry0):int(ry0) + rh, int(rx0):int(rx0) + rw]
        if lib_patch.size < 400:
            continue
        qt = gq[int(qy0):int(qy1), int(qx0):int(qx1)]
        q_patch = cv2.resize(qt, (rw, rh), interpolation=cv2.INTER_AREA)
        a = cv2.GaussianBlur(q_patch, (0, 0), 3.0)
        b = cv2.GaussianBlur(lib_patch, (0, 0), 3.0)
        va = (a > 10) & (b > 10)          # 双侧非平凡（非纯黑画布）
        if va.sum() < 300:
            continue
        aa, bb = a[va], b[va]
        score = float(np.corrcoef(aa, bb)[0, 1])
        if best is None or score > best["score"]:
            best = dict(score=score, tile=name,
                        poly_a=qa.astype(np.float32),
                        poly_b=np.array([[rx0, ry0], [rx1, ry0],
                                         [rx1, ry1], [rx0, ry1]], np.float32))
    if best is None or best["score"] < score_thr:
        return None
    sx = (best["poly_b"][:, 0].max() - best["poly_b"][:, 0].min()) / \
        max(best["poly_a"][:, 0].max() - best["poly_a"][:, 0].min(), 1e-6)
    sy = (best["poly_b"][:, 1].max() - best["poly_b"][:, 1].min()) / \
        max(best["poly_a"][:, 1].max() - best["poly_a"][:, 1].min(), 1e-6)
    best["matrix"] = np.array(
        [[sx, 0, float(best["poly_b"][:, 0].min())],
         [0, sy, float(best["poly_b"][:, 1].min())], [0, 0, 1]], np.float32)
    return best


# ---------------------------------------------------------------- CLI

def main():
    import argparse
    ap = argparse.ArgumentParser(description="CopyCatch 特征库 v2（来源单元）")
    ap.add_argument("--db", required=True, help="库目录")
    ap.add_argument("--db-import", help="导入：文件/目录（一次导入=一个来源单元）")
    ap.add_argument("--source-name", help="新建来源的名称")
    ap.add_argument("--source-id", help="追加到既有来源的 id")
    ap.add_argument("--db-remove", help="删除来源（仅删该来源，其他不受影响）")
    ap.add_argument("--db-sources", action="store_true", help="列出来源单元")
    ap.add_argument("--db-source-detail", help="来源详情：图片列表（GUI 网格）")
    ap.add_argument("--db-verify", action="store_true", help="一致性校验")
    ap.add_argument("--query", help="以图查重")
    ap.add_argument("--top-k", type=int, default=None)
    ap.add_argument("--ncc-thr", type=float, default=None)
    ap.add_argument("--min-inliers", type=int, default=None)
    ap.add_argument("--config", help="TOML 配置文件")
    ap.add_argument("--json-out")
    args = ap.parse_args()
    cfg = ccc.load_config(args.config)
    if args.ncc_thr is not None:
        cfg["verify"]["ncc_thr"] = args.ncc_thr
    if args.min_inliers is not None:
        cfg["verify"]["min_inliers"] = args.min_inliers
    lib = Library(Path(args.db), cfg=cfg)
    out = None
    if args.db_import:
        out = lib.import_input(args.db_import, name=args.source_name,
                               target_source_id=args.source_id)
        print(f"[入库] 来源 {out['source_id']} 新增 {out['added']} 张图；"
              f"库内 {out['sources']} 来源 / {out['images']} 图 / "
              f"{out['features']} 特征")
    elif args.db_sources:
        out = dict(sources=lib.list_sources(), stats=lib.stats())
        for s in out["sources"]:
            print(f"  {s['source_id']}  {s['name'][:28]:28s}  "
                  f"{s['images']:4d}图 ({s['low_info']}低信息) "
                  f"{s['features']:7d}特征  {s['disk_mb']}MB")
    elif args.db_source_detail:
        out = lib.source_detail(args.db_source_detail)
        print(f"[详情] {out['name']}: {len(out['images'])} 张图")
    elif args.db_remove:
        out = lib.remove_source(args.db_remove)
        print(f"[删除] {out['removed']}；剩余 {out['sources']} 来源 / "
              f"{out['images']} 图")
    elif args.db_verify:
        out = lib.verify()
        print(f"[校验] ok={out['ok']} 问题={len(out['problems'])}")
        for p in out["problems"][:10]:
            print("   ", p)
    elif args.query:
        out = lib.search(Path(args.query), args.top_k)
    else:
        ap.error("需要操作：--db-import / --db-sources / --db-remove / "
                 "--db-verify / --query")
    if out is not None and args.json_out:
        Path(args.json_out).write_text(
            json.dumps(out, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
