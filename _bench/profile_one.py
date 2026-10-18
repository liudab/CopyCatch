#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单图（32MP 图片1）GPU 路径逐阶段剖析。
spawn 安全：可重执行代码全部在 main() 且有 __main__ 守卫。
用法: python _bench/profile_one.py [gpu|cpu]
"""
import sys
import time

sys.path.insert(0, r"D:\CodeWork\copycatch")


def main():
    import cv2
    import numpy as np
    import selfdup_detect as sd
    import cc_config as ccc
    import cc_features as ccf
    import cc_perf as ccp
    from pathlib import Path

    device = sys.argv[1] if len(sys.argv) > 1 else "gpu"
    use_cuda = device == "gpu"
    if use_cuda:
        ccp.warmup("auto")
    IMG = Path(r"D:\CodeWork\copycatch\_bench\subset\图片1__000_图片_._.png")

    def t():
        return time.perf_counter()

    t0 = t()
    bgr, alpha = sd._imread_with_alpha(IMG)
    print(f"decode              {t()-t0:7.2f}s")

    t0 = t()
    mi = ccf.natural_mask(bgr, alpha, ccc.DEFAULTS)
    keep = mi["keep"]
    print(f"natural_mask        {t()-t0:7.2f}s")

    H, W = bgr.shape[:2]
    diag = float(np.hypot(W, H))
    min_dist = max(12.0, 0.010 * diag)
    chans = sd.best_channels(bgr, top=3)

    def raw_detect(job):
        name, ch, variant, flip = job
        img = ch if flip is None else cv2.flip(ch, flip)
        s = cv2.SIFT_create(nfeatures=40000, contrastThreshold=0.008,
                            edgeThreshold=12)
        kp, de = s.detectAndCompute(img, None)
        pts = np.float32([k.pt for k in kp]) if kp else np.zeros((0, 2), np.float32)
        return name, variant, pts, (de if de is not None
                                    else np.zeros((0, 128), np.float32))

    det_jobs = [(n, c, v, f) for n, c in chans
                for v, f in (("direct", None), ("mirror_h", 1), ("mirror_v", 0))]

    def run_sift(label, threads, cvthreads):
        old = cv2.getNumThreads()
        cv2.setNumThreads(cvthreads)
        t0 = t()
        res = sd._thread_map(raw_detect, det_jobs, threads)
        cv2.setNumThreads(old)
        print(f"sift {label:14s} {t()-t0:7.2f}s")
        return res

    res_ser = run_sift("serial/cv28", 1, 28)
    run_sift("thr8/cv28", 8, 28)
    res_t1 = run_sift("thr8/cv1", 8, 1)
    res_t3 = run_sift("thr9/cv3", 9, 3)
    ok = all(np.array_equal(a[2], b[2]) for a, b in zip(res_ser, res_t1))
    print(f"   线程结果一致: {ok}")

    feats = {}
    for name, variant, pts, de in res_ser:
        flip = dict(zip([j[2] for j in det_jobs], [j[3] for j in det_jobs]))[variant]
        km = keep if flip is None else cv2.flip(keep, flip)
        if len(pts):
            sel = [i for i in range(len(pts))
                   if km[int(pts[i][1] + 0.5), int(pts[i][0] + 0.5)]]
            feats.setdefault(name, {})[variant] = (pts[sel], de[sel])
        else:
            feats.setdefault(name, {})[variant] = (pts, de)
    print(f"   kp: gray.direct={len(feats['gray']['direct'][0]) if 'gray' in feats else '?'}")

    names = list(feats)
    jobs = []
    for i, na in enumerate(names):
        for nb in names[i:]:
            for variant in ("direct", "mirror_h", "mirror_v"):
                if len(feats[na]["direct"][0]) >= 16 and len(feats[nb][variant][0]) >= 16:
                    jobs.append((na, nb, variant))

    t0 = t()
    match_results = []
    for na, nb, variant in jobs:
        ptsA, deA = feats[na]["direct"]
        ptsB, deB = feats[nb][variant]
        match_results.append(sd._cross_self_match(deA, ptsA, deB, ptsB,
                                                  min_dist, use_cuda=use_cuda))
    print(f"KNN+match ({device:3s})     {t()-t0:7.2f}s  jobs={len(jobs)}")

    payloads = [(ia, ib, rt, feats[j[0]]["direct"][0], feats[j[1]][j[2]][0],
                 j[2], (H, W), W, H, diag, 16)
                for j, (ia, ib, rt) in zip(jobs, match_results)]
    t0 = t()
    job_results = sd._pool_submit(payloads, sd._ransac_kernel)
    print(f"RANSAC pool(w={sd._POOL_WORKERS}) {t()-t0:6.2f}s  "
          f"clusters={sum(len(c) for c in job_results)}")


if __name__ == "__main__":
    main()
