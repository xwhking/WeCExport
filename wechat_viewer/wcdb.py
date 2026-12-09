"""微信数据库密钥提取与解密。

密钥提取 / 解密算法移植自 wcdb-key-tool (Windows)，MIT License，
https://github.com/TANGandXUE/wcdb-key-tool ，与项目目录下的
wcdb_key_tool_windows.py 行为一致：

1. 已保存的 passphrase  -> PBKDF2(256000) 派生 enc_key；
2. 微信 4.1+ ：只读扫描进程内存里的 Config.Cipher 配置块，候选值通过 HMAC 校验；
3. 微信 4.0.x：回退到内存里 x'<key><salt>' 明文扫描；
4. AES-256-CBC 走系统自带 bcrypt.dll，无需第三方加密库。
"""
from __future__ import annotations

import ctypes
import glob
import hashlib
import hmac as hmac_mod
import json
import os
import re
import struct
import sys
import time

PAGE_SZ = 4096
KEY_SZ = 32
SALT_SZ = 16
IV_SZ = 16
HMAC_SZ = 64
RESERVE_SZ = 80  # IV(16) + HMAC(64)
SQLITE_HDR = b"SQLite format 3\x00"

WINDOWS_CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
WINDOWS_CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
WINDOWS_MAX_USER_ADDRESS = 0x0000_8000_0000_0000
WINDOWS_CONFIG_BLOB_MAX = 1024
WINDOWS_CONFIG_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
_HEX_RE = re.compile(rb"x'([0-9a-fA-F]{64,192})'")

LogFn = None  # type: ignore[assignment]


def log(msg: str = "") -> None:
    if LogFn:
        try:
            LogFn(msg)
        except Exception:
            pass


class KeyError_(RuntimeError):
    """未能提取到密钥。"""


