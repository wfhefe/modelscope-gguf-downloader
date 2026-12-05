#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ModelScope GGUF 模型搜索与下载器 —— 核心逻辑层（无界面依赖，可单独测试）。

Copyright (c) 2026 wfhefe
License: CC BY-NC 4.0 (署名-非商业性使用) — 禁止商业使用
https://github.com/wfhefe/modelscope-gguf-downloader

接口说明（均基于 modelscope.cn 公开接口，2026-12 实测可用）：
  * 模型搜索 : GET https://modelscope.cn/openapi/v1/models   (公开，无需 Token)
  * 文件列表 : GET https://modelscope.cn/api/v1/models/{owner}/{repo}/repo/files?Revision=master
  * 文件直链 : https://modelscope.cn/models/{owner}/{repo}/resolve/master/{path}
              支持 HTTP Range（返回 206），因此可做断点续传。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

import requests

API_BASE = "https://modelscope.cn"
SEARCH_URL = f"{API_BASE}/openapi/v1/models"
RESOLVE_URL = API_BASE + "/models/{repo_id}/resolve/master/{path}"
FILES_URL = API_BASE + "/api/v1/models/{repo_id}/repo/files?Revision=master&Recursive=true"

USER_AGENT = "ms-gguf-client/1.0 (Python requests)"
DEFAULT_TIMEOUT = 30
CHUNK_SIZE = 1024 * 256  # 256 KB
# 单个分块连续多少秒收不到数据就判定卡死并中断，防止 GUI 永远卡在“下载中”
STALL_TIMEOUT = 45


class ApiError(RuntimeError):
    """接口调用失败。"""


def human_size(num: Optional[float]) -> str:
    """把字节数转成易读字符串。"""
    if num is None:
        return "-"
    num = float(num)
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    idx = 0
    while num >= 1024 and idx < len(units) - 1:
        num /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(num)} {units[idx]}"
    return f"{num:.2f} {units[idx]}"


def fmt_date(iso: Optional[str]) -> str:
    """把 2025-05-12T11:16:51Z 转成 2025-05-12。"""
    if not iso:
        return "-"
    return iso[:10]


def fmt_count(n: Optional[int]) -> str:
    """下载量/点赞数易读化。"""
    if n is None:
        return "-"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def safe_dirname(repo_id: str) -> str:
    """repo_id -> 合法目录名，如 Qwen/Qwen3-0.6B-GGUF -> Qwen__Qwen3-0.6B-GGUF。"""
    return re.sub(r"[\\/:*?\"<>|]+", "__", repo_id).strip(" .")


@dataclass
class ModelItem:
    repo_id: str
    display_name: str = ""
    downloads: int = 0
    likes: int = 0
    license: str = "-"
    tasks: list[str] = field(default_factory=list)
    last_modified: str = ""
    file_size: int = 0
    params: int = 0
    private: bool = False
    gated: bool = False

    @property
    def owner(self) -> str:
        return self.repo_id.split("/", 1)[0] if "/" in self.repo_id else ""

    @classmethod
    def from_api(cls, d: dict) -> "ModelItem":
        return cls(
            repo_id=d.get("id", ""),
            display_name=d.get("display_name") or d.get("id", ""),
            downloads=d.get("downloads") or 0,
            likes=d.get("likes") or 0,
            license=d.get("license") or "-",
            tasks=d.get("tasks") or [],
            last_modified=d.get("last_modified") or "",
            file_size=d.get("file_size") or 0,
            params=d.get("params") or 0,
            private=bool(d.get("private")),
            gated=bool(d.get("gated")),
        )


@dataclass
class GgufFile:
    path: str
    size: int = 0
    sha256: str = ""

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


