"""ポリシーに適合した地図タイル取得と TkinterMapView 統合。"""

from __future__ import annotations

import io
import math
import queue
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional
from urllib.parse import urlparse

import requests
import tkintermapview
from PIL import Image, ImageTk

from app_metadata import APP_USER_AGENT, OSM_TILE_URL


DEFAULT_CACHE_SECONDS = 7 * 24 * 60 * 60
MAX_MEMORY_TILES = 256


class TileRequestError(RuntimeError):
    """タイル取得に失敗したことを、HTTP情報付きで表す例外。"""

    def __init__(
        self,
        message: str,
        *,
        url: str,
        status_code: Optional[int] = None,
    ) -> None:
        self.url = url
        self.status_code = status_code
        super().__init__(message)

    def user_message(self) -> str:
        host = urlparse(self.url).hostname or "不明なタイルサーバー"
        if self.status_code == 403:
            return (
                f"地図タイルへのアクセスが拒否されました (HTTP 403, {host})。"
                "タイルサーバーの利用条件または遮断状況を確認してください。"
            )
        if self.status_code == 429:
            return (
                f"地図タイルの要求回数が制限されました (HTTP 429, {host})。"
                "しばらく待ってから再読み込みしてください。"
            )
        if self.status_code is not None:
            return (
                f"地図タイルを取得できませんでした "
                f"(HTTP {self.status_code}, {host})。{self}"
            )
        return f"地図タイルを取得できませんでした ({host})。{self}"


@dataclass(frozen=True)
class TileFetchResult:
    """描画用の画像と、再利用可能な期限。no-store の期限は None。"""

    image_data: bytes
    expires_at: Optional[float]


@dataclass(frozen=True)
class TileCacheEntry:
    """SQLiteに保存された1枚のタイルと再検証用メタデータ。"""

    url: str
    zoom: int
    x: int
    y: int
    image_data: bytes
    fetched_at: float
    expires_at: float
    etag: Optional[str]
    last_modified: Optional[str]
    content_type: str
    cache_control: Optional[str]
    expires_header: Optional[str]


def is_official_osm_tile_url(tile_server_url: str) -> bool:
    """公式OSM標準タイルURLと完全一致する場合だけTrueを返す。"""

    return tile_server_url.strip() == OSM_TILE_URL


def validate_tile_server_url(tile_server_url: str) -> str:
    """URLテンプレートを検証し、正規化した文字列を返す。"""

    normalized = tile_server_url.strip()
    if not normalized:
        raise ValueError("タイルサーバーURLを入力してください")

    for placeholder in ("{z}", "{x}", "{y}"):
        if placeholder not in normalized:
            raise ValueError(
                "タイルサーバーURLには {z}、{x}、{y} が必要です"
            )

    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("タイルサーバーURLは有効なHTTP(S) URLにしてください")

    hostname = parsed.hostname.lower()
    is_osm_standard_host = (
        hostname == "tile.openstreetmap.org"
        or hostname.endswith(".tile.openstreetmap.org")
    )
    if is_osm_standard_host and normalized != OSM_TILE_URL:
        raise ValueError(
            "OpenStreetMap標準タイルは "
            f"{OSM_TILE_URL} を使用してください"
        )

    return normalized


def _get_header(headers: Mapping[str, str], name: str) -> Optional[str]:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _parse_cache_control(value: Optional[str]) -> dict[str, Optional[int] | bool]:
    parsed: dict[str, Optional[int] | bool] = {
        "max_age": None,
        "no_cache": False,
        "no_store": False,
    }
    if not value:
        return parsed

    for raw_directive in value.split(","):
        directive = raw_directive.strip()
        name, separator, raw_value = directive.partition("=")
        lower_name = name.strip().lower()
        if lower_name == "no-cache":
            parsed["no_cache"] = True
        elif lower_name == "no-store":
            parsed["no_store"] = True
        elif lower_name == "max-age" and separator:
            try:
                parsed["max_age"] = max(0, int(raw_value.strip().strip('"')))
            except ValueError:
                continue
    return parsed


def _calculate_expiry(headers: Mapping[str, str], now: float) -> tuple[float, bool]:
    cache_control = _get_header(headers, "Cache-Control")
    directives = _parse_cache_control(cache_control)
    if directives["no_store"]:
        return now, False
    if directives["no_cache"]:
        return now, True

    max_age = directives["max_age"]
    if isinstance(max_age, int):
        age_value = _get_header(headers, "Age")
        try:
            age = max(0, int(age_value)) if age_value is not None else 0
        except ValueError:
            age = 0
        return now + max(0, max_age - age), True

    expires_value = _get_header(headers, "Expires")
    if expires_value:
        try:
            expires_at = parsedate_to_datetime(expires_value).timestamp()
            return expires_at, True
        except (TypeError, ValueError, OverflowError):
            pass

    return now + DEFAULT_CACHE_SECONDS, True


