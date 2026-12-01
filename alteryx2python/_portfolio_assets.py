"""Discover Alteryx assets and extract workflow XML only."""
from __future__ import annotations

import codecs
import os
import re
import stat
import struct
import tempfile
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

XML_TYPES = frozenset({".yxmd", ".yxwz", ".yxmc"})
ARCHIVE_TYPES = frozenset({".yxzp", ".zip"})
ASSET_TYPES = XML_TYPES | ARCHIVE_TYPES
_INVALID_COMPONENT = re.compile(r'[<>:"|?*\x00-\x1f]')
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)


@dataclass(frozen=True)
class Asset:
    path: Path
    member: str | None = None
    occurrence: int = 1

    @property
    def kind(self) -> str:
        return Path(self.member).suffix.lower() if self.member else self.path.suffix.lower()

    @property
    def source(self) -> str:
        return self.path.suffix.lower()[1:] if self.member or self.kind in ARCHIVE_TYPES else "raw"

    @property
    def label(self) -> str:
        if self.member is None:
            return str(self.path)
        copy = f" [ZIP entry {self.occurrence}]" if self.occurrence > 1 else ""
        return f"{self.path}::{self.member}{copy}"


def filesystem_path(path: Path) -> Path:
    """Use extended-length Windows paths for I/O, keeping report paths readable."""
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    if name.startswith("\\\\?\\"):
        return Path(name)
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def discover(paths, *, exclude=()):
    pending = set()
    errors = []

    def on_error(error):
        errors.append((Asset(Path(error.filename)), error))

    def add(path):
        if path.suffix.lower() in ASSET_TYPES:
            pending.add(path)

    excluded = set(exclude)
    for supplied in paths:
        path = Path(os.path.abspath(supplied))
        try:
            file_status = filesystem_path(path).stat()
            if stat.S_ISDIR(file_status.st_mode):
                for current, directories, files in os.walk(filesystem_path(path), onerror=on_error):
                    relative = Path(current).relative_to(filesystem_path(path))
                    current_path = path / relative
                    directories[:] = [
                        name for name in directories
                        if current_path / name not in excluded
                        and not _linked(Path(current) / name)
                    ]
                    for name in files:
                        target = current_path / name
                        if target.suffix.lower() in ASSET_TYPES and not _linked(Path(current) / name):
                            add(target)
            elif stat.S_ISREG(file_status.st_mode) and path.suffix.lower() in ASSET_TYPES:
                add(path)
            else:
                raise ValueError("Expected a directory or an Alteryx XML or ZIP asset")
        except (OSError, ValueError) as error:
            errors.append((Asset(path), error))
    return sorted(pending), errors


def _linked(path: Path) -> bool:
    try:
        status = path.lstat()
    except OSError:
        return False  # Let the asset read report disappearing or inaccessible files.
    reparse = getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(status.st_mode) or bool(reparse)


def _zip_name(info: zipfile.ZipInfo, encoding: str | None) -> str:
    name = info.orig_filename
    if info.flag_bits & 0x800:
        return name
    raw = name.encode("cp437")
    # Info-ZIP Unicode Path Extra Field, version 1, with CRC of legacy name.
    offset = 0
    while offset + 4 <= len(info.extra):
        field, length = struct.unpack_from("<HH", info.extra, offset)
        offset += 4
        value = info.extra[offset:offset + length]
        offset += length
        if field == 0x7075 and len(value) >= 5 and value[0] == 1:
            if struct.unpack_from("<I", value, 1)[0] == zlib.crc32(raw):
                try:
                    return value[5:].decode("utf-8")
                except UnicodeDecodeError:
                    continue
    return raw.decode(encoding) if encoding else name


def zip_encoding(value: str) -> str:
    """Accept byte-to-text codecs supported for legacy ZIP names."""
    codec = codecs.lookup(value)
    b"asset.yxmd".decode(codec.name)
    return codec.name


def _zip_parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.replace("\\", "/").split("/"))
    if any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or _INVALID_COMPONENT.search(part) or _RESERVED.fullmatch(part.split(".", 1)[0].rstrip())
        for part in parts
    ):
        raise ValueError("Unsafe ZIP member path")
    return parts


def extract_archive(
    path: Path,
    scratch: Path,
    scan_xml: Callable,
    scan_error: Callable,
    encoding: str | None,
):
    """Read selected ZIP members independently and preserve archive provenance."""
    results = []
    try:
        with zipfile.ZipFile(filesystem_path(path)) as archive:
            seen = set()
            names = Counter()
            for info in archive.infolist():
                # Ignore non-workflow entries before opening any compressed payload.
                if PureWindowsPath(info.orig_filename).suffix.lower() not in XML_TYPES:
                    continue
                try:
                    name = _zip_name(info, encoding).replace("\\", "/")
                except UnicodeError as error:
                    name = info.orig_filename.replace("\\", "/")
                    names[name] += 1
                    results.append(scan_error(Asset(path, name, names[name]), error))
                    continue
                names[name] += 1
                asset = Asset(path, name, names[name])
                try:
                    if asset.kind not in XML_TYPES:
                        raise ValueError("ZIP member extension disagrees with its Unicode name")
                    parts = _zip_parts(name)
                    if stat.S_ISLNK(info.external_attr >> 16):
                        raise ValueError("ZIP workflow member is a symlink")
                    key = tuple(part.casefold() for part in parts)
                    if key in seen:
                        raise ValueError("Duplicate ZIP workflow destination")
                    seen.add(key)
                    if info.flag_bits & 1:
                        raise ValueError("Encrypted ZIP workflow member")
                    target = scratch.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as payload:
                        data = payload.read()
                    with target.open("xb") as extracted:
                        extracted.write(data)
                    results.append(scan_xml(asset, data))
                except Exception as error:
                    results.append(scan_error(asset, error))
            if not results:
                raise ValueError("ZIP contains no Alteryx workflow XML members")
    except Exception as error:
        results.append(scan_error(Asset(path), error))
    return results


def scan_asset(path, *, keep_extracted, scan_xml, scan_error, encoding):
    try:
        if path.suffix.lower() in ARCHIVE_TYPES:
            if keep_extracted is not None:
                scratch = Path(tempfile.mkdtemp(prefix="portfolio-", dir=keep_extracted))
                return extract_archive(path, scratch, scan_xml, scan_error, encoding)
            temp_root = filesystem_path(Path(tempfile.gettempdir()))
            with tempfile.TemporaryDirectory(prefix="portfolio-", dir=temp_root) as directory:
                return extract_archive(path, filesystem_path(Path(directory)), scan_xml, scan_error, encoding)
        return [scan_xml(Asset(path), filesystem_path(path).read_bytes())]
    except Exception as error:
        return [scan_error(Asset(path), error)]
