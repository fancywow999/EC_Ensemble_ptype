# -*- coding: utf-8 -*-
"""
坚果云 WebDAV 自动上传模块

安全要求：
- 严格从环境变量读取 WEBDAV_USER、WEBDAV_PASS、WEBDAV_URL，代码内不硬编码任何敏感信息
- 日志中绝不打印账号密码

协议与容错细节：
- 上传前逐级使用 MKCOL 创建远程目录（先建 {起报时间}，再建 {起报时间}/{地级市名}；
  若上级基础路径缺失则返回 409 时自动逐级补建；收到 405 表示目录已存在，直接忽略继续）
- 所有包含中文的目录名与文件名均使用 urllib.parse.quote 进行 UTF-8 URL 编码
- PUT 上传具备指数退避重试（处理 429/5xx/超时）及礼貌请求间隔，避免触发坚果云限流
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Iterable, List, Optional, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import requests
from requests.auth import HTTPBasicAuth

logger = logging.getLogger(__name__)

DEFAULT_WEBDAV_URL = "https://dav.jianguoyun.com/dav/EC_Ensemble/Plots/"


def encode_dav_segment(segment: str) -> str:
    """对单个路径分段做严格 UTF-8 URL 编码。"""
    return quote(segment.strip("/"), safe="", encoding="utf-8")


def join_dav_url(base_url: str, *segments: str, trailing_slash: bool = False) -> str:
    """将基础 URL 与若干路径分段（自动 UTF-8 编码）安全拼接。"""
    base = base_url.rstrip("/")
    encoded_parts = [encode_dav_segment(s) for s in segments if s and s.strip("/")]
    url = "/".join([base, *encoded_parts]) if encoded_parts else base
    if trailing_slash and not url.endswith("/"):
        url += "/"
    return url


class JianguoyunUploader:
    """坚果云 WebDAV 客户端封装。"""

    def __init__(
        self,
        user: str,
        password: str,
        base_url: str = DEFAULT_WEBDAV_URL,
        request_delay: float = 0.4,
        max_retries: int = 4,
        timeout: float = 45.0,
    ) -> None:
        if not user or not password:
            raise ValueError("缺少坚果云凭证：请设置环境变量 WEBDAV_USER 和 WEBDAV_PASS。")

        self.base_url = (base_url or DEFAULT_WEBDAV_URL).rstrip("/") + "/"
        self.request_delay = max(0.0, request_delay)
        self.max_retries = max(1, max_retries)
        self.timeout = timeout

        self.session = requests.Session()
        self.session.auth = HTTPBasicAuth(user, password)
        self.session.headers.update({"User-Agent": "EC-Ensemble-Ptype-Uploader/1.0"})
        self._created_dirs: set[str] = set()

    @classmethod
    def from_env(
        cls,
        request_delay: Optional[float] = None,
        max_retries: int = 4,
    ) -> "JianguoyunUploader":
        user = os.getenv("WEBDAV_USER", "").strip()
        password = os.getenv("WEBDAV_PASS", "").strip()
        base_url = os.getenv("WEBDAV_URL", "").strip() or DEFAULT_WEBDAV_URL
        if request_delay is None:
            delay_env = os.getenv("WEBDAV_DELAY", "0.4").strip()
            request_delay = float(delay_env) if delay_env else 0.4
        return cls(
            user=user,
            password=password,
            base_url=base_url,
            request_delay=request_delay,
            max_retries=max_retries,
        )

    def _mkcol_single(self, dir_url: str) -> int:
        """发送单次 MKCOL 请求，带重试机制。"""
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.request("MKCOL", dir_url, timeout=self.timeout)
                if resp.status_code in (200, 201, 204, 301, 302, 405):
                    return resp.status_code
                if resp.status_code == 409:
                    return 409
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = self._backoff_seconds(resp, attempt)
                    logger.warning(
                        "MKCOL 返回 %d（第 %d/%d 次），%.1fs 后重试 ...",
                        resp.status_code,
                        attempt,
                        self.max_retries,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
            except requests.RequestException as exc:
                if attempt == self.max_retries:
                    raise
                wait = min(2.0 ** attempt, 15.0)
                logger.warning("MKCOL 网络异常（第 %d/%d 次）：%s，%.1fs 后重试 ...", attempt, self.max_retries, exc, wait)
                time.sleep(wait)
        raise RuntimeError(f"MKCOL 创建目录多次重试后仍失败：{dir_url}")

    def _ensure_base_dirs(self) -> None:
        """
        当基础目录（如 /dav/EC_Ensemble/Plots/）尚未在坚果云中创建导致 409 时，
        从 /dav/ 之后逐级补建父目录。
        """
        parts = urlsplit(self.base_url)
        raw_segments = [s for s in parts.path.split("/") if s]
        # 坚果云根前缀固定为 /dav，跳过第一段
        if len(raw_segments) <= 1:
            return
        cur_segments = [raw_segments[0]]
        for seg in raw_segments[1:]:
            cur_segments.append(seg)
            cur_path = "/" + "/".join(cur_segments) + "/"
            cur_url = urlunsplit((parts.scheme, parts.netloc, cur_path, "", ""))
            if cur_url in self._created_dirs:
                continue
            status = self._mkcol_single(cur_url)
            if status in (200, 201, 204, 301, 302, 405):
                self._created_dirs.add(cur_url)
            time.sleep(self.request_delay)

    def ensure_dir(self, *segments: str) -> str:
        """逐级创建基础路径之下的子目录，遇到 405 直接忽略继续。"""
        acc: List[str] = []
        dir_url = self.base_url
        for seg in segments:
            acc.append(seg)
            dir_url = join_dav_url(self.base_url, *acc, trailing_slash=True)
            if dir_url in self._created_dirs:
                continue
            status = self._mkcol_single(dir_url)
            if status == 409:
                logger.info("检测到基础远程目录尚未创建（409），自动补建上级目录 ...")
                self._ensure_base_dirs()
                status = self._mkcol_single(dir_url)
            if status not in (200, 201, 204, 301, 302, 405):
                raise RuntimeError(f"创建远程目录失败（HTTP {status}）：{'/'.join(acc)}")
            self._created_dirs.add(dir_url)
            if status == 201:
                logger.info("已新建远程目录：%s", "/".join(acc))
            time.sleep(self.request_delay)
        return dir_url

    @staticmethod
    def _backoff_seconds(resp: requests.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                pass
        return min(2.0 ** attempt + 0.5, 20.0)

    def upload_file(self, local_path: Path, *remote_segments: str) -> None:
        """使用 PUT 上传单个文件到远程路径（自动 UTF-8 编码 + 失败重试）。"""
        target_url = join_dav_url(self.base_url, *remote_segments, trailing_slash=False)
        data = local_path.read_bytes()

        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.put(
                    target_url,
                    data=data,
                    headers={"Content-Type": "image/png"},
                    timeout=self.timeout,
                )
                if resp.status_code in (200, 201, 204):
                    return
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = self._backoff_seconds(resp, attempt)
                    logger.warning(
                        "PUT %s 返回 %d（第 %d/%d 次），%.1fs 后重试 ...",
                        local_path.name,
                        resp.status_code,
                        attempt,
                        self.max_retries,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
            except requests.RequestException as exc:
                if attempt == self.max_retries:
                    raise
                wait = min(2.0 ** attempt + 0.5, 20.0)
                logger.warning(
                    "PUT %s 网络异常（第 %d/%d 次）：%s，%.1fs 后重试 ...",
                    local_path.name,
                    attempt,
                    self.max_retries,
                    exc,
                    wait,
                )
                time.sleep(wait)
        raise RuntimeError(f"上传文件多次重试后仍失败：{local_path.name}")

    def upload_batch(
        self,
        init_bjt_str: str,
        items: Iterable[Tuple[str, str, Path]],
    ) -> Tuple[int, int]:
        """
        按 {init_bjt_str}/{地级市名}/{文件名} 批量上传图片。
        返回: (成功数, 失败数)
        """
        item_list = list(items)
        total = len(item_list)
        if total == 0:
            logger.warning("待上传图片列表为空，跳过上传。")
            return 0, 0

        # 第一级目录：{起报时间}
        self.ensure_dir(init_bjt_str)

        # 预先按地级市去重创建第二级目录：{起报时间}/{地级市名}
        unique_cities = list(dict.fromkeys(city for city, _, _ in item_list))
        for city in unique_cities:
            self.ensure_dir(init_bjt_str, city)

        ok_cnt = 0
        fail_cnt = 0
        for idx, (city, filename, local_path) in enumerate(item_list, start=1):
            try:
                self.upload_file(local_path, init_bjt_str, city, filename)
                ok_cnt += 1
                if idx % 20 == 0 or idx == total:
                    logger.info("坚果云上传进度：%3d/%3d（当前：%s/%s）", idx, total, city, filename)
            except Exception as exc:
                fail_cnt += 1
                logger.error("上传失败 [%s/%s]：%s", city, filename, exc)
            if idx < total and self.request_delay > 0:
                time.sleep(self.request_delay)

        logger.info("坚果云批量上传结束：成功 %d 张，失败 %d 张。", ok_cnt, fail_cnt)
        return ok_cnt, fail_cnt
