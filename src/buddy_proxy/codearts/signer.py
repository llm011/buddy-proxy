"""华为云 APIG SDK-HMAC-SHA256 请求签名。"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from urllib.parse import quote, urlsplit


def sign_request(
    method: str,
    url: str,
    *,
    access_key: str,
    secret_key: str,
    security_token: str,
    body: bytes = b"",
    content_type: str | None = None,
    sdk_date: str = "",
) -> dict[str, str]:
    parts = urlsplit(url)
    sdk_date = sdk_date or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = {
        "Host": parts.netloc,
        "X-Sdk-Date": sdk_date,
        "X-Security-Token": security_token,
    }
    if content_type:
        headers["Content-Type"] = content_type
    lowered = {k.lower(): v.strip().replace("\r", " ").replace("\n", " ")
               for k, v in headers.items()}
    signed = ";".join(sorted(lowered))
    canonical_headers = "".join(f"{k}:{lowered[k]}\n" for k in sorted(lowered))
    # 网关要求签名路径补尾斜杠，实际 URL 不补；少这个斜杠会返回签名不匹配。
    path = "/".join(quote(p, safe="-._~") for p in parts.path.split("/"))
    if not path.endswith("/"):
        path += "/"
    canonical = "\n".join([
        method.upper(), path, parts.query, canonical_headers, signed,
        hashlib.sha256(body).hexdigest(),
    ])
    to_sign = "\n".join([
        "SDK-HMAC-SHA256", sdk_date, hashlib.sha256(canonical.encode()).hexdigest(),
    ])
    signature = hmac.new(secret_key.encode(), to_sign.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = (
        f"SDK-HMAC-SHA256 Access={access_key}, SignedHeaders={signed}, "
        f"Signature={signature}"
    )
    return headers
