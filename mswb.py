#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mswb.py — Microsoft Whiteboard 白板存档工具（核心库 + 命令行）
==============================================================

不依赖任何第三方库（纯 Python 标准库，Python 3.8+）。

它围绕**官方白板应用唯一的数据面**工作：本地库（LevelDB 原生对象库 + 图片资产）。
官方应用没有任何文件式"导入/导出"，所以"把官方白板导出、再导回官方白板"在本工具里
= 整库快照（导出）+ 整库写回（导回），可跨机器搬运。

四件事：
  1) 备份 / 校验 / 恢复   本机微软白板应用的本地库与图片资产，SHA-256 逐文件校验、可回滚
  2) 迁移包               备份 + 白板文件 + 清单 → 单个 .mswbpack，另一台机器上校验后落地
  3) 解析本地库            自研 LevelDB 只读读取器：键/类名统计、资产还原、文本抢救
  4) 白板文件甄别          .whiteboard 到底是真 Fluid 容器、还是自己造的合成文件；结构树 / 往返重建

命令：
  mswb scan                              扫描本机白板数据源（含真伪初判）
  mswb backup  [-o DIR] [--zip]          全量备份
  mswb verify  ARCHIVE                   校验备份（SHA-256）
  mswb list    ARCHIVE                   列出备份内容
  mswb restore ARCHIVE [--yes] [--force] 恢复备份到本机应用目录
  mswb pack    ARCHIVE -o X.mswbpack     打成迁移包
  mswb unpack  X.mswbpack [-o DIR]       校验并展开迁移包
  mswb dump    [--store DIR] [-o DIR]    解析本地库 → JSONL / 资产 / 文本
  mswb check   FILE.whiteboard           甄别：真 Fluid 容器 / 自造合成 / 损坏
  mswb info    FILE.whiteboard           查看结构（节点、类型、媒体、文本）
  mswb export  FILE.whiteboard [-o DIR]  导出 JSON / 报告 / SVG / 字符串
  mswb build   IR.json -o OUT.whiteboard 由 JSON 重建 .whiteboard（无损往返）
  mswb svg     IN.svg -o OUT.png         把 SVG 渲染成高分辨率 PNG（给官方应用插入图片用）
  mswb selftest                          自检

设计原则：**只读**。除 restore / build / svg 的显式输出外，不改动任何原始数据。
.zclboard 属于另一款白板（银河白板），本工具一律不处理、不备份。
"""

import argparse
import base64
import ctypes
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter, OrderedDict

TOOL = "MSWB 存档工具"
VERSION = "2.1.0"
MANIFEST_NAME = "manifest.json"
INDEX_NAME = "index.json"
ARCHIVE_TAG = "MSWB-Backup"

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


# =============================================================================
# 0. 通用工具
# =============================================================================
def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def now_stamp():
    return time.strftime("%Y%m%d-%H%M%S")


def ensure_dir(p):
    if p and not os.path.isdir(p):
        os.makedirs(p, exist_ok=True)
    return p


def sha256_file(path, bufsize=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def rel_posix(path, root):
    return os.path.relpath(path, root).replace("\\", "/")


def default_out_dir():
    return os.path.join(os.path.expanduser("~"), "Documents", "MSWB-存档")


def _read_shared(path):
    """以共享方式读取被占用的文件（LevelDB 正在写入时也能读）。"""
    GENERIC_READ = 0x80000000
    FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
    OPEN_EXISTING = 3
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    h = k32.CreateFileW(ctypes.c_wchar_p(path), GENERIC_READ, FILE_SHARE_ALL,
                        None, OPEN_EXISTING, 0x80, None)
    if h in (None, ctypes.c_void_p(-1).value, 0xFFFFFFFFFFFFFFFF):
        raise OSError(ctypes.get_last_error(), "CreateFileW failed", path)
    try:
        chunks = []
        buf = ctypes.create_string_buffer(1 << 20)
        read = ctypes.c_ulong(0)
        while True:
            ok = k32.ReadFile(ctypes.c_void_p(h), buf, len(buf),
                              ctypes.byref(read), None)
            if not ok:
                raise OSError(ctypes.get_last_error(), "ReadFile failed", path)
            if read.value == 0:
                break
            chunks.append(buf.raw[: read.value])
        return b"".join(chunks)
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))


def copy_any(src, dst):
    """复制文件；被独占占用时改用共享读取。返回 (ok, note)。"""
    ensure_dir(os.path.dirname(dst))
    try:
        shutil.copy2(src, dst)
        return True, ""
    except Exception as e1:
        try:
            data = _read_shared(src)
            with open(dst, "wb") as f:
                f.write(data)
            try:
                st = os.stat(src)
                os.utime(dst, (st.st_atime, st.st_mtime))
            except Exception:
                pass
            return True, "shared-read"
        except Exception as e2:
            return False, "%s / %s" % (e1.__class__.__name__, e2.__class__.__name__)


# =============================================================================
# 1. 数据源发现
# =============================================================================
PACKAGE_PATTERNS = (
    "Microsoft.Whiteboard_8wekyb3d8bbwe",
    "Microsoft.Whiteboard.Optimized_8wekyb3d8bbwe",
)

BOARD_EXTS = (".whiteboard",)
# 另一款白板（银河白板）的存档扩展名：明确不管，只统计跳过数量
FOREIGN_EXTS = (".zclboard",)
FOREIGN_SKIPPED = {"count": 0, "samples": []}


def packages_root():
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "Packages")


TESTED_VERSION = "20.11214.5532.0"


def find_stores(fallback=True):
    """返回本机微软白板应用的本地数据目录。

    正常情况是 LocalState 下的 SURFACE-* 子目录；若某个版本改了目录命名，
    fallback=True 时接受“看着像 LevelDB 库”的目录，并打上 nonstandard 标记。
    """
    out = []
    root = packages_root()
    if not root or not os.path.isdir(root):
        return out
    for pkg in sorted(os.listdir(root)):
        if pkg not in PACKAGE_PATTERNS and not pkg.lower().startswith("microsoft.whiteboard"):
            continue
        base = os.path.join(root, pkg, "LocalState")
        if not os.path.isdir(base):
            continue
        for name in sorted(os.listdir(base)):
            d = os.path.join(base, name)
            if not os.path.isdir(d):
                continue
            low = name.lower()
            if any(tag in low for tag in BACKUP_TAGS):
                continue
            std = bool(re.match(r"^SURFACE-[\d.]+$", name, re.I))
            if not std and not (fallback and _looks_like_store(d)):
                continue
            files = [f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f))]
            ldb = [f for f in files if f.lower().endswith(".ldb")]
            out.append({
                "package": pkg,
                "name": name,
                "path": d,
                "ldb_count": len(ldb),
                "nonstandard": not std,
                "bytes": sum(os.path.getsize(os.path.join(d, f)) for f in files),
            })
    return out


def _version_from_name(name):
    for p in name.split("_")[1:]:
        if re.fullmatch(r"\d+(\.\d+){2,3}", p):
            return p
    return ""


def _version_map():
    """从 WindowsApps 目录名里取“家族名 → 版本”。取不到就返回空表。"""
    m = {}
    base = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "WindowsApps")
    try:
        names = os.listdir(base)
    except OSError:
        return m
    for n in names:
        if not n.lower().startswith("microsoft.whiteboard"):
            continue
        fam = n.split("_")[0].lower()
        ver = _version_from_name(n)
        if ver:
            m[fam] = ver
    return m


def app_versions():
    """本机装着的微软白板包与版本号。"""
    out = []
    root = packages_root()
    if not root or not os.path.isdir(root):
        return out
    vmap = _version_map()
    for pkg in sorted(os.listdir(root)):
        if not pkg.lower().startswith("microsoft.whiteboard"):
            continue
        fam = pkg.split("_")[0].lower()
        out.append({"package": pkg, "version": vmap.get(fam) or _version_from_name(pkg)})
    return out


def leveldb_comparator(dbdir):
    """从 MANIFEST 里读出 LevelDB 用的比较器名字。"""
    try:
        names = [n for n in os.listdir(dbdir) if n.upper().startswith("MANIFEST")]
    except OSError:
        return None
    for n in names:
        try:
            with open(os.path.join(dbdir, n), "rb") as f:
                head = f.read(8192)
        except OSError:
            continue
        m = re.search(rb"[A-Za-z][A-Za-z0-9_.]{4,48}Comparator", head)
        if m:
            return m.group(0).decode("ascii", "replace")
    return None


def doctor(progress=None):
    """兼容性自检：换版本前后先跑这个，看工具还能不能认这套数据。"""
    log = progress or (lambda m: None)
    res = {"versions": app_versions(), "stores": [], "warnings": [],
           "tested": TESTED_VERSION}
    vers = {v["version"] for v in res["versions"] if v["version"]}
    if not res["versions"]:
        res["warnings"].append("没找到微软白板的应用包：可能没装，或者包名/安装方式变了")
    elif vers and TESTED_VERSION not in vers:
        res["warnings"].append(
            "装的是 %s；工具只在 %s 上验证过（其他版本多半也能用，但要先看下面的读数）"
            % ("/".join(sorted(vers)), TESTED_VERSION))

    stores = find_stores()
    if not stores:
        res["warnings"].append(
            "没找到本地库目录：这个版本可能换了存储位置或存储方式，先别备份/覆盖，把这段发我")
    for s in stores:
        log("检查 %s / %s …" % (s["package"], s["name"]))
        item = {"package": s["package"], "name": s["name"], "path": s["path"],
                "files": len([f for f in os.listdir(s["path"])
                              if os.path.isfile(os.path.join(s["path"], f))]),
                "ldb": s["ldb_count"], "bytes": s["bytes"],
                "nonstandard": s.get("nonstandard", False)}
        try:
            kv, seq = read_leveldb(s["path"], with_seq=True)
            item["keys"], item["max_seq"] = len(kv), seq
        except Exception as e:  # noqa: BLE001
            item["keys"], item["max_seq"] = None, None
            res["warnings"].append("%s 读不出来（%s）：存储格式可能变了，备份可以，融合别做"
                                   % (s["name"], e))
        logname = pick_log(s["path"])
        item["log"] = logname
        if logname:
            recs, clean = journal_scan(os.path.join(s["path"], logname))
            item["log_records"], item["log_clean"] = recs, clean
            if not clean:
                res["warnings"].append("%s 的日志尾部有半截记录（上次可能被强杀）；"
                                       "融合会另建新日志，不受影响" % s["name"])
        else:
            item["log_records"], item["log_clean"] = 0, True
            res["warnings"].append("%s 没有 .log（数据都在 .ldb 里）：融合会新建日志，可用"
                                   % s["name"])
        mst = manifest_state(s["path"])
        item["manifest_log"] = (mst or {}).get("log_number")
        if not mst:
            res["warnings"].append("%s 的 MANIFEST 读不懂：只能整库替换，别用融合" % s["name"])
        comp = leveldb_comparator(s["path"])
        item["comparator"] = comp
        if comp and "Bytewise" not in comp:
            res["warnings"].append("%s 用了非字节序比较器 %s：融合不安全，只能整库替换"
                                   % (s["name"], comp))
        if item["nonstandard"]:
            res["warnings"].append("%s 不是 SURFACE-* 命名，是按兜底规则认出来的，请确认它是白板的库"
                                   % s["name"])
        res["stores"].append(item)
    return res


def find_board_files(roots=None, max_depth=4, limit=2000):
    """在常见目录里找 .whiteboard 文件；.zclboard 只计数，不收录。"""
    if roots is None:
        home = os.path.expanduser("~")
        roots = [
            os.path.join(home, "OneDrive", "Whiteboards"),
            os.path.join(home, "OneDrive"),
            os.path.join(home, "Desktop"),
            os.path.join(home, "Documents"),
            os.path.join(home, "Downloads"),
        ]
    found, seen = [], set()
    FOREIGN_SKIPPED["count"] = 0
    FOREIGN_SKIPPED["samples"] = []
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        base_depth = root.rstrip("\\/").count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.count(os.sep) - base_depth
            if depth >= max_depth:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames
                           if d.lower() not in ("appdata", "node_modules", ".git", "$recycle.bin")
                           and not d.lower().startswith("mswb-backup-")
                           and ".pre-restore-" not in d.lower()
                           and not d.lower().endswith(".mswbpack")]
            for fn in filenames:
                low = fn.lower()
                if low.endswith(FOREIGN_EXTS):
                    FOREIGN_SKIPPED["count"] += 1
                    if len(FOREIGN_SKIPPED["samples"]) < 5:
                        FOREIGN_SKIPPED["samples"].append(os.path.join(dirpath, fn))
                    continue
                if low.endswith(BOARD_EXTS):
                    p = os.path.join(dirpath, fn)
                    key = p.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        st = os.stat(p)
                        found.append({"path": p, "size": st.st_size, "mtime": int(st.st_mtime)})
                    except OSError:
                        pass
                    if len(found) >= limit:
                        return found
    return found


def find_onedrive_whiteboards():
    home = os.path.expanduser("~")
    cands = [os.path.join(home, "OneDrive", "Whiteboards"),
             os.path.join(home, "OneDrive - 个人", "Whiteboards")]
    return [c for c in cands if os.path.isdir(c)]


# =============================================================================
# 2. LevelDB 只读读取器（纯 Python）
# =============================================================================
def _varint(b, i):
    r = 0
    s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if not c & 0x80:
            return r, i
        s += 7


def snappy_decompress(b):
    """snappy raw 解压（LevelDB block 压缩类型 1）。"""
    n, i = _varint(b, 0)
    out = bytearray()
    blen = len(b)
    while i < blen:
        tag = b[i]
        i += 1
        t = tag & 3
        if t == 0:
            ln = tag >> 2
            if ln < 60:
                ln += 1
            else:
                nb = ln - 59
                ln = int.from_bytes(b[i:i + nb], "little") + 1
                i += nb
            out += b[i:i + ln]
            i += ln
        else:
            if t == 1:
                ln = 4 + ((tag >> 2) & 7)
                off = ((tag >> 5) << 8) | b[i]
                i += 1
            elif t == 2:
                ln = (tag >> 2) + 1
                off = int.from_bytes(b[i:i + 2], "little")
                i += 2
            else:
                ln = (tag >> 2) + 1
                off = int.from_bytes(b[i:i + 4], "little")
                i += 4
            start = len(out) - off
            if start < 0:
                raise ValueError("snappy: bad offset")
            if off >= ln:
                out += out[start:start + ln]
            else:
                for k in range(ln):
                    out.append(out[start + k])
    return bytes(out[:n])


def _block_entries(data):
    n = len(data)
    if n < 5:
        return
    nr = struct.unpack("<I", data[-4:])[0]
    limit = n - 4 - 4 * nr
    if limit <= 0:
        return
    i, key = 0, b""
    while i < limit:
        shared, i = _varint(data, i)
        nonshared, i = _varint(data, i)
        vlen, i = _varint(data, i)
        key = key[:shared] + data[i:i + nonshared]
        i += nonshared
        val = data[i:i + vlen]
        i += vlen
        yield key, val


def _read_block(f, off, size):
    f.seek(off)
    data = f.read(size)          # 注意：BlockHandle.size 不含 5 字节 trailer
    trailer = f.read(5)
    ctype = trailer[0] if trailer else 0
    if ctype == 1:
        data = snappy_decompress(data)
    elif ctype != 0:
        raise ValueError("unsupported compression %d" % ctype)
    return data


MAGIC = 0xdb4775248b80fb57


def iter_sstable(path):
    with open(path, "rb") as f:
        f.seek(-48, os.SEEK_END)
        footer = f.read(48)
        if len(footer) != 48 or struct.unpack("<Q", footer[-8:])[0] != MAGIC:
            raise ValueError("不是 LevelDB SSTable：%s" % os.path.basename(path))
        i = 0
        _mo, i = _varint(footer, i)
        _ms, i = _varint(footer, i)
        io, i = _varint(footer, i)
        isz, i = _varint(footer, i)
        for _key, handle in _block_entries(_read_block(f, io, isz)):
            h = 0
            o, h = _varint(handle, h)
            s, h = _varint(handle, h)
            for k, v in _block_entries(_read_block(f, o, s)):
                yield k, v


def iter_journal(path):
    with open(path, "rb") as f:
        data = f.read()
    BS = 32768
    pos, buf = 0, b""
    while pos < len(data):
        blk = data[pos:pos + BS]
        pos += BS
        i = 0
        while i + 7 <= len(blk):
            length = int.from_bytes(blk[i + 4:i + 6], "little")
            typ = blk[i + 6]
            if typ == 0 and length == 0:
                break
            rec = blk[i + 7:i + 7 + length]
            if typ == 1:
                if rec:
                    yield rec
                buf = b""
            elif typ == 2:
                buf = rec
            elif typ == 3:
                buf += rec
            elif typ == 4:
                buf += rec
                yield buf
                buf = b""
            i += 7 + length


def read_leveldb(dbdir, with_seq=False):
    """读取整个库，返回 {user_key: value}（按 seq 取最新，跳过删除标记）。"""
    best = {}
    files = sorted(f for f in os.listdir(dbdir) if f.lower().endswith(".ldb"))
    for name in files:
        p = os.path.join(dbdir, name)
        try:
            for ik, v in iter_sstable(p):
                trailer = struct.unpack("<Q", ik[-8:])[0]
                seq, typ = trailer >> 8, trailer & 0xFF
                uk = ik[:-8]
                cur = best.get(uk)
                if cur is None or seq > cur[0]:
                    best[uk] = (seq, typ, v)
        except Exception:
            continue
    mst = manifest_state(dbdir)
    log_min = mst["log_number"] if mst else None
    prev = mst["prev_log_number"] if mst else 0
    for name in sorted(f for f in os.listdir(dbdir) if f.lower().endswith(".log")):
        if mst:
            no = _file_no(name)
            if no < log_min and no != prev:
                continue        # 过期日志：应用不会重放，读它只会把已删除的旧对象读回来
        p = os.path.join(dbdir, name)
        try:
            recs, _clean = _log_read(p)
            for rec in recs:
                if len(rec) < 12:
                    continue
                seq = struct.unpack("<Q", rec[:8])[0]
                cnt = struct.unpack("<I", rec[8:12])[0]
                i = 12
                for _ in range(cnt):
                    if i >= len(rec):
                        break
                    tag = rec[i]
                    i += 1
                    klen, i = _varint(rec, i)
                    key = rec[i:i + klen]
                    i += klen
                    if tag == 1:
                        vlen, i = _varint(rec, i)
                        val = rec[i:i + vlen]
                        i += vlen
                        cur = best.get(key)
                        if cur is None or seq >= cur[0]:
                            best[key] = (seq, 1, val)
                    else:
                        cur = best.get(key)
                        if cur is None or seq >= cur[0]:
                            best[key] = (seq, 0, b"")
                    seq += 1
        except Exception:
            continue
    kv = {k: v for k, (s, t, v) in best.items() if t == 1}
    if with_seq:
        return kv, (max((s for (s, _t, _v) in best.values()), default=0))
    return kv


# =============================================================================
# 5b. 往 LevelDB 里追加数据（融合用）
#     只做一件事：在现成的 .log 末尾追加合法的 journal 记录。
#     不碰 SST、不碰 MANIFEST —— 让应用自己在下一次打开时把这些记录合并进库。
# =============================================================================
_CRC32C_TABLE = None


def _crc32c_table():
    global _CRC32C_TABLE
    if _CRC32C_TABLE is None:
        poly = 0x82F63B78
        tbl = []
        for i in range(256):
            c = i
            for _ in range(8):
                c = (c >> 1) ^ (poly if c & 1 else 0)
            tbl.append(c)
        _CRC32C_TABLE = tbl
    return _CRC32C_TABLE


def crc32c(data):
    tbl = _crc32c_table()
    c = 0xFFFFFFFF
    for b in data:
        c = tbl[(c ^ b) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def _masked_crc(data):
    c = crc32c(data)
    return (((c >> 15) | ((c << 17) & 0xFFFFFFFF)) + 0xA282EAD8) & 0xFFFFFFFF


def _put_varint(n):
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _log_read(path):
    """读 LevelDB 日志，返回 (完整记录列表, 尾部是否干净)。

    跨块片段会自动拼接；尾部半截记录只标记为“不干净”，不抛错。
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return [], False
    BS = 32768
    out, pos, buf, in_frag, clean = [], 0, bytearray(), False, True
    while pos < len(data):
        blk = data[pos:pos + BS]
        pos += BS
        i = 0
        while i + 7 <= len(blk):
            length = int.from_bytes(blk[i + 4:i + 6], "little")
            typ = blk[i + 6]
            if typ == 0 and length == 0:
                break                      # 块尾填充，跳到下一块
            end = i + 7 + length
            if end > len(blk):
                clean = False              # 半截记录
                break
            want = int.from_bytes(blk[i:i + 4], "little")
            frag = blk[i + 7:end]
            if _masked_crc(bytes([typ]) + frag) != want:
                clean = False              # 校验不过（写了一半/位翻转），后面的都不算
                break
            i = end
            if typ == 1:                   # FULL
                out.append(bytes(frag))
                buf, in_frag = bytearray(), False
            elif typ == 2:                 # FIRST
                buf, in_frag = bytearray(frag), True
            elif typ == 3:                 # MIDDLE
                if in_frag:
                    buf += frag
            elif typ == 4:                 # LAST
                if in_frag:
                    buf += frag
                    out.append(bytes(buf))
                buf, in_frag = bytearray(), False
            else:
                clean = False
                break
        if not clean:
            break
    if in_frag:
        clean = False
    return out, clean


