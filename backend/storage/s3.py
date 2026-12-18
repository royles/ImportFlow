"""Amazon S3 and S3-compatible object stores (MinIO, Dell ObjectScale, VAST, Apache Ozone's S3 gateway).

A vendor preset fills in sensible defaults; every field can still be overridden.

Vendor notes (why the presets differ):
- aws-s3: virtual-host addressing; SigV4; flexible checksums (SHA-256 sent and checked by S3);
  SSE-S3 (AES256) or SSE-KMS. Multipart ETags are not MD5s.
- minio: path-style addressing on a custom endpoint (often :9000); region is usually
  us-east-1; flexible checksums are supported by recent releases, so they are sent only when
  required, for compatibility with older ones. SSE needs a KMS configured on the server.
- dell-objectscale: path-style on :9021 (https) or :9020 (http); older releases reject the
  CRC/SHA checksum headers newer SDKs send by default, so checksums are sent only when
  required; SSE-S3 is supported, SSE-KMS depends on the release.
- vast: path-style on a custom endpoint; checksums only when required; multipart uploads
  work but ETags are opaque; SSE is off by default because it depends on the cluster.
- ozone: the S3 gateway (s3g, :9878) with path-style addressing; checksums only when required;
  SSE is not supported through the gateway.

Whatever the vendor, ImportFlow computes each file's SHA-256 itself, stores it as object
metadata (`x-amz-meta-sha256`) and checks it after upload, so integrity never depends on the
store's ETag. Large files go up as multipart uploads in parallel parts.
"""

from __future__ import annotations

from pathlib import Path

from backend.errors import BadRequest
from backend.storage.objects import ObjectStore, Stored, check_key

PRESETS = {
    "aws-s3": {"label": "Amazon S3", "addressing_style": "virtual", "region": "us-east-1", "signature_version": "s3v4",
               "checksum": "when_supported", "sse": "none", "endpoint_required": False, "default_port": 443},
    "minio": {"label": "MinIO", "addressing_style": "path", "region": "us-east-1", "signature_version": "s3v4",
              "checksum": "when_required", "sse": "none", "endpoint_required": True, "default_port": 9000},
    "dell-objectscale": {"label": "Dell ObjectScale / ECS", "addressing_style": "path", "region": "us-east-1", "signature_version": "s3v4",
                         "checksum": "when_required", "sse": "none", "endpoint_required": True, "default_port": 9021},
    "vast": {"label": "VAST Data", "addressing_style": "path", "region": "us-east-1", "signature_version": "s3v4",
             "checksum": "when_required", "sse": "none", "endpoint_required": True, "default_port": 443},
    "ozone": {"label": "Apache Ozone (S3 gateway)", "addressing_style": "path", "region": "us-east-1", "signature_version": "s3v4",
              "checksum": "when_required", "sse": "none", "endpoint_required": True, "default_port": 9878},
}
ADDRESSING = ("path", "virtual", "auto")
SIGNATURES = ("s3v4", "s3")
CHECKSUMS = ("when_supported", "when_required")
SSE = ("none", "AES256", "aws:kms")

# Tests replace this with a factory that returns a client for a local mock.
client_factory = None


def _boto3():
    try:
        import boto3
        from boto3.s3.transfer import TransferConfig
        from botocore.config import Config
    except ImportError as exc:
        raise BadRequest("S3 connections need boto3. Install the requirements.") from exc
    return boto3, TransferConfig, Config


