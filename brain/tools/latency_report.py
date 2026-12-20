#!/usr/bin/env python3
"""提词延迟报表：读某天的 decisions.jsonl（type=prompt），打印各段耗时 p50 / p90 和结果计数。

  python3 brain/tools/latency_report.py                     # 今天
  python3 brain/tools/latency_report.py --date 2026-01-31
  python3 brain/tools/latency_report.py --logs-dir /tmp/x/logs --scene 103512   # 只看某次场景

各段（秒数都来自大脑本机墙钟；t_speech_end 是按手机 X-End-At 换算的「最后一个人声帧到手机」的时刻，不含眼镜 → 手机的蓝牙延迟）：
  speech_end→cut           对方说完 → 断句器截下这句（停顿 vad_pause_s + 龙头拉取间隔）
  cut→asr                  截句 → whisper 转写完（含排队）
  asr→llm_sent             转写完 → 发出提词请求（标说话人、写 transcript、拼上下文）
  llm_sent→first_token     发请求 → Gemini 首个字到手
  first_token→display_sent 首字 → 第一次推镜片（凑够一个分句 / 6 个字）
  display_sent→done        第一次推镜片 → 最终版推完（含后面几次覆盖推送）
  speech_end→first_display 说完 → 镜片第一次出字（目标 p50 ≤ 2.5 秒，数据线）

抢跑和分流：
  speech_end→early         说完 → 停顿到 0.3 秒抢跑整句转写（early_pause_s + 拉取间隔）
  speech_end→asr           说完 → 转写完（抢跑复用的句子比截句后再转的早约 0.3 秒）
  提词模型 / 分流 / 补发：provider（fastllm / gemini）、route（q 问句 / s 非问句）、hedged（slow = 快模型 1 秒没首字补发 Gemini，
  error = 快模型报错换 Gemini）计数；抢跑：命中率（抢跑调的模型最后上了镜 / 判了跳过）、作废率（对方接着说了 → early_cancel）、
  多花的调用；上镜延迟按「抢跑来的」和「截句后才调的」分两类；拦编造换掉的数字 / 时间 / 人名。

KTV 一节（type=ktv 每轮一条、type=ktv_read 每次读局一条）：说完→第一行上镜 p50 / p90（按开头来源 pre = 说话中
预写、early = 停顿 0.3 秒抢跑、cut = 截句后）、主人开口（第一行上镜后多久开口）、续写 请求→首字 / 请求→上镜、断流（主人在说、
镜片上没有没念的字）次数和时长、冻结违规（应为 0）、对齐修正次数和幅度、收住原因、自校后的语速；读局 调用 / 上镜 / 刷新次数、
首次上镜相对对方开口 / 相对转写覆盖到的说话进度的滞后、花费。

另读同一天的 transcript.jsonl：按句（utt）打印截句原因分布（pause / max / flush / gap）、人声检测方式
（silero / energy）、门槛和底噪的分布（dBFS p10 / p50 / p90）、人声秒数 ÷ 整句秒数；decisions 里被拒的主人声道口令
（type=scene_command_rejected）逐条列出，提词里连接被掐断后重试的次数也报一下。
"""
import argparse
import collections
import datetime as _dt
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
sys.path.insert(0, BRAIN)