def journal_scan(path):
    """扫一遍日志，返回 (记录数, 是否干净收尾)。"""
    recs, clean = _log_read(path)
    return len(recs), clean


def _read_slice(b, i):
    n, i = _varint(b, i)
    return b[i:i + n], i + n


def manifest_state(dbdir):
    """解析 CURRENT / MANIFEST，读出版本状态（日志号、下一个文件号、最后序号）。"""
    try:
        with open(os.path.join(dbdir, "CURRENT"), encoding="utf-8", errors="replace") as f:
            cur = f.read().strip()
    except OSError:
        return None
    path = os.path.join(dbdir, cur)
    if not os.path.isfile(path):
        return None
    recs, _clean = _log_read(path)
    st = {"manifest": cur, "comparator": None, "log_number": 0,
          "prev_log_number": 0, "next_file_number": 2, "last_sequence": 0,
          "files": 0}
    for p in recs:
        i = 0
        while i < len(p):
            try:
                tag, i = _varint(p, i)
                if tag == 1:                          # comparator
                    data, i = _read_slice(p, i)
                    st["comparator"] = data.decode("ascii", "replace")
                elif tag == 2:                        # log number
                    st["log_number"], i = _varint(p, i)
                elif tag == 3:                        # next file number
                    st["next_file_number"], i = _varint(p, i)
                elif tag == 4:                        # last sequence
                    st["last_sequence"], i = _varint(p, i)
                elif tag == 9:                        # prev log number
                    st["prev_log_number"], i = _varint(p, i)
                elif tag == 5:                        # compact pointer
                    _lvl, i = _varint(p, i)
                    _k, i = _read_slice(p, i)
                elif tag == 6:                        # deleted file
                    _lvl, i = _varint(p, i)
                    _n, i = _varint(p, i)
                elif tag == 7:                        # new file
                    _lvl, i = _varint(p, i)
                    _n, i = _varint(p, i)
                    _sz, i = _varint(p, i)
                    _a, i = _read_slice(p, i)
                    _b, i = _read_slice(p, i)
                    st["files"] += 1
                else:
                    break
            except Exception:  # noqa: BLE001
                break
    return st


def pick_log(dbdir):
    logs = [f for f in os.listdir(dbdir) if f.lower().endswith(".log")]
    if not logs:
        return None

    def num(n):
        m = re.match(r"(\d+)", n)
        return int(m.group(1)) if m else -1
    return max(logs, key=num)


class _LogAppender:
    """按 LevelDB 日志格式往文件末尾写记录（自动按 32KB 分块、分片）。"""

    def __init__(self, path):
        self.path = path
        self.f = open(path, "ab")
        self.off = os.path.getsize(path)

    def add(self, data):
        first = True
        while data:
            room = 32768 - (self.off % 32768)
            if room < 7:
                self.f.write(b"\x00" * room)
                self.off += room
                room = 32768
            take = min(len(data), room - 7)
            frag, data = data[:take], data[take:]
            if first and not data:
                typ = 1
            elif first:
                typ = 2
            elif data:
                typ = 3
            else:
                typ = 4
            hdr = struct.pack("<IHB", _masked_crc(bytes([typ]) + frag), len(frag), typ)
            self.f.write(hdr + frag)
            self.off += 7 + len(frag)
            first = False

    def close(self):
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
        except OSError:
            pass
        self.f.close()