def explain(exc: Exception, bucket: str) -> str:
    """A clear, secret-free reason for an S3 failure."""
    try:
        from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError, SSLError
    except ImportError:
        return str(exc)[:300]
    if isinstance(exc, NoCredentialsError):
        return "No credentials were found. Enter an access key, or run where an IAM role or instance profile is available."
    if isinstance(exc, SSLError):
        return "The TLS certificate of the endpoint could not be verified. Set a CA bundle for a private CA, or check the endpoint name."
    if isinstance(exc, EndpointConnectionError):
        return "The endpoint could not be reached. Check the endpoint URL, port and network access from Cloudera AI."
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        reasons = {
            "NoSuchBucket": f"The bucket {bucket!r} does not exist.",
            "404": f"The bucket {bucket!r} does not exist, or the endpoint is not an S3 service.",
            "AccessDenied": "The credentials are valid but lack permission for this bucket or prefix.",
            "403": "Access was denied: the credentials lack permission, or the clock, region or signature version is wrong.",
            "InvalidAccessKeyId": "The access key id is not known to this store.",
            "SignatureDoesNotMatch": "The secret key, region or signature version does not match what the store expects.",
            "PermanentRedirect": "The bucket is in another region, or needs virtual-host addressing. Check the region and addressing style.",
            "301": "The bucket is in another region, or needs virtual-host addressing. Check the region and addressing style.",
            "InvalidRequest": "The store refused the request. For S3-compatible stores try checksums 'when required' and path-style addressing.",
            "XAmzContentSHA256Mismatch": "The store did not accept the payload checksum. Try checksums 'when required'.",
            "KMS.NotFoundException": "The KMS key for server-side encryption was not found.",
        }
        return reasons.get(code) or reasons.get(str(status)) or f"The store answered {code or status}."
    return str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__


