# -*- coding: utf-8 -*-
"""
ECMWF Open Data 集合预报降水类型（ptype）多源容错下载与内存解码模块

特性：
- 使用官方 ecmwf-opendata 客户端按时效拉取 IFS 0.25° 集合预报 ptype 要素
- 自动多源容错切换：默认 source="ecmwf"，失败或超时依次切换 "aws" -> "azure"
- 自动探测最新完整的 00Z / 12Z 起报时次（通过校验 240h 时效排除 06Z/18Z 及未发布完整的时次）
- 兼容 IFS Cycle 50r1+（50 个 enfo/pf 扰动成员 + 1 个 oper/fc 控制成员 = 51 成员）
  以及历史 49r1（50 pf + 1 enfo/cf）
- 流式解码：每个时效下载完立即在内存中用 eccodes 提取湖南省全部县级格点并删除临时 GRIB2 文件，
  将 GitHub Actions 云端磁盘峰值控制在 <300 MB
"""

from __future__ import annotations

import datetime as dt
import logging
import socket
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import eccodes
import numpy as np

logger = logging.getLogger(__name__)

# 默认数据源优先级：
# 1. azure ：GitHub Actions 运行在微软 Azure 机房内，Azure->Azure 骨干网极速且无 503 SlowDown
# 2. ecmwf ：官方首发最快（03:40/15:40），错峰 15 分钟后非常稳定
# 3. google：GCS 全球 CDN，无 S3 SlowDown
# 4. aws   ：S3 公开桶在 15:45-17:00 高峰易触发全局 503 SlowDown，放在兜底顺位
DEFAULT_SOURCES: Tuple[str, ...] = ("azure", "ecmwf", "google", "aws")

_MULTIURL_PATCHED = False


def _configure_fast_multiurl_retry(
    max_tries: int = 3,
    retry_after: Tuple[int, int, int] = (3, 10, 2),
) -> None:
    """
    彻底覆盖 multiurl / ecmwf-opendata 默认的 500 次 × 120 秒死等重试策略：
    1. 覆盖 multiurl.http.HTTPDownloaderBase.__init__，限制单源 maximum_retries 与 retry_after
    2. 覆盖 multiurl.http.robust 及 sys.modules 中所有已按值导入 robust 的模块引用
    这样任一数据源报 503 / SlowDown / 断连时，约 10 秒内即快速失败并切换至下一个健康源。
    """
    global _MULTIURL_PATCHED
    if _MULTIURL_PATCHED:
        return
    try:
        import multiurl
        import multiurl.http as mu_http

        orig_robust = mu_http.robust
        orig_init = mu_http.HTTPDownloaderBase.__init__

        def _fast_robust_sig(call, maximum_tries=500, retry_after=120, *args, **kwargs):
            capped_tries = min(int(maximum_tries), max_tries)
            if isinstance(retry_after, (int, float)) and retry_after >= 30:
                fast_ra = retry_after_cfg
            else:
                fast_ra = retry_after
            if "use_server_retry_after" in kwargs:
                kwargs["use_server_retry_after"] = False
            return orig_robust(call, capped_tries, fast_ra, *args, **kwargs)

        retry_after_cfg = retry_after

        def _fast_init(self, *args, **kwargs):
            if "maximum_retries" in kwargs:
                kwargs["maximum_retries"] = min(int(kwargs["maximum_retries"]), max_tries)
            else:
                kwargs["maximum_retries"] = max_tries
            ra = kwargs.get("retry_after", 120)
            if isinstance(ra, (int, float)) and ra >= 30:
                kwargs["retry_after"] = retry_after
            return orig_init(self, *args, **kwargs)

        mu_http.HTTPDownloaderBase.__init__ = _fast_init
        mu_http.robust = _fast_robust_sig
        if hasattr(multiurl, "robust"):
            multiurl.robust = _fast_robust_sig

        # 同步替换所有已提前通过 `from multiurl import robust` 绑定旧函数引用的模块
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or not (mod_name.startswith("multiurl") or mod_name.startswith("ecmwf")):
                continue
            if getattr(mod, "robust", None) is orig_robust:
                setattr(mod, "robust", _fast_robust_sig)

        _MULTIURL_PATCHED = True
        logger.info("已启用 multiurl 全局快速重试策略（max_tries=%d, retry_after=%s）", max_tries, retry_after)
    except Exception as exc:
        logger.warning("multiurl 快速重试配置未生效（使用默认行为）：%s", exc)


