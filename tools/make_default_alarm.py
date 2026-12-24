# -*- coding: utf-8 -*-
"""纯标准库合成「纯白瓷 · 基准」默认闹钟音（MIT 安全原创）"""

import argparse
import math
import struct
import wave
from pathlib import Path

# === 已定稿参数（纯白瓷 · 基准 / pure_porcelain_ref）===
SAMPLE_RATE = 44100
BASE_FREQ = 1760.0       # A6
BLEND_IRON = 0.00        # 0% 铁风铃
TAP_GAIN = 1.15          # 银勺轻碰杯沿瞬态倍率
DECAY_SCALE = 0.50       # 干脆收尾缩放
SHIMMER = 0.00           # 无颤音拍频偏移
TEMPO = 1.01             # 节奏速度倍率
TWIN_SHIMMER = False     # 关闭双铃叠层
DURATION = 3.96          # 总时长（秒）
PEAK_GAIN = 0.68         # 输出峰值归一化
FADE_OUT_S = 0.25        # 末尾防爆音淡出（秒）

# 基础 8 次敲击节奏（4.0s 基准，按 TEMPO 等比缩放）：
# (触发秒, 力度, 明亮度, 余韵倍率)
BASE_STRIKES = [
    # 叮 - 铃 - 铃
    (0.06, 0.95, 0.96, 1.00),
    (0.21, 0.80, 1.08, 0.92),
    (0.35, 0.70, 1.15, 1.18),
    # 停顿（保留干净的瓷声余韵）
    # 叮 - 铃 - 叮 - 铃 - 铃
    (1.12, 1.00, 0.98, 1.02),
    (1.28, 0.82, 1.10, 0.94),
    (1.51, 0.96, 1.02, 0.98),
    (1.66, 0.84, 1.14, 0.96),
    (1.80, 0.92, 1.22, 1.32),
]

# 极轻微的杯沿落点起伏（保持在 A6 周围 ±0.4% 内，避免机械重复）
PITCH_MULTS = [1.000, 1.003, 0.998, 1.001, 1.004, 0.999, 1.002, 1.004]

# 纯白瓷泛音：(频率倍率, 振幅, 基础衰减 tau 秒)
# 经 DECAY_SCALE=0.50 缩放后，主音 tau 约 0.43s，高频瓷声快速收敛干净
PORCELAIN_PARTIALS = [
    (1.000, 1.00, 0.86),
    (2.710, 0.26, 0.34),
    (4.620, 0.12, 0.14),
    (6.800, 0.05, 0.06),
]


def add_porcelain_strike(
    buf: list[float],
    start_s: float,
    freq: float,
    amp: float,
    brightness: float,
    decay_mult: float,
) -> None:
    n_total = len(buf)
    start_idx = int(start_s * SAMPLE_RATE)
    if start_idx >= n_total:
        return
    remain = n_total - start_idx
    two_pi = 2.0 * math.pi

    # 1) 纯净白瓷本体（纯正弦叠加，SHIMMER=0.00 无金属晃动拍频）
    atk_samples = max(1, int(0.0018 * SAMPLE_RATE))
    for ratio, p_amp, base_tau in PORCELAIN_PARTIALS:
        f = freq * ratio
        if f > 15500.0:
            continue
        eff_tau = max(0.01, base_tau * DECAY_SCALE * decay_mult)
        weight = p_amp * (brightness if ratio > 1.5 else 1.0)
        end_i = min(remain, int(-eff_tau * math.log(0.0006) * SAMPLE_RATE))
        w = two_pi * f / SAMPLE_RATE
        inv_tau = 1.0 / (eff_tau * SAMPLE_RATE)

        for i in range(end_i):
            env = math.exp(-i * inv_tau)
            if i < atk_samples:
                env *= i / atk_samples
            buf[start_idx + i] += amp * weight * env * math.sin(w * i)

    # 2) 小银勺轻触白瓷杯沿瞬态（由 TAP_GAIN=1.15 控制脆度）
    tap_tones = [
        (min(freq * 3.85, 14500.0), 0.16 * TAP_GAIN, 0.0040),
        (min(freq * 5.20, 15500.0), 0.08 * TAP_GAIN, 0.0022),
    ]
    tap_atk = max(1, int(0.0005 * SAMPLE_RATE))
    for tf, t_amp, t_tau in tap_tones:
        t_len = min(remain, int(0.035 * SAMPLE_RATE))
        wt = two_pi * tf / SAMPLE_RATE
        t_inv_tau = 1.0 / (t_tau * SAMPLE_RATE)
        for i in range(t_len):
            env = math.exp(-i * t_inv_tau)
            if i < tap_atk:
                env *= i / tap_atk
            buf[start_idx + i] += amp * t_amp * env * math.sin(wt * i)


def generate_porcelain_alarm() -> list[float]:
    n_samples = int(round(DURATION * SAMPLE_RATE))
    buf = [0.0] * n_samples

    for (start_s, amp, brightness, decay_mult), p_mult in zip(
        BASE_STRIKES, PITCH_MULTS
    ):
        add_porcelain_strike(
            buf=buf,
            start_s=start_s / TEMPO,
            freq=BASE_FREQ * p_mult,
            amp=amp,
            brightness=brightness,
            decay_mult=decay_mult,
        )

    # 峰值归一化
    max_abs = max((abs(x) for x in buf), default=0.0)
    if max_abs > 1e-9:
        scale = PEAK_GAIN / max_abs
        buf = [x * scale for x in buf]

    # 末尾余弦柔滑淡出（确保循环无咔嗒声）
    fade_samples = min(n_samples, int(FADE_OUT_S * SAMPLE_RATE))
    denom = max(fade_samples - 1, 1)
    start_fade = n_samples - fade_samples
    for k in range(fade_samples):
        buf[start_fade + k] *= 0.5 * (1.0 + math.cos(math.pi * (k / denom)))

    return buf


def save_wav(path: Path, samples: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = [max(-32767, min(32767, int(round(s * 32767.0)))) for s in samples]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(struct.pack(f"<{len(pcm)}h", *pcm))


def main() -> None:
    default_out = (
        Path(__file__).resolve().parent.parent / "assets" / "default_alarm.wav"
    )
    parser = argparse.ArgumentParser(description="生成纯白瓷默认闹钟音 WAV")
    parser.add_argument("--out", type=Path, default=default_out)
    args = parser.parse_args()

    save_wav(args.out, generate_porcelain_alarm())
    size_kb = args.out.stat().st_size / 1024
    print(f"已生成 [纯白瓷 · 基准 A6] -> {args.out} ({DURATION:.2f}s, {size_kb:.1f} KB)")


if __name__ == "__main__":
    main()
