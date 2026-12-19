#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
湖南省全县级 ECMWF 集合预报降水相态（ptype）时序图自动生成与坚果云上传主入口

用法示例：
  # 云端全自动（探测最新 00Z/12Z 起报 -> 下载提取 -> 全省 123 县级绘图 -> 上传坚果云）
  python main.py

  # 本地测试（跳过坚果云上传，仅测试怀化市）
  python main.py --cities 怀化市 --skip-upload

  # 手动指定 UTC 起报时次（例如 2026120912 对应 2026120920 BJT）
  python main.py --init-utc 2026120912
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from typing import Dict, List, Optional

from src.downloader import DEFAULT_SOURCES, fetch_hunan_ptype_ensemble
from src.plotter import plot_all_hunan_counties
from src.uploader import JianguoyunUploader

PROJECT_ROOT = Path(__file__).resolve().parent
STATIONS_JSON = PROJECT_ROOT / "data" / "hunan_stations.json"


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def load_hunan_stations(
    json_path: Path = STATIONS_JSON,
    cities_filter: Optional[List[str]] = None,
) -> List[Dict]:
    """读取内置湖南省 14 市州县级站点清单并展平为标准列表。"""
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    allowed = set(cities_filter) if cities_filter else None
    stations: List[Dict] = []

    for city_block in payload["cities"]:
        city_name = city_block["city"]
        if allowed and city_name not in allowed:
            continue
        for c in city_block["counties"]:
            stations.append(
                {
                    "city": city_name,
                    "county": c["county"],
                    "full_name": c.get("full_name", c["county"]),
                    "station_id": c.get("station_id"),
                    "lat": float(c["lat"]),
                    "lon": float(c["lon"]),
                }
            )

    if not stations:
        raise ValueError(f"未匹配到任何站点，请检查 --cities 参数：{cities_filter}")
    return stations


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="湖南省全县级 ECMWF 集合预报降水相态时序图自动生成与坚果云上传"
    )
    parser.add_argument(
        "--init-utc",
        type=str,
        default="",
        help="手动指定 UTC 起报时间（YYYYMMDDHH，如 2026120912）；留空则自动探测最新可用 00Z/12Z 时次",
    )
    parser.add_argument(
        "--step-mode",
        choices=["full", "6h"],
        default="full",
        help="预报时间步长：full=0-72h每3h+78-240h每6h(53时次，默认)；6h=0-240h每6h(41时次)",
    )
    parser.add_argument(
        "--sources",
        type=str,
        default="azure,ecmwf,google,aws",
        help="逗号分隔的数据源容错顺序（默认：azure,ecmwf,google,aws；GitHub Actions 内网直连 Azure 无 503 限流）",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=12,
        help="按时效并发下载线程数（默认 12；对 ecmwf 源自动限流 4 并发保护）",
    )
    parser.add_argument(
        "--download-budget-min",
        type=float,
        default=45.0,
        help="下载阶段全局多源轮询重试总预算（分钟，默认 45 分钟，确保高峰/延迟也能无人值守完成）",
    )
    parser.add_argument(
        "--no-control",
        action="store_true",
        help="仅使用 50 个扰动成员 pf，不额外拉取控制成员",
    )
    parser.add_argument(
        "--out-dir",
        type=str,
        default=str(PROJECT_ROOT / "output"),
        help="本地图片临时输出根目录（默认 ./output）",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=160,
        help="单站图分辨率 DPI（默认 160，搭配 64 色优化约 35-55 KB/张）",
    )
    parser.add_argument(
        "--overview-dpi",
        type=int,
        default=150,
        help="各地市总览图分辨率 DPI（默认 150，搭配 40 色优化压缩体积）",
    )
    parser.add_argument(
        "--cities",
        type=str,
        default="",
        help="可选：仅绘制指定地级市（逗号分隔，如 怀化市,长沙市）；留空绘制全省 14 市州",
    )
    parser.add_argument(
        "--skip-upload",
        action="store_true",
        help="跳过坚果云 WebDAV 上传（用于本地调试）",
    )
    parser.add_argument(
        "--upload-delay",
        type=float,
        default=None,
        help="WebDAV 每次上传间隔秒数（默认读取 WEBDAV_DELAY 或 0.4s）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出详细调试日志",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(verbose=args.verbose)
    logger = logging.getLogger("main")

    # 解析可选参数
    init_utc: Optional[dt.datetime] = None
    init_arg = args.init_utc.strip()
    if init_arg:
        if len(init_arg) != 10 or not init_arg.isdigit():
            sys.exit("参数 --init-utc 格式应为 YYYYMMDDHH（UTC），例如 2026120912")
        init_utc = dt.datetime.strptime(init_arg, "%Y%m%d%H")

    sources = tuple(s.strip() for s in args.sources.split(",") if s.strip()) or DEFAULT_SOURCES
    cities_filter = [c.strip() for c in args.cities.split(",") if c.strip()] or None

    stations = load_hunan_stations(cities_filter=cities_filter)
    logger.info("已加载湖南省县级站点：%d 个", len(stations))

    # 1. 下载并流式解码 ECMWF 集合预报 ptype 数据
    dataset = fetch_hunan_ptype_ensemble(
        stations=stations,
        init_utc=init_utc,
        step_mode=args.step_mode,
        sources=sources,
        include_control=not args.no_control,
        workers=args.workers,
        download_budget_min=args.download_budget_min,
    )

    # 2. 批量绘制县级单站图 + 各地市总览图并优化体积
    generated = plot_all_hunan_counties(
        stations=stations,
        init_bjt=dataset["init_bjt"],
        init_bjt_str=dataset["init_bjt_str"],
        steps=dataset["steps"],
        ptype_cube=dataset["ptype_cube"],
        out_root=Path(args.out_dir),
        dpi=args.dpi,
        overview_dpi=args.overview_dpi,
    )

    # 3. 上传坚果云 WebDAV
    if args.skip_upload:
        logger.info("已指定 --skip-upload，跳过坚果云上传步骤。")
        return

    uploader = JianguoyunUploader.from_env(request_delay=args.upload_delay)
    ok_cnt, fail_cnt = uploader.upload_batch(
        init_bjt_str=dataset["init_bjt_str"],
        items=generated,
    )
    if fail_cnt > 0:
        logger.error("存在 %d 张图片上传失败（成功 %d 张），任务以非零状态退出。", fail_cnt, ok_cnt)
        sys.exit(1)

    logger.info("全部流程圆满完成！起报时次：%s BJT，共生成并上传 %d 张图片。", dataset["init_bjt_str"], ok_cnt)


if __name__ == "__main__":
    main()
