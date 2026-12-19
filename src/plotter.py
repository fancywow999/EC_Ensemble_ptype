# -*- coding: utf-8 -*-
"""
湖南省全县级 ECMWF 集合预报降水类型（ptype）概率时序图绘制模块

设计要点：
- 继承怀化版高级气象配色方案与简洁大字号排版风格
- 跨平台中英混排字体（兼容 macOS 与 GitHub Actions Ubuntu Runner）：
  * 英文/数字：Times New Roman -> Liberation Serif -> DejaVu Serif
  * 中文常规：SimSun -> SimSong -> Noto Serif CJK SC -> Songti SC -> Microsoft YaHei -> PingFang SC -> Noto Sans CJK SC
  * 县名粗体：macOS 用 Songti SC 粗宋，Linux/Ubuntu 用 Noto Serif CJK SC Bold，自动回退描边加粗
- 输出目录严格遵循：{out_root}/{起报时间}/{地级市名}/{县市区名}_{起报时间}起报.png
- 体积优化：绘图后通过 Pillow 无失真自适应 64 色调色板量化 + PNG optimize 压缩，
  单张高清图体积可由 ~150 KB 压缩至 ~35-55 KB（节省 ~70% 上传流量，肉眼无损）
"""

from __future__ import annotations

import datetime as dt
import io
import logging
from pathlib import Path
from typing import Dict, List, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.font_manager as fm
import matplotlib.patches as mpatches
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.offsetbox import AnchoredOffsetbox, HPacker, TextArea
from PIL import Image

logger = logging.getLogger(__name__)

# ECMWF 降水类型编码 (WMO Code Table 4.201 / paramId=260015) 与高级配色方案
PTYPE_SPEC = [
    (0, "无降水", "#EAEFF4"),     # 雾灰蓝白
    (1, "雨", "#3EA884"),         # 翡翠青绿
    (7, "雨夹雪", "#8B63C4"),     # 烟紫罗兰
    (6, "湿雪", "#6BB8E8"),       # 冰川浅蓝
    (5, "雪", "#2A5CA8"),         # 极地钴蓝
    (8, "冰粒", "#EDA236"),       # 琥珀暖金
    (3, "冻雨", "#DC485C"),       # 绯红珊瑚
    (12, "冻毛毛雨", "#7E213F"),  # 深酒勃艮第
]

_AVAILABLE_FONTS: set[str] = set()


def setup_fonts() -> str:
    """
    配置跨平台中英混排字体（支持 macOS、Windows 及 GitHub Actions Ubuntu）。
    """
    global _AVAILABLE_FONTS
    _AVAILABLE_FONTS = {f.name for f in fm.fontManager.ttflist}

    latin_pref = ["Times New Roman", "Liberation Serif", "Times", "DejaVu Serif"]
    cjk_pref = [
        "SimSun",
        "SimSong",
        "Noto Serif CJK SC",
        "Noto Serif CJK JP",
        "Songti SC",
        "STSong",
        "Microsoft YaHei",
        "PingFang SC",
        "PingFang HK",
        "Noto Sans CJK SC",
        "Noto Sans CJK JP",
        "Hiragino Sans GB",
        "Arial Unicode MS",
    ]

    font_chain: List[str] = []
    for name in latin_pref:
        if name in _AVAILABLE_FONTS:
            font_chain.append(name)
            break
    for name in cjk_pref:
        if name in _AVAILABLE_FONTS and name not in font_chain:
            font_chain.append(name)
    font_chain.append("DejaVu Sans")

    plt.rcParams["font.family"] = font_chain
    plt.rcParams["font.sans-serif"] = font_chain
    plt.rcParams["axes.unicode_minus"] = False

    chosen_str = " + ".join(font_chain[:3])
    logger.info("已配置绘图字体链：%s", chosen_str)
    return chosen_str


