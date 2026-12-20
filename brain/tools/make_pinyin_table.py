#!/usr/bin/env python3
"""生成 brain/assets/pinyin_gbk.txt：GBK 里全部汉字（含繁体）→ 不带声调的拼音，口令拼音模糊匹配用（core/pinyin.py）。

用 macOS 自带的 CoreFoundation（CFStringTransform：Mandarin → Latin，再去声调），不装 pypinyin、不联网。
多音字只取系统默认读音（「长」→ zhang），口令词里的字都是常用读音，够用。
文件每行「拼音 字字字…」，约 400 行。重新生成：python3 brain/tools/make_pinyin_table.py
"""
import collections
import ctypes
import ctypes.util
import os

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "pinyin_gbk.txt")


def main():
    cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))
    cf.CFStringCreateMutable.restype = ctypes.c_void_p
    cf.CFStringCreateMutable.argtypes = [ctypes.c_void_p, ctypes.c_long]
    cf.CFStringAppendCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
    cf.CFStringTransform.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
    cf.CFStringTransform.restype = ctypes.c_bool
    cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    utf8 = 0x08000100
    m2l = ctypes.c_void_p.in_dll(cf, "kCFStringTransformMandarinLatin")
    strip = ctypes.c_void_p.in_dll(cf, "kCFStringTransformStripDiacritics")
    buf = ctypes.create_string_buffer(64)
    groups = collections.defaultdict(list)
    for cp in range(0x4E00, 0x9FA6):
        ch = chr(cp)
        try:
            ch.encode("gbk")
        except UnicodeEncodeError:
            continue
        m = cf.CFStringCreateMutable(None, 0)
        cf.CFStringAppendCString(m, ch.encode(), utf8)
        cf.CFStringTransform(m, None, m2l, False)
        cf.CFStringTransform(m, None, strip, False)
        cf.CFStringGetCString(m, buf, 64, utf8)
        cf.CFRelease(m)
        py = buf.value.decode().strip().lower()
        if py.isascii() and py.isalpha():
            groups[py].append(ch)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("# 汉字 → 拼音（不带声调），tools/make_pinyin_table.py 用 macOS CFStringTransform 生成；每行「拼音 字…」\n")
        for py in sorted(groups):
            f.write(f"{py} {''.join(groups[py])}\n")
    print(f"{sum(len(v) for v in groups.values())} 个字，{len(groups)} 个音节 → {OUT}")


if __name__ == "__main__":
    main()
