"""Temporary storage backends: local Railway volume or S3-compatible bucket."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from abc import ABC, abstractmethod
from pathlib import Path
from typing import AsyncIterator

import anyio
import httpx

from .config import Settings
from .errors import StorageUnavailableError

META_PREFIX = "_meta"
FILES_PREFIX = "downloads"
DOWNLOAD_SUFFIX = ".mp4"


def _file_key(job_id: str) -> str:
    return f"{FILES_PREFIX}/{job_id}{DOWNLOAD_SUFFIX}"


def _meta_key(job_id: str) -> str:
    return f"{META_PREFIX}/{job_id}.json"


class StorageBackend(ABC):
    """Minimal storage contract used by the job manager."""

    name = "generic"
    persistent = True

    @abstractmethod
    async def save_file(self, job_id: str, source: Path) -> str:
        """Move or upload a finished MP4. Returns the storage key."""

    @abstractmethod
    async def open_stream(self, key: str, chunk_size: int = 512 * 1024) -> AsyncIterator[bytes]:
        """Yield the stored file content."""

    @abstractmethod
    async def file_size(self, key: str) -> int | None:
        """Return the stored file size, or None when absent."""

    @abstractmethod
    async def delete_file(self, key: str) -> None: ...

    @abstractmethod
    async def write_meta(self, job_id: str, payload: dict) -> None: ...

    @abstractmethod
    async def read_meta(self, job_id: str) -> dict | None: ...

    @abstractmethod
    async def list_meta(self) -> list[dict]: ...

    @abstractmethod
    async def delete_meta(self, job_id: str) -> None: ...

    @abstractmethod
    async def health(self) -> tuple[bool, str]: ...

    async def close(self) -> None:  # pragma: no cover - optional hook
        return None


class LocalStorage(StorageBackend):
    """Files on disk. Use a Railway volume (STORAGE_DIR) to survive restarts."""

    name = "local"

    def __init__(self, root: Path):
        self.root = root
        self.files_dir = root / FILES_PREFIX
        self.meta_dir = root / META_PREFIX

    async def start(self) -> None:
        def prepare() -> None:
            self.files_dir.mkdir(parents=True, exist_ok=True)
            self.meta_dir.mkdir(parents=True, exist_ok=True)
            probe = self.root / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)

        try:
            await asyncio.to_thread(prepare)
        except OSError as exc:
            raise StorageUnavailableError(
                f"Impossible d'écrire dans le dossier de stockage ({self.root})."
            ) from exc

    async def save_file(self, job_id: str, source: Path) -> str:
        key = _file_key(job_id)
        destination = self.root / key
        destination.parent.mkdir(parents=True, exist_ok=True)

        def move() -> None:
            try:
                os.replace(source, destination)
            except OSError:
                shutil.move(str(source), str(destination))

        try:
            await asyncio.to_thread(move)
        except OSError as exc:
            raise StorageUnavailableError("Écriture du fichier MP4 impossible.") from exc
        return key

    async def open_stream(self, key: str, chunk_size: int = 512 * 1024) -> AsyncIterator[bytes]:
        path = self.root / key
        if not path.is_file():
            raise FileNotFoundError(key)
        async with await anyio.open_file(path, "rb") as handle:
            while True:
                chunk = await handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk

    async def file_size(self, key: str) -> int | None:
        path = self.root / key
        try:
            return path.stat().st_size
        except OSError:
            return None

    async def delete_file(self, key: str) -> None:
        path = self.root / key
        await asyncio.to_thread(lambda: path.unlink(missing_ok=True))

    async def write_meta(self, job_id: str, payload: dict) -> None:
        path = self.meta_dir / f"{job_id}.json"
        tmp = path.with_suffix(".json.tmp")

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)

        await asyncio.to_thread(write)

    async def read_meta(self, job_id: str) -> dict | None:
        path = self.meta_dir / f"{job_id}.json"

        def read() -> dict | None:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None

        return await asyncio.to_thread(read)

    async def list_meta(self) -> list[dict]:
        def read_all() -> list[dict]:
            entries: list[dict] = []
            if not self.meta_dir.is_dir():
                return entries
            for path in self.meta_dir.glob("*.json"):
                try:
                    entries.append(json.loads(path.read_text(encoding="utf-8")))
                except (OSError, json.JSONDecodeError):
                    continue
            return entries

        return await asyncio.to_thread(read_all)

    async def delete_meta(self, job_id: str) -> None:
        path = self.meta_dir / f"{job_id}.json"
        await asyncio.to_thread(lambda: path.unlink(missing_ok=True))

    async def health(self) -> tuple[bool, str]:
        ok = self.root.is_dir() and os.access(self.root, os.W_OK)
        return ok, str(self.root)


class S3Storage(StorageBackend):
    """S3-compatible object storage (AWS S3, Cloudflare R2, Backblaze B2, MinIO)."""

    name = "s3"

    def __init__(self, settings: Settings):
        self._settings = settings
        self._client = None
        self._client_lock = asyncio.Lock()
        self._bucket = settings.s3_bucket or ""
        self._prefix = settings.s3_prefix

    def _key(self, relative: str) -> str:
        return f"{self._prefix}/{relative}"

    async def _get_client(self):
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is not None:
                return self._client
            if not self._bucket:
                raise StorageUnavailableError("S3_BUCKET n'est pas configuré.")
            try:
                import boto3
                from botocore.config import Config
            except ImportError as exc:  # pragma: no cover - dependency guard
                raise StorageUnavailableError(
                    "Le module boto3 est absent du serveur. Ajoutez-le à requirements.txt."
                ) from exc

            config = Config(
                signature_version="s3v4",
                s3={"addressing_style": self._settings.s3_addressing_style},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=15,
                read_timeout=120,
            )
            self._client = await asyncio.to_thread(
                boto3.client,
                "s3",
                endpoint_url=self._settings.s3_endpoint,
                region_name=self._settings.s3_region,
                aws_access_key_id=self._settings.s3_access_key,
                aws_secret_access_key=self._settings.s3_secret_key,
                config=config,
            )
            return self._client

    async def start(self) -> None:
        client = await self._get_client()
        try:
            await asyncio.to_thread(client.head_bucket, Bucket=self._bucket)
        except Exception as exc:
            raise StorageUnavailableError(
                "Bucket S3 inaccessible. Vérifiez S3_BUCKET et les identifiants."
            ) from exc

    async def save_file(self, job_id: str, source: Path) -> str:
        client = await self._get_client()
        key = self._key(_file_key(job_id))
        try:
            await asyncio.to_thread(
                client.upload_file,
                str(source),
                self._bucket,
                key,
                {"ContentType": "video/mp4"},
            )
        except Exception as exc:
            raise StorageUnavailableError("Envoi du fichier vers le stockage objet impossible.") from exc
        source.unlink(missing_ok=True)
        return key

    async def open_stream(self, key: str, chunk_size: int = 512 * 1024) -> AsyncIterator[bytes]:
        client = await self._get_client()
        try:
            url = await asyncio.to_thread(
                client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self._bucket, "Key": key},
                ExpiresIn=300,
            )
        except Exception as exc:
            raise StorageUnavailableError("Lecture du stockage objet impossible.") from exc

        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0), trust_env=False) as http:
            async with http.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise StorageUnavailableError("Fichier introuvable dans le stockage objet.")
                async for chunk in response.aiter_bytes(chunk_size):
                    yield chunk

    async def file_size(self, key: str) -> int | None:
        client = await self._get_client()
        try:
            meta = await asyncio.to_thread(client.head_object, Bucket=self._bucket, Key=key)
            return int(meta["ContentLength"])
        except Exception:
            return None

    async def delete_file(self, key: str) -> None:
        client = await self._get_client()
        try:
            await asyncio.to_thread(client.delete_object, Bucket=self._bucket, Key=key)
        except Exception:
            return

    async def write_meta(self, job_id: str, payload: dict) -> None:
        client = await self._get_client()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            await asyncio.to_thread(
                client.put_object,
                Bucket=self._bucket,
                Key=self._key(_meta_key(job_id)),
                Body=body,
                ContentType="application/json",
            )
        except Exception as exc:
            raise StorageUnavailableError("Écriture des métadonnées impossible.") from exc

    async def read_meta(self, job_id: str) -> dict | None:
        client = await self._get_client()
        try:
            response = await asyncio.to_thread(
                client.get_object, Bucket=self._bucket, Key=self._key(_meta_key(job_id))
            )
            raw = await asyncio.to_thread(response["Body"].read)
            return json.loads(raw)
        except Exception:
            return None

    async def list_meta(self) -> list[dict]:
        client = await self._get_client()
        prefix = self._key(META_PREFIX) + "/"

        def fetch() -> list[dict]:
            entries: list[dict] = []
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
                for item in page.get("Contents", []):
                    try:
                        body = client.get_object(Bucket=self._bucket, Key=item["Key"])["Body"].read()
                        entries.append(json.loads(body))
                    except Exception:
                        continue
            return entries

        try:
            return await asyncio.to_thread(fetch)
        except Exception:
            return []

    async def delete_meta(self, job_id: str) -> None:
        client = await self._get_client()
        try:
            await asyncio.to_thread(
                client.delete_object, Bucket=self._bucket, Key=self._key(_meta_key(job_id))
            )
        except Exception:
            return

    async def health(self) -> tuple[bool, str]:
        try:
            client = await self._get_client()
            await asyncio.to_thread(client.head_bucket, Bucket=self._bucket)
            return True, f"s3://{self._bucket}/{self._prefix}"
        except Exception:
            return False, "s3 inaccessible"

    async def close(self) -> None:
        if self._client is not None:
            await asyncio.to_thread(self._client.close)


_storage: StorageBackend | None = None


async def init_storage(settings: Settings) -> StorageBackend:
    global _storage
    backend = settings.storage_backend
    if backend in {"s3", "r2", "b2", "minio", "object"}:
        storage: StorageBackend = S3Storage(settings)
    elif backend == "local":
        local = LocalStorage(settings.storage_dir)
        await local.start()
        storage = local
    else:
        raise StorageUnavailableError(f"STORAGE_BACKEND inconnu : {backend}")
    await storage.start()
    _storage = storage
    return storage


def get_storage() -> StorageBackend:
    if _storage is None:  # pragma: no cover - guarded by lifespan
        raise StorageUnavailableError()
    return _storage


async def reset_storage() -> None:
    global _storage
    if _storage is not None:
        await _storage.close()
    _storage = None