def _make_bold_cjk_props(fontsize: float, color: str = "#0F172A") -> Dict:
    """返回县名粗体宋体文本属性（兼容 macOS Songti SC 与 Ubuntu Noto Serif CJK SC）。"""
    if not _AVAILABLE_FONTS:
        setup_fonts()

    if "Songti SC" in _AVAILABLE_FONTS:
        return {
            "fontsize": fontsize,
            "color": color,
            "fontfamily": ["Times New Roman", "Songti SC"],
        }
    if "Noto Serif CJK SC" in _AVAILABLE_FONTS:
        return {
            "fontsize": fontsize,
            "color": color,
            "fontweight": "bold",
            "fontfamily": ["Liberation Serif", "Noto Serif CJK SC"],
        }
    return {
        "fontsize": fontsize,
        "color": color,
        "fontweight": "bold",
        "path_effects": [pe.withStroke(linewidth=0.65, foreground=color)],
    }


def _add_bold_prefix_title(
    ax: plt.Axes,
    bold_text: str,
    normal_text: str,
    x: float,
    y: float,
    fontsize: float,
    color: str = "#0F172A",
) -> None:
    """在坐标轴相对坐标 (x, y) 处以基线对齐绘制“粗体县名 + 常规后缀”混合标题。"""
    children = [TextArea(bold_text, textprops=_make_bold_cjk_props(fontsize, color))]
    if normal_text:
        children.append(TextArea(normal_text, textprops={"fontsize": fontsize, "color": color}))
    packer = HPacker(children=children, align="baseline", pad=0, sep=0)
    box = AnchoredOffsetbox(
        loc="lower left",
        child=packer,
        frameon=False,
        bbox_to_anchor=(x, y),
        bbox_transform=ax.transAxes,
        pad=0.0,
        borderpad=0.0,
    )
    ax.add_artist(box)


def _compute_probabilities(station_cube: np.ndarray) -> Dict[int, np.ndarray]:
    n_members = station_cube.shape[1]
    return {
        code: np.sum(station_cube == code, axis=1) / n_members * 100.0
        for code, _, _ in PTYPE_SPEC
    }


def _compute_bar_widths(steps: np.ndarray) -> np.ndarray:
    s = steps.astype(np.float64)
    if len(s) == 1:
        return np.array([4.8])
    diffs = np.diff(s)
    left_gap = np.concatenate([[diffs[0]], diffs])
    right_gap = np.concatenate([diffs, [diffs[-1]]])
    local_gap = np.minimum(left_gap, right_gap)
    # 3h 加密柱略加宽比例（0.80）以保持饱满清晰，6h 柱维持 0.78
    ratios = np.where(local_gap <= 3.5, 0.80, 0.78)
    return local_gap * ratios


def _find_step_transition_x(steps: np.ndarray) -> float | None:
    """若存在 3h -> 6h 步长切换（如 72h -> 78h），返回两柱间隙中点坐标用于画轻量分界线。"""
    if len(steps) < 3:
        return None
    diffs = np.diff(steps)
    for i in range(1, len(diffs)):
        if diffs[i - 1] == 3 and diffs[i] == 6:
            return float(steps[i]) + 3.0
    return None


def _save_optimized_png(
    fig: plt.Figure,
    out_path: Path,
    dpi: int = 160,
    quantize_colors: int = 64,
) -> int:
    """
    先高清晰度渲染至内存，再用 Pillow 做无抖动自适应调色板索引量化 + PNG optimize 压缩，
    大幅降低 PNG 文件体积（单站约 40 KB，总览图约 120-200 KB）同时保持文字与色块锐利清晰。
    """
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi)
    buf.seek(0)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(buf) as img:
        rgb = img.convert("RGB")
        quantized = rgb.quantize(
            colors=quantize_colors,
            method=Image.Quantize.FASTOCTREE,
            dither=Image.Dither.NONE,
        )
        quantized.save(out_path, format="PNG", optimize=True, compress_level=9)

    return out_path.stat().st_size