def _ve(tag, data):
    """一条 VersionEdit 字段：tag + 内容（varint 字段不再带长度前缀）。"""
    return _put_varint(tag) + data


def _file_no(name):
    m = re.match(r"(\d+)", name)
    return int(m.group(1)) if m else -1


def append_objects(dbdir, additions, log=None):
    """把 additions 写成一个**新的 .log**，并在 MANIFEST 末尾追加一条版本记录。

    不往旧日志尾巴上接，原因有三个（都实际踩过）：
      · 应用正常退出后可能根本没有 .log（数据全在 .ldb 里）；
      · 旧日志可能已被判为过期（文件号 < MANIFEST 里的日志号），接上去不会被重放；
      · 强杀进程会在日志尾巴留半截记录，接上去必坏。
    新日志号比现有所有文件都大，MANIFEST 同步更新日志号 / 下一个文件号 / 最后序号。
    """
    log = log or (lambda m: None)
    st = manifest_state(dbdir)
    if not st:
        raise RuntimeError("读不懂这个库的 MANIFEST，为安全起见不做融合")

    nums = []
    for n in os.listdir(dbdir):
        m = re.match(r"(\d+)\.(log|ldb|sst)$", n, re.I)
        if m:
            nums.append(int(m.group(1)))
        elif n.upper().startswith("MANIFEST-"):
            try:
                nums.append(int(n.split("-", 1)[1]))
            except ValueError:
                pass
    new_no = max([st["next_file_number"]] + [x + 1 for x in nums])
    logname = "%06d.log" % new_no
    while os.path.exists(os.path.join(dbdir, logname)):
        new_no += 1
        logname = "%06d.log" % new_no

    # 1) 把“应用现在还会重放”的旧日志整条搬进新日志，序号原样保留
    kept, max_seq = [], st["last_sequence"]
    for n in sorted(os.listdir(dbdir)):
        if not n.lower().endswith(".log"):
            continue
        no = _file_no(n)
        if no < st["log_number"] and no != st["prev_log_number"]:
            continue                      # 过期日志，应用本来就不会重放
        recs, _clean = _log_read(os.path.join(dbdir, n))
        for p in recs:
            if len(p) < 12:
                continue
            seq = int.from_bytes(p[0:8], "little")
            cnt = int.from_bytes(p[8:12], "little")
            if cnt and seq + cnt - 1 > max_seq:
                max_seq = seq + cnt - 1
            kept.append(p)

    # 2) 新对象按 key 升序编成若干批（LevelDB 批次里的条目本来就要按 key 有序）
    start = max_seq + 1
    seq = start
    items = sorted(additions.items()) if hasattr(additions, "items") else sorted(additions)
    batch, blen, fresh = [], 0, []
    for k, v in items:
        e = b"\x01" + _put_varint(len(k)) + k + _put_varint(len(v)) + v
        if blen and blen + len(e) > 15000:
            fresh.append(struct.pack("<QI", seq, len(batch)) + b"".join(batch))
            seq += len(batch)
            batch, blen = [], 0
        batch.append(e)
        blen += len(e)
    if batch:
        fresh.append(struct.pack("<QI", seq, len(batch)) + b"".join(batch))
        seq += len(batch)
    last_seq = max(max_seq, seq - 1)

    # 3) 写新日志
    ap = _LogAppender(os.path.join(dbdir, logname))
    try:
        for p in kept:
            ap.add(p)
        for p in fresh:
            ap.add(p)
    finally:
        ap.close()

    # 4) MANIFEST 末尾追加版本记录：日志号 → 新日志，下一个文件号 → 新号 + 1
    edit = (_ve(9, _put_varint(0))
            + _ve(2, _put_varint(new_no))
            + _ve(3, _put_varint(new_no + 1))
            + _ve(4, _put_varint(last_seq)))
    ap = _LogAppender(os.path.join(dbdir, st["manifest"]))
    try:
        ap.add(edit)
    finally:
        ap.close()

    after = manifest_state(dbdir)
    if not after or after["log_number"] != new_no:
        raise RuntimeError("MANIFEST 更新后回读不一致，请把这段发我")
    log("  · 新建日志 %s，序号从 %d 起，MANIFEST 已更新" % (logname, start))
    return len(items), start, logname


def append_kv(dbdir, items, start_seq=None, log=None):
    """兼容旧调用（序号由库自己算）。"""
    return append_objects(dbdir, dict(items), log=log)


STORE_SKIP = ("LOCK", "CURRENT", "LOG", "LOG.OLD")


def _asset_files(dbdir):
    out = []
    for n in os.listdir(dbdir):
        low = n.lower()
        if n.upper() in STORE_SKIP:
            continue
        if low.endswith((".ldb", ".log", ".sst")) or low.startswith("manifest"):
            continue
        p = os.path.join(dbdir, n)
        if os.path.isfile(p):
            out.append(n)
    return out


def merge_store(base_dir, extra_dir, prefer="base", log=None):
    """把 extra_dir 里的对象并进 base_dir（base 保留，缺的补上）。

    prefer="base"    同一 key 两边都有时，留 base 的（当前这台机器为准）
    prefer="extra"   留 extra 的（以要导入的存档为准）
    """
    log = log or (lambda m: None)
    base_kv, base_seq = read_leveldb(base_dir, with_seq=True)
    extra_kv, _ = read_leveldb(extra_dir, with_seq=True)
    log("  · 目标库 %d 对象，待并入 %d 对象" % (len(base_kv), len(extra_kv)))

    add, conflicts = {}, 0
    for k, v in extra_kv.items():
        if k in base_kv:
            conflicts += 1
            if prefer == "extra" and v != base_kv[k]:
                add[k] = v
        else:
            add[k] = v

    copied = 0
    for n in _asset_files(extra_dir):
        dst = os.path.join(base_dir, n)
        if not os.path.exists(dst):
            shutil.copy2(os.path.join(extra_dir, n), dst)
            copied += 1

    if add:
        n, seq, logname = append_objects(base_dir, add, log=log)
    else:
        n, seq, logname = 0, base_seq, None
    log("  · 新增 %d 个对象，冲突 %d 个（%s 优先），补入资产 %d 个"
        % (n, conflicts, "目标库" if prefer == "base" else "存档", copied))
    if logname:
        log("  · 写入日志 %s（序号从 %d 起）" % (logname, seq))

    after, _ = read_leveldb(base_dir, with_seq=True)
    missing = [k for k in extra_kv if k not in after]
    log("  · 融合后 %d 对象；核对：存档里的对象缺失 %d 个" % (len(after), len(missing)))
    return {"base_before": len(base_kv), "extra": len(extra_kv), "added": n,
            "conflicts": conflicts, "assets": copied, "after": len(after),
            "missing": len(missing)}



_WEIRD_CHARS = set(")*}{~@^<>|`\\")


def _likely_text(s, min_len=8):
    """判断一段解码结果像不像人写的字。

    要求：够长、字母/汉字占比高、含 4 个以上连续字母或 2 个以上连续汉字、
    并且不能满是括号星号之类的符号——这样能把二进制噪声筛掉。
    """
    if len(s) < min_len:
        return False
    letters = sum(1 for c in s if c.isalpha())
    if letters < 4 or letters / float(len(s)) < 0.55:
        return False
    if not (re.search(r"[A-Za-z]{4,}", s) or re.search(r"[\u4e00-\u9fff]{2,}", s)):
        return False
    weird = sum(1 for c in s if c in _WEIRD_CHARS)
    if weird > max(1, len(s) * 0.08):
        return False
    return True


def extract_strings(data, min_len=4):
    """从二进制里抽取可读文本。

    三条保守规则，宁可少抽也不造假：
      1) ASCII 可打印串（要求字母占比够高，过滤二进制噪声）；
      2) UTF-8 里成串的汉字（随机二进制几乎不可能连续构成合法三字节汉字）；
      3) 仅当零字节占比很高（确实是 UTF-16 文本区）时，再按 UTF-16LE 解一遍，
         而且只接受纯英文/数字结果——避免把随机字节解成假汉字。
    """
    import html as _html
    out = []

    for m in re.finditer(rb"[\x20-\x7e]{%d,}" % min_len, data):
        s = m.group().decode("ascii")
        if _likely_text(s):
            out.append(s)

    for m in re.finditer(rb"(?:[\x20-\x7e]|[\xe3-\xe9][\x80-\xbf]{2}){4,}", data):
        try:
            s = m.group().decode("utf-8")
        except Exception:
            continue
        if any("\u4e00" <= c <= "\u9fff" for c in s) and _likely_text(s):
            out.append(s)

    if data.count(0) >= len(data) * 0.4:
        try:
            s16 = data.decode("utf-16-le", "ignore")
        except Exception:
            s16 = ""
        for m in re.finditer(r"[\x20-\x7e]{5,}", s16):
            s = m.group().strip()
            if _likely_text(s):
                out.append(s)

    # 富文本 <p>…</p>（白板文本对象常见形态）
    for m in re.finditer(rb"<p[^>]*>(.{0,4000}?)</p>", data, re.S):
        try:
            t = _html.unescape(re.sub(rb"<[^>]+>", b"", m.group(1)).decode("utf-8", "replace")).strip()
        except Exception:
            continue
        if len(t) >= 2:
            out.append(t)
    return out


def extract_richtext(blobs, min_len=2):
    """专门抽 <p> 富文本（最像白板里真实文字的部分）。"""
    import html as _html
    out = []
    for raw in blobs:
        for m in re.finditer(rb"<p[^>]*>(.{0,8000}?)</p>", raw, re.S):
            t = re.sub(rb"<[^>]+>", b"", m.group(1)).decode("utf-8", "replace")
            t = _html.unescape(t).strip()
            if len(t) >= min_len:
                out.append(t)
    return out


# =============================================================================
# 3. .whiteboard 解析（Fluid ODSP 容器 + SharedTree）
# =============================================================================
TYPE_NAMES = {
    "4607a883-8309-4839-9a83-875ccaca7e8d": "Board 白板根",
    "3232c460-343e-486b-8e21-df0f5b0f0126": "Paper 纸张/背景",
    "89d20bb0-91a1-4271-8787-c7d971a98f60": "Timer 计时器",
    "eeaea214-6a1f-4a3c-b4cf-ef38202af8d8": "VotingSessionInfo 投票",
    "ec9be0f3-fe07-4c97-8041-7b6498986b21": "Blueprint 模板",
    "e3e204d1-c1bc-57bc-b2a5-73d5dccb49f6": "SurItem 画布对象基类",
    "ff42e2b3-c846-44e6-934e-51463fc34d7d": "SurShape 形状",
    "e2eb1352-ea16-46ae-8c04-f2c20cfb474a": "SurPlainText 文本",
    "755697df-0ff8-5f2f-85a7-fe0e917d544a": "SurImg 图片",
    "c04f6a86-57ad-41a5-987c-7da40f076f7b": "SurGroup 组合",
    "b411b923-3baf-5d9b-afe1-3ae7cb671172": "SurSqink 墨迹",
    "5513b186-c137-5b0e-af1d-6cf4ddf06042": "SurSqtxt 方形文本",
    "99746e04-8d11-48bd-bcc1-761231422384": "SurSticker 贴纸",
    "05fd3a74-ad3c-566d-a631-bc8a8627a742": "SurList 列表",
    "346f7b83-5c80-4f88-b7ff-171b3f268189": "SurConnector 连接线",
    "5b127477-e64e-4144-a3f1-d341dedb61ae": "SurLineProps 线属性",
    "9f93fb81-279b-47d5-bbf8-3c37dbe0fb34": "SurFillProps 填充属性",
    "9e8d48f0-89d6-584e-81ae-5dc1a6c4b276": "SurHyperlink 超链接",
    "e91bf156-43d5-4bb8-89dc-74f23d78657f": "SurPaper 纸面",
    "3792af56-b090-5388-b872-932d7b678f72": "KernelMain 内核主字段",
    "e5bf7079-f6a0-5230-a006-266256be2cb8": "KernelSpan 文本段",
    "6f1f81ab-5a90-5778-bec6-834dd609e88d": "KernelPara 文本段",
    "0d9fce78-6659-5cc6-b7f5-3865cee3e683": "KernelFolio 文本页",
    "8c89d0ba-11bf-529a-b777-1c2c4f5af029": "KernelStringLit 字符串",
    "7635ba32-b3d3-5ab9-85c1-3bc81c6f7274": "KernelIntLit 整数",
    "51c58718-47b9-4fe4-ad46-56312f3b9e86": "SharedTree 文档根",
    "c48eea6d-ae8d-5427-851e-6becfd9bfba4": "形状:Cubic 矩形",
    "b2362728-4c1e-518f-be86-f2b693f7de96": "形状:SlantedCubic 斜矩形",
    "1101b97f-e306-5801-9fb5-bcc786a37987": "形状:Triangular 三角",
    "117835de-ff87-55b5-80f1-e2dd8165b9b3": "形状:WideRule 宽线",
    "4d3677ad-de7c-5f5b-8b7c-f86c2d187d2d": "形状:Dot 圆点",
    "c9bfd69f-ef42-54b3-8986-86b4c8d12008": "形状:CompactRule 细线",
    "9c59a5b7-56a6-5a7b-b175-087d5c97bd49": "形状:Graph 曲线",
    "260365d4-673e-5de9-a028-f3de409641e0": "形状:Neutral 中性",
}


