#!/usr/bin/env python3
"""MSR Audio Collector - 塞壬唱片（Monster Siren）WAV 下载器 / 元数据索引 / TUI.

用法：
    python msr.py            启动交互式 TUI（需要先按 u 或运行 update 建立索引）
    python msr.py update     手动拉取官网元数据索引到 data/index.json
    python msr.py list -s 关键词     在本地索引中检索专辑

设计要点：
    * 元数据索引只缓存目录信息（专辑、曲目顺序、艺人、简介、封面地址）。
      只有用户显式执行 update 或在 TUI 按 u 时才联网更新索引，不会自动刷新。
    * 官网 /api/song/<cid> 返回的 sourceUrl 带有会轮换的签名，不能长期缓存。
      下载每个文件前实时解析最新 sourceUrl。
    * 当前只下载 WAV 原文件，不调用 FFmpeg / FLAC。
    * 下载先写 <name>.wav.part，校验大小与 RIFF/WAVE 头并写入 ID3 标签后，
      才原子重命名为 .wav；中断或取消后保留 .part，下次自动用 HTTP Range 续传。
    * 新下载的文件会写入 ID3v2.3 文本标签（歌名、专辑、艺人、曲序）和 MSR
      COMM 备注（belong / Song CID / Album CID / Metadata Version / Powered by）；
      只改容器标签，不重编码音频，也不会回溯改写之前已存在的 WAV。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import requests

try:
    from wcwidth import wcswidth as _wcswidth
except Exception:  # pragma: no cover - wcwidth 通常随 prompt_toolkit 安装
    _wcswidth = None


APP_NAME = "MSR Audio Collector"
APP_VERSION = "0.1.0"
TOOL_CREDIT = "MSR-Audio-Collector"
METADATA_VERSION = 1


def _application_root() -> Path:
    """返回可写数据的根目录：源码运行取脚本目录，打包后取 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT_DIR = _application_root()
DATA_DIR = ROOT_DIR / "data"
DEFAULT_DOWNLOAD_DIR = ROOT_DIR / "downloads"
INDEX_FILE = DATA_DIR / "index.json"
SETTINGS_FILE = DATA_DIR / "settings.json"
API_BASE = "https://monster-siren.hypergryph.com/api"
API_HOST = "monster-siren.hypergryph.com"
SCHEMA_VERSION = 1
DEFAULT_JOBS = 2
DEFAULT_THEME = "blue"
STARTUP_SPLASH_SECONDS = 0.8
THEME_ORDER = ("blue", "red", "pink", "orange", "white", "green")
THEME_LABELS = {
    "blue": "蓝色",
    "red": "红色",
    "pink": "粉色",
    "orange": "橙色",
    "white": "白色",
    "green": "绿色",
}

USER_AGENT = (
    f"{APP_NAME.replace(' ', '-')}/{APP_VERSION} "
    "(personal WAV archiver; Python requests)"
)
DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, */*;q=0.8",
}
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class MsrError(Exception):
    """所有可预期错误的基类。"""


class MsrApiError(MsrError):
    """官网接口请求失败或返回异常。"""


class IndexLoadError(MsrError):
    """本地索引损坏或版本不兼容。"""


class UpdateCancelled(MsrError):
    """用户取消了元数据更新。"""


class TransientDownloadError(MsrError):
    """可通过刷新签名地址 / 续传恢复的下载错误。"""


class AudioMetadataError(MsrError):
    """下载完成后写入 WAV 的 ID3 元数据失败。"""


# ---------------------------------------------------------------------------
# Data model + persistence
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_text_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            text = item.strip()
            if text and text not in out:
                out.append(text)
    return out


@dataclass
class Song:
    cid: str
    name: str
    artists: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"cid": self.cid, "name": self.name, "artists": list(self.artists)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Song":
        if not isinstance(raw, dict):
            raise IndexLoadError("索引中的曲目记录格式错误")
        cid = _clean_text(raw.get("cid"))
        name = _clean_text(raw.get("name"))
        if not cid or not name:
            raise IndexLoadError("索引中的曲目记录缺少 cid 或 name")
        return cls(cid=cid, name=name, artists=_clean_text_list(raw.get("artists")))


@dataclass
class Album:
    cid: str
    name: str
    artists: list[str] = field(default_factory=list)
    intro: str = ""
    belong: str = ""
    cover_url: str = ""
    songs: list[Song] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cid": self.cid,
            "name": self.name,
            "artists": list(self.artists),
            "intro": self.intro,
            "belong": self.belong,
            "coverUrl": self.cover_url,
            "songs": [song.to_dict() for song in self.songs],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Album":
        if not isinstance(raw, dict):
            raise IndexLoadError("索引中的专辑记录格式错误")
        cid = _clean_text(raw.get("cid"))
        name = _clean_text(raw.get("name"))
        if not cid or not name:
            raise IndexLoadError("索引中的专辑记录缺少 cid 或 name")
        raw_songs = raw.get("songs", [])
        if not isinstance(raw_songs, list):
            raise IndexLoadError(f"专辑 {cid} 的 songs 字段格式错误")
        return cls(
            cid=cid,
            name=name,
            artists=_clean_text_list(raw.get("artists")),
            intro=raw.get("intro", "") if isinstance(raw.get("intro"), str) else "",
            belong=_clean_text(raw.get("belong")),
            cover_url=_clean_text(raw.get("coverUrl")),
            songs=[Song.from_dict(item) for item in raw_songs],
        )


@dataclass
class Library:
    updated_at: str
    albums: list[Album]
    schema: int = SCHEMA_VERSION
    source: str = API_BASE

    @property
    def song_count(self) -> int:
        return sum(len(album.songs) for album in self.albums)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "source": self.source,
            "updated_at": self.updated_at,
            "stats": {"albums": len(self.albums), "songs": self.song_count},
            "albums": [album.to_dict() for album in self.albums],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "Library":
        if not isinstance(raw, dict):
            raise IndexLoadError("索引根节点不是一个 JSON 对象")
        schema = raw.get("schema")
        if schema != SCHEMA_VERSION:
            raise IndexLoadError(
                f"索引版本为 {schema!r}，当前程序需要版本 {SCHEMA_VERSION}；请运行 update 重建索引"
            )
        raw_albums = raw.get("albums")
        if not isinstance(raw_albums, list):
            raise IndexLoadError("索引缺少 albums 列表")
        albums = [Album.from_dict(item) for item in raw_albums]
        return cls(
            updated_at=_clean_text(raw.get("updated_at")),
            albums=albums,
            schema=schema,
            source=_clean_text(raw.get("source")) or API_BASE,
        )

    def iter_songs(self) -> Iterable[tuple[Album, Song]]:
        for album in self.albums:
            for song in album.songs:
                yield album, song


def atomic_write_json(path: Path, payload: Any) -> None:
    """原子写入 JSON（先写同目录临时文件，再 os.replace）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def save_index(path: Path, library: Library) -> None:
    atomic_write_json(path, library.to_dict())


def load_index(path: Path) -> Library | None:
    """读取索引；不存在返回 None，损坏/不兼容抛 IndexLoadError。"""
    path = Path(path)
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        raise IndexLoadError(f"无法读取索引 {path}：{exc}") from exc
    return Library.from_dict(raw)


def load_settings(path: Path) -> dict[str, Any]:
    path = Path(path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(path: Path, settings: dict[str, Any]) -> None:
    atomic_write_json(path, settings)


def normalize_theme(value: Any) -> str | None:
    """把设置或命令行中的主题名规范化为内部 ID；无效值返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    for theme_id, label in THEME_LABELS.items():
        if text in (theme_id, label.casefold()):
            return theme_id
    return None


# ---------------------------------------------------------------------------
# HTTP API client
# ---------------------------------------------------------------------------


class MsrClient:
    """线程安全的轻量 API 客户端：每个线程一个 requests.Session。"""

    def __init__(
        self,
        base_url: str = API_BASE,
        timeout: tuple[float, float] = (10.0, 30.0),
        retries: int = 3,
        backoff: float = 0.8,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.backoff = max(0.0, float(backoff))
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(DEFAULT_HEADERS)
            self._local.session = session
        return session

    @staticmethod
    def _unwrap(payload: Any, what: str) -> Any:
        if not isinstance(payload, dict):
            raise MsrApiError(f"{what} 返回的不是 JSON 对象")
        code = payload.get("code")
        if code != 0:
            msg = _clean_text(payload.get("msg")) or "未知错误"
            raise MsrApiError(f"{what} 返回业务错误 code={code!r} msg={msg}")
        if "data" not in payload:
            raise MsrApiError(f"{what} 响应缺少 data 字段")
        return payload["data"]

    def _get_json(self, path: str, what: str) -> Any:
        url = f"{self.base_url}{path}"
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                response = self._session().get(url, timeout=self.timeout)
                if response.status_code in RETRYABLE_STATUS:
                    raise MsrApiError(f"{what} 返回 HTTP {response.status_code}")
                response.raise_for_status()
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise MsrApiError(f"{what} 返回了无法解析的 JSON") from exc
                return self._unwrap(payload, what)
            except (requests.RequestException, MsrApiError, ValueError) as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                time.sleep(self.backoff * (2 ** attempt))
        raise MsrApiError(f"请求失败（{what}）：{last_error}") from last_error

    def fetch_albums(self) -> list[dict[str, Any]]:
        data = self._get_json("/albums", "专辑列表")
        if not isinstance(data, list):
            raise MsrApiError("专辑列表格式异常")
        return [item for item in data if isinstance(item, dict)]

    def fetch_songs(self) -> list[dict[str, Any]]:
        data = self._get_json("/songs", "歌曲列表")
        if not isinstance(data, dict) or not isinstance(data.get("list"), list):
            raise MsrApiError("歌曲列表格式异常")
        return [item for item in data["list"] if isinstance(item, dict)]

    def fetch_album_detail(self, album_cid: str) -> dict[str, Any]:
        data = self._get_json(f"/album/{album_cid}/detail", f"专辑 {album_cid} 详情")
        if not isinstance(data, dict):
            raise MsrApiError(f"专辑 {album_cid} 详情格式异常")
        return data

    def fetch_song(self, song_cid: str) -> dict[str, Any]:
        data = self._get_json(f"/song/{song_cid}", f"歌曲 {song_cid}")
        if not isinstance(data, dict):
            raise MsrApiError(f"歌曲 {song_cid} 详情格式异常")
        return data

    def open_audio(self, url: str, headers: dict[str, str] | None = None) -> requests.Response:
        merged = {"Accept": "*/*", "Referer": "https://monster-siren.hypergryph.com/"}
        if headers:
            merged.update(headers)
        return self._session().get(url, headers=merged, stream=True, timeout=(15.0, 60.0))


# ---------------------------------------------------------------------------
# Index building
# ---------------------------------------------------------------------------


def _artists_from(raw: dict[str, Any], *keys: str) -> list[str]:
    for key in keys:
        artists = _clean_text_list(raw.get(key))
        if artists:
            return artists
    return []


def build_index(
    client: MsrClient,
    *,
    max_workers: int = 4,
    progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
) -> tuple[Library, list[str]]:
    """拉取全量元数据并规范化。

    返回 (Library, warnings)。warnings 记录详情接口失败后回退到 /api/songs 的专辑。
    接口异常/取消会抛出 MsrError / UpdateCancelled，不产生半成品索引。
    """
    if cancel is not None and cancel.is_set():
        raise UpdateCancelled("更新已取消")
    album_entries = client.fetch_albums()
    song_entries = client.fetch_songs()

    # --- 1. 规范专辑基础信息（保持 /api/albums 的官方顺序；cid 保留为字符串） ---
    album_meta: dict[str, dict[str, Any]] = {}
    album_order: list[str] = []
    for raw in album_entries:
        cid = _clean_text(str(raw.get("cid") or ""))
        name = _clean_text(raw.get("name"))
        if not cid or not name or cid in album_meta:
            continue
        album_meta[cid] = {
            "cid": cid,
            "name": name,
            "artists": _artists_from(raw, "artistes", "artists"),
            "cover_url": _clean_text(raw.get("coverUrl")),
        }
        album_order.append(cid)

    # --- 2. 规范 /api/songs（用于兜底、艺人与归属） ---
    raw_songs: dict[str, dict[str, Any]] = {}
    raw_order: list[str] = []
    for raw in song_entries:
        cid = _clean_text(str(raw.get("cid") or ""))
        name = _clean_text(raw.get("name"))
        if not cid or not name or cid in raw_songs:
            continue
        raw_songs[cid] = {
            "cid": cid,
            "name": name,
            "album_cid": _clean_text(str(raw.get("albumCid") or "")),
            "artists": _artists_from(raw, "artists", "artistes"),
        }
        raw_order.append(cid)

    # --- 3. 并发拉取专辑详情：官方曲目顺序 + 简介 + belong + 封面 ---
    details: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    total = len(album_order)
    if progress is not None:
        progress(0, total)
    if total:
        def _fetch(cid: str) -> tuple[str, dict[str, Any]]:
            return cid, client.fetch_album_detail(cid)

        pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)), thread_name_prefix="msr-index")
        futures = {pool.submit(_fetch, cid): cid for cid in album_order}
        done = 0
        try:
            for future in as_completed(futures):
                cid = futures[future]
                if cancel is not None and cancel.is_set():
                    for pending in futures:
                        pending.cancel()
                    raise UpdateCancelled("更新已取消")
                try:
                    _, detail = future.result()
                    details[cid] = detail
                except Exception as exc:  # 单张失败则回退，不使整个索引失败
                    warnings.append(f"专辑 {cid} 详情获取失败，已回退到歌曲列表：{exc}")
                done += 1
                if progress is not None:
                    progress(done, total)
                if cancel is not None and cancel.is_set():
                    for pending in futures:
                        pending.cancel()
                    raise UpdateCancelled("更新已取消")
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    # --- 4. 组装规范化专辑，曲目按详情接口顺序 ---
    albums: list[Album] = []
    albums_by_cid: dict[str, Album] = {}
    seen_song_cids: set[str] = set()
    for cid in album_order:
        meta = album_meta[cid]
        detail = details.get(cid) or {}
        songs: list[Song] = []
        raw_detail_songs = detail.get("songs")
        if isinstance(raw_detail_songs, list):
            for item in raw_detail_songs:
                if not isinstance(item, dict):
                    continue
                scid = _clean_text(str(item.get("cid") or ""))
                sname = _clean_text(item.get("name"))
                if not scid or not sname or scid in seen_song_cids:
                    continue
                raw_song = raw_songs.get(scid, {})
                artists = _artists_from(item, "artistes", "artists") or raw_song.get("artists", [])
                songs.append(Song(cid=scid, name=sname, artists=list(artists)))
                seen_song_cids.add(scid)
        album = Album(
            cid=cid,
            name=meta["name"],
            artists=list(meta["artists"] or _artists_from(detail, "artistes", "artists")),
            intro=detail.get("intro") if isinstance(detail.get("intro"), str) else "",
            belong=_clean_text(detail.get("belong")),
            cover_url=_clean_text(detail.get("coverUrl")) or meta["cover_url"],
            songs=songs,
        )
        albums.append(album)
        albums_by_cid[cid] = album

    # --- 5. 兜底：把 /api/songs 中未被详情覆盖的歌曲补入（或建立“未归类”专辑） ---
    pseudo_albums: dict[str, Album] = {}
    for scid in raw_order:
        if scid in seen_song_cids:
            continue
        raw = raw_songs[scid]
        song = Song(cid=scid, name=raw["name"], artists=list(raw["artists"]))
        album_cid = raw["album_cid"]
        if album_cid in albums_by_cid:
            albums_by_cid[album_cid].songs.append(song)
        else:
            pseudo = pseudo_albums.get(album_cid)
            if pseudo is None:
                pseudo = Album(
                    cid=album_cid or f"unassigned-{scid}",
                    name=f"未归类专辑（{album_cid or '无专辑编号'}）",
                    artists=[],
                    songs=[],
                )
                pseudo_albums[album_cid] = pseudo
            pseudo.songs.append(song)
        seen_song_cids.add(scid)
    albums.extend(pseudo_albums.values())

    updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    return Library(updated_at=updated_at, albums=albums), warnings


