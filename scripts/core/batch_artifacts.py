"""Immutable content-addressed artifacts; callers cannot choose filesystem paths."""
import hashlib
import json
import os
from pathlib import Path
import re
from stat import FILE_ATTRIBUTE_REPARSE_POINT, S_ISREG
import tempfile

from .batch_repository import BatchConflict, encode


def fingerprint(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def digest_file(path):
    with Path(path).open("rb", buffering=0) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class BatchArtifacts:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, digest):
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise BatchConflict("invalid_artifact_id", "Invalid artifact identifier.", 400)
        path = self.root / (digest + ".json")
        if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
            raise BatchConflict("unsafe_artifact_path", "Artifact path is unsafe.")
        return path

    def put(self, value):
        payload = encode(value).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        self.ensure_encoded(digest, payload)
        return digest

    def ensure_encoded(self, digest, payload):
        """Keep a previously encoded artifact on disk and still verify existing bytes."""
        path = self.path(digest)
        if path.exists():
            self._read_verified_at(path, digest)
            return
        if hashlib.sha256(payload).hexdigest() != digest:
            raise BatchConflict("review_context_integrity", "Context artifact identity mismatch.")
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as stream:
                temporary = stream.name
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            # Identical hashes have identical bytes; concurrent writers converge.
            try:
                os.replace(temporary, path)
            except PermissionError:
                # Windows can deny replacement while another request reads the
                # artifact that a concurrent writer has already published.
                if not path.exists():
                    raise
                self._read_verified_at(path, digest)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)

    def ensure_review_topologies(self, contexts):
        root = self.root.resolve()
        for digest, payload in contexts:
            if re.fullmatch(r"[a-f0-9]{64}", digest):
                path = root / (digest + ".json")
                try:
                    file = path.lstat()
                    if (S_ISREG(file.st_mode)
                            and not getattr(file, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
                            and path.read_bytes() == payload):
                        continue
                except OSError:
                    pass
            # Preserve the existing path, missing-file, and integrity checks.
            self.ensure_encoded(digest, payload)

    def get(self, digest):
        return json.loads(self.read_verified(digest).decode("utf-8"))

    def read_verified(self, digest):
        return self._read_verified_at(self.path(digest), digest)

    @staticmethod
    def _read_verified_at(path, digest):
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise BatchConflict("artifact_missing", "A persisted artifact is missing.") from exc
        if hashlib.sha256(payload).hexdigest() != digest:
            raise BatchConflict("artifact_integrity_error", "A persisted artifact changed.")
        return payload