def plot_county_chart(
    station: Dict,
    init_bjt: dt.datetime,
    steps: np.ndarray,
    station_cube: np.ndarray,
    out_path: Path,
    dpi: int = 160,
) -> int:
    """绘制单个县市区的 ECMWF 集合预报降水类型概率时序图，返回保存后的字节数。"""
    probs = _compute_probabilities(station_cube)

    fig, ax = plt.subplots(figsize=(16.2, 6.6), dpi=dpi)
    fig.patch.set_facecolor("#FFFFFF")
    ax.set_facecolor("#FAFBFC")

    x = steps.astype(np.float64)
    widths = _compute_bar_widths(steps)
    bottom = np.zeros_like(x, dtype=np.float64)

    for code, _, color in PTYPE_SPEC:
        vals = probs[code]
        ax.bar(
            x,
            vals,
            width=widths,
            bottom=bottom,
            color=color,
            edgecolor="white",
            linewidth=0.35,
            zorder=3,
        )
        bottom += vals

    ax.set_ylim(0, 100)
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.yaxis.grid(True, linestyle="--", linewidth=0.65, color="#CBD5E1", alpha=0.8, zorder=1)
    ax.set_axisbelow(True)

    pad_left = widths[0] * 0.72
    pad_right = widths[-1] * 0.72
    ax.set_xlim(x[0] - pad_left, x[-1] + pad_right)

    # 主刻度：每 12h（所有 08 / 20 时）显示 MM-DD HH；
    # 次刻度：覆盖其余所有实际预报柱（前 72h 每 3h，后段每 6h），确保每根柱子都有清晰刻度对应
    major_steps: List[int] = []
    major_labels: List[str] = []
    minor_steps: List[int] = []
    for s in steps:
        s_int = int(s)
        t = init_bjt + dt.timedelta(hours=s_int)
        if t.hour in (8, 20):
            major_steps.append(s_int)
            major_labels.append(t.strftime("%m-%d %H"))
        else:
            minor_steps.append(s_int)

    transition_x = _find_step_transition_x(steps)
    if transition_x is not None:
        ax.axvline(
            transition_x,
            color="#64748B",
            linestyle="--",
            linewidth=0.9,
            alpha=0.6,
            zorder=4,
        )

    ax.set_xticks(major_steps)
    ax.set_xticklabels(major_labels, rotation=42, ha="right", fontsize=13.5, color="#1E293B")
    ax.set_xticks(minor_steps, minor=True)
    ax.tick_params(axis="x", which="major", length=5.5, width=1.0, color="#334155")
    ax.tick_params(axis="x", which="minor", length=3.0, width=0.75, color="#64748B")
    ax.tick_params(axis="y", labelsize=14, colors="#1E293B", length=5.0, width=0.9)

    ax.set_ylabel("降水类型概率（%）", fontsize=16.5, color="#0F172A", labelpad=10)
    ax.set_xlabel("预报时次（BJT）", fontsize=16.5, color="#0F172A", labelpad=8)

    for spine_name, spine in ax.spines.items():
        spine.set_color("#334155" if spine_name in ("bottom", "left") else "#CBD5E1")
        spine.set_linewidth(1.1 if spine_name in ("bottom", "left") else 0.8)

    # 左上角两行标题：县名加粗，若有标准区站号则附在括号内
    station_id = station.get("station_id")
    suffix = f"（{station_id}）降水类型概率预报" if station_id else "降水类型概率预报"
    _add_bold_prefix_title(
        ax,
        bold_text=station["county"],
        normal_text=suffix,
        x=0.0,
        y=1.135,
        fontsize=20.5,
        color="#0F172A",
    )
    ax.text(
        0.0,
        1.035,
        f"起报时间：{init_bjt.strftime('%Y-%m-%d %H')} BJT",
        transform=ax.transAxes,
        fontsize=15,
        color="#334155",
        ha="left",
        va="bottom",
    )

    # 左下角极简步长说明 & 右下角站点经纬度坐标
    step_note = (
        "注：前 72h 步长 3h，72–240h 步长 6h（虚线为 72h 分界）"
        if transition_x is not None
        else "注：全时段步长 6h"
    )
    ax.text(
        0.0,
        -0.225,
        step_note,
        transform=ax.transAxes,
        fontsize=11.5,
        color="#64748B",
        ha="left",
        va="top",
    )
    ax.text(
        1.0,
        -0.225,
        f"{station['lat']:.2f}°N, {station['lon']:.2f}°E",
        transform=ax.transAxes,
        fontsize=12.5,
        color="#475569",
        ha="right",
        va="top",
    )

    # 右上角放大单行图例
    handles = [
        mpatches.Patch(facecolor=color, edgecolor="#94A3B8", linewidth=0.6, label=name)
        for _, name, color in PTYPE_SPEC
    ]
    leg = ax.legend(
        handles=handles,
        loc="lower right",
        bbox_to_anchor=(1.0, 1.022),
        ncol=len(PTYPE_SPEC),
        frameon=True,
        facecolor="#FFFFFF",
        edgecolor="#CBD5E1",
        framealpha=0.96,
        fontsize=14.5,
        handlelength=1.65,
        handleheight=1.05,
        columnspacing=0.95,
        handletextpad=0.45,
        borderpad=0.52,
    )
    leg.get_frame().set_linewidth(0.9)

    plt.subplots_adjust(left=0.068, right=0.985, top=0.80, bottom=0.225)
    try:
        return _save_optimized_png(fig, out_path, dpi=dpi)
    finally:
        plt.close(fig)


