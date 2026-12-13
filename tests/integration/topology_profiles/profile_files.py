"""Store topology profiles as standalone files and replay them through the bundle API."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from rabbitmq_management_sdk import AuditCapture

_SECTIONS = {
    "manifest": "manifest.json",
    "definitions": "full-export-definitions.json",
    "queues": "queues.json",
    "exchanges": "exchanges.json",
}


def _encode_json(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")


def load_profile(directory: Path) -> AuditCapture:
    """Reassemble a profile, verify its original bundle hash, and load it."""
    payload = {section: json.loads((directory / filename).read_bytes()) for section, filename in _SECTIONS.items()}
    bundle = _encode_json(payload)
    provenance = json.loads((directory / "provenance.json").read_bytes())
    if hashlib.sha256(bundle).hexdigest() != provenance["sha256"]:
        raise ValueError(f"Profile does not match its recorded capture hash: {directory}")
    with TemporaryDirectory(prefix="rmq-profile-replay-") as temporary:
        path = Path(temporary) / "audit-capture.json"
        path.write_bytes(bundle)
        return AuditCapture.load(path)


def save_profile(capture: AuditCapture, directory: Path, provenance: dict[str, object]) -> None:
    """Publish a new fixture directory containing each sanitized section once."""
    if directory.exists():
        raise FileExistsError(f"Profile directory already exists: {directory}")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent, prefix=".profile-capture-") as temporary:
        staging = Path(temporary)
        bundle_path = staging / "audit-capture.json"
        capture.save(bundle_path)
        bundle = bundle_path.read_bytes()
        payload = json.loads(bundle)
        sections = staging / "profile"
        sections.mkdir()
        for section, filename in _SECTIONS.items():
            (sections / filename).write_bytes(_encode_json(payload[section]) + b"\n")
        evidence = {**provenance, "sha256": hashlib.sha256(bundle).hexdigest()}
        (sections / "provenance.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        if directory.exists():
            raise FileExistsError(f"Profile directory already exists: {directory}")
        sections.rename(directory)
