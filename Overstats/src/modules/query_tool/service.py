from __future__ import annotations

import logging
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urlparse

import httpx

from ..season_config import normalize_query_tool_config
from ..font_resolver import resolve_query_tool_asset_dir
from .requests import MANUAL_KEYS, REMOTE_HEADERS, QueryToolRequests


PROJECT_ROOT = Path(__file__).resolve().parents[3]
QUERY_TOOL_PATH = PROJECT_ROOT / "res" / "query_tool.json"
QUERY_TOOL_ASSET_DIR = resolve_query_tool_asset_dir()
_RUNTIME_DIR = QUERY_TOOL_ASSET_DIR.parent
if _RUNTIME_DIR == PROJECT_ROOT / "res":
    _RUNTIME_DIR = PROJECT_ROOT / "cache"
QUERY_TOOL_RUNTIME_PATH = _RUNTIME_DIR / "query_tool.runtime.json"
QUERY_TOOL_ASSET_MANIFEST_PATH = QUERY_TOOL_ASSET_DIR / "assets_manifest.json"
IMAGE_URL_KEYS = ("icon", "image", "avatar", "portrait", "background", "smallIconUrl", "ddHeroIcon")
ASSET_SECTION_DIRS = {
    "appreciationLevelIcon": "appreciation",
    "mapList": "maps",
    "heroList": "heroes",
    "heroPerkList": "perk",
    "modTrait": "perk",
}
DEFAULT_ASSET_DOWNLOAD_WORKERS = 4
TEMPORARY_MAP_FALLBACK_GUIDS = {"576460752303428538"}  # 格里姆火山 may be absent from older runtime catalogs.

_CONFIG_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_CONFIG_CACHE: Dict[str, Any] | None = None


def _run_async_sync(awaitable_factory: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable_factory())

    result: Dict[str, Any] = {}
    error: Dict[str, BaseException] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(awaitable_factory())
        except BaseException as exc:
            error["value"] = exc

    thread = threading.Thread(target=runner, name="query-tool-refresh", daemon=True)
    thread.start()
    thread.join()
    if "value" in error:
        raise error["value"]
    return result.get("value")


def get_query_tool_path() -> Path:
    return QUERY_TOOL_PATH


def get_query_tool_asset_dir() -> Path:
    return QUERY_TOOL_ASSET_DIR


def get_asset_download_workers() -> int:
    raw_value = os.getenv("OVERSTATS_QUERY_TOOL_ASSET_WORKERS", str(DEFAULT_ASSET_DOWNLOAD_WORKERS))
    try:
        return max(1, int(raw_value))
    except ValueError:
        print(
            "[overstats] invalid OVERSTATS_QUERY_TOOL_ASSET_WORKERS="
            f"{raw_value!r}, fallback to {DEFAULT_ASSET_DOWNLOAD_WORKERS}"
        )
        return DEFAULT_ASSET_DOWNLOAD_WORKERS


