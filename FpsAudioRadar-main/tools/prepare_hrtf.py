#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把公开的 MIT KEMAR SOFA（水平面）转成运行时用的紧凑 NPZ 模板。

此脚本只在重新生成 data/hrtf/*.npz 时需要运行；运行主程序不需要
h5py / scipy。

    pip install h5py scipy
    python tools/prepare_hrtf.py --sofa mit_kemar_large_pinna.sofa \
        --output data/hrtf/mit_kemar_large_pinna_48k.npz

SOFA 下载：https://sofacoustics.org/data/database/mit/
"""

import argparse
import hashlib
import math
from pathlib import Path

import h5py
import numpy as np
from scipy.signal import resample_poly

TARGET_SR = 48000
NFFT = 2048


def build(sofa_path: Path, target_sr: int = TARGET_SR, nfft: int = NFFT):
    with h5py.File(sofa_path, "r") as sofa:
        positions = sofa["SourcePosition"][...]
        horizontal = np.abs(positions[:, 1]) < 1e-6   # elevation = 0
        # SOFA 球坐标：azimuth 正方向为左；本项目采用右正，所以取负。
        angles = -positions[horizontal, 0].astype(np.float64)
        angles = (angles + 180.0) % 360.0 - 180.0
        order = np.argsort(angles)
        angles = angles[order]
        ir = sofa["Data.IR"][...][horizontal].astype(np.float64)[order]  # [M, 2, N]
        sr = int(round(float(sofa["Data.SamplingRate"][0])))
    if sr != target_sr:
        g = math.gcd(sr, target_sr)
        ir = resample_poly(ir, target_sr // g, sr // g, axis=-1)
    hrtf = np.fft.rfft(ir, n=nfft, axis=-1)  # [M, 2, F]
    # 转成 [角度, 耳(左/右), 频率]
    return angles.astype(np.float32), ir.astype(np.float32), hrtf.astype(np.complex64)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sofa", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    args = ap.parse_args()
    angles, hrir, hrtf = build(args.sofa)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(args.sofa.read_bytes()).hexdigest()
    np.savez_compressed(
        args.output,
        angles_deg=angles, hrir=hrir, hrtf=hrtf,
        sample_rate=np.int32(TARGET_SR), nfft=np.int32(NFFT),
        coordinate_convention=np.array("0=front, +90=right, -90=left, +/-180=rear"),
        source_sha256=np.array(digest),
    )
    print(f"saved {args.output} ({len(angles)} angles, sha256={digest})")


if __name__ == "__main__":
    main()