# ---------------------------------------------------------------------------
# Naming / download planning
# ---------------------------------------------------------------------------


_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_component(name: Any, fallback: str = "未命名", max_len: int = 110) -> str:
    """把任意标题变成安全的 Windows 文件/目录名片段。"""
    text = _INVALID_FILENAME_CHARS.sub("_", str(name or ""))
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(" .")
    if len(text) > max_len:
        text = text[:max_len].rstrip(" .")
    if not text or text in {".", ".."} or set(text) <= {".", " "}:
        text = fallback
    if text.split(".")[0].strip().upper() in _WINDOWS_RESERVED:
        text = "_" + text
    return text or fallback


@dataclass
class DownloadTask:
    cid: str
    song_name: str
    album_cid: str
    album_name: str
    track_number: int
    rel_path: Path
    dest: Path
    song_artists: list[str] = field(default_factory=list)
    album_artists: list[str] = field(default_factory=list)
    belong: str = ""
    track_total: int = 0
    status: str = "pending"
    done_bytes: int = 0
    total_bytes: int = 0
    error: str = ""


def build_metadata_comment(task: DownloadTask) -> str:
    """生成写入 ID3 COMM 的备注：来源归属、稳定 CID 与元数据格式版本。"""
    lines: list[str] = []
    belong = _clean_text(task.belong)
    if belong:
        lines.append(f"belong: {belong}")
    lines.extend(
        [
            f"Song CID: {_clean_text(task.cid)}",
            f"Album CID: {_clean_text(task.album_cid)}",
            f"Metadata Version: {METADATA_VERSION}",
            f"Powered by {TOOL_CREDIT} v{APP_VERSION}",
        ]
    )
    return "\n".join(lines)


def write_wav_metadata(path: Path, task: DownloadTask) -> None:
    """用 mutagen 给 WAV 写入标准 ID3 文本标签与 MSR 备注（不重编码音频）。"""
    try:
        from mutagen import MutagenError
        from mutagen.id3 import COMM, TALB, TIT2, TPE1, TPE2, TRCK
        from mutagen.wave import WAVE as MutagenWave
    except ImportError as exc:  # pragma: no cover - 通常由 requirements.txt 保证
        raise AudioMetadataError(
            "缺少 mutagen，无法写入音频元数据；请运行 python -m pip install -r requirements.txt"
        ) from exc

    song_cid = _clean_text(task.cid)
    album_cid = _clean_text(task.album_cid)
    if not song_cid or not album_cid:
        raise AudioMetadataError("缺少歌曲 CID 或专辑 CID，无法写入元数据")
    song_title = _clean_text(task.song_name)
    album_title = _clean_text(task.album_name)
    if not song_title or not album_title:
        raise AudioMetadataError("缺少歌名或专辑名，无法写入元数据")

    song_artists = _clean_text_list(task.song_artists)
    album_artists = _clean_text_list(task.album_artists)
    try:
        audio = MutagenWave(str(path))
        if audio.tags is None:
            audio.add_tags()
        tags = audio.tags
        # UTF-16 + ID3v2.3 对中文与常见播放器的兼容性更好。
        tags.add(TIT2(encoding=1, text=song_title))
        tags.add(TALB(encoding=1, text=album_title))
        if song_artists:
            tags.add(TPE1(encoding=1, text=" / ".join(song_artists)))
        if album_artists:
            tags.add(TPE2(encoding=1, text=" / ".join(album_artists)))
        if task.track_number > 0:
            track = str(task.track_number)
            if task.track_total > 0:
                track += f"/{task.track_total}"
            tags.add(TRCK(encoding=1, text=track))
        tags.add(
            COMM(
                encoding=1,
                lang="zho",
                desc="",
                text=[build_metadata_comment(task)],
            )
        )
        audio.save(v2_version=3)
    except (MutagenError, OSError, ValueError) as exc:
        raise AudioMetadataError(f"写入 WAV 元数据失败：{exc}") from exc


def plan_downloads(library: Library, selected_cids: Iterable[str], out_dir: Path) -> list[DownloadTask]:
    """按专辑顺序 -> 曲目顺序规划下载任务，文件名形如 '01 - 曲名.wav'。"""
    out_dir = Path(out_dir)
    wanted = {str(cid) for cid in selected_cids}
    if not wanted:
        return []
    folder_bases = [
        sanitize_component(album.name, fallback=f"album-{album.cid}", max_len=100)
        for album in library.albums
    ]
    folder_counts = Counter(base.casefold() for base in folder_bases)
    tasks: list[DownloadTask] = []
    for album, base in zip(library.albums, folder_bases):
        chosen = [(index, song) for index, song in enumerate(album.songs, start=1) if song.cid in wanted]
        if not chosen:
            continue
        dirname = base
        if folder_counts[base.casefold()] > 1:
            dirname = f"{base} [{sanitize_component(album.cid, fallback='album', max_len=40)}]"
        for index, song in chosen:
            stem = sanitize_component(song.name, fallback=f"track-{song.cid}", max_len=110)
            rel_path = Path(dirname) / f"{index:02d} - {stem}.wav"
            tasks.append(
                DownloadTask(
                    cid=song.cid,
                    song_name=song.name,
                    album_cid=album.cid,
                    album_name=album.name,
                    track_number=index,
                    rel_path=rel_path,
                    dest=out_dir / rel_path,
                    song_artists=list(song.artists) or list(album.artists),
                    album_artists=list(album.artists),
                    belong=album.belong,
                    track_total=len(album.songs),
                )
            )
    return tasks


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------


def is_valid_wav_file(path: Path) -> bool:
    """仅做 RIFF/WAVE 魔数检查（足够发现 HTML 错误页 / 空文件 / 截断到 0 字节）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"


def _sleep_interruptible(seconds: float, cancel: threading.Event | None) -> bool:
    """可被取消的睡眠，返回 True 表示期间收到取消。"""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel is not None and cancel.is_set():
            return True
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(0.1, left))


def download_one(
    task: DownloadTask,
    client: MsrClient,
    *,
    overwrite: bool = False,
    cancel: threading.Event | None = None,
    chunk_size: int = 262144,
    max_attempts: int = 4,
    retry_backoff: float = 1.0,
) -> None:
    """下载单个 WAV 任务；所有结果反映在 task.status / done_bytes / total_bytes / error。"""
    dest = Path(task.dest)
    part = dest.with_name(dest.name + ".part")
    task.error = ""
    try:
        if cancel is not None and cancel.is_set():
            task.status = "cancelled"
            task.error = "已取消"
            return
        if dest.exists() and not overwrite:
            if is_valid_wav_file(dest):
                size = dest.stat().st_size
                task.status = "skipped"
                task.done_bytes = size
                task.total_bytes = size
                task.error = ""
                return
            raise MsrError("目标位置已有同名文件，但不是有效 WAV；为安全起见未覆盖")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if overwrite:
            for path in (part, dest):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass

        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            if cancel is not None and cancel.is_set():
                task.status = "cancelled"
                task.error = "已取消"
                return
            task.status = "resolving"
            task.error = ""
            try:
                meta = client.fetch_song(task.cid)
                source_url = meta.get("sourceUrl") if isinstance(meta, dict) else None
                if not isinstance(source_url, str) or not source_url:
                    raise MsrApiError("歌曲接口没有返回 sourceUrl")

                existing = part.stat().st_size if part.exists() else 0
                headers = {"Range": f"bytes={existing}-"} if existing > 0 else {}
                response: requests.Response | None = None
                try:
                    response = client.open_audio(source_url, headers=headers)
                    status_code = response.status_code
                    if status_code == 416 and existing > 0:
                        # .part 比远端还大或分段无效：丢弃后从头下载。
                        response.close()
                        response = None
                        part.unlink(missing_ok=True)
                        raise TransientDownloadError("断点无效，已清空 .part 并重新下载")
                    if status_code not in (200, 206):
                        raise TransientDownloadError(f"音频服务器返回 HTTP {status_code}")

                    if existing > 0 and status_code == 206:
                        content_range = response.headers.get("Content-Range", "")
                        match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range)
                        if not match or int(match.group(1)) != existing:
                            raise TransientDownloadError("服务器返回的分段起点与本地 .part 不一致")
                        total = int(match.group(3)) if match.group(3) != "*" else 0
                        mode = "ab"
                        done = existing
                    elif status_code == 200:
                        # 服务器忽略了 Range（或本来就没有断点）：从 0 重写。
                        content_length = response.headers.get("Content-Length", "")
                        total = int(content_length) if content_length.isdigit() else 0
                        mode = "wb"
                        done = 0
                    else:
                        raise TransientDownloadError("服务器返回了非预期的 206 分段响应")

                    task.total_bytes = total
                    task.done_bytes = done
                    task.status = "downloading"
                    with open(part, mode) as fh:
                        for chunk in response.iter_content(chunk_size=chunk_size):
                            if cancel is not None and cancel.is_set():
                                task.status = "cancelled"
                                task.error = "已取消（已保留 .part 断点）"
                                return
                            if chunk:
                                fh.write(chunk)
                                done += len(chunk)
                                task.done_bytes = done
                    actual = part.stat().st_size
                    if total and actual != total:
                        raise TransientDownloadError(f"下载不完整（{actual}/{total} 字节）")
                    if actual < 44 or not is_valid_wav_file(part):
                        part.unlink(missing_ok=True)
                        raise TransientDownloadError("返回的数据不是有效的 WAV 文件")
                    try:
                        write_wav_metadata(part, task)
                    except AudioMetadataError as exc:
                        part.unlink(missing_ok=True)
                        task.status = "failed"
                        task.error = str(exc)
                        return
                    actual = part.stat().st_size  # 含新增的 ID3 标签块
                    os.replace(part, dest)
                    task.status = "done"
                    task.total_bytes = actual
                    task.done_bytes = actual
                    task.error = ""
                    return
                finally:
                    if response is not None:
                        response.close()
            except (requests.RequestException, MsrError, OSError, ValueError) as exc:
                last_exc = exc
                if task.status == "cancelled":
                    return
                task.status = "retrying"
                task.error = str(exc) or type(exc).__name__
                if attempt >= max_attempts:
                    break
                if _sleep_interruptible(retry_backoff * attempt, cancel):
                    task.status = "cancelled"
                    task.error = "已取消（已保留 .part 断点）"
                    return
        task.status = "failed"
        task.error = str(last_exc) or "未知错误"
    except MsrError as exc:
        task.status = "failed"
        task.error = str(exc)
    except Exception as exc:  # 防御：绝不让工作线程静默崩溃
        task.status = "failed"
        task.error = f"{type(exc).__name__}: {exc}"


class DownloadManager:
    """后台线程池下载；任务对象原地更新，UI 轮询其字段。"""

    def __init__(
        self,
        tasks: Sequence[DownloadTask],
        client: MsrClient,
        *,
        workers: int = DEFAULT_JOBS,
        overwrite: bool = False,
        chunk_size: int = 262144,
    ) -> None:
        self.tasks = list(tasks)
        self.client = client
        self.workers = max(1, int(workers))
        self.cancel_event = threading.Event()
        self.finished_event = threading.Event()
        self._lock = threading.Lock()
        self._remaining = len(self.tasks)
        self._pool: ThreadPoolExecutor | None = None
        self.started_at = time.monotonic()
        if not self.tasks:
            self.finished_event.set()
            return
        self._pool = ThreadPoolExecutor(
            max_workers=min(self.workers, len(self.tasks)), thread_name_prefix="msr-dl"
        )
        for task in self.tasks:
            self._pool.submit(self._run_task, task, overwrite, chunk_size)

    def _run_task(self, task: DownloadTask, overwrite: bool, chunk_size: int) -> None:
        try:
            download_one(
                task,
                self.client,
                overwrite=overwrite,
                cancel=self.cancel_event,
                chunk_size=chunk_size,
            )
        finally:
            with self._lock:
                self._remaining -= 1
                if self._remaining <= 0:
                    self.finished_event.set()

    @property
    def is_finished(self) -> bool:
        return self.finished_event.is_set()

    def cancel(self) -> None:
        self.cancel_event.set()

    def close(self) -> None:
        self.cancel_event.set()
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None

    def counts(self) -> Counter[str]:
        return Counter(task.status for task in self.tasks)

    def done_bytes(self) -> int:
        return sum(max(0, task.done_bytes) for task in self.tasks)

    def known_total_bytes(self) -> int:
        return sum(max(0, task.total_bytes) for task in self.tasks)

    def progress_fraction(self) -> float:
        if not self.tasks:
            return 1.0
        total = 0.0
        for task in self.tasks:
            status = task.status
            if status in ("done", "skipped", "failed", "cancelled"):
                total += 1.0
            elif status in ("downloading", "retrying") and task.total_bytes > 0:
                total += max(0.0, min(1.0, task.done_bytes / task.total_bytes))
        return total / len(self.tasks)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def format_bytes(value: float | int) -> str:
    size = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def format_speed(bytes_per_second: float) -> str:
    return f"{format_bytes(bytes_per_second)}/s"


def format_local_time(iso_text: str) -> str:
    if not iso_text:
        return "未知时间"
    try:
        parsed = datetime.fromisoformat(iso_text)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_text


def _char_width(ch: str) -> int:
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    if not text:
        return 0
    if _wcswidth is not None:
        width = _wcswidth(text)
        if width >= 0:
            return width
    return sum(_char_width(ch) for ch in text)


def fit_prefix(text: str, width: int) -> str:
    """裁剪到显示宽度 width 内；发生裁剪时末尾加省略号。"""
    if width <= 0 or not text:
        return ""
    if display_width(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for ch in text:
        cw = display_width(ch)
        if used + cw > width - 1:
            break
        out.append(ch)
        used += cw
    return "".join(out) + "…"


def fit_suffix(text: str, width: int) -> str:
    if width <= 0 or not text:
        return ""
    if display_width(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for ch in reversed(text):
        cw = display_width(ch)
        if used + cw > width:
            break
        out.append(ch)
        used += cw
    return "".join(reversed(out))


def middle_ellipsis(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width <= 3:
        return fit_prefix(text, width)
    left_w = (width - 1) // 2
    right_w = width - 1 - left_w
    return fit_prefix(text, left_w).rstrip("…") + "…" + fit_suffix(text, right_w)


def pad_display(text: str, width: int, align: str = "left") -> str:
    if width <= 0:
        return ""
    clipped = fit_prefix(text, width)
    gap = max(0, width - display_width(clipped))
    if align == "right":
        return " " * gap + clipped
    if align == "center":
        left = gap // 2
        return " " * left + clipped + " " * (gap - left)
    return clipped + " " * gap


class LineBuilder:
    """构建固定显示宽度的行片段列表 [(style, text), ...]。"""

    def __init__(self, width: int, base_style: str = "base") -> None:
        self.width = max(0, int(width))
        self.base_style = base_style
        self.parts: list[tuple[str, str]] = []
        self.used = 0

    def add(self, style: str | None, text: str) -> "LineBuilder":
        if not text or self.used >= self.width:
            return self
        remaining = self.width - self.used
        clipped = text if display_width(text) <= remaining else fit_prefix(text, remaining)
        if not clipped:
            return self
        self.parts.append((style or self.base_style, clipped))
        self.used += display_width(clipped)
        return self

    def fill(self, style: str | None = None, char: str = " ") -> "LineBuilder":
        if self.used < self.width:
            self.parts.append((style or self.base_style, char * (self.width - self.used)))
            self.used = self.width
        return self

    def fragments(self) -> list[tuple[str, str]]:
        if self.used < self.width:
            self.fill(self.base_style)
        return self.parts


def _merge_fragments(fragments: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    merged: list[tuple[str, str]] = []
    for style, text in fragments:
        if not text:
            continue
        if merged and merged[-1][0] == style:
            merged[-1] = (style, merged[-1][1] + text)
        else:
            merged.append((style, text))
    return merged


def _slice_fragments(fragments: Sequence[tuple[str, str]], start: int, end: int) -> list[tuple[str, str]]:
    """按显示列切片片段行，返回宽度恰为 end-start 的片段（用于模态框覆盖）。"""
    if end <= start:
        return []
    out: list[tuple[str, str]] = []
    col = 0
    for style, text in fragments:
        for ch in text:
            cw = display_width(ch)
            if cw <= 0:
                if start < col < end or (col == start and start < end):
                    if out and out[-1][0] == style:
                        out[-1] = (style, out[-1][1] + ch)
                continue
            lo, hi = col, col + cw
            col = hi
            if hi <= start or lo >= end:
                continue
            overlap = min(hi, end) - max(lo, start)
            if overlap <= 0:
                continue
            if lo >= start and hi <= end:
                out.append((style, ch))
            else:
                out.append((style, " " * overlap))
    used = sum(display_width(text) for _, text in out)
    if used < end - start:
        out.append(("base", " " * (end - start - used)))
    return _merge_fragments(out)


def _overlay_on_screen(
    screen: list[list[tuple[str, str]]],
    overlay: list[list[tuple[str, str]]],
    top: int,
    left: int,
    width: int,
) -> None:
    for offset, overlay_row in enumerate(overlay):
        y = top + offset
        if y < 0 or y >= len(screen):
            continue
        row = screen[y]
        mw = sum(display_width(text) for _, text in overlay_row)
        left_part = _slice_fragments(row, 0, left)
        right_part = _slice_fragments(row, left + mw, width)
        screen[y] = _merge_fragments(left_part + overlay_row + right_part)


# ---------------------------------------------------------------------------
# TUI state machine
# ---------------------------------------------------------------------------


ALBUM_HINT_EMPTY = [
    "尚未建立元数据索引",
    "",
    "按 u 手动拉取官网目录",
    "（仅按 u 时联网，不会自动更新）",
]

HELP_LINES = [
    "导航",
    "  ↑ / ↓ 或 j / k        移动光标        PgUp / PgDn 翻页        Home / End 首尾",
    "  Tab 或 ← / →           在「专辑」与「曲目」面板之间切换",
    "",
    "选择",
    "  Space                  勾选当前项（专辑面板 = 选择/取消整张专辑）",
    "  a                      全选（专辑面板 = 当前筛选结果；曲目面板 = 当前专辑）",
    "  c                      清空全部已选歌曲",
    "",
    "查找",
    "  /                      在当前面板筛选；多个关键词用空格分隔（同时满足）",
    "                         专辑筛选也会匹配曲名与艺人；Esc 清除筛选",
    "",
    "下载与外观",
    "  d                      设置保存目录（相对路径以脚本所在目录为基准）",
    "  Enter                  确认并开始下载已选歌曲；下载中 Esc 取消（保留 .part）",
    "  u                      手动更新元数据索引；更新中 Esc 取消",
    "  t                      切换主题：蓝色 / 红色 / 粉色 / 橙色 / 白色 / 绿色（自动保存）",
    "  i                      查看项目信息、作者与免责声明",
    "  q / Ctrl+C             退出",
]

# 信息弹窗使用的 ASCII 字标（sub-zero 风格）：以品牌缩写 MSR 为主体，右侧配英文全称。
INFO_ART = tuple(
    r""" __    __     ______     ______
