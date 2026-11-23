"""备份 ZIP 与清单（manifest.json）的解析。

ZIP 约定结构（清单可位于包内任意目录，文件引用相对清单所在目录）：

    manifest.json          清单
    full_v1.json           全量表： [[编号, 名称, 行政村], ...]
    inc_v1_v2.json         增量包： {"add": [...], "modify": [...], "delete": [...]}

清单格式：

    {
      "versions":    [{"version": "v1", "sha256": "..."}, ...],   // 各正式版名录摘要
      "full_files":  [{"version": "v1", "file": "full_v1.json"}], // 全量文件的版号
      "increments":  [{"from": "v1", "to": "v2", "file": "inc_v1_v2.json"}]  // 增量起止版
    }
"""
from __future__ import annotations

import json
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple

from restore import MaterialError

# 单个引用文件的大小上限，防止解压炸弹
MAX_MEMBER_BYTES = 64 * 1024 * 1024

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class PackageError(Exception):
    """备份包或清单不合法。"""


@dataclass
class Manifest:
    versions: List[Tuple[str, str]] = field(default_factory=list)   # (版号, sha256)
    fulls: List[Tuple[str, str]] = field(default_factory=list)      # (版号, 包内路径)
    increments: List[Tuple[str, str, str]] = field(default_factory=list)  # (起始版, 目标版, 包内路径)


def find_manifest_name(zf: zipfile.ZipFile) -> str:
    """在 ZIP 内定位清单文件：根目录的 manifest.json 优先。"""
    candidates = [n for n in zf.namelist()
                  if not n.endswith("/")
                  and PurePosixPath(n).name.lower() == "manifest.json"]
    if not candidates:
        raise PackageError("压缩包中未找到清单文件 manifest.json")
    candidates.sort(key=lambda n: (n.count("/"), len(n)))
    return candidates[0]


def _norm_sha(value, where: str) -> str:
    sha = str(value).strip().lower()
    if not _SHA256_RE.match(sha):
        raise PackageError(f"清单中{where}的摘要不是 64 位十六进制 SHA-256：{value!r}")
    return sha


def _entry_file(item, where: str) -> str:
    for key in ("file", "path", "name"):
        if isinstance(item, dict) and item.get(key):
            return str(item[key])
    raise PackageError(f"清单{where}缺少 file 字段：{item!r}")


