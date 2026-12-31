# -*- coding: utf-8 -*-
"""镜头自检：界面镜头如果推到截图边缘，画面一侧会露出一条，由 camera 用截图的虚化放大版垫底。
这里把 camera 换成"只算不画"，把每个界面场景每 0.05 秒走一遍，列出所有露边的镜头及其时间范围
（露边本身不算错，但要知道它出现在哪、露出多宽）。
  python camcheck.py
"""
import scenes
import timeline
from common import H, W
from vis import background

bad = {}
now = [0.0]


def fake_camera(frame, src, cx, cy, zoom, alpha=1.0):
    if alpha < 0.5:
        return
    vw, vh = W / zoom, H / zoom
    x0, y0, x1, y1 = cx - vw / 2, cy - vh / 2, cx + vw / 2, cy + vh / 2
    d = [max(-x0, 0), max(-y0, 0), max(x1 - src.size[0], 0), max(y1 - src.size[1], 0)]
    if sum(d) > 0.5:
        d = [int(round(v / 8)) * 8 for v in d]
        item = bad.get(tuple(d))
        if item:
            item[1] = now[0]
        else:
            bad[tuple(d)] = [now[0], now[0]]


def main():
    scenes.camera = fake_camera
    nbad = 0
    for sc in timeline.load():
        if sc['id'] not in scenes.UI_SCENES:
            continue
        bad.clear()
        dur = sc['end'] - sc['start']
        f = background().copy()
        k, step = 0, 0.05
        while k * step < dur:
            now[0] = k * step
            scenes.SCENES[sc['id']](f, sc, now[0])
            k += 1
        for d, (ta, tb) in sorted(bad.items(), key=lambda kv: kv[1][0]):
            nbad += 1
            print('%-12s 露边 左%4d 上%4d 右%4d 下%4d 源像素   t=%.2f~%.2f' % (sc['id'], *d, ta, tb + step))
    print('露边镜头 %d 处' % nbad)


if __name__ == '__main__':
    main()
