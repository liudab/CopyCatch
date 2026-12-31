#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
像素鉴定（AI 生成图像素模型）可插拔后端
==========================================
本模块不绑定、不下载、不内置任何模型：用户把 ONNX 权重放进 models/<名称>/ 并写一个
manifest.json，引擎就自动启用；没有 manifest 时 run_pixel_model 返回 None，行为与
无模型时完全一致。选型由 cc_aigc_eval.py 的评测报告决定（2026 年独立零样本评测：
最好的开源模型平均 ~75%，对 Flux Dev / Firefly v4 / Midjourney v7 只有 18–30%——
所以像素模型只作线索，确定性结论来自签名凭证与隐形水印）。

manifest.json（全部相对本目录）：
  {
    "name": "my-model",                // 展示名（缺省用目录名）
    "model": "model.onnx",             // 权重文件
    "input": {"size": [512, 512],      // 输入尺寸 [H, W]
              "mean": [0.485, 0.456, 0.406], "std": [0.229, 0.224, 0.225],
              "bgr": false,            // false = 送 RGB
              "range": "0-1"},         // 归一化前像素范围：0-1 / 0-255 / -1-1
    "output": {"logits": true,         // true = 先 sigmoid；false = 已是概率
               "pos_index": 1},        // 哪一维是"AI 生成"（二分类 1 维输出填 0）
    "threshold": 0.5,                  // 默认判 AI 概率门槛（配置 [forensic] pixel_thr 可覆盖）
    "window": {"enabled": true, "stride": 0.5, "max": 16, "scale": 2.0, "aggregate": "mean"},
                                          // 大图滑窗：短边缩到 scale×输入边长后按输入尺寸取窗，
                                          // 窗数超 max 时均匀抽检；aggregate mean|max
    "scales": [1.0],                   // 多尺度（整图缩放后再送）
    "notes": "..."
  }
推理用 onnxruntime（默认不进安装包，spec 里 CC_SPEC_ORT=1 才带）。

