"""Build a deterministic in-memory ZIP without resolving any filesystem paths."""

from collections.abc import Mapping
from hashlib import sha256
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from ..domain import StudyArtifact, require
from .manifest import STUDY, asset_paths, documents


def check_sizes(sizes: Mapping[str, int]) -> None:
    require(STUDY in sizes, "missing sealed study")
    require(len(sizes) <= 10000, "too many handover members")
    require(sizes[STUDY] <= 64 * 1024 * 1024, "oversized sealed study")
    require(sum(sizes.values()) <= 512 * 1024 * 1024, "oversized handover")


def build_archive(artifact: StudyArtifact, *, assets: Mapping[str, bytes]) -> bytes:
    require(isinstance(assets, Mapping), "expected a mapping of asset names to bytes")
    require(type(artifact) is StudyArtifact, "handover: expected a sealed StudyArtifact")
    paths = asset_paths(artifact)
    members = {}
    expected = {asset.name: asset.sha256 for asset in artifact.assets}
    for name, content in assets.items():
        require(type(name) is str and name in expected, "unbound or duplicate handover asset")
        require(type(content) is bytes, "expected immutable asset bytes")
        require(sha256(content).hexdigest() == expected.pop(name), "changed handover asset")
        members[paths[name]] = content
    require(not expected, "missing handover asset")
    members.update(documents(artifact, assets=members))
    check_sizes({name: len(content) for name, content in members.items()})
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name in sorted(members):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, members[name], compress_type=ZIP_DEFLATED)
    return stream.getvalue()