from core.prompter import SEGMENTS  # noqa: E402


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * p / 100.0
    i = int(k)
    j = min(i + 1, len(xs) - 1)
    return xs[i] + (xs[j] - xs[i]) * (k - i)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=_dt.date.today().isoformat())
    ap.add_argument("--logs-dir", default=os.path.join(BRAIN, "logs"))
    ap.add_argument("--scene", help="只看这次场景（decisions 里的 scene 字段）")
    a = ap.parse_args()
    path = os.path.join(a.logs_dir, a.date, "decisions.jsonl")
    if not os.path.exists(path):
        print(f"没有 {path}")
        return 1
    recs, lanes, offs, ktvs, reads = [], [], [], [], []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not a.scene or str(d.get("scene")) == a.scene:
                if d.get("type") == "prompt":
                    recs.append(d)
                elif d.get("type") == "prompt_lane":
                    lanes.append(d)
                elif d.get("type") == "scene" and d.get("action") == "off":
                    offs.append(d)
                elif d.get("type") == "ktv":
                    ktvs.append(d)
                elif d.get("type") == "ktv_read":
                    reads.append(d)
    if ktvs or reads:
        ktv_report(ktvs, reads)
    if not recs:
        print(f"{path} 里没有提词记录（type=prompt）")
        return 1
    res = collections.Counter(d.get("result") for d in recs)
    print(f"{a.date} 提词 {len(recs)} 句：" + "，".join(f"{k} {v}" for k, v in res.most_common()))
    shown = [d for d in recs if d.get("result") == "prompt"]
    judged = [d for d in recs if d.get("first_ms") is not None]
    cost = sum(d.get("cost_usd") or 0 for d in recs) + sum(d.get("cost_usd") or 0 for d in lanes)
    print(f"上镜 {len(shown)} 条；调了模型 {len(judged)} 次，估算花费 ${cost:.4f}（含补发 / 双发晚到那路 {len(lanes)} 次）")
    model_report(recs, lanes, offs)
    cuts = collections.Counter(d.get("cut_reason") for d in recs if d.get("cut_reason"))
    if cuts:
        print("截句原因：" + "，".join(f"{k} {v}" for k, v in cuts.most_common()) + "（pause = 停顿截句，max = 超长强切）")
    print(f"\n{'段':<26}{'n':>4}{'p50':>8}{'p90':>8}{'最大':>8}   （毫秒；只算上了镜的句子，llm 两段算所有调了模型的）")
    for name, _a, _b in SEGMENTS:
        pool = judged if name in ("llm_sent→first_token",) else shown
        xs = [d["lat_ms"][name] for d in pool if name in (d.get("lat_ms") or {})]
        if not xs:
            print(f"{name:<26}{0:>4}{'-':>8}{'-':>8}{'-':>8}")
            continue
        print(f"{name:<26}{len(xs):>4}{pct(xs, 50):>8.0f}{pct(xs, 90):>8.0f}{max(xs):>8.0f}")
    asr = [d["asr_ms"] for d in recs if d.get("asr_ms") is not None]
    if asr:
        print(f"{'(whisper 本身)':<24}{len(asr):>4}{pct(asr, 50):>8.0f}{pct(asr, 90):>8.0f}{max(asr):>8.0f}")
    qs = [d["asr_queue_ms"] for d in recs if d.get("asr_queue_ms") is not None]
    if qs:
        print(f"{'(whisper 排队)':<24}{len(qs):>4}{pct(qs, 50):>8.0f}{pct(qs, 90):>8.0f}{max(qs):>8.0f}"
              "   （L0 等前面主人声道 / 按镜腿那段转完；cut→asr ≈ 排队 + whisper 本身）")
    else:
        gap = [d["lat_ms"]["cut→asr"] - d["asr_ms"] for d in recs
               if d.get("asr_ms") is not None and (d.get("lat_ms") or {}).get("cut→asr") is not None]
        if gap:
            print(f"{'(cut→asr − whisper)':<24}{len(gap):>4}{pct(gap, 50):>8.0f}{pct(gap, 90):>8.0f}{max(gap):>8.0f}"
                  "   （旧记录没有 asr_queue_ms，用差值估排队）")
    dur = [d["utt_dur_s"] for d in recs if d.get("utt_dur_s") is not None]
    if dur:
        print(f"句长（秒）p50 {pct(dur, 50):.1f} / p90 {pct(dur, 90):.1f}")
    errs = [d for d in recs if d.get("errors")]
    if errs:
        print(f"\n提词里有模型报错的 {len(errs)} 句（含换 fallback 后成功的）：")
        for d in errs[-5:]:
            print(f"  {d.get('at', '')[11:19]} {d.get('result')}：{'；'.join(d['errors'])[:160]}")
    segment_report(a, recs, path)
    return 0