def _read_config_object(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(payload, dict):
            return payload
        raise ValueError("expected a JSON object")
    except (OSError, ValueError) as exc:
        logging.getLogger("overstats").error(f"failed to read config {path}", exc_info=exc, extra={"file_only": True})
        return {}


def _retain_local_map_fallbacks(data: Dict[str, Any], local: Dict[str, Any]) -> None:
    pending = {
        str(row["guid"]): row
        for row in local.get("mapList") or ()
        if isinstance(row, dict) and str(row.get("guid")) in TEMPORARY_MAP_FALLBACK_GUIDS
    }
    if not pending:
        return
    rows = []
    for row in data.get("mapList") or ():
        if isinstance(row, dict):
            fallback = pending.pop(str(row.get("guid")), None)
            if fallback is not None:
                row = {**fallback, **{key: value for key, value in row.items() if value}}
        rows.append(row)
    data["mapList"] = rows + list(pending.values())


def read_query_tool(default: Dict[str, Any] | None = None) -> Dict[str, Any]:
    # Git owns the resource configuration. Runtime owns only the remote cache.
    data = dict(default or {})
    local = _read_config_object(QUERY_TOOL_PATH)
    data.update(local)
    return _merge_sections(data, _read_config_object(QUERY_TOOL_RUNTIME_PATH))


def _merge_sections(base: Dict[str, Any], overlay: Dict[str, Any], *,
                    accepted: Dict[str, Any] | None = None) -> Dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        if key in MANUAL_KEYS or key == "noticeMessage" or value is None:
            continue
        previous = base.get(key)
        if isinstance(previous, (list, dict)) and (not isinstance(value, type(previous)) or not value):
            continue
        if key in ("heroList", "mapList"):
            id_field = "heroGuid" if key == "heroList" else "guid"
            if not isinstance(value, list) or not value or not all(isinstance(row, dict) and row.get(id_field) for row in value):
                continue
            known = {str(row[id_field]) for row in value}
            value = value + [row for row in previous or () if isinstance(row, dict) and str(row.get(id_field)) not in known]
        merged[key] = value
        if accepted is not None:
            # Only cache fields actually received, not the bundled fallback rows.
            accepted[key] = overlay[key]
    _retain_local_map_fallbacks(merged, base)
    return normalize_query_tool_config(merged)


def write_query_tool(payload: Dict[str, Any]) -> None:
    """Persist remote fields without modifying Git-managed resource files."""
    QUERY_TOOL_RUNTIME_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix="query_tool.", suffix=".tmp", dir=str(QUERY_TOOL_RUNTIME_PATH.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            json.dump({k: v for k, v in payload.items() if k not in MANUAL_KEYS and k != "noticeMessage"},
                      file, ensure_ascii=False, indent=2)
            file.write("\n")
        Path(temp_path).replace(QUERY_TOOL_RUNTIME_PATH)
    except Exception:
        Path(temp_path).unlink(missing_ok=True)
        raise


def get_cached_asset_path(url: str, category: str = "misc") -> Optional[Path]:
    url = _normalize_url(url)
    if not url:
        return None
    folder = QUERY_TOOL_ASSET_DIR / category
    stem = _asset_hash(url)
    for path in folder.glob(f"{stem}.*"):
        if path.is_file() and path.suffix != ".tmp":
            return path
    return None


def _write_asset_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f"{path.stem}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        Path(temporary).replace(path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def start_query_tool_asset_warmup() -> threading.Event:
    """Warm images without delaying HTTP startup; stop scheduling on shutdown."""
    stop = threading.Event()

    def run() -> None:
        try:
            config = query_tool_module.refresh(stop=stop)
            if stop.is_set():
                return
            assets = list(_iter_unique_asset_urls(config))
            pending = iter(assets)
            lock = threading.Lock()
            counts = {"cached": 0, "downloaded": 0, "failed": 0}
            manifest = _read_asset_manifest()

            def worker() -> None:
                try:
                    with httpx.Client(headers=REMOTE_HEADERS, timeout=20.0, follow_redirects=True) as client:
                        while not stop.is_set():
                            with lock:
                                item = next(pending, None)
                            if item is None or stop.is_set():
                                break
                            url, category = item["url"], item["category"]
                            try:
                                path = get_cached_asset_path(url, category)
                                status = "cached" if path else "downloaded"
                                if path is None:
                                    if stop.is_set():
                                        break
                                    path = _download_asset(client, url, category)
                                entry = {"category": category, "path": str(path.relative_to(QUERY_TOOL_ASSET_DIR))}
                            except Exception as exc:
                                logging.getLogger("overstats").debug("Asset download failed: %s", category)
                                status = "failed"
                                entry = {"category": category, "error": f"{type(exc).__name__}: {exc}"}
                            with lock:
                                counts[status] += 1
                                manifest[url] = entry
                except Exception as exc:
                    logging.getLogger("overstats").error("background asset worker failed", exc_info=exc, extra={"file_only": True})

            workers = [threading.Thread(target=worker, name="query-tool-asset", daemon=True)
                       for _ in range(min(get_asset_download_workers(), len(assets)))]
            for thread in workers:
                thread.start()
            for thread in workers:
                thread.join()
            if stop.is_set():
                return
            _write_asset_manifest(manifest)
            logging.getLogger("overstats").info(
                "Assets | cached=%s  downloaded=%s  failed=%s",
                counts["cached"], counts["downloaded"], counts["failed"],
            )
        except Exception as exc:
            logging.getLogger("overstats").error("background asset warmup failed", exc_info=exc, extra={"file_only": True})

    threading.Thread(target=run, name="query-tool-warmup", daemon=True).start()
    return stop


def ensure_query_tool_assets(config: Dict[str, Any] | None = None) -> Dict[str, Any]:
    config = config or read_query_tool(default={})
    assets = list(_iter_unique_asset_urls(config))
    QUERY_TOOL_ASSET_DIR.mkdir(parents=True, exist_ok=True)

    configured_workers = get_asset_download_workers()
    manifest = _read_asset_manifest()
    checked = 0
    cached = 0
    downloaded = 0
    failed = 0
    total = len(assets)
    if total:
        print(f"[overstats] query_tool asset check started: total={total} workers={configured_workers}")
        _print_asset_progress(0, total, cached, downloaded, failed, "start")

    pending = []
    for item in assets:
        url = item["url"]
        category = item["category"]
        local_path = get_cached_asset_path(url, category)
        if local_path and local_path.exists():
            checked += 1
            cached += 1
            manifest[url] = {
                "category": category,
                "path": str(local_path.relative_to(QUERY_TOOL_ASSET_DIR)),
            }
            _print_asset_progress(checked, total, cached, downloaded, failed, "cached")
            continue
        pending.append(item)

    if pending:
        workers = max(1, min(configured_workers, len(pending)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="query-tool-asset") as executor:
            future_map = {
                executor.submit(_download_asset_job, item["url"], item["category"]): item
                for item in pending
            }
            for future in as_completed(future_map):
                item = future_map[future]
                url = item["url"]
                category = item["category"]
                checked += 1
                try:
                    local_path = future.result()
                    downloaded += 1
                    status = "downloaded"
                    manifest[url] = {
                        "category": category,
                        "path": str(local_path.relative_to(QUERY_TOOL_ASSET_DIR)),
                    }
                except Exception as exc:
                    failed += 1
                    status = "failed"
                    manifest[url] = {
                        "category": category,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    print()
                    logging.getLogger("overstats").error("failed to download query_tool asset", exc_info=exc, extra={"file_only": True})
                _print_asset_progress(checked, total, cached, downloaded, failed, status)

    _write_asset_manifest(manifest)
    if total:
        print()
        print(
            "[overstats] query_tool asset check finished: "
            f"checked={checked} cached={cached} downloaded={downloaded} failed={failed}"
        )
    return {
        "checked": checked,
        "cached": cached,
        "downloaded": downloaded,
        "failed": failed,
        "asset_dir": str(QUERY_TOOL_ASSET_DIR),
    }


def _download_asset_job(url: str, category: str) -> Path:
    with httpx.Client(headers=REMOTE_HEADERS, timeout=20.0, follow_redirects=True) as client:
        return _download_asset(client, url, category)


class QueryToolModule:
    def __init__(self, requests: QueryToolRequests | None = None) -> None:
        self.requests = requests or QueryToolRequests()

    def load(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        global _CONFIG_CACHE
        if force_refresh:
            return self.refresh(force=True)
        if _CONFIG_CACHE is not None:
            return _CONFIG_CACHE
        with _CONFIG_LOCK:
            if _CONFIG_CACHE is None:
                _CONFIG_CACHE = read_query_tool()
            return _CONFIG_CACHE

    def refresh(self, *, force: bool = False, stop: threading.Event | None = None) -> Dict[str, Any]:
        global _CONFIG_CACHE
        # Do not hold the reader lock while waiting for any remote endpoint.
        with _REFRESH_LOCK:
            current = self.load()
            try:
                remote = _run_async_sync(self.requests.fetch_remote_query_tool)
                if not remote or (stop and stop.is_set()):
                    return current
                accepted: Dict[str, Any] = {}
                merged = _merge_sections(current, remote, accepted=accepted)
                if not accepted:
                    return current
            except Exception:
                logging.getLogger("overstats").warning("大神配置刷新失败，继续使用本地配置", exc_info=True)
                return current
            try:
                cached = _read_config_object(QUERY_TOOL_RUNTIME_PATH)
                write_query_tool({**cached, **accepted})
            except OSError:
                logging.getLogger("overstats").warning("无法写入运行时配置", exc_info=True)
            with _CONFIG_LOCK:
                _CONFIG_CACHE = merged
            return merged

    def ensure_assets(self) -> Dict[str, Any]:
        return ensure_query_tool_assets(self.load(force_refresh=False))


query_tool_module = QueryToolModule()


def load_query_tool(force_refresh: bool = False) -> Dict[str, Any]:
    return query_tool_module.load(force_refresh=force_refresh)


def _iter_asset_urls(config: Dict[str, Any]) -> Iterable[Dict[str, str]]:
    for section, value in (config or {}).items():
        category = ASSET_SECTION_DIRS.get(section, _category_from_section(section))
        if section == "appreciationLevelIcon" and isinstance(value, dict):
            for raw in value.values():
                url = _normalize_url(raw) if isinstance(raw, str) else ""
                if url.startswith(("http://", "https://")):
                    yield {"url": url, "category": category}
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    yield from _iter_item_urls(item, category)
        elif isinstance(value, dict):
            for item in value.values():
                if isinstance(item, dict):
                    yield from _iter_item_urls(item, category)
                elif isinstance(item, list):
                    for nested_item in item:
                        if isinstance(nested_item, dict):
                            yield from _iter_item_urls(nested_item, category)


def _iter_unique_asset_urls(config: Dict[str, Any]) -> Iterable[Dict[str, str]]:
    seen = set()
    for item in _iter_asset_urls(config):
        key = (item["url"], item["category"])
        if key in seen:
            continue
        seen.add(key)
        yield item


def _iter_item_urls(item: Dict[str, Any], category: str) -> Iterable[Dict[str, str]]:
    for key in IMAGE_URL_KEYS:
        value = item.get(key)
        if isinstance(value, str):
            url = _normalize_url(value)
            if url.startswith(("http://", "https://")):
                yield {"url": url, "category": category}


def _download_asset(client: httpx.Client, url: str, category: str) -> Path:
    response = client.get(url)
    response.raise_for_status()
    content = response.content
    extension = _guess_asset_extension(url, response.headers.get("Content-Type", ""))
    folder = QUERY_TOOL_ASSET_DIR / category
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_asset_hash(url)}{extension}"
    _write_asset_bytes(path, content)
    return path


def _asset_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]


def _normalize_url(url: str) -> str:
    return str(url or "").strip()


def _category_from_section(section: str) -> str:
    name = str(section or "misc")
    if name.endswith("List"):
        name = name[:-4]
    return "".join(ch.lower() if ch.isalnum() else "_" for ch in name).strip("_") or "misc"


def _guess_asset_extension(url: str, content_type: str) -> str:
    parsed = urlparse(url)
    ext = Path(parsed.path).suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return ext
    guessed = mimetypes.guess_extension((content_type or "").split(";", 1)[0].strip())
    if guessed in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return guessed
    return ".img"


def _read_asset_manifest() -> Dict[str, Any]:
    if not QUERY_TOOL_ASSET_MANIFEST_PATH.exists():
        return {}
    try:
        data = json.loads(QUERY_TOOL_ASSET_MANIFEST_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_asset_manifest(manifest: Dict[str, Any]) -> None:
    content = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _write_asset_bytes(QUERY_TOOL_ASSET_MANIFEST_PATH, content)


def _print_asset_progress(
    current: int,
    total: int,
    cached: int,
    downloaded: int,
    failed: int,
    status: str,
) -> None:
    if total <= 0:
        return
    width = 28
    ratio = min(max(current / total, 0), 1)
    filled = int(width * ratio)
    bar = "#" * filled + "-" * (width - filled)
    percent = ratio * 100
    print(
        "\r"
        f"[overstats] assets [{bar}] {current}/{total} {percent:5.1f}% "
        f"cached={cached} downloaded={downloaded} failed={failed} last={status}",
        end="",
        flush=True,
    )
