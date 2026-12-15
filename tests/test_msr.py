"""MSR Audio Collector 的离线测试：不访问真实官网，音频下载走本机回环 HTTP 服务。"""

from __future__ import annotations

import copy
import contextlib
import io
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import msr  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def make_wav(size: int, seed: int = 1) -> bytes:
    """生成 >= 44 字节、含 fmt/data 块的确定性 16-bit PCM WAV（可被 mutagen 解析）。"""
    size = max(64, size)
    audio = bytes(((i * 31 + seed * 17) % 251) for i in range(size - 44))
    fmt = struct.pack("<HHIIHH", 1, 1, 48000, 96000, 2, 16)
    return (
        b"RIFF" + (size - 8).to_bytes(4, "little") + b"WAVE"
        + b"fmt " + struct.pack("<I", len(fmt)) + fmt
        + b"data" + struct.pack("<I", len(audio)) + audio
    )


def wav_audio_data(blob: bytes) -> bytes:
    """按 RIFF 块长度提取 data 块，用于确认写标签没有改动音频负载。"""
    if blob[:4] != b"RIFF" or blob[8:12] != b"WAVE":
        raise AssertionError("not a RIFF/WAVE file")
    pos = 12
    while pos + 8 <= len(blob):
        chunk_id = blob[pos:pos + 4]
        chunk_size = struct.unpack_from("<I", blob, pos + 4)[0]
        start = pos + 8
        if chunk_id == b"data":
            return blob[start:start + chunk_size]
        pos = start + chunk_size + (chunk_size & 1)
    raise AssertionError("WAVE has no data chunk")


def make_ui_library() -> msr.Library:
    return msr.Library(
        updated_at="2026-12-15T20:00:00+08:00",
        albums=[
            msr.Album(
                cid="0001",
                name="Album One",
                artists=["Artist A"],
                intro="first",
                belong="arknights",
                songs=[
                    msr.Song(cid="100001", name="First Song", artists=["Artist A"]),
                    msr.Song(cid="100002", name="Second Song", artists=["Artist A"]),
                ],
            ),
            msr.Album(
                cid="0002",
                name="Album Two",
                artists=["Artist B"],
                songs=[
                    msr.Song(cid="200001", name="Night of Stars", artists=["Artist B"]),
                    msr.Song(cid="200002", name="Morning", artists=["Artist B"]),
                ],
            ),
        ],
    )


class FakeIndexClient:
    """模拟官网的 /api/albums、/api/songs、/api/album/<cid>/detail。"""

    def __init__(self, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.detail_calls: list[str] = []
        self._lock = threading.Lock()
        self.albums = [
            {"cid": "0001", "name": " A ", "coverUrl": "cover-a", "artistes": ["Album Artist A"]},
            {"cid": "0002", "name": "B", "coverUrl": "cover-b", "artistes": ["Album Artist B"]},
            {"cid": "0003", "name": "Detail-less", "artistes": []},
        ]
        self.songs = {"list": [
            {"cid": "000002", "name": "S2", "albumCid": "0001", "artists": ["Raw Artist 2"]},
            {"cid": "000001", "name": "S1", "albumCid": "0001", "artists": ["Raw Artist 1"]},
            {"cid": "000003", "name": "S3", "albumCid": "0002", "artists": ["Raw Artist 3"]},
            {"cid": "000004", "name": "Orphan Song", "albumCid": "9999", "artists": ["Raw Artist 4"]},
            {"cid": "", "name": "bad"},
        ]}
        self.details = {
            "0001": {
                "cid": "0001", "name": " A ", "intro": "intro A", "belong": "arknights",
                "coverUrl": "detail-cover-a",
                "songs": [
                    {"cid": "000002", "name": "S2", "artistes": []},
                    {"cid": "000001", "name": "S1", "artistes": ["Detail Artist 1"]},
                ],
            },
            "0002": {"cid": "0002", "name": "B", "intro": "", "belong": "arknights", "songs": []},
            "0003": {"cid": "0003", "name": "Detail-less", "intro": "", "belong": "arknights", "songs": []},
        }

    def fetch_albums(self):
        return copy.deepcopy(self.albums)

    def fetch_songs(self):
        return copy.deepcopy(self.songs["list"])

    def fetch_album_detail(self, cid: str):
        with self._lock:
            self.detail_calls.append(cid)
        if cid in self.fail:
            raise msr.MsrApiError(f"detail {cid} exploded")
        return copy.deepcopy(self.details.get(cid, {"songs": []}))


class AudioState:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str | None]] = []
        self.ignore_range = False
        self.delay = 0.0
        self.chunk_size = 8192
        self.fail_first = 0
        self.always_html = False
        self.truncate_first_to: int | None = None
        self.failure_status = 503


class AudioHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):  # 静默测试输出
        return

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def do_GET(self):  # noqa: N802
        state: AudioState = self.server.state
        range_header = self.headers.get("Range")
        with state.lock:
            state.requests.append((self.path, range_header))
            fail_first = state.fail_first > 0
            if fail_first:
                state.fail_first -= 1
            always_html = state.always_html
            ignore_range = state.ignore_range
            truncate = state.truncate_first_to
            if truncate is not None:
                state.truncate_first_to = None
            delay = state.delay
            chunk_size = state.chunk_size
        if fail_first:
            self._send(state.failure_status, b"temporarily unavailable")
            return
        if always_html:
            self._send(200, b"<html><body>signature expired</body></html>")
            return
        payload = state.payload
        total = len(payload)
        start = 0
        if range_header and not ignore_range:
            match = re.match(r"bytes=(\d+)-", range_header)
            if match:
                start = int(match.group(1))
        if start >= total:
            self._send(416, b"", {"Content-Range": f"bytes */{total}"})
            return
        if start > 0 and not ignore_range:
            body = payload[start:]
            self.send_response(206)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
            self.send_header("Content-Length", str(len(body)))
        else:
            body = payload
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            limit = truncate if truncate is not None else len(body)
            for offset in range(0, min(limit, len(body)), chunk_size):
                self.wfile.write(body[offset:offset + chunk_size])
                self.wfile.flush()
                if delay:
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass


class AudioServer:
    def __init__(self, payload: bytes) -> None:
        self.state = AudioState(payload)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), AudioHandler)
        self.httpd.state = self.state
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> "AudioServer":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class FakeAudioClient(msr.MsrClient):
    """fetch_song 不发网络；sourceUrl 指向本地回环 HTTP 服务。"""

    def __init__(self, base_url: str) -> None:
        super().__init__(base_url="http://127.0.0.1:1/api", timeout=(2.0, 5.0), retries=0)
        self.audio_base = base_url
        self.fetch_calls: list[str] = []

    def fetch_song(self, song_cid: str):
        self.fetch_calls.append(song_cid)
        return {"cid": song_cid, "name": "fake", "sourceUrl": f"{self.audio_base}/audio/{song_cid}.wav?sig=random"}


def make_task(dest: Path, cid: str = "100001") -> msr.DownloadTask:
    return msr.DownloadTask(
        cid=cid, song_name="歌", album_cid="0001", album_name="专辑",
        song_artists=["歌手甲", "歌手乙"], album_artists=["专辑艺人"],
        belong="arknights", track_number=1, track_total=2,
        rel_path=Path("专辑") / "01 - 歌.wav", dest=dest,
    )


def send_key(ui: msr.CollectorUI, kind: str, data: str = "") -> str | None:
    return ui.on_key(kind, data if data else (kind if len(kind) == 1 else ""))


def type_text(ui: msr.CollectorUI, text: str) -> None:
    for ch in text:
        send_key(ui, ch, ch)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