def ktv_report(ktvs, reads):
    print(f"KTV 跟读滚动：{len(ktvs)} 轮；收住原因：" +
          "，".join(f"{k} {v}" for k, v in collections.Counter(d.get("end_reason") for d in ktvs).most_common()))
    print(f"{'段':<26}{'n':>4}{'p50':>8}{'p90':>8}{'最大':>8}   （毫秒）")
    _row("说完→第一行上镜", [d["speech_end_to_first_ms"] for d in ktvs if d.get("speech_end_to_first_ms") is not None])
    for src in ("pre", "early", "cut"):
        xs = [d["speech_end_to_first_ms"] for d in ktvs if d.get("src") == src and d.get("speech_end_to_first_ms") is not None]
        if xs:
            _row(f"  开头来源 {src}", xs)
    _row("第一行上镜→主人开口", [d["wearer_start_ms"] for d in ktvs if d.get("wearer_start_ms") is not None])
    conts = [c for d in ktvs for c in (d.get("conts") or [])]
    _row("续写 请求→首字", [c["first_ms"] for c in conts if c.get("first_ms") is not None])
    _row("续写 请求→上镜", [c["req_to_shown_ms"] for c in conts if c.get("req_to_shown_ms") is not None])
    spoke = [d for d in ktvs if d.get("wearer_voiced_s")]
    sn = sum(d.get("starve_n") or 0 for d in spoke)
    ss = sum(d.get("starve_s") or 0 for d in spoke)
    vs = sum(d.get("wearer_voiced_s") or 0 for d in spoke)
    print(f"主人跟读的轮 {len(spoke)}（人声共 {vs:.1f} 秒）；续写 {len(conts)} 次（加了行的 {sum(1 for c in conts if c.get('added'))}）；"
          f"断流 {sn} 次共 {ss:.1f} 秒；冻结违规 {sum(d.get('freeze_violations') or 0 for d in ktvs)}")
    al = [a for d in ktvs for a in (d.get("aligns") or [])]
    if al:
        dl = sorted(abs(a["delta"]) for a in al)
        print(f"对齐修正 {len(al)} 次，|修正量| p50 {pct(dl, 50):.1f} / 最大 {dl[-1]:.1f} 字")
    rates = [d.get("rate_cps") for d in ktvs if d.get("rate_cps")]
    if rates:
        print(f"语速（自校后）最近 {rates[-1]} 字/秒；开头被刷新 {sum(d.get('refreshed') or 0 for d in ktvs)} 次、"
              f"差别小没换 {sum(d.get('refresh_kept') or 0 for d in ktvs)} 次")
    if reads:
        act = collections.Counter(d.get("action") for d in reads)
        cost = sum(d.get("cost_usd") or 0 for d in reads)
        print(f"读局：调用 {len(reads)} 次（" + "，".join(f"{k} {v}" for k, v in act.most_common()) + f"），花费 ${cost:.4f}")
        _row("读局首次上镜 ← 对方开口", [d["lag_from_start_ms"] for d in reads if d.get("first_of_utt") and d.get("lag_from_start_ms")])
        _row("读局上镜 ← 转写覆盖进度", [d["lag_from_cov_ms"] for d in reads if d.get("lag_from_cov_ms") is not None])
    print()


def _row(name, xs):
    if not xs:
        print(f"{name:<26}{0:>4}{'-':>8}{'-':>8}{'-':>8}")
    else:
        print(f"{name:<26}{len(xs):>4}{pct(xs, 50):>8.0f}{pct(xs, 90):>8.0f}{max(xs):>8.0f}")


def model_report(recs, lanes, offs):
    """提词模型（快模型主 / Gemini 补发）、问句分流、抢跑命中 / 作废、两类上镜延迟、拦编造。"""
    prov = collections.Counter(d.get("provider") or "gemini（旧记录）" for d in recs if d.get("first_ms") is not None
                               or d.get("result") in ("prompt", "skip"))
    if prov:
        print("给结果的模型：" + "，".join(f"{k} {v}" for k, v in prov.most_common()))
    route = collections.Counter(d.get("route") for d in recs if d.get("route"))
    if route:
        print("问句分流：" + "，".join(f"{k} {v}" for k, v in route.most_common()) + "（q = 规则判在问主人 → 问句版提示词，s = 非问句版）")
    hedged = collections.Counter(d.get("hedged") for d in recs if d.get("hedged"))
    if hedged:
        print("补发 Gemini：" + "，".join(f"{k} {v}" for k, v in hedged.most_common())
              + "（slow = 快模型超过 hedge_after_s 没首字，error = 快模型报错，backup = 双发）")
    ds_first = [d["first_ms"] for d in recs if d.get("provider") == "fastllm" and d.get("first_ms") is not None]
    if ds_first:
        print(f"快模型首字（发请求起）p50 {pct(ds_first, 50):.0f} / p90 {pct(ds_first, 90):.0f} 毫秒，n={len(ds_first)}")
    early = [d for d in recs if d.get("early")]
    st = collections.Counter()
    for o in offs:
        st.update({k: v for k, v in (o.get("stats") or {}).items() if k.startswith("early")})
    if early or st:
        canc = [d for d in early if d.get("result") == "early_cancel"]
        hit = [d for d in early if d.get("result") != "early_cancel"]
        shown_e = [d for d in early if d.get("result") == "prompt"]
        wasted = [d for d in canc if d.get("first_ms") is not None or d.get("cost_usd")]
        n = len(early)
        print(f"\n抢跑提词：{n} 次；命中（截句确认、直接用这次的结果）{len(hit)}（{len(hit) / n:.0%}，其中上镜 {len(shown_e)}），"
              f"作废（对方接着说了 / 截句后对不上）{len(canc)}（{len(canc) / n:.0%}），其中已经调了模型白花的 {len(wasted)} 次"
              if n else "\n抢跑提词：0 次")
        if st:
            print("  抢跑转写（场景结束时的累计）：" + "，".join(f"{k} {v}" for k, v in sorted(st.items()))
                  + "\n  （early_fired = 停顿 0.3 秒抢跑转写次数，early_reused = 截句直接复用，early_asr_wasted = 转了但对方又开口，"
                  "early_asr_skipped = 没轮到转就作废）")
    print(f"\n{'上镜延迟按来源':<22}{'n':>4}{'p50':>8}{'p90':>8}{'最大':>8}   （speech_end→first_display，毫秒）")
    for via, lab in (("early", "抢跑来的"), ("cut", "截句后才调的")):
        xs = [d["lat_ms"]["speech_end→first_display"] for d in recs if d.get("result") == "prompt"
              and d.get("first_display_via", "cut") == via and "speech_end→first_display" in (d.get("lat_ms") or {})]
        _row(f"  {lab}", xs)
    reused = [d for d in recs if d.get("asr_reused")]
    if reused:
        print(f"  （截句复用抢跑转写的句子 {len(reused)} 句）")
    g = [x for d in recs for x in (d.get("guard") or [])]
    if g:
        kinds = collections.Counter(x.get("kind") for x in g)
        print(f"\n拦编造：{len({d.get('id') for d in recs if d.get('guard')})} 条提词里换掉 / 丢掉 {len(g)} 处："
              + "，".join(f"{k} {v}" for k, v in kinds.most_common()))
        for d in [d for d in recs if d.get("guard")][-5:]:
            print(f"  {d.get('at', '')[11:19]} 「{(d.get('raw') or '')[:30]}」→「{' / '.join(d.get('lines') or [])[:30]}」")