# 在导入 ecmwf.opendata.Client 前先修补 multiurl，确保其所有子模块直接绑定快速重试版本
_configure_fast_multiurl_retry()
from ecmwf.opendata import Client  # noqa: E402


class SourceManager:
    """
    线程安全的全局数据源优先级管理器（Sticky Failover）：
    - 某数据源出现 503 / 断连 / 超时后，自动将其全局降级到优先级队列末尾
    - 后续所有预报时效和并发线程将直接从当前健康的首选源拉取，避免重复撞墙
    """

    def __init__(self, sources: Sequence[str]) -> None:
        self._sources: List[str] = list(dict.fromkeys(sources))
        self._lock = threading.Lock()

    def ordered(self) -> List[str]:
        with self._lock:
            return list(self._sources)

    def promote(self, src: str) -> None:
        with self._lock:
            if src in self._sources and self._sources[0] != src:
                self._sources.remove(src)
                self._sources.insert(0, src)

    def demote(self, src: str) -> None:
        with self._lock:
            if src in self._sources and len(self._sources) > 1 and self._sources[-1] != src:
                self._sources.remove(src)
                self._sources.append(src)
                logger.warning("已将故障/拥堵数据源 [%s] 全局降级，当前源优先级：%s", src, " -> ".join(self._sources))


def get_steps(step_mode: str = "6h") -> List[int]:
    """返回 0-240h 预报时效列表。"""
    if step_mode == "6h":
        return list(range(0, 241, 6))  # 41 steps
    if step_mode == "full":
        return list(range(0, 145, 3)) + list(range(150, 241, 6))  # 65 steps
    raise ValueError(f"Unsupported step_mode: {step_mode}")


