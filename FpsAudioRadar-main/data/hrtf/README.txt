MIT KEMAR HRTF 模板数据（水平面）
==================================

文件
----
mit_kemar_large_pinna_48k.npz
    angles_deg : float32 [72]     右正方位角：0=正前，+90=正右，-90=正左，±180=正后
    hrtf       : complex64 [72,2,1025]  48 kHz / nfft=2048 的双耳频率响应 [角度, 耳(左/右), 频率]
    hrir       : float32 [72,2,558]     48 kHz 双耳脉冲响应 [角度, 耳(左/右), 采样]
    sample_rate: 48000
    nfft       : 2048

原始数据
--------
MIT Media Lab, KEMAR HRTF measurements（large pinna，水平面 elevation=0°）
SOFA 来源：https://sofacoustics.org/data/database/mit/
本次转换使用：mit_kemar_large_pinna.sofa
原始 SOFA SHA-256：93a6f4e1a21fb2f16162fbe49508c35e5ddbcc60acfe7e3c4aa2847364d066d7
原始采样率 44100 Hz，转换为 48000 Hz（scipy.signal.resample_poly）。

许可
----
SOFA 文件内 License 属性原文：
"This HRTF data is provided without any usage restrictions. It is requested that
you cite Gardner and Martin (1995) when using this data for research or commercial
applications."

请引用：
Gardner, W. G., and Martin, K. D. (1995). "HRTF measurements of a KEMAR,"
J. Acoust. Soc. Am. 97, 3907–3908.

重新生成
--------
需要仅用于离线预处理的 h5py 与 scipy（运行主程序不需要）：
    pip install h5py scipy
    python tools/prepare_hrtf.py --sofa mit_kemar_large_pinna.sofa \
        --output data/hrtf/mit_kemar_large_pinna_48k.npz

说明
----
模板只覆盖水平面，不含仰角/上下楼层信息。双声道路径用这些模板与游戏
HRTF 后的双耳音频做协方差投影匹配，因此前后判断依赖耳廓谱形线索，
在混响、低通/遮挡、多声源重叠时可能不可靠——这是双耳音频本身的限制。