def _q(xs):
    return " / ".join(f"{pct(xs, p):.1f}" for p in (10, 50, 90)) if xs else "-"


def segment_report(a, recs, dec_path):
    """断句调参：transcript.jsonl 按句（utt）汇总；没有就用 prompt 记录里的 cut_reason / thr_dbfs。"""
    tpath = os.path.join(os.path.dirname(dec_path), "transcript.jsonl")
    utts = {}
    if os.path.exists(tpath):
        with open(tpath, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("src") != "vad" or not r.get("utt") or (a.scene and str(r.get("scene")) != a.scene):
                    continue
                utts.setdefault(r["utt"], r)
    print(f"\n断句（transcript.jsonl，按句去重）：{len(utts)} 句")
    if not utts:
        return
    cut = collections.Counter(r.get("cut") for r in utts.values())
    print("  截句原因：" + "，".join(f"{k} {v}（{v / len(utts):.0%}）" for k, v in cut.most_common())
          + "    pause = 停顿截句（好），max = 满 8 秒强切（多了说明停顿没认出来）")
    eng = collections.Counter(r.get("vad") or "（旧版，没记）" for r in utts.values())
    print("  人声检测：" + "，".join(f"{k} {v}" for k, v in eng.most_common()))
    thr = [r["thr_dbfs"] for r in utts.values() if r.get("thr_dbfs") is not None]
    flo = [r["floor_dbfs"] for r in utts.values() if r.get("floor_dbfs") is not None]
    print(f"  门槛 dBFS p10 / p50 / p90：{_q(thr)}    底噪：{_q(flo)}")
    vr = [r["voiced_s"] / r["dur_s"] for r in utts.values() if r.get("voiced_s") is not None and r.get("dur_s")]
    if vr:
        print(f"  人声秒数 ÷ 整句秒数 p10 / p50 / p90：{_q(vr)}（接近 1 = 整句都算人声，停顿可能没认出来）")
    vm = [r["vad_mean"] for r in utts.values() if r.get("vad_mean") is not None]
    if vm:
        print(f"  Silero 人声帧平均概率 p10 / p50 / p90：{_q(vm)}")
    by = collections.defaultdict(collections.Counter)
    for r in utts.values():
        by[r.get("vad") or "?"][r.get("cut")] += 1
    if len(by) > 1:
        for k, c in by.items():
            print(f"    {k}：" + "，".join(f"{x} {n}" for x, n in c.most_common()))
    rej = []
    with open(dec_path, encoding="utf-8") as f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") == "scene_command_rejected" and (not a.scene or str(d.get("scene")) == a.scene):
                rej.append(d)
    if rej:
        print(f"\n被拒的主人声道口令 {len(rej)} 条：")
        for d in rej[-10:]:
            print(f"  {d.get('at', '')[11:19]}「{d.get('text')}」→ {d.get('reason')}")


if __name__ == "__main__":
    sys.exit(main())
