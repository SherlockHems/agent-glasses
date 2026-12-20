#!/usr/bin/env python3
"""假 codex（测试用，不花额度）：config slow.codex 指到这个文件即可。

认的参数同真 codex exec：--output-schema <路径> -o <输出文件> [-i 图片] … -- <prompt>
按 schema 文件名回固定 JSON：slow_schema.json → 指挥单 + photo_policy；summary_schema.json → 场景小结。
环境变量：
  FAKE_CODEX_DELAY      假装思考几秒（默认 1.0）
  FAKE_CODEX_INTERVAL   photo_policy.interval_s（默认 7）
  FAKE_CODEX_MODE       photo_policy.mode（默认 interval）
  FAKE_CODEX_LOG        每次调用追加一行 JSON（schema、带没带图、prompt 开头）到这个文件
"""
import json
import os
import sys
import time


def main():
    argv = sys.argv[1:]
    if argv[:2] == ["features", "list"]:        # core/codexbox.py 先来问有哪些开关
        return print("shell_tool  stable  true")
    schema = outf = img = None
    prompt = argv[-1] if argv else ""
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--output-schema":
            schema = argv[i + 1]
            i += 2
            continue
        if a == "-o":
            outf = argv[i + 1]
            i += 2
            continue
        if a == "-i":
            img = argv[i + 1]
            i += 2
            continue
        if a == "--":
            prompt = " ".join(argv[i + 1:])
            break
        i += 1
    time.sleep(float(os.environ.get("FAKE_CODEX_DELAY", "1.0")))
    name = os.path.basename(schema or "")
    if name.startswith("summary"):
        n = prompt.count("\n[")
        obj = {"title": "替身小结", "summary_md": f"## 一句话\n替身小结：文字记录约 {n} 行。\n\n## 要点\n- 替身要点"}
    else:
        tick = "本次输入（场景定时轮" in prompt
        obj = {"directive": "替身指挥单（" + ("定时轮" if tick else "快反后") + "）：盯对方报的数字",
               "correction": "",
               "addition": "替身补充一行" if (tick and "上一轮之后没有新的快反" not in prompt) else "",
               "notes": "fake",
               "photo_policy": {"mode": os.environ.get("FAKE_CODEX_MODE", "interval"),
                                "interval_s": int(os.environ.get("FAKE_CODEX_INTERVAL", "7")),
                                "watch": "对方手里的材料", "reason": "替身"}}
    if outf:
        with open(outf, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
    lg = os.environ.get("FAKE_CODEX_LOG")
    if lg:
        with open(lg, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "schema": name, "image": bool(img and os.path.exists(img)),
                                "tick": "本次输入（场景定时轮" in prompt, "head": prompt[:80]}, ensure_ascii=False) + "\n")
    print(json.dumps(obj, ensure_ascii=False))


if __name__ == "__main__":
    main()
