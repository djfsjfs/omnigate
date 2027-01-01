from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
from urllib.parse import quote, urlparse

import httpx

from app.core.log_storage.base import ObjectBlobStore, StorageHealth

_VIRTUAL_HOST_DOMAINS = (
    "aliyuncs.com",
    "amazonaws.com",
    "myqcloud.com",
    "myhuaweicloud.com",
    "volces.com",
)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _encode_s3_path(path: str) -> str:
    return "/".join(quote(seg, safe="-_.~") for seg in path.split("/"))


class S3ObjectBlobStore(ObjectBlobStore):
    """Zero-SDK async S3-compatible object store (AWS SigV4 over httpx).

    Works across MinIO, RustFS, Ceph RGW, AWS S3, Cloudflare R2, Aliyun OSS, Tencent COS, Huawei OBS, Volcengine TOS.
    """

    backend_name = "s3"
    is_external = True

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region: str = "us-east-1",
        prefix: str = "omnigate",
        addressing_style: str = "auto",  # auto | path | virtual
        timeout_sec: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._endpoint = (endpoint or "").strip().rstrip("/")
        if self._endpoint and "://" not in self._endpoint:
            self._endpoint = f"https://{self._endpoint}"
        self._bucket = (bucket or "").strip()
        self._access_key = (access_key or "").strip()
        self._secret_key = (secret_key or "").strip()
        self._region = (region or "us-east-1").strip()
        self._prefix = (prefix or "").strip().strip("/")
        self._addressing_style = (addressing_style or "auto").strip().lower()
        if not self._endpoint or not self._bucket:
            raise ValueError("S3 对象存储必须配置 OMNIGATE_S3_ENDPOINT 与 OMNIGATE_S3_BUCKET")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_sec, connect=min(5.0, timeout_sec)),
        )

    def _use_virtual_host(self, hostname: str) -> bool:
        if self._addressing_style == "virtual":
            return True
        if self._addressing_style == "path":
            return False
        host_l = (hostname or "").lower()
        if host_l in {"localhost", "127.0.0.1", "::1"}:
            return False
        try:
            ipaddress.ip_address(host_l)
            return False
        except ValueError:
            pass
        return any(host_l == dom or host_l.endswith(f".{dom}") for dom in _VIRTUAL_HOST_DOMAINS)

    def _build_url_and_host(self, object_key: str) -> tuple[str, str, str]:
        parsed = urlparse(self._endpoint)
        scheme = parsed.scheme or "https"
        hostname = parsed.hostname or ""
        port = parsed.port
        default_port = (scheme == "https" and port in {None, 443}) or (scheme == "http" and port in {None, 80})
        port_suffix = "" if default_port else f":{port}"
        clean_key = object_key.lstrip("/")

        if self._use_virtual_host(hostname):
            host_header = f"{self._bucket}.{hostname}{port_suffix}"
            canonical_uri = "/" + _encode_s3_path(clean_key) if clean_key else "/"
        else:
            host_header = f"{hostname}{port_suffix}"
            if clean_key:
                canonical_uri = f"/{quote(self._bucket, safe='-_.~')}/{_encode_s3_path(clean_key)}"
            else:
                canonical_uri = f"/{quote(self._bucket, safe='-_.~')}"
        url = f"{scheme}://{host_header}{canonical_uri}"
        return url, host_header, canonical_uri

    def _sign_headers(
        self,
        method: str,
        canonical_uri: str,
        host_header: str,
        payload: bytes,
        *,
        content_type: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, str]:
        ts = now or datetime.now(timezone.utc)
        amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = ts.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(payload).hexdigest()

        headers_lower: dict[str, str] = {
            "host": host_header,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type:
            headers_lower["content-type"] = content_type

        if not self._access_key or not self._secret_key:
            out = {"X-Amz-Date": amz_date, "X-Amz-Content-Sha256": payload_hash}
            if content_type:
                out["Content-Type"] = content_type
            return out

        sorted_keys = sorted(headers_lower.keys())
        canonical_headers = "".join(f"{k}:{headers_lower[k]}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)
        canonical_request = "\n".join(
            [
                method.upper(),
                canonical_uri,
                "",
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        credential_scope = f"{date_stamp}/{self._region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self._secret_key, date_stamp, self._region, "s3")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        auth_header = (
            f"AWS4-HMAC-SHA256 Credential={self._access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        out = {
            "Host": host_header,
            "X-Amz-Date": amz_date,
            "X-Amz-Content-Sha256": payload_hash,
            "Authorization": auth_header,
        }
        if content_type:
            out["Content-Type"] = content_type
        return out

    def _full_key(self, key: str) -> str:
        clean = key.strip().lstrip("/")
        if self._prefix:
            return f"{self._prefix}/{clean}"
        return clean

    def _parse_uri(self, uri: str) -> str | None:
        if not uri or not uri.startswith("s3://"):
            return None
        rest = uri[len("s3://") :]
        parts = rest.split("/", 1)
        if len(parts) != 2:
            return None
        bucket, key = parts
        if bucket != self._bucket or not key:
            return None
        return key

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        full_key = self._full_key(key)
        url, host_header, canonical_uri = self._build_url_and_host(full_key)
        headers = self._sign_headers("PUT", canonical_uri, host_header, data, content_type=content_type)
        resp = await self._client.put(url, content=data, headers=headers)
        resp.raise_for_status()
        return f"s3://{self._bucket}/{full_key}"

    async def get_bytes(self, uri: str) -> bytes | None:
        full_key = self._parse_uri(uri)
        if not full_key:
            return None
        url, host_header, canonical_uri = self._build_url_and_host(full_key)
        headers = self._sign_headers("GET", canonical_uri, host_header, b"")
        resp = await self._client.get(url, headers=headers)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.content

    async def delete(self, uri: str) -> bool:
        full_key = self._parse_uri(uri)
        if not full_key:
            return False
        url, host_header, canonical_uri = self._build_url_and_host(full_key)
        headers = self._sign_headers("DELETE", canonical_uri, host_header, b"")
        resp = await self._client.delete(url, headers=headers)
        if resp.status_code in {200, 204, 404}:
            return True
        resp.raise_for_status()
        return True

    async def health_check(self) -> StorageHealth:
        try:
            url, host_header, canonical_uri = self._build_url_and_host("")
            headers = self._sign_headers("HEAD", canonical_uri, host_header, b"")
            resp = await self._client.head(url, headers=headers)
            ok = resp.status_code in {200, 204}
            return StorageHealth(
                backend=self.backend_name,
                ok=ok,
                detail=f"S3 存储桶 {self._bucket} 状态 HTTP {resp.status_code}",
                stats={
                    "endpoint": self._endpoint,
                    "bucket": self._bucket,
                    "region": self._region,
                    "prefix": self._prefix,
                    "addressing_style": self._addressing_style,
                },
            )
        except Exception as exc:
            return StorageHealth(
                backend=self.backend_name,
                ok=False,
                detail=f"S3 存储桶 {self._bucket} 连接失败: {exc}",
                stats={"endpoint": self._endpoint, "bucket": self._bucket},
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
