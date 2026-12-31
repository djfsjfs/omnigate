from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile
import uuid

from app.core.log_storage.base import ObjectBlobStore, StorageHealth


class LocalFsBlobStore(ObjectBlobStore):
    """Zero-dependency local filesystem object store (gzip-compressed blobs with atomic writes)."""

    backend_name = "local"
    is_external = True

    def __init__(self, base_dir: str | Path = "./data/objects") -> None:
        self._base_dir = Path(base_dir).resolve()

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    def _normalize_key(self, raw_key: str) -> str:
        cleaned = (raw_key or "").strip().replace("\\", "/")
        if cleaned.startswith("local://"):
            cleaned = cleaned[len("local://") :]
        cleaned = cleaned.lstrip("/")
        if not cleaned or "\x00" in cleaned:
            raise ValueError("对象存储 Key 不能为空或包含非法字符")
        parts = [p for p in cleaned.split("/") if p]
        if any(p in {".", ".."} for p in parts):
            raise ValueError(f"非法对象存储路径: {raw_key}")
        return "/".join(parts)

    def _resolve_safe_path(self, key_or_uri: str) -> tuple[str, Path]:
        norm_key = self._normalize_key(key_or_uri)
        target = (self._base_dir / norm_key).resolve()
        try:
            target.relative_to(self._base_dir)
        except ValueError as exc:
            raise ValueError(f"检测到越界对象路径: {key_or_uri}") from exc
        return norm_key, target

    async def initialize(self) -> None:
        await asyncio.to_thread(self._base_dir.mkdir, parents=True, exist_ok=True)

    def _write_sync(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".tmp_{uuid.uuid4().hex[:8]}_", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        norm_key, target = self._resolve_safe_path(key)
        await asyncio.to_thread(self._write_sync, target, data)
        return f"local://{norm_key}"

    async def get_bytes(self, uri: str) -> bytes | None:
        if not uri or not uri.startswith("local://"):
            return None
        try:
            _, target = self._resolve_safe_path(uri)
        except ValueError:
            return None

        def _read() -> bytes | None:
            if not target.is_file():
                return None
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def delete(self, uri: str) -> bool:
        if not uri or not uri.startswith("local://"):
            return False
        try:
            _, target = self._resolve_safe_path(uri)
        except ValueError:
            return False

        def _del() -> bool:
            if target.is_file():
                target.unlink()
            return True

        return await asyncio.to_thread(_del)

    def _scan_stats_sync(self) -> tuple[int, int]:
        self._base_dir.mkdir(parents=True, exist_ok=True)
        count = 0
        total_bytes = 0
        for root, _, files in os.walk(self._base_dir):
            for fname in files:
                if fname.startswith(".tmp_"):
                    continue
                fp = os.path.join(root, fname)
                try:
                    total_bytes += os.path.getsize(fp)
                    count += 1
                except OSError:
                    pass
        return count, total_bytes

    async def health_check(self) -> StorageHealth:
        try:
            count, total_bytes = await asyncio.to_thread(self._scan_stats_sync)
            return StorageHealth(
                backend=self.backend_name,
                ok=True,
                detail=f"本地对象目录就绪 ({self._base_dir})",
                stats={
                    "base_dir": str(self._base_dir),
                    "object_count": count,
                    "total_bytes": total_bytes,
                    "total_kb": round(total_bytes / 1024, 1),
                },
            )
        except Exception as exc:
            return StorageHealth(
                backend=self.backend_name,
                ok=False,
                detail=f"本地对象目录不可用: {exc}",
                stats={"base_dir": str(self._base_dir)},
            )