class ModelScopeClient:
    """ModelScope 接口封装。token 可选，填了才能访问私有/受限仓库。"""

    def __init__(self, token: str = "", timeout: int = DEFAULT_TIMEOUT):
        self.token = (token or "").strip()
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                # 部分仓库对 Referer 有校验，带上站点来源更稳
                "Referer": "https://modelscope.cn/models",
            }
        )
        if self.token:
            self.session.headers["Authorization"] = f"Bearer {self.token}"

    # ------------------------------------------------------------------ 搜索
    def search_models(
        self,
        keyword: str = "",
        page: int = 1,
        page_size: int = 20,
        sort: str = "downloads",
        only_gguf: bool = True,
        owner: str = "",
    ) -> tuple[list[ModelItem], int]:
        """返回 (模型列表, 总数)。page_size 上限 50，page*page_size 上限 3000。"""
        page = max(1, int(page))
        page_size = max(1, min(50, int(page_size)))
        params: dict[str, str | int] = {
            "page_number": page,
            "page_size": page_size,
            "sort": sort if sort in {"default", "downloads", "likes", "last_modified"} else "default",
        }
        keyword = (keyword or "").strip()
        if keyword:
            params["search"] = keyword[:100]
        if owner:
            params["owner"] = owner
        if only_gguf:
            params["filter.custom_tag"] = "gguf"

        try:
            r = self.session.get(SEARCH_URL, params=params, timeout=self.timeout)
        except requests.RequestException as e:
            raise ApiError(f"网络请求失败：{e}") from e

        if r.status_code == 401:
            raise ApiError("401 未授权：该查询需要登录 Token，请在设置中填入 Token。")
        if r.status_code != 200:
            raise ApiError(f"搜索失败：HTTP {r.status_code} {r.text[:200]}")

        try:
            payload = r.json()
        except ValueError as e:
            raise ApiError(f"返回内容不是 JSON：{r.text[:200]}") from e

        data = payload.get("data") or {}
        models = [ModelItem.from_api(m) for m in (data.get("models") or [])]
        total = int(data.get("total_count") or 0)
        if only_gguf:
            # 服务端 tag 偶尔不严格，前端再兜底过滤一次，避免点到非 GGUF 仓库
            models = [m for m in models if "GGUF" in m.repo_id.upper()]
        return models, total

    # ------------------------------------------------------------ 文件列表
    def list_files(self, repo_id: str, gguf_only: bool = True) -> list[GgufFile]:
        """
        列出仓库内的文件（递归），按路径排序。

        gguf_only=True  只返回 .gguf 文件（下载器默认）
        gguf_only=False 返回仓库内全部文件，方便查看 safetensors 等其它格式
        """
        url = FILES_URL.format(repo_id=repo_id)
        try:
            r = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as e:
            raise ApiError(f"网络请求失败：{e}") from e
        if r.status_code in (401, 403):
            raise ApiError("该仓库需要授权：请填入有效的 ModelScope Token。")
        if r.status_code == 404:
            raise ApiError("仓库不存在或已删除。")
        if r.status_code != 200:
            raise ApiError(f"获取文件列表失败：HTTP {r.status_code} {r.text[:200]}")

        try:
            payload = r.json()
        except ValueError as e:
            raise ApiError("文件列表返回不是 JSON。") from e

        files = (payload.get("Data") or {}).get("Files") or []
        out: list[GgufFile] = []
        for f in files:
            path = f.get("Path") or f.get("Name") or ""
            if not path:
                continue
            # 目录条目（Type=tree）跳过
            if (f.get("Type") or "").lower() == "tree" or path.endswith("/"):
                continue
            if gguf_only and not path.lower().endswith(".gguf"):
                continue
            out.append(GgufFile(path=path, size=int(f.get("Size") or 0), sha256=f.get("Sha256") or ""))
        out.sort(key=lambda x: x.path)
        return out

    def list_gguf_files(self, repo_id: str) -> list[GgufFile]:
        """只列出 .gguf 文件（兼容旧调用）。"""
        return self.list_files(repo_id, gguf_only=True)

    def file_url(self, repo_id: str, path: str) -> str:
        return RESOLVE_URL.format(repo_id=repo_id, path=requests.utils.quote(path, safe="/"))

    # ---------------------------------------------------------------- 下载
    def _new_session(self) -> requests.Session:
        """每个下载线程独立 Session，避免连接池争抢。"""
        s = requests.Session()
        s.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Referer": "https://modelscope.cn/models",
                "Accept-Encoding": "identity",  # 禁止压缩，保证 Range 字节偏移正确
            }
        )
        if self.token:
            s.headers["Authorization"] = f"Bearer {self.token}"
        return s

    def _probe_size(self, url: str) -> tuple[int, bool]:
        """探测文件总大小与是否支持 Range。返回 (size, range_ok)。"""
        r = self._new_session().get(url, headers={"Range": "bytes=0-0"}, stream=True, timeout=(15, 60))
        try:
            if r.status_code == 206:
                cr = r.headers.get("Content-Range", "")
                if "/" in cr:
                    try:
                        return int(cr.rsplit("/", 1)[1]), True
                    except ValueError:
                        pass
                return 0, True
            if r.status_code == 200:
                return int(r.headers.get("Content-Length") or 0), False
            raise ApiError(f"探测文件失败：HTTP {r.status_code}")
        finally:
            r.close()

    def download_file(
        self,
        repo_id: str,
        path: str,
        dest_dir: str,
        on_progress: Optional[Callable[[int, int, float], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        expected_size: int = 0,
        retries: int = 5,
        connections: int = 8,
        chunk_size: int = 4 * 1024 * 1024,
    ) -> str:
        """
        多线程分片 + 断点续传下载单个文件，返回最终文件路径。

        原理：把文件按 chunk_size 切块，用 connections 个线程并发发 Range 请求，
        各自写入同一个 .part 文件的对应偏移；已完成的分块记录在 .part.meta，
        中断后再次调用会跳过已完成分块继续下载。

        on_progress(downloaded_bytes, total_bytes, speed_bytes_per_sec)
        cancel_event.set() 可暂停；再次调用即从断点继续。
        """
        os.makedirs(dest_dir, exist_ok=True)
        final_path = os.path.join(dest_dir, path.replace("/", os.sep))
        os.makedirs(os.path.dirname(final_path) or dest_dir, exist_ok=True)
        part_path = final_path + ".part"
        meta_path = part_path + ".meta"
        url = self.file_url(repo_id, path)

        # 已下载完成
        if os.path.exists(final_path) and expected_size and os.path.getsize(final_path) == expected_size:
            if on_progress:
                on_progress(expected_size, expected_size, 0.0)
            return final_path

        size, range_ok = 0, False
        try:
            size, range_ok = self._probe_size(url)
        except (ApiError, requests.RequestException):
            size, range_ok = 0, False
        total = expected_size or size

        # 服务器不支持 Range，或文件很小：退回单连接顺序下载
        if not range_ok or total <= 0 or total < chunk_size * 2:
            return self._download_single(
                url, final_path, part_path, on_progress, cancel_event, total or expected_size, retries
            )

        return self._download_chunked(
            url=url,
            final_path=final_path,
            part_path=part_path,
            meta_path=meta_path,
            total=total,
            on_progress=on_progress,
            cancel_event=cancel_event,
            retries=retries,
            connections=max(1, int(connections)),
            chunk_size=max(1, int(chunk_size)),
        )

    # ------------------------------------------------ 分片多线程实现
    def _download_chunked(
        self,
        url: str,
        final_path: str,
        part_path: str,
        meta_path: str,
        total: int,
        on_progress: Optional[Callable],
        cancel_event: Optional[threading.Event],
        retries: int,
        connections: int,
        chunk_size: int,
    ) -> str:
        n_chunks = (total + chunk_size - 1) // chunk_size

        # 读取断点：已完成分块集合
        done_chunks: set[int] = set()
        meta_ok = False
        if os.path.exists(meta_path) and os.path.exists(part_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
                if int(meta.get("total", -1)) == total and int(meta.get("chunk_size", -1)) == chunk_size:
                    done_chunks = {int(i) for i in meta.get("done", []) if 0 <= int(i) < n_chunks}
                    meta_ok = True
            except Exception:
                meta_ok = False

        # 没有可用断点：重置
        if not meta_ok:
            done_chunks = set()
            with open(part_path, "wb") as fh:
                fh.truncate(total)

        def chunk_range(i: int) -> tuple[int, int]:
            start = i * chunk_size
            end = min(start + chunk_size, total) - 1
            return start, end

        pending = [i for i in range(n_chunks) if i not in done_chunks]
        done_bytes = sum(chunk_range(i)[1] - chunk_range(i)[0] + 1 for i in done_chunks)

        lock = threading.Lock()
        stop = threading.Event()
        errors: list[str] = []
        counter = {"bytes": done_bytes, "t0": time.time(), "last": done_bytes, "last_t": time.time()}
        # 所有活动分块的“最后有进展时间”，用于看门狗
        last_progress: dict[int, float] = {}

        def save_meta():
            """保存断点。先取快照再加锁写盘，绝不长时间持锁。"""
            try:
                with lock:
                    snap = sorted(done_chunks)
                tmp = meta_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"total": total, "chunk_size": chunk_size, "done": snap}, fh)
                os.replace(tmp, meta_path)
            except Exception:
                pass

        def emit(force: bool = False):
            now = time.time()
            if not on_progress:
                return
            if not force and now - counter["last_t"] < 0.25:
                return
            elapsed = now - counter["last_t"]
            if elapsed > 0:
                speed = (counter["bytes"] - counter["last"]) / elapsed
            else:
                speed = 0.0
            counter["last"] = counter["bytes"]
            counter["last_t"] = now
            on_progress(counter["bytes"], total, max(0.0, speed))

        def worker(chunk_queue: list[int]):
            session = self._new_session()
            try:
                while True:
                    if stop.is_set() or (cancel_event is not None and cancel_event.is_set()):
                        return
                    with lock:
                        if not chunk_queue:
                            return
                        idx = chunk_queue.pop()
                        last_progress[idx] = time.time()
                    start, end = chunk_range(idx)
                    try:
                        ok = self._fetch_chunk(
                            session, url, start, end, part_path, retries, stop, cancel_event, counter, lock, emit,
                            chunk_idx=idx, last_progress=last_progress,
                        )
                    finally:
                        with lock:
                            last_progress.pop(idx, None)
                    if not ok:
                        return
                    with lock:
                        done_chunks.add(idx)
                    save_meta()
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(f"{type(e).__name__}: {e}")
                stop.set()
            finally:
                session.close()

        # 看门狗：按“单个分块”判断停滞。
        # 只要某个正在下载的分块超过 STALL_TIMEOUT 秒没收到自己的数据，就判定卡死。
        # 不能只看全局字节数——别的分块还在跑会掩盖住卡住的那个。
        def watchdog():
            while not stop.is_set():
                time.sleep(1.0)
                now = time.time()
                with lock:
                    if errors:
                        return
                    stalled = [i for i, ts in last_progress.items() if now - ts > STALL_TIMEOUT]
                    if stalled and len(done_chunks) < n_chunks:
                        errors.append(
                            f"有 {len(stalled)} 个分块超过 {STALL_TIMEOUT} 秒无数据，判定卡死并中断（可继续重试）"
                        )
                        stop.set()
                        return

        # 取消也要能立即响应：单独线程轮询
        if cancel_event is not None:
            def watch():
                while not stop.is_set():
                    if cancel_event.is_set():
                        stop.set()
                        return
                    time.sleep(0.1)
            threading.Thread(target=watch, daemon=True).start()

        threading.Thread(target=watchdog, daemon=True).start()

        emit(force=True)
        threads = []
        n_workers = min(connections, len(pending)) if pending else 0
        for _ in range(n_workers):
            t = threading.Thread(target=worker, args=(pending,), daemon=True)
            threads.append(t)
        for t in threads:
            t.start()

        # 轮询等所有线程结束：stop 一旦置位就立即跳出，绝不被单个卡死的线程拖死
        while True:
            alive = [t for t in threads if t.is_alive()]
            if not alive:
                break
            if stop.is_set():
                break
            time.sleep(0.1)

        save_meta()

        # 用户主动暂停优先判断：不能因为看门狗同时触发了 stop 就误报成失败
        cancelled = cancel_event is not None and cancel_event.is_set()
        if cancelled:
            raise _Cancelled(counter["bytes"], total)

        if errors:
            raise ApiError(f"下载失败：{errors[0]}")

        if len(done_chunks) < n_chunks:
            raise ApiError(f"下载未完成（{len(done_chunks)}/{n_chunks} 分块）")

        # 校验大小后改名
        if os.path.getsize(part_path) != total:
            raise ApiError("下载完成后大小不一致，请重试")
        if on_progress:
            on_progress(total, total, 0.0)
        os.replace(part_path, final_path)
        try:
            os.remove(meta_path)
        except OSError:
            pass
        return final_path

    def _fetch_chunk(
        self,
        session: requests.Session,
        url: str,
        start: int,
        end: int,
        part_path: str,
        retries: int,
        stop: threading.Event,
        cancel_event: Optional[threading.Event],
        counter: dict,
        lock: threading.Lock,
        emit,
        chunk_idx: int = -1,
        last_progress: Optional[dict] = None,
    ) -> bool:
        """下载 [start, end] 分块写入 part 文件对应偏移。成功返回 True。"""
        attempt = 0
        pos = start
        while pos <= end:
            if stop.is_set() or (cancel_event is not None and cancel_event.is_set()):
                return False
            attempt += 1
            try:
                headers = {"Range": f"bytes={pos}-{end}"}
                # 读超时收紧到 20 秒：服务器长时间不发数据就触发重连，而不是干等
                with session.get(url, headers=headers, stream=True, timeout=(15, 20)) as r:
                    if r.status_code not in (200, 206):
                        raise ApiError(f"HTTP {r.status_code}")
                    if r.status_code == 200:
                        # 服务器忽略了 Range，无法安全分片
                        raise ApiError("服务器不支持分片下载")
                    with open(part_path, "r+b") as fh:
                        fh.seek(pos)
                        for data in r.iter_content(chunk_size=128 * 1024):
                            if stop.is_set() or (cancel_event is not None and cancel_event.is_set()):
                                return False
                            if not data:
                                continue
                            if pos + len(data) > end + 1:
                                data = data[: end + 1 - pos]
                            fh.write(data)
                            pos += len(data)
                            with lock:
                                counter["bytes"] += len(data)
                                # 记录本分块最近一次收到数据的时间，供看门狗判断
                                if last_progress is not None and chunk_idx >= 0:
                                    last_progress[chunk_idx] = time.time()
                            emit()
                            if pos > end:
                                break
                attempt = 0
            except (requests.RequestException, ApiError, OSError) as e:
                if attempt > retries:
                    raise ApiError(f"分块重试 {retries} 次仍失败：{e}") from e
                time.sleep(min(0.5 * attempt, 5))
        return True

    # ------------------------------------------------ 单连接兜底
    def _download_single(
        self,
        url: str,
        final_path: str,
        part_path: str,
        on_progress: Optional[Callable],
        cancel_event: Optional[threading.Event],
        total: int,
        retries: int,
    ) -> str:
        have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        attempt = 0
        while True:
            attempt += 1
            have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
            headers = {"Range": f"bytes={have}-"} if have else {}
            try:
                session = self._new_session()
                with session.get(url, headers=headers, stream=True, timeout=(15, 60)) as r:
                    if r.status_code == 416:
                        os.replace(part_path, final_path)
                        return final_path
                    if r.status_code not in (200, 206):
                        raise ApiError(f"下载失败：HTTP {r.status_code}")
                    if r.status_code == 200 and have:
                        have = 0
                        mode = "wb"
                    else:
                        mode = "ab" if have else "wb"
                    if not total:
                        cr = r.headers.get("Content-Range")
                        total = int(cr.rsplit("/", 1)[1]) if cr and "/" in cr else int(r.headers.get("Content-Length") or 0) + have
                    done = have
                    t0 = time.time()
                    last_emit = 0.0
                    with open(part_path, mode) as fh:
                        for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                            if cancel_event is not None and cancel_event.is_set():
                                fh.flush()
                                raise _Cancelled(done, total)
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            now = time.time()
                            if on_progress and now - last_emit >= 0.2:
                                last_emit = now
                                on_progress(done, total, (done - have) / max(now - t0, 1e-6))
                session.close()
                if total and os.path.getsize(part_path) < total:
                    raise ApiError("连接提前结束")
                os.replace(part_path, final_path)
                return final_path
            except _Cancelled:
                raise
            except (requests.RequestException, ApiError, OSError) as e:
                if attempt > retries:
                    raise ApiError(f"下载失败（已重试 {retries} 次）：{e}") from e
                for _ in range(int(min(2 ** attempt, 15) * 10)):
                    if cancel_event is not None and cancel_event.is_set():
                        raise _Cancelled(
                            os.path.getsize(part_path) if os.path.exists(part_path) else 0, total
                        )
                    time.sleep(0.1)



class _Cancelled(Exception):
    def __init__(self, done: int, total: int):
        super().__init__("cancelled")
        self.done = done
        self.total = total


def app_dir() -> str:
    """
    程序“自身所在目录”，用于放 config.json / error.log / downloads。

    打包成单文件 exe 后，__file__ 指向 PyInstaller 的临时解压目录
    （每次运行都不同、退出即删），不能用来存配置。
    sys.frozen 为真时，argv[0] 才是真正的 exe 路径。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.argv[0]))
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(name: str) -> str:
    """
    读取打包进程序的资源文件（如图标）的运行时路径。

    PyInstaller 用 --add-data 打包的资源会解压到 sys._MEIPASS；
    源码运行时就在脚本同级目录。
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(base, name)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def default_download_dir() -> str:
    """默认下载目录：程序所在目录下的 downloads。"""
    return os.path.join(app_dir(), "downloads")