def type_label(uuid):
    if not isinstance(uuid, str):
        return str(uuid)
    return TYPE_NAMES.get(uuid.lower(), uuid[:8] + "…")


class Whiteboard(object):
    """微软 .whiteboard 文件（Fluid 容器）。"""

    def __init__(self, path):
        self.path = path
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            self.data = json.load(f)
        if not isinstance(self.data, dict) or "trees" not in self.data:
            raise ValueError("不是微软 .whiteboard（缺少 trees 字段）")
        self.summary = None
        self.blobs = {}
        self._decode()

    def _decode(self):
        for b in self.data.get("blobs", []):
            try:
                raw = base64.b64decode(b["content"]) if b.get("encoding") == "base64" \
                    else b.get("content", "").encode()
            except Exception:
                continue
            self.blobs[b.get("id", "?")] = raw
            try:
                j = json.loads(raw)
            except Exception:
                continue
            if isinstance(j, dict) and "currentTree" in j:
                self.summary = j

    # --- 结构 ---
    def entries(self):
        out = []
        for t in self.data.get("trees", []):
            out.extend(t.get("entries", []))
        return out

    def root(self):
        return (self.summary or {}).get("currentTree")

    def iter_nodes(self, node=None, depth=0, parent=None):
        """深度优先遍历 SharedTree 节点。"""
        if node is None:
            node = self.root()
        if not isinstance(node, dict):
            return
        yield depth, parent, node
        for label, children in (node.get("traits") or {}).items():
            if isinstance(children, list):
                for c in children:
                    if isinstance(c, dict):
                        for item in self.iter_nodes(c, depth + 1, (node, label)):
                            yield item

    def stats(self):
        c = Counter()
        total = 0
        for depth, parent, n in self.iter_nodes():
            total += 1
            traits = tuple(sorted((n.get("traits") or {}).keys()))
            c[(n.get("definition"), traits)] += 1
        return total, c

    def canvas_items(self):
        """返回 Board 根节点下 boardItems 里的一级对象。"""
        root = self.root()
        for _depth, _p, n in self.iter_nodes(root):
            if (n.get("definition") or "").lower() == "4607a883-8309-4839-9a83-875ccaca7e8d":
                items = (n.get("traits") or {}).get("boardItems") or []
                return [x for x in items if isinstance(x, dict)]
        return []

    def strings(self, min_len=2):
        out = []

        def walk(v):
            if isinstance(v, str):
                if len(v) >= min_len:
                    out.append(v)
            elif isinstance(v, dict):
                for kk, vv in v.items():
                    walk(vv)
            elif isinstance(v, list):
                for vv in v:
                    walk(vv)

        for node in self.root() and [self.root()] or []:
            walk(node)
        return out

    def text_content(self):
        """尽力抽取可读文本：SharedTree 里的字符串 + blob 里的字符串。"""
        seen, out = set(), []
        for s in self.strings(3):
            if s not in seen and not re.match(r"^[0-9a-fA-F-]{20,}$", s):
                seen.add(s)
                out.append(s)
        return out

    def media(self):
        """blob 里内嵌的图片等二进制资源。"""
        out = []
        for bid, raw in self.blobs.items():
            if raw[:8] == b"\x89PNG\r\n\x1a\n":
                out.append((bid, "png", raw))
            elif raw[:3] == b"\xff\xd8\xff":
                out.append((bid, "jpg", raw))
        return out

    def summary_info(self):
        total, types = self.stats()
        items = self.canvas_items()
        return {
            "path": os.path.abspath(self.path),
            "size": os.path.getsize(self.path),
            "container_id": self.data.get("id"),
            "trees": len(self.data.get("trees", [])),
            "entries": len(self.entries()),
            "blobs": len(self.data.get("blobs", [])),
            "ops": len(self.data.get("ops", [])),
            "tree_version": (self.summary or {}).get("version"),
            "edits": len((self.summary or {}).get("edits", [])),
            "nodes": total,
            "canvas_items": len(items),
            "types": [{"uuid": k[0], "name": type_label(k[0]), "traits": list(k[1]), "count": v}
                      for k, v in types.most_common()],
            "media": [{"id": i, "kind": k, "bytes": len(r)} for i, k, r in self.media()],
        }

    # --- 导出 ---
    def export_ir(self):
        """无损中间表示：容器原文 + 树 + 解出的 blob。"""
        return {
            "format": "mswb-ir/1",
            "source": os.path.basename(self.path),
            "container": self.data,
            "blob_index": {k: {"bytes": len(v), "sha256": hashlib.sha256(v).hexdigest()}
                           for k, v in self.blobs.items()},
        }

    def export_svg(self):
        """尽力把画布内容画成 SVG。

        目前可靠支持的几何来源：payload._svg2wb（本工具族生成的文件）。
        微软原生文件的对象几何存放在未公开的内核字段里，这里只能给出空板 + 文本注记。
        """
        items = self.canvas_items()
        shapes = []
        for it in items:
            pl = it.get("payload")
            if isinstance(pl, dict) and isinstance(pl.get("_svg2wb"), dict):
                shapes.append(pl["_svg2wb"])
        if not shapes:
            return None

        def _f(v, d=0.0):
            try:
                return float(v)
            except (TypeError, ValueError):
                return d

        minx = min(_f(s.get("x")) for s in shapes)
        miny = min(_f(s.get("y")) for s in shapes)
        maxx = max(_f(s.get("x")) + _f(s.get("width"), 1.0) for s in shapes)
        maxy = max(_f(s.get("y")) + _f(s.get("height"), 1.0) for s in shapes)
        w, h = max(1, maxx - minx), max(1, maxy - miny)
        parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="%d %d %d %d" '
                 'width="%d" height="%d">' % (minx - 20, miny - 20, w + 40, h + 40, w + 40, h + 40),
                 '<rect x="%d" y="%d" width="%d" height="%d" fill="#ffffff"/>'
                 % (minx - 20, miny - 20, w + 40, h + 40)]
        for s in shapes:
            if s.get("kind") == "text":
                parts.append('<text x="%s" y="%s" font-size="%s" fill="%s">%s</text>'
                             % (s.get("x", 0), s.get("y", 0), s.get("fontSize", 14),
                                s.get("fill", "#000"), _xml_escape(str(s.get("text", "")))))
            else:
                parts.append('<rect x="%s" y="%s" width="%s" height="%s" rx="%s" fill="%s" stroke="%s"/>'
                             % (s.get("x", 0), s.get("y", 0), s.get("width", 1), s.get("height", 1),
                                s.get("rx", 0), s.get("fill", "none"), s.get("stroke") or "none"))
        parts.append("</svg>")
        return "\n".join(parts)

    def rebuild_bytes(self):
        """按容器原文重新序列化（无损往返）。"""
        return json.dumps(self.data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _xml_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def find_browser():
    cands = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def svg_to_png(svg_path, png_path, width=1600, height=1200, timeout=90):
    """用本机 Edge/Chrome 无头模式把 SVG 渲染成 PNG（无需第三方库）。"""
    exe = find_browser()
    if not exe:
        return False, "没找到 Edge/Chrome，无法渲染 PNG"
    svg_path = os.path.abspath(svg_path)
    png_path = os.path.abspath(png_path)
    html = ('<html><head><meta charset="utf-8"><style>html,body{margin:0;background:#fff}'
            'img{width:100vw;height:100vh;object-fit:contain}</style></head>'
            '<body><img src="%s"></body></html>' % os.path.basename(svg_path))
    hp = svg_path + ".preview.html"
    with open(hp, "w", encoding="utf-8") as f:
        f.write(html)
    cmd = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars",
           "--virtual-time-budget=10000",
           "--window-size=%d,%d" % (width, height),
           "--screenshot=" + png_path,
           "file:///" + hp.replace("\\", "/")]
    try:
        subprocess.run(cmd, capture_output=True, timeout=timeout)
    except Exception as e:
        return False, "渲染失败：%s" % e
    finally:
        try:
            os.remove(hp)
        except OSError:
            pass
    if os.path.isfile(png_path) and os.path.getsize(png_path) > 2048:
        return True, png_path
    return False, "渲染结果为空（SVG 可能没有可见内容）"


# =============================================================================
# 4. 白板文件甄别（真 Fluid 容器 / 自造合成 / 损坏）
# =============================================================================
# 判据只依赖文件自身可验证的结构，不猜来源：
#   1) 能不能当 Fluid ODSP 快照解开（trees + blobs + ops，且 <ds>/root/channels/<id>/header 指向一个 blob）
#   2) header blob 能不能解成 SharedTree 1.0 快照（version 0.0.2 + currentTree + definition）
#   3) 快照里的画布对象带不带原生内核字段（KernelMain / Sqink / ImgTraits …）
#   4) 有没有合成工具的指纹（payload._svg2wb）
KERNEL_MARKERS = ("KernelMain", "SurSqink", "Sqink", "SurShape", "ImgTraits",
                  "TextTraits", "SurPlainText", "SurImg", "SurGroup")
SYNTH_MARKERS = ("_svg2wb",)

VERDICT_TEXT = {
    "native": "原生格式（结构完整 + 带内核对象字段）",
    "synthetic": "自造/合成文件（格式合规，但不是应用导出的对象）",
    "container-only": "只有容器外壳（快照缺失或解不开）",
    "corrupt": "无法解析（不是 Fluid 容器）",
    "not-fluid": "不是 .whiteboard（可能是别的格式或已损坏）",
}


