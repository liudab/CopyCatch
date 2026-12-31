# -*- coding: utf-8 -*-
"""由旁白脚本和时间线生成《旁白.md》（逐句、带起声时刻、配一句画面说明）。
  python narration_doc.py
"""
import io
import os

import narration
import timeline
from common import ROOT

VISUAL = {
    'intro': '片头：软件名 + 一句话定位',
    'problem': '左边投稿稿件里的图，右边已发表的图：一小块被贴进新图，再翻转、缩放、换色，普通比对就失灵',
    'step1': '图上依次冒出成千上万个细节点，放大镜里看一个点周围长什么样',
    'step2': '两张图之间连出配对线，越连越多',
    'step3': '配对线按同一种"搬法"排好队：平移、缩放、旋转、镜像各演示一遍',
    'step4': '按搬法把两块图叠在一起逐处比纹路，最后把抄的是哪一块框出来',
    'verdict': '三种结论的卡片：实锤 / 可疑 / 排除',
    'robust': '引擎真实结果：镜像、旋转、缩放、换色、裁剪拼图五组，逐一画出配对线和结论（示例数据）',
    'ui_batch': '界面实录：拖入文件夹 → 点开始 → 进度条 → 结果卡片（示例数据）',
    'ui_detail': '点开一张卡片：左右并排的叠加视图，源区和重复区分别框出',
    'ui_forensic': '取证标记页：AI 生成标记、PS / 编辑拼接痕迹、ELA 误差图；随后打出"线索，不是结论"',
    'ui_library': '特征库页：四个来源入库 → 选查询图 → 点检索 → 结果卡片',
    'perf': '两张数字卡片：3200 万像素单图约 40 秒、18 图批量约 3 分钟；Windows / macOS / 命令行',
    'outro': '片尾：认得准、藏不住、说得清、跑得动',
}


def fmt(t):
    m, s = int(t // 60), t - int(t // 60) * 60
    return '%d:%04.1f' % (m, s)


def main():
    scs = timeline.load()
    out = ['# CopyCatch 介绍视频 · 旁白稿', '',
           '全片 %d 分 %d 秒，%d 句。配音由 Windows 自带中文语音（%s）在本机合成，字幕与画面变化都按下面的时间对齐。' % (
               int(scs[-1]['end'] // 60), round(scs[-1]['end'] % 60), sum(len(s['sents']) for s in scs), narration.VOICE),
           '', '改旁白：编辑 `scripts/narration.py`，再运行 `python scripts/build.py --from tts`。', '']
    for sc, (_, title, _sents) in zip(scs, narration.SCENES):
        out += ['## %d. %s（%s）' % (sc['index'] + 1, title, sc['id']), '',
                '`%s – %s`　%s' % (fmt(sc['start']), fmt(sc['end']), VISUAL.get(sc['id'], '')), '', '']
        for s in sc['sents']:
            out.append('- `%s`　%s' % (fmt(s['t0']), s['sub']))
        out.append('')
    path = os.path.join(ROOT, '旁白.md')
    with io.open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(out))
    print(path)


if __name__ == '__main__':
    main()
