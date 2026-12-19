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
        # 对易触发限流的源单独限制并发槽位；Azure / Google 放开全部并发线程满速拉取
        self._semaphores: Dict[str, threading.Semaphore] = {
            "ecmwf": threading.Semaphore(4),
            "aws": threading.Semaphore(6),
        }

    def semaphore_for(self, src: str) -> Optional[threading.Semaphore]:
        return self._semaphores.get(src)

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


def get_steps(step_mode: str = "full") -> List[int]:
    """
    返回 0-240h 预报时效列表：
    - full（默认）：0-72h 每 3h（25 个）+ 78-240h 每 6h（28 个）= 共 53 个时次
    - 6h          ：0-240h 每 6h = 共 41 个时次
    """
    if step_mode == "full":
        return list(range(0, 73, 3)) + list(range(78, 241, 6))  # 53 steps
    if step_mode == "6h":
        return list(range(0, 241, 6))  # 41 steps
    raise ValueError(f"Unsupported step_mode: {step_mode}")


def _run_with_timeout(fn, timeout_sec: float):
    """在独立守护线程中运行阻塞下载调用，防止单次请求无限期挂起。"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(fn)
        try:
            return fut.result(timeout=timeout_sec)
        except FuturesTimeoutError as exc:
            raise TimeoutError(f"操作超时（>{timeout_sec:.0f}s）") from exc


def _expected_latest_init_utc(now_utc: Optional[dt.datetime] = None) -> dt.datetime:
    """
    根据当前 UTC 时间推算理论上应已发布的最新 00Z / 12Z 起报时次：
    - 07:35 ～ 19:34 UTC（北京时 15:35 ～ 次日 03:34）：预期最新为当日 00Z
    - 19:35 ～ 次日 07:34 UTC（北京时 03:35 ～ 15:34）：预期最新为最近一个 12Z
    """
    now = now_utc or dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    day_00 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_0735 = day_00 + dt.timedelta(hours=7, minutes=35)
    today_1935 = day_00 + dt.timedelta(hours=19, minutes=35)
    if today_0735 <= now < today_1935:
        return day_00
    if now >= today_1935:
        return day_00 + dt.timedelta(hours=12)
    return day_00 - dt.timedelta(hours=12)


def detect_latest_init_utc(
    sources: Sequence[str] = DEFAULT_SOURCES,
    timeout_sec: float = 35.0,
    wait_deadline_ts: Optional[float] = None,
    poll_interval_sec: float = 60.0,
) -> Tuple[dt.datetime, List[str]]:
    """
    同时向各数据源探测最新可用且已发布完整 0-240h 的 00Z / 12Z 起报时次（UTC）。
    - 若全网均已刷出当前预期最新一报，立即返回，0 额外等待；
    - 若遇到 ECMWF 当天整体推迟发布或短时全部探测失败，在 wait_deadline_ts 预算内自动每 60 秒轮询等待，
      直到最新一报出现或达到等待上限。
    """
    socket.setdefaulttimeout(timeout_sec)
    expected_dt = _expected_latest_init_utc()
    last_err: Optional[Exception] = None
    best_probed: List[Tuple[str, dt.datetime]] = []

    attempt_round = 0
    while True:
        attempt_round += 1
        probed: List[Tuple[str, dt.datetime]] = []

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

        if probed:
            best_probed = probed
            newest_dt = max(dt_val for _, dt_val in probed)
            # 只要已有源达到预期最新时次（或未设置等待截止时间），立即锁定开跑
            if newest_dt >= expected_dt or wait_deadline_ts is None or time.time() >= wait_deadline_ts:
                break
            remain_min = max(0.0, (wait_deadline_ts - time.time()) / 60.0)
            logger.info(
                "当前全网最新仅至 %s UTC，尚未发布预期时次 %s UTC；%.0f 秒后继续轮询（剩余等待预算 %.1f 分钟）...",
                newest_dt.strftime("%Y-%m-%d %H"),
                expected_dt.strftime("%Y-%m-%d %H"),
                poll_interval_sec,
                remain_min,
            )
        else:
            if wait_deadline_ts is None or time.time() >= wait_deadline_ts:
                raise RuntimeError(f"所有数据源 {list(sources)} 均无法探测最新可用起报时次，最后错误：{last_err}")
            remain_min = max(0.0, (wait_deadline_ts - time.time()) / 60.0)
            logger.warning(
                "第 %d 轮探测全部数据源失败；%.0f 秒后重试（剩余等待预算 %.1f 分钟）...",
                attempt_round,
                poll_interval_sec,
                remain_min,
            )

        sleep_sec = min(poll_interval_sec, max(1.0, wait_deadline_ts - time.time()))
        time.sleep(sleep_sec)

    newest_dt = max(dt_val for _, dt_val in best_probed)
    ready_sources = [src for src, dt_val in best_probed if dt_val == newest_dt]
    lagging_sources = [src for src in sources if src not in ready_sources]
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
    deadline_ts: float,
) -> Tuple[str, int]:
    """
    在全局时间预算 deadline_ts 内持续轮询所有数据源执行 client.retrieve：
    - 任一源 503 / 超时 / 404（尚未同步完）后快速失败并全局降级到队尾，立即切到下一源；
    - 若一整轮所有源均暂未成功（例如所有源短暂拥堵，或 GCS 尚在同步途中），
      按温和退避（30s -> 60s -> 90s -> 120s）持续轮询，直到任意源恢复/同步完成或触达总时间预算。
    """
    last_err: Optional[Exception] = None
    rnd = 0
    while True:
        rnd += 1
        tried: set[str] = set()
        candidates = source_mgr.ordered()

        for src in candidates:
            if src in tried:
                continue
            tried.add(src)
            remaining = deadline_ts - time.time()
            if remaining <= 10.0:
                break
            if target_path.exists():
                target_path.unlink(missing_ok=True)
            try:
                per_call_timeout = min(timeout_sec, max(20.0, remaining))
                sem = source_mgr.semaphore_for(src)

                def _do_retrieve() -> None:
                    client = Client(
                        source=src,
                        model="ifs",
                        resol="0p25",
                        preserve_request_order=False,
                    )
                    client.retrieve(**request, target=str(target_path))

                if sem is not None:
                    with sem:
                        _run_with_timeout(_do_retrieve, timeout_sec=per_call_timeout)
                else:
                    _run_with_timeout(_do_retrieve, timeout_sec=per_call_timeout)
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

        remaining = deadline_ts - time.time()
        if remaining <= 15.0:
            break

        wait_sec = min(30.0 * rnd, 120.0, max(5.0, remaining - 10.0))
        logger.warning(
            "第 %d 轮所有源均未成功（step=%s type=%s），%.0f 秒后继续轮询（总预算剩余 %.1f 分钟）...",
            rnd,
            request.get("step"),
            request.get("type"),
            wait_sec,
            remaining / 60.0,
        )
        time.sleep(wait_sec)

    raise RuntimeError(
        f"请求 {request} 在总重试预算内（共尝试 {rnd} 轮）仍未成功，最后错误：{last_err}"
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
    deadline_ts: float,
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
            pf_req, pf_path, source_mgr=source_mgr, timeout_sec=step_timeout_sec, deadline_ts=deadline_ts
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
            ctrl_deadline = min(deadline_ts, time.time() + 180.0)
            try:
                _, ctrl_bytes = _retrieve_with_failover(
                    ctrl_req_oper, ctrl_path, source_mgr=source_mgr, timeout_sec=60.0, deadline_ts=ctrl_deadline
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
                    ctrl_req_cf, ctrl_path, source_mgr=source_mgr, timeout_sec=60.0, deadline_ts=ctrl_deadline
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
    step_mode: str = "full",
    sources: Sequence[str] = DEFAULT_SOURCES,
    include_control: bool = True,
    workers: int = 12,
    step_timeout_sec: float = 150.0,
    download_budget_min: float = 45.0,
) -> Dict:
    """
    下载并提取湖南省全部站点 0-240h ECMWF 集合预报 ptype 数据立方体。
    在 download_budget_min（默认 45 分钟）总预算内持续多源自动轮询重试，最大化无人值守成功率。
    """
    t0 = time.time()
    deadline_ts = t0 + max(5.0, download_budget_min) * 60.0
    socket.setdefaulttimeout(45.0)
    _configure_fast_multiurl_retry()

    source_mgr = SourceManager(sources)
    if init_utc is None:
        # 探测阶段最多占用 25 分钟（平时最新一报已就绪则 0 等待）
        probe_deadline = min(deadline_ts - 600.0, t0 + 25.0 * 60.0)
        init_utc, ready_ordered = detect_latest_init_utc(
            sources=source_mgr.ordered(),
            wait_deadline_ts=probe_deadline if probe_deadline > t0 else None,
        )
        source_mgr = SourceManager(ready_ordered)

    init_bjt = init_utc + dt.timedelta(hours=8)
    init_bjt_str = init_bjt.strftime("%Y%m%d%H")
    steps = get_steps(step_mode)

    logger.info(
        "锁定起报时间：%s UTC（北京时 %s BJT）| 时效模式：%s（共 %d 时次）| 数据源优先级：%s | 下载总预算：%.0f 分钟",
        init_utc.strftime("%Y-%m-%d %H"),
        init_bjt.strftime("%Y-%m-%d %H"),
        step_mode,
        len(steps),
        " -> ".join(source_mgr.ordered()),
        download_budget_min,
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
                    deadline_ts,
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