def classify_board_file(path):
    """甄别一个 .whiteboard：返回结构证据 + 判定。"""
    res = {
        "path": os.path.abspath(path),
        "size": os.path.getsize(path),
        "verdict": "corrupt",
        "verdict_text": "",
        "evidence": [],
        "container_id": None,
        "entries": 0,
        "paths": [],
        "has_protocol": False,
        "has_component": False,
        "header_blob": None,
        "snapshot": False,
        "snapshot_version": None,
        "nodes": 0,
        "canvas_items": 0,
        "kernel_hits": [],
        "synthetic_hits": [],
        "media": 0,
        "texts": [],
    }
    ev = res["evidence"]
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError as e:
        res["verdict"] = "not-fluid"
        ev.append("读不了文件：%s" % e)
        res["verdict_text"] = VERDICT_TEXT["not-fluid"]
        return res

    if head[:2] == b"\xff\xd8" or head[:4] == b"\x89PNG":
        res["verdict"] = "not-fluid"
        ev.append("开头是图片头（JPEG/PNG），不是 JSON 容器")
        res["verdict_text"] = VERDICT_TEXT["not-fluid"]
        return res
    if head[:2] == b"II" or head[:4] == b"MM\x00*":
        res["verdict"] = "not-fluid"
        ev.append("开头是 TIFF 头，属于另一款白板的存档")
        res["verdict_text"] = VERDICT_TEXT["not-fluid"]
        return res
    if head[:1] != b"{":
        res["verdict"] = "not-fluid"
        ev.append("开头不是 '{'，不是 JSON/Fluid 容器")
        res["verdict_text"] = VERDICT_TEXT["not-fluid"]
        return res

    try:
        wb = Whiteboard(path)
    except Exception as e:
        res["verdict"] = "corrupt"
        ev.append("JSON 解析失败：%s" % e)
        res["verdict_text"] = VERDICT_TEXT["corrupt"]
        return res

    d = wb.data
    res["container_id"] = d.get("id")
    ents = wb.entries()
    res["entries"] = len(ents)
    paths = [e.get("path", "") for e in ents]
    res["paths"] = paths
    ev.append("容器 id：%s" % (d.get("id") or "（缺）"))
    ev.append("trees/entries/blobs/ops：%d / %d / %d / %d"
              % (len(d.get("trees") or []), len(ents), len(d.get("blobs") or []), len(d.get("ops") or [])))

    res["has_protocol"] = any(p == ".protocol/attributes" for p in paths)
    res["has_component"] = any(p.endswith("/.component") for p in paths)
    hdr_paths = [p for p in paths if p.endswith("/header")]
    if hdr_paths:
        res["header_blob"] = hdr_paths[0]
    ev.append("协议属性：%s；ds 组件：%s；header 通道：%s"
              % ("有" if res["has_protocol"] else "无",
                 "有" if res["has_component"] else "无",
                 hdr_paths[0] if hdr_paths else "无"))

    snap = wb.summary
    if isinstance(snap, dict):
        res["snapshot"] = True
        res["snapshot_version"] = snap.get("version")
        ct = snap.get("currentTree") or {}
        ev.append("SharedTree 快照：version=%s，根 definition=%s，edits=%d"
                  % (snap.get("version"), str(ct.get("definition"))[:36],
                     len(snap.get("edits") or [])))
    else:
        ev.append("没有可解出的 SharedTree 快照（header blob 不存在或不是快照 JSON）")

    if res["snapshot"]:
        total, _types = wb.stats()
        res["nodes"] = total
        res["canvas_items"] = len(wb.canvas_items())
        ev.append("树节点：%d；boardItems 一级对象：%d" % (total, res["canvas_items"]))
        blob_text = b""
        for raw in wb.blobs.values():
            blob_text += raw[:2_000_000]
        text = blob_text.decode("utf-8", "ignore")
        res["kernel_hits"] = [m for m in KERNEL_MARKERS if m in text]
        res["synthetic_hits"] = [m for m in SYNTH_MARKERS if m in text]
        if res["kernel_hits"]:
            ev.append("快照里出现原生内核字段：%s" % "、".join(res["kernel_hits"][:6]))
        else:
            ev.append("快照里没有任何原生内核字段（KernelMain/Sqink/ImgTraits…）")
        if res["synthetic_hits"]:
            ev.append("发现合成工具指纹：payload.%s" % "、".join(res["synthetic_hits"]))
        media = wb.media()
        res["media"] = len(media)
        if media:
            ev.append("内嵌媒体：%s" % "、".join("%s(%s)" % (k, human_size(len(r))) for _i, k, r in media))
        try:
            texts = [t for t in wb.text_content() if len(t.strip()) >= 4][:8]
            res["texts"] = texts
            if texts:
                ev.append("可读文本：%s" % " / ".join(t.strip()[:30] for t in texts[:4]))
        except Exception:
            pass

    # 判定
    if not res["snapshot"]:
        res["verdict"] = "container-only" if (res["has_protocol"] or res["has_component"]) else "corrupt"
    elif res["synthetic_hits"]:
        res["verdict"] = "synthetic"
    elif res["kernel_hits"]:
        res["verdict"] = "native"
    elif res["canvas_items"] == 0:
        res["verdict"] = "container-only"
    else:
        res["verdict"] = "synthetic"
    res["verdict_text"] = VERDICT_TEXT[res["verdict"]]
    return res


# =============================================================================
# 5. 备份 / 校验 / 恢复
# =============================================================================
def _collect_store_files(store_dir):
    """列出库里需要备份的文件。LOCK/LOG 是 LevelDB 的锁与诊断日志，不含数据，跳过。"""
    items = []
    for dirpath, _dirnames, filenames in os.walk(store_dir):
        for fn in filenames:
            if fn.upper() in ("LOCK", "LOG"):
                continue
            p = os.path.join(dirpath, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            items.append((p, st.st_size, int(st.st_mtime)))
    return items


def do_backup(out_root=None, stores=None, board_files=None, make_zip=True,
              progress=None, include_documents=True):
    """创建一份完整备份，返回 (归档目录, 压缩包路径或 None, index 字典)。"""
    out_root = out_root or default_out_dir()
    ensure_dir(out_root)
    name = "%s-%s" % (ARCHIVE_TAG, now_stamp())
    arc = os.path.join(out_root, name)
    ensure_dir(arc)

    log = progress or (lambda msg: None)
    manifest = []
    index = {
        "tool": TOOL, "version": VERSION, "kind": "mswb-backup",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "machine": os.environ.get("COMPUTERNAME", ""),
        "user": os.environ.get("USERNAME", ""),
        "app_versions": app_versions(),
        "stores": [], "boards": [], "files": 0, "bytes": 0,
    }

    # 1) 应用本地库
    stores = stores if stores is not None else find_stores()
    for s in stores:
        rel_base = "store/%s/%s" % (s["package"], s["name"])
        log("复制本地库 %s …" % rel_base)
        ok = 0
        for src, size, mtime in _collect_store_files(s["path"]):
            rel = rel_base + "/" + rel_posix(src, s["path"])
            dst = os.path.join(arc, rel)
            good, note = copy_any(src, dst)
            if not good:
                log("  ! 跳过 %s（%s）" % (os.path.basename(src), note))
                continue
            ok += 1
            manifest.append({
                "rel": rel, "source": src, "size": size,
                "mtime": mtime, "sha256": sha256_file(dst), "kind": "store",
                "note": note,
            })
        index["stores"].append({"package": s["package"], "name": s["name"],
                                "source": s["path"], "files": ok})

    # 2) 白板文件
    board_files = board_files if board_files is not None else find_board_files()
    for i, bf in enumerate(board_files):
        src = bf["path"]
        base = os.path.basename(src)
        rel = "boards/%s" % base
        n = 1
        while os.path.exists(os.path.join(arc, rel)):
            stem, ext = os.path.splitext(base)
            rel = "boards/%s (%d)%s" % (stem, n, ext)
            n += 1
        dst = os.path.join(arc, rel)
        good, note = copy_any(src, dst)
        if not good:
            log("  ! 白板文件复制失败：%s（%s）" % (src, note))
            continue
        digest = sha256_file(dst)
        manifest.append({
            "rel": rel, "source": src, "size": bf.get("size", os.path.getsize(dst)),
            "mtime": bf.get("mtime", int(os.path.getmtime(dst))),
            "sha256": digest, "kind": "board", "note": note,
        })
        index["boards"].append({
            "file": base, "rel": rel, "source": src,
            "size": os.path.getsize(dst), "sha256": digest,
            "kind": "ms",
        })
        log("收集白板文件 %s" % base)

    # 3) 写清单
    index["files"] = len(manifest)
    index["bytes"] = sum(m["size"] for m in manifest)
    with open(os.path.join(arc, MANIFEST_NAME), "w", encoding="utf-8") as f:
        json.dump({"tool": TOOL, "version": VERSION, "created": index["created"],
                   "entries": manifest}, f, ensure_ascii=False, indent=1)
    with open(os.path.join(arc, INDEX_NAME), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    with open(os.path.join(arc, "README.txt"), "w", encoding="utf-8") as f:
        f.write(backup_readme(index))

    zpath = None
    if make_zip:
        log("打包 zip …")
        zpath = arc + ".zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for dirpath, _d, filenames in os.walk(arc):
                for fn in filenames:
                    p = os.path.join(dirpath, fn)
                    z.write(p, rel_posix(p, os.path.dirname(arc)))
        log("已生成 %s（%s）" % (zpath, human_size(os.path.getsize(zpath))))

    return arc, zpath, index


def backup_readme(index):
    lines = [
        "%s 备份包" % TOOL,
        "=" * 46,
        "创建时间：%s" % index.get("created"),
        "文件数量：%s" % index.get("files"),
        "数据总量：%s" % human_size(index.get("bytes", 0)),
        "",
        "目录结构：",
        "  store/    微软白板应用的本地库（LevelDB + 图片资产），原样复制",
        "  boards/   收集到的 .whiteboard 文件（.zclboard 不备份）",
        "  manifest.json  每个文件的来源、大小、SHA-256（校验用）",
        "  index.json     汇总信息",
        "",
        "校验：mswb verify <本目录>",
        "恢复：mswb restore <本目录> --yes",
        "",
        "注意：恢复前请先完全退出微软白板应用（任务栏也要退），",
        "      否则本地库文件被占用。本工具会自动先备份现有数据再覆盖。",
        "",
    ]
    for s in index.get("stores", []):
        lines.append("本地库：%s / %s（%d 个文件）" % (s["package"], s["name"], s["files"]))
    if index.get("boards"):
        lines.append("")
        lines.append("白板文件：")
        for b in index["boards"]:
            lines.append("  %-40s %10s  %s" % (b["file"][:40], human_size(b["size"]), b["kind"]))
    return "\n".join(lines) + "\n"


def load_archive(arc):
    """打开备份：目录或 zip。返回 (内容根目录, 临时目录或 None)。"""
    if os.path.isfile(arc) and arc.lower().endswith((".zip", ".mswbpack")):
        tmp = tempfile.mkdtemp(prefix="mswb_arc_")
        with zipfile.ZipFile(arc) as z:
            z.extractall(tmp)
        for dirpath, _dirnames, filenames in os.walk(tmp):
            if MANIFEST_NAME in filenames:
                return dirpath, tmp
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError("压缩包里没找到 manifest.json")
    if not os.path.isdir(arc):
        raise ValueError("不是备份目录或 zip：%s" % arc)
    if os.path.isfile(os.path.join(arc, MANIFEST_NAME)):
        return arc, None
    for name in sorted(os.listdir(arc), reverse=True):
        sub = os.path.join(arc, name)
        if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, MANIFEST_NAME)):
            return sub, None
    raise ValueError("目录里没找到 manifest.json")


def cleanup_archive(tmp):
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)


def do_verify(arc):
    root, tmp = load_archive(arc)
    try:
        with open(os.path.join(root, MANIFEST_NAME), encoding="utf-8") as f:
            m = json.load(f)
        entries = m.get("entries", [])
        ok = bad = missing = 0
        problems = []
        total = 0
        for e in entries:
            p = os.path.join(root, e["rel"].replace("/", os.sep))
            total += e.get("size", 0)
            if not os.path.isfile(p):
                missing += 1
                problems.append(("缺失", e["rel"]))
                continue
            d = sha256_file(p)
            if d == e["sha256"]:
                ok += 1
            else:
                bad += 1
                problems.append(("校验不符", e["rel"]))
        return {"root": os.path.abspath(arc), "entries": len(entries), "ok": ok, "bad": bad,
                "missing": missing, "bytes": total, "problems": problems,
                "created": m.get("created")}
    finally:
        cleanup_archive(tmp)


def do_restore(arc, target=None, yes=False, force=False, progress=None, as_name=None,
               keep_existing=False, prefer="base"):
    log = progress or (lambda msg: None)
    root, tmp = load_archive(arc)
    try:
        return _restore_from(root, target, yes, force, log, as_name,
                             keep_existing=keep_existing, prefer=prefer)
    finally:
        cleanup_archive(tmp)


BACKUP_TAGS = (".pre-restore-", ".bak-", ".rollback-", ".failed-")


def _store_mtime(p):
    """库目录里最新文件的修改时间，用来判断应用“现在正在用”哪一个。"""
    newest = 0.0
    try:
        for f in os.listdir(p):
            try:
                newest = max(newest, os.path.getmtime(os.path.join(p, f)))
            except OSError:
                pass
    except OSError:
        return 0.0
    return newest


