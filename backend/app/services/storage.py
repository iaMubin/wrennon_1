"""Stateless object storage abstraction (Local disk & S3/R2/MinIO via AWS SigV4).

Uses only Python stdlib + httpx + defusedxml (zero boto3 dependency) so horizontal
API and worker instances can share KB documents, uploads, and backups when configured
for S3, while keeping local disk storage effortless for single-node dev and tests.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import os
import threading
import defusedxml.ElementTree as ET
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urlparse

import httpx


def _xml_escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )

from app.logger import logger


def _clean_key(key: str) -> str:
    clean = str(key or "").replace("\\", "/").lstrip("/")
    parts = [p for p in clean.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe object key: {key!r}")
    return "/".join(parts)


class ObjectStorage(ABC):
    @abstractmethod
    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        pass

    @abstractmethod
    def get_bytes(self, key: str) -> Optional[bytes]:
        pass

    @abstractmethod
    def delete_object(self, key: str) -> None:
        pass

    @abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        pass

    @abstractmethod
    def exists(self, key: str) -> bool:
        pass

    @abstractmethod
    def list_objects(self, prefix: str = "") -> list[tuple[str, int, float]]:
        """Return list of (key, size_bytes, modified_epoch_seconds)."""
        pass

    def presigned_get_url(self, key: str, expires: int = 300) -> Optional[str]:
        return None


class LocalDiskStorage(ObjectStorage):
    def __init__(self, root_resolver: Callable[[], str | Path]):
        self._root_resolver = root_resolver

    def _root(self) -> Path:
        return Path(self._root_resolver()).resolve()

    def _resolve(self, key: str) -> Path:
        clean = _clean_key(key)
        root = self._root()
        target = (root / clean).resolve()
        if not str(target).startswith(str(root) + os.sep) and target != root:
            raise ValueError(f"Path traversal rejected: {key!r}")
        return target

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        target = self._resolve(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def get_bytes(self, key: str) -> Optional[bytes]:
        target = self._resolve(key)
        if not target.is_file():
            return None
        return target.read_bytes()

    def delete_object(self, key: str) -> None:
        target = self._resolve(key)
        try:
            if target.is_file():
                target.unlink()
        except OSError as exc:
            logger.debug("Local object delete skipped (%s): %s", target, exc)

    def delete_prefix(self, prefix: str) -> int:
        clean = _clean_key(prefix.rstrip("/")) if prefix.strip("/") else ""
        root = self._root()
        base = (root / clean).resolve() if clean else root
        if not str(base).startswith(str(root)):
            return 0
        removed = 0
        if base.is_dir():
            for path in list(base.rglob("*")):
                if path.is_file():
                    try:
                        path.unlink()
                        removed += 1
                    except OSError as exc:
                        logger.debug("Local prefix delete skipped (%s): %s", path, exc)
        return removed

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def list_objects(self, prefix: str = "") -> list[tuple[str, int, float]]:
        root = self._root()
        clean = _clean_key(prefix.rstrip("/")) if prefix.strip("/") else ""
        base = (root / clean).resolve() if clean else root
        if not base.exists():
            return []
        items: list[tuple[str, int, float]] = []
        for p in base.rglob("*"):
            if p.is_file() and p.name != ".gitkeep":
                rel = p.relative_to(root).as_posix()
                st = p.stat()
                items.append((rel, st.st_size, st.st_mtime))
        return items


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


class S3ObjectStorage(ObjectStorage):
    """Minimal S3 / Cloudflare R2 / MinIO object store using AWS SigV4 + httpx."""

    def __init__(
        self,
        *,
        endpoint_url: Optional[str],
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "us-east-1",
        key_prefix: str = "wrennon",
        client: Optional[httpx.Client] = None,
    ):
        self.bucket = bucket.strip()
        self.access_key_id = access_key_id.strip()
        self.secret_access_key = secret_access_key.strip()
        self.region = (region or "us-east-1").strip()
        self.key_prefix = key_prefix.strip("/")
        raw_ep = (endpoint_url or f"https://s3.{self.region}.amazonaws.com").strip().rstrip("/")
        parsed = urlparse(raw_ep)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid S3 endpoint URL: {raw_ep!r}")
        self.endpoint_url = raw_ep
        self.host = parsed.netloc
        self._client = client or _get_shared_s3_client()

    def _full_key(self, key: str) -> str:
        clean = _clean_key(key)
        return f"{self.key_prefix}/{clean}" if self.key_prefix else clean

    def _object_path(self, full_key: str) -> str:
        return f"/{self.bucket}/{quote(full_key, safe='/')}"

    def _sign_headers(
        self,
        method: str,
        uri_path: str,
        query_items: list[tuple[str, str]],
        payload: bytes,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> tuple[dict[str, str], str]:
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(payload).hexdigest()

        canonical_query = "&".join(
            f"{quote(k, safe='~')}={quote(v, safe='~')}"
            for k, v in sorted(query_items, key=lambda kv: (kv[0], kv[1]))
        )
        headers: dict[str, str] = {
            "host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        for k, v in (extra_headers or {}).items():
            headers[k.lower()] = v.strip()

        signed_keys = sorted(headers)
        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
        signed_headers = ";".join(signed_keys)
        canonical_req = "\n".join(
            [method.upper(), uri_path, canonical_query, canonical_headers, signed_headers, payload_hash]
        )
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_req.encode("utf-8")).hexdigest()]
        )
        signing_key = _sigv4_signing_key(self.secret_access_key, date_stamp, self.region)
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        headers["authorization"] = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        url = f"{self.endpoint_url}{uri_path}" + (f"?{canonical_query}" if canonical_query else "")
        return headers, url

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        uri_path = self._object_path(self._full_key(key))
        headers, url = self._sign_headers("PUT", uri_path, [], data, {"content-type": content_type})
        resp = self._client.put(url, headers=headers, content=data)
        resp.raise_for_status()

    def get_bytes(self, key: str) -> Optional[bytes]:
        uri_path = self._object_path(self._full_key(key))
        headers, url = self._sign_headers("GET", uri_path, [], b"")
        resp = self._client.get(url, headers=headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content

    def delete_object(self, key: str) -> None:
        uri_path = self._object_path(self._full_key(key))
        headers, url = self._sign_headers("DELETE", uri_path, [], b"")
        resp = self._client.delete(url, headers=headers)
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()

    def exists(self, key: str) -> bool:
        uri_path = self._object_path(self._full_key(key))
        headers, url = self._sign_headers("HEAD", uri_path, [], b"")
        resp = self._client.head(url, headers=headers)
        return resp.status_code == 200

    def list_objects(self, prefix: str = "") -> list[tuple[str, int, float]]:
        full_prefix = self._full_key(prefix.rstrip("/")) + "/" if prefix.strip("/") else (f"{self.key_prefix}/" if self.key_prefix else "")
        uri_path = f"/{self.bucket}"
        results: list[tuple[str, int, float]] = []
        token: Optional[str] = None
        while True:
            query = [("list-type", "2")]
            if full_prefix:
                query.append(("prefix", full_prefix))
            if token:
                query.append(("continuation-token", token))
            headers, url = self._sign_headers("GET", uri_path, query, b"")
            resp = self._client.get(url, headers=headers)
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            root = ET.fromstring(resp.text)
            ns = {"s3": root.tag.split("}")[0].lstrip("{")} if "}" in root.tag else {}
            tag = (lambda n: f"s3:{n}") if ns else (lambda n: n)
            for node in root.findall(tag("Contents"), ns):
                k_txt = node.findtext(tag("Key"), default="", namespaces=ns)
                sz_txt = node.findtext(tag("Size"), default="0", namespaces=ns)
                lm_txt = node.findtext(tag("LastModified"), default="", namespaces=ns)
                rel_key = k_txt[len(self.key_prefix) + 1 :] if self.key_prefix and k_txt.startswith(self.key_prefix + "/") else k_txt
                mtime = 0.0
                if lm_txt:
                    try:
                        mtime = datetime.datetime.fromisoformat(lm_txt.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        mtime = 0.0
                results.append((rel_key, int(sz_txt or 0), mtime))
            trunc = root.findtext(tag("IsTruncated"), default="false", namespaces=ns).lower() == "true"
            token = root.findtext(tag("NextContinuationToken"), default="", namespaces=ns) if trunc else None
            if not token:
                break
        return results

    def delete_objects(self, keys: list[str]) -> int:
        """Batch delete up to 1,000 keys per S3 DeleteObjects request, falling back cleanly."""
        if not keys:
            return 0
        deleted_total = 0
        for i in range(0, len(keys), 1000):
            batch = keys[i : i + 1000]
            items_xml = "".join(f"<Object><Key>{_xml_escape(self._full_key(k))}</Key></Object>" for k in batch)
            body = f'<?xml version="1.0" encoding="utf-8"?><Delete><Quiet>true</Quiet>{items_xml}</Delete>'.encode("utf-8")
            md5_b64 = base64.b64encode(hashlib.md5(body, usedforsecurity=False).digest()).decode("ascii")
            uri_path = f"/{self.bucket}"
            headers, url = self._sign_headers(
                "POST",
                uri_path,
                [("delete", "")],
                body,
                {"content-type": "application/xml", "content-md5": md5_b64},
            )
            try:
                resp = self._client.post(url, headers=headers, content=body)
                if resp.status_code in (200, 204):
                    deleted_total += len(batch)
                    continue
                if resp.status_code not in (400, 404, 405, 501):
                    resp.raise_for_status()
            except Exception as e:
                logger.debug("Batch S3 DeleteObjects falling back to single-object DELETE: %s", e)

            for rel_key in batch:
                try:
                    self.delete_object(rel_key)
                    deleted_total += 1
                except Exception as e:
                    logger.warning("Failed deleting S3 object %s: %s", rel_key, e)
        return deleted_total

    def delete_prefix(self, prefix: str) -> int:
        items = self.list_objects(prefix)
        return self.delete_objects([rel_key for rel_key, _sz, _mt in items])

    def presigned_get_url(self, key: str, expires: int = 300) -> Optional[str]:
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        uri_path = self._object_path(self._full_key(key))
        query = [
            ("X-Amz-Algorithm", "AWS4-HMAC-SHA256"),
            ("X-Amz-Credential", f"{self.access_key_id}/{scope}"),
            ("X-Amz-Date", amz_date),
            ("X-Amz-Expires", str(max(1, min(604800, int(expires))))),
            ("X-Amz-SignedHeaders", "host"),
        ]
        canonical_query = "&".join(f"{quote(k, safe='~')}={quote(v, safe='~')}" for k, v in sorted(query))
        canonical_req = "\n".join(["GET", uri_path, canonical_query, f"host:{self.host}\n", "host", "UNSIGNED-PAYLOAD"])
        string_to_sign = "\n".join(
            ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_req.encode("utf-8")).hexdigest()]
        )
        signing_key = _sigv4_signing_key(self.secret_access_key, date_stamp, self.region)
        sig = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{self.endpoint_url}{uri_path}?{canonical_query}&X-Amz-Signature={sig}"


_SHARED_S3_LOCK = threading.Lock()
_SHARED_S3_CLIENT: Optional[httpx.Client] = None
_SHARED_S3_INSTANCE: Optional[tuple[tuple[str, str, str, str, str, str], S3ObjectStorage]] = None


def _get_shared_s3_client() -> httpx.Client:
    global _SHARED_S3_CLIENT
    with _SHARED_S3_LOCK:
        if _SHARED_S3_CLIENT is None or _SHARED_S3_CLIENT.is_closed:
            _SHARED_S3_CLIENT = httpx.Client(
                timeout=15.0,
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
            )
        return _SHARED_S3_CLIENT


def close_shared_s3_client() -> None:
    """Close the shared S3 httpx.Client connection pool cleanly on shutdown."""
    global _SHARED_S3_CLIENT, _SHARED_S3_INSTANCE
    with _SHARED_S3_LOCK:
        client = _SHARED_S3_CLIENT
        _SHARED_S3_CLIENT = None
        _SHARED_S3_INSTANCE = None
    if client is not None and not client.is_closed:
        try:
            client.close()
        except Exception as exc:
            logger.debug("S3 client close skipped: %s", exc)


def build_storage(local_root_resolver: Callable[[], str | Path]) -> ObjectStorage:
    global _SHARED_S3_INSTANCE
    from app.config import settings

    if settings.storage_backend == "s3":
        cfg_key = (
            str(settings.s3_endpoint_url or ""),
            str(settings.s3_bucket or ""),
            str(settings.s3_access_key_id or ""),
            str(settings.s3_secret_access_key or ""),
            str(settings.s3_region or "us-east-1"),
            str(settings.s3_key_prefix or "wrennon"),
        )
        with _SHARED_S3_LOCK:
            if _SHARED_S3_INSTANCE is not None and _SHARED_S3_INSTANCE[0] == cfg_key:
                inst = _SHARED_S3_INSTANCE[1]
                if not inst._client.is_closed:
                    return inst
        client = _get_shared_s3_client()
        inst = S3ObjectStorage(
            endpoint_url=settings.s3_endpoint_url,
            bucket=settings.s3_bucket or "",
            access_key_id=settings.s3_access_key_id or "",
            secret_access_key=settings.s3_secret_access_key or "",
            region=settings.s3_region,
            key_prefix=settings.s3_key_prefix,
            client=client,
        )
        with _SHARED_S3_LOCK:
            _SHARED_S3_INSTANCE = (cfg_key, inst)
        return inst
    return LocalDiskStorage(local_root_resolver)