# ---------------------------------------------------------------
# AES-256-CBC via Windows CNG (bcrypt.dll)
# ---------------------------------------------------------------
_bcrypt = None
if sys.platform == "win32":
    import ctypes.wintypes as wt

    try:
        _bcrypt = ctypes.WinDLL("bcrypt")
        _bcrypt.BCryptOpenAlgorithmProvider.argtypes = [
            ctypes.POINTER(wt.HANDLE), ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
        _bcrypt.BCryptSetProperty.argtypes = [
            wt.HANDLE, ctypes.c_wchar_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong]
        _bcrypt.BCryptGenerateSymmetricKey.argtypes = [
            wt.HANDLE, ctypes.POINTER(wt.HANDLE), ctypes.c_char_p, ctypes.c_ulong,
            ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong]
        _bcrypt.BCryptDecrypt.argtypes = [
            wt.HANDLE, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong]
    except OSError:
        _bcrypt = None


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-256-CBC 解密（无填充）。优先 bcrypt.dll，非 Windows 回退 pycryptodome。"""
    if _bcrypt is not None:
        wt_handle = wt.HANDLE
        h_alg = wt_handle()
        status = _bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), "AES", None, 0)
        if status != 0:
            raise RuntimeError(f"BCryptOpenAlgorithmProvider failed: {status:#x}")
        try:
            mode = "ChainingModeCBC\x00".encode("utf-16-le")
            status = _bcrypt.BCryptSetProperty(h_alg, "ChainingMode", mode, len(mode), 0)
            if status != 0:
                raise RuntimeError(f"BCryptSetProperty failed: {status:#x}")
            h_key = wt_handle()
            status = _bcrypt.BCryptGenerateSymmetricKey(
                h_alg, ctypes.byref(h_key), None, 0, key, len(key), 0)
            if status != 0:
                raise RuntimeError(f"BCryptGenerateSymmetricKey failed: {status:#x}")
            try:
                iv_buf = ctypes.create_string_buffer(iv, len(iv))
                out_buf = ctypes.create_string_buffer(len(data))
                result_len = ctypes.c_ulong(0)
                status = _bcrypt.BCryptDecrypt(
                    h_key, data, len(data), None, iv_buf, len(iv),
                    out_buf, len(out_buf), ctypes.byref(result_len), 0)
                if status != 0:
                    raise RuntimeError(f"BCryptDecrypt failed: {status:#x}")
                return out_buf.raw[: result_len.value]
            finally:
                _bcrypt.BCryptDestroyKey(h_key)
        finally:
            _bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)
    from Crypto.Cipher import AES  # type: ignore

    return AES.new(key, AES.MODE_CBC, iv).decrypt(data)


# ---------------------------------------------------------------
# HMAC 校验（SQLCipher4 规范）
# ---------------------------------------------------------------
def _mac_key(enc_key: bytes, salt: bytes) -> bytes:
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=KEY_SZ)


def page_hmac(mac_key: bytes, page_body: bytes, pgno: int) -> bytes:
    """page_body：参与 HMAC 计算的字节（不含末尾 64 字节 HMAC）。"""
    hm = hmac_mod.new(mac_key, page_body, hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    return hm.digest()


def verify_enc_key(enc_key: bytes, db_page1: bytes) -> bool:
    salt = db_page1[:SALT_SZ]
    mac_key = _mac_key(enc_key, salt)
    hmac_data = db_page1[SALT_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
    stored_hmac = db_page1[PAGE_SZ - HMAC_SZ: PAGE_SZ]
    return page_hmac(mac_key, hmac_data, 1) == stored_hmac


# ---------------------------------------------------------------
# 数据库文件收集
# ---------------------------------------------------------------
def collect_db_files(db_dir: str) -> tuple[list, dict]:
    """返回 ([(rel, path, size, salt_hex, page1)], {salt_hex: [rel, ...]})。"""
    db_files: list = []
    salt_to_dbs: dict[str, list[str]] = {}
    for root, _dirs, files in os.walk(db_dir):
        for name in files:
            if not name.endswith(".db") or name.endswith("-wal") or name.endswith("-shm"):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as f:
                    page1 = f.read(PAGE_SZ)
            except OSError:
                continue
            if len(page1) < PAGE_SZ:
                continue
            rel = os.path.relpath(path, db_dir)
            salt = page1[:SALT_SZ].hex()
            db_files.append((rel, path, size, salt, page1))
            salt_to_dbs.setdefault(salt, []).append(rel)
    return db_files, salt_to_dbs


def is_encrypted_db(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(16) != SQLITE_HDR
    except OSError:
        return False


# ---------------------------------------------------------------
# 进程内存访问
# ---------------------------------------------------------------
class _Proc:
    """Weixin.exe 进程内存的只读访问。"""

    def __init__(self, pid: int):
        self.pid = pid
        self.k32 = ctypes.windll.kernel32
        self.k32.OpenProcess.restype = wt.HANDLE
        self.k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        self.k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t,
                                               ctypes.POINTER(ctypes.c_size_t)]
        self.k32.ReadProcessMemory.restype = wt.BOOL
        self.k32.VirtualQueryEx.restype = ctypes.c_size_t
        self.k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t]
        self.handle = self.k32.OpenProcess(0x0010 | 0x0400, False, pid)
        self._mbi = None

    @property
    def ok(self) -> bool:
        return bool(self.handle)

    def read(self, addr: int, size: int):
        if not self.handle or size <= 0:
            return None
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(0)
        if self.k32.ReadProcessMemory(self.handle, ctypes.c_uint64(addr), buf, size, ctypes.byref(n)):
            return buf.raw[: n.value]
        return None

    def regions(self, max_region: int = 500 * 1024 * 1024):
        import ctypes.wintypes as wt

        class MBI(ctypes.Structure):
            _fields_ = [
                ("BaseAddress", ctypes.c_uint64), ("AllocationBase", ctypes.c_uint64),
                ("AllocationProtect", wt.DWORD), ("_pad1", wt.DWORD),
                ("RegionSize", ctypes.c_uint64), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("_pad2", wt.DWORD),
            ]

        readable = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}
        regs, addr, mbi = [], 0, MBI()
        while addr < 0x7FFFFFFFFFFF:
            if self.k32.VirtualQueryEx(self.handle, ctypes.c_uint64(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
                break
            if mbi.State == 0x1000 and mbi.Protect in readable and 0 < mbi.RegionSize < max_region:
                regs.append((mbi.BaseAddress, mbi.RegionSize))
            nxt = mbi.BaseAddress + mbi.RegionSize
            if nxt <= addr:
                break
            addr = nxt
        return regs

    def close(self) -> None:
        if self.handle:
            self.k32.CloseHandle(self.handle)
            self.handle = None


def find_wechat_pids() -> list[tuple[int, int]]:
    """返回 [(pid, 工作集MB)]，按内存占用从大到小。不依赖 tasklist 的输出编码。

    这里只用 QUERY_LIMITED_INFORMATION 权限枚举；能否读取内存留到打开进程时再判断，
    否则“检测到但打不开”会被误报成“未检测到微信”。
    """
    import ctypes.wintypes as wt

    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    k32.OpenProcess.restype = wt.HANDLE
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    pids = (wt.DWORD * 4096)()
    needed = wt.DWORD()
    if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(needed)):
        return []
    out: list[tuple[int, int]] = []
    for pid in pids[: needed.value // 4]:
        if not pid:
            continue
        h = k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not h:
            continue
        try:
            size = wt.DWORD(520)
            buf = ctypes.create_unicode_buffer(520)
            if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                continue
            if not buf.value.lower().endswith("\\weixin.exe"):
                continue
            class PMC(ctypes.Structure):
                _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("a", ctypes.c_size_t), ("b", ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            mem = psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb) and pmc.WorkingSetSize // (1024 * 1024)
            out.append((int(pid), int(mem or 0)))
        finally:
            k32.CloseHandle(h)
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def _chunks(regions, read, chunk_size=2 * 1024 * 1024, overlap=0):
    for base, size in regions:
        offset, tail, tail_base = 0, b"", base
        while offset < size:
            cur = min(chunk_size, size - offset)
            chunk = read(base + offset, cur) or b""
            data_base = tail_base if tail else base + offset
            data = tail + chunk
            if data:
                yield data_base, data
                if overlap:
                    tail = data[-overlap:]
                    tail_base = data_base + max(0, len(data) - len(tail))
                else:
                    tail, tail_base = b"", base + offset + cur
            else:
                tail, tail_base = b"", base + offset + cur
            offset += cur


def _u64(data: bytes, off: int) -> int:
    if off < 0 or off + 8 > len(data):
        return 0
    return struct.unpack_from("<Q", data, off)[0]


def _probable_key(data: bytes) -> bool:
    return len(data) == KEY_SZ and len(set(data)) >= 15 and data not in {b"\x00" * KEY_SZ, b"\xff" * KEY_SZ}


def _xor_repeat(data: bytes, mask: bytes) -> bytes:
    return bytes(v ^ mask[i % len(mask)] for i, v in enumerate(data))


# ---------------------------------------------------------------
# 微信 4.1+：运行时 Config.Cipher 只读扫描
# ---------------------------------------------------------------
def _config_key_candidates(blob: bytes) -> list[tuple[str, str | None]]:
    if not blob or len(blob) > WINDOWS_CONFIG_BLOB_MAX:
        return []
    decoded = _xor_repeat(blob, WINDOWS_CONFIG_XOR_MASK)
    out, seen = [], set()
    for match in WINDOWS_CONFIG_LITERAL_RE.finditer(decoded):
        run = match.group(1).decode("ascii").lower()
        starts = [0]
        if len(run) > 96:
            starts.extend(range(0, len(run) - 63, 32))
            starts.append(len(run) - 64)
        for start in dict.fromkeys(starts):
            if start < 0 or start + 64 > len(run):
                continue
            enc_key_hex = run[start:start + 64]
            try:
                enc_key = bytes.fromhex(enc_key_hex)
            except ValueError:
                continue
            if not _probable_key(enc_key):
                continue
            embedded_salt = run[start + 64:start + 96] if start + 96 <= len(run) else None
            item = (enc_key_hex, embedded_salt)
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _scan_config_cipher(proc: _Proc, db_files, salt_to_dbs, key_map, remaining) -> dict:
    stats = {"needles": 0, "nodes": 0, "candidates": 0, "matched": 0}
    read = proc.read
    needle = WINDOWS_CONFIG_CIPHER_NAME
    needle_addrs: set[int] = set()
    for base, haystack in _chunks(proc.regions(), read, overlap=len(needle) - 1):
        pos = haystack.find(needle)
        while pos >= 0:
            needle_addrs.add(base + pos)
            pos = haystack.find(needle, pos + 1)
    stats["needles"] = len(needle_addrs)
    if not needle_addrs:
        return stats

    pair_patterns = [struct.pack("<Q", a) + struct.pack("<Q", len(needle)) for a in needle_addrs]
    for base, data in _chunks(proc.regions(), read, overlap=0x80):
        if not remaining:
            break
        for pattern in pair_patterns:
            pos = data.find(pattern)
            while pos >= 0:
                node = read(base + pos - 0x10, 0x50)
                if node and len(node) >= 0x40 and _u64(node, 0x10) in needle_addrs \
                        and _u64(node, 0x18) == len(needle):
                    config_ptr = _u64(node, 0x28)
                    if 0x10000 <= config_ptr < WINDOWS_MAX_USER_ADDRESS:
                        stats["nodes"] += 1
                        obj = read(config_ptr + 0x88, 0x28)
                        if obj and len(obj) >= 0x18:
                            data_ptr, data_len = _u64(obj, 0x8), _u64(obj, 0x10)
                            if 0 < data_len <= WINDOWS_CONFIG_BLOB_MAX and 0x10000 <= data_ptr < WINDOWS_MAX_USER_ADDRESS:
                                blob = read(data_ptr, int(data_len))
                                if blob and len(blob) == data_len:
                                    for enc_key_hex, embedded_salt in _config_key_candidates(blob):
                                        stats["candidates"] += 1
                                        if _try_key(enc_key_hex, embedded_salt, db_files, key_map, remaining):
                                            stats["matched"] += 1
                pos = data.find(pattern, pos + 1)
    return stats


def _try_key(enc_key_hex, embedded_salt, db_files, key_map, remaining) -> bool:
    if not remaining:
        return False
    try:
        enc_key = bytes.fromhex(enc_key_hex)
    except ValueError:
        return False
    if not _probable_key(enc_key):
        return False
    matched = False
    targets = [embedded_salt] if embedded_salt in remaining else list(remaining)
    for salt_hex in targets:
        if salt_hex not in remaining:
            continue
        for _rel, _path, _sz, s, page1 in db_files:
            if s == salt_hex and verify_enc_key(enc_key, page1):
                key_map[salt_hex] = enc_key_hex
                remaining.discard(salt_hex)
                matched = True
                log(f"  [密钥] 已验证 salt={salt_hex[:12]}… ({salt_to_dbs_label(db_files, salt_hex)})")
                break
    return matched


def salt_to_dbs_label(db_files, salt_hex: str) -> str:
    names = [rel.replace("\\", "/").split("/")[-1] for rel, _p, _s, s, _pg in db_files if s == salt_hex]
    return ", ".join(names[:3]) + (" 等" if len(names) > 3 else "")


# ---------------------------------------------------------------
# 微信 4.0.x：x'<key><salt>' 明文回退扫描
# ---------------------------------------------------------------
def _scan_legacy_raw_key(proc: _Proc, db_files, salt_to_dbs, key_map, remaining) -> None:
    for base, data in _chunks(proc.regions(), proc.read):
        if not remaining:
            break
        for m in _HEX_RE.finditer(data):
            hex_str = m.group(1).decode()
            if len(hex_str) < 96:
                continue
            enc_key_hex, salt_hex = hex_str[:64], hex_str[64:96]
            if salt_hex not in remaining:
                continue
            _try_key(enc_key_hex, salt_hex, db_files, key_map, remaining)


# ---------------------------------------------------------------
# 对外：提取密钥
# ---------------------------------------------------------------
def scan_memory_keys(db_dir: str) -> dict[str, str]:
    """从正在运行的微信进程提取密钥，返回 {salt_hex: enc_key_hex}。"""
    if sys.platform != "win32":
        raise KeyError_("内存提取密钥仅支持 Windows。")
    db_files, salt_to_dbs = collect_db_files(db_dir)
    if not db_files:
        raise KeyError_(f"在 {db_dir} 未找到可解密的 .db 文件")
    log(f"找到 {len(db_files)} 个数据库，{len(salt_to_dbs)} 个不同的 salt")

    key_map: dict[str, str] = {}
    remaining = set(salt_to_dbs)
    pids = find_wechat_pids()
    if not pids:
        raise KeyError_("未检测到 Weixin.exe 进程，请先启动并登录微信。")
    for pid, mem in pids:
        log(f"[+] Weixin.exe PID={pid} ({mem}MB)")
    t0 = time.time()

    opened = 0  # 成功打开（可读内存）的微信进程数
    for pid, _mem in pids:
        proc = _Proc(pid)
        if not proc.ok:
            log(f"[警告] 无法打开进程 PID={pid}（权限不足）")
            continue
        opened += 1
        try:
            st = _scan_config_cipher(proc, db_files, salt_to_dbs, key_map, remaining)
            log(f"  Config.Cipher 扫描: 命中点={st['needles']} 配置节点={st['nodes']} 候选={st['candidates']} 已匹配 salt={st['matched']}")
        except Exception as e:  # 进程中途退出等
            log(f"[警告] 扫描 PID={pid} 出错: {e}")
        finally:
            proc.close()
        if not remaining:
            break

    if key_map:
        log(f"[+] 新版微信运行时扫描: {len(key_map)}/{len(salt_to_dbs)} 个 salt 已找到密钥")
    else:
        log("[信息] 运行时扫描未找到密钥，尝试旧版内存扫描…")

    if remaining:
        for pid, _mem in pids:
            proc = _Proc(pid)
            if not proc.ok:
                continue
            try:
                _scan_legacy_raw_key(proc, db_files, salt_to_dbs, key_map, remaining)
            finally:
                proc.close()
            if not remaining:
                break

    log(f"扫描完成: {time.time() - t0:.1f}s")
    if not key_map and not opened:
        raise KeyError_(
            f"检测到 {len(pids)} 个微信进程，但都没有读取内存的权限。"
            "请关闭本软件，改用“以管理员身份运行”的命令行重新执行 python app.py，再点“解密”。"
            "如果仍然失败，可以在“手动输入数据库密钥”里填入已有的密钥。")
    if not key_map:
        raise KeyError_(
            "未能从微信进程内存提取到密钥。请确认微信已登录、数据库目录正确；"
            "如仍失败，请以管理员身份运行本软件。")
    if remaining:
        log(f"[提示] 仍有 {len(remaining)} 个 salt 未找到密钥，对应数据库将被跳过")
    return key_map


def derive_keys_from_passphrase(passphrase: bytes, db_dir: str) -> dict[str, str]:
    """用 passphrase（32 字节）逐个 salt 做 PBKDF2 派生并验证。"""
    db_files, salt_to_dbs = collect_db_files(db_dir)
    key_map: dict[str, str] = {}
    salts = list(salt_to_dbs)
    for i, salt_hex in enumerate(salts):
        enc_key = hashlib.pbkdf2_hmac("sha512", passphrase, bytes.fromhex(salt_hex), 256000, dklen=KEY_SZ)
        for _rel, _path, _sz, s, page1 in db_files:
            if s == salt_hex and verify_enc_key(enc_key, page1):
                key_map[salt_hex] = enc_key.hex()
                break
        if (i + 1) % 5 == 0 or i == len(salts) - 1:
            log(f"  PBKDF2 派生: {i + 1}/{len(salts)} ({len(key_map)} 验证通过)")
    return key_map


def verify_manual_key(key_hex: str, db_dir: str) -> dict[str, str]:
    """手动输入的 64 位 hex：先当作 enc_key 直接验证，失败再当作 passphrase 派生。"""
    key_hex = key_hex.strip().lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{64}", key_hex):
        raise ValueError("密钥必须是 64 位十六进制字符串（32 字节）")
    raw = bytes.fromhex(key_hex)
    db_files, salt_to_dbs = collect_db_files(db_dir)
    key_map: dict[str, str] = {}
    remaining = set(salt_to_dbs)
    for salt_hex in list(remaining):
        for _rel, _path, _sz, s, page1 in db_files:
            if s == salt_hex and verify_enc_key(raw, page1):
                key_map[salt_hex] = key_hex
                remaining.discard(salt_hex)
                break
    if key_map:
        log(f"[+] 作为 enc_key 直接验证通过: {len(key_map)}/{len(salt_to_dbs)}")
    if remaining:
        log(f"[*] 剩余 {len(remaining)} 个 salt 按 passphrase 进行 PBKDF2 派生（约需 30-60 秒）…")
        key_map.update({k: v for k, v in derive_keys_from_passphrase(raw, db_dir).items() if k in remaining})
    if not key_map:
        raise KeyError_("该密钥无法通过任何数据库的 HMAC 校验")
    return key_map


# ---------------------------------------------------------------
# 数据库解密
# ---------------------------------------------------------------
def _decrypt_page(enc_key: bytes, page: bytes, pgno: int) -> bytes:
    iv = page[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + IV_SZ]
    if pgno == 1:
        decrypted = aes_cbc_decrypt(enc_key, iv, page[SALT_SZ: PAGE_SZ - RESERVE_SZ])
        return SQLITE_HDR + decrypted + b"\x00" * RESERVE_SZ
    decrypted = aes_cbc_decrypt(enc_key, iv, page[: PAGE_SZ - RESERVE_SZ])
    return decrypted + b"\x00" * RESERVE_SZ


def decrypt_database(db_path: str, out_path: str, enc_key: bytes, on_progress=None) -> bool:
    """解密单个数据库（含同名 -wal 文件）。失败返回 False。

    on_progress(已处理页数, 总页数)：每处理一批页回调一次，界面上的进度条靠它一点点往前走。
    """
    with open(db_path, "rb") as fin:
        page1 = fin.read(PAGE_SZ)
    if len(page1) < PAGE_SZ:
        log("  [错误] 文件太小")
        return False
    if page1.startswith(SQLITE_HDR):
        log("  [跳过] 该文件未加密，直接复制")
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        total = max(1, os.path.getsize(db_path) // PAGE_SZ)
        done = 0
        with open(db_path, "rb") as src, open(out_path, "wb") as dst:
            while True:
                chunk = src.read(PAGE_SZ * 256)
                if not chunk:
                    break
                dst.write(chunk)
                done += len(chunk) // PAGE_SZ
                if on_progress:
                    on_progress(min(done, total), total)
        if on_progress:
            on_progress(total, total)
        return True
    if not verify_enc_key(enc_key, page1):
        log(f"  [错误] Page 1 HMAC 验证失败 salt={page1[:SALT_SZ].hex()}")
        return False

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    total = max(1, os.path.getsize(db_path) // PAGE_SZ)
    done = 0
    with open(db_path, "rb") as fin, open(out_path, "wb") as fout:
        for pgno in range(1, total + 1):
            page = fin.read(PAGE_SZ)
            if len(page) < PAGE_SZ:
                break
            fout.write(_decrypt_page(enc_key, page, pgno))
            done += 1
            if on_progress and done % 256 == 0:
                on_progress(done, total)
    if on_progress:
        on_progress(total, total)

    wal_path = db_path + "-wal"
    if os.path.exists(wal_path) and os.path.getsize(wal_path) > 0:
        try:
            decrypt_wal(wal_path, out_path + "-wal", enc_key)
        except Exception as e:  # WAL 解密失败不影响主库
            log(f"  [提示] -wal 解密失败（忽略）: {e}")
    return True


def decrypt_wal(wal_path: str, out_path: str, enc_key: bytes) -> int:
    """解密 WAL 文件：头部与帧头保持原样，仅解密每帧的页数据。返回成功解密的帧数。

    逐帧读写，不把整个 WAL 读进内存（-wal 文件可能有几百 MB）。
    """
    if not os.path.exists(wal_path):
        return 0
    with open(wal_path, "rb") as f:
        head = f.read(32)
        if len(head) < 32:
            return 0
        magic, _ver, page_size = struct.unpack(">III", head[:12])
        if magic not in (0x377F0682, 0x377F0683) or page_size != PAGE_SZ:
            return 0
        # WAL 自身不含库 salt，从同目录的主库第一页读取。
        with open(wal_path[:-4], "rb") as mf:
            salt = mf.read(SALT_SZ)
        mac_key = _mac_key(enc_key, salt)
        tmp = out_path + ".part"
        frames = 0
        with open(tmp, "wb") as out:
            out.write(head)
            while True:
                frame_head = f.read(24)
                if len(frame_head) < 24:
                    break
                page = f.read(PAGE_SZ)
                if len(page) < PAGE_SZ:
                    break
                pgno = struct.unpack(">I", frame_head[:4])[0]
                # 帧内页数据与主库页一致：pgno==1 时前 16 字节为 salt。
                start = SALT_SZ if pgno == 1 else 0
                hmac_data = page[start: PAGE_SZ - RESERVE_SZ + IV_SZ]
                if page_hmac(mac_key, hmac_data, pgno) != page[PAGE_SZ - HMAC_SZ: PAGE_SZ]:
                    break  # 遇到无法校验的帧即停止，后面的帧不可信
                out.write(frame_head)
                out.write(_decrypt_page(enc_key, page, pgno))
                frames += 1
    if frames == 0:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return 0
    os.replace(tmp, out_path)
    return frames


# ---------------------------------------------------------------
# 数据目录定位
# ---------------------------------------------------------------
def auto_detect_data_root() -> str | None:
    """读取 %APPDATA%\\Tencent\\xwechat\\config\\*.ini 找到微信数据根目录。"""
    config_dir = os.path.join(os.environ.get("APPDATA", ""), "Tencent", "xwechat", "config")
    if not os.path.isdir(config_dir):
        return None
    for ini_file in glob.glob(os.path.join(config_dir, "*.ini")):
        content = None
        for enc in ("utf-8", "gbk"):
            try:
                with open(ini_file, "r", encoding=enc) as f:
                    content = f.read(1024).strip()
                break
            except UnicodeDecodeError:
                continue
        if content and os.path.isdir(os.path.join(content, "xwechat_files")):
            return os.path.join(content, "xwechat_files")
    return None


def load_keys_file(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)
