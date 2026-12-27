"""Windows 系统 libarchive 的只读工作进程。只写受限的编号 PDF 分片。

不使用 archive_read_extract，不用成员名创建文件、不加载外部解码程序。
系统不提供所需 ABI 时返回不支持，保留容器和待办。独立进程限时限内存，
不将进程隔离视为权限沙箱。
"""

import ctypes as ct
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path, PurePosixPath

MIB = 1024**2
MAX_FILES = 1500
MAX_BYTES = 4096 * MIB
MAX_NAME = 768
BLOCKED = re.compile(
    r"\.(?:exe|msi|dll|bat|cmd|ps1|vbs|jar|lnk|vbe|hta|js|jse|scr|com|cpl|pif|xll|xlsm|docm|pptm|wsf|reg)$",
    re.I,
)


class FormatUnavailable(Exception):
    pass


def safe_name(name):
    return bool(
        name
        and len(name) <= MAX_NAME
        and not name.startswith("/")
        and not re.search(r"[:\x00-\x1f\x7f]", name)
        and ".." not in PurePosixPath(name).parts
        and not BLOCKED.search(name.rstrip(" ."))
    )


def library():
    if os.name != "nt":
        raise FormatUnavailable()
    directory = ct.create_unicode_buffer(32768)
    length = ct.windll.kernel32.GetSystemDirectoryW(directory, len(directory))
    if not 0 < length < len(directory):
        raise FormatUnavailable()
    try:
        dll = ct.CDLL(str(Path(directory.value) / "archiveint.dll"))
        pointer = ct.c_void_p

        def bind(symbol, args, result=ct.c_int):
            func = getattr(dll, "archive_" + symbol)
            func.argtypes = args
            func.restype = result
            return func

        return {
            "new": bind("read_new", [], pointer),
            "free": bind("read_free", [pointer]),
            "rar": bind("read_support_format_rar", [pointer]),
            "rar5": bind("read_support_format_rar5", [pointer]),
            "7z": bind("read_support_format_7zip", [pointer]),
            "open": bind("read_open_filename_w", [pointer, ct.c_wchar_p, ct.c_size_t]),
            "next": bind("read_next_header", [pointer, ct.POINTER(pointer)]),
            "name": bind("entry_pathname_w", [pointer], ct.c_wchar_p),
            "kind": bind("entry_filetype", [pointer], ct.c_uint),
            "size_set": bind("entry_size_is_set", [pointer]),
            "size": bind("entry_size", [pointer], ct.c_int64),
            "symlink": bind("entry_symlink_w", [pointer], pointer),
            "hardlink": bind("entry_hardlink_w", [pointer], pointer),
            "encrypted": bind("entry_is_encrypted", [pointer]),
            "read": bind("read_data", [pointer, pointer, ct.c_size_t], ct.c_ssize_t),
            "skip": bind("read_data_skip", [pointer]),
        }
    except (OSError, AttributeError) as exc:
        raise FormatUnavailable() from exc


def members(source, destination, floor):
    """只有完整、未加密、普通文件类型的 .pdf 才允许输出字节。"""
    fmt = source.suffix.lower().lstrip(".")
    if fmt not in {"rar", "7z"}:
        raise ValueError("压缩格式不支持")
    f = library()
    handle = f["new"]()
    if not handle:
        raise FormatUnavailable()
    try:
        if f[fmt](handle) != 0 or (fmt == "rar" and f["rar5"](handle) != 0):
            raise FormatUnavailable()
        if f["open"](handle, str(source), 65536) != 0:
            raise ValueError("容器不可读")
        index = []
        total = 0
        budget = min(MAX_BYTES, source.stat().st_size * 250)
        buf = ct.create_string_buffer(MIB)
        while True:
            info = ct.c_void_p()
            status = f["next"](handle, ct.byref(info))
            if status == 1:
                break
            if status != 0 or not info:
                raise ValueError("成员表损坏或受限")
            if len(index) >= MAX_FILES:
                raise ValueError("成员数量超限")
            name = (f["name"](info) or "").replace("\\", "/")
            mode = f["kind"](info) & 0xFFFF
            size = f["size"](info)
            i = len(index)
            entry = {"index": i, "name": name[:MAX_NAME], "bytes": size}
            index.append(entry)
            if (
                not safe_name(name)
                or f["symlink"](info)
                or f["hardlink"](info)
                or f["encrypted"](info)
                or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
            ):
                entry["state"] = "unsafe"
            elif stat.S_ISDIR(mode):
                entry["state"] = "directory"
            elif not f["size_set"](info) or size < 0 or size > budget - total:
                raise ValueError("压缩成员长度或总展开量异常")
            else:
                total += size
                if name.lower().endswith(".pdf"):
                    if shutil.disk_usage(destination).free - floor < size:
                        raise BufferError()
                    out = destination / f"{i:04d}.part"
                    n = 0
                    with out.open("xb") as stream:
                        while True:
                            length = f["read"](handle, buf, len(buf))
                            if length == 0:
                                break
                            if not 0 < length <= len(buf) or n + length > size:
                                raise ValueError("压缩成员内容异常")
                            if shutil.disk_usage(destination).free - floor < length:
                                raise BufferError()
                            stream.write(buf.raw[:length])
                            n += length
                    if n != size:
                        raise ValueError("压缩成员截断")
                    entry["state"] = "pdf"
                    continue
                entry["state"] = "retained"
            if f["skip"](handle) < 0:
                raise ValueError("无法跳过压缩成员")
        return index
    finally:
        f["free"](handle)


def main():
    try:
        original = Path(sys.argv[1])
        out = Path.cwd()
        rows = members(original, out, int(sys.argv[2]))
        (out / "members.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return 0
    except FormatUnavailable:
        return 5
    except BufferError:
        return 4
    except (ValueError, OSError, OverflowError):
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
