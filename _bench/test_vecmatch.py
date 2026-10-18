#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_cross_self_match 向量化版 vs 旧逐行版：真实数据逐位等价测试。
用法: python _bench/test_vecmatch.py
"""
import sys

sys.path.insert(0, r"D:\CodeWork\copycatch")


def main():
    import numpy as np
    import selfdup_detect as sd

    def loop_version(deA, ptsA, deB, ptsB, min_dist, topk=3, use_cuda=False):
        kk = 4 + 2 * topk
        idx_f, dst_f = sd._knn(deA, deB, kk, use_cuda)
        idx_r, dst_r = sd._knn(deB, deA, kk, use_cuda)
        rec = {}
        for j in range(len(idx_r)):
            cands = [(int(t), float(d)) for t, d in zip(idx_r[j], dst_r[j])
                     if float(np.hypot(*(ptsB[j] - ptsA[t]))) >= min_dist]
            rec[j] = {t for t, _ in cands[:topk]}
        ia, ib, rt = [], [], []
        for i in range(len(idx_f)):
            cands = [(int(t), float(d)) for t, d in zip(idx_f[i], dst_f[i])
                     if float(np.hypot(*(ptsA[i] - ptsB[t]))) >= min_dist]
            for t in range(topk):
                if t + 1 >= len(cands):
                    break
                t0, d0 = cands[t]
                _, d1 = cands[t + 1]
                if i not in rec.get(t0, ()):
                    continue
                ia.append(i)
                ib.append(t0)
                rt.append(d0 / max(d1, 1e-6))
        return (np.asarray(ia, int), np.asarray(ib, int),
                np.asarray(rt, np.float32))

    import cv2
    for name, up in (("图片1__000_图片_._.png", False),
                     ("图片2__000_图片_._.png", False)):
        img = cv2.imdecode(np.fromfile(rf"D:\CodeWork\copycatch\_bench\subset\{name}",
                                       np.uint8), cv2.IMREAD_COLOR)
        if up:
            img = cv2.resize(img, (img.shape[1] * 2, img.shape[0] * 2),
                             interpolation=cv2.INTER_CUBIC)
        chans = sd.best_channels(img, top=3)
        sift = cv2.SIFT_create(nfeatures=40000, contrastThreshold=0.008,
                               edgeThreshold=12)
        feat = {}
        for cn, ch in chans:
            kp, de = sift.detectAndCompute(ch, None)
            feat[cn] = (np.float32([k.pt for k in kp]), de)
        H, W = img.shape[:2]
        diag = float(np.hypot(W, H))
        min_dist = max(12.0, 0.010 * diag)
        names = list(feats_chans := feat)
        import time
        for na in names:
            for nb in names[names.index(na):]:
                for variant in ("direct", "mirror_v"):
                    pA, dA = feat[na]
                    if variant == "direct":
                        pB, dB = feat[nb]
                    else:
                        pB, dB = None, None
                        chb = dict(chans)[nb]
                        fl = cv2.flip(chb, 0)
                        kp2, de2 = sift.detectAndCompute(fl, None)
                        pB = np.float32([k.pt for k in kp2])
                        dB = de2
                    if len(pA) < 16 or len(pB) < 16:
                        continue
                    t0 = time.perf_counter()
                    ra = loop_version(dA, pA, dB, pB, min_dist)
                    t1 = time.perf_counter()
                    rb = sd._cross_self_match(dA, pA, dB, pB, min_dist)
                    t2 = time.perf_counter()
                    eq = (np.array_equal(ra[0], rb[0])
                          and np.array_equal(ra[1], rb[1])
                          and np.array_equal(ra[2], rb[2]))
                    print(f"{name[:12]} {na}->{nb}/{variant}: "
                          f"loop={len(ra[0])}条 {t1-t0:5.2f}s | vec {t2-t1:5.2f}s "
                          f"逐位一致={eq}")
                    if not eq:
                        n = min(len(ra[0]), len(rb[0]))
                        for i in range(n):
                            if ra[0][i] != rb[0][i] or ra[1][i] != rb[1][i] \
                                    or ra[2][i] != rb[2][i]:
                                print("   首个差异@", i, ra[0][i], rb[0][i],
                                      ra[1][i], rb[1][i], ra[2][i], rb[2][i])
                                break
                        return 1
    print("全部逐位一致")
    return 0


if __name__ == "__main__":
    sys.exit(main())