def _looks_like_store(p):
    """目录像不像一个 LevelDB 本地库（有 ldb/log 或 LOCK）。"""
    if not os.path.isdir(p):
        return False
    try:
        names = os.listdir(p)
    except OSError:
        return False
    for n in names:
        low = n.lower()
        # 刚建的空库可能只有 CURRENT/MANIFEST/LOG/LOCK，还没有 .ldb
        if (low.endswith((".ldb", ".log", ".sst"))
                or n.upper() in ("LOCK", "CURRENT")
                or low.startswith("manifest")):
            return True
    return False


def resolve_store_name(base_dir, archived, log=None, forced=None, preferred=None):
    """决定写到哪个库目录：优先用应用当前实际在用的那个名字。

    重装/换机后应用可能用另一个库名（例如 DESKTOP-XXX.50 而不是备份里的
    SURFACE-159.50）。名字对不上，恢复出来的目录会被应用忽略。
    """
    if forced:
        if log:
            log("  · 按指定名字恢复：%s" % forced)
        return forced
    if not os.path.isdir(base_dir):
        return archived
    cands = []
    try:
        for n in sorted(os.listdir(base_dir)):
            p = os.path.join(base_dir, n)
            if n.lower() in ("config",):
                continue
            # 恢复时留下的留底目录也“像个库”，绝不能当成应用在用的那个
            low = n.lower()
            if any(tag in low for tag in BACKUP_TAGS):
                continue
            if not os.path.isdir(p) or not _looks_like_store(p):
                continue
            cnt = 0
            try:
                cnt = sum(1 for f in os.listdir(p) if f.lower().endswith(".ldb"))
            except OSError:
                pass
            cands.append((_store_mtime(p), cnt, n))
    except OSError:
        return archived
    if not cands:
        if preferred:
            if log:
                log("  · 这台机器白板用库名 %s，按它写入（备份里叫 %s）"
                    % (preferred, archived))
            return preferred
        if log:
            log("  · 应用还没建库目录，按备份名字新建：%s" % archived)
        return archived
    cands.sort(key=lambda t: (-t[0], -t[1], t[2]))
    best = cands[0][2]
    if best != archived and log:
        log("  · 应用现在用的是 %s（备份里叫 %s），按现用名写入" % (best, archived))
    return best


def _restore_from(root, target, yes, force, log, as_name=None,
                  keep_existing=False, prefer="base"):
    with open(os.path.join(root, INDEX_NAME), encoding="utf-8") as f:
        index = json.load(f)
    stores = index.get("stores") or []
    if not stores:
        raise ValueError("这个备份里没有本地库（只有白板文件），无需恢复")

    entries = []
    mpath = os.path.join(root, MANIFEST_NAME)
    if os.path.isfile(mpath):
        try:
            with open(mpath, encoding="utf-8") as f:
                entries = json.load(f).get("entries") or []
        except (OSError, ValueError):
            entries = []

    def _base_of(pkg):
        if target:
            return os.path.join(target, pkg, "LocalState")
        return os.path.join(packages_root(), pkg, "LocalState")

    # 存档来自哪个版本？跟本机不一致就提醒一句（跨版本恢复多半能用，但风险不同）
    arc_vers = {v.get("version") for v in (index.get("app_versions") or []) if v.get("version")}
    now_vers = {v["version"] for v in app_versions() if v["version"]}
    if arc_vers and now_vers and not (arc_vers & now_vers):
        log("  ! 存档来自白板 %s，本机是 %s：版本不同，应用可能对旧库做格式升级；"
            "更稳的做法是用“保留现有”的融合模式"
            % ("/".join(sorted(arc_vers)), "/".join(sorted(now_vers))))

    # 先看这台机器上白板当前用的是哪个库名（可能是 DESKTOP-XXX.50），
    # 两个应用的包（主包 / Optimized）要写成同一个名字，否则其中一个会被忽略。
    machine_name = None
    for s in stores:
        b = _base_of(s["package"])
        if not as_name and os.path.isdir(b):
            probe = resolve_store_name(b, s["name"], None, None)
            if probe != s["name"]:
                machine_name = probe
                break

    results = []
    for s in stores:
        base_dir = _base_of(s["package"])
        name = resolve_store_name(base_dir, s["name"], log, as_name,
                                  preferred=machine_name)
        dest_base = os.path.join(base_dir, name)
        log("恢复 %s → %s" % (s["name"], dest_base))
        # 检查占用
        lock = os.path.join(dest_base, "LOCK")
        busy = False
        if os.path.isfile(lock):
            try:
                with open(lock, "r+b"):
                    pass
            except Exception:
                busy = True
        if busy and not force:
            raise RuntimeError("本地库正在被白板应用使用（LOCK 被占用）。"
                               "请先完全退出 Microsoft Whiteboard，或加 --force 强制继续。")
        if not yes:
            raise RuntimeError("恢复会覆盖现有本地库，需要 --yes 确认")

        keep = bool(keep_existing) and os.path.isdir(dest_base) and _looks_like_store(dest_base)
        if os.path.isdir(dest_base):
            safety = "%s.pre-restore-%s" % (dest_base, now_stamp())
            log("  · 先把现有数据另存到 %s" % os.path.basename(safety))
            shutil.copytree(dest_base, safety, dirs_exist_ok=True)
            if keep:
                log("  · 保留现有白板：改成“对象并集”，不再清空")
            else:
                # 整库替换：清掉目标库里原有的 LevelDB 文件。
                # 不清的话新旧两代 ldb/log/MANIFEST 会混在一个目录里，
                # 换机（目标是一套刚建的空库）时最容易踩这个坑。
                stuck = 0
                for n in os.listdir(dest_base):
                    q = os.path.join(dest_base, n)
                    try:
                        if os.path.isdir(q):
                            shutil.rmtree(q)
                        else:
                            os.remove(q)
                    except OSError:
                        stuck += 1
                if stuck:
                    log("  ! 有 %d 个旧文件删不掉（应用可能还在运行），已继续覆盖" % stuck)
                else:
                    log("  · 已清空目标库旧文件，整库替换")
        ensure_dir(dest_base)
        src_base = os.path.join(root, "store", s["package"], s["name"])
        if keep:
            stats = merge_store(dest_base, src_base, prefer=prefer, log=log)
            results.append({"store": s["name"], "dest": dest_base,
                            "files": stats["added"], "merge": True,
                            "checked": stats["extra"], "bad": stats["missing"]})
            if stats["missing"]:
                log("  ! 融合复核：存档里有 %d 个对象没进目标库" % stats["missing"])
            else:
                log("  · 融合复核：存档 %d 个对象全部在目标库里" % stats["extra"])
            continue
        n = 0
        for dirpath, _d, filenames in os.walk(src_base):
            for fn in filenames:
                sp = os.path.join(dirpath, fn)
                rel = os.path.relpath(sp, src_base)
                dp = os.path.join(dest_base, rel)
                ensure_dir(os.path.dirname(dp))
                shutil.copy2(sp, dp)
                n += 1
        results.append({"store": s["name"], "dest": dest_base, "files": n})
        log("  · 已恢复 %d 个文件" % n)

        # 落盘后按 manifest 的 SHA-256 复核一遍：换到别的电脑时，
        # 这行“复核 N/N 一致”才是“数据真的完整搬过去了”的证据。
        prefix = "store/%s/%s/" % (s["package"], s["name"])
        want = {e["rel"][len(prefix):]: e.get("sha256")
                for e in entries
                if e.get("kind") == "store" and e.get("rel", "").startswith(prefix)}
        bad = []
        for rel, want_sha in want.items():
            try:
                if not want_sha or sha256_file(os.path.join(dest_base, rel)) != want_sha:
                    bad.append(rel)
            except OSError:
                bad.append(rel)
        results[-1]["checked"] = len(want)
        results[-1]["bad"] = len(bad)
        if not want:
            log("  · 存档里没有这个库的文件清单，跳过复核")
        elif bad:
            log("  ! 复核发现 %d/%d 个文件与存档不一致" % (len(bad), len(want)))
            for rel in bad[:5]:
                log("    - %s" % rel)
        else:
            log("  · 复核：%d/%d 个文件与存档逐字节一致" % (len(want), len(want)))
    return results