def _run_with_timeout(fn, timeout_sec: float):
    """在独立守护线程中运行阻塞下载调用，防止单次请求无限期挂起。"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(fn)
        try:
            return fut.result(timeout=timeout_sec)
        except FuturesTimeoutError as exc:
            raise TimeoutError(f"操作超时（>{timeout_sec:.0f}s）") from exc


def detect_latest_init_utc(
    sources: Sequence[str] = DEFAULT_SOURCES,
    timeout_sec: float = 35.0,
) -> Tuple[dt.datetime, List[str]]:
    """
    同时向各数据源探测最新可用且已发布完整 0-240h 的 00Z / 12Z 起报时次（UTC），
    取全局最新时次（避免因某镜像延迟几分钟而误拉前一报旧数据），
    并返回按原始优先级排序的“已就绪该最新时次”的数据源列表。
    """
    socket.setdefaulttimeout(timeout_sec)
    probed: List[Tuple[str, dt.datetime]] = []
    last_err: Optional[Exception] = None

    for src in sources:
        try:
            logger.info("正在从数据源 [%s] 探测最新 0-240h 起报时次 ...", src)

            def _probe() -> dt.datetime:
                client = Client(source=src, model="ifs", resol="0p25")
                return client.latest(
                    stream="enfo",
                    type="pf",
                    step=240,
                    param="ptype",
                )

            latest_dt = _run_with_timeout(_probe, timeout_sec=timeout_sec)
            if latest_dt.tzinfo is not None:
                latest_dt = latest_dt.astimezone(dt.timezone.utc).replace(tzinfo=None)
            if latest_dt.hour not in (0, 12):
                raise ValueError(f"探测到非 00Z/12Z 时次：{latest_dt.isoformat()}")
            logger.info("数据源 [%s] 最新完整时次：%s UTC", src, latest_dt.strftime("%Y-%m-%d %H"))
            probed.append((src, latest_dt))
        except Exception as exc:
            last_err = exc
            logger.warning("数据源 [%s] 探测最新时次失败：%s", src, exc)

    if not probed:
        raise RuntimeError(f"所有数据源 {list(sources)} 均无法探测最新可用起报时次，最后错误：{last_err}")

    newest_dt = max(dt_val for _, dt_val in probed)
    ready_sources = [src for src, dt_val in probed if dt_val == newest_dt]
    lagging_sources = [src for src in sources if src not in ready_sources]
    # 已就绪最新时次的源排在前面，尚未同步的源排在后面（下载过程中可能随后补齐）
    ordered = ready_sources + lagging_sources
    logger.info(
        "全局锁定最新起报时次：%s UTC | 已就绪源：%s | 滞后/备用源：%s",
        newest_dt.strftime("%Y-%m-%d %H"),
        ", ".join(ready_sources),
        ", ".join(lagging_sources) or "无",
    )
    return newest_dt, ordered


def _retrieve_with_failover(
    request: Dict,
    target_path: Path,
    source_mgr: SourceManager,
    timeout_sec: float,
    max_rounds: int = 2,
    round_wait_sec: float = 25.0,
) -> Tuple[str, int]:
    """
    按当前全局优先级依次尝试多个数据源执行 client.retrieve；
    任一源失败或超时后立即清理残留临时文件、将该源全局降级到队尾，并切到下一健康备用源。
    若一整轮所有源均失败（如瞬时 503 或部分镜像尚未同步完），间隔 round_wait_sec 秒后再重试一轮，
    仍失败则干净报错退出（不会无限死等，也不会静默退回拉取前一报旧数据）。
    """
    last_err: Optional[Exception] = None
    for rnd in range(1, max_rounds + 1):
        tried: set[str] = set()
        candidates = source_mgr.ordered()

        for src in candidates:
            if src in tried:
                continue
            tried.add(src)
            if target_path.exists():
                target_path.unlink(missing_ok=True)
            try:
                def _do_retrieve() -> None:
                    client = Client(
                        source=src,
                        model="ifs",
                        resol="0p25",
                        preserve_request_order=False,
                    )
                    client.retrieve(**request, target=str(target_path))

                _run_with_timeout(_do_retrieve, timeout_sec=timeout_sec)
                if not target_path.exists() or target_path.stat().st_size == 0:
                    raise IOError("下载完成但目标 GRIB2 文件为空")
                return src, target_path.stat().st_size
            except Exception as exc:
                last_err = exc
                target_path.unlink(missing_ok=True)
                logger.warning(
                    "[第%d轮] source=%s 拉取 step=%s type=%s 失败：%s，切换下一备用源 ...",
                    rnd,
                    src,
                    request.get("step"),
                    request.get("type"),
                    exc,
                )
                source_mgr.demote(src)

        if rnd < max_rounds:
            logger.warning(
                "第 %d 轮所有源均未成功（step=%s type=%s），%.0f 秒后进行第 %d 轮重试 ...",
                rnd,
                request.get("step"),
                request.get("type"),
                round_wait_sec,
                rnd + 1,
            )
            time.sleep(round_wait_sec)

    raise RuntimeError(
        f"请求 {request} 经 {max_rounds} 轮在所有数据源均失败，最后错误：{last_err}"
    )


def _decode_grib_file_to_stations(
    grib_path: Path,
    stations: List[Dict],
) -> Tuple[Dict[str, np.ndarray], Optional[List[Tuple[float, float]]]]:
    """
    用 eccodes 逐条解码 GRIB2 文件并仅提取湖南省各站点最近格点值，立即释放单条报文内存。
    返回: ({member_key: np.ndarray(n_stations)}, matched_coords)
    """
    flat_indices: Optional[np.ndarray] = None
    matched_coords: Optional[List[Tuple[float, float]]] = None
    member_map: Dict[str, np.ndarray] = {}

    with open(grib_path, "rb") as f:
        while True:
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is None:
                break
            try:
                if flat_indices is None:
                    lats = np.asarray(
                        eccodes.codes_get_array(gid, "distinctLatitudes"), dtype=np.float64
                    )
                    lons = np.asarray(
                        eccodes.codes_get_array(gid, "distinctLongitudes"), dtype=np.float64
                    )
                    lons_norm = np.where(lons > 180.0, lons - 360.0, lons)
                    n_lon = len(lons_norm)

                    idx_list: List[int] = []
                    coord_list: List[Tuple[float, float]] = []
                    for st in stations:
                        lat_i = int(np.argmin(np.abs(lats - st["lat"])))
                        lon_i = int(np.argmin(np.abs(lons_norm - st["lon"])))
                        idx_list.append(lat_i * n_lon + lon_i)
                        coord_list.append((float(lats[lat_i]), float(lons_norm[lon_i])))
                    flat_indices = np.asarray(idx_list, dtype=np.int64)
                    matched_coords = coord_list

                data_type = (
                    str(eccodes.codes_get(gid, "dataType"))
                    if eccodes.codes_is_defined(gid, "dataType")
                    else "pf"
                )
                pert_num = (
                    int(eccodes.codes_get(gid, "perturbationNumber"))
                    if eccodes.codes_is_defined(gid, "perturbationNumber")
                    else 0
                )
                if data_type in ("cf", "fc") or pert_num == 0:
                    m_key = "cf_00"
                else:
                    m_key = f"pf_{pert_num:02d}"

                vals = eccodes.codes_get_values(gid)
                member_map[m_key] = np.rint(vals[flat_indices]).astype(np.int16)
            finally:
                eccodes.codes_release(gid)

    return member_map, matched_coords


def _fetch_single_step(
    init_utc: dt.datetime,
    step: int,
    stations: List[Dict],
    source_mgr: SourceManager,
    include_control: bool,
    tmp_dir: Path,
    step_timeout_sec: float,
) -> Tuple[int, Dict[str, np.ndarray], Optional[List[Tuple[float, float]]], int, str]:
    """下载单个预报时效的 50 个扰动成员（+ 可选 1 个控制成员），解码后立刻删掉临时文件。"""
    date_str = init_utc.strftime("%Y%m%d")
    time_hour = init_utc.hour
    total_bytes = 0
    matched_coords: Optional[List[Tuple[float, float]]] = None

    pf_path = tmp_dir / f"ptype_pf_{date_str}{time_hour:02d}_{step:03d}h.grib2"
    ctrl_path = tmp_dir / f"ptype_ctrl_{date_str}{time_hour:02d}_{step:03d}h.grib2"

    try:
        # 1. 下载 50 个扰动成员 (enfo / pf)
        pf_req = {
            "date": date_str,
            "time": time_hour,
            "stream": "enfo",
            "type": "pf",
            "step": step,
            "param": "ptype",
        }
        used_src, pf_bytes = _retrieve_with_failover(
            pf_req, pf_path, source_mgr=source_mgr, timeout_sec=step_timeout_sec
        )
        total_bytes += pf_bytes
        member_map, matched_coords = _decode_grib_file_to_stations(pf_path, stations)
    finally:
        pf_path.unlink(missing_ok=True)

    # 2. 下载控制成员（兼容 Cycle 50r1+ 的 oper/fc 及早期 enfo/cf）
    if include_control and "cf_00" not in member_map:
        try:
            ctrl_req_oper = {
                "date": date_str,
                "time": time_hour,
                "stream": "oper",
                "type": "fc",
                "step": step,
                "param": "ptype",
            }
            try:
                _, ctrl_bytes = _retrieve_with_failover(
                    ctrl_req_oper, ctrl_path, source_mgr=source_mgr, timeout_sec=60.0
                )
            except Exception:
                ctrl_req_cf = {
                    "date": date_str,
                    "time": time_hour,
                    "stream": "enfo",
                    "type": "cf",
                    "step": step,
                    "param": "ptype",
                }
                _, ctrl_bytes = _retrieve_with_failover(
                    ctrl_req_cf, ctrl_path, source_mgr=source_mgr, timeout_sec=60.0
                )
            total_bytes += ctrl_bytes
            ctrl_map, _ = _decode_grib_file_to_stations(ctrl_path, stations)
            if ctrl_map:
                member_map["cf_00"] = next(iter(ctrl_map.values()))
        except Exception as exc:
            logger.warning("step=%dh 控制成员拉取失败（将以 50 扰动成员继续）：%s", step, exc)
        finally:
            ctrl_path.unlink(missing_ok=True)

    return step, member_map, matched_coords, total_bytes, used_src


def fetch_hunan_ptype_ensemble(
    stations: List[Dict],
    init_utc: Optional[dt.datetime] = None,
    step_mode: str = "6h",
    sources: Sequence[str] = DEFAULT_SOURCES,
    include_control: bool = True,
    workers: int = 4,
    step_timeout_sec: float = 150.0,
) -> Dict:
    """
    下载并提取湖南省全部站点 0-240h ECMWF 集合预报 ptype 数据立方体。
    返回字典包含：
      - init_utc: datetime (naive UTC)
      - init_bjt: datetime (naive BJT = UTC+8)
      - init_bjt_str: str, 例如 "2026120920" 或 "2026121008"
      - steps: np.ndarray(n_steps)
      - ptype_cube: np.ndarray(n_stations, n_steps, n_members)
      - matched_coords: np.ndarray(n_stations, 2)
      - total_grib_bytes: int
    """
    t0 = time.time()
    socket.setdefaulttimeout(45.0)
    _configure_fast_multiurl_retry()

    source_mgr = SourceManager(sources)
    if init_utc is None:
        init_utc, ready_ordered = detect_latest_init_utc(sources=source_mgr.ordered())
        source_mgr = SourceManager(ready_ordered)

    init_bjt = init_utc + dt.timedelta(hours=8)
    init_bjt_str = init_bjt.strftime("%Y%m%d%H")
    steps = get_steps(step_mode)

    logger.info(
        "锁定起报时间：%s UTC（北京时 %s BJT）| 时效模式：%s（共 %d 时次）| 数据源优先级：%s",
        init_utc.strftime("%Y-%m-%d %H"),
        init_bjt.strftime("%Y-%m-%d %H"),
        step_mode,
        len(steps),
        " -> ".join(source_mgr.ordered()),
    )

    step_results: Dict[int, Dict[str, np.ndarray]] = {}
    matched_coords: Optional[List[Tuple[float, float]]] = None
    total_bytes = 0
    done_steps = 0
    lock = threading.Lock()

    with tempfile.TemporaryDirectory(prefix="ec_ptype_") as tmp_root:
        tmp_dir = Path(tmp_root)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            fut_map = {
                pool.submit(
                    _fetch_single_step,
                    init_utc,
                    s,
                    stations,
                    source_mgr,
                    include_control,
                    tmp_dir,
                    step_timeout_sec,
                ): s
                for s in steps
            }
            for fut in as_completed(fut_map):
                step_val, member_map, coords, nbytes, used_src = fut.result()
                with lock:
                    step_results[step_val] = member_map
                    if matched_coords is None and coords is not None:
                        matched_coords = coords
                    total_bytes += nbytes
                    done_steps += 1
                    elapsed = max(time.time() - t0, 1e-3)
                    logger.info(
                        "下载解码进度：%2d/%2d | step=%3dh | 成员=%2d | 源=%-5s | 累计 %.1f MB (%.1f MB/s)",
                        done_steps,
                        len(steps),
                        step_val,
                        len(member_map),
                        used_src,
                        total_bytes / 1024 / 1024,
                        total_bytes / 1024 / 1024 / elapsed,
                    )

    # 对齐所有时次的集合成员键
    common_members = sorted(set.intersection(*(set(m.keys()) for m in step_results.values())))
    if not common_members:
        raise RuntimeError("未成功提取到任何有效集合成员数据。")

    n_stations = len(stations)
    n_steps = len(steps)
    n_members = len(common_members)
    ptype_cube = np.zeros((n_stations, n_steps, n_members), dtype=np.int16)

    for si, s in enumerate(steps):
        m_map = step_results[s]
        for mi, mk in enumerate(common_members):
            ptype_cube[:, si, mi] = m_map[mk]

    elapsed_all = time.time() - t0
    logger.info(
        "全部数据拉取与提取完成：站点=%d，时次=%d，成员=%d，总流量 %.2f GB，耗时 %.1f 秒。",
        n_stations,
        n_steps,
        n_members,
        total_bytes / 1024**3,
        elapsed_all,
    )

    return {
        "init_utc": init_utc,
        "init_bjt": init_bjt,
        "init_bjt_str": init_bjt_str,
        "steps": np.asarray(steps, dtype=np.int32),
        "member_keys": np.asarray(common_members),
        "ptype_cube": ptype_cube,
        "matched_coords": np.asarray(matched_coords, dtype=np.float64),
        "total_grib_bytes": total_bytes,
    }
