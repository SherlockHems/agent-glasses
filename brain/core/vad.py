"""L0 断句用的人声检测：Silero VAD v6（onnx），流式，每 512 个样本（32 毫秒）出一个「是人声」的概率。

为什么不用能量门：真机屋里底噪 -54～-48 dBFS（安静时 -74），能量门的门槛跟着底噪走，底噪一高、停顿帧也过门槛，
15 句全是 8 秒强切。Silero 看的是「像不像人声」，不看绝对电平，底噪高低、空调声、键盘声都不怎么影响它。
实测屋里底噪 -54～-48 的录音，字召回 57%（能量门 37%），多出来的乱字 11 个（能量门 71 个）。

模型：faster-whisper 1.2.1 自带的 silero_vad_v6.onnx（MIT 许可），拷在 brain/assets/silero_vad_v6.onnx（1.2MB）；
输入 [n, 576] = 64 个上一块的尾巴样本 + 512 个新样本，加 LSTM 状态 h / c [1, 1, 128]；n 个块按时间顺序一起算。
依赖 numpy + onnxruntime；没有就 available() 为 False，断句自动退回能量门。

眼镜 MIC 原始电平很低（人声 -50～-25 dBFS），直接喂 Silero 会漏轻声，所以先做自动增益：按最近几秒的峰值把电平拉到约 -6 dBFS
（增益夹在 1～gain_max 倍、只慢慢变），静音时不会把底噪放到天上（增益上限）。
"""
import os
import sys

from .util import BRAIN_DIR, log

DEFAULT_MODEL = os.path.join(BRAIN_DIR, "assets", "silero_vad_v6.onnx")
_FALLBACK_MODELS = [
    # faster-whisper 自带的同一份（brain/assets 里那份丢了时用）
    os.path.join(os.path.dirname(os.__file__), "site-packages", "faster_whisper", "assets", "silero_vad_v6.onnx"),
]


def find_model(path=None):
    for p in [path or DEFAULT_MODEL] + _FALLBACK_MODELS:
        if p and os.path.exists(os.path.expanduser(p)):
            return os.path.expanduser(p)
    return None


_SESSIONS = {}


def _session(path):
    """onnx 会话进程内共用一份（只读，线程安全）；每个 SileroVAD 自己带 LSTM 状态。"""
    s = _SESSIONS.get(path)
    if s is None:
        import onnxruntime as ort
        o = ort.SessionOptions()
        o.inter_op_num_threads = 1
        o.intra_op_num_threads = 1
        o.enable_cpu_mem_arena = False
        o.log_severity_level = 4
        s = _SESSIONS[path] = ort.InferenceSession(path, providers=["CPUExecutionProvider"], sess_options=o)
    return s


def available(path=None):
    """→ (能不能用, 原因)。"""
    p = find_model(path)
    if not p:
        return False, f"没有模型文件（{path or DEFAULT_MODEL}）"
    try:
        import numpy  # noqa: F401
        _session(p)
    except Exception as e:  # noqa: BLE001
        return False, f"onnxruntime / numpy 不可用：{e}"
    return True, p


class SileroVAD:
    """流式 Silero：prob(pcm16 bytes) → 这段里各 32ms 块的最大人声概率（这段不足一块时沿用上一块的值）。"""
    CHUNK = 512
    CTX = 64

    def __init__(self, model_path=None, gain_target_dbfs=-6.0, gain_max=100.0, gain_window_s=4.0):
        import numpy as np
        self.np = np
        p = find_model(model_path)
        if not p:
            raise FileNotFoundError(model_path or DEFAULT_MODEL)
        self.path = p
        self.sess = _session(p)
        self.target = 32768.0 * 10 ** (gain_target_dbfs / 20.0) / 32768.0
        self.gain_max = float(gain_max)
        self.win_chunks = max(1, int(gain_window_s * 16000 / self.CHUNK))
        self.reset()

    def reset(self):
        np = self.np
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros((1, 1, 128), dtype=np.float32)
        self.ctx = np.zeros(self.CTX, dtype=np.float32)
        self.buf = np.zeros(0, dtype=np.float32)
        self.peaks = []                 # 最近几秒每块的峰值（算自动增益）
        self.gain = None
        self.last = 0.0

    def _gain(self, peak):
        self.peaks.append(peak)
        if len(self.peaks) > self.win_chunks:
            del self.peaks[0]
        ref = max(self.peaks)
        want = min(self.gain_max, max(1.0, self.target / ref)) if ref > 0 else self.gain_max
        if self.gain is None:
            self.gain = want
        elif want < self.gain:
            self.gain = want                            # 变响：立刻降（别削顶）
        else:
            self.gain = self.gain * 0.9 + want * 0.1    # 变轻：慢慢升
        return self.gain

    def prob(self, pcm):
        np = self.np
        a = np.frombuffer(pcm[: len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
        buf = np.concatenate([self.buf, a]) if self.buf.size else a
        n = buf.size // self.CHUNK
        if n == 0:
            self.buf = buf
            return self.last
        chunks = buf[: n * self.CHUNK].reshape(n, self.CHUNK)
        self.buf = buf[n * self.CHUNK:].copy()
        rows = []
        ctx = self.ctx
        for ch in chunks:
            g = self._gain(float(np.abs(ch).max()))
            x = np.clip(ch * g, -1.0, 1.0)
            rows.append(np.concatenate([ctx, x]))
            ctx = x[-self.CTX:]
        self.ctx = ctx
        out, self.h, self.c = self.sess.run(None, {"input": np.stack(rows).astype(np.float32), "h": self.h, "c": self.c})
        self.last = float(np.max(out))
        return self.last


def make_vad(cfg_scene):
    """按 config [scene] vad_engine 造一个人声检测器：silero → SileroVAD；energy 或 silero 不可用 → None（= 能量门）。"""
    eng = str(cfg_scene.get("vad_engine", "silero")).lower()
    if eng != "silero":
        return None, "energy"
    ok, why = available(cfg_scene.get("vad_model") or None)
    if not ok:
        log.warning("Silero VAD 用不了（%s），L0 断句退回能量门", why)
        return None, "energy"
    try:
        return SileroVAD(why, gain_target_dbfs=float(cfg_scene.get("vad_gain_target_dbfs", -6.0)),
                         gain_max=float(cfg_scene.get("vad_gain_max", 100.0))), "silero"
    except Exception as e:  # noqa: BLE001
        log.warning("Silero VAD 初始化失败（%s），L0 断句退回能量门", e)
        return None, "energy"


if __name__ == "__main__":   # python3 -m core.vad <wav>：打印每 100ms 的概率
    from . import audio as au
    pcm, _ = au.wav_to_pcm(open(sys.argv[1], "rb").read())
    v = SileroVAD()
    for i in range(0, len(pcm) - 3200 + 1, 3200):
        print(f"{i / 32000:6.1f} {au.dbfs((sum(x * x for x in au._arr(pcm[i:i + 3200])[::4]) / 800) ** 0.5):6.1f} "
              f"{v.prob(pcm[i:i + 3200]):.2f}")