/\ "-./  \   /\  ___\   /\  == \
\ \ \-./\ \  \ \___  \  \ \  __<
 \ \_\ \ \_\  \/\_____\  \ \_\ \_\
  \/_/  \/_/   \/_____/   \/_/ /_/""".splitlines()
)
INFO_WORDMARK = ("Monster Siren Records", "Audio Collector")
INFO_TAGLINE = "把属于塞壬唱片的音律，更便捷的存入你的本地曲库。"
INFO_AUTHOR = "Karinnn"
INFO_DISCLAIMER = (
    ("免责声明：", "本工具是非官方粉丝作品，"),
    "仅供学习用途，请在24小时内删除，",
    ("", "与 HyperGryph、上海鹰角网络科技有限公司无关。"),
    ("", "音乐版权归上海鹰角网络科技有限公司和艺术家们所有。"),
)

# 启动画面直接复用信息弹窗里的 sub-zero 风格 MSR 字标（INFO_ART），
# 两处始终是同一份纯 ASCII 文字，不引入运行时字体库。
STARTUP_TAGLINE = "MONSTER SIREN RECORDS  /  AUDIO COLLECTOR"
STARTUP_COMPACT_TAGLINE = "MSR AUDIO COLLECTOR"


class BackgroundUpdate:
    """后台线程执行 build_index，UI 轮询 progress / done。"""

    def __init__(self, client_factory: Callable[[], MsrClient], workers: int = 4) -> None:
        self.client_factory = client_factory
        self.workers = max(1, int(workers))
        self.cancel_event = threading.Event()
        self.done_event = threading.Event()
        self.progress: list[int] = [0, 0]
        self.result: tuple[Library, list[str]] | None = None
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, name="msr-update", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        try:
            client = self.client_factory()

            def _progress(done: int, total: int) -> None:
                self.progress[0] = done
                self.progress[1] = total

            self.result = build_index(
                client,
                max_workers=self.workers,
                progress=_progress,
                cancel=self.cancel_event,
            )
        except BaseException as exc:  # 结果交给 UI 线程判断
            self.error = exc
        finally:
            self.done_event.set()

    def join(self, timeout: float | None = None) -> None:
        self.thread.join(timeout)


class CollectorUI:
    """TUI 全部状态和键处理；render_screen() 只做纯展示（外加 poll()）。"""

    def __init__(
        self,
        library: Library | None,
        *,
        index_path: Path,
        settings_path: Path,
        download_dir: Path,
        jobs: int = DEFAULT_JOBS,
        client_factory: Callable[[], MsrClient] | None = None,
        update_workers: int = 4,
        theme: str = DEFAULT_THEME,
    ) -> None:
        self.library = library
        self.index_path = Path(index_path)
        self.settings_path = Path(settings_path)
        self.download_dir = Path(download_dir)
        self.jobs = max(1, int(jobs))
        self.client_factory = client_factory or (lambda: MsrClient())
        self.update_workers = max(1, int(update_workers))
        self.theme = normalize_theme(theme) or DEFAULT_THEME

        self.mode = "browse"  # browse | input | confirm | help | info | downloading | updating
        self.focus = "albums"  # albums | tracks
        self.album_cursor = 0
        self.track_cursor = 0
        self.album_top = 0
        self.track_top = 0
        self.album_filter = ""
        self.track_filter = ""
        self.selected: set[str] = set()
        self.message = ""
        self.message_level = "info"  # info | ok | warn | error

        # 输入框
        self.input_kind = ""  # search | dir
        self.input_target = ""  # albums | tracks
        self.input_text = ""
        self.input_error = ""
        self.input_prefilled = False

        # 下载
        self.manager: DownloadManager | None = None
        self.pending_tasks: list[DownloadTask] = []
        self.dl_cursor = 0
        self.dl_top = 0
        self.speed_bps = 0.0
        self._dl_last_time = time.monotonic()
        self._dl_last_bytes = 0

        # 更新
        self.updater: BackgroundUpdate | None = None

        # 由 render 写入，用于 PgUp/PgDn
        self.page_rows = 10
        self.dl_page_rows = 10

    # ---- background polling ------------------------------------------------

    def poll(self) -> None:
        if self.mode == "updating" and self.updater is not None and self.updater.done_event.is_set():
            self._finish_update()
        if self.mode == "downloading" and self.manager is not None and not self.manager.is_finished:
            now = time.monotonic()
            elapsed = now - self._dl_last_time
            if elapsed >= 0.35:
                done = self.manager.done_bytes()
                instant = max(0.0, (done - self._dl_last_bytes) / elapsed)
                self.speed_bps = instant if self.speed_bps <= 0 else (self.speed_bps * 0.35 + instant * 0.65)
                self._dl_last_time = now
                self._dl_last_bytes = done
        elif self.mode == "downloading":
            self.speed_bps = 0.0

    def _finish_update(self) -> None:
        updater = self.updater
        self.updater = None
        self.mode = "browse"
        if updater is None:
            return
        if updater.error is not None or updater.result is None:
            if isinstance(updater.error, UpdateCancelled):
                self._set_message("已取消更新，当前索引保持不变", "info")
            else:
                error = updater.error if updater.error is not None else "未知错误"
                self._set_message(f"更新失败：{error}", "error")
            return
        library, warnings = updater.result
        try:
            save_index(self.index_path, library)
        except OSError as exc:
            self._set_message(f"索引写入失败：{exc}", "error")
            return
        self.library = library
        valid = {song.cid for _, song in library.iter_songs()}
        self.selected &= valid
        self.album_cursor = 0
        self.track_cursor = 0
        self.album_top = 0
        self.track_top = 0
        self.track_filter = ""
        text = f"索引已更新：{len(library.albums)} 张专辑 / {library.song_count} 首歌曲"
        if warnings:
            text += f"（{len(warnings)} 张专辑详情获取失败，已回退）"
        self._set_message(text, "ok" if not warnings else "warn")

    # ---- helpers -----------------------------------------------------------

    def _set_message(self, text: str, level: str = "info") -> None:
        self.message = text
        self.message_level = level

    def _cycle_theme(self) -> None:
        index = THEME_ORDER.index(self.theme)
        self.theme = THEME_ORDER[(index + 1) % len(THEME_ORDER)]
        label = THEME_LABELS[self.theme]
        settings = load_settings(self.settings_path)
        settings["theme"] = self.theme
        try:
            save_settings(self.settings_path, settings)
            self._set_message(f"主题已切换：{label}（已保存）", "ok")
        except OSError as exc:
            self._set_message(f"主题已切换：{label}（设置保存失败：{exc}）", "warn")

    def filtered_albums(self) -> list[Album]:
        if self.library is None:
            return []
        query = self.album_filter.strip().casefold()
        if not query:
            return self.library.albums
        terms = query.split()
        out: list[Album] = []
        for album in self.library.albums:
            parts: list[str] = [album.name, *album.artists]
            for song in album.songs:
                parts.append(song.name)
                parts.extend(song.artists)
            haystack = "\n".join(parts).casefold()
            if all(term in haystack for term in terms):
                out.append(album)
        return out

    def current_album(self) -> Album | None:
        albums = self.filtered_albums()
        if 0 <= self.album_cursor < len(albums):
            return albums[self.album_cursor]
        return None

    def filtered_tracks(self) -> list[tuple[int, Song]]:
        """返回 [(专辑内 1 起始序号, Song)]；便于保留官方曲目编号。"""
        album = self.current_album()
        if album is None:
            return []
        indexed = list(enumerate(album.songs, start=1))
        query = self.track_filter.strip().casefold()
        if not query:
            return indexed
        terms = query.split()
        out: list[tuple[int, Song]] = []
        for index, song in indexed:
            haystack = "\n".join([song.name, *song.artists]).casefold()
            if all(term in haystack for term in terms):
                out.append((index, song))
        return out

    def clamp(self) -> None:
        albums = self.filtered_albums()
        if albums:
            self.album_cursor = max(0, min(self.album_cursor, len(albums) - 1))
        else:
            self.album_cursor = 0
        tracks = self.filtered_tracks()
        if tracks:
            self.track_cursor = max(0, min(self.track_cursor, len(tracks) - 1))
        else:
            self.track_cursor = 0

    def album_mark(self, album: Album) -> str:
        if not album.songs:
            return "[ ]"
        count = sum(1 for song in album.songs if song.cid in self.selected)
        if count == 0:
            return "[ ]"
        if count == len(album.songs):
            return "[x]"
        return "[~]"

    def selected_album_count(self) -> int:
        if self.library is None:
            return 0
        return sum(1 for album in self.library.albums if any(song.cid in self.selected for song in album.songs))

    def selected_song_count(self) -> int:
        return len(self.selected)

    def _current_track(self) -> tuple[int, Song] | None:
        tracks = self.filtered_tracks()
        if 0 <= self.track_cursor < len(tracks):
            return tracks[self.track_cursor]
        return None

    # ---- key handling ------------------------------------------------------

    def on_key(self, key: Any, data: str = "") -> str | None:
        """处理一次按键；返回 'exit' 表示请求退出应用。"""
        kind = str(getattr(key, "value", key))
        if kind == "c-c":
            if self.mode == "downloading" and self.manager is not None:
                self._request_cancel_download()
                return None
            if self.mode == "updating" and self.updater is not None:
                self.updater.cancel_event.set()
                return None
            return "exit"
        if self.mode == "input":
            self._key_input(kind, data)
            return None
        if self.mode == "confirm":
            self._key_confirm(kind, data)
            return None
        if self.mode == "help":
            if kind in ("escape", "c-m", "c-j", "?", "q", "Q") or data in ("\r", "\n"):
                self.mode = "browse"
            return None
        if self.mode == "info":
            if kind in ("escape", "c-m", "c-j", "enter", "i", "I", "q", "Q") or data in ("\r", "\n"):
                self.mode = "browse"
            return None
        if self.mode == "downloading":
            self._key_downloading(kind, data)
            return None
        if self.mode == "updating":
            if kind == "escape" and self.updater is not None:
                self.updater.cancel_event.set()
            return None
        # browse
        return self._key_browse(kind, data)

    @staticmethod
    def _is_enter(kind: str, data: str) -> bool:
        return kind in ("c-m", "c-j", "enter") or data in ("\r", "\n")

    @staticmethod
    def _is_backspace(kind: str, data: str) -> bool:
        return kind in ("c-h", "backspace", "c-?") or data in ("\x7f", "\x08")

    def _key_input(self, kind: str, data: str) -> None:
        if kind == "escape":
            self.mode = "browse"
            self.input_error = ""
            return
        if self._is_enter(kind, data):
            self._commit_input()
            return
        if self._is_backspace(kind, data):
            if self.input_prefilled:
                self.input_text = ""
                self.input_prefilled = False
            else:
                self.input_text = self.input_text[:-1]
            self.input_error = ""
            return
        if kind == "c-u":
            self.input_text = ""
            self.input_prefilled = False
            self.input_error = ""
            return
        if kind in ("up", "down", "left", "right", "tab", "c-i", "delete", "pageup", "pagedown", "home", "end"):
            return
        if data:
            # 只接受可打印文本（过滤控制字符与方向键转义序列）
            printable = "".join(ch for ch in data if ch >= " " and ch != "\x7f")
            if printable:
                if self.input_prefilled:
                    # d 打开时预填的是当前目录；用户一开始输入就视为要替换整段。
                    self.input_text = printable[:512]
                    self.input_prefilled = False
                else:
                    self.input_text = (self.input_text + printable)[:512]
                self.input_error = ""

    def _commit_input(self) -> None:
        self.input_prefilled = False
        if self.input_kind == "search":
            text = self.input_text.strip()
            if self.input_target == "tracks":
                self.track_filter = text
                self.track_cursor = 0
                self.track_top = 0
                self.clamp()
                if text:
                    self._set_message(f"曲目筛选：“{text}” · 匹配 {len(self.filtered_tracks())} 首", "info")
                else:
                    self._set_message("已清除曲目筛选", "info")
            else:
                self.album_filter = text
                self.track_filter = ""
                self.album_cursor = 0
                self.track_cursor = 0
                self.album_top = 0
                self.track_top = 0
                self.clamp()
                if text:
                    self._set_message(f"专辑筛选：“{text}” · 匹配 {len(self.filtered_albums())} 张", "info")
                else:
                    self._set_message("已清除专辑筛选", "info")
            self.mode = "browse"
            return
        if self.input_kind == "dir":
            raw = self.input_text.strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
                raw = raw[1:-1].strip()
            if not raw:
                self.input_error = "目录不能为空"
                return
            try:
                expanded = os.path.expandvars(os.path.expanduser(raw))
                path = Path(expanded)
                if not path.is_absolute():
                    path = ROOT_DIR / path
                path = path.resolve()
                if path.exists() and not path.is_dir():
                    self.input_error = "该路径是一个文件，请输入文件夹路径"
                    return
                path.mkdir(parents=True, exist_ok=True)
            except (OSError, ValueError) as exc:
                self.input_error = f"目录不可用：{exc}"
                return
            self.download_dir = path
            self.mode = "browse"
            self.input_error = ""
            settings = load_settings(self.settings_path)
            settings["download_dir"] = str(path)
            try:
                save_settings(self.settings_path, settings)
                self._set_message(f"下载目录已设为：{path}", "ok")
            except OSError as exc:
                self._set_message(f"下载目录已设为：{path}（设置保存失败：{exc}）", "warn")

    def _key_browse(self, kind: str, data: str) -> str | None:
        if kind in ("q", "Q"):
            return "exit"
        if kind in ("t", "T"):
            self._cycle_theme()
            return None
        if kind in ("tab", "c-i", "right", "left"):
            self.focus = "tracks" if self.focus == "albums" else "albums"
            return None
        if kind in ("s-tab", "backtab"):
            self.focus = "tracks" if self.focus == "albums" else "albums"
            return None
        if kind == "?" or kind == "h":
            self.mode = "help"
            return None
        if kind in ("i", "I"):
            self.mode = "info"
            return None
        if kind == "u":
            self.mode = "updating"
            self.speed_bps = 0.0
            self.updater = BackgroundUpdate(self.client_factory, workers=self.update_workers)
            self.updater.start()
            return None
        if kind == "d":
            self.mode = "input"
            self.input_kind = "dir"
            self.input_target = ""
            self.input_text = str(self.download_dir)
            self.input_prefilled = True
            self.input_error = ""
            return None
        if kind == "/":
            self.mode = "input"
            self.input_kind = "search"
            self.input_target = self.focus
            self.input_text = self.album_filter if self.focus == "albums" else self.track_filter
            self.input_prefilled = False
            self.input_error = ""
            return None
        if kind == "escape":
            if self.focus == "tracks" and self.track_filter:
                self.track_filter = ""
                self.track_cursor = 0
                self.track_top = 0
                self.clamp()
                self._set_message("已清除曲目筛选", "info")
            elif self.focus == "albums" and self.album_filter:
                self.album_filter = ""
                self.album_cursor = 0
                self.track_filter = ""
                self.track_cursor = 0
                self.album_top = 0
                self.track_top = 0
                self.clamp()
                self._set_message("已清除专辑筛选", "info")
            elif self.track_filter:
                self.track_filter = ""
                self.track_cursor = 0
                self.clamp()
                self._set_message("已清除曲目筛选", "info")
            elif self.album_filter:
                self.album_filter = ""
                self.album_cursor = 0
                self.album_top = 0
                self.clamp()
                self._set_message("已清除专辑筛选", "info")
            return None
        if kind in ("up", "k"):
            self._move(-1)
            return None
        if kind in ("down", "j"):
            self._move(1)
            return None
        if kind == "pageup":
            self._move(-max(1, self.page_rows - 1))
            return None
        if kind == "pagedown":
            self._move(max(1, self.page_rows - 1))
            return None
        if kind == "home":
            self._move(-10 ** 6)
            return None
        if kind == "end":
            self._move(10 ** 6)
            return None
        if kind == " " or data == " ":
            self._toggle_current()
            return None
        if kind == "a" or kind == "A":
            self._toggle_scope_all()
            return None
        if kind == "c" or kind == "C":
            if self.selected:
                self.selected.clear()
                self._set_message("已清空全部已选歌曲", "info")
            else:
                self._set_message("当前没有已选歌曲", "info")
            return None
        if self._is_enter(kind, data):
            self._open_confirm()
            return None
        return None

    def _move(self, delta: int) -> None:
        if self.focus == "albums":
            albums = self.filtered_albums()
            if not albums:
                return
            old = self.album_cursor
            self.album_cursor = max(0, min(len(albums) - 1, self.album_cursor + delta))
            if self.album_cursor != old:
                self.track_cursor = 0
                self.track_top = 0
                self.track_filter = ""
        else:
            tracks = self.filtered_tracks()
            if not tracks:
                return
            self.track_cursor = max(0, min(len(tracks) - 1, self.track_cursor + delta))

    def _toggle_current(self) -> None:
        if self.focus == "albums":
            album = self.current_album()
            if album is None:
                return
            if not album.songs:
                self._set_message("这张专辑没有可下载的歌曲", "warn")
                return
            if all(song.cid in self.selected for song in album.songs):
                for song in album.songs:
                    self.selected.discard(song.cid)
                self._set_message(f"已取消整张专辑：{album.name}", "info")
            else:
                for song in album.songs:
                    self.selected.add(song.cid)
                self._set_message(f"已选择整张专辑：{album.name}（{len(album.songs)} 首）", "info")
        else:
            current = self._current_track()
            if current is None:
                return
            _, song = current
            if song.cid in self.selected:
                self.selected.discard(song.cid)
                self._set_message(f"已取消：{song.name}", "info")
            else:
                self.selected.add(song.cid)
                self._set_message(f"已选择：{song.name}", "info")

    def _toggle_scope_all(self) -> None:
        if self.focus == "albums":
            albums = self.filtered_albums()
            songs = [song for album in albums for song in album.songs]
            label = f"当前筛选的 {len(albums)} 张专辑" if self.album_filter.strip() else f"全部 {len(albums)} 张专辑"
        else:
            album = self.current_album()
            if album is None:
                return
            songs = list(album.songs)
            label = f"《{album.name}》"
        if not songs:
            self._set_message("当前范围没有可选择的歌曲", "warn")
            return
        if all(song.cid in self.selected for song in songs):
            for song in songs:
                self.selected.discard(song.cid)
            self._set_message(f"已取消选择 {label}（{len(songs)} 首）", "info")
        else:
            for song in songs:
                self.selected.add(song.cid)
            self._set_message(f"已全选 {label}（{len(songs)} 首）", "info")

    def _open_confirm(self) -> None:
        if not self.selected:
            self._set_message(
                "还没有选择歌曲：在曲目面板按 Space 勾选单曲，或在专辑面板按 Space 选择整张专辑",
                "warn",
            )
            return
        try:
            self.download_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._set_message(f"无法创建下载目录：{exc}", "error")
            return
        assert self.library is not None
        self.pending_tasks = plan_downloads(self.library, self.selected, self.download_dir)
        if not self.pending_tasks:
            self._set_message("已选编号在当前索引中找不到对应歌曲，已选列表可能已过期", "warn")
            return
        self.mode = "confirm"

    def _key_confirm(self, kind: str, data: str) -> None:
        if self._is_enter(kind, data):
            self._start_download()
        elif kind == "escape":
            self.mode = "browse"
            self.pending_tasks = []
            self._set_message("已取消下载", "info")

    def _start_download(self) -> None:
        tasks = self.pending_tasks
        if not tasks:
            self.mode = "browse"
            return
        try:
            client = self.client_factory()
            manager = DownloadManager(tasks, client, workers=self.jobs)
        except Exception as exc:
            self.mode = "browse"
            self.pending_tasks = []
            self._set_message(f"启动下载失败：{exc}", "error")
            return
        self.manager = manager
        self.mode = "downloading"
        self.dl_cursor = 0
        self.dl_top = 0
        self.speed_bps = 0.0
        self._dl_last_time = time.monotonic()
        self._dl_last_bytes = 0
        self._set_message("", "info")

    def _request_cancel_download(self) -> None:
        if self.manager is not None and not self.manager.is_finished:
            self.manager.cancel()

    def _close_download_view(self) -> None:
        manager = self.manager
        if manager is None:
            self.mode = "browse"
            return
        manager.close()
        counts = manager.counts()
        summary = (
            f"下载结束：完成 {counts.get('done', 0)} · 跳过 {counts.get('skipped', 0)} · "
            f"失败 {counts.get('failed', 0)} · 取消 {counts.get('cancelled', 0)}"
        )
        level = "error" if counts.get("failed", 0) else ("warn" if counts.get("cancelled", 0) else "ok")
        self.manager = None
        self.pending_tasks = []
        self.mode = "browse"
        self._set_message(summary, level)

    def _key_downloading(self, kind: str, data: str) -> None:
        manager = self.manager
        if manager is None:
            self.mode = "browse"
            return
        if manager.is_finished:
            if self._is_enter(kind, data) or kind in ("escape", "q", "Q"):
                self._close_download_view()
            elif kind in ("up", "k"):
                self.dl_cursor = max(0, self.dl_cursor - 1)
            elif kind in ("down", "j"):
                self.dl_cursor = min(len(manager.tasks) - 1, self.dl_cursor + 1)
            elif kind == "pageup":
                self.dl_cursor = max(0, self.dl_cursor - max(1, self.dl_page_rows - 1))
            elif kind == "pagedown":
                self.dl_cursor = min(len(manager.tasks) - 1, self.dl_cursor + max(1, self.dl_page_rows - 1))
            elif kind == "home":
                self.dl_cursor = 0
            elif kind == "end":
                self.dl_cursor = max(0, len(manager.tasks) - 1)
            return
        if kind == "escape":
            self._request_cancel_download()
            return
        if kind in ("up", "k"):
            self.dl_cursor = max(0, self.dl_cursor - 1)
        elif kind in ("down", "j"):
            self.dl_cursor = min(len(manager.tasks) - 1, self.dl_cursor + 1)
        elif kind == "pageup":
            self.dl_cursor = max(0, self.dl_cursor - max(1, self.dl_page_rows - 1))
        elif kind == "pagedown":
            self.dl_cursor = min(len(manager.tasks) - 1, self.dl_cursor + max(1, self.dl_page_rows - 1))
        elif kind == "home":
            self.dl_cursor = 0
        elif kind == "end":
            self.dl_cursor = max(0, len(manager.tasks) - 1)

    # ---- lifecycle ---------------------------------------------------------

    def shutdown(self) -> None:
        if self.manager is not None:
            self.manager.cancel()
            self.manager.close()
            self.manager = None
        if self.updater is not None:
            self.updater.cancel_event.set()
            self.updater.join(timeout=5.0)
            self.updater = None


# ---------------------------------------------------------------------------
# TUI rendering
# ---------------------------------------------------------------------------


STATUS_STYLE_BY_LEVEL = {
    "info": "status",
    "ok": "status.ok",
    "warn": "status.warn",
    "error": "status.error",
}

DL_STATUS_ZH = {
    "pending": "等待",
    "resolving": "解析",
    "retrying": "重试",
    "downloading": "下载",
    "done": "完成",
    "skipped": "跳过",
    "failed": "失败",
    "cancelled": "取消",
}

DL_STATUS_STYLE = {
    "pending": "dl.pending",
    "resolving": "dl.downloading",
    "retrying": "dl.cancelled",
    "downloading": "dl.downloading",
    "done": "dl.done",
    "skipped": "dl.skipped",
    "failed": "dl.failed",
    "cancelled": "dl.cancelled",
}


def _ensure_visible(cursor: int, top: int, count: int, height: int) -> int:
    if count <= 0 or height <= 0:
        return 0
    top = max(0, min(top, max(0, count - height)))
    cursor = max(0, min(cursor, count - 1))
    if cursor < top:
        top = cursor
    elif cursor >= top + height:
        top = cursor - height + 1
    return max(0, min(top, max(0, count - height)))


def _header_rows(ui: CollectorUI, width: int, suffix: str = "") -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    library = ui.library
    left = f"  ▸ {APP_NAME}"
    if library is not None:
        stats = f"{len(library.albums)} 专辑 / {library.song_count} 曲目"
        right = f" {stats} "
        meta_left = f" 元数据更新于 {format_local_time(library.updated_at)}  ·  仅按 u 手动更新"
    else:
        right = " 尚无索引 "
        meta_left = " 尚未建立元数据索引  ·  按 u 手动拉取官网目录（联网）"
    if suffix:
        left = f"  ▸ {APP_NAME}  ·  {suffix}"

    row0 = LineBuilder(width, "banner")
    right_fit = fit_prefix(right, max(0, width - 4))
    left_fit = fit_prefix(left, max(0, width - display_width(right_fit)))
    gap = max(0, width - display_width(left_fit) - display_width(right_fit))
    row0.add("banner", left_fit)
    row0.add("banner", " " * gap)
    row0.add("banner.right", right_fit)
    row0.fill("banner")

    row1 = LineBuilder(width, "meta")
    row1.add("meta", fit_prefix(meta_left, max(0, width)))
    row1.fill("meta")
    return row0.fragments(), row1.fragments()


def _footer_rows(
    ui: CollectorUI,
    width: int,
    height: int,
    status_fragments: list[tuple[str, str]],
    help_line1: str,
    help_line2: str,
) -> list[list[tuple[str, str]]]:
    """返回 index H-4..H-1 的四行（status, help1, help2, bottom）。"""
    help1 = LineBuilder(width, "help")
    help1.add("help", help_line1)
    help1.fill("help")
    help2 = LineBuilder(width, "help")
    help2.add("help", help_line2)
    help2.fill("help")
    bottom = LineBuilder(width, "base").fill("base").fragments()
    return [status_fragments, help1.fragments(), help2.fragments(), bottom]


def _status_line(
    ui: CollectorUI, width: int, left_fragments: list[tuple[str, str]] | None = None
) -> list[tuple[str, str]]:
    b = LineBuilder(width, "status")
    if left_fragments is not None:
        for style, text in left_fragments:
            b.add(style, text)
    else:
        selected = ui.selected_song_count()
        b.add("status.accent", f" 已选 {selected} 首")
        if selected:
            b.add("status.muted", f" · {ui.selected_album_count()} 张专辑")
        if ui.message:
            b.add("status.muted", "  │  ")
            b.add(STATUS_STYLE_BY_LEVEL.get(ui.message_level, "status"), ui.message)
        else:
            b.add("status.muted", "  │  选择曲目后按 Enter 下载；d 可更改保存目录")
    b.fill("status")
    return b.fragments()


def _build_pane(
    width: int,
    top_title: str,
    rows: list[tuple[str, str]],
    border_style: str,
    title_style: str,
    inner_h: int,
) -> list[list[tuple[str, str]]]:
    """rows: [(text, style)]，长度自动裁剪/补齐到 inner_h；返回 width 宽度的框行。"""
    inner_w = width - 2
    out: list[list[tuple[str, str]]] = []
    # top border
    b = LineBuilder(width, "base")
    b.add(border_style, "╭")
    content = f"─ {top_title} " if top_title else "─" * inner_w
    if display_width(content) > inner_w:
        content = fit_prefix(content, inner_w)
    b.add(title_style, content)
    used = display_width(content)
    if used < inner_w:
        b.add(border_style, "─" * (inner_w - used))
    elif used > inner_w:
        b.used = 0
        b.parts = []
        b.add(border_style, "╭")
        b.add(title_style, fit_prefix(content, inner_w))
    b.add(border_style, "╮")
    b.fill("base")
    out.append(b.fragments())

    for i in range(inner_h):
        text, style = rows[i] if i < len(rows) else ("", "base")
        rb = LineBuilder(width, "base")
        rb.add(border_style, "│")
        rb.add(style, pad_display(text, inner_w))
        rb.add(border_style, "│")
        rb.fill("base")
        out.append(rb.fragments())

    bb = LineBuilder(width, "base")
    bb.add(border_style, "╰")
    bb.add(border_style, "─" * inner_w)
    bb.add(border_style, "╯")
    bb.fill("base")
    out.append(bb.fragments())
    return out


def _hint_rows(hints: Sequence[str], inner_w: int, inner_h: int, style: str = "row.dim") -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    start = max(0, (inner_h - len(hints)) // 2)
    for i in range(inner_h):
        offset = i - start
        if 0 <= offset < len(hints):
            text = hints[offset]
            if text:
                text = pad_display(text, inner_w, "center")
            rows.append((text, style))
        else:
            rows.append(("", "base"))
    return rows


def _render_browse_base(ui: CollectorUI, width: int, height: int) -> list[list[tuple[str, str]]]:
    h0, h1 = _header_rows(ui, width)
    blank = LineBuilder(width, "base").fill("base").fragments()
    rows: list[list[tuple[str, str]]] = [h0, h1, blank]

    spacer_index = height - 5
    body_h = spacer_index - 3  # number of lines including top/bottom border
    inner_h = body_h - 2
    ui.page_rows = max(1, inner_h)

    gap = 1
    left_w = max(30, min(46, int(width * 0.36)))
    right_w = width - left_w - gap
    if right_w < 36:
        right_w = max(30, min(36, width - gap - 24))
        left_w = width - gap - right_w
    left_inner = left_w - 2
    right_inner = right_w - 2

    library = ui.library
    albums = ui.filtered_albums()
    album = ui.current_album()
    ui.clamp()
    # 保险：clamp 后重新取，游标不会越界
    albums = ui.filtered_albums()
    album = ui.current_album()

    # -------------------- 专辑面板 --------------------
    if library is None:
        left_title = "专辑"
        left_rows = _hint_rows(ALBUM_HINT_EMPTY, left_inner, inner_h)
    elif not albums:
        left_title = f"专辑 0/{len(library.albums)} · 筛选"
        left_rows = _hint_rows(
            ["没有匹配的专辑", "", "按 / 修改关键词", "或按 Esc 清除筛选"], left_inner, inner_h
        )
    else:
        top = _ensure_visible(ui.album_cursor, ui.album_top, len(albums), inner_h)
        ui.album_top = top
        if ui.album_filter.strip():
            left_title = f"专辑 {len(albums)}/{len(library.albums)} · 筛选"
        else:
            left_title = f"专辑 ({len(albums)})"
        left_rows = []
        for row_index in range(inner_h):
            idx = top + row_index
            if idx >= len(albums):
                left_rows.append(("", "base"))
                continue
            item = albums[idx]
            mark = ui.album_mark(item)
            count_text = f"{len(item.songs)} 首"
            count_w = display_width(count_text)
            name_avail = max(4, left_inner - 5 - count_w - 2)
            left = f" {mark} {fit_prefix(item.name, name_avail)}"
            text = pad_display(left, left_inner - count_w - 2) + " " + count_text + " "
            if idx == ui.album_cursor:
                if mark == "[x]":
                    style = "cursor.selected"
                elif mark == "[~]":
                    style = "cursor.partial"
                else:
                    style = "cursor"
            else:
                if mark == "[x]":
                    style = "row.selected"
                elif mark == "[~]":
                    style = "row.partial"
                else:
                    style = "row"
            left_rows.append((text, style))

    # -------------------- 曲目面板 --------------------
    tracks = ui.filtered_tracks()
    if library is None:
        right_title = "曲目"
        right_rows = _hint_rows(["建立索引后在此浏览曲目"], right_inner, inner_h)
    elif album is None:
        right_title = "曲目"
        right_rows = _hint_rows(["← 请在左侧选择一张专辑"], right_inner, inner_h)
    else:
        if ui.track_filter.strip():
            right_title = f"曲目 · {album.name} ({len(tracks)}/{len(album.songs)})"
        else:
            right_title = f"曲目 · {album.name} ({len(tracks)})"
        if not tracks:
            hints = (
                ["没有匹配的曲目", "", "按 / 修改关键词", "或按 Esc 清除筛选"]
                if ui.track_filter.strip()
                else ["这张专辑没有可浏览的曲目"]
            )
            right_rows = _hint_rows(hints, right_inner, inner_h)
        else:
            top = _ensure_visible(ui.track_cursor, ui.track_top, len(tracks), inner_h)
            ui.track_top = top
            right_rows = []
            for row_index in range(inner_h):
                idx = top + row_index
                if idx >= len(tracks):
                    right_rows.append(("", "base"))
                    continue
                orig_index, song = tracks[idx]
                mark = "[x]" if song.cid in ui.selected else "[ ]"
                fixed = 9  # 1 space + 3 mark + 1 space + 2 digits + 2 spaces
                name_avail = max(4, right_inner - fixed)
                text = f" {mark} {orig_index:02d}  {pad_display(fit_prefix(song.name, name_avail), name_avail)}"
                if idx == ui.track_cursor:
                    style = "cursor.selected" if mark == "[x]" else "cursor"
                else:
                    style = "row.selected" if mark == "[x]" else "row"
                right_rows.append((text, style))

    left_box = _build_pane(
        left_w,
        left_title,
        left_rows,
        "border.focus" if ui.focus == "albums" else "border",
        "title.focus" if ui.focus == "albums" else "title",
        inner_h,
    )
    right_box = _build_pane(
        right_w,
        right_title,
        right_rows,
        "border.focus" if ui.focus == "tracks" else "border",
        "title.focus" if ui.focus == "tracks" else "title",
        inner_h,
    )
    gap_frag = [("base", " " * gap)]
    for i in range(body_h):
        rows.append(left_box[i] + gap_frag + right_box[i])

    rows.append(blank)  # spacer at height-5
    rows.append(_status_line(ui, width))
    help1 = " ↑↓/jk 移动  Tab 切换  Space 勾选  a 全选  / 搜索  Esc 清除筛选  ? 帮助"
    help2 = " c 清空已选  d 目录  t 切换主题  i 信息  Enter 下载  u 更新  q 退出"
    rows.extend(_footer_rows(ui, width, height, rows[-1], help1, help2)[1:])
    return rows


def _render_too_small(width: int, height: int) -> list[list[tuple[str, str]]]:
    lines = [
        "",
        "  终端窗口太小，无法绘制 MSR Audio Collector",
        "",
        f"  当前尺寸：{width} × {height}    至少需要：72 × 20",
        "",
        "  请放大窗口后继续（状态不会丢失）。",
    ]
    rows: list[list[tuple[str, str]]] = []
    for _ in range(max(0, height)):
        rows.append(LineBuilder(width, "base").fill("base").fragments())
    start = max(0, (height - len(lines)) // 2)
    for offset, text in enumerate(lines):
        y = start + offset
        if 0 <= y < height:
            b = LineBuilder(width, "base")
            b.add("row", pad_display(text, width, "center"))
            b.fill("base")
            rows[y] = b.fragments()
    return rows


# ---- modal helpers ---------------------------------------------------------


def _modal_frame(title: str, width: int, content_rows: list[list[tuple[str, str]]]) -> list[list[tuple[str, str]]]:
    """content_rows 的每行必须恰好宽 width-2；返回 width 宽的带框模态行。"""
    inner_w = width - 2
    out: list[list[tuple[str, str]]] = []
    top = LineBuilder(width, "modal")
    top.add("modal.border", "╭")
    content = f"─ {title} " if title else "─" * inner_w
    content = fit_prefix(content, inner_w)
    top.add("modal.title", content)
    top.add("modal.border", "─" * max(0, inner_w - display_width(content)))
    top.add("modal.border", "╮")
    top.fill("modal")
    out.append(top.fragments())
    for row in content_rows:
        b = LineBuilder(width, "modal")
        b.add("modal.border", "│")
        for style, text in row:
            b.add(style, text)
        b.add("modal", " " * max(0, inner_w - sum(display_width(t) for _, t in row)))
        b.add("modal.border", "│")
        b.fill("modal")
        out.append(b.fragments())
    bottom = LineBuilder(width, "modal")
    bottom.add("modal.border", "╰")
    bottom.add("modal.border", "─" * inner_w)
    bottom.add("modal.border", "╯")
    bottom.fill("modal")
    out.append(bottom.fragments())
    return out


def _modal_plain_rows(lines: Sequence[str], inner_w: int, style: str = "modal") -> list[list[tuple[str, str]]]:
    rows: list[list[tuple[str, str]]] = []
    for line in lines:
        b = LineBuilder(inner_w, style)
        b.add(style, line)
        b.fill("modal")
        rows.append(b.fragments())
    return rows


def _render_input_overlay(ui: CollectorUI, width: int, height: int) -> tuple[list[list[tuple[str, str]]], int, int, int]:
    if ui.input_kind == "dir":
        title = "设置下载目录"
        hint = "输入绝对路径或相对路径（相对路径以脚本目录为基准）；目录不存在会自动创建"
        footer = "Enter 确认  ·  Esc 取消  ·  Ctrl+U 清空  ·  支持粘贴路径"
    elif ui.input_target == "tracks":
        title = "筛选当前专辑的曲目"
        hint = "按曲名 / 艺人筛选；空格分隔多个关键词（同时满足）；留空清除筛选"
        footer = "Enter 确认  ·  Esc 取消  ·  Ctrl+U 清空"
    else:
        title = "筛选专辑"
        hint = "匹配专辑名 / 艺人 / 曲名；空格分隔多个关键词（同时满足）；留空清除筛选"
        footer = "Enter 确认  ·  Esc 取消  ·  Ctrl+U 清空"
    mw = max(48, min(width - 4, 86))
    inner_w = mw - 2
    rows: list[list[tuple[str, str]]] = []
    # hint
    b = LineBuilder(inner_w, "modal")
    b.add("modal.dim", " " + hint)
    b.fill("modal")
    rows.append(b.fragments())
    # blank
    rows.append(LineBuilder(inner_w, "modal").fill("modal").fragments())
    # input line
    b = LineBuilder(inner_w, "modal")
    b.add("modal.prompt", " › ")
    available = max(4, inner_w - 4 - 1)
    text = ui.input_text
    tail = fit_suffix(text, available)
    b.add("modal", tail)
    b.add("modal.cursor", "▌")
    b.fill("modal")
    rows.append(b.fragments())
    # error or footer
    b = LineBuilder(inner_w, "modal")
    if ui.input_error:
        b.add("modal.error", " ✗ " + ui.input_error)
    else:
        b.add("modal.dim", " " + footer)
    b.fill("modal")
    rows.append(b.fragments())
    overlay = _modal_frame(title, mw, rows)
    top = max(0, (height - len(overlay)) // 2)
    left = max(0, (width - mw) // 2)
    return overlay, top, left, mw


def _render_confirm_overlay(
    ui: CollectorUI, width: int, height: int
) -> tuple[list[list[tuple[str, str]]], int, int, int]:
    tasks = ui.pending_tasks
    album_count = len({task.album_cid for task in tasks})
    mw = max(48, min(width - 4, 88))
    inner_w = mw - 2
    content: list[list[tuple[str, str]]] = []
    lines: list[tuple[str, str]] = [
        ("modal", f" 即将下载 {len(tasks)} 首歌曲，来自 {album_count} 张专辑"),
        ("modal", " 保存到：" + middle_ellipsis(str(ui.download_dir), max(10, inner_w - 11))),
        ("modal.dim", " 已存在的完整 .wav 会跳过；未完成的 .part 断点会自动续传"),
        ("modal.dim", " 音频地址在开始下载时向官网实时解析（签名地址会轮换，不能缓存）"),
        ("modal", ""),
        ("modal.accent", " Enter 开始下载        Esc 取消"),
    ]
    for style, text in lines:
        b = LineBuilder(inner_w, "modal")
        b.add(style, text)
        b.fill("modal")
        content.append(b.fragments())
    overlay = _modal_frame("确认下载", mw, content)
    top = max(0, (height - len(overlay)) // 2)
    left = max(0, (width - mw) // 2)
    return overlay, top, left, mw


def _render_help_overlay(
    width: int, height: int
) -> tuple[list[list[tuple[str, str]]], int, int, int]:
    mw = max(60, min(width - 4, 104))
    inner_w = mw - 2
    max_inner = max(1, height - 4)
    lines = list(HELP_LINES)
    # 宽度不足时由 fit_prefix 自动加省略号；高度不足时截断（终端最小 72x20 下不会发生）
    content: list[list[tuple[str, str]]] = []
    # 高亮标题行：以非空格开头且无缩进的行
    for line in lines[:max_inner]:
        b = LineBuilder(inner_w, "modal")
        if line and not line.startswith(" "):
            b.add("modal.title", " " + line)
        else:
            b.add("modal", line)
        b.fill("modal")
        content.append(b.fragments())
    overlay = _modal_frame("操作帮助", mw, content)
    top = max(0, (height - len(overlay)) // 2)
    left = max(0, (width - mw) // 2)
    return overlay, top, left, mw


def _render_info_overlay(
    width: int, height: int
) -> tuple[list[list[tuple[str, str]]], int, int, int]:
    """项目信息：sub-zero ASCII 字标 + 英文名称字标 + 主题色底版本徽标。"""
    mw = max(60, min(width - 4, 88))
    inner_w = mw - 2
    content: list[list[tuple[str, str]]] = []

    def add_blank() -> None:
        content.append(LineBuilder(inner_w, "modal").fill("modal").fragments())

    def add_centered(segments: list[tuple[str, str]]) -> None:
        used = sum(display_width(text) for _, text in segments)
        b = LineBuilder(inner_w, "modal")
        b.add("modal", " " * max(0, (inner_w - used) // 2))
        for style, text in segments:
            b.add(style, text)
        b.fill("modal")
        content.append(b.fragments())

    art_w = max(display_width(line) for line in INFO_ART)
    version = f"v{APP_VERSION}"
    mark_w = max(
        max(display_width(line) for line in INFO_WORDMARK),
        display_width(version) + 2,
    )
    gap = 3
    logo_left = max(0, (inner_w - (art_w + gap + mark_w)) // 2)
    for index, line in enumerate(INFO_ART):
        b = LineBuilder(inner_w, "modal")
        b.add("modal", " " * logo_left)
        b.add("modal.title", line)
        b.add("modal", " " * (art_w - display_width(line) + gap))
        if index == 1:
            b.add("modal.title", INFO_WORDMARK[0])
        elif index == 2:
            b.add("modal", INFO_WORDMARK[1])
        elif index == 3:
            # 终端无法改变字号；用主题主色填充版本徽标的背景，反色粗体文字形成视觉层级。
            b.add("modal.badge", f" {version} ")
        b.fill("modal")
        content.append(b.fragments())

    add_blank()
    add_centered([("modal", INFO_TAGLINE)])
    add_centered([("modal.dim", "作者："), ("modal.title", INFO_AUTHOR)])
    add_blank()
    for item in INFO_DISCLAIMER:
        if isinstance(item, str):
            add_centered([("modal.dim", item)])
            continue
        label, text = item
        segments: list[tuple[str, str]] = []
        if label:
            segments.append(("modal.title", label))
        if text:
            segments.append(("modal.dim", text))
        add_centered(segments)
    add_blank()
    add_centered([("modal.dim", "按 Esc / Enter / i 返回")])

    overlay = _modal_frame(f"关于 · {APP_NAME}", mw, content)
    top = max(0, (height - len(overlay)) // 2)
    left = max(0, (width - mw) // 2)
    return overlay, top, left, mw


def _render_update_overlay(
    ui: CollectorUI, width: int, height: int
) -> tuple[list[list[tuple[str, str]]], int, int, int]:
    updater = ui.updater
    mw = max(50, min(width - 4, 76))
    inner_w = mw - 2
    cancelling = updater is not None and updater.cancel_event.is_set()
    done, total = (updater.progress if updater is not None else [0, 0])
    content: list[list[tuple[str, str]]] = []
    b = LineBuilder(inner_w, "modal")
    b.add("modal.dim", " 正在申请取消更新，等待当前请求结束…" if cancelling else " 正在从官网拉取元数据索引…")
    b.fill("modal")
    content.append(b.fragments())
    content.append(LineBuilder(inner_w, "modal").fill("modal").fragments())
    # progress bar
    b = LineBuilder(inner_w, "modal")
    b.add("modal", " ")
    bar_w = max(12, min(36, inner_w - 26))
    fraction = (done / total) if total > 0 else 0.0
    filled = int(round(bar_w * max(0.0, min(1.0, fraction))))
    b.add("modal.accent", "█" * filled)
    b.add("modal.dim", "░" * (bar_w - filled))
    if total > 0:
        b.add("modal", f"  {done}/{total} 张专辑详情")
    else:
        b.add("modal", "  正在获取专辑与曲目列表…")
    b.fill("modal")
    content.append(b.fragments())
    content.append(LineBuilder(inner_w, "modal").fill("modal").fragments())
    for line in (
        " 将刷新专辑、曲目顺序、艺人、简介与封面地址；不改动已下载的音频文件。",
        " 成功写入 data/index.json 前，当前索引保持不变；不会自动更新索引。",
    ):
        b = LineBuilder(inner_w, "modal")
        b.add("modal.dim", line)
        b.fill("modal")
        content.append(b.fragments())
    b = LineBuilder(inner_w, "modal")
    b.add("modal.accent", " 请稍候…" if cancelling else " Esc 取消更新")
    b.fill("modal")
    content.append(b.fragments())
    overlay = _modal_frame("更新元数据索引", mw, content)
    top = max(0, (height - len(overlay)) // 2)
    left = max(0, (width - mw) // 2)
    return overlay, top, left, mw


# ---- download view ---------------------------------------------------------


def _task_row_text(task: DownloadTask, inner_w: int) -> tuple[str, str]:
    """返回 (padded_text, style)。"""
    status = task.status
    zh = DL_STATUS_ZH.get(status, status)
    label = f"[{zh}]"
    style = DL_STATUS_STYLE.get(status, "row")
    name = f"{task.track_number:02d} - {task.song_name}"
    if status == "failed":
        detail = f"  ✗ {task.error or '未知错误'}"
        avail = max(8, inner_w - 8)
        text = " " + label + " " + fit_prefix(name, avail) + detail
        return pad_display(text, inner_w), style
    if status == "skipped":
        info = f"已存在 · {format_bytes(task.done_bytes)}"
    elif status == "done":
        info = format_bytes(task.total_bytes or task.done_bytes)
    elif status in ("downloading", "retrying"):
        pct = int(task.done_bytes * 100 / task.total_bytes) if task.total_bytes > 0 else 0
        pct = max(0, min(100, pct))
        if task.total_bytes > 0:
            info = f"{pct:3d}%  {format_bytes(task.done_bytes)} / {format_bytes(task.total_bytes)}"
        else:
            info = f"{pct:3d}%  {format_bytes(task.done_bytes)}"
    elif status == "cancelled":
        info = f"已取消 · {format_bytes(task.done_bytes)}" if task.done_bytes else "已取消"
    elif status == "resolving":
        info = "解析下载地址…"
    else:
        info = ""
    info_fit = fit_prefix(info, max(0, inner_w - 16)) if info else ""
    info_w = display_width(info_fit)
    if info_w:
        name_avail = max(6, inner_w - 8 - info_w - 1)
        left = " " + label + " " + fit_prefix(name, name_avail)
        text = pad_display(left, inner_w - info_w - 1) + " " + info_fit
    else:
        text = pad_display(" " + label + " " + name, inner_w)
    return text, style


def _render_download_screen(ui: CollectorUI, width: int, height: int) -> list[list[tuple[str, str]]]:
    manager = ui.manager
    if manager is None:
        return _render_browse_base(ui, width, height)
    tasks = manager.tasks
    counts = manager.counts()
    finished = manager.is_finished
    cancelling = manager.cancel_event.is_set() and not finished
    h0, h1 = _header_rows(ui, width, suffix="下载")
    blank = LineBuilder(width, "base").fill("base").fragments()
    rows: list[list[tuple[str, str]]] = [h0, h1, blank]

    # 框：top=3，bottom=height-5，中间为内容
    box_h = (height - 5) - 3
    inner_h = box_h - 2
    inner_w = width - 2
    content: list[list[tuple[str, str]]] = []

    # row 0: overall bar + percent + speed
    b = LineBuilder(inner_w, "base")
    b.add("row", " ")
    bar_w = max(12, min(36, inner_w - 32))
    fraction = manager.progress_fraction()
    filled = int(round(bar_w * max(0.0, min(1.0, fraction))))
    b.add("bar.done.ok" if finished else "bar.done", "█" * filled)
    b.add("bar.empty", "░" * (bar_w - filled))
    b.add("row", f" {fraction * 100:5.1f}%")
    active = any(task.status in ("pending", "resolving", "retrying", "downloading") for task in tasks)
    if not finished and active and ui.speed_bps > 0:
        b.add("status.accent", "   " + format_speed(ui.speed_bps))
    elif finished:
        b.add("status.ok" if not counts.get("failed") else "status.error", "   已结束" if not counts.get("failed") else "   有失败项")
    elif cancelling:
        b.add("status.warn", "   正在取消…")
    b.fill("base")
    content.append(b.fragments())

    # row 1: bytes + counts
    b = LineBuilder(inner_w, "base")
    done_bytes = manager.done_bytes()
    total_known = manager.known_total_bytes()
    if total_known > 0:
        b.add("row.dim", f"  {format_bytes(done_bytes)} / {format_bytes(total_known)}")
    else:
        b.add("row.dim", f"  {format_bytes(done_bytes)}")
    count_parts = []
    for key, label in (
        ("done", "完成"),
        ("downloading", "下载中"),
        ("pending", "等待"),
        ("skipped", "跳过"),
        ("failed", "失败"),
        ("cancelled", "取消"),
    ):
        value = counts.get(key, 0)
        if key == "downloading":
            value += counts.get("resolving", 0) + counts.get("retrying", 0)
        if value or key in ("done", "failed"):
            count_parts.append(f"{label} {value}")
    if count_parts:
        b.add("row", "  ·  " + "  ".join(count_parts))
    b.fill("base")
    content.append(b.fragments())

    # divider
    b = LineBuilder(inner_w, "base")
    b.add("divider", "─" * inner_w)
    b.fill("base")
    content.append(b.fragments())

    region_h = max(0, inner_h - 3)
    ui.dl_page_rows = max(1, region_h)
    ui.dl_cursor = max(0, min(ui.dl_cursor, len(tasks) - 1)) if tasks else 0
    top = _ensure_visible(ui.dl_cursor, ui.dl_top, len(tasks), region_h)
    ui.dl_top = top
    for row_index in range(region_h):
        idx = top + row_index
        if idx >= len(tasks):
            content.append(LineBuilder(inner_w, "base").fill("base").fragments())
            continue
        task = tasks[idx]
        text, style = _task_row_text(task, inner_w)
        if idx == ui.dl_cursor:
            style = "cursor"
        b = LineBuilder(inner_w, "base")
        b.add(style, text)
        b.fill("base")
        content.append(b.fragments())
    # 防御：保证内容行数恰好 inner_h
    while len(content) < inner_h:
        content.append(LineBuilder(inner_w, "base").fill("base").fragments())
    content = content[:inner_h]

    title = "下载结果" if finished else ("正在取消…" if cancelling else "下载任务")
    title += f" · 共 {len(tasks)} 首"
    box = _build_pane_fragments(width, title, content, "border.focus", "title.focus")
    rows.extend(box)
    rows.append(blank)

    # status row
    chosen = tasks[ui.dl_cursor] if tasks and 0 <= ui.dl_cursor < len(tasks) else None
    sb = LineBuilder(width, "status")
    if chosen is not None and chosen.status == "failed":
        sb.add("status.error", f" 失败：{chosen.album_name} / {chosen.track_number:02d} - {chosen.song_name} — {chosen.error}")
    elif finished:
        summary = (
            f" 完成 {counts.get('done', 0)} · 跳过 {counts.get('skipped', 0)} · "
            f"失败 {counts.get('failed', 0)} · 取消 {counts.get('cancelled', 0)}"
        )
        style = "status.error" if counts.get("failed") else ("status.warn" if counts.get("cancelled") else "status.ok")
        sb.add(style, summary)
        sb.add("status.muted", "  │  " + middle_ellipsis(str(ui.download_dir), max(10, width - display_width(summary) - 6)))
    elif cancelling:
        sb.add("status.warn", " 正在取消下载：已完成的文件保留，未完成的 .part 断点会在下次自动续传…")
    else:
        sb.add("status.accent", " 正在下载…")
        sb.add("status.muted", "  Esc 取消并保留断点 · ↑↓/PgUp/PgDn 查看任务")
    sb.fill("status")
    status_row = sb.fragments()

    if finished:
        help1 = " ↑↓/jk 查看任务   PgUp/PgDn 翻页   Home/End 首尾"
        help2 = " Enter 或 Esc 返回歌曲列表；失败任务可再次选择后重试（同目录 .part 自动续传）"
    elif cancelling:
        help1 = " 正在等待下载线程安全退出…"
        help2 = " 已下载的部分保留在 .part 文件中，下次下载同一曲目自动续传"
    else:
        help1 = " ↑↓/jk 查看任务   PgUp/PgDn 翻页   Esc 取消下载（保留 .part 断点）"
        help2 = " 下载完成后可在此查看结果，再按 Enter 返回歌曲列表"
    rows.extend(_footer_rows(ui, width, height, status_row, help1, help2))
    return rows


def _build_pane_fragments(
    width: int,
    title: str,
    content_rows: list[list[tuple[str, str]]],
    border_style: str,
    title_style: str,
) -> list[list[tuple[str, str]]]:
    """类似 _build_pane，但内容行已是等宽 fragments。"""
    inner_w = width - 2
    out: list[list[tuple[str, str]]] = []
    top = LineBuilder(width, "base")
    top.add(border_style, "╭")
    text = f"─ {title} " if title else "─" * inner_w
    text = fit_prefix(text, inner_w)
    top.add(title_style, text)
    top.add(border_style, "─" * max(0, inner_w - display_width(text)))
    top.add(border_style, "╮")
    top.fill("base")
    out.append(top.fragments())
    for content in content_rows:
        b = LineBuilder(width, "base")
        b.add(border_style, "│")
        for style, piece in content:
            b.add(style, piece)
        b.add("base", " " * max(0, inner_w - sum(display_width(piece) for _, piece in content)))
        b.add(border_style, "│")
        b.fill("base")
        out.append(b.fragments())
    bottom = LineBuilder(width, "base")
    bottom.add(border_style, "╰")
    bottom.add(border_style, "─" * inner_w)
    bottom.add(border_style, "╯")
    bottom.fill("base")
    out.append(bottom.fragments())
    return out


def render_screen(ui: CollectorUI, width: int, height: int) -> list[list[tuple[str, str]]]:
    """渲染完整屏幕：返回 height 行，每行 fragments 合计宽度为 width。"""
    ui.poll()
    width = max(1, int(width))
    height = max(1, int(height))
    if width < 72 or height < 20:
        return _render_too_small(width, height)
    if ui.mode == "downloading" and ui.manager is not None:
        return _render_download_screen(ui, width, height)
    screen = _render_browse_base(ui, width, height)
    if ui.mode == "input":
        overlay, top, left, mw = _render_input_overlay(ui, width, height)
        _overlay_on_screen(screen, overlay, top, left, width)
    elif ui.mode == "confirm":
        overlay, top, left, mw = _render_confirm_overlay(ui, width, height)
        _overlay_on_screen(screen, overlay, top, left, width)
    elif ui.mode == "help":
        overlay, top, left, mw = _render_help_overlay(width, height)
        _overlay_on_screen(screen, overlay, top, left, width)
    elif ui.mode == "info":
        overlay, top, left, mw = _render_info_overlay(width, height)
        _overlay_on_screen(screen, overlay, top, left, width)
    elif ui.mode == "updating":
        overlay, top, left, mw = _render_update_overlay(ui, width, height)
        _overlay_on_screen(screen, overlay, top, left, width)
    return screen


def screen_plain_text(rows: Sequence[Sequence[tuple[str, str]]]) -> str:
    """调试/测试用：把 fragments 屏幕转成纯文本。"""
    return "\n".join("".join(text for _, text in row) for row in rows)


# ---------------------------------------------------------------------------
# prompt_toolkit application
# ---------------------------------------------------------------------------


# 主题只换「氛围色」；成功 / 警告 / 失败 / 已勾选等状态色保持固定，避免语义混淆。
# blue 是初版配色，所有 token 与最初逐条写死的颜色完全一致。
_THEME_TOKENS: dict[str, dict[str, str]] = {
    "blue": {
        "bg": "#0b1220",
        "fg": "#d7e0ee",
        "accent": "#38bdf8",
        "on_accent": "#082f49",
        "banner_bg": "#0ea5e9",
        "banner_right": "#075985",
        "accent_light": "#7dd3fc",
        "title": "#7b90ab",
        "meta": "#6b7f9b",
        "meta_right": "#52657f",
        "help": "#5f7691",
        "border": "#33475f",
        "divider": "#26364d",
        "dim": "#7c93ad",
        "modal_bg": "#162235",
        "modal_fg": "#e2e8f0",
        "status_bg": "#111d30",
        "status_fg": "#cbd5e1",
        "skipped": "#a3b3c7",
    },
    "red": {
        "bg": "#190b10",
        "fg": "#ffe4e6",
        "accent": "#f43f5e",
        "on_accent": "#23050c",
        "banner_bg": "#f43f5e",
        "banner_right": "#4c0519",
        "accent_light": "#fda4af",
        "title": "#d4a0aa",
        "meta": "#b88c98",
        "meta_right": "#906a76",
        "help": "#a17a86",
        "border": "#5b3340",
        "divider": "#3d252d",
        "dim": "#cfa6af",
        "modal_bg": "#2a151d",
        "modal_fg": "#ffe4e6",
        "status_bg": "#251219",
        "status_fg": "#fecdd3",
        "skipped": "#e0bdc5",
    },
    "pink": {
        "bg": "#1b0f1a",
        "fg": "#fce7f3",
        "accent": "#f472b6",
        "on_accent": "#3b0a21",
        "banner_bg": "#ec4899",
        "banner_right": "#500724",
        "accent_light": "#f9a8d4",
        "title": "#d3a0bd",
        "meta": "#b58ea8",
        "meta_right": "#906c83",
        "help": "#a4839b",
        "border": "#5b3049",
        "divider": "#3d2232",
        "dim": "#d0a5c0",
        "modal_bg": "#2b1727",
        "modal_fg": "#fdf2f8",
        "status_bg": "#261321",
        "status_fg": "#fbcfe8",
        "skipped": "#dfc0d4",
    },
    "orange": {
        "bg": "#1a120b",
        "fg": "#ffedd5",
        "accent": "#fb923c",
        "on_accent": "#431407",
        "banner_bg": "#f97316",
        "banner_right": "#7c2d12",
        "accent_light": "#fdba74",
        "title": "#d5a67e",
        "meta": "#b79678",
        "meta_right": "#94745a",
        "help": "#a6876e",
        "border": "#5b3922",
        "divider": "#3d281b",
        "dim": "#d4ae8c",
        "modal_bg": "#2b1c12",
        "modal_fg": "#fff7ed",
        "status_bg": "#261910",
        "status_fg": "#fed7aa",
        "skipped": "#e0c3a9",
    },
    "white": {
        "bg": "#0c1118",
        "fg": "#f1f5f9",
        "accent": "#e2e8f0",
        "on_accent": "#111827",
        "banner_bg": "#cbd5e1",
        "banner_right": "#334155",
        "accent_light": "#ffffff",
        "title": "#aebccd",
        "meta": "#94a3b8",
        "meta_right": "#76869b",
        "help": "#8696ab",
        "border": "#475569",
        "divider": "#293442",
        "dim": "#cbd5e1",
        "modal_bg": "#1b2533",
        "modal_fg": "#f8fafc",
        "status_bg": "#18222e",
        "status_fg": "#e2e8f0",
        "skipped": "#cbd5e1",
    },
    "green": {
        "bg": "#071917",
        "fg": "#d1fae5",
        "accent": "#34d399",
        "on_accent": "#042f22",
        "banner_bg": "#10b981",
        "banner_right": "#064e3b",
        "accent_light": "#6ee7b7",
        "title": "#86c9ae",
        "meta": "#6eaa94",
        "meta_right": "#558877",
        "help": "#64917f",
        "border": "#245747",
        "divider": "#183b31",
        "dim": "#89c2ad",
        "modal_bg": "#102b24",
        "modal_fg": "#ecfdf5",
        "status_bg": "#0c241d",
        "status_fg": "#a7f3d0",
        "skipped": "#a6cdbb",
    },
}


@lru_cache(maxsize=len(THEME_ORDER))
def _cached_prompt_style(key: str):
    from prompt_toolkit.styles import Style

    t = _THEME_TOKENS[key]
    return Style.from_dict(
        {
            "": f"bg:{t['bg']} {t['fg']}",
            "base": f"bg:{t['bg']} {t['fg']}",
            "banner": f"bg:{t['banner_bg']} {t['on_accent']} bold",
            "banner.right": f"bg:{t['banner_bg']} {t['banner_right']}",
            "meta": f"bg:{t['bg']} {t['meta']}",
            "meta.right": f"bg:{t['bg']} {t['meta_right']}",
            "border": f"bg:{t['bg']} {t['border']}",
            "border.focus": f"bg:{t['bg']} {t['accent']}",
            "title": f"bg:{t['bg']} {t['title']}",
            "title.focus": f"bg:{t['bg']} {t['accent_light']} bold",
            "row": f"bg:{t['bg']} {t['fg']}",
            "row.selected": f"bg:{t['bg']} #86efac",
            "row.partial": f"bg:{t['bg']} #fcd34d",
            "row.dim": f"bg:{t['bg']} {t['dim']}",
            "cursor": f"bg:{t['accent']} {t['on_accent']} bold",
            "cursor.selected": "bg:#22c55e #052e16 bold",
            "cursor.partial": "bg:#fbbf24 #451a03 bold",
            "status": f"bg:{t['status_bg']} {t['status_fg']}",
            "status.ok": f"bg:{t['status_bg']} #4ade80",
            "status.warn": f"bg:{t['status_bg']} #fbbf24",
            "status.error": f"bg:{t['status_bg']} #fb7185",
            "status.accent": f"bg:{t['status_bg']} {t['accent']} bold",
            "status.muted": f"bg:{t['status_bg']} {t['meta']}",
            "help": f"bg:{t['bg']} {t['help']}",
            "modal": f"bg:{t['modal_bg']} {t['modal_fg']}",
            "modal.border": f"bg:{t['modal_bg']} {t['accent']}",
            "modal.title": f"bg:{t['modal_bg']} {t['accent_light']} bold",
            "modal.badge": f"bg:{t['accent']} {t['on_accent']} bold",
            "modal.dim": f"bg:{t['modal_bg']} {t['dim']}",
            "modal.accent": f"bg:{t['modal_bg']} #4ade80 bold",
            "modal.error": f"bg:{t['modal_bg']} #fb7185",
            "modal.cursor": f"bg:{t['accent']} {t['on_accent']}",
            "modal.prompt": f"bg:{t['modal_bg']} {t['accent']} bold",
            "bar.done": f"bg:{t['bg']} {t['accent']}",
            "bar.done.ok": f"bg:{t['bg']} #4ade80",
            "bar.empty": f"bg:{t['bg']} {t['divider']}",
            "divider": f"bg:{t['bg']} {t['divider']}",
            "dl.pending": f"bg:{t['bg']} {t['dim']}",
            "dl.downloading": f"bg:{t['bg']} {t['accent_light']}",
            "dl.done": f"bg:{t['bg']} #4ade80",
            "dl.skipped": f"bg:{t['bg']} {t['skipped']}",
            "dl.failed": f"bg:{t['bg']} #fb7185",
            "dl.cancelled": f"bg:{t['bg']} #fbbf24",
        }
    )


def _make_prompt_style(theme: str = DEFAULT_THEME):
    return _cached_prompt_style(normalize_theme(theme) or DEFAULT_THEME)


def _ansi_foreground(hex_color: str) -> str:
    """把主题的 #rrggbb 颜色转成 24-bit ANSI 前景色。"""
    return _ansi_truecolor(hex_color, 38)