class HelperTests(unittest.TestCase):
    def test_application_root_in_source_and_frozen_modes(self):
        self.assertEqual(msr.ROOT_DIR, msr._application_root())
        self.assertEqual(msr.ROOT_DIR, Path(msr.__file__).resolve().parent)
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "portable" / "MSR-Audio-Collector.exe"
            with mock.patch.object(msr.sys, "frozen", True, create=True), mock.patch.object(
                msr.sys, "executable", str(exe)
            ):
                self.assertEqual(msr._application_root(), exe.parent.resolve())

    def test_sanitize_component_windows_rules(self):
        self.assertEqual(msr.sanitize_component("a<b>c:d\"e/f\\g|h?i*j"), "a_b_c_d_e_f_g_h_i_j")
        self.assertEqual(msr.sanitize_component("  name.  "), "name")
        self.assertEqual(msr.sanitize_component("CON"), "_CON")
        self.assertEqual(msr.sanitize_component("com1.txt"), "_com1.txt")
        self.assertEqual(msr.sanitize_component("   ", fallback="fallback"), "fallback")
        self.assertEqual(msr.sanitize_component("a\x00b\nc"), "a_b_c")
        self.assertEqual(len(msr.sanitize_component("长" * 500, max_len=20)), 20)
        self.assertEqual(msr.sanitize_component("...", fallback="fallback"), "fallback")

    def test_plan_downloads_order_numbering_and_collisions(self):
        lib = msr.Library(updated_at="x", albums=[
            msr.Album(cid="0001", name="Same", songs=[
                msr.Song(cid="s1", name="同名"), msr.Song(cid="s2", name="同名"),
                msr.Song(cid="s3", name="CON"), msr.Song(cid="s4", name="x:y?"),
            ]),
            msr.Album(cid="0002", name="Same", songs=[msr.Song(cid="s5", name="other")]),
            msr.Album(cid="0003", name="Other", songs=[msr.Song(cid="s6", name="song")]),
        ])
        tasks = msr.plan_downloads(lib, {"s4", "s2", "s6", "missing"}, Path("downloads"))
        self.assertEqual([t.cid for t in tasks], ["s2", "s4", "s6"])
        self.assertEqual(tasks[0].rel_path, Path("Same [0001]") / "02 - 同名.wav")
        self.assertEqual(tasks[1].rel_path, Path("Same [0001]") / "04 - x_y_.wav")
        self.assertEqual(tasks[2].rel_path, Path("Other") / "01 - song.wav")
        # 同名曲目靠官方曲序号区分；没有重复的专辑不加 cid 后缀
        self.assertNotEqual(
            msr.plan_downloads(lib, {"s1"}, Path("d"))[0].rel_path,
            msr.plan_downloads(lib, {"s2"}, Path("d"))[0].rel_path,
        )
        self.assertEqual(tasks[0].dest, Path("downloads") / tasks[0].rel_path)
        self.assertEqual(msr.plan_downloads(lib, set(), Path("d")), [])

    def test_index_roundtrip_and_errors(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "data" / "index.json"
            self.assertIsNone(msr.load_index(path))
            lib = make_ui_library()
            msr.save_index(path, lib)
            loaded = msr.load_index(path)
            self.assertEqual(loaded.to_dict(), lib.to_dict())
            self.assertEqual(loaded.song_count, 4)
            # 不存在遗留临时文件
            self.assertEqual([p.name for p in path.parent.iterdir()], ["index.json"])
            bad = Path(td) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaises(msr.IndexLoadError):
                msr.load_index(bad)
            bad.write_text(json.dumps({"schema": 999, "albums": []}), encoding="utf-8")
            with self.assertRaises(msr.IndexLoadError):
                msr.load_index(bad)
            bad.write_text(json.dumps({"schema": 1, "albums": [{"cid": "1"}]}), encoding="utf-8")
            with self.assertRaises(msr.IndexLoadError):
                msr.load_index(bad)

    def test_display_width_and_truncation(self):
        self.assertEqual(msr.display_width("中文ab"), 6)
        self.assertLessEqual(msr.display_width(msr.fit_prefix("中文abc", 5)), 5)
        self.assertTrue(msr.fit_prefix("中文abc", 5).endswith("…"))
        self.assertLessEqual(msr.display_width(msr.middle_ellipsis("C:/very/long/path/file.wav", 12)), 12)
        self.assertIn("…", msr.middle_ellipsis("C:/very/long/path/file.wav", 12))
        self.assertEqual(msr.fit_suffix("abcdef", 3), "def")
        self.assertEqual(msr.pad_display("中文", 6), "中文  ")
        self.assertEqual(msr.format_bytes(0), "0 B")
        self.assertEqual(msr.format_bytes(1024 * 1024), "1.0 MB")

    def test_is_valid_wav_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.wav"
            p.write_bytes(make_wav(64))
            self.assertTrue(msr.is_valid_wav_file(p))
            p.write_bytes(b"<html>not a wav</html>")
            self.assertFalse(msr.is_valid_wav_file(p))
            p.write_bytes(b"RIFF\x00\x00\x00\x00AVI ")
            self.assertFalse(msr.is_valid_wav_file(p))
            self.assertFalse(msr.is_valid_wav_file(Path(td) / "missing.wav"))

    def test_plan_downloads_carries_metadata_fields(self):
        lib = make_ui_library()
        lib.albums[0].artists = ["专辑艺人"]
        task = msr.plan_downloads(lib, {"100002"}, Path("downloads"))[0]
        self.assertEqual(task.song_name, "Second Song")
        self.assertEqual(task.song_artists, ["Artist A"])
        self.assertEqual(task.album_artists, ["专辑艺人"])
        self.assertEqual(task.belong, "arknights")
        self.assertEqual(task.track_number, 2)
        self.assertEqual(task.track_total, 2)
        # 曲目艺人缺失时回退到专辑艺人
        lib.albums[0].songs[0].artists = []
        fallback = msr.plan_downloads(lib, {"100001"}, Path("downloads"))[0]
        self.assertEqual(fallback.song_artists, ["专辑艺人"])

    def test_metadata_comment_uses_schema_version_and_omits_empty_belong(self):
        with tempfile.TemporaryDirectory() as td:
            task = make_task(Path(td) / "a.wav")
        task.belong = "  "
        comment = msr.build_metadata_comment(task)
        self.assertEqual(msr.METADATA_VERSION, 1)
        self.assertEqual(msr.TOOL_CREDIT, "MSR-Audio-Collector")
        self.assertEqual(
            comment,
            f"Song CID: 100001\nAlbum CID: 0001\nMetadata Version: 1\n"
            f"Powered by MSR-Audio-Collector v{msr.APP_VERSION}",
        )
        self.assertNotIn("belong:", comment)
        self.assertNotIn("http", comment.lower())
        task.belong = "arknights"
        self.assertTrue(msr.build_metadata_comment(task).startswith("belong: arknights\n"))
        task.belong = "  明天方舟  "
        self.assertIn("belong: 明天方舟\n", msr.build_metadata_comment(task))
        old = msr.METADATA_VERSION
        try:
            msr.METADATA_VERSION = 2
            self.assertIn("Metadata Version: 2\n", msr.build_metadata_comment(task))
        finally:
            msr.METADATA_VERSION = old


# ---------------------------------------------------------------------------
# Index building
# ---------------------------------------------------------------------------


class BuildIndexTests(unittest.TestCase):
    def test_build_index_normalizes_order_artists_and_fallback(self):
        client = FakeIndexClient(fail={"0002"})
        progress: list[tuple[int, int]] = []
        library, warnings = msr.build_index(
            client, max_workers=3, progress=lambda done, total: progress.append((done, total))
        )
        self.assertEqual([a.cid for a in library.albums], ["0001", "0002", "0003", "9999"])
        first, second, third, pseudo = library.albums
        # 专辑顺序保持 /api/albums；曲目顺序保持 /album/<cid>/detail 的官方顺序
        self.assertEqual([s.cid for s in first.songs], ["000002", "000001"])
        self.assertEqual(first.name, "A")  # 去除首尾空白
        self.assertEqual(first.cover_url, "detail-cover-a")
        self.assertEqual(first.intro, "intro A")
        self.assertEqual(first.belong, "arknights")
        self.assertEqual(first.artists, ["Album Artist A"])
        # 详情的 artistes 优先；为空时回退 /api/songs 的 artists
        self.assertEqual(first.songs[0].artists, ["Raw Artist 2"])
        self.assertEqual(first.songs[1].artists, ["Detail Artist 1"])
        # 详情失败：告警、回退到 /api/songs 把歌曲补进同一张专辑
        self.assertEqual(len(warnings), 1)
        self.assertIn("0002", warnings[0])
        self.assertEqual([s.cid for s in second.songs], ["000003"])
        self.assertEqual(second.songs[0].artists, ["Raw Artist 3"])
        self.assertEqual(second.artists, ["Album Artist B"])
        # 无归属歌曲归入“未归类专辑”伪专辑
        self.assertEqual(pseudo.cid, "9999")
        self.assertEqual([s.cid for s in pseudo.songs], ["000004"])
        self.assertIn("未归类", pseudo.name)
        self.assertEqual(library.song_count, 4)
        self.assertEqual(len({s.cid for _, s in library.iter_songs()}), 4)
        # 非法条目被忽略；进度回调最后一个为 (total, total)
        self.assertEqual(progress[0], (0, 3))
        self.assertEqual(progress[-1], (3, 3))
        self.assertEqual(sorted(client.detail_calls), ["0001", "0002", "0003"])

    def test_build_index_without_failure_has_no_warnings(self):
        lib, warnings = msr.build_index(FakeIndexClient(), max_workers=2)
        self.assertEqual(warnings, [])
        self.assertEqual(lib.song_count, 4)
        # 详情失败的专辑若没有对应歌曲，则保留空专辑而不是伪造曲目
        self.assertEqual(lib.albums[2].songs, [])

    def test_build_index_respects_cancellation(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(msr.UpdateCancelled):
            msr.build_index(FakeIndexClient(), cancel=cancel)

    def test_real_snapshot_invariants_if_index_exists(self):
        """本地已生成的索引做基本一致性检查（没有生成过则跳过）。"""
        path = ROOT / "data" / "index.json"
        if not path.exists():
            self.skipTest("尚未执行 python msr.py update 生成 data/index.json")
        lib = msr.load_index(path)
        self.assertGreater(len(lib.albums), 0)
        self.assertEqual(len({a.cid for a in lib.albums}), len(lib.albums))
        song_cids = [s.cid for _, s in lib.iter_songs()]
        self.assertEqual(len(song_cids), len(set(song_cids)))
        # 2026-12 抓取时观察到的格式：专辑 cid 为 4 位数字，歌曲 cid 为 6 位数字字符串（含前导零）。
        self.assertTrue(all(a.cid.isdigit() and len(a.cid) == 4 for a in lib.albums))
        self.assertTrue(all(s.cid.isdigit() and len(s.cid) == 6 for _, s in lib.iter_songs()))
        self.assertTrue(any(s.cid.startswith("0") for _, s in lib.iter_songs()))


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.payload = make_wav(220_000, seed=3)

    def tearDown(self):
        self._td.cleanup()

    def test_fresh_download_then_skip(self):
        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            task = make_task(self.tmp / "专辑" / "01 - 歌.wav")
            msr.download_one(task, client)
            self.assertEqual(task.status, "done", task.error)
            self.assertEqual(task.done_bytes, task.dest.stat().st_size)
            self.assertEqual(task.total_bytes, task.dest.stat().st_size)
            self.assertGreater(task.done_bytes, len(self.payload))
            written = task.dest.read_bytes()
            self.assertEqual(wav_audio_data(written), wav_audio_data(self.payload))
            self.assertNotEqual(written, self.payload)  # 已嵌入 ID3 标签
            self.assertFalse(task.dest.with_name(task.dest.name + ".part").exists())
            self.assertEqual(len(client.fetch_calls), 1)
            self.assertEqual(len(server.state.requests), 1)
            self.assertIsNone(server.state.requests[0][1])
            # 第二次：已存在且是合法 WAV -> 跳过，不再请求元数据或音频
            task2 = make_task(task.dest)
            msr.download_one(task2, client)
            self.assertEqual(task2.status, "skipped")
            # 跳过时按磁盘上的最终文件计数，其中包含已写入的 ID3 标签。
            self.assertEqual(task2.done_bytes, task.dest.stat().st_size)
            self.assertEqual(task2.total_bytes, task.dest.stat().st_size)
            self.assertEqual(task.dest.read_bytes(), written)  # 跳过不改写已有文件
            self.assertEqual(len(client.fetch_calls), 1)
            self.assertEqual(len(server.state.requests), 1)

    def test_fresh_download_writes_id3_metadata(self):
        from mutagen.wave import WAVE

        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            task = make_task(self.tmp / "专辑" / "01 - 歌.wav")
            msr.download_one(task, client)
            self.assertEqual(task.status, "done", task.error)
            audio = WAVE(str(task.dest))
            self.assertEqual(tuple(audio.tags.version[:2]), (2, 3))
            self.assertEqual(audio.tags["TIT2"].text, ["歌"])
            self.assertEqual(audio.tags["TALB"].text, ["专辑"])
            self.assertEqual(audio.tags["TPE1"].text, ["歌手甲 / 歌手乙"])
            self.assertEqual(audio.tags["TPE2"].text, ["专辑艺人"])
            self.assertEqual(audio.tags["TRCK"].text, ["1/2"])
            comments = audio.tags.getall("COMM")
            self.assertEqual(len(comments), 1)
            self.assertEqual(comments[0].lang, "zho")
            self.assertEqual(comments[0].desc, "")
            self.assertEqual(
                comments[0].text,
                [
                    "belong: arknights\nSong CID: 100001\nAlbum CID: 0001\n"
                    f"Metadata Version: {msr.METADATA_VERSION}\n"
                    f"Powered by MSR-Audio-Collector v{msr.APP_VERSION}"
                ],
            )
            self.assertEqual(audio.tags.getall("TXXX"), [])
            self.assertEqual(wav_audio_data(task.dest.read_bytes()), wav_audio_data(self.payload))
            self.assertFalse(task.dest.with_name(task.dest.name + ".part").exists())

    def test_metadata_failure_does_not_publish_untagged_file(self):
        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            task = make_task(dest)
            original = msr.write_wav_metadata

            def fail(path, download_task):
                self.assertTrue(Path(path).name.endswith(".part"))
                raise msr.AudioMetadataError("模拟写入标签失败")

            msr.write_wav_metadata = fail
            try:
                msr.download_one(task, client, retry_backoff=0)
            finally:
                msr.write_wav_metadata = original
            self.assertEqual(task.status, "failed")
            self.assertIn("模拟写入标签失败", task.error)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())
            self.assertEqual(len(client.fetch_calls), 1)  # 本地标签错误不触发重新下载

    def test_existing_invalid_final_file_is_not_overwritten(self):
        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "01 - 歌.wav"
            dest.write_bytes(b"precious")
            task = make_task(dest)
            msr.download_one(task, client)
            self.assertEqual(task.status, "failed")
            self.assertIn("WAV", task.error)
            self.assertEqual(dest.read_bytes(), b"precious")
            self.assertEqual(client.fetch_calls, [])

    def test_resume_existing_part_with_range(self):
        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(self.payload[:60_000])
            task = make_task(dest)
            msr.download_one(task, client)
            self.assertEqual(task.status, "done", task.error)
            self.assertEqual(wav_audio_data(dest.read_bytes()), wav_audio_data(self.payload))
            self.assertFalse(part.exists())
            self.assertEqual(server.state.requests, [("/audio/100001.wav?sig=random", "bytes=60000-")])
            self.assertEqual(len(client.fetch_calls), 1)

    def test_server_ignoring_range_restarts_from_zero(self):
        with AudioServer(self.payload) as server:
            server.state.ignore_range = True
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(b"stale partial bytes")
            task = make_task(dest)
            msr.download_one(task, client)
            self.assertEqual(task.status, "done", task.error)
            self.assertEqual(wav_audio_data(dest.read_bytes()), wav_audio_data(self.payload))
            self.assertFalse(part.exists())
            self.assertEqual(server.state.requests[0][1], f"bytes={len(b'stale partial bytes')}-")

    def test_416_discards_bad_part_and_retries(self):
        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            part = dest.with_name(dest.name + ".part")
            part.write_bytes(self.payload + b"extra")
            task = make_task(dest)
            msr.download_one(task, client, retry_backoff=0)
            self.assertEqual(task.status, "done", task.error)
            self.assertEqual(wav_audio_data(dest.read_bytes()), wav_audio_data(self.payload))
            self.assertFalse(part.exists())
            self.assertEqual(len(client.fetch_calls), 2)
            self.assertEqual(len(server.state.requests), 2)
            self.assertTrue(server.state.requests[0][1].startswith("bytes="))
            self.assertIsNone(server.state.requests[1][1])

    def test_transient_503_refreshes_signed_url_then_succeeds(self):
        with AudioServer(self.payload) as server:
            server.state.fail_first = 1
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            task = make_task(dest)
            msr.download_one(task, client, retry_backoff=0)
            self.assertEqual(task.status, "done", task.error)
            self.assertEqual(len(client.fetch_calls), 2)  # 每次重试都实时解析 sourceUrl
            self.assertEqual(wav_audio_data(dest.read_bytes()), wav_audio_data(self.payload))

    def test_html_instead_of_audio_fails_and_cleans_part(self):
        with AudioServer(self.payload) as server:
            server.state.always_html = True
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            task = make_task(dest)
            msr.download_one(task, client, retry_backoff=0, max_attempts=2)
            self.assertEqual(task.status, "failed")
            self.assertIn("WAV", task.error)
            self.assertFalse(dest.exists())
            self.assertFalse(dest.with_name(dest.name + ".part").exists())
            self.assertEqual(len(client.fetch_calls), 2)

    def test_incomplete_transfer_keeps_part_then_resumes(self):
        with AudioServer(make_wav(600_000, seed=7)) as server:
            payload = server.state.payload
            server.state.truncate_first_to = 40_000
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            part = dest.with_name(dest.name + ".part")
            task = make_task(dest)
            msr.download_one(task, client, retry_backoff=0, max_attempts=1, chunk_size=32_768)
            self.assertEqual(task.status, "failed")
            self.assertTrue(task.error)
            self.assertFalse(dest.exists())
            self.assertTrue(part.exists())
            held = part.stat().st_size
            self.assertEqual(held, 32_768)  # 已完整收到的分块被保留
            self.assertLess(held, len(payload))
            # 第二次调用自动从 .part 续传
            task2 = make_task(dest)
            msr.download_one(task2, client, retry_backoff=0)
            self.assertEqual(task2.status, "done", task2.error)
            self.assertEqual(wav_audio_data(dest.read_bytes()), wav_audio_data(payload))
            self.assertFalse(part.exists())
            self.assertEqual(server.state.requests[-1][1], f"bytes={held}-")

    def test_cancel_keeps_part_and_next_run_resumes(self):
        with AudioServer(make_wav(600_000)) as server:
            payload = server.state.payload
            server.state.delay = 0.04
            server.state.chunk_size = 8192
            client = FakeAudioClient(server.base_url)
            dest = self.tmp / "a.wav"
            part = dest.with_name(dest.name + ".part")
            task = make_task(dest)
            cancel = threading.Event()
            thread = threading.Thread(
                target=msr.download_one, args=(task, client),
                kwargs={"cancel": cancel, "retry_backoff": 0, "max_attempts": 1},
            )
            thread.start()
            deadline = time.monotonic() + 5
            while task.done_bytes <= 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreater(task.done_bytes, 0)
            cancel.set()
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive())
            self.assertEqual(task.status, "cancelled")
            self.assertFalse(dest.exists())
            self.assertTrue(part.exists())
            held = part.stat().st_size
            self.assertGreater(held, 0)
            self.assertLess(held, len(payload))
            # 网络恢复正常速度后，下一次调用从断点续传
            server.state.delay = 0
            server.state.chunk_size = 65536
            task2 = make_task(dest)
            msr.download_one(task2, client)
            self.assertEqual(task2.status, "done", task2.error)
            self.assertEqual(wav_audio_data(dest.read_bytes()), wav_audio_data(payload))
            self.assertIn(f"bytes={held}-", [r[1] for r in server.state.requests])

    def test_download_manager_multiple_tasks(self):
        with AudioServer(self.payload) as server:
            client = FakeAudioClient(server.base_url)
            tasks = [make_task(self.tmp / f"d{i}.wav", cid=f"10000{i}") for i in range(3)]
            manager = msr.DownloadManager(tasks, client, workers=2)
            try:
                self.assertTrue(manager.finished_event.wait(10))
                self.assertTrue(manager.is_finished)
                self.assertEqual(manager.counts(), {"done": 3})
                self.assertEqual(manager.done_bytes(), sum(t.dest.stat().st_size for t in tasks))
                self.assertEqual(manager.progress_fraction(), 1.0)
                self.assertTrue(all(
                    wav_audio_data(t.dest.read_bytes()) == wav_audio_data(self.payload)
                    for t in tasks
                ))
            finally:
                manager.close()
        # 空任务管理器立即可用
        empty = msr.DownloadManager([], msr.MsrClient())
        self.assertTrue(empty.is_finished)
        self.assertEqual(empty.progress_fraction(), 1.0)
        empty.close()


