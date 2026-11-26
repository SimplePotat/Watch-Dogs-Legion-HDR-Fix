#!/usr/bin/env python3
"""
Watch Dogs: Legion — DX12 HDR PQ Dither Fix (Standalone Archive Patcher)

Fixes Ubisoft's oversized static screen-space PQ dithering in DX12 HDR mode
(HDROutputEnable="1") directly in the game's DXIL shaders inside data_win64/patch.dat,
with no ReShade, RenoDX, or DLL injection required.

Bug details:
  In DX12 HDRLighting_Apply pixel shaders, Ubisoft applies:
      SV_Target.rgb = color + (0.03125f - saturate(color) * 0.015625f)
                              * (GlobalNoiseSampler2D[pixel] - 0.5f);
  0.03125 (1/32) down to 0.015625 (1/64) in ST.2084 PQ space is 16x-32x larger
  than a single 10-bit R10G10B10A2_UNORM step (1/1023 ~= 0.0009775), injecting
  heavy static tiled noise into skies and smooth gradients.

Fix:
  Patches the two 36-bit VBR6 float constants in-place inside every affected
  DXIL shader's CONSTANTS_BLOCK:
    - 10bit mode (default): 0.03125f -> 1/1024 (0.0009765625f, +/-0.5 LSB 10-bit PQ)
                            0.015625f -> 2^-123 (~0.0f)
    - off mode (--dither off): both constants -> 2^-123 (~0.0f)
  Re-signs every DXBC container using exact DXBC modified MD5 (pure Python, no
  Windows SDK required) and re-compresses with exact-size LZ4LW so patch.fat is
  completely untouched and patch.dat keeps its exact original byte size.

Requirements:
  - Python 3.8+ (standard library only; zero third-party packages).
  - Single-Player / Campaign use only. Restore vanilla files before playing Online
    mode (BattlEye checks archive integrity).
"""

import argparse
import ctypes
import glob
import hashlib
import math
import os
import platform
import struct
import subprocess
import sys
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor

# --- Constants ---
MAGIC_FAT5 = b"5TAF"
MAGIC_DX12 = b"\x99\x75\xdc\xac"  # 0xacdc7599 little-endian
BACKUP_MAGIC = b"WDLBAK02"

# Original buggy PQ dither float constants (IEEE-754 uint32, both 36-bit VBR6 in LLVM 3.7 bitcode)
OLD_F1 = 0x3D000000  # 0.03125f  (1/32)
OLD_F2 = 0x3C800000  # 0.015625f (1/64)

# Replacement constants (normal IEEE-754 floats in [0x02000000, 0x3FFFFFFF] -> exact 36-bit VBR6)
DITHER_MODES = {
    "10bit": (0x3A800000, 0x02000000),  # 1/1024 (0.0009765625f, +/-0.5 LSB 10-bit PQ), 2^-123 (~0.0f)
    "off":   (0x02000000, 0x02000000),  # 2^-123 (~0.0f), 2^-123 (~0.0f)
}
ALL_PATCHED_PAIRS = set(DITHER_MODES.values())

# Precomputed MD5 tables for DXBC container signing
_MD5_S = [7, 12, 17, 22] * 4 + [5, 9, 14, 20] * 4 + [4, 11, 16, 23] * 4 + [6, 10, 15, 21] * 4
_MD5_K = [int(abs(math.sin(i + 1)) * (1 << 32)) & 0xFFFFFFFF for i in range(64)]


# =============================================================================
# DXBC Modified MD5 Signing (byte-for-byte identical to Microsoft dxil.dll)
# =============================================================================