def plot_city_overview(
    city: str,
    city_items: List[Tuple[Dict, np.ndarray]],
    init_bjt: dt.datetime,
    steps: np.ndarray,
    out_path: Path,
    dpi: int = 150,
) -> int:
    """
    绘制单个地级市/州各县市区降水类型概率总览拼图。
    - 怀化市自动排除与鹤城区共享同一 0.25° 格点的中方县（保持 4×3 满排 12 站）
    - 其他地市根据县市区数量自适应网格（4 站用 2×2，其余用 3 列 2×3 / 3×3 / 4×3）
    - 采用物理英寸定高顶部标题与图例区，确保不同行数的地市顶部间距同样紧凑协调
    - 保持 150 DPI 并结合 40 色无抖动量化 + 最高级 PNG 压缩控制体积
    """
    if city == "怀化市":
        filtered = [(st, cube) for st, cube in city_items if st["county"] != "中方县"]
    else:
        filtered = list(city_items)

    n_panels = len(filtered)
    if n_panels == 0:
        return 0

    ncols = 2 if n_panels <= 4 else 3
    nrows = (n_panels + ncols - 1) // ncols

    # 基于固定物理英寸计算画布与顶部/底部留白，保证 2/3/4 行地市排版一致紧凑
    fig_w = 14.8 if ncols == 2 else 20.5
    header_in = 2.05 if ncols == 2 else 2.20
    row_h_in = 3.20 if ncols == 2 else 3.12
    bottom_in = 1.02 if ncols == 2 else 1.12
    fig_h = header_in + nrows * row_h_in + bottom_in

    fig, axes = plt.subplots(nrows, ncols, figsize=(fig_w, fig_h), dpi=dpi)
    fig.patch.set_facecolor("#FFFFFF")
    axes_flat = np.atleast_1d(axes).ravel()

    x = steps.astype(np.float64)
    widths = _compute_bar_widths(steps)
    pad_left = widths[0] * 0.72
    pad_right = widths[-1] * 0.72
    transition_x = _find_step_transition_x(steps)

    # 统一锚定每日 08 时（BJT）为主刻度并显式标注“08时”，每日 20 时为短次刻度，
    # 确保 08 时起报与 20 时起报的横轴日期时刻完全统一、一目了然
    major_steps: List[int] = []
    major_labels: List[str] = []
    minor_steps: List[int] = []
    for s in steps:
        s_int = int(s)
        t = init_bjt + dt.timedelta(hours=s_int)
        if t.hour == 8:
            major_steps.append(s_int)
            major_labels.append(f"{t.strftime('%m-%d')}\n08时")
        elif t.hour == 20:
            minor_steps.append(s_int)

    for panel_idx, (st, station_cube) in enumerate(filtered):
        ax = axes_flat[panel_idx]
        ax.set_facecolor("#FAFBFC")
        probs = _compute_probabilities(station_cube)
        bottom = np.zeros_like(x, dtype=np.float64)
        for code, _, color in PTYPE_SPEC:
            vals = probs[code]
            ax.bar(
                x,
                vals,
                width=widths,
                bottom=bottom,
                color=color,
                edgecolor="white",
                linewidth=0.2,
                zorder=3,
            )
            bottom += vals

        ax.set_ylim(0, 100)
        ax.set_yticks([0, 50, 100])
        ax.set_xlim(x[0] - pad_left, x[-1] + pad_right)
        ax.yaxis.grid(True, linestyle="--", linewidth=0.5, color="#CBD5E1", alpha=0.8, zorder=1)
        ax.set_axisbelow(True)

        if transition_x is not None:
            ax.axvline(
                transition_x,
                color="#64748B",
                linestyle="--",
                linewidth=0.65,
                alpha=0.5,
                zorder=4,
            )

        ax.set_xticks(major_steps)
        ax.set_xticklabels(major_labels, fontsize=10.5, color="#1E293B", linespacing=1.08)
        ax.set_xticks(minor_steps, minor=True)
        ax.tick_params(axis="x", which="major", length=6.0, width=1.1, color="#1E293B", pad=3)
        ax.tick_params(axis="x", which="minor", length=3.0, width=0.8, color="#64748B")
        ax.tick_params(axis="y", labelsize=11.5, colors="#334155")
        for s_name, sp in ax.spines.items():
            sp.set_color("#475569" if s_name in ("bottom", "left") else "#CBD5E1")
            sp.set_linewidth(0.85 if s_name in ("bottom", "left") else 0.65)

        station_id = st.get("station_id")
        suffix = f"（{station_id}）" if station_id else ""
        _add_bold_prefix_title(
            ax,
            bold_text=st["county"],
            normal_text=suffix,
            x=0.0,
            y=1.028,
            fontsize=16.0,
            color="#0F172A",
        )
        ax.text(
            1.0,
            1.03,
            f"{st['lat']:.2f}°N, {st['lon']:.2f}°E",
            transform=ax.transAxes,
            fontsize=11.8,
            color="#475569",
            ha="right",
            va="bottom",
        )
        if panel_idx % ncols == 0:
            ax.set_ylabel("概率（%）", fontsize=13.5, color="#1E293B")

    # 隐藏尾部空位子图
    for extra_idx in range(n_panels, len(axes_flat)):
        axes_flat[extra_idx].axis("off")

    title_fs = 24.0 if ncols == 2 else 30.0
    legend_fs = 16.5 if ncols == 2 else 22.0
    title_top_in = 0.36 if ncols == 2 else 0.44
    legend_top_in = 0.86 if ncols == 2 else 0.96

    fig.suptitle(
        f"{city}各县市区降水类型概率预报总览（起报时间：{init_bjt.strftime('%Y-%m-%d %H')} BJT）",
        fontsize=title_fs,
        color="#0F172A",
        y=1.0 - title_top_in / fig_h,
    )

    handles = [
        mpatches.Patch(facecolor=color, edgecolor="#94A3B8", linewidth=0.8, label=name)
        for _, name, color in PTYPE_SPEC
    ]
    fig.legend(
        handles=handles,
        loc="upper center",
        bbox_to_anchor=(0.5, 1.0 - legend_top_in / fig_h),
        ncol=len(PTYPE_SPEC),
        frameon=True,
        facecolor="#FFFFFF",
        edgecolor="#CBD5E1",
        fontsize=legend_fs,
        handlelength=1.8 if ncols == 2 else 2.1,
        handleheight=1.15 if ncols == 2 else 1.25,
        columnspacing=0.95 if ncols == 2 else 1.35,
        handletextpad=0.45 if ncols == 2 else 0.5,
        borderpad=0.48 if ncols == 2 else 0.55,
    )

    if transition_x is not None:
        ov_note = "注：前 72h 单柱间隔 3 小时，72–240h 单柱间隔 6 小时（虚线为 72h 分界）；长刻度对应每日 08 时（BJT），短刻度对应每日 20 时（BJT）"
        note_fs = 15.8 if ncols == 2 else 22.0
    else:
        ov_note = "注：单柱间隔 6 小时（08 / 14 / 20 / 02 时）；长刻度对应每日 08 时（BJT），短刻度对应每日 20 时（BJT）"
        note_fs = 18.5 if ncols == 2 else 25.5
    # 居中于子图区域水平中心 (left + right) / 2，字号放大至自然铺满左右两侧
    axes_center_x = ((0.068 if ncols == 2 else 0.052) + 0.985) / 2.0
    fig.text(
        axes_center_x,
        0.16 / fig_h,
        ov_note,
        ha="center",
        va="bottom",
        fontsize=note_fs,
        color="#334155",
    )

    plt.subplots_adjust(
        left=0.068 if ncols == 2 else 0.052,
        right=0.985,
        top=1.0 - header_in / fig_h,
        bottom=bottom_in / fig_h,
        wspace=0.14,
        hspace=0.50,
    )
    try:
        # 150 DPI + 40 色无抖动量化 + 最高级 deflate 压缩，清晰且体积小
        return _save_optimized_png(fig, out_path, dpi=dpi, quantize_colors=40)
    finally:
        plt.close(fig)