# ---------------------------------------------------------------------------
# UI state (no prompt_toolkit event loop)
# ---------------------------------------------------------------------------


class UITests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.data_dir = self.tmp / "data"
        self.index_path = self.data_dir / "index.json"
        self.settings_path = self.data_dir / "settings.json"
        self.out_dir = self.tmp / "downloads"
        self.ui = self.make_ui(make_ui_library())

    def tearDown(self):
        if self.ui.manager is not None:
            self.ui.manager.close()
            self.ui.manager = None
        self._td.cleanup()

    def make_ui(self, library, client_factory=None, theme=msr.DEFAULT_THEME):
        return msr.CollectorUI(
            library,
            index_path=self.index_path,
            settings_path=self.settings_path,
            download_dir=self.out_dir,
            jobs=2,
            client_factory=client_factory or (lambda: msr.MsrClient()),
            update_workers=2,
            theme=theme,
        )

    def wait_for(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.ui.poll()
            if predicate():
                return True
            time.sleep(0.01)
        return False

    # ---- theme ----

    def test_theme_names_initial_priority_and_cli_argument(self):
        self.assertEqual(msr.DEFAULT_THEME, "blue")
        self.assertEqual(msr.THEME_ORDER, ("blue", "red", "pink", "orange", "white", "green"))
        for theme_id in msr.THEME_ORDER:
            label = msr.THEME_LABELS[theme_id]
            self.assertEqual(msr.normalize_theme(theme_id), theme_id)
            self.assertEqual(msr.normalize_theme(f" {theme_id.upper()} "), theme_id)
            self.assertEqual(msr.normalize_theme(label), theme_id)
            self.assertEqual(msr.normalize_theme(f" {label} "), theme_id)
        for invalid in (None, 123, "", "   ", "purple", "红"):
            self.assertIsNone(msr.normalize_theme(invalid))

        self.assertEqual(msr._resolve_initial_theme(None, {}), "blue")
        self.assertEqual(msr._resolve_initial_theme(None, {"theme": "green"}), "green")
        self.assertEqual(msr._resolve_initial_theme(None, {"theme": "not-a-theme"}), "blue")
        self.assertEqual(msr._resolve_initial_theme(None, {"theme": 7}), "blue")
        self.assertEqual(msr._resolve_initial_theme("粉色", {"theme": "green"}), "pink")
        self.assertEqual(msr._resolve_initial_theme("WHITE", {"theme": "green"}), "white")
        self.assertEqual(msr._resolve_initial_theme("pink", {}), "pink")

        parser = msr.build_parser()
        for raw in ("pink", "pink", "粉色", "RED", "orange", "白色", "green"):
            with self.subTest(raw=raw):
                args = parser.parse_args(["--theme", raw])
                self.assertEqual(msr.normalize_theme(args.theme), msr.normalize_theme(raw))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["--theme", "purple"])

    def test_all_theme_styles_parse_are_distinct_and_blue_matches_original(self):
        default_style = msr._make_prompt_style()
        blue_style = msr._make_prompt_style("blue")
        blue_attrs = {name: attrs for name, attrs in blue_style.style_rules}
        self.assertEqual(default_style.style_rules, blue_style.style_rules)
        # 初版固定配色；蓝色主题必须逐项保持，避免默认外观回归。
        self.assertEqual(blue_attrs["base"], "bg:#0b1220 #d7e0ee")
        self.assertEqual(blue_attrs["banner"], "bg:#0ea5e9 #082f49 bold")
        self.assertEqual(blue_attrs["cursor"], "bg:#38bdf8 #082f49 bold")
        self.assertEqual(blue_attrs["status.accent"], "bg:#111d30 #38bdf8 bold")
        self.assertEqual(blue_attrs["modal"], "bg:#162235 #e2e8f0")
        self.assertEqual(blue_attrs["dl.downloading"], "bg:#0b1220 #7dd3fc")
        self.assertEqual(blue_attrs["status.ok"], "bg:#111d30 #4ade80")
        self.assertEqual(blue_attrs["dl.failed"], "bg:#0b1220 #fb7185")

        expected_keys = set(blue_attrs)
        rendered_rules = set()
        for theme_id in msr.THEME_ORDER:
            tokens = msr._THEME_TOKENS[theme_id]
            style = msr._make_prompt_style(theme_id)
            self.assertIs(style, msr._make_prompt_style(theme_id))  # 缓存，避免每帧重建 Style
            self.assertEqual({name for name, _ in style.style_rules}, expected_keys)
            rendered_rules.add(tuple(style.style_rules))
            cursor = style.get_attrs_for_style_str("class:cursor")
            self.assertEqual(cursor.bgcolor, tokens["accent"].lstrip("#"))
            self.assertEqual(cursor.color, tokens["on_accent"].lstrip("#"))
            self.assertTrue(cursor.bold)
            badge = style.get_attrs_for_style_str("class:modal.badge")
            self.assertEqual(badge.bgcolor, tokens["accent"].lstrip("#"))
            self.assertEqual(badge.color, tokens["on_accent"].lstrip("#"))
            self.assertTrue(badge.bold)
            self.assertEqual(style.get_attrs_for_style_str("class:status.ok").color, "4ade80")
            self.assertEqual(style.get_attrs_for_style_str("class:status.error").color, "fb7185")
            self.assertEqual(style.get_attrs_for_style_str("class:row.selected").color, "86efac")
        self.assertEqual(len(rendered_rules), len(msr.THEME_ORDER))
        self.assertEqual(msr._make_prompt_style("未知主题").style_rules, blue_style.style_rules)
        self.assertIs(msr._make_prompt_style("RED"), msr._make_prompt_style("red"))

    def test_theme_key_cycles_wraps_and_persists_without_clobbering(self):
        ui = self.ui
        original_settings = {"download_dir": str(self.out_dir), "keep_me": "value"}
        msr.save_settings(self.settings_path, original_settings)
        expected_order = ["blue", "red", "pink", "orange", "white", "green", "blue"]
        self.assertEqual(ui.theme, "blue")
        for theme_id in expected_order[1:]:
            send_key(ui, "t")
            self.assertEqual(ui.theme, theme_id)
            self.assertEqual(ui.mode, "browse")
            self.assertEqual(ui.message_level, "ok")
            self.assertIn(msr.THEME_LABELS[theme_id], ui.message)
            self.assertIn("已保存", ui.message)
            saved = msr.load_settings(self.settings_path)
            self.assertEqual(saved["theme"], theme_id)
            self.assertEqual(saved["download_dir"], original_settings["download_dir"])
            self.assertEqual(saved["keep_me"], "value")

        send_key(ui, "T")
        self.assertEqual(ui.theme, "red")
        self.assertEqual(msr.load_settings(self.settings_path)["theme"], "red")
        restored_theme = msr._resolve_initial_theme(None, msr.load_settings(self.settings_path))
        restored = self.make_ui(make_ui_library(), theme=restored_theme)
        self.assertEqual(restored.theme, "red")
        self.assertEqual(self.make_ui(make_ui_library(), theme="粉色").theme, "pink")
        self.assertEqual(self.make_ui(make_ui_library(), theme="无效值").theme, "blue")

    def test_theme_key_save_failure_keeps_switched_theme_and_warns(self):
        # 把设置路径占成目录，迫使保存失败；UI 仍应临时应用新主题。
        self.settings_path.parent.mkdir(parents=True)
        self.settings_path.mkdir()
        send_key(self.ui, "t")
        self.assertEqual(self.ui.theme, "red")
        self.assertEqual(self.ui.message_level, "warn")
        self.assertIn("设置保存失败", self.ui.message)
        send_key(self.ui, "t")
        self.assertEqual(self.ui.theme, "pink")

    def test_theme_help_and_footer_are_visible(self):
        rendered = msr.screen_plain_text(msr.render_screen(self.ui, 100, 30))
        self.assertIn("t 切换主题", rendered)
        send_key(self.ui, "h")
        self.assertEqual(self.ui.mode, "help")
        rendered = msr.screen_plain_text(msr.render_screen(self.ui, 100, 30))
        self.assertIn("切换主题", rendered)
        self.assertIn("蓝色 / 红色 / 粉色 / 橙色 / 白色 / 绿色", rendered)

    # ---- header / project info ----

    def test_browse_header_omits_redundant_slogans_and_lists_info_hint(self):
        for library in (make_ui_library(), None):
            with self.subTest(library=library is not None):
                ui = self.make_ui(library)
                rendered = msr.screen_plain_text(msr.render_screen(ui, 100, 30))
                self.assertIn("MSR Audio Collector", rendered)
                self.assertIn("仅按 u 手动更新" if library is not None else "按 u 手动拉取官网目录", rendered)
                for removed in ("塞壬唱片音频采集", "塞壬唱片音频收集", "仅下载 WAV 原档", "仅下载WAV原档"):
                    self.assertNotIn(removed, rendered)
                narrow = msr.screen_plain_text(msr.render_screen(ui, 72, 20))
                # 最后四行依次为：状态、帮助行 1、帮助行 2、底部留白。72 列时两行帮助必须完整可见。
                help_rows = narrow.splitlines()[-3:-1]
                self.assertIn("? 帮助", help_rows[0])
                self.assertIn("i 信息", help_rows[1])
                self.assertNotIn("…", "".join(help_rows))

    def test_info_overlay_shows_ascii_version_author_disclaimer_and_close_keys(self):
        ui = self.ui
        self.assertEqual(msr.INFO_WORDMARK, ("Monster Siren Records", "Audio Collector"))
        self.assertEqual(
            msr.INFO_TAGLINE,
            "把属于塞壬唱片的音律，更便捷的存入你的本地曲库。",
        )
        self.assertEqual(msr.INFO_AUTHOR, "Karinnn")
        self.assertEqual(
            msr.INFO_DISCLAIMER,
            (
                ("免责声明：", "本工具是非官方粉丝作品，"),
                "仅供学习用途，请在24小时内删除，",
                ("", "与 HyperGryph、上海鹰角网络科技有限公司无关。"),
                ("", "音乐版权归上海鹰角网络科技有限公司和艺术家们所有。"),
            ),
        )
        send_key(ui, "i")
        self.assertEqual(ui.mode, "info")
        for width, height in ((72, 20), (100, 30)):
            with self.subTest(size=(width, height)):
                rows = msr.render_screen(ui, width, height)
                self.assertEqual(len(rows), height)
                self.assertEqual([msr.display_width("".join(t for _, t in row)) for row in rows], [width] * height)
                text = msr.screen_plain_text(rows)
                screen_lines = text.splitlines()
                self.assertEqual(len(msr.INFO_ART), 5)
                self.assertEqual(max(msr.display_width(line) for line in msr.INFO_ART), 34)
                for art_line in msr.INFO_ART:
                    self.assertIn(art_line, text)
                for art_index, wordmark in ((1, msr.INFO_WORDMARK[0]), (2, msr.INFO_WORDMARK[1])):
                    self.assertTrue(
                        any(msr.INFO_ART[art_index] in line and wordmark in line for line in screen_lines),
                        f"wordmark {wordmark!r} should sit beside the ASCII artwork",
                    )
                self.assertIn(msr.INFO_TAGLINE, text)
                self.assertIn("作者：Karinnn", text)
                self.assertIn("本工具是非官方粉丝作品", text)
                self.assertIn("仅供学习用途，请在24小时内删除，", text)
                self.assertIn("与 HyperGryph、上海鹰角网络科技有限公司无关。", text)
                self.assertIn("音乐版权归上海鹰角网络科技有限公司和艺术家们所有。", text)
                self.assertIn("按 Esc / Enter / i 返回", text)
                self.assertIn("关于 · MSR Audio Collector", text)
                version = f"v{msr.APP_VERSION}"
                self.assertIn(version, text)
                badge_styles = [style for row in rows for style, _ in row if style == "modal.badge"]
                self.assertEqual(badge_styles, ["modal.badge"])
                badge_text = "".join(piece for row in rows for style, piece in row if style == "modal.badge")
                self.assertEqual(badge_text, f" {version} ")
                self.assertTrue(any(msr.INFO_ART[3] in line and badge_text in line for line in screen_lines))

        # 信息页不响应列表导航；Esc / Enter / i / q 均可关闭，不会意外退出应用。
        cursor_before = ui.album_cursor
        send_key(ui, "j")
        self.assertEqual(ui.mode, "info")
        self.assertEqual(ui.album_cursor, cursor_before)
        send_key(ui, "escape", "\x1b")
        self.assertEqual(ui.mode, "browse")
        for opener, closer, data in (
            ("i", "escape", "\x1b"),
            ("I", "c-m", "\r"),
            ("i", "c-j", "\n"),
            ("i", "enter", ""),
            ("I", "i", "i"),
            ("i", "q", "q"),
        ):
            with self.subTest(opener=opener, closer=closer):
                self.assertIsNone(send_key(ui, opener))
                self.assertEqual(ui.mode, "info")
                self.assertIsNone(send_key(ui, closer, data))
                self.assertEqual(ui.mode, "browse")

    # ---- selection / navigation ----

    def test_selection_tracks_albums_and_all_scopes(self):
        ui = self.ui
        send_key(ui, " ")
        self.assertEqual(ui.selected, {"100001", "100002"})
        self.assertEqual(ui.album_mark(ui.library.albums[0]), "[x]")
        send_key(ui, " ")
        self.assertEqual(ui.selected, set())
        send_key(ui, "down")
        self.assertEqual(ui.current_album().cid, "0002")
        send_key(ui, " ")
        self.assertEqual(ui.selected, {"200001", "200002"})
        send_key(ui, "up")
        # 专辑面板按 a 全选所有匹配专辑
        send_key(ui, "a")
        self.assertEqual(len(ui.selected), 4)
        send_key(ui, "a")
        self.assertEqual(ui.selected, set())
        # 切到曲目面板
        send_key(ui, "tab")
        self.assertEqual(ui.focus, "tracks")
        send_key(ui, "down")
        send_key(ui, " ")
        self.assertEqual(ui.selected, {"100002"})
        self.assertEqual(ui.album_mark(ui.library.albums[0]), "[~]")
        send_key(ui, "a")  # 当前专辑全选
        self.assertEqual(ui.selected, {"100001", "100002"})
        send_key(ui, "a")  # 当前专辑取消全选
        self.assertEqual(ui.selected, set())
        send_key(ui, " ")  # cursor 仍在第二首
        send_key(ui, "tab")
        send_key(ui, "c")
        self.assertEqual(ui.selected, set())
        self.assertIn("清空", ui.message)

    def test_navigation_clamps_and_page_keys(self):
        ui = self.ui
        send_key(ui, "up")
        self.assertEqual(ui.album_cursor, 0)
        send_key(ui, "end")
        self.assertEqual(ui.album_cursor, 1)
        send_key(ui, "down")
        self.assertEqual(ui.album_cursor, 1)
        send_key(ui, "home")
        self.assertEqual(ui.album_cursor, 0)
        send_key(ui, "tab")
        send_key(ui, "pagedown")
        self.assertGreaterEqual(ui.track_cursor, 1)
        send_key(ui, "home")
        self.assertEqual(ui.track_cursor, 0)

    def test_filter_albums_by_name_artist_and_song(self):
        ui = self.ui
        send_key(ui, "/")
        self.assertEqual(ui.mode, "input")
        self.assertEqual(ui.input_kind, "search")
        self.assertEqual(ui.input_target, "albums")
        type_text(ui, "night")
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.mode, "browse")
        self.assertEqual([a.cid for a in ui.filtered_albums()], ["0002"])
        self.assertEqual(ui.current_album().cid, "0002")
        self.assertEqual([s.name for _, s in ui.filtered_tracks()], ["Night of Stars", "Morning"])
        # 多个关键词 AND；匹配艺人
        send_key(ui, "/")
        self.assertEqual(ui.input_text, "night")
        send_key(ui, "c-u")
        type_text(ui, "artist b morning")
        send_key(ui, "c-m", "\r")
        self.assertEqual([a.cid for a in ui.filtered_albums()], ["0002"])
        # 曲目面板搜索；原始曲号保留
        send_key(ui, "tab")
        send_key(ui, "/")
        type_text(ui, "night")
        send_key(ui, "c-m", "\r")
        tracks = ui.filtered_tracks()
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0][0], 1)
        self.assertEqual(tracks[0][1].cid, "200001")
        send_key(ui, "escape", "\x1b")
        self.assertEqual(ui.track_filter, "")
        self.assertEqual(ui.album_filter, "artist b morning")
        send_key(ui, "escape", "\x1b")
        self.assertEqual(ui.album_filter, "")
        self.assertEqual(len(ui.filtered_albums()), 2)

    def test_empty_filter_results_are_safe(self):
        ui = self.ui
        send_key(ui, "/")
        type_text(ui, "no-such-album")
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.filtered_albums(), [])
        self.assertIsNone(ui.current_album())
        send_key(ui, " ")
        self.assertEqual(ui.selected, set())
        rows = msr.render_screen(ui, 80, 24)
        text = msr.screen_plain_text(rows)
        self.assertIn("没有匹配的专辑", text)
        self.assertIn("请在左侧选择一张专辑", text)
        send_key(ui, "escape", "\x1b")
        self.assertEqual(len(ui.filtered_albums()), 2)
        self.assertEqual(ui.album_cursor, 0)
        # 曲目面板无匹配
        send_key(ui, "tab")
        send_key(ui, "/")
        type_text(ui, "zzzz")
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.filtered_tracks(), [])
        self.assertIn("没有匹配的曲目", msr.screen_plain_text(msr.render_screen(ui, 80, 24)))

    # ---- input ----

    def test_directory_input_replaces_prefill_persists_settings(self):
        ui = self.ui
        msr.render_screen(ui, 80, 24)
        self.assertEqual(ui.page_rows, 14)
        send_key(ui, "d")
        self.assertEqual(ui.mode, "input")
        self.assertEqual(ui.input_kind, "dir")
        self.assertEqual(ui.input_text, str(self.out_dir))
        self.assertTrue(ui.input_prefilled)
        new_dir = self.tmp / "新目录" / "wav"
        type_text(ui, str(new_dir))
        self.assertEqual(ui.input_text, str(new_dir))  # 输入直接替换预填值，而非追加
        self.assertFalse(ui.input_prefilled)
        send_key(ui, "c-h", "\x08")
        self.assertEqual(ui.input_text, str(new_dir)[:-1])
        type_text(ui, "v")
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.mode, "browse")
        self.assertEqual(ui.download_dir, new_dir.resolve())
        self.assertTrue(new_dir.is_dir())
        self.assertEqual(msr.load_settings(self.settings_path)["download_dir"], str(new_dir.resolve()))
        self.assertIn("下载目录已设为", ui.message)
        # 空目录报错、留在输入模态
        send_key(ui, "d")
        send_key(ui, "c-u")
        self.assertEqual(ui.input_text, "")
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.mode, "input")
        self.assertIn("不能为空", ui.input_error)
        send_key(ui, "escape", "\x1b")
        self.assertEqual(ui.mode, "browse")
        # 文件路径不能作为下载目录
        file_path = self.tmp / "plain.txt"
        file_path.write_text("x", encoding="utf-8")
        send_key(ui, "d")
        type_text(ui, str(file_path))
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.mode, "input")
        self.assertIn("是一个文件", ui.input_error)
        send_key(ui, "escape", "\x1b")

    def test_dir_input_prefilled_backspace_clears(self):
        ui = self.ui
        send_key(ui, "d")
        send_key(ui, "backspace", "\x7f")
        send_key(ui, "backspace", "\x7f")
        self.assertEqual(ui.input_text, "")
        type_text(ui, "x:")
        self.assertEqual(ui.input_text, "x:")
        send_key(ui, "escape", "\x1b")
        self.assertEqual(ui.mode, "browse")
        self.assertEqual(ui.download_dir, self.out_dir)  # 取消不改

    # ---- confirm / download flow ----

    def test_confirm_requires_selection_and_can_cancel(self):
        ui = self.ui
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.mode, "browse")
        self.assertIn("还没有选择歌曲", ui.message)
        send_key(ui, " ")
        send_key(ui, "c-m", "\r")
        self.assertEqual(ui.mode, "confirm")
        self.assertEqual(len(ui.pending_tasks), 2)
        self.assertTrue(ui.pending_tasks[0].dest.exists() is False)
        rows = msr.render_screen(ui, 100, 30)
        self.assertEqual(len(rows), 30)
        self.assertIn("确认下载", msr.screen_plain_text(rows))
        send_key(ui, "escape", "\x1b")
        self.assertEqual(ui.mode, "browse")
        self.assertEqual(ui.pending_tasks, [])
        self.assertEqual(ui.selected, {"100001", "100002"})

    def test_download_flow_success_then_skip(self):
        with AudioServer(make_wav(120_000, seed=5)) as server:
            client = FakeAudioClient(server.base_url)
            ui = self.make_ui(make_ui_library(), client_factory=lambda: client)
            self.ui = ui
            send_key(ui, " ")
            send_key(ui, "c-m", "\r")
            self.assertEqual(ui.mode, "confirm")
            send_key(ui, "c-m", "\r")
            self.assertEqual(ui.mode, "downloading")
            self.assertIsNotNone(ui.manager)
            deadline = time.monotonic() + 10
            while ui.manager is not None and not ui.manager.is_finished and time.monotonic() < deadline:
                rows = msr.render_screen(ui, 100, 30)
                self.assertEqual(len(rows), 30)
                time.sleep(0.01)
            self.assertIsNotNone(ui.manager)
            self.assertTrue(ui.manager.is_finished)
            self.assertEqual(ui.manager.counts(), {"done": 2})
            rows = msr.render_screen(ui, 80, 24)
            self.assertEqual(len(rows), 24)
            text = msr.screen_plain_text(rows)
            self.assertIn("下载结果", text)
            self.assertIn("完成 2", text)
            self.assertIn("已结束", text)
            self.assertTrue((self.out_dir / "Album One" / "01 - First Song.wav").exists())
            self.assertTrue((self.out_dir / "Album One" / "02 - Second Song.wav").exists())
            send_key(ui, "c-m", "\r")
            self.assertEqual(ui.mode, "browse")
            self.assertIsNone(ui.manager)
            self.assertIn("下载结束：完成 2", ui.message)
            # 再下载一次：两个文件都已存在 -> 全部跳过
            send_key(ui, "c-m", "\r")  # confirm
            send_key(ui, "c-m", "\r")  # start
            self.assertEqual(ui.mode, "downloading")
            deadline = time.monotonic() + 5
            while ui.manager is not None and not ui.manager.is_finished and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(ui.manager.counts(), {"skipped": 2})
            send_key(ui, "escape", "\x1b")
            self.assertEqual(ui.mode, "browse")
            self.assertIn("跳过 2", ui.message)

    def test_failed_download_visible_then_return(self):
        # 音频地址返回 HTML -> 失败；失败项保留在结果列表中
        with AudioServer(make_wav(100_000)) as server:
            server.state.always_html = True
            client = FakeAudioClient(server.base_url)
            ui = self.make_ui(make_ui_library(), client_factory=lambda: client)
            self.ui = ui
            send_key(ui, "tab")
            send_key(ui, " ")
            send_key(ui, "c-m", "\r")
            send_key(ui, "c-m", "\r")
            self.assertEqual(ui.mode, "downloading")
            # 缩短重试等待以加快测试
            original = msr.download_one
            deadline = time.monotonic() + 15
            while ui.manager is not None and not ui.manager.is_finished and time.monotonic() < deadline:
                # 在首次等待前无法改参数：这里用轮询等待真实退避；上限 15 秒
                msr.render_screen(ui, 80, 24)
                time.sleep(0.05)
            self.assertTrue(ui.manager.is_finished)
            self.assertEqual(ui.manager.counts(), {"failed": 1})
            text = msr.screen_plain_text(msr.render_screen(ui, 100, 30))
            self.assertIn("失败", text)
            send_key(ui, "q")
            self.assertEqual(ui.mode, "browse")
            self.assertIn("失败 1", ui.message)

    # ---- metadata update flow ----

    def test_update_index_via_u_key_writes_snapshot_and_keeps_selection(self):
        lib = make_ui_library()
        ui = self.make_ui(lib, client_factory=lambda: FakeIndexClient(fail={"0002"}))
        self.ui = ui
        ui.selected = {"000001", "gone-cid"}
        send_key(ui, "u")
        self.assertEqual(ui.mode, "updating")
        self.assertTrue(self.wait_for(lambda: ui.mode == "browse"))
        self.assertIsNotNone(ui.library)
        self.assertEqual(len(ui.library.albums), 4)
        self.assertEqual(ui.library.song_count, 4)
        self.assertIn("索引已更新", ui.message)
        saved = msr.load_index(self.index_path)
        self.assertEqual(saved.to_dict(), ui.library.to_dict())
        # 仍存在的 cid 保留选择，失效的去掉
        self.assertEqual(ui.selected, {"000001"})
        self.assertEqual(ui.album_cursor, 0)
        self.assertIn("1 张专辑详情获取失败", ui.message)

    def test_update_failure_keeps_existing_index(self):
        class FailingClient(FakeIndexClient):
            def fetch_albums(self):
                raise msr.MsrApiError("网络不可用（测试）")

        lib = make_ui_library()
        msr.save_index(self.index_path, lib)
        before = self.index_path.read_bytes()
        ui = self.make_ui(lib, client_factory=lambda: FailingClient())
        self.ui = ui
        send_key(ui, "u")
        self.assertTrue(self.wait_for(lambda: ui.mode == "browse"))
        self.assertIn("更新失败", ui.message)
        self.assertIn("网络不可用", ui.message)
        self.assertEqual(self.index_path.read_bytes(), before)
        self.assertEqual(ui.library.to_dict(), lib.to_dict())

    # ---- rendering ----

    def test_render_all_modes_at_multiple_sizes(self):
        ui = self.ui
        sizes = [(72, 20), (80, 24), (100, 30), (160, 45)]

        def assert_shape(label):
            for w, h in sizes:
                rows = msr.render_screen(ui, w, h)
                self.assertEqual(len(rows), h, f"{label} {w}x{h} rows")
                widths = [msr.display_width("".join(text for _, text in row)) for row in rows]
                self.assertEqual(widths, [w] * h, f"{label} {w}x{h} widths")
                text = msr.screen_plain_text(rows)
                self.assertNotIn("渲染出错", text, label)
            # 过小窗口
            small = msr.render_screen(ui, 60, 15)
            self.assertEqual(len(small), 15)
            self.assertTrue(all(msr.display_width("".join(t for _, t in r)) == 60 for r in small))
            self.assertIn("终端窗口太小", msr.screen_plain_text(small))

        assert_shape("browse")
        ui.selected = {"100001"}
        assert_shape("browse-selected")
        ui.focus = "tracks"
        assert_shape("browse-tracks")

        for kind in ("help", "info", "confirm", "input"):
            if kind == "help":
                send_key(ui, "?")
            elif kind == "info":
                send_key(ui, "i")
            elif kind == "confirm":
                ui.focus = "albums"
                ui._open_confirm()
            else:
                ui.mode = "browse"
                send_key(ui, "d")
            self.assertEqual(ui.mode, kind)
            assert_shape(kind)
            ui.mode = "browse"
            ui.pending_tasks = []
            ui.input_error = ""

        # 空索引浏览界面
        empty_ui = self.make_ui(None)
        self.ui = empty_ui
        assert_shape("no-index")
        self.assertIn("尚未建立", msr.screen_plain_text(msr.render_screen(empty_ui, 80, 24)))

        # 更新模态：使用尚未启动的 BackgroundUpdate 对象
        ui.mode = "updating"
        ui.updater = msr.BackgroundUpdate(lambda: FakeIndexClient())
        assert_shape("updating")
        ui.updater = None
        ui.mode = "browse"

    def test_render_download_view_shapes_with_tasks(self):
        # 用已存在于本地的任务对象模拟各个状态
        tasks = []
        statuses = [("done", 1000, 1000), ("downloading", 500, 1000), ("pending", 0, 0),
                    ("failed", 300, 1000), ("cancelled", 200, 1000), ("skipped", 700, 700),
                    ("retrying", 300, 1000)]
        for i, (status, done, total) in enumerate(statuses):
            t = msr.DownloadTask(
                cid=f"10000{i}", song_name=f"曲目 {i} " + "长" * 20, album_cid="0001", album_name="Album One",
                track_number=i + 1, rel_path=Path("a") / f"{i}.wav", dest=self.out_dir / f"{i}.wav",
                status=status, done_bytes=done, total_bytes=total, error="HTTP 503" if status == "failed" else "",
            )
            tasks.append(t)
        manager = msr.DownloadManager([], msr.MsrClient())
        manager.tasks = tasks
        manager.finished_event.clear()
        ui = self.ui
        ui.manager = manager
        ui.mode = "downloading"
        widths = []
        for w, h in [(72, 20), (80, 24), (100, 30), (160, 45)]:
            rows = msr.render_screen(ui, w, h)
            self.assertEqual(len(rows), h, f"{w}x{h}")
            widths = [msr.display_width("".join(t for _, t in r)) for r in rows]
            self.assertEqual(widths, [w] * h)
            text = msr.screen_plain_text(rows)
            self.assertIn("下载任务", text)
            self.assertIn("失败", text)
            for i in range(1, 7):
                send_key(ui, "down")
            self.assertGreaterEqual(ui.dl_cursor, 1)
        # 模拟结束
        manager.finished_event.set()
        rows = msr.render_screen(ui, 100, 30)
        self.assertEqual(len(rows), 30)
        self.assertIn("下载结果", msr.screen_plain_text(rows))
        ui.manager = None
        ui.mode = "browse"

    def test_prompt_toolkit_headless_app_flow(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        ui = self.ui
        with create_pipe_input() as inp:
            app = msr.build_app(ui, input=inp, output=DummyOutput())
            errors: list[BaseException] = []

            def run():
                try:
                    app.run()
                except BaseException as exc:  # pragma: no cover - 仅失败时走这里
                    errors.append(exc)

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                time.sleep(0.25)
                self.assertTrue(thread.is_alive())
                self.assertEqual(app.style.get_attrs_for_style_str("class:cursor").bgcolor, "38bdf8")
                inp.send_text("t")
                deadline = time.monotonic() + 2.0
                while ui.theme == "blue" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(ui.theme, "red")
                self.assertEqual(app.style.get_attrs_for_style_str("class:cursor").bgcolor, "f43f5e")
                self.assertEqual(app.style.get_attrs_for_style_str("class:banner").bgcolor, "f43f5e")
                inp.send_text("i")
                deadline = time.monotonic() + 2.0
                while ui.mode != "info" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(ui.mode, "info")
                inp.send_text("i")
                deadline = time.monotonic() + 2.0
                while ui.mode != "browse" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(ui.mode, "browse")
                inp.send_text("j q")
                thread.join(timeout=6)
            finally:
                if thread.is_alive():
                    try:
                        app.exit(exception=SystemExit("test forced exit"))
                    except Exception:
                        pass
                    thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(ui.album_cursor, 1)
            self.assertEqual(ui.selected, {"200001", "200002"})
            self.assertEqual(msr.load_settings(self.settings_path)["theme"], "red")


class StartupSplashTests(unittest.TestCase):
    def test_startup_art_is_static_pure_ascii(self):
        self.assertEqual(len(msr.INFO_ART), 5)
        self.assertEqual(max(msr.display_width(line) for line in msr.INFO_ART), 34)
        self.assertTrue(msr.INFO_ART[0].startswith(" __"))
        for line in msr.INFO_ART:
            self.assertTrue(all(32 <= ord(ch) <= 126 for ch in line))
        for line in (msr.STARTUP_TAGLINE, msr.STARTUP_COMPACT_TAGLINE):
            self.assertTrue(all(32 <= ord(ch) <= 126 for ch in line))
        # 启动画与信息弹窗共用同一份 MSR 字标，而不是另维护一套字体。
        self.assertFalse(hasattr(msr, "STARTUP_ART"))
        # 不能悄悄依赖设计阶段用过的 pyfiglet。
        self.assertNotIn("pyfiglet", sys.modules)

    def test_wide_startup_splash_is_fully_centered(self):
        art_width = max(msr.display_width(line) for line in msr.INFO_ART)
        content_height = len(msr.INFO_ART) + 3
        for columns, rows in [(118, 34), (80, 24), (70, 14), (43, 8)]:
            with self.subTest(size=(columns, rows)):
                screen = msr.render_startup_splash(columns, rows)
                self.assertEqual(len(screen), rows)
                self.assertTrue(all(msr.display_width(line) == columns for line in screen))
                top = (rows - content_height) // 2
                self.assertTrue(all(not line.strip() for line in screen[:top]))
                self.assertTrue(all(not line.strip() for line in screen[top + content_height:]))
                left = (columns - art_width) // 2
                for index, raw in enumerate(msr.INFO_ART):
                    expected = (" " * left + raw).ljust(columns)
                    self.assertEqual(screen[top + index], expected)
                tagline = msr.STARTUP_TAGLINE
                tag_left = (columns - msr.display_width(tagline)) // 2
                self.assertFalse(screen[top + len(msr.INFO_ART)].strip())
                self.assertEqual(screen[top + len(msr.INFO_ART) + 1], (" " * tag_left + tagline).ljust(columns))
                version = f"v{msr.APP_VERSION}"
                ver_left = (columns - msr.display_width(version)) // 2
                self.assertEqual(screen[top + len(msr.INFO_ART) + 2], (" " * ver_left + version).ljust(columns))
                # 整块内容上下留白相等或最多相差一行；左右严格对中。
                self.assertLessEqual(abs(top - (rows - top - content_height)), 1)

    def test_compact_startup_splash_uses_same_art_with_short_tagline(self):
        for columns, rows in [(42, 12), (40, 12), (36, 8)]:
            with self.subTest(size=(columns, rows)):
                screen = msr.render_startup_splash(columns, rows)
                self.assertEqual(len(screen), rows)
                self.assertTrue(all(msr.display_width(line) == columns for line in screen))
                content_height = len(msr.INFO_ART) + 3
                top = (rows - content_height) // 2
                width = max(msr.display_width(line) for line in msr.INFO_ART)
                left = (columns - width) // 2
                for index, raw in enumerate(msr.INFO_ART):
                    self.assertEqual(screen[top + index], (" " * left + raw).ljust(columns))
                # 窄屏只缩短副标题，字标仍是信息弹窗里的同一份 MSR。
                self.assertNotIn(msr.STARTUP_TAGLINE, "\n".join(screen))
                tagline = msr.STARTUP_COMPACT_TAGLINE
                tag_left = (columns - msr.display_width(tagline)) // 2
                self.assertEqual(screen[top + len(msr.INFO_ART) + 1], (" " * tag_left + tagline).ljust(columns))

    def test_tiny_terminal_falls_back_without_overflow(self):
        for columns, rows in [(35, 10), (20, 4), (17, 2), (10, 2), (3, 1), (1, 1), (1, 5)]:
            with self.subTest(size=(columns, rows)):
                screen = msr.render_startup_splash(columns, rows)
                self.assertEqual(len(screen), rows)
                self.assertTrue(all(msr.display_width(line) == columns for line in screen))
                visible = [line.strip() for line in screen if line.strip()]
                self.assertTrue(visible)
                for line in visible:
                    self.assertNotIn("\n", line)
                    self.assertLessEqual(msr.display_width(line), columns)
                    self.assertEqual(line, line.strip())
        self.assertEqual(msr.render_startup_splash(20, 1)[0].strip(), msr.APP_NAME.upper())
        self.assertIn(msr.APP_VERSION, "\n".join(msr.render_startup_splash(20, 4)))

    def test_splash_version_and_centering_follow_arguments(self):
        plain = msr.render_startup_splash(80, 24, version="9.8.7")
        self.assertTrue(any(line.strip() == "v9.8.7" for line in plain))
        self.assertFalse(any(line.strip() == f"v{msr.APP_VERSION}" for line in plain))
        # 奇数余量取 floor：内容位于上半部但只多一行留白在下方。
        short = msr.render_startup_splash(36, 9)
        visible = [i for i, line in enumerate(short) if line.strip()]
        self.assertEqual(visible[0], 0)
        self.assertEqual(visible[-1], 7)

    def test_paint_uses_theme_color_truecolor_and_restore_is_clean(self):
        buf = io.StringIO()
        started = msr._paint_startup_splash("pink", stream=buf, terminal_size=(80, 24))
        self.assertIsInstance(started, float)
        output = buf.getvalue()
        pink = msr._THEME_TOKENS["pink"]
        background = msr._ansi_background(pink["bg"])
        self.assertTrue(output.startswith("\x1b[?1049h\x1b[?25l" + background + "\x1b[2J\x1b[H"))
        self.assertNotIn("\x1b[?1049l", output)
        self.assertIn(background + "\x1b[38;2;244;114;182m", output)  # accent：MSR 字标
        self.assertIn("\x1b[1m" + background + "\x1b[38;2;249;168;212m", output)  # accent_light：副标题加粗
        self.assertIn(background + msr._ansi_foreground(pink["dim"]), output)
        self.assertIn(msr.INFO_ART[0].rstrip(), output)
        self.assertIn(msr.STARTUP_TAGLINE, output)
        self.assertNotIn("Monster Siren Records\r", output)
        self.assertTrue(output.endswith("\x1b[0m"))
        buf.truncate(0)
        buf.seek(0)
        msr._restore_startup_terminal(stream=buf)
        self.assertEqual(buf.getvalue(), "\x1b[0m\x1b[?25h\x1b[?1049l")

    def test_splash_background_matches_each_tui_theme(self):
        for theme in msr.THEME_ORDER:
            with self.subTest(theme=theme):
                palette = msr._THEME_TOKENS[theme]
                background = msr._ansi_background(palette["bg"])
                # 与 prompt_toolkit 中 TUI 根样式（base）实际解析出的背景一致。
                attrs = msr._make_prompt_style(theme).get_attrs_for_style_str("class:base")
                self.assertEqual(attrs.bgcolor, palette["bg"].lstrip("#"))
                self.assertEqual(
                    background,
                    "\x1b[48;2;{};{};{}m".format(
                        *[int(palette["bg"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)]
                    ),
                )
                buf = io.StringIO()
                msr._paint_startup_splash(theme, stream=buf, terminal_size=(80, 24))
                output = buf.getvalue()
                visible_rows = sum(
                    1 for _, text in msr._startup_splash_rows(80, 24) if text.strip()
                )
                self.assertIn("\x1b[?1049h\x1b[?25l" + background + "\x1b[2J\x1b[H", output)
                # 全屏清屏前先设底色，每个非空内容行也带同一底色。
                self.assertEqual(output.count(background), visible_rows + 1)

    def test_splash_hold_uses_elapsed_initialization_time(self):
        with mock.patch.object(msr.time, "monotonic", return_value=10.5), \
                mock.patch.object(msr.time, "sleep") as sleep:
            msr._wait_startup_splash(10.0, 0.8)
            sleep.assert_called_once()
            self.assertAlmostEqual(sleep.call_args.args[0], 0.3, places=6)
        with mock.patch.object(msr.time, "monotonic", return_value=11.0), \
                mock.patch.object(msr.time, "sleep") as sleep:
            msr._wait_startup_splash(10.0, 0.8)
            sleep.assert_not_called()
        with mock.patch.object(msr.time, "sleep") as sleep:
            msr._wait_startup_splash(None)
            msr._wait_startup_splash(10.0, 0.0)
            sleep.assert_not_called()

    def test_run_tui_handoff_order_and_cleanup(self):
        events: list[object] = []
        fake_ui = mock.MagicMock()
        fake_ui.shutdown.side_effect = lambda: events.append("shutdown")
        fake_app = mock.MagicMock()
        fake_app.run.side_effect = lambda: events.append("run")
        fake_in = SimpleNamespace(isatty=lambda: True)
        fake_out = SimpleNamespace(isatty=lambda: True)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(msr.sys, "stdin", fake_in), \
                mock.patch.object(msr.sys, "stdout", fake_out), \
                mock.patch.object(msr, "load_index", return_value=None) as load_index, \
                mock.patch.object(msr, "load_settings", return_value={"theme": "green"}), \
                mock.patch.object(msr, "_paint_startup_splash", side_effect=lambda t: events.append(("paint", t)) or 1.0) as paint, \
                mock.patch.object(msr, "CollectorUI", return_value=fake_ui) as ui_cls, \
                mock.patch.object(msr, "build_app", side_effect=lambda u: events.append("build") or fake_app), \
                mock.patch.object(msr, "_wait_startup_splash", side_effect=lambda t: events.append(("wait", t))), \
                mock.patch.object(msr, "_restore_startup_terminal", side_effect=lambda: events.append("restore")) as restore:
            code = msr.run_tui(data_dir=Path(tmp), theme=None)
        self.assertEqual(code, 0)
        self.assertEqual(events, [("paint", "green"), "build", ("wait", 1.0), "restore", "run", "shutdown"])
        paint.assert_called_once_with("green")
        restore.assert_called_once_with()
        ui_cls.assert_called_once()
        self.assertEqual(ui_cls.call_args.kwargs["theme"], "green")
        load_index.assert_called_once()
        fake_app.run.assert_called_once_with()

    def test_run_tui_restores_terminal_if_initialization_fails(self):
        fake_ui = mock.MagicMock()
        fake_in = SimpleNamespace(isatty=lambda: True)
        fake_out = SimpleNamespace(isatty=lambda: True)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(msr.sys, "stdin", fake_in), \
                mock.patch.object(msr.sys, "stdout", fake_out), \
                mock.patch.object(msr, "load_index", return_value=None), \
                mock.patch.object(msr, "load_settings", return_value={}), \
                mock.patch.object(msr, "_paint_startup_splash", return_value=1.0), \
                mock.patch.object(msr, "CollectorUI", return_value=fake_ui), \
                mock.patch.object(msr, "build_app", side_effect=RuntimeError("boom")), \
                mock.patch.object(msr, "_restore_startup_terminal") as restore:
            with self.assertRaisesRegex(RuntimeError, "boom"):
                msr.run_tui(data_dir=Path(tmp))
        restore.assert_called_once_with()
        fake_ui.shutdown.assert_called_once_with()


if __name__ == "__main__":
    unittest.main(verbosity=2)