class S3Store(ObjectStore):
    kind = "s3"

    def __init__(self, config: dict, secrets: dict):
        self.config = config
        self.secrets = secrets
        self.bucket = config["bucket"]
        self.prefix = config.get("prefix", "").strip("/")
        self._client = None

    def _key(self, key: str) -> str:
        key = check_key(key)
        return f"{self.prefix}/{key}" if self.prefix else key

    def client(self):
        if self._client is not None:
            return self._client
        if client_factory is not None:
            self._client = client_factory(self.config, self.secrets)
            return self._client
        boto3, _, Config = _boto3()
        cfg = self.config
        verify = cfg.get("ca_bundle") or bool(cfg.get("verify_tls", True))
        botocfg = Config(
            signature_version=cfg.get("signature_version", "s3v4"),
            s3={"addressing_style": cfg.get("addressing_style", "auto")},
            request_checksum_calculation=cfg.get("checksum", "when_supported"),
            response_checksum_validation=cfg.get("checksum", "when_supported"),
            retries={"max_attempts": 5, "mode": "standard"},
            connect_timeout=10, read_timeout=120,
        )
        args = {"region_name": cfg.get("region") or None, "endpoint_url": cfg.get("endpoint_url") or None, "verify": verify, "config": botocfg}
        if cfg.get("credential_source", "static") == "static":
            if not (self.secrets.get("access_key_id") and self.secrets.get("secret_access_key")):
                raise BadRequest("This connection uses static credentials but has no access key saved.")
            args.update(aws_access_key_id=self.secrets["access_key_id"], aws_secret_access_key=self.secrets["secret_access_key"],
                        aws_session_token=self.secrets.get("session_token") or None)
        self._client = boto3.session.Session().client("s3", **args)
        return self._client

    def uri(self, key: str) -> str:
        return f"s3://{self.bucket}/{self._key(key)}"

    def _extra(self, content_type: str, metadata: dict) -> dict:
        extra = {"ContentType": content_type or "application/octet-stream",
                 "Metadata": {k: str(v)[:1024].encode("ascii", "replace").decode() for k, v in metadata.items()}}
        sse = self.config.get("sse", "none")
        if sse != "none":
            extra["ServerSideEncryption"] = sse
            if sse == "aws:kms" and self.config.get("kms_key_id"):
                extra["SSEKMSKeyId"] = self.config["kms_key_id"]
        if self.config.get("checksum", "when_supported") == "when_supported":
            extra["ChecksumAlgorithm"] = "SHA256"
        return extra

    def put_file(self, key: str, path: Path, content_type: str, metadata: dict) -> Stored:
        _, TransferConfig, _ = _boto3()
        mb = 1024 * 1024
        transfer = TransferConfig(
            multipart_threshold=int(self.config.get("multipart_threshold_mb") or 64) * mb,
            multipart_chunksize=int(self.config.get("multipart_chunk_mb") or 16) * mb,
            max_concurrency=4, use_threads=True,
        )
        full = self._key(key)
        try:
            self.client().upload_file(str(path), self.bucket, full, ExtraArgs=self._extra(content_type, metadata), Config=transfer)
            head = self.client().head_object(Bucket=self.bucket, Key=full)
        except Exception as exc:
            raise BadRequest(f"Could not store the file in s3://{self.bucket}: {explain(exc, self.bucket)}") from exc
        stored_sha = head.get("Metadata", {}).get("sha256", "")
        if metadata.get("sha256") and stored_sha != metadata["sha256"]:
            raise BadRequest("The object store returned different checksum metadata than was sent; the upload was not trusted.")
        if head.get("ContentLength") != path.stat().st_size:
            raise BadRequest("The stored object has a different size than the upload; the upload was not trusted.")
        return Stored(key=check_key(key), uri=self.uri(key), size=head["ContentLength"], sha256=stored_sha,
                      etag=str(head.get("ETag", "")).strip('"'), version_id=head.get("VersionId") or "")

    def get_bytes(self, key: str, limit: int = 0) -> bytes:
        args = {"Bucket": self.bucket, "Key": self._key(key)}
        if limit:
            args["Range"] = f"bytes=0-{limit - 1}"
        try:
            return self.client().get_object(**args)["Body"].read()
        except Exception as exc:
            raise BadRequest(f"Could not read the object: {explain(exc, self.bucket)}") from exc

    def download(self, key: str, target: Path) -> None:
        try:
            self.client().download_file(self.bucket, self._key(key), str(target))
        except Exception as exc:
            raise BadRequest(f"Could not read the object: {explain(exc, self.bucket)}") from exc

    def head(self, key: str) -> dict | None:
        try:
            found = self.client().head_object(Bucket=self.bucket, Key=self._key(key))
        except Exception:
            return None
        return {"size": found["ContentLength"], "metadata": found.get("Metadata", {}), "content_type": found.get("ContentType", "")}

    def list(self, prefix: str = "", limit: int = 1000) -> list[dict]:
        full = self._key(prefix) if prefix else (self.prefix + "/" if self.prefix else "")
        out = []
        try:
            for page in self.client().get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=full):
                for item in page.get("Contents", []):
                    key = item["Key"][len(self.prefix) + 1:] if self.prefix else item["Key"]
                    out.append({"key": key, "size": item["Size"]})
                    if len(out) >= limit:
                        return out
        except Exception as exc:
            raise BadRequest(f"Could not list objects: {explain(exc, self.bucket)}") from exc
        return out

    def delete(self, key: str) -> None:
        try:
            self.client().delete_object(Bucket=self.bucket, Key=self._key(key))
        except Exception as exc:
            raise BadRequest(f"Could not delete the object: {explain(exc, self.bucket)}") from exc

    def iceberg(self) -> tuple[str, dict]:
        cfg = self.config
        props = {"s3.region": cfg.get("region") or "us-east-1"}
        if cfg.get("endpoint_url"):
            props["s3.endpoint"] = cfg["endpoint_url"]
        if cfg.get("addressing_style") == "virtual":
            props["s3.force-virtual-addressing"] = "true"
        if cfg.get("credential_source", "static") == "static":
            props["s3.access-key-id"] = self.secrets.get("access_key_id", "")
            props["s3.secret-access-key"] = self.secrets.get("secret_access_key", "")
            if self.secrets.get("session_token"):
                props["s3.session-token"] = self.secrets["session_token"]
        root = f"s3://{self.bucket}/{self.prefix + '/' if self.prefix else ''}warehouse"
        return root, props

    def check(self, write: bool = True) -> list[str]:
        steps = []
        try:
            self.client().head_bucket(Bucket=self.bucket)
            steps.append(f"Bucket {self.bucket} is reachable with these credentials.")
            if write:
                key = self._key(".importflow-probe")
                extra = self._extra("text/plain", {"sha256": "probe"})
                self.client().put_object(Bucket=self.bucket, Key=key, Body=b"ok", **{k: v for k, v in extra.items() if k != "ChecksumAlgorithm"})
                self.client().delete_object(Bucket=self.bucket, Key=key)
                steps.append("Wrote and deleted a probe object" + (f" with {self.config.get('sse')} encryption." if self.config.get("sse", "none") != "none" else "."))
        except BadRequest:
            raise
        except Exception as exc:
            raise BadRequest(explain(exc, self.bucket)) from exc
        return steps