def plot_all_hunan_counties(
    stations: List[Dict],
    init_bjt: dt.datetime,
    init_bjt_str: str,
    steps: np.ndarray,
    ptype_cube: np.ndarray,
    out_root: Path,
    dpi: int = 160,
    overview_dpi: int = 150,
) -> List[Tuple[str, str, Path]]:
    """
    批量绘制湖南省全部县市区单站图以及每个地级市/州的总览图。
    目录结构：
      - 单站图：{out_root}/{init_bjt_str}/{地级市名}/{县市区名}_{init_bjt_str}起报.png
      - 总览图：{out_root}/{init_bjt_str}/{地级市名}/00_{地级市名}各县市区降水类型概率总览_{init_bjt_str}起报.png
    返回: [(city, filename, local_path), ...]
    """
    setup_fonts()
    generated: List[Tuple[str, str, Path]] = []
    city_groups: Dict[str, List[Tuple[Dict, np.ndarray]]] = {}
    county_png_bytes = 0
    overview_png_bytes = 0

    for idx, st in enumerate(stations):
        city = st["city"]
        county = st["county"]
        filename = f"{county}_{init_bjt_str}起报.png"
        out_path = out_root / init_bjt_str / city / filename
        nbytes = plot_county_chart(
            station=st,
            init_bjt=init_bjt,
            steps=steps,
            station_cube=ptype_cube[idx],
            out_path=out_path,
            dpi=dpi,
        )
        county_png_bytes += nbytes
        generated.append((city, filename, out_path))
        city_groups.setdefault(city, []).append((st, ptype_cube[idx]))

    # 为每个地级市/自治州绘制一张 150 DPI 总览图
    for city, city_items in city_groups.items():
        ov_filename = f"00_{city}各县市区降水类型概率总览_{init_bjt_str}起报.png"
        ov_path = out_root / init_bjt_str / city / ov_filename
        ov_bytes = plot_city_overview(
            city=city,
            city_items=city_items,
            init_bjt=init_bjt,
            steps=steps,
            out_path=ov_path,
            dpi=overview_dpi,
        )
        if ov_bytes > 0:
            overview_png_bytes += ov_bytes
            generated.append((city, ov_filename, ov_path))

    n_counties = len(stations)
    n_overviews = len(city_groups)
    total_bytes = county_png_bytes + overview_png_bytes
    logger.info(
        "出图完成：单站图 %d 张（平均 %.1f KB）+ 地市总览图 %d 张（平均 %.1f KB），总计 %.2f MB，目录：%s",
        n_counties,
        (county_png_bytes / n_counties / 1024) if n_counties else 0.0,
        n_overviews,
        (overview_png_bytes / n_overviews / 1024) if n_overviews else 0.0,
        total_bytes / 1024 / 1024,
        out_root / init_bjt_str,
    )
    return generated
