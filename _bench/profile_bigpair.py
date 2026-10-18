#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""30MP×30MP 图间大对（纯 CPU）——KNN 池化后的 similar_pair_multi 计时。
用法: python _bench/profile_bigpair.py
"""
import sys
import time

sys.path.insert(0, r"D:\CodeWork\copycatch")


def main():
    from pathlib import Path
    import selfdup_detect as sd
    import cc_config as ccc
    import cc_features as ccf
    import cc_diskcache as ccd
    import copycatch_engine as ce

    cfg = ccc.load_config(None)
    disk = ccd.DiskFeatCache.open_default(True, 8192, "")
    ns = ccf.cache_ns(cfg)
    pc = ccf.PairFeatureCache(4_000_000_000, disk=disk, ns=ns)
    root = Path(r"D:\CodeWork\copycatch\_bench\subset")
    imgs = {}
    for tag, fn in (("A", "TI_MDD_1_1100__049__._.png"),
                    ("B", "图片1__000_图片_._.png")):
        p = root / fn
        img, alpha = sd._imread_with_alpha(p)
        mi = ccf.natural_mask(img, alpha, cfg)
        fa = ccf.pair_gate(img, cfg, mi, pc, str(p), fkey=ccd.file_sha256(p))
        imgs[tag] = (img, fa, str(p), ccd.file_sha256(p))
    imgA, fa, ka, fkA = imgs["A"]
    imgB, fb, kb, fkB = imgs["B"]

    t0 = time.perf_counter()
    bA = pc.bundle(ka, imgA, fa[1], 1, fkey=fkA)
    bB = pc.bundle(kb, imgB, fb[1], 1, fkey=fkB)
    for cn in ("gray", "B", "G", "R"):
        bA.channel(cn)
        bB.channel(cn)
    print(f"SIFT(磁盘缓存)      {time.perf_counter()-t0:7.1f}s", flush=True)

    t0 = time.perf_counter()
    payloads = ce.similar_pair_multi(
        fa, fb, cfg["verify"]["min_inliers"], cfg["verify"]["ncc_thr"],
        cfg["verify"]["rank_offset"], imgA=imgA, imgB=imgB,
        pairfeats=(bA, bB), use_cuda=False, runner=sd.dispatch_pair_restart,
        threads=1)
    print(f"similar_pair_multi(KNN 池化后)  {time.perf_counter()-t0:7.1f}s  "
          f"簇={len(payloads)}", flush=True)
    for p in payloads[:6]:
        print(f"   inl={p['inliers']} ncc={p['ncc']} ov={p['overlap_a']}")


if __name__ == "__main__":
    main()