def _ansi_background(hex_color: str) -> str:
    """把主题的 #rrggbb 颜色转成 24-bit ANSI 背景色。"""
    return _ansi_truecolor(hex_color, 48)


def _ansi_truecolor(hex_color: str, layer: int) -> str:
    value = hex_color.lstrip("#")
    red, green, blue = (int(value[i:i + 2], 16) for i in (0, 2, 4))
    return f"\x1b[{layer};2;{red};{green};{blue}m"


def _startup_splash_rows(
    columns: int, rows: int, version: str = APP_VERSION
) -> list[tuple[str, str]]:
    """返回启动屏的 (主题样式, 已水平定位的文本)，不输出也不清屏。"""
    columns = max(1, int(columns))
    rows = max(1, int(rows))
    version = str(version)
    art_width = max(display_width(line) for line in INFO_ART)
    tagline_width = display_width(STARTUP_TAGLINE)
    compact_width = max(art_width, display_width(STARTUP_COMPACT_TAGLINE))
    lines: list[tuple[str, str]]
    if columns >= max(art_width, tagline_width) + 2 and rows >= len(INFO_ART) + 3:
        art = [
            ("accent", line + " " * (art_width - display_width(line)))
            for line in INFO_ART
        ]
        lines = art + [
            ("", ""),
            ("accent_light", STARTUP_TAGLINE),
            ("dim", fit_prefix(f"v{version}", columns)),
        ]
    elif columns >= compact_width + 2 and rows >= len(INFO_ART) + 3:
        art = [
            ("accent", line + " " * (compact_width - display_width(line)))
            for line in INFO_ART
        ]
        lines = art + [
            ("", ""),
            ("accent_light", STARTUP_COMPACT_TAGLINE),
            ("dim", fit_prefix(f"v{version}", columns)),
        ]
    else:
        # 极小终端也要保证内容完全落在视口内，不留下半截字画。
        lines = [("accent_light", fit_prefix(APP_NAME.upper(), columns))]
        if rows >= 2:
            lines.append(("dim", fit_prefix(f"v{version}", columns)))
    top = max(0, (rows - len(lines)) // 2)
    screen: list[tuple[str, str]] = [("", "") for _ in range(top)]
    for style, text in lines:
        gap = max(0, columns - display_width(text))
        screen.append((style, " " * (gap // 2) + text))
    screen.extend(("", "") for _ in range(rows - len(screen)))
    return screen


def render_startup_splash(
    columns: int, rows: int, version: str = APP_VERSION
) -> list[str]:
    """生成恰好 columns×rows 的纯文本启动屏（测试与终端预览共用）。"""
    columns = max(1, int(columns))
    rows = max(1, int(rows))
    screen = _startup_splash_rows(columns, rows, version)
    return [
        text + " " * max(0, columns - display_width(text))
        for _, text in screen
    ]


def _paint_startup_splash(
    theme: str = DEFAULT_THEME,
    *,
    stream: Any = None,
    terminal_size: tuple[int, int] | None = None,
) -> float | None:
    """在独立备用屏绘制居中的彩色启动画面，返回完成绘制的时间。"""
    target = stream if stream is not None else sys.stdout
    if terminal_size is None:
        try:
            size = os.get_terminal_size(target.fileno())
            columns, rows = size.columns, size.lines
        except (OSError, AttributeError, ValueError):
            columns, rows = 80, 24
    else:
        columns, rows = terminal_size
    key = normalize_theme(theme) or DEFAULT_THEME
    palette = _THEME_TOKENS[key]
    background = _ansi_background(palette["bg"])
    painted: list[str] = []
    for style, text in _startup_splash_rows(columns, rows):
        visible = text.rstrip()
        if not visible:
            painted.append("")
        else:
            prefix = "\x1b[1m" if style == "accent_light" else ""
            painted.append(
                prefix + background + _ansi_foreground(palette[style]) + visible + "\x1b[0m"
            )
    payload = (
        "\x1b[?1049h\x1b[?25l"
        + background
        + "\x1b[2J\x1b[H"
        + "\n".join(painted)
        + "\x1b[0m"
    )
    try:
        target.write(payload)
        target.flush()
    except (OSError, ValueError):
        return None
    return time.monotonic()


def _restore_startup_terminal(*, stream: Any = None) -> None:
    """离开启动屏的备用屏并恢复光标，不覆盖用户原来的终端内容。"""
    target = stream if stream is not None else sys.stdout
    try:
        target.write("\x1b[0m\x1b[?25h\x1b[?1049l")
        target.flush()
    except (OSError, ValueError):
        pass


def _wait_startup_splash(
    started_at: float | None, hold_seconds: float = STARTUP_SPLASH_SECONDS
) -> None:
    """让启动屏至少展示 hold_seconds（包含绘制后的初始化耗时）。"""
    if started_at is None or hold_seconds <= 0:
        return
    remaining = hold_seconds - (time.monotonic() - started_at)
    if remaining > 0:
        time.sleep(remaining)


def build_app(ui: CollectorUI, *, input=None, output=None):
    """构建 prompt_toolkit Application（可注入 input/output 便于自动化测试）。"""
    from prompt_toolkit import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import DynamicStyle

    kb = KeyBindings()

    @kb.add(Keys.Any)
    def _handle_key(event) -> None:
        action = ui.on_key(event.key_sequence[0].key, event.data)
        if action == "exit":
            event.app.exit()

    def _render():
        try:
            size = ui._last_output.get_size() if getattr(ui, "_last_output", None) is not None else event_output.get_size()
            rows = render_screen(ui, size.columns, size.rows)
        except Exception as exc:  # 渲染错误不应把终端留在坏状态
            import traceback
            rows = [[("row", f" 渲染出错: {type(exc).__name__}: {exc}")]]
            rows.extend(LineBuilder(max(1, 74), "base").fill("base").fragments() for _ in range(5))
            rows.append([("row.dim", traceback.format_exc()[:3000])])
        fragments: list[tuple[str, str]] = []
        for index, row in enumerate(rows):
            if index:
                fragments.append(("", "\n"))
            for style, text in row:
                # 本项目的片段样式名（banner、status.ok 等）是简写；prompt_toolkit
                # 需要 "class:" 前缀，否则会把样式名当作颜色名解析而报错。
                fragments.append((f"class:{style}" if style else "", text))
        return fragments

    event_output = output if output is not None else None
    control = FormattedTextControl(_render, focusable=True, show_cursor=False)
    window = Window(content=control, always_hide_cursor=True, wrap_lines=False)
    kwargs: dict[str, Any] = dict(
        layout=Layout(window),
        key_bindings=kb,
        style=DynamicStyle(lambda: _make_prompt_style(ui.theme)),
        full_screen=True,
        mouse_support=False,
        refresh_interval=0.1,
    )
    if input is not None:
        kwargs["input"] = input
    if output is not None:
        kwargs["output"] = output
    app = Application(**kwargs)
    ui._last_output = app.output
    return app


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------


def cmd_update(data_dir: Path = DATA_DIR) -> int:
    data_dir = Path(data_dir)
    index_path = data_dir / "index.json"
    print(f"[{APP_NAME}] 正在从 {API_HOST} 拉取元数据索引（仅本次手动联网）…")
    started = time.monotonic()
    client_factory = lambda: MsrClient()
    updater = BackgroundUpdate(client_factory, workers=4)
    updater.start()
    last_line = ""
    try:
        while not updater.done_event.wait(0.15):
            done, total = updater.progress
            line = f"专辑详情 {done}/{total}" if total else "正在获取专辑与曲目列表…"
            if line != last_line:
                print(f"\r  {line}", end="", flush=True)
                last_line = line
    except KeyboardInterrupt:
        updater.cancel_event.set()
        print("\n正在取消…")
        updater.join()
        return 130
    print("\r" + " " * 50 + "\r", end="")
    if updater.error is not None or updater.result is None:
        if isinstance(updater.error, UpdateCancelled):
            print("已取消，索引未修改。")
            return 130
        print(f"更新失败：{updater.error}")
        return 1
    library, warnings = updater.result
    try:
        save_index(index_path, library)
    except OSError as exc:
        print(f"索引写入失败：{exc}")
        return 1
    elapsed = time.monotonic() - started
    print(f"索引已更新：{len(library.albums)} 张专辑 / {library.song_count} 首歌曲 · 用时 {elapsed:.1f}s")
    print(f"已写入：{index_path}")
    print(f"更新时间：{format_local_time(library.updated_at)}")
    if warnings:
        print(f"注意：{len(warnings)} 张专辑详情获取失败，已回退到歌曲列表：")
        for warning in warnings[:5]:
            print("  - " + warning)
    return 0


def cmd_list(data_dir: Path, search: str, show_songs: bool) -> int:
    index_path = Path(data_dir) / "index.json"
    try:
        library = load_index(index_path)
    except IndexLoadError as exc:
        print(f"索引读取失败：{exc}")
        return 1
    if library is None:
        print("尚未建立索引，请先运行：python msr.py update")
        return 1
    query = search.strip().casefold()
    terms = query.split()
    print(f"索引更新于 {format_local_time(library.updated_at)} · {len(library.albums)} 张专辑 / {library.song_count} 首歌曲")
    matched = 0
    for album in library.albums:
        hay = "\n".join([album.name, *album.artists, *[s.name for s in album.songs], *[a for s in album.songs for a in s.artists]]).casefold()
        if terms and not all(term in hay for term in terms):
            continue
        matched += 1
        artists = " / ".join(album.artists) or "未知艺人"
        print(f"  {album.cid:>5}  {album.name}  ({len(album.songs)} 首)  —  {artists}")
        if show_songs:
            for idx, song in enumerate(album.songs, start=1):
                print(f"          {idx:02d}  {song.name}  [{song.cid}]")
    print(f"共匹配 {matched} 张专辑")
    return 0


def _resolve_initial_dir(raw: str | Path | None, settings: dict[str, Any]) -> Path:
    value: str | Path
    if raw is not None:
        value = raw
    elif isinstance(settings.get("download_dir"), str) and settings.get("download_dir"):
        value = settings["download_dir"]
    else:
        return DEFAULT_DOWNLOAD_DIR
    path = Path(os.path.expandvars(os.path.expanduser(str(value))))
    if not path.is_absolute():
        path = ROOT_DIR / path
    try:
        return path.resolve()
    except OSError:
        return path


def _resolve_initial_theme(raw: str | None, settings: dict[str, Any]) -> str:
    """启动主题优先级：本次命令行参数 > 已保存的设置 > 默认蓝色。"""
    return normalize_theme(raw) or normalize_theme(settings.get("theme")) or DEFAULT_THEME


def run_tui(
    *,
    data_dir: Path = DATA_DIR,
    out: str | None = None,
    jobs: int = DEFAULT_JOBS,
    theme: str | None = None,
    client_factory: Callable[[], MsrClient] | None = None,
) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("TUI 需要在交互式终端中运行。可以先运行：python msr.py update")
        return 2
    data_dir = Path(data_dir)
    index_path = data_dir / "index.json"
    settings_path = data_dir / "settings.json"
    library: Library | None = None
    index_error = ""
    try:
        library = load_index(index_path)
    except IndexLoadError as exc:
        index_error = str(exc)
    settings = load_settings(settings_path)
    download_dir = _resolve_initial_dir(out, settings)
    selected_theme = _resolve_initial_theme(theme, settings)
    ui: CollectorUI | None = None
    splash_started: float | None = None
    splash_active = False
    try:
        # 尽早绘制：PyInstaller 解包发生在进入 Python 之前，这里能覆盖的是解包
        # 结束后的导入 / 初始化阶段；余下的主题与程序信息初始化也计入展示时间。
        splash_started = _paint_startup_splash(selected_theme)
        splash_active = splash_started is not None
        ui = CollectorUI(
            library,
            index_path=index_path,
            settings_path=settings_path,
            download_dir=download_dir,
            jobs=jobs,
            client_factory=client_factory,
            theme=selected_theme,
        )
        if index_error:
            ui._set_message(f"索引读取失败：{index_error}", "error")
        app = build_app(ui)
        _wait_startup_splash(splash_started)
        if splash_active:
            _restore_startup_terminal()
            splash_active = False
        app.run()
    except KeyboardInterrupt:
        pass
    finally:
        if splash_active:
            _restore_startup_terminal()
        if ui is not None:
            ui.shutdown()
    return 0


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("需要正整数") from exc
    if value < 1 or value > 8:
        raise argparse.ArgumentTypeError("取值范围 1-8")
    return value


def _theme_arg(text: str) -> str:
    theme = normalize_theme(text)
    if theme is None:
        labels = " / ".join(THEME_ORDER)
        raise argparse.ArgumentTypeError(f"未知主题，可选：{labels}（或对应中文名）")
    return theme


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="msr.py",
        description=f"{APP_NAME} v{APP_VERSION} — 塞壬唱片（Monster Siren）元数据索引与 WAV 下载",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python msr.py                      启动交互式 TUI（首次请先 update 或按 u）\n"
            "  python msr.py update               手动拉取 / 更新官网元数据索引\n"
            "  python msr.py list -s 午夜          在本地索引中搜索专辑\n"
            "  python msr.py --out D:\\Music\\MSR    启动 TUI 并指定保存目录\n"
            "  python msr.py --jobs 3             并发下载数（默认 2，范围 1-8）\n"
            "  python msr.py --theme pink         指定启动主题（红 / 粉 / 橙 / 白 / 绿 / 蓝）\n"
            "                                     TUI 内按 t 切换并自动保存，下次启动沿用\n"
            "\n"
            "仅下载官网 WAV 原文件；新下载完成后自动写入 ID3v2.3 文本标签与 MSR 备注。\n"
            "FFmpeg / FLAC 工具暂不调用。\n"
        ),
    )
    parser.add_argument("--out", metavar="DIR", default=None, help="下载保存目录（仅本次启动；TUI 中按 d 可修改并记住）")
    parser.add_argument("--jobs", type=_positive_int, default=DEFAULT_JOBS, help=f"并发下载数（默认 {DEFAULT_JOBS}，范围 1-8）")
    parser.add_argument(
        "--theme",
        metavar="THEME",
        default=None,
        type=_theme_arg,
        choices=THEME_ORDER,
        help="启动主题：blue/red/pink/orange/white/green，或 蓝色/红色/粉色/橙色/白色/绿色（仅本次覆盖；TUI 内按 t 保存）",
    )
    parser.add_argument("--data-dir", default=None, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("update", help="手动从官网更新本地元数据索引（data/index.json）")
    p_list = sub.add_parser("list", help="在本地索引中列出 / 搜索专辑")
    p_list.add_argument("--search", "-s", default="", metavar="TEXT", help="搜索关键词（匹配专辑名 / 艺人 / 曲名）")
    p_list.add_argument("--songs", action="store_true", help="同时列出每张匹配专辑的曲目")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    try:
        if args.command == "update":
            return cmd_update(data_dir)
        if args.command == "list":
            return cmd_list(data_dir, args.search, args.songs)
        return run_tui(data_dir=data_dir, out=args.out, jobs=args.jobs, theme=args.theme)
    except MsrError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"文件 / 系统错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