class TileCache:
    """HTTPキャッシュ情報を保持するタイル専用SQLiteストア。"""

    def __init__(self, database_path: Path) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # sqlite3の接続コンテキストはcommit/rollbackだけを行うため、明示closeする。
        with closing(sqlite3.connect(self.database_path, timeout=5.0)) as connection:
            with connection:
                yield connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS tile_http_cache (
                    url TEXT PRIMARY KEY,
                    zoom INTEGER NOT NULL,
                    x INTEGER NOT NULL,
                    y INTEGER NOT NULL,
                    image_data BLOB NOT NULL,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    content_type TEXT NOT NULL,
                    cache_control TEXT,
                    expires_header TEXT
                )
                """
            )

    def get(self, url: str) -> Optional[TileCacheEntry]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT url, zoom, x, y, image_data, fetched_at, expires_at,
                       etag, last_modified, content_type, cache_control,
                       expires_header
                FROM tile_http_cache
                WHERE url = ?
                """,
                (url,),
            ).fetchone()
        if row is None:
            return None
        return TileCacheEntry(*row)

    def put(self, entry: TileCacheEntry) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO tile_http_cache (
                    url, zoom, x, y, image_data, fetched_at, expires_at,
                    etag, last_modified, content_type, cache_control,
                    expires_header
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    zoom = excluded.zoom,
                    x = excluded.x,
                    y = excluded.y,
                    image_data = excluded.image_data,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at,
                    etag = excluded.etag,
                    last_modified = excluded.last_modified,
                    content_type = excluded.content_type,
                    cache_control = excluded.cache_control,
                    expires_header = excluded.expires_header
                """,
                (
                    entry.url,
                    entry.zoom,
                    entry.x,
                    entry.y,
                    entry.image_data,
                    entry.fetched_at,
                    entry.expires_at,
                    entry.etag,
                    entry.last_modified,
                    entry.content_type,
                    entry.cache_control,
                    entry.expires_header,
                ),
            )

    def delete(self, url: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "DELETE FROM tile_http_cache WHERE url = ?",
                (url,),
            )


class TileHttpClient:
    """識別、同時実行制限、再検証を行うHTTPタイルクライアント。"""

    def __init__(
        self,
        cache_path: Path,
        *,
        user_agent: str = APP_USER_AGENT,
        max_concurrency: int = 4,
        connect_timeout: float = 5.0,
        read_timeout: float = 15.0,
        session_factory: Callable[[], requests.Session] = requests.Session,
        now: Callable[[], float] = time.time,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrencyは1以上にしてください")
        self.cache = TileCache(cache_path)
        self.user_agent = user_agent
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self._session_factory = session_factory
        self._now = now
        self._semaphore = threading.BoundedSemaphore(max_concurrency)
        self._thread_local = threading.local()
        self._tile_locks: dict[str, threading.Lock] = {}
        self._tile_locks_guard = threading.Lock()

    def _get_session(self) -> requests.Session:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = self._session_factory()
            self._thread_local.session = session
        return session

    def _get_tile_lock(self, url: str) -> threading.Lock:
        with self._tile_locks_guard:
            lock = self._tile_locks.get(url)
            if lock is None:
                lock = threading.Lock()
                self._tile_locks[url] = lock
            return lock

    @staticmethod
    def _build_url(tile_server_url: str, zoom: int, x: int, y: int) -> str:
        template = validate_tile_server_url(tile_server_url)
        return (
            template.replace("{z}", str(zoom))
            .replace("{x}", str(x))
            .replace("{y}", str(y))
        )

    @staticmethod
    def _validate_image(image_data: bytes, content_type: str, url: str) -> None:
        if not content_type.lower().startswith("image/"):
            raise TileRequestError(
                f"画像ではない応答を受信しました ({content_type or 'Content-Typeなし'})",
                url=url,
            )
        try:
            with Image.open(io.BytesIO(image_data)) as image:
                image.verify()
        except (OSError, ValueError) as error:
            raise TileRequestError(
                "タイル画像を読み取れませんでした",
                url=url,
            ) from error

    @staticmethod
    def _merged_revalidation_headers(
        response_headers: Mapping[str, str],
        cached: TileCacheEntry,
    ) -> dict[str, str]:
        merged = dict(response_headers)
        if _get_header(merged, "Cache-Control") is None and cached.cache_control:
            merged["Cache-Control"] = cached.cache_control
        if _get_header(merged, "Expires") is None and cached.expires_header:
            merged["Expires"] = cached.expires_header
        return merged

    def fetch_tile(self, tile_server_url: str, zoom: int, x: int, y: int) -> bytes:
        return self.fetch_tile_with_expiry(tile_server_url, zoom, x, y).image_data

    def is_fresh(self, expires_at: Optional[float]) -> bool:
        return expires_at is not None and expires_at > self._now()

    def fetch_tile_with_expiry(
        self, tile_server_url: str, zoom: int, x: int, y: int
    ) -> TileFetchResult:
        url = self._build_url(tile_server_url, zoom, x, y)
        tile_lock = self._get_tile_lock(url)
        with tile_lock:
            try:
                cached = self.cache.get(url)
            except sqlite3.Error as error:
                raise TileRequestError(
                    f"タイルキャッシュを読み取れませんでした: {error}",
                    url=url,
                ) from error
            if cached is not None and self.is_fresh(cached.expires_at):
                return TileFetchResult(cached.image_data, cached.expires_at)

            request_headers = {
                "User-Agent": self.user_agent,
                "Accept": "image/png,image/*;q=0.8",
            }
            if cached is not None:
                if cached.etag:
                    request_headers["If-None-Match"] = cached.etag
                if cached.last_modified:
                    request_headers["If-Modified-Since"] = cached.last_modified

            response = None
            try:
                with self._semaphore:
                    response = self._get_session().get(
                        url,
                        headers=request_headers,
                        timeout=(self.connect_timeout, self.read_timeout),
                    )

                now = self._now()
                if response.status_code == 304:
                    if cached is None:
                        raise TileRequestError(
                            "キャッシュがない状態で304応答を受信しました",
                            url=url,
                            status_code=304,
                        )
                    merged_headers = self._merged_revalidation_headers(
                        response.headers,
                        cached,
                    )
                    expires_at, cacheable = _calculate_expiry(merged_headers, now)
                    if not cacheable:
                        self.cache.delete(url)
                        return TileFetchResult(cached.image_data, None)
                    refreshed = TileCacheEntry(
                        url=url,
                        zoom=zoom,
                        x=x,
                        y=y,
                        image_data=cached.image_data,
                        fetched_at=now,
                        expires_at=expires_at,
                        etag=_get_header(response.headers, "ETag") or cached.etag,
                        last_modified=(
                            _get_header(response.headers, "Last-Modified")
                            or cached.last_modified
                        ),
                        content_type=cached.content_type,
                        cache_control=(
                            _get_header(merged_headers, "Cache-Control")
                            or cached.cache_control
                        ),
                        expires_header=(
                            _get_header(merged_headers, "Expires")
                            or cached.expires_header
                        ),
                    )
                    self.cache.put(refreshed)
                    return TileFetchResult(refreshed.image_data, refreshed.expires_at)

                if response.status_code != 200:
                    raise TileRequestError(
                        "タイルサーバーが要求を拒否しました",
                        url=url,
                        status_code=response.status_code,
                    )

                content_type = _get_header(response.headers, "Content-Type") or ""
                image_data = bytes(response.content)
                self._validate_image(image_data, content_type, url)
                expires_at, cacheable = _calculate_expiry(response.headers, now)
                if cacheable:
                    self.cache.put(
                        TileCacheEntry(
                            url=url,
                            zoom=zoom,
                            x=x,
                            y=y,
                            image_data=image_data,
                            fetched_at=now,
                            expires_at=expires_at,
                            etag=_get_header(response.headers, "ETag"),
                            last_modified=_get_header(
                                response.headers,
                                "Last-Modified",
                            ),
                            content_type=content_type,
                            cache_control=_get_header(
                                response.headers,
                                "Cache-Control",
                            ),
                            expires_header=_get_header(response.headers, "Expires"),
                        )
                    )
                else:
                    self.cache.delete(url)
                return TileFetchResult(image_data, expires_at if cacheable else None)
            except TileRequestError:
                raise
            except requests.RequestException as error:
                raise TileRequestError(
                    f"通信エラー: {error}",
                    url=url,
                ) from error
            except sqlite3.Error as error:
                raise TileRequestError(
                    f"タイルキャッシュを更新できませんでした: {error}",
                    url=url,
                ) from error
            finally:
                if response is not None:
                    response.close()


class PolicyCompliantMapView(tkintermapview.TkinterMapView):
    """画面内タイルだけを取得するTkinterMapViewラッパー。"""

    def __init__(
        self,
        *args,
        tile_client: TileHttpClient,
        on_tile_error: Optional[Callable[[TileRequestError], None]] = None,
        on_tiles_recovered: Optional[Callable[[], None]] = None,
        **kwargs,
    ) -> None:
        self._tile_client = tile_client
        self._on_tile_error = on_tile_error
        self._on_tiles_recovered = on_tiles_recovered
        self._tile_requests_enabled = False
        self._reported_error_fingerprints: set[tuple[Optional[int], str, str]] = set()
        self._error_lock = threading.Lock()
        self._worker_slots = threading.BoundedSemaphore(4)
        self._fetch_tasks = queue.Queue()
        self._fetch_results = queue.Queue()
        # CanvasTile は解放時にも Tk を呼ぶ。ワーカーのキューには識別子だけを渡す。
        self._pending_requests = {}
        self._view_generation = 0
        kwargs.pop("database_path", None)
        kwargs.pop("use_database_only", None)
        super().__init__(
            *args,
            database_path=None,
            use_database_only=True,
            **kwargs,
        )

    def pre_cache(self) -> None:
        """TkinterMapViewの画面外プリフェッチを明示的に無効化する。"""

        return

    def _is_visible_tile(self, zoom: int, x: int, y: int) -> bool:
        if zoom != round(self.zoom):
            return False
        min_x = math.floor(self.upper_left_tile_pos[0])
        max_x = math.ceil(self.lower_right_tile_pos[0]) - 1
        min_y = math.floor(self.upper_left_tile_pos[1])
        max_y = math.ceil(self.lower_right_tile_pos[1]) - 1
        return min_x <= x <= max_x and min_y <= y <= max_y

    def _report_tile_error(self, error: TileRequestError) -> None:
        fingerprint = (
            error.status_code,
            urlparse(error.url).hostname or error.url,
            str(error),
        )
        with self._error_lock:
            if fingerprint in self._reported_error_fingerprints:
                return
            self._reported_error_fingerprints.add(fingerprint)
        if self._on_tile_error is not None:
            self._on_tile_error(error)

    def get_tile_image_from_cache(self, zoom: int, x: int, y: int):
        """期限内のTk画像だけを返し、再検証はワーカーへ委ねる。"""

        key = (zoom, x, y)
        cached = self.tile_image_cache.get(key)
        if cached is None:
            return False
        image, expires_at = cached
        if not self._tile_client.is_fresh(expires_at):
            del self.tile_image_cache[key]
            return False
        return image

    def request_image(self, zoom: int, x: int, y: int, db_cursor=None):
        """取得した画像バイト列を返す。Tk画像はGUIスレッドでのみ作成する。"""

        del db_cursor
        if not self._tile_requests_enabled or not self._is_visible_tile(zoom, x, y):
            return None
        return self._tile_client.fetch_tile(self.tile_server, zoom, x, y)

    def load_images_background(self) -> None:
        """最大4ワーカーでHTTP取得のみを行い、Tkへ一切アクセスしない。"""

        if not self._worker_slots.acquire(blocking=False):
            return
        try:
            while self.running:
                try:
                    token, server = self._fetch_tasks.get(timeout=0.1)
                except queue.Empty:
                    continue
                generation, position, _ = token
                if not self.running:
                    return
                tile = None
                error = None
                if (
                    generation != self._view_generation
                    or server != self.tile_server
                    or not self._is_visible_tile(*position)
                ):
                    self._fetch_results.put((token, server, None, None))
                    continue
                try:
                    tile = self._tile_client.fetch_tile_with_expiry(server, *position)
                except TileRequestError as caught:
                    error = caught
                except Exception as caught:
                    error = TileRequestError(
                        f"タイル取得処理に失敗しました: {caught}",
                        url=server,
                    )
                self._fetch_results.put((token, server, tile, error))
        finally:
            self._worker_slots.release()

    def draw_initial_array(self) -> None:
        """キャンバスタイルを再構築するたびに古い通信結果を無効化する。"""

        self._view_generation += 1
        super().draw_initial_array()

    def draw_zoom(self) -> None:
        """同じキャンバスタイルを使い回す拡大縮小でも切替前の通信を区別する。"""

        self._view_generation += 1
        super().draw_zoom()

    def _is_current_canvas_tile(self, position, canvas_tile) -> bool:
        zoom, x, y = position
        return (
            self._is_visible_tile(zoom, x, y)
            and canvas_tile.tile_name_position == (x, y)
            and any(
                canvas_tile is current
                for column in self.canvas_tile_array
                for current in column
            )
        )

    def _make_tile_photo(self, image_data: bytes):
        with Image.open(io.BytesIO(image_data)) as source_image:
            source_image.load()
            image = source_image.copy()
        if image.size != (self.tile_size, self.tile_size):
            image = image.resize(
                (self.tile_size, self.tile_size),
                Image.Resampling.LANCZOS,
            )
        return ImageTk.PhotoImage(image, master=self.canvas)

    def update_canvas_tile_images(self) -> None:
        """GUIスレッドで画像を生成・描画し、現在の画面内だけを配送する。"""

        if not self.running:
            return
        while True:
            try:
                result = self._fetch_results.get_nowait()
            except queue.Empty:
                break
            token, server, tile, error = result
            generation, position, _ = token
            canvas_tile = self._pending_requests.pop(token)
            if (
                not self._tile_requests_enabled
                or generation != self._view_generation
                or server != self.tile_server
                or not self._is_current_canvas_tile(position, canvas_tile)
            ):
                continue
            image = self.empty_tile_image
            if error is not None:
                self._report_tile_error(error)
            elif tile is None:
                # 通信前に画面外へ出て、その後同じタイルが再び表示対象になった。
                self.image_load_queue_tasks.append((position, canvas_tile))
                continue
            else:
                try:
                    image = self._make_tile_photo(tile.image_data)
                except Exception as caught:
                    self._report_tile_error(
                        TileRequestError(
                            f"タイル画像の描画に失敗しました: {caught}",
                            url=server,
                        )
                    )
                else:
                    if self._tile_client.is_fresh(tile.expires_at):
                        # 基底クラスのキャッシュ整理は無効化したプリフェッチ内にある。
                        if len(self.tile_image_cache) >= MAX_MEMORY_TILES:
                            del self.tile_image_cache[next(iter(self.tile_image_cache))]
                        self.tile_image_cache[position] = (image, tile.expires_at)
            canvas_tile.set_image(image)

        while (
            self._tile_requests_enabled
            and self.image_load_queue_tasks
            and len(self._pending_requests) < 4
        ):
            position, canvas_tile = self.image_load_queue_tasks.pop()
            if not self._is_current_canvas_tile(position, canvas_tile):
                continue
            image = self.get_tile_image_from_cache(*position)
            if image is not False:
                canvas_tile.set_image(image)
                continue
            token = (self._view_generation, position, id(canvas_tile))
            if token in self._pending_requests:
                continue
            self._pending_requests[token] = canvas_tile
            self._fetch_tasks.put((token, self.tile_server))

        if (
            self._reported_error_fingerprints
            and not self._pending_requests
            and not self.image_load_queue_tasks
            and self.canvas_tile_array
            and all(
                tile.image is not self.empty_tile_image
                and tile.image is not self.not_loaded_tile_image
                for column in self.canvas_tile_array
                for tile in column
                if self._is_visible_tile(round(self.zoom), *tile.tile_name_position)
            )
        ):
            self._reported_error_fingerprints.clear()
            if self._on_tiles_recovered is not None:
                self._on_tiles_recovered()

        self.after(10, self.update_canvas_tile_images)

    def set_view(self, latitude: float, longitude: float, zoom: int) -> None:
        """中間地点を取得せず、位置とズームを一度に切り替える。"""

        self._tile_requests_enabled = False
        super().set_zoom(zoom)
        super().set_position(latitude, longitude)
        self.image_load_queue_results = []
        self._tile_requests_enabled = True
        self.use_database_only = False
        self.draw_initial_array()

    def configure_view(
        self,
        *,
        tile_server_url: str,
        max_zoom: int,
        latitude: float,
        longitude: float,
        zoom: int,
    ) -> None:
        """通信を止めたままタイル元と初期表示を確定し、最後に描画する。"""

        validated_url = validate_tile_server_url(tile_server_url)
        self._tile_requests_enabled = False
        super().set_tile_server(validated_url, max_zoom=max_zoom)
        self.set_view(latitude, longitude, zoom)

    def reload_visible_tiles(self) -> None:
        """永続HTTPキャッシュを尊重したまま、表示中タイルを再描画する。"""

        with self._error_lock:
            self._reported_error_fingerprints.clear()
        self.tile_image_cache = {}
        self.image_load_queue_results = []
        self.draw_initial_array()

    def destroy(self) -> None:
        self._tile_requests_enabled = False
        self._pending_requests.clear()
        self.tile_image_cache.clear()
        super().destroy()