def parse_manifest(text: str) -> Manifest:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PackageError(f"清单 JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise PackageError("清单应是 JSON 对象")

    m = Manifest()

    # 各正式版的名录摘要：接受数组或 {版号: 摘要} 两种写法
    versions = data.get("versions") or data.get("正式版") or []
    if isinstance(versions, dict):
        versions = [{"version": k, **(v if isinstance(v, dict) else {"sha256": v})}
                    for k, v in versions.items()]
    if not isinstance(versions, list):
        raise PackageError("清单 versions 字段应是数组或对象")
    for item in versions:
        if not isinstance(item, dict) or "version" not in item or "sha256" not in item:
            raise PackageError(f"清单 versions 条目应含 version 与 sha256：{item!r}")
        ver = str(item["version"])
        m.versions.append((ver, _norm_sha(item["sha256"], f"版本 {ver} ")))

    # 全量文件的版号
    fulls = data.get("full_files") or data.get("fulls") or []
    if not isinstance(fulls, list):
        raise PackageError("清单 full_files 字段应是数组")
    for item in fulls:
        if not isinstance(item, dict) or "version" not in item:
            raise PackageError(f"清单 full_files 条目应含 version：{item!r}")
        ver = str(item["version"])
        m.fulls.append((ver, _entry_file(item, "full_files")))
        if item.get("sha256"):
            m.versions.append((ver, _norm_sha(item["sha256"], f"版本 {ver} ")))

    # 增量文件的起止版
    incs = data.get("increments") or data.get("deltas") or []
    if not isinstance(incs, list):
        raise PackageError("清单 increments 字段应是数组")
    for item in incs:
        if not isinstance(item, dict):
            raise PackageError(f"清单 increments 条目应是对象：{item!r}")
        frm = item.get("from", item.get("from_version", item.get("start")))
        to = item.get("to", item.get("to_version", item.get("end")))
        if frm is None or to is None:
            raise PackageError(f"清单 increments 条目应含起止版 from/to：{item!r}")
        frm, to = str(frm), str(to)
        m.increments.append((frm, to, _entry_file(item, "increments")))
        if item.get("sha256"):
            m.versions.append((to, _norm_sha(item["sha256"], f"版本 {to} ")))

    if not m.versions and not m.fulls and not m.increments:
        raise PackageError("清单为空：没有 versions / full_files / increments 条目")
    return m


def safe_member_path(name: str) -> str:
    """规范化包内路径，拒绝绝对路径与 .. 穿越。"""
    p = PurePosixPath(name)
    if p.is_absolute() or ".." in p.parts or str(p) in ("", "."):
        raise PackageError(f"包内路径非法：{name!r}")
    return str(p)


def read_member(zf: zipfile.ZipFile, arcname: str) -> bytes:
    """读取包内文件（带大小上限）。不存在时抛 KeyError。"""
    info = zf.getinfo(arcname)
    if info.file_size > MAX_MEMBER_BYTES:
        raise PackageError(f"包内文件 {arcname} 超过大小上限")
    return zf.read(arcname)


# ---------------------------------------------------------------- 原包内材料

class ArchiveError(MaterialError):
    """原包打不开（文件丢失、不是有效 ZIP、目录损坏）。"""


class MemberTooLarge(MaterialError):
    """包内文件超过单文件大小上限。"""


class MemberUnreadable(MaterialError):
    """包内文件不存在或无法读取（CRC 错误、压缩方式不支持等）。"""


def join_member(base: str, arcname: str) -> str:
    """清单相对路径 → 包内绝对路径（清单所在目录为基准），并做路径消毒。"""
    joined = arcname if not base else f"{base}/{arcname}"
    return safe_member_path(joined)


def member_issue(zf: zipfile.ZipFile, member_path: str) -> Optional[str]:
    """检查条目是否存在、是否超出大小上限；有问题返回说明文字。"""
    try:
        info = zf.getinfo(member_path)
    except KeyError:
        return "包内缺失"
    if info.is_dir():
        return "包内路径是目录"
    if info.file_size > MAX_MEMBER_BYTES:
        return f"超过原有大小上限 {MAX_MEMBER_BYTES} 字节"
    return None


def open_archive(archive_path: str) -> zipfile.ZipFile:
    """打开批次原包；打不开时抛 ArchiveError。"""
    try:
        return zipfile.ZipFile(archive_path)
    except (OSError, zipfile.BadZipFile, ValueError) as exc:
        raise ArchiveError(f"原包打不开：{exc}") from exc


def read_archive_member(archive_path: str, member_path: str,
                        label: Optional[str] = None) -> bytes:
    """按需读取批次原包内的一个文件（恢复时才解压实际用到的文件）。

    无法读取时抛 MaterialError 的子类，异常信息含出错的批次与包内路径。
    """
    where = f"{label or Path(archive_path).name} :: {member_path}"
    try:
        zf = open_archive(archive_path)
    except ArchiveError as exc:
        raise MemberUnreadable(f"{where}：{exc}") from exc
    with zf:
        issue = member_issue(zf, member_path)
        if issue:
            raise MemberUnreadable(f"{where}：{issue}")
        info = zf.getinfo(member_path)
        try:
            with zf.open(info) as fh:
                chunks = []
                size = 0
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_MEMBER_BYTES:
                        raise MemberTooLarge(
                            f"{where}：解压后超过原有大小上限"
                            f" {MAX_MEMBER_BYTES} 字节")
                    chunks.append(chunk)
        except MaterialError:
            raise
        except (zipfile.BadZipFile, zlib.error, OSError, EOFError,
                NotImplementedError, RuntimeError) as exc:
            raise MemberUnreadable(f"{where}：无法读取（{exc}）") from exc
    return b"".join(chunks)


def archive_loader(archive_path: str, member_path: str,
                   label: Optional[str] = None):
    """为恢复核心提供按需加载器：只在真正尝试该文件时才解压。"""
    where = f"{label or Path(archive_path).name} :: {member_path}"

    def load():
        data = read_archive_member(archive_path, member_path, label)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MemberUnreadable(f"{where}：内容不是 UTF-8 文本（{exc}）") from exc
    return load