# =============================================================================
# 5c. 两份存档融合成一份
# =============================================================================
def rebuild_archive_index(arc, log=None):
    """重新扫一遍存档目录，重建 manifest.json / index.json。融合后必须刷新。"""
    log = log or (lambda m: None)
    entries, stores, boards = [], {}, []
    total = 0
    for dirpath, _dirs, filenames in os.walk(arc):
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            rel = rel_posix(p, arc)
            if rel in (MANIFEST_NAME, INDEX_NAME):
                continue
            size = os.path.getsize(p)
            total += size
            if rel.startswith("store/"):
                kind = "store"
                parts = rel.split("/")
                if len(parts) >= 4:
                    key = (parts[1], parts[2])
                    stores.setdefault(key, []).append(rel)
            elif rel.startswith("boards/"):
                kind = "board"
                boards.append(rel)
            else:
                kind = "other"
            entries.append({"rel": rel, "source": "", "size": size,
                            "mtime": int(os.path.getmtime(p)),
                            "sha256": sha256_file(p), "kind": kind, "note": ""})
    index = {
        "tool": TOOL, "version": VERSION, "kind": "mswb-backup",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "machine": os.environ.get("COMPUTERNAME", ""),
        "user": os.environ.get("USERNAME", ""),
        "merged": True,
        "stores": [], "boards": [], "files": len(entries), "bytes": total,
    }
    for (pkg, name), rels in sorted(stores.items()):
        index["stores"].append({"package": pkg, "name": name,
                                "source": "(融合)", "files": len(rels)})
    for rel in boards:
        p = os.path.join(arc, rel)
        index["boards"].append({"file": os.path.basename(rel), "rel": rel,
                                "source": "(融合)", "size": os.path.getsize(p),
                                "sha256": sha256_file(p), "kind": "ms"})
    with open(os.path.join(arc, MANIFEST_NAME), "w", encoding="utf-8") as f:
        json.dump({"tool": TOOL, "version": VERSION,
                   "created": index["created"], "entries": entries},
                  f, ensure_ascii=False, indent=1)
    with open(os.path.join(arc, INDEX_NAME), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    log("  · 清单重建：%d 个文件，%s" % (len(entries), human_size(total)))
    return index


def do_merge_archives(arc_a, arc_b, out_root=None, progress=None, prefer="base"):
    """把两份存档融合成一份新存档（不改动原来那两份）。

    做法：以较新的那份为底，把另一份里“底里没有的对象”追加进它的日志。
    """
    log = progress or (lambda msg: None)
    root_a, tmp_a = load_archive(arc_a)
    root_b, tmp_b = load_archive(arc_b)
    try:
        idx_a = json.load(open(os.path.join(root_a, INDEX_NAME), encoding="utf-8"))
        idx_b = json.load(open(os.path.join(root_b, INDEX_NAME), encoding="utf-8"))
        # 新的是底（信息更新的那份保留原值）
        if (idx_a.get("created") or "") >= (idx_b.get("created") or ""):
            base_root, base_idx, extra_root, extra_idx = root_a, idx_a, root_b, idx_b
        else:
            base_root, base_idx, extra_root, extra_idx = root_b, idx_b, root_a, idx_a
        log("底：%s（%s）" % (os.path.basename(base_root), base_idx.get("created")))
        log("并入：%s（%s）" % (os.path.basename(extra_root), extra_idx.get("created")))

        out_root = out_root or default_out_dir()
        ensure_dir(out_root)
        out = os.path.join(out_root, "MSWB-Merged-%s" % now_stamp())
        if os.path.exists(out):
            raise RuntimeError("目标目录已存在：%s" % out)
        shutil.copytree(base_root, out)
        log("新存档目录：%s" % out)

        base_stores = {(s["package"], s["name"]): s for s in base_idx.get("stores") or []}
        extra_stores = {(s["package"], s["name"]): s for s in extra_idx.get("stores") or []}
        reports = []
        for key, es in extra_stores.items():
            dst_store = os.path.join(out, "store", key[0], key[1])
            src_store = os.path.join(extra_root, "store", key[0], key[1])
            if key in base_stores and os.path.isdir(dst_store):
                log("融合本地库 %s / %s" % key)
                st = merge_store(dst_store, src_store, prefer=prefer, log=log)
                reports.append({"store": "%s/%s" % key, **st})
            elif os.path.isdir(src_store):
                shutil.copytree(src_store, dst_store, dirs_exist_ok=True)
                log("本地库 %s / %s 只在这一份里，整体搬过来" % key)
                reports.append({"store": "%s/%s" % key, "copied_only": True})

        # 白板文件按文件名去重合并
        nb = 0
        src_boards = os.path.join(extra_root, "boards")
        if os.path.isdir(src_boards):
            dst_boards = ensure_dir(os.path.join(out, "boards"))
            have = {os.path.basename(p).lower() for p in glob.glob(os.path.join(dst_boards, "*"))}
            for p in glob.glob(os.path.join(src_boards, "*")):
                if os.path.basename(p).lower() not in have:
                    shutil.copy2(p, os.path.join(dst_boards, os.path.basename(p)))
                    nb += 1
        if nb:
            log("并入白板文件 %d 个" % nb)

        index = rebuild_archive_index(out, log)
        return {"out": out, "stores": reports, "boards_added": nb,
                "files": index["files"], "bytes": index["bytes"]}
    finally:
        cleanup_archive(tmp_a)
        cleanup_archive(tmp_b)


# =============================================================================
# 6. 本地库解析导出
# =============================================================================
def do_dump(store_dir, out_dir=None, progress=None, extract_assets=True,
            max_texts=5000):
    log = progress or (lambda msg: None)
    store_dir = store_dir or (find_stores()[0]["path"] if find_stores() else None)
    if not store_dir or not os.path.isdir(store_dir):
        raise ValueError("找不到本地库目录")
    out_dir = out_dir or os.path.join(default_out_dir(), "本地库导出-" + now_stamp())
    ensure_dir(out_dir)
    log("读取 LevelDB：%s" % store_dir)
    kv = read_leveldb(store_dir)
    log("读到 %d 个键" % len(kv))

    # 1) 键值
    kvpath = os.path.join(out_dir, "kv.jsonl.gz")
    with gzip.open(kvpath, "wt", encoding="utf-8") as f:
        for k in sorted(kv):
            v = kv[k]
            f.write(json.dumps({
                "key_hex": k.hex(),
                "key_u64": int.from_bytes(k, "little") if len(k) == 8 else None,
                "key_text": k.decode("utf-8", "replace") if _looks_text(k) else None,
                "size": len(v),
                "sha256": hashlib.sha256(v).hexdigest()[:16],
                "value_b64": base64.b64encode(v).decode() if len(v) <= 4096 else None,
                "value_preview": None if len(v) > 4096 else None,
            }, ensure_ascii=False) + "\n")

    # 2) 资产
    assets = 0
    if extract_assets:
        adir = ensure_dir(os.path.join(out_dir, "assets"))
        for fn in os.listdir(store_dir):
            p = os.path.join(store_dir, fn)
            if not os.path.isfile(p) or fn.upper() in ("LOCK", "LOG", "CURRENT", "LOG.OLD"):
                continue
            if fn.lower().endswith((".ldb", ".log", ".ldb")) or fn.startswith("MANIFEST"):
                continue
            try:
                head = open(p, "rb").read(8)
            except Exception:
                continue
            if head.startswith(b"\x89PNG"):
                shutil.copy2(p, os.path.join(adir, fn + ".png"))
                assets += 1
            elif head.startswith(b"\xff\xd8\xff"):
                shutil.copy2(p, os.path.join(adir, fn + ".jpg"))
                assets += 1
            elif head.startswith(b"GIF8"):
                shutil.copy2(p, os.path.join(adir, fn + ".gif"))
                assets += 1

    # 3) 文本抢救
    texts, seen = [], set()
    for k, v in kv.items():
        if len(v) < 4:
            continue
        for s in extract_strings(v):
            s = s.strip()
            if len(s) < 4 or s in seen:
                continue
            seen.add(s)
            texts.append(s)
            if len(texts) >= max_texts:
                break
        if len(texts) >= max_texts:
            break
    tpath = os.path.join(out_dir, "texts.txt")
    with open(tpath, "w", encoding="utf-8") as f:
        f.write("\n".join(texts))

    # 4) 富文本（最像白板真实文字的部分）
    rich, rseen = [], set()
    for t in extract_richtext([v for v in kv.values() if len(v) > 16]):
        if t in rseen:
            continue
        rseen.add(t)
        rich.append(t)
        if len(rich) >= max_texts:
            break
    with open(os.path.join(out_dir, "richtext.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(rich))

    stats = {
        "store": store_dir,
        "keys": len(kv),
        "bytes": sum(len(v) for v in kv.values()),
        "assets": assets,
        "texts": len(texts),
        "richtext": len(rich),
        "largest": sorted(((len(v), k.hex()) for k, v in kv.items()), reverse=True)[:20],
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "out": out_dir,
    }
    with open(os.path.join(out_dir, "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)
    log("导出完成：%s（%d 键 / %d 文本 / %d 资产）" % (out_dir, len(kv), len(texts), assets))
    return stats


def _looks_text(b):
    if not b:
        return False
    try:
        s = b.decode("utf-8")
    except Exception:
        return False
    return all(32 <= ord(c) < 127 or ord(c) > 127 for c in s) and s.isprintable()


# =============================================================================
# 7. 命令实现
# =============================================================================
def cmd_scan(args):
    stores = find_stores()
    files = find_board_files()
    print("=" * 68)
    print("%s v%s　本机扫描" % (TOOL, VERSION))
    print("=" * 68)
    print("\n【微软白板本地库】")
    if not stores:
        print("  未找到。可能没安装 Microsoft Whiteboard，或从未打开过。")
    for s in stores:
        print("  · %-46s %8s  %d 个 .ldb  %s"
              % (s["package"] + "\\" + s["name"], human_size(s["bytes"]),
                 s["ldb_count"], s["path"]))
    print("\n【白板存档文件】")
    if not files:
        print("  未找到 .whiteboard 文件")
    for f in files:
        try:
            r = classify_board_file(f["path"])
            tag = {"native": "原生", "synthetic": "合成", "container-only": "空壳",
                   "corrupt": "损坏", "not-fluid": "非容器"}.get(r["verdict"], "?")
        except Exception:
            tag = "?"
        print("  · %-4s %10s  %s" % (tag, human_size(f["size"]), f["path"]))
    if FOREIGN_SKIPPED["count"]:
        print("  （另有 %d 个 .zclboard 已跳过：属于另一款白板，不在本工具范围）"
              % FOREIGN_SKIPPED["count"])
    print("\n合计：%d 个本地库，%d 个白板文件" % (len(stores), len(files)))
    return 0


def cmd_backup(args):
    arc, z, index = do_backup(out_root=args.out, make_zip=not args.no_zip,
                              progress=lambda m: print("· " + m))
    print("\n备份完成")
    print("  目录：%s" % arc)
    if z:
        print("  压缩：%s" % z)
    print("  文件：%d 个，共 %s" % (index["files"], human_size(index["bytes"])))
    print("  白板：%d 个存档文件" % len(index["boards"]))
    return 0


def cmd_verify(args):
    r = do_verify(args.archive)
    print("备份：%s" % r["root"])
    print("创建：%s" % r["created"])
    print("条目：%d 个，共 %s" % (r["entries"], human_size(r["bytes"])))
    print("完好：%d　不符：%d　缺失：%d" % (r["ok"], r["bad"], r["missing"]))
    for kind, rel in r["problems"][:40]:
        print("  ! %s：%s" % (kind, rel))
    print("\n结论：%s" % ("备份完整，可以放心" if not r["problems"] else "备份有问题，见上"))
    return 0 if not r["problems"] else 2


def cmd_list(args):
    root, tmp = load_archive(args.archive)
    try:
        with open(os.path.join(root, INDEX_NAME), encoding="utf-8") as f:
            idx = json.load(f)
    finally:
        cleanup_archive(tmp)
    print("备份：%s（%s）" % (os.path.abspath(args.archive), idx.get("created")))
    print("机器：%s　用户：%s" % (idx.get("machine"), idx.get("user")))
    print("\n本地库：")
    for s in idx.get("stores", []):
        print("  · %s / %s（%d 个文件）" % (s["package"], s["name"], s["files"]))
    print("\n白板文件：")
    for b in idx.get("boards", []):
        print("  · %-8s %10s  %s" % (b["kind"].upper(), human_size(b["size"]), b["file"]))
    print("\n共 %d 个文件，%s" % (idx.get("files", 0), human_size(idx.get("bytes", 0))))
    return 0


def cmd_restore(args):
    res = do_restore(args.archive, target=args.to, yes=args.yes,
                     force=args.force, progress=lambda m: print("· " + m),
                     as_name=getattr(args, "as_name", None),
                     keep_existing=getattr(args, "keep_existing", False),
                     prefer=("base" if getattr(args, "prefer", "base") == "base"
                             else "extra"))
    print("\n恢复完成")
    bad_total = 0
    for r in res:
        if r.get("merge"):
            print("  · %s → %s（融合：并入 %d 个对象，复核 %d 一致 / %d 不符）"
                  % (r["store"], r["dest"], r["files"],
                     r.get("checked", 0) - r.get("bad", 0), r.get("bad", 0)))
        else:
            print("  · %s → %s（%d 个文件，复核 %d 一致 / %d 不符）"
                  % (r["store"], r["dest"], r["files"],
                     r.get("checked", 0) - r.get("bad", 0), r.get("bad", 0)))
        bad_total += r.get("bad", 0)
    print("若白板应用仍显示旧内容，请完全退出后重开。")
    return 1 if bad_total else 0


def cmd_merge(args):
    st = do_merge_archives(args.a, args.b, out_root=args.out,
                           prefer=args.prefer, progress=lambda m: print("· " + m))
    print("\n融合完成：%s" % st["out"])
    print("  文件 %d 个，%s" % (st["files"], human_size(st["bytes"])))
    for r in st["stores"]:
        if r.get("copied_only"):
            print("  · %s：只在一边，整体搬过来" % r["store"])
        else:
            print("  · %s：%d + %d → %d（冲突 %d，补资产 %d）"
                  % (r["store"], r["base_before"], r["extra"], r["after"],
                     r["conflicts"], r["assets"]))
    return 0


def cmd_dump(args):
    st = do_dump(args.store, args.out, progress=lambda m: print("· " + m))
    print("\n导出目录：%s" % st["out"])
    print("  键值：kv.jsonl.gz（%d 个键，%s）" % (st["keys"], human_size(st["bytes"])))
    print("  文本：texts.txt（%d 条）" % st["texts"])
    print("  资产：assets/（%d 个）" % st["assets"])
    return 0


def cmd_doctor(args):
    r = doctor(progress=lambda m: print("· " + m))
    print("\n应用包：")
    if r["versions"]:
        for v in r["versions"]:
            mark = "（工具验证过的版本）" if v["version"] == r["tested"] else ""
            print("  · %s%s" % (v["package"], mark))
    else:
        print("  （没有）")
    print("\n本地库：")
    for s in r["stores"]:
        print("  · %s / %s" % (s["package"], s["name"]))
        print("    文件 %d 个（ldb %d），%s" % (s["files"], s["ldb"], human_size(s["bytes"])))
        print("    键 %s 个，最大序号 %s，比较器 %s"
              % (s["keys"], s["max_seq"], s["comparator"] or "（没读到）"))
        if s["log"]:
            print("    日志 %s：%d 条记录，%s"
                  % (s["log"], s["log_records"],
                     "收尾干净" if s["log_clean"] else "尾部不干净"))
        else:
            print("    日志：没有（融合不可用）")
    print("\n结论：")
    if r["warnings"]:
        for w in r["warnings"]:
            print("  ! " + w)
    else:
        print("  · 全部正常，和验证过的版本（%s）一致，可以放心备份/恢复/融合。" % r["tested"])
    return 0


def cmd_info(args):
    info = Whiteboard(args.file).summary_info()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_export(args):
    p = args.file
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(p)))
    ensure_dir(out)
    stem = os.path.splitext(os.path.basename(p))[0]

    wb = Whiteboard(p)
    ir = os.path.join(out, stem + ".board.json")
    with open(ir, "w", encoding="utf-8") as f:
        json.dump(wb.export_ir(), f, ensure_ascii=False, indent=1)
    print("已导出 %s" % ir)
    info = wb.summary_info()
    rep = os.path.join(out, stem + ".report.md")
    with open(rep, "w", encoding="utf-8") as f:
        f.write(render_report(info, wb))
    print("已导出 %s" % rep)
    svg = wb.export_svg()
    if svg:
        sp = os.path.join(out, stem + ".svg")
        with open(sp, "w", encoding="utf-8") as f:
            f.write(svg)
        print("已导出 %s" % sp)
    else:
        print("（该文件没有可识别的几何字段，跳过 SVG）")
    txts = wb.text_content()
    if txts:
        tp = os.path.join(out, stem + ".strings.txt")
        with open(tp, "w", encoding="utf-8") as f:
            f.write("\n".join(txts))
        print("已导出 %s（%d 条字符串）" % (tp, len(txts)))
    for bid, kind, raw in wb.media():
        mp = os.path.join(out, "%s-%s.%s" % (stem, bid[:8], kind))
        with open(mp, "wb") as f:
            f.write(raw)
        print("已导出 %s" % mp)
    return 0


def render_report(info, wb):
    L = ["# 白板文件分析报告", "",
         "- 文件：`%s`" % info["path"],
         "- 大小：%s（%d 字节）" % (human_size(info["size"]), info["size"]),
         "- 容器 ID：`%s`" % info["container_id"],
         "- 容器：%d 棵树 / %d 个条目 / %d 个 blob / %d 条 op"
         % (info["trees"], info["entries"], info["blobs"], info["ops"]),
         "- 树版本：SharedTree %s，增量编辑 %d 条"
         % (info["tree_version"], info["edits"]),
         "- 节点总数：%d" % info["nodes"],
         "- 画布一级对象：%d" % info["canvas_items"], "",
         "## 对象类型分布", "", "| 类型 | UUID | 特征字段 | 数量 |", "|---|---|---|---|"]
    for t in info["types"][:30]:
        L.append("| %s | `%s` | %s | %d |"
                 % (t["name"], t["uuid"], ", ".join(t["traits"]) or "—", t["count"]))
    txt = wb.text_content()
    if txt:
        L += ["", "## 可读文本（前 50 条）", ""]
        for s in txt[:50]:
            L.append("- %s" % s.replace("\n", " "))
    L += ["", "## 说明", "",
          "`.whiteboard` 是微软 Fluid/ODSP 容器：外层是 JSON 快照（trees + blobs），",
          "白板内容在 `blobs[].content`（base64）解码后的 SharedTree 快照里。",
          "本工具能把容器与整棵树 **无损** 转成 JSON 并原样重建；",
          "但画布对象（SurShape/SurPlainText/SurSqink…）的几何字段存放在微软未公开的内核结构中，",
          "没有官方文档，也没有可验证的真实样本时无法保证还原成矢量图。", ""]
    return "\n".join(L)


def cmd_build(args):
    with open(args.ir, encoding="utf-8") as f:
        ir = json.load(f)
    if ir.get("format") != "mswb-ir/1" or "container" not in ir:
        raise ValueError("不是本工具导出的 .board.json")
    data = json.dumps(ir["container"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(args.out, "wb") as f:
        f.write(data)
    # 往返自检
    wb = Whiteboard(args.out)
    same = json.dumps(wb.data, ensure_ascii=False, sort_keys=True) == \
        json.dumps(ir["container"], ensure_ascii=False, sort_keys=True)
    print("已生成 %s（%s）" % (args.out, human_size(len(data))))
    print("往返一致性：%s" % ("通过" if same else "不一致！"))
    return 0 if same else 3


def cmd_check(args):
    r = classify_board_file(args.file)
    print("文件：%s（%s）" % (r["path"], human_size(r["size"])))
    print("判定：%s" % r["verdict_text"])
    print("\n证据：")
    for e in r["evidence"]:
        print("  · %s" % e)
    if r["texts"]:
        print("\n文本：%s" % " / ".join(t.strip()[:40] for t in r["texts"]))
    if r["verdict"] == "synthetic":
        print("\n含义：这个文件结构合规，但里面的画布对象不是应用导出的原生对象；"
              "官方应用读不到它的几何，别把它当成“官方存档”。")
    if args.verbose:
        print("\n路径清单：")
        for p in r["paths"]:
            print("  ", p)
    return 0 if r["verdict"] in ("native", "synthetic") else 4


def cmd_svg(args):
    src = args.input
    dst = args.output or (os.path.splitext(src)[0] + ".png")
    ok, msg = svg_to_png(src, dst, width=args.width, height=args.height)
    if not ok:
        print("渲染失败：%s" % msg)
        return 4
    print("SVG → PNG：%s（%s）" % (dst, human_size(os.path.getsize(dst))))
    print("用途：在官方白板里「插入 → 图片」把这张图放进去；若要可编辑，再选中它用应用内的"
          "墨迹转换（ConvertImageToInk）试试，本工具不伪造那一步。")
    return 0


def do_pack(archive, out_path=None, progress=None):
    """把备份目录打成单个迁移包（zip，含清单）。"""
    log = progress or (lambda m: None)
    root, tmp = load_archive(archive)
    try:
        out = out_path or (os.path.abspath(archive).rstrip("\\/") + ".mswbpack")
        if os.path.exists(out):
            os.remove(out)
        ensure_dir(os.path.dirname(out))
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for dirpath, _d, filenames in os.walk(root):
                for fn in filenames:
                    p = os.path.join(dirpath, fn)
                    rel = os.path.relpath(p, root)
                    z.write(p, rel)
                    log("打包 %s（%s）" % (rel, human_size(os.path.getsize(p))))
        return os.path.abspath(out)
    finally:
        cleanup_archive(tmp)


def do_unpack(pack_path, out_dir=None, progress=None):
    """校验并展开迁移包，返回落地目录。"""
    log = progress or (lambda m: None)
    out_dir = out_dir or default_out_dir()
    ensure_dir(out_dir)
    name = os.path.splitext(os.path.basename(pack_path))[0]
    dest = os.path.join(out_dir, name)
    n = 1
    while os.path.exists(dest):
        dest = os.path.join(out_dir, "%s (%d)" % (name, n))
        n += 1
    ensure_dir(dest)
    with zipfile.ZipFile(pack_path) as z:
        z.extractall(dest)
    root = dest
    if not os.path.isfile(os.path.join(root, MANIFEST_NAME)):
        for sub in sorted(os.listdir(dest)):
            cand = os.path.join(dest, sub)
            if os.path.isdir(cand) and os.path.isfile(os.path.join(cand, MANIFEST_NAME)):
                root = cand
                break
    v = do_verify(root)
    log("校验：完好 %d / 不符 %d / 缺失 %d" % (v["ok"], v["bad"], v["missing"]))
    return root, v


def cmd_pack(args):
    out = do_pack(args.archive, args.output, progress=lambda m: print("· " + m))
    print("\n迁移包：%s（%s）" % (out, human_size(os.path.getsize(out))))
    print("拷到另一台机器后：mswb unpack \"%s\" -o D:\\某目录" % os.path.basename(out))
    return 0


def cmd_unpack(args):
    root, v = do_unpack(args.pack, args.out, progress=lambda m: print("· " + m))
    print("\n落地目录：%s" % root)
    print("校验：完好 %d / 不符 %d / 缺失 %d" % (v["ok"], v["bad"], v["missing"]))
    if v["missing"] or v["bad"]:
        print("包里内容不完整，别拿去恢复。")
        return 4
    print("要写回本机应用数据：mswb restore \"%s\" --yes（先完全退出白板应用）" % root)
    return 0


def cmd_selftest(args):
    print("%s v%s 自检" % (TOOL, VERSION))
    print("-" * 60)
    ok = True

    # 1 数据源
    stores = find_stores()
    files = find_board_files()
    print("1. 数据源：%d 个本地库，%d 个白板文件" % (len(stores), len(files)))
    ok &= True

    # 2 LevelDB
    if stores:
        kv = read_leveldb(stores[0]["path"])
        print("2. LevelDB：读到 %d 个键（%s）"
              % (len(kv), "通过" if kv else "失败"))
        ok &= bool(kv)
    else:
        print("2. LevelDB：跳过（没有本地库）")

    # 3 .whiteboard 解析 + 往返
    ms = [f for f in files if f["path"].lower().endswith(".whiteboard")]
    if ms:
        wb = Whiteboard(ms[0]["path"])
        info = wb.summary_info()
        b1 = wb.rebuild_bytes()
        tmp = os.path.join(tempfile.gettempdir(), "_mswb_selftest.whiteboard")
        with open(tmp, "wb") as f:
            f.write(b1)
        wb2 = Whiteboard(tmp)
        same = json.dumps(wb.data, sort_keys=True, ensure_ascii=False) == \
            json.dumps(wb2.data, sort_keys=True, ensure_ascii=False)
        os.remove(tmp)
        print("3. .whiteboard：%d 节点 / %d 画布对象，往返%s"
              % (info["nodes"], info["canvas_items"], "通过" if same else "失败"))
        ok &= same
    else:
        print("3. .whiteboard：跳过（没有样本）")

    # 4 甄别
    if ms:
        r = classify_board_file(ms[0]["path"])
        print("4. 甄别：%s → %s" % (os.path.basename(r["path"]), r["verdict_text"]))
        ok &= r["verdict"] in ("native", "synthetic")
    else:
        print("4. 甄别：跳过（没有样本）")
    print("   已跳过的 .zclboard：%d 个（不处理）" % FOREIGN_SKIPPED["count"])

    print("-" * 60)
    print("结论：%s" % ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


def build_parser():
    ap = argparse.ArgumentParser(
        prog="mswb", description="%s — 微软白板存档备份 / 迁移 / 导入导出" % TOOL)
    ap.add_argument("-v", "--version", action="version", version="%s %s" % (TOOL, VERSION))
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("scan", help="扫描本机白板数据源")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("backup", help="全量备份")
    p.add_argument("-o", "--out", help="输出目录（默认 文档\\MSWB-存档）")
    p.add_argument("--no-zip", action="store_true", help="不生成 zip")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("verify", help="校验备份")
    p.add_argument("archive")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("list", help="列出备份内容")
    p.add_argument("archive")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("restore", help="恢复备份到本机")
    p.add_argument("archive")
    p.add_argument("--to", help="目标目录（默认本机对应包目录）")
    p.add_argument("--as", dest="as_name",
                   help="强制写到这个名字的库目录（默认自动跟随应用当前用的目录名）")
    p.add_argument("--yes", action="store_true", help="确认覆盖")
    p.add_argument("--force", action="store_true", help="本地库被占用时强制继续")
    p.add_argument("--keep-existing", action="store_true",
                   help="保留本机现有白板：把存档里的对象并进来，而不是整库替换")
    p.add_argument("--prefer", choices=("base", "archive"), default="base",
                   help="融合时同一个对象两边都有，留哪边（base=本机，archive=存档）")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("merge", help="把两份存档融合成一份新存档")
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("-o", "--out", help="输出根目录（默认 文档\\MSWB-存档）")
    p.add_argument("--prefer", choices=("base", "extra"), default="base",
                   help="同一对象两边都有时留哪边（base=较新那份，extra=较旧那份）")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("dump", help="解析本地库")
    p.add_argument("--store", help="本地库目录（默认自动找第一个）")
    p.add_argument("-o", "--out")
    p.set_defaults(func=cmd_dump)

    p = sub.add_parser("info", help="查看白板文件结构")
    p.add_argument("file")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("export", help="导出白板文件")
    p.add_argument("file")
    p.add_argument("-o", "--out")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("build", help="由 JSON 重建 .whiteboard")
    p.add_argument("ir")
    p.add_argument("-o", "--out", required=True)
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("pack", help="把备份打成迁移包")
    p.add_argument("archive")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_pack)

    p = sub.add_parser("unpack", help="校验并展开迁移包")
    p.add_argument("pack")
    p.add_argument("-o", "--out")
    p.set_defaults(func=cmd_unpack)

    p = sub.add_parser("check", help="甄别 .whiteboard 真伪")
    p.add_argument("file")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("svg", help="SVG 渲染成 PNG")
    p.add_argument("input")
    p.add_argument("-o", "--output")
    p.add_argument("--width", type=int, default=2000)
    p.add_argument("--height", type=int, default=1500)
    p.set_defaults(func=cmd_svg)

    p = sub.add_parser("selftest", help="自检")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("doctor", help="兼容性自检（换版本前后跑一下）")
    p.set_defaults(func=cmd_doctor)
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 1
    try:
        return args.func(args)
    except Exception as e:
        print("错误：%s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