滑窗：图像任一边 > 1.5×输入边长时，在缩放到输入尺度后的图上按 stride 取窗（确定性
网格，最多 max 个，均匀抽样），整图缩放结果与各窗结果取均值作为最终概率；
detail 里报窗数与最大窗概率。全程确定性、无 RNG。
"""
from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np

_ORC_ERR: str | None = None


def _ort():
    """惰性导入 onnxruntime；缺失返回 None（原因只记一次）。"""
    global _ORC_ERR
    try:
        import onnxruntime as ort  # noqa: PLC0415
        return ort
    except Exception as e:  # noqa: BLE001
        if _ORC_ERR is None:
            _ORC_ERR = f"{type(e).__name__}: {e}"
        return None


def ort_error() -> str | None:
    return _ORC_ERR


def list_models(model_dir: Path) -> list[dict]:
    """models/ 下每个含 manifest.json 的子目录 → [{name, path, manifest}]（按名排序）。"""
    out = []
    if not model_dir or not Path(model_dir).is_dir():
        return out
    for sub in sorted(Path(model_dir).iterdir()):
        mf = sub / "manifest.json"
        if not mf.is_file():
            continue
        try:
            man = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(man, dict) and man.get("model"):
            out.append(dict(name=str(man.get("name") or sub.name), path=sub, manifest=man))
    return out


class PixelModel:
    """一个已加载的 ONNX 像素模型。predict(bgr) → 概率统计。"""

    def __init__(self, entry: dict):
        ort = _ort()
        if ort is None:
            raise RuntimeError(f"onnxruntime 不可用（{_ORC_ERR}）")
        man = entry["manifest"]
        self.name = entry["name"]
        self.path = str(entry["path"])
        weights = entry["path"] / man["model"]
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, (cv2.getNumThreads() or 4) // 2)
        so.inter_op_num_threads = 1
        providers = ["CPUExecutionProvider"]
        if "CUDAExecutionProvider" in ort.get_available_providers():
            providers.insert(0, "CUDAExecutionProvider")
        self.sess = ort.InferenceSession(str(weights), sess_options=so, providers=providers)
        self.input_name = self.sess.get_inputs()[0].name
        size = (man.get("input") or {}).get("size") or [224, 224]
        self.size = (int(size[0]), int(size[1]))
        self.mean = np.asarray((man.get("input") or {}).get("mean") or [0.485, 0.456, 0.406], np.float32)
        self.std = np.asarray((man.get("input") or {}).get("std") or [0.229, 0.224, 0.225], np.float32)
        self.bgr = bool((man.get("input") or {}).get("bgr", False))
        rng = str((man.get("input") or {}).get("range", "0-1"))
        self.scale = {"0-1": 1 / 255.0, "0-255": 1.0, "-1-1": 2 / 255.0}[rng]
        self.offset = -1.0 if rng == "-1-1" else 0.0
        out = man.get("output") or {}
        self.logits = bool(out.get("logits", True))
        self.pos_index = int(out.get("pos_index", 0))
        self.threshold = float(man.get("threshold", 0.5))
        win = man.get("window") or {}
        self.win_enabled = bool(win.get("enabled", True))
        self.win_stride = float(win.get("stride", 0.5))
        self.win_max = int(win.get("max", 16))
        self.win_scale = float(win.get("scale", 2.0))
        self.aggregate = str(win.get("aggregate", "mean"))
        self.scales = [float(s) for s in (man.get("scales") or [1.0])]

    def _prep(self, bgr: np.ndarray) -> np.ndarray:
        img = cv2.resize(bgr, self.size, interpolation=cv2.INTER_AREA if
                         (bgr.shape[0] > self.size[0] or bgr.shape[1] > self.size[1]) else cv2.INTER_LINEAR)
        if not self.bgr:
            img = img[:, :, ::-1]
        x = img.astype(np.float32) * self.scale + self.offset
        x = (x - self.mean) / self.std
        return np.ascontiguousarray(x.transpose(2, 0, 1)[None])

    def _prob(self, bgr: np.ndarray) -> float:
        y = self.sess.run(None, {self.input_name: self._prep(bgr)})[0]
        y = np.asarray(y, np.float32).ravel()
        p = float(y[self.pos_index] if y.size > self.pos_index else y[-1])
        if self.logits:
            p = float(1.0 / (1.0 + np.exp(-p)))
        return float(min(max(p, 0.0), 1.0))

    def predict(self, bgr: np.ndarray) -> dict:
        h, w = bgr.shape[:2]
        probs: list[float] = []
        for s in self.scales:
            img = bgr if s == 1.0 else cv2.resize(bgr, (max(1, int(w * s)), max(1, int(h * s))),
                                                  interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
            probs.append(self._prob(img))
            if self.win_enabled and min(h, w) * s > 1.5 * max(self.size):
                # 把短边缩放到 win_scale×输入边长，再按输入尺寸取窗（步长=stride×窗长），
                # 右/下边缘补一窗保证覆盖到边
                hh, ww = self.size[0], self.size[1]
                sc = max(self.size) * self.win_scale / min(img.shape[:2])
                sh, sw = max(hh, int(round(img.shape[0] * sc))), max(ww, int(round(img.shape[1] * sc)))
                small = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA)
                ys = list(range(0, sh - hh + 1, max(1, int(hh * self.win_stride))))
                xs = list(range(0, sw - ww + 1, max(1, int(ww * self.win_stride))))
                if ys[-1] != sh - hh:
                    ys.append(sh - hh)
                if xs[-1] != sw - ww:
                    xs.append(sw - ww)
                grid = [(y, x) for y in ys for x in xs]
                if len(grid) > self.win_max:
                    idx = np.linspace(0, len(grid) - 1, self.win_max).round().astype(int)
                    grid = [grid[i] for i in sorted(set(idx.tolist()))]
                for y, x in grid:
                    crop = small[y:y + hh, x:x + ww]
                    if crop.shape[:2] != (hh, ww):
                        continue
                    probs.append(self._prob(crop))
        p = float(np.max(probs) if self.aggregate == "max" else np.mean(probs))
        return dict(prob=round(p, 4), max_prob=round(float(np.max(probs)), 4),
                    windows=len(probs), model=self.name)


_CACHE: dict[str, PixelModel] = {}


def get_model(model_dir: Path, name: str = "") -> PixelModel | None:
    """按名取模型（"" = 目录里只有一个时自动用它）。失败返回 None，不抛。"""
    entries = list_models(model_dir)
    if not entries:
        return None
    if name:
        entries = [e for e in entries if e["name"] == name or e["path"].name == name]
    elif len(entries) > 1:
        return None
    if not entries:
        return None
    key = str(entries[0]["path"] / entries[0]["manifest"]["model"])
    if key not in _CACHE:
        _CACHE[key] = PixelModel(entries[0])
    return _CACHE[key]


def model_error(model_dir: Path, name: str = "") -> str | None:
    """诊断：为什么没跑模型（无 manifest / 未装 onnxruntime / 多个未指定）。"""
    entries = list_models(model_dir)
    if not entries:
        return None
    if _ort() is None:
        return _ORC_ERR
    if len(entries) > 1 and not name:
        return "models/ 下有多个模型，请在 [forensic] pixel_model 指定"
    return None


def run_pixel_model(img: np.ndarray, model_dir: Path, name: str = "",
                    thr: float | None = None) -> dict | None:
    """像素鉴定入口：返回 flag dict（type=ai_model）或 None（无模型 / 概率低于门槛）。
    thr 缺省用 manifest 的 threshold。flag.prob 为最终概率，flag.level 为建议等级：
    ≥ threshold_high（由调用方判）→ likely，否则 suspect（调用方按 pixel_thr_high 判）。"""
    if img is None:
        return None
    try:
        model = get_model(model_dir, name)
    except Exception:  # noqa: BLE001  权重损坏等
        return None
    if model is None:
        return None
    thr = model.threshold if thr is None else float(thr)
    try:
        r = model.predict(img)
    except Exception:  # noqa: BLE001
        return None
    if r["prob"] < thr:
        return None
    return dict(type="ai_model", confidence=round(r["prob"], 3),
                detail=f"像素模型 {r['model']}：AI 生成概率 {r['prob']:.2f}"
                       f"（{r['windows']} 窗聚合，最高窗 {r['max_prob']:.2f}；像素模型只作线索）",
                model=r["model"], prob=r["prob"], max_prob=r["max_prob"], windows=r["windows"])
