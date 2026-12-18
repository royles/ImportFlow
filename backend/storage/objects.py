"""Object stores: where raw files live. A local folder by default, or S3 and S3-compatible stores.

Keys are always made by ImportFlow (`raw/<sha256[:2]>/<sha256>/<safe file name>`), so a client
never chooses a path. Every object carries its SHA-256, original file name and content
type as metadata, so integrity can be checked whatever the store's ETag means.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from backend.errors import BadRequest

MAX_NAME = 120


def safe_name(filename: str) -> str:
    """A file name safe in any store and file system: no folders, control or reserved characters."""
    name = Path(str(filename or "").replace("\\", "/")).name
    name = re.sub(r"[\x00-\x1f/\\:*?\"<>|#%{}^~\[\]`]+", "_", name).strip(" .")
    stem, suffix = os.path.splitext(name)
    return (stem[: MAX_NAME - len(suffix)] or "file") + suffix[:12]


def raw_key(sha256: str, filename: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise ValueError("bad content id")
    return f"raw/{sha256[:2]}/{sha256}/{safe_name(filename)}"


def check_key(key: str) -> str:
    parts = [part for part in str(key).split("/") if part]
    if not parts or any(part in (".", "..") for part in parts) or str(key).startswith("/"):
        raise BadRequest("That object key is not allowed.")
    return "/".join(parts)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass
class Stored:
    key: str
    uri: str
    size: int
    sha256: str
    etag: str = ""
    version_id: str = ""


class ObjectStore:
    """The operations ImportFlow needs from any object store."""

    kind = ""

    def uri(self, key: str) -> str:
        raise NotImplementedError

    def put_file(self, key: str, path: Path, content_type: str, metadata: dict) -> Stored:
        raise NotImplementedError

    def get_bytes(self, key: str, limit: int = 0) -> bytes:
        raise NotImplementedError

    def download(self, key: str, target: Path) -> None:
        raise NotImplementedError

    def head(self, key: str) -> dict | None:
        raise NotImplementedError

    def list(self, prefix: str = "", limit: int = 1000) -> list[dict]:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def iceberg(self) -> tuple[str, dict]:
        """(warehouse location, pyiceberg FileIO properties) for Iceberg tables kept in this store."""
        raise NotImplementedError

    def check(self, write: bool = True) -> list[str]:
        """Steps that passed; raises BadRequest with a clear reason at the first that fails."""
        raise NotImplementedError


class LocalStore(ObjectStore):
    """A folder under the data directory. The default lakehouse, and what tests use."""

    kind = "local"

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self.root / check_key(key)).resolve()
        if self.root not in path.parents:
            raise BadRequest("That object key is not allowed.")
        return path

    def uri(self, key: str) -> str:
        return self._path(key).as_uri()

    def put_file(self, key: str, path: Path, content_type: str, metadata: dict) -> Stored:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + ".part")
        shutil.copyfile(path, temp)
        os.replace(temp, target)
        sha = metadata.get("sha256") or sha256_file(target)
        sidecar = target.with_name(target.name + ".meta.json")
        import json

        sidecar.write_text(json.dumps({"content_type": content_type, **metadata}))
        return Stored(key=check_key(key), uri=target.as_uri(), size=target.stat().st_size, sha256=sha)

    def get_bytes(self, key: str, limit: int = 0) -> bytes:
        with open(self._path(key), "rb") as handle:
            return handle.read(limit or -1)

    def download(self, key: str, target: Path) -> None:
        shutil.copyfile(self._path(key), target)

    def head(self, key: str) -> dict | None:
        path = self._path(key)
        if not path.is_file():
            return None
        import json

        sidecar = path.with_name(path.name + ".meta.json")
        meta = json.loads(sidecar.read_text()) if sidecar.is_file() else {}
        return {"size": path.stat().st_size, "metadata": meta, "content_type": meta.get("content_type", "")}

    def list(self, prefix: str = "", limit: int = 1000) -> list[dict]:
        base = self._path(prefix) if prefix else self.root
        out = []
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                if path.is_file() and not path.name.endswith((".meta.json", ".part")):
                    out.append({"key": path.relative_to(self.root).as_posix(), "size": path.stat().st_size})
                    if len(out) >= limit:
                        break
        return out

    def delete(self, key: str) -> None:
        path = self._path(key)
        path.unlink(missing_ok=True)
        path.with_name(path.name + ".meta.json").unlink(missing_ok=True)

    def iceberg(self) -> tuple[str, dict]:
        warehouse = self.root / "warehouse"
        warehouse.mkdir(parents=True, exist_ok=True)
        return warehouse.as_uri(), {}

    def check(self, write: bool = True) -> list[str]:
        steps = [f"Folder {self.root} exists."]
        if write:
            probe = self.root / ".importflow-probe"
            probe.write_text("ok")
            probe.unlink()
            steps.append("Wrote and deleted a probe file.")
        return steps


class StubStore(ObjectStore):
    """A store type that is configured and documented but not implemented in this release."""

    def __init__(self, kind: str, how: str):
        self.kind, self.how = kind, how

    def _refuse(self, *_args, **_kwargs):
        raise BadRequest(f"{self.kind.upper()} connections are not implemented in this release. {self.how}")

    uri = put_file = get_bytes = download = head = list = delete = iceberg = check = _refuse