def compute_dxbc_hash(dxbc_bytes: bytes) -> bytes:
    """Compute the 16-byte DXBC/DXIL container signature over dxbc_bytes[20:]."""
    msg = dxbc_bytes[20:]
    n = len(msg)
    a0, b0, c0, d0 = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476
    S = _MD5_S
    K = _MD5_K

    def process_block(chunk: bytes) -> None:
        nonlocal a0, b0, c0, d0
        M = struct.unpack("<16I", chunk)
        A, B, C, D = a0, b0, c0, d0
        for i in range(64):
            if i < 16:
                F = (B & C) | ((~B) & D)
                g = i
            elif i < 32:
                F = (D & B) | ((~D) & C)
                g = (5 * i + 1) % 16
            elif i < 48:
                F = B ^ C ^ D
                g = (3 * i + 5) % 16
            else:
                F = C ^ (B | (~D))
                g = (7 * i) % 16
            F = (F + A + K[i] + M[g]) & 0xFFFFFFFF
            A, D, C = D, C, B
            s = S[i]
            B = (B + (((F << s) | (F >> (32 - s))) & 0xFFFFFFFF)) & 0xFFFFFFFF
        a0 = (a0 + A) & 0xFFFFFFFF
        b0 = (b0 + B) & 0xFFFFFFFF
        c0 = (c0 + C) & 0xFFFFFFFF
        d0 = (d0 + D) & 0xFFFFFFFF

    full = (n // 64) * 64
    for off in range(0, full, 64):
        process_block(msg[off:off + 64])

    rem = msg[full:]
    rem_len = len(rem)
    bit_len = (n * 8) & 0xFFFFFFFF
    last_w = ((n << 1) | 1) & 0xFFFFFFFF
    if rem_len >= 56:
        process_block(rem + b"\x80" + b"\x00" * (64 - rem_len - 1))
        process_block(struct.pack("<I", bit_len) + b"\x00" * 56 + struct.pack("<I", last_w))
    else:
        process_block(
            struct.pack("<I", bit_len) + rem + b"\x80" + b"\x00" * (56 - rem_len - 1) + struct.pack("<I", last_w)
        )
    return struct.pack("<4I", a0, b0, c0, d0)


def sign_dxbc_inplace(dxbc: bytearray) -> bytes:
    """Update DXBC[4:20] with its valid DXBC/DXIL modified MD5 digest."""
    digest = compute_dxbc_hash(bytes(dxbc))
    dxbc[4:20] = digest
    return bytes(dxbc)


# Optional read-only validation via Windows SDK dxil.dll (if installed)
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _make_guid(s: str) -> _GUID:
    parts = s.strip("{}").split("-")
    d4 = bytes.fromhex(parts[3] + parts[4])
    return _GUID(int(parts[0], 16), int(parts[1], 16), int(parts[2], 16), (ctypes.c_ubyte * 8)(*d4))


def find_windows_sdk_dxil():
    """Return (dxil.dll, dxcompiler.dll) paths if Windows 10/11 SDK is installed, else None."""
    if platform.system() != "Windows":
        return None
    kits_root = r"C:\Program Files (x86)\Windows Kits\10\bin"
    if not os.path.isdir(kits_root):
        return None
    candidates = sorted(glob.glob(os.path.join(kits_root, "10.*", "x64", "dxil.dll")), reverse=True)
    for dxil_p in candidates:
        comp_p = os.path.join(os.path.dirname(dxil_p), "dxcompiler.dll")
        if os.path.isfile(comp_p):
            return dxil_p, comp_p
    return None


class OptionalDxilValidator:
    """Read-only IDxcValidator wrapper (flags=0) used if Windows SDK dxil.dll is available."""

    def __init__(self, dxil_path: str, dxcomp_path: str):
        self._dxil = ctypes.WinDLL(dxil_path)
        self._dxcomp = ctypes.WinDLL(dxcomp_path)
        clsid_val = _make_guid("8ca3e215-f728-4cf3-8cdd-88af917587a1")
        iid_val = _make_guid("a6e82bd2-1fd7-4826-9811-2857e797f49a")
        clsid_lib = _make_guid("6245d6af-66e0-48fd-80b4-4d271796748c")
        iid_lib = _make_guid("e5204dc7-d18c-4c3c-bdfb-851673980fe7")

        fn_val = self._dxil.DxcCreateInstance
        fn_val.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        fn_val.restype = ctypes.c_long
        fn_lib = self._dxcomp.DxcCreateInstance
        fn_lib.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        fn_lib.restype = ctypes.c_long

        self._val = ctypes.c_void_p()
        self._lib = ctypes.c_void_p()
        if fn_val(ctypes.byref(clsid_val), ctypes.byref(iid_val), ctypes.byref(self._val)) != 0:
            raise RuntimeError("Failed to initialize IDxcValidator")
        if fn_lib(ctypes.byref(clsid_lib), ctypes.byref(iid_lib), ctypes.byref(self._lib)) != 0:
            raise RuntimeError("Failed to initialize IDxcLibrary")

        lib_vt = ctypes.cast(ctypes.cast(self._lib, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        val_vt = ctypes.cast(ctypes.cast(self._val, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        self._create_blob = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
        )(lib_vt[7])
        self._validate = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
        )(val_vt[3])
        self._release_t = ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)
        self._get_status_t = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_long))

    def _release(self, ptr):
        if ptr and ptr.value:
            vt = ctypes.cast(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
            self._release_t(vt[2])(ptr)

    def validate_readonly(self, dxbc_bytes: bytes) -> int:
        buf = ctypes.create_string_buffer(dxbc_bytes, len(dxbc_bytes))
        blob = ctypes.c_void_p()
        hr = self._create_blob(self._lib, buf, len(dxbc_bytes), 0, ctypes.byref(blob))
        if hr != 0:
            return hr
        res = ctypes.c_void_p()
        hr = self._validate(self._val, blob, 0, ctypes.byref(res))
        if hr != 0:
            self._release(blob)
            return hr
        res_vt = ctypes.cast(ctypes.cast(res, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        status = ctypes.c_long()
        self._get_status_t(res_vt[3])(res, ctypes.byref(status))
        self._release(res)
        self._release(blob)
        return status.value


# =============================================================================
# Disrupt FAT5 v13 + LZ4LW (In-Place Decompression & Exact-Size Recompression)
# =============================================================================

def read_varint(buf: bytes, pos: int):
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def is_likely_dx12(head: bytes, sch: int) -> bool:
    """Fast check on first 24 bytes of a DAT entry to skip non-DX12 assets."""
    if sch == 0:
        return head[:4] == MAGIC_DX12
    if sch == 3:
        pos = 0
        hl = len(head)
        while pos < hl and (head[pos] & 0x80):
            pos += 1
        pos += 1
        if pos >= hl:
            return False
        token = head[pos]
        pos += 1
        ll = token >> 4
        if ll < 4:
            return False
        if ll == 15:
            while pos < hl and head[pos] == 255:
                pos += 1
            pos += 1
        return head[pos:pos + 4] == MAGIC_DX12
    return False


def dec_lz4lw_inplace(raw: bytes, usz: int):
    """
    Exact Disrupt LZ4LW in-place decompressor.
    Returns (decompressed_bytes, metadata_dict) or (None, error_str).
    """
    v, pos = read_varint(raw, 0)
    body = raw[pos:]
    if len(body) > usz:
        return None, "body_larger_than_usz"
    buf = bytearray(usz)
    in_start = usz - len(body)
    in_pos = in_start
    buf[in_pos:] = body
    out_pos = 0
    safe = usz - v
    phase = 1
    p1_min_gap = 10**9
    p1_stop_out = None
    p1_stop_in = None
    p2_match_ranges = []

    while in_pos < usz:
        if out_pos >= safe and phase == 1:
            phase = 2
            p1_stop_out = out_pos
            p1_stop_in = in_pos - in_start + pos
        if phase == 2 and out_pos >= in_pos:
            break
        if phase == 1:
            gap = in_pos - out_pos
            if gap < p1_min_gap:
                p1_min_gap = gap
        tok = buf[in_pos]
        in_pos += 1
        ll = tok >> 4
        if ll == 15:
            while in_pos < usz:
                b = buf[in_pos]
                in_pos += 1
                ll += b
                if b != 255:
                    break
        if ll:
            if out_pos + ll > usz or in_pos + ll > usz:
                return None, "lit_oob"
            buf[out_pos:out_pos + ll] = buf[in_pos:in_pos + ll]
            out_pos += ll
            in_pos += ll
        if in_pos >= usz or (phase == 2 and out_pos >= in_pos):
            break
        if in_pos + 2 > usz:
            return None, "moff_oob"
        moff = buf[in_pos] | (buf[in_pos + 1] << 8)
        in_pos += 2
        ml = (tok & 0x0F) + 4
        if (tok & 0x0F) == 15:
            while in_pos < usz:
                b = buf[in_pos]
                in_pos += 1
                ml += b
                if b != 255:
                    break
        if moff == 0 or moff > out_pos or out_pos + ml > usz:
            return None, "match_oob"
        st = out_pos - moff
        if phase == 2:
            p2_match_ranges.append((st, st + ml))
        if moff >= ml:
            buf[out_pos:out_pos + ml] = buf[st:st + ml]
        else:
            for i in range(ml):
                buf[out_pos + i] = buf[st + i]
        out_pos += ml
        if phase == 1 and out_pos > in_pos:
            return None, "p1_overlap"

    return bytes(buf), {
        "v": v,
        "varint_len": pos,
        "p1_stop_out": p1_stop_out,
        "p1_stop_in": p1_stop_in,
        "p1_min_gap": p1_min_gap,
        "p2_match_ranges": p2_match_ranges,
    }


def extract_vanilla_p1_matches(raw: bytes, varint_len: int, p1_stop_in: int):
    pos = varint_len
    out = 0
    matches = []
    while pos < p1_stop_in:
        tok = raw[pos]
        pos += 1
        ll = tok >> 4
        if ll == 15:
            while True:
                b = raw[pos]
                pos += 1
                ll += b
                if b != 255:
                    break
        pos += ll
        moff = raw[pos] | (raw[pos + 1] << 8)
        pos += 2
        ml = (tok & 0x0F) + 4
        if (tok & 0x0F) == 15:
            while True:
                b = raw[pos]
                pos += 1
                ml += b
                if b != 255:
                    break
        matches.append((out + ll, moff, ml))
        out += ll + ml
    return matches


def _seq_encoded_size(lit_len: int, match_len: int) -> int:
    sz = 1 + lit_len
    if lit_len >= 15:
        sz += 1 + (lit_len - 15) // 255
    if match_len > 0:
        sz += 2
        ml_rem = match_len - 4
        if ml_rem >= 15:
            sz += 1 + (ml_rem - 15) // 255
    return sz


def _encode_sequences(src: bytes, seqs) -> bytes:
    out = bytearray()
    for lstart, llen, moff, mlen in seqs:
        tok_l = 15 if llen >= 15 else llen
        tok_m = 0 if mlen == 0 else (15 if (mlen - 4) >= 15 else (mlen - 4))
        out.append((tok_l << 4) | tok_m)
        if llen >= 15:
            rem = llen - 15
            while rem >= 255:
                out.append(255)
                rem -= 255
            out.append(rem)
        if llen:
            out.extend(src[lstart:lstart + llen])
        if mlen > 0:
            out.append(moff & 0xFF)
            out.append((moff >> 8) & 0xFF)
            if (mlen - 4) >= 15:
                rem = (mlen - 4) - 15
                while rem >= 255:
                    out.append(255)
                    rem -= 255
                out.append(rem)
    return bytes(out)


def _run_optimal_dp(src: bytes, cutoff: int, vanilla_matches, exhaustive: bool = False):
    n = cutoff
    best_ml = [0] * n
    best_off = [0] * n

    for mp, moff, ml in vanilla_matches:
        if mp < n:
            mlc = min(ml, n - mp)
            if mlc >= 4 and mp >= moff and src[mp - moff:mp - moff + mlc] == src[mp:mp + mlc]:
                cand = mp - moff
                max_ml = n - mp
                while mlc < max_ml and src[cand + mlc] == src[mp + mlc]:
                    mlc += 1
                if mlc > best_ml[mp]:
                    best_ml[mp] = mlc
                    best_off[mp] = moff

    c4 = {}
    c6 = {} if exhaustive else None
    c8 = {}
    lim4 = None if exhaustive else 64
    lim8 = None if exhaustive else 64

    for pos in range(n - 3):
        bml = best_ml[pos]
        boff = best_off[pos]
        max_ml = n - pos

        for off in (1, 2, 4, 8):
            if pos >= off and src[pos - off:pos - off + 4] == src[pos:pos + 4]:
                ml = 4
                cand = pos - off
                while ml < max_ml and src[cand + ml] == src[pos + ml]:
                    ml += 1
                if ml > bml:
                    bml = ml
                    boff = off

        if max_ml >= 8:
            k8 = src[pos:pos + 8]
            pl8 = c8.get(k8)
            if pl8 is not None:
                it8 = reversed(pl8) if lim8 is None else reversed(pl8[-lim8:])
                for cand in it8:
                    off = pos - cand
                    if off > 65535:
                        break
                    if bml >= 8 and (bml >= max_ml or src[cand + bml] != src[pos + bml]):
                        continue
                    ml = 8
                    while ml < max_ml and src[cand + ml] == src[pos + ml]:
                        ml += 1
                    if ml > bml:
                        bml = ml
                        boff = off
                        if not exhaustive and ml >= 128:
                            break
                pl8.append(pos)
            else:
                c8[k8] = [pos]

        if exhaustive and max_ml >= 6:
            k6 = src[pos:pos + 6]
            pl6 = c6.get(k6)
            if pl6 is not None:
                if bml < 8:
                    for cand in reversed(pl6):
                        off = pos - cand
                        if off > 65535:
                            break
                        if bml >= 6 and (bml >= max_ml or src[cand + bml] != src[pos + bml]):
                            continue
                        ml = 6
                        while ml < max_ml and src[cand + ml] == src[pos + ml]:
                            ml += 1
                        if ml > bml:
                            bml = ml
                            boff = off
                        if bml >= 8:
                            break
                pl6.append(pos)
            else:
                c6[k6] = [pos]

        k4 = src[pos:pos + 4]
        pl4 = c4.get(k4)
        if pl4 is not None:
            need4 = (bml < 6) if exhaustive else (bml < 16)
            if need4:
                it4 = reversed(pl4) if lim4 is None else reversed(pl4[-lim4:])
                for cand in it4:
                    off = pos - cand
                    if off > 65535:
                        break
                    if bml >= 4 and (bml >= max_ml or src[cand + bml] != src[pos + bml]):
                        continue
                    ml = 4
                    while ml < max_ml and src[cand + ml] == src[pos + ml]:
                        ml += 1
                    if ml > bml:
                        bml = ml
                        boff = off
                        if bml >= (6 if exhaustive else 16):
                            break
            pl4.append(pos)
        else:
            c4[k4] = [pos]

        if bml >= 4:
            best_ml[pos] = bml
            best_off[pos] = boff

    INF = 10**9
    M = [INF] * (n + 1)
    M[0] = 0
    parent = [None] * (n + 1)
    dq0, dq1, dq2 = deque(), deque(), deque()
    far_best_val = INF
    far_best_idx = -1

    for p in range(n):
        mp_val = M[p]
        if mp_val < INF:
            v0 = mp_val - p
            while dq0 and dq0[-1][0] >= v0:
                dq0.pop()
            dq0.append((v0, p))
        while dq0 and dq0[0][1] < p - 14:
            dq0.popleft()

        if p >= 15:
            i1 = p - 15
            m1 = M[i1]
            if m1 < INF:
                v1 = m1 - i1
                while dq1 and dq1[-1][0] >= v1:
                    dq1.pop()
                dq1.append((v1, i1))
        while dq1 and dq1[0][1] < p - 269:
            dq1.popleft()

        if p >= 270:
            i2 = p - 270
            m2 = M[i2]
            if m2 < INF:
                v2 = m2 - i2
                while dq2 and dq2[-1][0] >= v2:
                    dq2.pop()
                dq2.append((v2, i2))
        while dq2 and dq2[0][1] < p - 524:
            dq2.popleft()

        if p >= 525:
            i3 = p - 525
            m3 = M[i3]
            if m3 < INF:
                v3 = m3 - i3
                if v3 < far_best_val:
                    far_best_val = v3
                    far_best_idx = i3

        ml_max = best_ml[p]
        if ml_max < 4:
            continue

        best_pre = INF
        best_a = -1
        if dq0:
            c = dq0[0][0] + p
            if c < best_pre:
                best_pre, best_a = c, dq0[0][1]
        if dq1:
            c = dq1[0][0] + p + 1
            if c < best_pre:
                best_pre, best_a = c, dq1[0][1]
        if dq2:
            c = dq2[0][0] + p + 2
            if c < best_pre:
                best_pre, best_a = c, dq2[0][1]
        if far_best_idx != -1:
            L = p - far_best_idx
            c = M[far_best_idx] + L + 1 + (L - 15) // 255
            if c < best_pre:
                best_pre, best_a = c, far_best_idx
        if best_a == -1:
            continue

        off = best_off[p]
        for ml in range(4, ml_max + 1):
            r = ml - 4
            nc = best_pre + (3 if r < 15 else 4 + (r - 15) // 255)
            nxt = p + ml
            if nc < M[nxt]:
                M[nxt] = nc
                parent[nxt] = (best_a, p, off, ml)

    if M[n] >= INF:
        return INF, None

    seqs = []
    cur = n
    while cur > 0:
        a, p, off, ml = parent[cur]
        seqs.append([a, p - a, off, ml])
        cur = a
    seqs.reverse()
    return M[n], seqs


def compress_prefix_exact_size(src: bytes, cutoff: int, target_len: int, vanilla_matches):
    """Compress src[0:cutoff] ending with a match at cutoff, padded to exact target_len."""
    best_tot, seqs = _run_optimal_dp(src, cutoff, vanilla_matches, exhaustive=False)
    if best_tot > target_len:
        best_tot, seqs = _run_optimal_dp(src, cutoff, vanilla_matches, exhaustive=True)
    if seqs is None or best_tot > target_len:
        return None, f"too_big cur={best_tot} target={target_len}"

    cur_len = best_tot
    idx = 0
    while cur_len < target_len and idx < len(seqs) - 1:
        need = target_len - cur_len
        s = seqs[idx]
        nxt = seqs[idx + 1]
        old_pair = _seq_encoded_size(s[1], s[3]) + _seq_encoded_size(nxt[1], nxt[3])
        if s[3] > 4:
            new_pair = _seq_encoded_size(s[1], s[3] - 1) + _seq_encoded_size(nxt[1] + 1, nxt[3])
            delta = new_pair - old_pair
            if 0 < delta <= need:
                s[3] -= 1
                nxt[0] -= 1
                nxt[1] += 1
                cur_len += delta
                continue
        merged_llen = s[1] + s[3] + nxt[1]
        new_single = _seq_encoded_size(merged_llen, nxt[3])
        delta = new_single - old_pair
        if 0 < delta <= need:
            nxt[0] = s[0]
            nxt[1] = merged_llen
            del seqs[idx]
            cur_len += delta
            continue
        idx += 1

    if cur_len != target_len:
        return None, f"pad_miss cur={cur_len} target={target_len}"
    return _encode_sequences(src, seqs), "ok"


# =============================================================================
# LLVM 3.7 DXIL Bitcode Parser & In-Place 36-bit VBR6 Float Patcher
# =============================================================================

class _BitReader:
    def __init__(self, data: bytes, bitpos: int = 0):
        self.data = data
        self.bitpos = bitpos
        self.nbits = len(data) * 8

    def read(self, n: int) -> int:
        if n == 0:
            return 0
        bp = self.bitpos
        byte_idx = bp >> 3
        bit_off = bp & 7
        need_bytes = (bit_off + n + 7) >> 3
        val = int.from_bytes(self.data[byte_idx:byte_idx + need_bytes], "little")
        val = (val >> bit_off) & ((1 << n) - 1)
        self.bitpos = bp + n
        return val

    def read_vbr(self, width: int) -> int:
        if width <= 1:
            return 0
        mask = (1 << (width - 1)) - 1
        high = 1 << (width - 1)
        val = 0
        shift = 0
        while True:
            chunk = self.read(width)
            val |= (chunk & mask) << shift
            if not (chunk & high):
                return val
            shift += width - 1

    def align32(self) -> None:
        rem = self.bitpos & 31
        if rem:
            self.bitpos += 32 - rem


def extract_dxil_bitcode(dxbc: bytes):
    if dxbc[:4] != b"DXBC":
        return None, None
    chunk_count = struct.unpack_from("<I", dxbc, 28)[0]
    for i in range(chunk_count):
        off = struct.unpack_from("<I", dxbc, 32 + 4 * i)[0]
        tag = dxbc[off:off + 4]
        if tag in (b"DXIL", b"ILDB"):
            bc_off = struct.unpack_from("<I", dxbc, off + 8 + 16)[0]
            bc_sz = struct.unpack_from("<I", dxbc, off + 8 + 20)[0]
            start = off + 8 + 8 + bc_off
            return dxbc[start:start + bc_sz], start
    return None, None


def find_float_records(bc: bytes):
    """Return list of (float_u32, bit_offset, bit_len) for CST_CODE_FLOAT records in CONSTANTS_BLOCK."""
    if bc[:4] != b"BC\xc0\xde":
        return []
    br = _BitReader(bc, 32)
    abbrevs_by_block = {}
    stack = []
    cur_block = None
    cur_abbrev_width = 2
    cur_abbrevs = []
    recs = []

    def read_abbrev_op(op_type, op_arg):
        if op_type == 1:
            return br.read(op_arg)
        if op_type == 2:
            return br.read_vbr(op_arg)
        if op_type == 3:
            arr_len = br.read_vbr(6)
            return [read_abbrev_op(*op_arg) for _ in range(arr_len)]
        if op_type == 4:
            return br.read(6)
        if op_type == 5:
            blen = br.read_vbr(6)
            br.align32()
            br.bitpos += blen * 8
            br.align32()
            return blen
        return op_arg

    def define_abbrev(target_list):
        num_ops = br.read_vbr(5)
        ops = []
        i = 0
        while i < num_ops:
            if br.read(1):
                ops.append((0, br.read_vbr(8)))
            else:
                enc = br.read(3)
                if enc in (1, 2):
                    ops.append((enc, br.read_vbr(5)))
                elif enc == 3:
                    i += 1
                    if br.read(1):
                        elem = (0, br.read_vbr(8))
                    else:
                        enc2 = br.read(3)
                        elem = (enc2, br.read_vbr(5)) if enc2 in (1, 2) else (enc2, 0)
                    ops.append((3, elem))
                else:
                    ops.append((enc, 0))
            i += 1
        target_list.append(ops)

    blockinfo_target = None
    while br.bitpos < br.nbits:
        abbrev_id = br.read(cur_abbrev_width)
        if abbrev_id == 0:
            br.align32()
            if not stack:
                break
            cur_block, cur_abbrev_width, cur_abbrevs = stack.pop()
            blockinfo_target = None
        elif abbrev_id == 1:
            block_id = br.read_vbr(8)
            new_width = br.read_vbr(4)
            br.align32()
            block_len_words = br.read(32)
            block_end = br.bitpos + block_len_words * 32
            if block_id not in (0, 8, 11, 12):
                br.bitpos = block_end
                continue
            stack.append((cur_block, cur_abbrev_width, cur_abbrevs))
            cur_block = block_id
            cur_abbrev_width = new_width
            cur_abbrevs = list(abbrevs_by_block.get(block_id, []))
        elif abbrev_id == 2:
            if cur_block == 0 and blockinfo_target is not None:
                define_abbrev(abbrevs_by_block.setdefault(blockinfo_target, []))
            else:
                define_abbrev(cur_abbrevs)
        elif abbrev_id == 3:
            code = br.read_vbr(6)
            num_ops = br.read_vbr(6)
            if cur_block == 11 and code == 6 and num_ops == 1:
                bs = br.bitpos
                v = br.read_vbr(6)
                be = br.bitpos
                recs.append((v, bs, be - bs))
            elif cur_block == 0 and code == 1 and num_ops >= 1:
                ops = [br.read_vbr(6) for _ in range(num_ops)]
                blockinfo_target = ops[0]
            else:
                for _ in range(num_ops):
                    br.read_vbr(6)
        else:
            idx = abbrev_id - 4
            if idx >= len(cur_abbrevs):
                break
            ops_def = cur_abbrevs[idx]
            vals = []
            spans = []
            for ot, oa in ops_def:
                bs = br.bitpos
                v = read_abbrev_op(ot, oa)
                be = br.bitpos
                vals.append(v)
                spans.append((bs, be - bs))
            if cur_block == 11 and vals and vals[0] == 6 and len(vals) >= 2:
                recs.append((vals[1], spans[1][0], spans[1][1]))
            elif cur_block == 0 and vals and vals[0] == 1 and len(vals) >= 2:
                blockinfo_target = vals[1]
    return recs


def encode_vbr6(val: int):
    out = 0
    total = 0
    while True:
        chunk = val & 0x1F
        val >>= 5
        if val:
            chunk |= 0x20
        out |= chunk << total
        total += 6
        if not val:
            break
    return out, total


def patch_bits_inplace(buf: bytearray, bitpos: int, bitlen: int, new_bits: int) -> None:
    byte_idx = bitpos >> 3
    bit_off = bitpos & 7
    need_bytes = (bit_off + bitlen + 7) >> 3
    cur = int.from_bytes(buf[byte_idx:byte_idx + need_bytes], "little")
    mask = ((1 << bitlen) - 1) << bit_off
    cur = (cur & ~mask) | ((new_bits << bit_off) & mask)
    buf[byte_idx:byte_idx + need_bytes] = cur.to_bytes(need_bytes, "little")


# =============================================================================
# Archive Scanning & Parallel Patch Workers
# =============================================================================

def parse_fat_entries(fat_path: str):
    with open(fat_path, "rb") as f:
        data = f.read()
    if data[:4] != MAGIC_FAT5:
        raise RuntimeError(f"Unsupported FAT header in {fat_path}: {data[:4]!r}")
    ver = struct.unpack_from("<I", data, 4)[0]
    if ver != 13:
        raise RuntimeError(f"Unsupported FAT5 version {ver} in {fat_path} (expected 13)")
    count = struct.unpack_from("<I", data, 24)[0]
    entries = []
    for i in range(count):
        u0, u1, u2, u3, u4 = struct.unpack_from("<5I", data, 28 + i * 20)
        off = (u3 << 2) | (u2 >> 30)
        csz = u2 & 0x3FFFFFFF
        usz = u4 >> 2
        sch = u4 & 3
        if off == 0x3FFFFFFFF:
            continue
        entries.append((i, off, csz, usz, sch))
    entries.sort(key=lambda e: e[1])
    return entries


def _worker_scan_chunk(args):
    dat_path, dat_sz, chunk = args
    unpatched = []
    patched = []
    dx12_count = 0
    with open(dat_path, "rb") as f:
        for idx, off, csz, usz, sch in chunk:
            if csz < 64 or usz < 64 or off + csz > dat_sz:
                continue
            if sch not in (0, 3):
                continue
            f.seek(off)
            head = f.read(24)
            if not is_likely_dx12(head, sch):
                continue
            f.seek(off)
            raw = f.read(csz)
            if sch == 0:
                dec = raw[:usz]
            else:
                dec, _ = dec_lz4lw_inplace(raw, usz)
                if dec is None:
                    continue
            if len(dec) < 64 or dec[:4] != MAGIC_DX12:
                continue
            dx12_count += 1
            # Fast prefilter: 100% of HDRLighting_Apply PQ dither shaders reference GlobalNoiseSampler2D
            if b"GlobalNoiseSampler2D" not in dec:
                continue
            bo = struct.unpack_from("<I", dec, 8)[0]
            bs = struct.unpack_from("<I", dec, 12)[0]
            if bo + bs > len(dec) or bs < 64:
                continue
            dxbc = dec[bo:bo + bs]
            bc, _ = extract_dxil_bitcode(dxbc)
            if not bc:
                continue
            try:
                recs = find_float_records(bc)
            except Exception:
                continue
            r_old1 = [r for r in recs if r[0] == OLD_F1]
            r_old2 = [r for r in recs if r[0] == OLD_F2]
            if len(r_old1) == 1 and len(r_old2) == 1 and r_old1[0][2] == 36 and r_old2[0][2] == 36:
                unpatched.append((idx, off, csz, usz, sch))
                continue
            fvals = {r[0] for r in recs}
            if any((f1 in fvals and f2 in fvals) for f1, f2 in ALL_PATCHED_PAIRS):
                # Distinguish patched HDR shaders from anything else by checking 0x02000000 (2^-123)
                if 0x02000000 in fvals:
                    patched.append((idx, off, csz, usz, sch))
    return dx12_count, unpatched, patched


def scan_archive(data_dir: str, archive_name: str, workers: int):
    fat_path = os.path.join(data_dir, f"{archive_name}.fat")
    dat_path = os.path.join(data_dir, f"{archive_name}.dat")
    entries = parse_fat_entries(fat_path)
    dat_sz = os.path.getsize(dat_path)
    chunk_sz = max(1, (len(entries) + workers - 1) // workers)
    tasks = [(dat_path, dat_sz, entries[k:k + chunk_sz]) for k in range(0, len(entries), chunk_sz)]
    dx12_tot = 0
    unpatched = []
    patched = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for dc, u, p in ex.map(_worker_scan_chunk, tasks):
            dx12_tot += dc
            unpatched.extend(u)
            patched.extend(p)
    unpatched.sort(key=lambda e: e[1])
    patched.sort(key=lambda e: e[1])
    return dx12_tot, unpatched, patched


def _worker_patch_chunk(args):
    dat_path, chunk, new_f1, new_f2, sdk_paths = args
    validator = OptionalDxilValidator(*sdk_paths) if sdk_paths else None
    v1_bits, v1_len = encode_vbr6(new_f1)
    v2_bits, v2_len = encode_vbr6(new_f2)
    assert v1_len == 36 and v2_len == 36

    results = []
    with open(dat_path, "rb") as f:
        for idx, off, csz, usz, sch in chunk:
            f.seek(off)
            raw = f.read(csz)
            if sch == 0:
                dec = raw[:usz]
                info = None
            elif sch == 3:
                dec, info = dec_lz4lw_inplace(raw, usz)
                if dec is None:
                    raise RuntimeError(f"LZ4LW decode failed at idx={idx}: {info}")
            else:
                raise RuntimeError(f"Unsupported compression scheme {sch} at idx={idx}")

            bo = struct.unpack_from("<I", dec, 8)[0]
            bs = struct.unpack_from("<I", dec, 12)[0]
            dxbc = bytearray(dec[bo:bo + bs])
            if compute_dxbc_hash(bytes(dxbc)) != bytes(dxbc[4:20]):
                raise RuntimeError(f"Vanilla DXBC hash verification failed at idx={idx}")

            bc, bc_start = extract_dxil_bitcode(bytes(dxbc))
            recs = find_float_records(bc)
            r1 = [r for r in recs if r[0] == OLD_F1]
            r2 = [r for r in recs if r[0] == OLD_F2]
            if len(r1) != 1 or len(r2) != 1 or r1[0][2] != 36 or r2[0][2] != 36:
                raise RuntimeError(f"Unexpected float constant layout at idx={idx}")

            bc_mut = bytearray(bc)
            patch_bits_inplace(bc_mut, r1[0][1], 36, v1_bits)
            patch_bits_inplace(bc_mut, r2[0][1], 36, v2_bits)
            dxbc[bc_start:bc_start + len(bc_mut)] = bc_mut
            signed_dxbc = sign_dxbc_inplace(dxbc)

            if validator is not None:
                st = validator.validate_readonly(signed_dxbc)
                if st != 0:
                    raise RuntimeError(f"dxil.dll validation failed at idx={idx}: 0x{st & 0xffffffff:08x}")

            dec_patched = dec[:bo] + signed_dxbc + dec[bo + bs:]
            assert len(dec_patched) == usz

            if sch == 0:
                new_raw = dec_patched + raw[usz:]
            else:
                mod_positions = {k for k in range(usz) if dec[k] != dec_patched[k]}
                for ms, me in info["p2_match_ranges"]:
                    if any(ms <= mp < me for mp in mod_positions):
                        raise RuntimeError(f"Phase-2 tail back-reference overlaps patched bytes at idx={idx}")
                vlen = info["varint_len"]
                p1_stop_out = info["p1_stop_out"]
                p1_stop_in = info["p1_stop_in"]
                old_prefix_len = p1_stop_in - vlen
                vanilla_matches = extract_vanilla_p1_matches(raw, vlen, p1_stop_in)
                new_prefix, msg = compress_prefix_exact_size(
                    dec_patched, p1_stop_out, old_prefix_len, vanilla_matches
                )
                if new_prefix is None:
                    raise RuntimeError(f"Exact-size LZ4LW compression failed at idx={idx}: {msg}")
                new_raw = raw[:vlen] + new_prefix + raw[p1_stop_in:]
                if len(new_raw) != csz:
                    raise RuntimeError(f"Compressed size mismatch at idx={idx}: {len(new_raw)} != {csz}")

                rt_dec, rt_info = dec_lz4lw_inplace(new_raw, usz)
                if rt_dec != dec_patched or rt_info["p1_stop_out"] != p1_stop_out or rt_info["p1_min_gap"] < 16:
                    raise RuntimeError(f"Round-trip LZ4LW verification failed at idx={idx}")

            orig_h = hashlib.sha256(raw).digest()
            pat_h = hashlib.sha256(new_raw).digest()
            results.append((idx, off, csz, usz, sch, orig_h, pat_h, raw, new_raw))
    return results


def _worker_verify_disk_chunk(args):
    dat_path, chunk, expected_f1, expected_f2, sdk_paths = args
    validator = OptionalDxilValidator(*sdk_paths) if sdk_paths else None
    ok = 0
    with open(dat_path, "rb") as f:
        for idx, off, csz, usz, sch, pat_h in chunk:
            f.seek(off)
            raw = f.read(csz)
            if hashlib.sha256(raw).digest() != pat_h:
                raise RuntimeError(f"Disk SHA-256 mismatch at idx={idx}")
            if sch == 0:
                dec = raw[:usz]
            else:
                dec, info = dec_lz4lw_inplace(raw, usz)
                if dec is None or info["p1_stop_out"] != usz - info["v"] or info["p1_min_gap"] < 16:
                    raise RuntimeError(f"Disk LZ4LW decode check failed at idx={idx}")
            bo = struct.unpack_from("<I", dec, 8)[0]
            bs = struct.unpack_from("<I", dec, 12)[0]
            dxbc = dec[bo:bo + bs]
            if compute_dxbc_hash(dxbc) != dxbc[4:20]:
                raise RuntimeError(f"Disk DXBC hash check failed at idx={idx}")
            if validator is not None:
                st = validator.validate_readonly(dxbc)
                if st != 0:
                    raise RuntimeError(f"Disk dxil.dll validation failed at idx={idx}: 0x{st & 0xffffffff:08x}")
            bc, _ = extract_dxil_bitcode(dxbc)
            fvals = {r[0] for r in find_float_records(bc)}
            if OLD_F1 in fvals or OLD_F2 in fvals or expected_f1 not in fvals or expected_f2 not in fvals:
                raise RuntimeError(f"Disk DXIL constants mismatch at idx={idx}")
            ok += 1
    return ok


# =============================================================================
# Game Discovery, Process Check, and Pipeline Cache Management
# =============================================================================

def is_valid_game_dir(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    return (
        os.path.isfile(os.path.join(path, "data_win64", "patch.dat"))
        and os.path.isfile(os.path.join(path, "data_win64", "patch.fat"))
    )


def detect_game_dir() -> str:
    candidates = []

    if platform.system() == "Windows":
        try:
            import winreg
            reg_paths = [
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Ubisoft\Launcher\Installs"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Ubisoft\Launcher\Installs"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            ]
            for hive, subkey in reg_paths:
                try:
                    with winreg.OpenKey(hive, subkey) as root:
                        i = 0
                        while True:
                            try:
                                name = winreg.EnumKey(root, i)
                                i += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(root, name) as k:
                                    for val_name in ("InstallDir", "InstallLocation"):
                                        try:
                                            val, _ = winreg.QueryValueEx(k, val_name)
                                            if isinstance(val, str) and "watch dogs" in val.lower() and "legion" in val.lower():
                                                candidates.append(os.path.normpath(val))
                                        except OSError:
                                            pass
                            except OSError:
                                pass
                except OSError:
                    pass
        except ImportError:
            pass

        for drive in ("C:", "D:", "E:", "F:", "G:"):
            for rel in (
                r"Program Files (x86)\Ubisoft\Ubisoft Game Launcher\games\Watch Dogs Legion",
                r"Program Files\Ubisoft\Ubisoft Game Launcher\games\Watch Dogs Legion",
                r"Ubisoft\Ubisoft Game Launcher\games\Watch Dogs Legion",
                r"Program Files (x86)\Steam\steamapps\common\Watch Dogs Legion",
                r"SteamLibrary\steamapps\common\Watch Dogs Legion",
                r"Program Files\Epic Games\WatchDogsLegion",
                r"Games\Watch Dogs Legion",
            ):
                candidates.append(os.path.join(drive + os.sep, rel))
    else:
        # Steam / Proton common locations on Linux
        home = os.path.expanduser("~")
        candidates.extend([
            os.path.join(home, ".local", "share", "Steam", "steamapps", "common", "Watch Dogs Legion"),
            os.path.join(home, ".steam", "steam", "steamapps", "common", "Watch Dogs Legion"),
        ])

    for c in candidates:
        if is_valid_game_dir(c):
            return c
    return ""


def check_game_not_running() -> None:
    if platform.system() != "Windows":
        return
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq WatchDogsLegion.exe"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        if "WatchDogsLegion.exe" in out:
            raise RuntimeError("Watch Dogs: Legion is currently running. Please close the game before patching or restoring.")
    except FileNotFoundError:
        pass


def find_pipeline_caches():
    if platform.system() != "Windows":
        return []
    docs = os.path.join(os.path.expanduser("~"), "Documents", "My Games", "Watch Dogs Legion")
    if not os.path.isdir(docs):
        return []
    return glob.glob(os.path.join(docs, "*", "pipelinecache", "*_pipelines.bin"))


def clear_pipeline_caches() -> int:
    renamed = 0
    for p in find_pipeline_caches():
        bak = p + ".bak"
        try:
            if os.path.exists(bak):
                os.remove(bak)
            os.rename(p, bak)
            print(f"  Moved DX12 pipeline cache aside -> {bak}")
            renamed += 1
        except OSError as e:
            print(f"  Warning: Could not rename pipeline cache {p}: {e}")
    return renamed


# =============================================================================
# High-Level Actions (Status, Dry-Run, Patch, Restore)
# =============================================================================

def default_backup_path() -> str:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(script_dir, "wdl_hdr_dither_backup.bin")


def cmd_status(game_dir: str, workers: int) -> None:
    data_dir = os.path.join(game_dir, "data_win64")
    t0 = time.time()
    print(f"Scanning {os.path.join(data_dir, 'patch.dat')} ...")
    dx12_tot, unpatched, patched = scan_archive(data_dir, "patch", workers)
    print(f"Done in {time.time() - t0:.1f}s (DX12 shaders scanned: {dx12_tot})")
    print(f"  Unpatched HDR PQ dither shaders : {len(unpatched)}")
    print(f"  Patched   HDR PQ dither shaders : {len(patched)}")
    if len(unpatched) == 0 and len(patched) > 0:
        print("Status: PATCHED")
    elif len(unpatched) > 0 and len(patched) == 0:
        print("Status: VANILLA (unpatched)")
    elif len(unpatched) > 0 and len(patched) > 0:
        print("Status: PARTIALLY PATCHED")
    else:
        print("Status: No matching HDR PQ dither shaders found in patch.dat.")


def cmd_patch(game_dir: str, dither_mode: str, backup_path: str, keep_cache: bool, dry_run: bool, workers: int) -> None:
    check_game_not_running()
    data_dir = os.path.join(game_dir, "data_win64")
    dat_path = os.path.join(data_dir, "patch.dat")
    fat_path = os.path.join(data_dir, "patch.fat")
    new_f1, new_f2 = DITHER_MODES[dither_mode]

    sdk_paths = find_windows_sdk_dxil()
    if sdk_paths:
        print(f"Windows SDK dxil.dll detected: extra read-only DXIL validation enabled.")
    else:
        print("Using built-in pure-Python DXBC MD5 signing (no Windows SDK required).")

    t0 = time.time()
    print(f"\n[1/4] Scanning {dat_path} for HDRLighting_Apply PQ dither shaders...")
    dx12_tot, targets, already_patched = scan_archive(data_dir, "patch", workers)
    print(f"      Scanned {dx12_tot} DX12 shaders in {time.time() - t0:.1f}s: "
          f"{len(targets)} unpatched, {len(already_patched)} already patched.")

    if not targets:
        if already_patched:
            print(f"\nYour game is already patched ({len(already_patched)} patched shaders detected). Nothing to do.")
        else:
            print("\nNo unpatched HDRLighting_Apply PQ dither shaders were found in patch.dat.")
        return

    if not dry_run and os.path.exists(backup_path):
        raise RuntimeError(
            f"Backup file already exists at:\n  {backup_path}\n"
            "Refusing to overwrite an existing vanilla backup. Use 'restore' first or pass --backup <new_path>."
        )

    print(f"\n[2/4] Patching ({dither_mode}), signing, and exact-size LZ4LW re-compressing {len(targets)} shaders in memory...")
    t1 = time.time()
    chunk_sz = max(1, (len(targets) + workers - 1) // workers)
    tasks = [(dat_path, targets[k:k + chunk_sz], new_f1, new_f2, sdk_paths) for k in range(0, len(targets), chunk_sz)]
    all_res = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_worker_patch_chunk, tasks):
            all_res.extend(res)
    all_res.sort(key=lambda r: r[1])
    assert len(all_res) == len(targets)
    for k in range(len(all_res) - 1):
        assert all_res[k][1] + all_res[k][2] <= all_res[k + 1][1], "Overlapping DAT spans detected!"
    print(f"      All {len(all_res)}/{len(targets)} shaders built, signed, and round-trip verified in {time.time() - t1:.1f}s.")

    if dry_run:
        print("\nDRY-RUN SUCCESS: All checks passed. No files were modified.")
        return

    dat_sz = os.path.getsize(dat_path)
    fat_sha = hashlib.sha256(open(fat_path, "rb").read()).digest()

    # Check write access before creating backup so PermissionError is reported immediately
    try:
        with open(dat_path, "r+b"):
            pass
    except PermissionError:
        raise PermissionError(
            f"Permission denied writing to:\n  {dat_path}\n"
            "Please right-click Command Prompt / PowerShell -> 'Run as administrator' and re-run this script."
        )

    print(f"\n[3/4] Writing & verifying compact vanilla backup -> {backup_path} ...")
    os.makedirs(os.path.dirname(os.path.abspath(backup_path)), exist_ok=True)
    with open(backup_path, "wb") as bf:
        bf.write(struct.pack("<8sIQ32s", BACKUP_MAGIC, len(all_res), dat_sz, fat_sha))
        for idx, off, csz, usz, sch, orig_h, pat_h, orig_raw, _ in all_res:
            bf.write(struct.pack("<IQIII32s32s", idx, off, csz, usz, sch, orig_h, pat_h))
            bf.write(orig_raw)
        bf.flush()
        os.fsync(bf.fileno())

    # Verify backup file integrity before writing a single byte to patch.dat
    with open(backup_path, "rb") as bf:
        magic, cnt, b_dsz, b_fsha = struct.unpack("<8sIQ32s", bf.read(52))
        assert magic == BACKUP_MAGIC and cnt == len(all_res) and b_dsz == dat_sz and b_fsha == fat_sha
        for idx, off, csz, usz, sch, orig_h, pat_h, _, _ in all_res:
            meta = struct.unpack("<IQIII32s32s", bf.read(88))
            assert meta == (idx, off, csz, usz, sch, orig_h, pat_h)
            b_raw = bf.read(csz)
            assert hashlib.sha256(b_raw).digest() == orig_h

    bak_mb = os.path.getsize(backup_path) / (1024 * 1024)
    print(f"      Backup verified ({bak_mb:.2f} MB). Writing {len(all_res)} patched entries in-place...")

    with open(dat_path, "r+b") as f:
        for idx, off, csz, usz, sch, orig_h, pat_h, orig_raw, new_raw in all_res:
            f.seek(off)
            if f.read(csz) != orig_raw:
                raise RuntimeError(f"Pre-write disk mismatch at idx={idx} off=0x{off:x}")
            f.seek(off)
            f.write(new_raw)
        f.flush()
        os.fsync(f.fileno())

    assert os.path.getsize(dat_path) == dat_sz, "patch.dat size changed unexpectedly!"
    assert hashlib.sha256(open(fat_path, "rb").read()).digest() == fat_sha, "patch.fat changed unexpectedly!"

    print(f"\n[4/4] Re-reading & verifying all {len(all_res)} patched shaders from disk...")
    verify_items = [(r[0], r[1], r[2], r[3], r[4], r[6]) for r in all_res]
    v_tasks = [(dat_path, verify_items[k:k + chunk_sz], new_f1, new_f2, sdk_paths) for k in range(0, len(verify_items), chunk_sz)]
    verified = 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for okc in ex.map(_worker_verify_disk_chunk, v_tasks):
            verified += okc
    assert verified == len(all_res)

    if not keep_cache:
        clear_pipeline_caches()

    print(f"\nSUCCESS! Patched and verified {verified} HDR PQ shaders in {time.time() - t0:.1f}s.")
    print(f"  patch.fat : untouched")
    print(f"  patch.dat : exact original size preserved ({dat_sz:,} bytes)")
    print(f"  Backup    : {backup_path}")
    print("\nReminder: Keep this patch for Single-Player / Campaign only.")
    print("          Run 'restore' (or Verify Files in Ubisoft Connect) before playing Online mode.")


def cmd_restore(game_dir: str, backup_path: str, force: bool, keep_cache: bool = False) -> None:
    check_game_not_running()
    dat_path = os.path.join(game_dir, "data_win64", "patch.dat")
    if not os.path.isfile(backup_path):
        raise RuntimeError(f"Backup file not found: {backup_path}")

    with open(backup_path, "rb") as bf:
        magic, count, expected_dat_sz, _ = struct.unpack("<8sIQ32s", bf.read(52))
        if magic != BACKUP_MAGIC:
            raise RuntimeError(f"Unrecognized backup file format: {magic!r}")
        cur_sz = os.path.getsize(dat_path)
        if cur_sz != expected_dat_sz:
            raise RuntimeError(f"patch.dat size mismatch (disk={cur_sz:,}, backup expects={expected_dat_sz:,}).")
        records = []
        for _ in range(count):
            idx, off, csz, usz, sch, orig_h, pat_h = struct.unpack("<IQIII32s32s", bf.read(88))
            orig_raw = bf.read(csz)
            if hashlib.sha256(orig_raw).digest() != orig_h:
                raise RuntimeError(f"Backup file is corrupted at idx={idx}")
            records.append((idx, off, csz, orig_h, pat_h, orig_raw))

    print(f"Verified backup integrity ({len(records)} entries). Checking patch.dat...")
    already_orig = 0
    to_restore = []
    with open(dat_path, "rb") as f:
        for rec in records:
            idx, off, csz, orig_h, pat_h, orig_raw = rec
            f.seek(off)
            h = hashlib.sha256(f.read(csz)).digest()
            if h == orig_h:
                already_orig += 1
            elif h == pat_h or force:
                to_restore.append(rec)
            else:
                raise RuntimeError(
                    f"Unexpected bytes at idx={idx} off=0x{off:x} (neither vanilla nor expected patch). "
                    "Re-run with --force to overwrite anyway, or use Ubisoft Connect 'Verify files'."
                )

    if not to_restore:
        print(f"All {already_orig} entries in patch.dat are already vanilla. Nothing to restore.")
        return

    try:
        with open(dat_path, "r+b") as f:
            for idx, off, csz, orig_h, pat_h, orig_raw in to_restore:
                f.seek(off)
                f.write(orig_raw)
            f.flush()
            os.fsync(f.fileno())
    except PermissionError:
        raise PermissionError(
            f"Permission denied writing to:\n  {dat_path}\n"
            "Please right-click Command Prompt / PowerShell -> 'Run as administrator' and re-run this script."
        )

    with open(dat_path, "rb") as f:
        for idx, off, csz, orig_h, pat_h, orig_raw in records:
            f.seek(off)
            if hashlib.sha256(f.read(csz)).digest() != orig_h:
                raise RuntimeError(f"Post-restore verification failed at idx={idx}")

    if not keep_cache:
        clear_pipeline_caches()
    print(f"\nSUCCESS! Restored {len(to_restore)} entries to exact vanilla state ({len(records)}/{len(records)} verified).")


# =============================================================================
# CLI & Interactive Launcher
# =============================================================================

def _launched_from_explorer() -> bool:
    if platform.system() != "Windows":
        return False
    try:
        arr = (ctypes.c_uint32 * 4)()
        count = ctypes.windll.kernel32.GetConsoleProcessList(arr, 4)
        return count <= 1
    except Exception:
        return False


def _prompt_game_dir(detected: str) -> str:
    if detected:
        print(f"Detected Watch Dogs: Legion folder:\n  {detected}")
        ans = input("Use this folder? [Y/n]: ").strip().lower()
        if ans in ("", "y", "yes"):
            return detected
    while True:
        p = input("Enter your Watch Dogs: Legion install folder (contains data_win64): ").strip().strip('"')
        if is_valid_game_dir(p):
            return p
        print("  Could not find data_win64/patch.dat and patch.fat in that folder. Try again.")


def main():
    parser = argparse.ArgumentParser(
        description="Watch Dogs: Legion — DX12 HDR PQ Dither Fix (standalone archive patcher)."
    )
    parser.add_argument(
        "action",
        nargs="?",
        choices=["patch", "restore", "status", "dry-run"],
        help="Action to perform (omit for interactive menu).",
    )
    parser.add_argument("--game-dir", default="", help="Path to Watch Dogs: Legion install directory.")
    parser.add_argument(
        "--dither",
        choices=["10bit", "off"],
        default="10bit",
        help="Target HDR PQ dither level: '10bit' (+/-0.5 LSB = 1/1024, recommended) or 'off' (~0). Default: 10bit.",
    )
    parser.add_argument("--backup", default=default_backup_path(), help="Path to backup file.")
    parser.add_argument("--keep-cache", action="store_true", help="Do not rename the DX12 pipeline cache file.")
    parser.add_argument("--force", action="store_true", help="Force restore even if disk bytes do not match expected patch.")
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, min(14, os.cpu_count() or 4)),
        help="Number of parallel worker processes.",
    )
    args = parser.parse_args()

    interactive = args.action is None
    action = args.action
    dither_mode = args.dither

    try:
        if interactive:
            print("=" * 68)
            print(" Watch Dogs: Legion — DX12 HDR PQ Dither Fix (Standalone Patcher)")
            print("=" * 68)
            game_dir = args.game_dir if is_valid_game_dir(args.game_dir) else _prompt_game_dir(detect_game_dir())
            print("\nChoose an action:")
            print("  1) Patch game (10-bit +/-0.5 LSB dither — recommended, matches SDR)")
            print("  2) Patch game (disable HDR PQ dither completely)")
            print("  3) Restore vanilla game files from backup")
            print("  4) Check current patch status")
            print("  5) Dry-run test (verify without modifying any files)")
            choice = input("\nSelect [1-5]: ").strip()
            if choice == "1":
                action, dither_mode = "patch", "10bit"
            elif choice == "2":
                action, dither_mode = "patch", "off"
            elif choice == "3":
                action = "restore"
            elif choice == "4":
                action = "status"
            elif choice == "5":
                action, dither_mode = "dry-run", "10bit"
            else:
                print("Cancelled.")
                return
        else:
            game_dir = args.game_dir or detect_game_dir()
            if not is_valid_game_dir(game_dir):
                raise RuntimeError(
                    "Could not auto-detect Watch Dogs: Legion install folder.\n"
                    "Pass --game-dir \"C:\\path\\to\\Watch Dogs Legion\"."
                )
            print(f"Game directory: {game_dir}")

        if action == "status":
            cmd_status(game_dir, args.workers)
        elif action == "dry-run":
            cmd_patch(game_dir, dither_mode, args.backup, args.keep_cache, dry_run=True, workers=args.workers)
        elif action == "patch":
            cmd_patch(game_dir, dither_mode, args.backup, args.keep_cache, dry_run=False, workers=args.workers)
        elif action == "restore":
            cmd_restore(game_dir, args.backup, args.force, args.keep_cache)

    except Exception as e:
        print(f"\nERROR: {e}", file=sys.stderr)
        if interactive or _launched_from_explorer():
            input("\nPress Enter to exit...")
        sys.exit(1)

    if interactive or _launched_from_explorer():
        input("\nPress Enter to exit...")


if __name__ == "__main__":
    main()
