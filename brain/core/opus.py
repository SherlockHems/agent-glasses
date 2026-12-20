"""Opus 解码（出门走 Tailscale 时手机把两路声音压成 Opus 再给，省流量）。ctypes 调本机 libopus（brew 装的 ffmpeg 自带）。

手机 GlassPhone 0.5.2 的包格式：连续的 [2 字节大端长度][一个 Opus 包]，一包 = 20ms = 320 样本（16k 单声道）。
块边界无缝靠「一个解码器一直解下去」：只有响应头 X-Codec-Reset: 1 时才重建解码器。
libopus 找不到 → available() 为 False，大脑走 Tailscale 时也不要压缩（流量大，但能用）。
编码器（OpusEncoder）给假手机和转写实测用，参数和手机一致（VOIP、语音、VBR、复杂度 5）。
"""
import ctypes
import os
import struct
import threading

RATE = 16000
FRAME_SAMPLES = 320
FRAME_BYTES = 640
_MAX_FRAME = 5760          # 120ms @48k，libopus 解码缓冲上限

_LIB_PATHS = ("/opt/homebrew/lib/libopus.0.dylib", "/opt/homebrew/lib/libopus.dylib",
              "/usr/local/lib/libopus.0.dylib", "/usr/local/lib/libopus.dylib", "libopus.so.0")
_lib = None
_lib_err = None
_lock = threading.Lock()

# opus_defines.h
OPUS_APPLICATION_VOIP = 2048
OPUS_SET_BITRATE = 4002
OPUS_SET_VBR = 4006
OPUS_SET_COMPLEXITY = 4010
OPUS_SET_SIGNAL = 4024
OPUS_SIGNAL_VOICE = 3001
OPUS_GET_LOOKAHEAD = 4027


def _load():
    global _lib, _lib_err
    with _lock:
        if _lib is not None or _lib_err is not None:
            return _lib
        for p in (os.environ.get("BRAIN_LIBOPUS"),) + _LIB_PATHS:
            if not p:
                continue
            try:
                lib = ctypes.CDLL(p)
            except OSError:
                continue
            lib.opus_decoder_create.restype = ctypes.c_void_p
            lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_decode.restype = ctypes.c_int
            lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                        ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
            lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
            lib.opus_encoder_create.restype = ctypes.c_void_p
            lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_encode.restype = ctypes.c_int32
            lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16), ctypes.c_int,
                                        ctypes.c_char_p, ctypes.c_int32]
            lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
            # 可变参数函数：只声明固定部分（Python 3.14 在 arm64 上按可变参数约定传后面的参数，实测设码率能读回）
            lib.opus_encoder_ctl.restype = ctypes.c_int
            lib.opus_encoder_ctl.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.opus_get_version_string.restype = ctypes.c_char_p
            _lib = lib
            return lib
        _lib_err = "找不到 libopus（brew install opus）"
        return None


def available():
    return _load() is not None


def version():
    lib = _load()
    return lib.opus_get_version_string().decode() if lib else None


def unpack(body):
    """[2 字节大端长度][包]… → 包列表。格式不对抛 ValueError。"""
    out, i, n = [], 0, len(body)
    while i < n:
        if i + 2 > n:
            raise ValueError(f"Opus 包长度字段被截断（位置 {i}）")
        ln = struct.unpack_from(">H", body, i)[0]
        i += 2
        if not (1 <= ln <= 1275) or i + ln > n:
            raise ValueError(f"Opus 包长度 {ln} 不对（位置 {i - 2}）")
        out.append(bytes(body[i:i + ln]))
        i += ln
    return out


def pack(packets):
    return b"".join(struct.pack(">H", len(p)) + p for p in packets)


class OpusDecoder:
    """有状态的流式解码器：连续的包用同一个解码器解，块边界无缝。"""

    def __init__(self, rate=RATE, channels=1):
        lib = _load()
        if lib is None:
            raise RuntimeError(_lib_err)
        err = ctypes.c_int()
        self._lib = lib
        self._st = lib.opus_decoder_create(rate, channels, ctypes.byref(err))
        if err.value != 0 or not self._st:
            raise RuntimeError(f"opus_decoder_create 失败 {err.value}")
        self._buf = (ctypes.c_int16 * _MAX_FRAME)()
        self.packets = 0

    def decode_packet(self, pkt):
        n = self._lib.opus_decode(self._st, pkt, len(pkt), self._buf, _MAX_FRAME, 0)
        if n < 0:
            raise ValueError(f"opus_decode 出错 {n}")
        self.packets += 1
        return ctypes.string_at(self._buf, n * 2)

    def decode(self, body):
        """一个响应体（多个包）→ PCM16 小端。"""
        return b"".join(self.decode_packet(p) for p in unpack(body))

    def __del__(self):
        try:
            if self._st:
                self._lib.opus_decoder_destroy(self._st)
                self._st = None
        except Exception:  # noqa: BLE001
            pass


class OpusEncoder:
    """和手机 OpusPack.newEncoder 同参数（给假手机和转写实测用）。"""

    def __init__(self, kbps=24, rate=RATE, complexity=5):
        lib = _load()
        if lib is None:
            raise RuntimeError(_lib_err)
        err = ctypes.c_int()
        self._lib = lib
        self._st = lib.opus_encoder_create(rate, 1, OPUS_APPLICATION_VOIP, ctypes.byref(err))
        if err.value != 0 or not self._st:
            raise RuntimeError(f"opus_encoder_create 失败 {err.value}")
        for req, val in ((OPUS_SET_BITRATE, int(kbps) * 1000), (OPUS_SET_VBR, 1),
                         (OPUS_SET_COMPLEXITY, int(complexity)), (OPUS_SET_SIGNAL, OPUS_SIGNAL_VOICE)):
            r = lib.opus_encoder_ctl(self._st, req, ctypes.c_int32(val))
            if r != 0:
                raise RuntimeError(f"opus_encoder_ctl({req}) 失败 {r}")
        self._out = ctypes.create_string_buffer(1275)
        self.kbps = kbps

    def encode_frames(self, pcm):
        """pcm 的整帧部分 → (打包后的 body, 帧数)；不满一帧的尾巴不编。"""
        n = len(pcm) // FRAME_BYTES
        parts = []
        for f in range(n):
            frame = pcm[f * FRAME_BYTES:(f + 1) * FRAME_BYTES]
            arr = (ctypes.c_int16 * FRAME_SAMPLES).from_buffer_copy(frame)
            ln = self._lib.opus_encode(self._st, arr, FRAME_SAMPLES, self._out, 1275)
            if ln < 0:
                raise ValueError(f"opus_encode 出错 {ln}")
            parts.append(struct.pack(">H", ln) + self._out.raw[:ln])
        return b"".join(parts), n

    def __del__(self):
        try:
            if self._st:
                self._lib.opus_encoder_destroy(self._st)
                self._st = None
        except Exception:  # noqa: BLE001
            pass
