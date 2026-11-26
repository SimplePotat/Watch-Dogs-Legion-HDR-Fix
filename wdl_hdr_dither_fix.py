#!/usr/bin/env python3
"""
Watch Dogs: Legion — DX12 HDR Fix (PQ Dither + 2.2 Gamma)

Standalone, zero-dependency Python archive patcher that fixes Ubisoft's two DX12
HDR shader bugs directly inside data_win64/patch.dat (and patch.fat for grown
LUT shaders) — no ReShade, RenoDX, or DLL injection required.

Fix 1 — Oversized Static PQ Dithering (4,224 HDRLighting_Apply pixel shaders):
  Ubisoft adds (0.03125f - saturate(color) * 0.015625f) * (noise - 0.5f)
  directly in ST.2084 PQ space (16x-32x larger than one 10-bit PQ step),
  injecting heavy static tiled grain into skies and gradients.
  - 10bit mode (default): patches constants in-place to 1/1024 (+/-0.5 LSB) & ~0
  - off mode (--dither off): patches both constants in-place to ~0

Fix 2 — HDR Gamma / EOTF Mismatch (932 HDR shaders across 4 shader groups):
  In SDR, color-graded linear LUT outputs and UI textures are encoded with the
  piecewise sRGB curve and decoded by a 2.2-gamma display. In HDR, the engine
  skips the sRGB->2.2 toe on the 3D scene/UI LUTs and uses piecewise sRGB EOTF
  (linear v/12.92 toe + 2.4 power) on HUD/UI and 2.4 on GPU particles, lifting
  near-black shadows 3x-30x too bright.
  - 33  CS HDRColorGradingLUTs (3D scene LUT): pure-Python LLVM 3.7 bitcode
        injection of pow(sRGB_OETF(c), 2.2) before Inverse Reinhard -> PQ
  - 300 PS FireUiPrimitive 3D LUT (portraits/feeds): same LLVM 3.7 injection
  - 597 PS FireUiPrimitive + PS Primitive (UI/HUD/overlays): in-place 4-constant
        patch from piecewise sRGB EOTF to exact pure pow(v, 2.2)
  - 2   PS GPUParticlesRender: in-place constant patch from 2.4 -> 2.2

All shaders are re-signed with pure-Python DXBC modified MD5 (byte-for-byte
identical to Microsoft dxil.dll) and re-compressed with Disrupt LZ4LW (sch=3).
In-place fixes keep exact original entry sizes; grown LUT shaders (~2.5 MB
total) are appended to patch.dat and linked via the native FAT5 v13 overflow
tail table in patch.fat. Full SHA-256 verified backup & exact bit-for-bit
restore are built in.

Requirements:
  - Python 3.8+ (standard library only; zero third-party packages).
  - Single-Player / Campaign use only. Restore vanilla files before playing
    Online mode (BattlEye checks archive integrity).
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

# --- Archive & Backup Constants ---
MAGIC_FAT5 = b"5TAF"
MAGIC_DX12 = b"\x99\x75\xdc\xac"  # 0xacdc7599 little-endian
BACKUP_MAGIC_V2 = b"WDLBAK02"     # Legacy v1.0 dither-only backup
BACKUP_MAGIC_V3 = b"WDLBAK03"     # Unified dither + gamma backup (with FAT5)

# --- PQ Dither Constants (IEEE-754 uint32, 36-bit VBR6 in LLVM 3.7 bitcode) ---
OLD_F1 = 0x3D000000  # 0.03125f  (1/32)
OLD_F2 = 0x3C800000  # 0.015625f (1/64)
F_TINY = 0x02000000  # 2^-123 (~9.4e-38f, normal 36-bit VBR6 float, effectively 0)
F_DITHER_10BIT = 0x3A800000  # 1/1024 (0.0009765625f, +/-0.5 LSB 10-bit PQ)

DITHER_MODES = {
    "10bit": (F_DITHER_10BIT, F_TINY),
    "off":   (F_TINY, F_TINY),
}

# --- HDR Gamma / EOTF Constants (IEEE-754 uint32) ---
F_INVR_10001   = 0x3F800347  # 1.0001f (Ubisoft Inverse Reinhard denominator)
F_LUMA_R       = 0x3E59BE0A  # 0.212639f
F_LUMA_G       = 0x3F37154B  # 0.715169f
F_LUMA_B       = 0x3D93D991  # 0.072192f

# Injected constants for exact pow(sRGB_OETF(c), 2.2) in 3D LUT shaders
F_SRGB_THRESH  = 0x3B4D2E1C  # 0.0031308f
F_SRGB_SLOPE   = 0x414EB852  # 12.92f
F_SRGB_INVG    = 0x3ED55555  # 1/2.4f (0.416666657f)
F_SRGB_SCALE   = 0x3F870A3D  # 1.055f
F_SRGB_NEG_B   = 0xBD6147AE  # -0.055f
F_GAMMA_22     = 0x400CCCCD  # 2.2f
INJ_SRGB22_FLOATS = [
    F_SRGB_THRESH,
    F_SRGB_SLOPE,
    F_SRGB_INVG,
    F_SRGB_SCALE,
    F_SRGB_NEG_B,
    F_GAMMA_22,
]

# UI / HUD piecewise sRGB EOTF constants -> pure pow(v, 2.2) in-place replacements
F_SRGB_EOTF_TH = 0x3D25AEE6  # 0.04045f       (36-bit VBR6) -> 2^-123 (36-bit)
F_SRGB_EOTF_B  = 0x3D6147AE  # 0.055f         (36-bit VBR6) -> 2^-123 (36-bit)
F_SRGB_EOTF_S  = 0x3F72A76F  # 1/1.055f       (36-bit VBR6) -> 1.0f   (36-bit)
F_GAMMA_24     = 0x4019999A  # 2.4f           (42-bit VBR6) -> 2.2f   (42-bit)
F_ONE          = 0x3F800000  # 1.0f           (36-bit VBR6)
F_INV_1292     = 0x3D9E8391  # 1/12.92f       (0.07739938f, present in UI sRGB EOTF)

UI_EOTF_REPL = {
    F_SRGB_EOTF_TH: F_TINY,
    F_SRGB_EOTF_B:  F_TINY,
    F_SRGB_EOTF_S:  F_ONE,
    F_GAMMA_24:     F_GAMMA_22,
}
UI_EOTF_EXPECTED_BLEN = {
    F_SRGB_EOTF_TH: 36,
    F_SRGB_EOTF_B:  36,
    F_SRGB_EOTF_S:  36,
    F_GAMMA_24:     42,
}
PARTICLE_REPL = {F_GAMMA_24: F_GAMMA_22}

CATEGORIES = ("dither", "gamma_cs", "gamma_ps3d", "gamma_ui", "gamma_part")
GAMMA_CATEGORIES = ("gamma_cs", "gamma_ps3d", "gamma_ui", "gamma_part")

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
# Disrupt FAT5 v13 (Main + Overflow Tail Table) & LZ4LW Codec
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


def encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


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


def _compute_dp_table(src: bytes, n: int, vanilla_matches, exhaustive: bool = False):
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

    return M, parent


def _reconstruct_seqs(parent, cutoff: int):
    seqs = []
    cur = cutoff
    while cur > 0:
        a, p, off, ml = parent[cur]
        seqs.append([a, p - a, off, ml])
        cur = a
    seqs.reverse()
    return seqs


def _run_optimal_dp(src: bytes, cutoff: int, vanilla_matches, exhaustive: bool = False):
    INF = 10**9
    M, parent = _compute_dp_table(src, cutoff, vanilla_matches, exhaustive=exhaustive)
    if M[cutoff] >= INF:
        return INF, None
    return M[cutoff], _reconstruct_seqs(parent, cutoff)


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


def compress_lz4lw_appended(src: bytes):
    """
    Compress an arbitrary buffer `src` into a valid SIMD-safe Disrupt LZ4LW (sch=3)
    in-place stream using a single DP pass. Falls back to uncompressed (sch=0)
    only if `src` is incompressible.
    """
    n = len(src)
    if n < 64:
        return src, 0
    max_cutoff = n - 16
    INF = 10**9
    M, parent = _compute_dp_table(src, max_cutoff, [], exhaustive=False)
    min_cutoff = max(16, n - 512)
    for cutoff in range(max_cutoff, min_cutoff - 1, -1):
        if M[cutoff] >= INF:
            continue
        tail_lits = n - cutoff
        seqs_full = _reconstruct_seqs(parent, cutoff) + [[cutoff, tail_lits, 0, 0]]
        body = _encode_sequences(src, seqs_full)
        if len(body) >= n - 20:
            continue
        in_p = n - len(body)
        out_p = 0
        v_needed = None
        for _, llen, _, mlen in seqs_full:
            s_in = _seq_encoded_size(llen, mlen)
            s_out = llen + mlen
            # Maintain >=16-byte gap before AND after every Phase-1 sequence for 16-byte SIMD wildcopies
            if mlen == 0 or (in_p - out_p) < 16 or ((in_p + s_in) - (out_p + s_out)) < 16:
                v_needed = n - out_p
                break
            in_p += s_in
            out_p += s_out
        if v_needed is None or v_needed >= n:
            continue
        raw = encode_varint(v_needed) + body
        dec_rt, info_rt = dec_lz4lw_inplace(raw, n)
        if dec_rt == src and info_rt["p1_min_gap"] >= 16 and info_rt["p1_stop_out"] == n - v_needed:
            return raw, 3
    return src, 0


def parse_fat_bytes(data: bytes, fat_label: str = "patch.fat"):
    """
    Parse Disrupt FAT5 v13 archive table, resolving BOTH main entries and
    28-byte overflow tail entries (u2 == u3 == 0xFFFFFFFF -> tail_idx = u4).
    Returns list of (idx, off, csz, usz, sch, in_tail, tail_idx, nh) sorted by off.
    """
    if data[:4] != MAGIC_FAT5:
        raise RuntimeError(f"Unsupported FAT header in {fat_label}: {data[:4]!r}")
    ver = struct.unpack_from("<I", data, 4)[0]
    if ver != 13:
        raise RuntimeError(f"Unsupported FAT5 version {ver} in {fat_label} (expected 13)")
    count = struct.unpack_from("<I", data, 24)[0]
    tail_off = 28 + count * 20
    if tail_off + 4 > len(data):
        raise RuntimeError(f"Truncated FAT5 table in {fat_label}")
    ntail = struct.unpack_from("<I", data, tail_off)[0]
    tail_base = tail_off + 4
    if tail_base + ntail * 28 > len(data):
        raise RuntimeError(f"Truncated FAT5 overflow tail table in {fat_label}")

    entries = []
    for i in range(count):
        u0, u1, u2, u3, u4 = struct.unpack_from("<5I", data, 28 + i * 20)
        nh = (u1 << 32) | u0
        if u2 == 0xFFFFFFFF and u3 == 0xFFFFFFFF:
            ti = u4
            if ti >= ntail:
                raise RuntimeError(f"Out-of-range FAT5 tail index {ti} >= {ntail} at main idx={i}")
            t_nh, t_csz, t_usz, t_off, t_sch = struct.unpack_from("<QIIQI", data, tail_base + ti * 28)
            if t_nh != nh:
                raise RuntimeError(f"FAT5 main/tail NameHash mismatch at idx={i} tail={ti}")
            entries.append((i, t_off, t_csz, t_usz, t_sch, True, ti, nh))
        else:
            off = (u3 << 2) | (u2 >> 30)
            csz = u2 & 0x3FFFFFFF
            usz = u4 >> 2
            sch = u4 & 3
            if off == 0x3FFFFFFFF:
                continue
            entries.append((i, off, csz, usz, sch, False, -1, nh))
    entries.sort(key=lambda e: e[1])
    return entries


def parse_fat_entries(fat_path: str):
    with open(fat_path, "rb") as f:
        return parse_fat_bytes(f.read(), fat_path)


def build_updated_fat(fat_bytes: bytes, appended_updates) -> bytes:
    """
    Update FAT5 v13 bytes so each entry in `appended_updates` points to its newly
    appended offset/sizes in patch.dat via the native 28-byte overflow tail table.
    `appended_updates`: iterable of (idx, nh, new_csz, new_usz, new_off64, new_sch, was_in_tail, old_tail_idx).
    """
    count = struct.unpack_from("<I", fat_bytes, 24)[0]
    tail_off = 28 + count * 20
    old_ntail = struct.unpack_from("<I", fat_bytes, tail_off)[0]
    tail_base = tail_off + 4
    old_tail_end = tail_base + old_ntail * 28
    trailing = fat_bytes[old_tail_end:]

    main_buf = bytearray(fat_bytes[:tail_off])
    tail_buf = bytearray(fat_bytes[tail_base:old_tail_end])
    ntail = old_ntail

    for idx, nh, new_csz, new_usz, new_off64, new_sch, was_in_tail, old_ti in appended_updates:
        u0, u1 = struct.unpack_from("<II", main_buf, 28 + idx * 20)
        assert ((u1 << 32) | u0) == nh, f"FAT NameHash mismatch at idx={idx}"
        packed_tail = struct.pack("<QIIQI", nh, new_csz, new_usz, new_off64, new_sch)
        if was_in_tail:
            assert 0 <= old_ti < ntail
            tail_buf[old_ti * 28:(old_ti + 1) * 28] = packed_tail
        else:
            new_ti = ntail
            ntail += 1
            tail_buf.extend(packed_tail)
            struct.pack_into("<5I", main_buf, 28 + idx * 20, u0, u1, 0xFFFFFFFF, 0xFFFFFFFF, new_ti)

    new_fat = bytes(main_buf) + struct.pack("<I", ntail) + bytes(tail_buf) + trailing

    # Immediate in-memory round-trip verification of the updated FAT5 structure
    parsed = {e[0]: e for e in parse_fat_bytes(new_fat, "<updated_fat>")}
    for idx, nh, new_csz, new_usz, new_off64, new_sch, _, _ in appended_updates:
        e = parsed[idx]
        assert e[1] == new_off64 and e[2] == new_csz and e[3] == new_usz and e[4] == new_sch and e[7] == nh
    return new_fat


def rebuild_dx12_wrapper(dec: bytes, new_dxbc: bytes) -> bytes:
    """Update the 14-word 0xacdc7599 DX12 shader wrapper header when DXBC grows."""
    w = list(struct.unpack_from("<14I", dec, 0))
    if w[0] != 0xACDC7599 or w[1] != 1 or w[2] != 56:
        raise RuntimeError(f"Unexpected DX12 wrapper header: {w[:4]}")
    old_bs = w[3]
    if 56 + old_bs > len(dec) or w[4] != 56 + old_bs or w[12] + w[13] != len(dec):
        raise RuntimeError(f"Unexpected DX12 wrapper section offsets: {w}")
    delta = len(new_dxbc) - old_bs
    w[3] += delta
    for k in (4, 6, 8, 10, 12):
        w[k] += delta
    return struct.pack("<14I", *w) + new_dxbc + dec[56 + old_bs:]


# =============================================================================
# LLVM 3.7 DXIL Bitcode Parser, In-Place Patcher & Pure-Python IR Injector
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


class _BitWriter:
    def __init__(self):
        self.buf = bytearray()
        self.cur = 0
        self.nbits = 0

    def write(self, val: int, width: int) -> None:
        v = val & ((1 << width) - 1)
        self.cur |= v << self.nbits
        self.nbits += width
        while self.nbits >= 8:
            self.buf.append(self.cur & 0xFF)
            self.cur >>= 8
            self.nbits -= 8

    def write_vbr(self, val: int, width: int) -> None:
        assert val >= 0
        mask = (1 << (width - 1)) - 1
        high = 1 << (width - 1)
        while True:
            chunk = val & mask
            val >>= (width - 1)
            if val:
                self.write(chunk | high, width)
            else:
                self.write(chunk, width)
                break

    def align32(self) -> None:
        rem = (len(self.buf) * 8 + self.nbits) & 31
        if rem:
            self.write(0, 32 - rem)

    def finish(self) -> bytes:
        assert self.nbits == 0
        return bytes(self.buf)


def _write_unabbrev(bw: _BitWriter, aw: int, code: int, ops) -> None:
    bw.write(3, aw)
    bw.write_vbr(code, 6)
    bw.write_vbr(len(ops), 6)
    for o in ops:
        bw.write_vbr(o, 6)


def _decode_svbr(u: int) -> int:
    return (u >> 1) if (u & 1) == 0 else -(u >> 1)


def _encode_svbr(v: int) -> int:
    return (v << 1) if v >= 0 else ((-v) << 1) | 1


def _decode_char6(c: int) -> str:
    if 0 <= c <= 25:
        return chr(ord("a") + c)
    if 26 <= c <= 51:
        return chr(ord("A") + c - 26)
    if 52 <= c <= 61:
        return chr(ord("0") + c - 52)
    if c == 62:
        return "."
    if c == 63:
        return "_"
    return "?"


def _read_abbrev_op(br: _BitReader, op_type: int, op_arg):
    if op_type == 1:
        return br.read(op_arg)
    if op_type == 2:
        return br.read_vbr(op_arg)
    if op_type == 3:
        arr_len = br.read_vbr(6)
        return [_read_abbrev_op(br, *op_arg) for _ in range(arr_len)]
    if op_type == 4:
        return br.read(6)
    if op_type == 5:
        blen = br.read_vbr(6)
        br.align32()
        br.bitpos += blen * 8
        br.align32()
        return blen
    return op_arg


def _define_abbrev(br: _BitReader, target_list) -> None:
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


def get_dxbc_stage(dxbc: bytes) -> str:
    if dxbc[:4] != b"DXBC":
        return "?"
    chunk_count = struct.unpack_from("<I", dxbc, 28)[0]
    for i in range(chunk_count):
        off = struct.unpack_from("<I", dxbc, 32 + 4 * i)[0]
        if dxbc[off:off + 4] in (b"DXIL", b"ILDB"):
            prog_type = (struct.unpack_from("<I", dxbc, off + 8)[0] >> 16) & 0xFFFF
            return {0: "PS", 1: "VS", 2: "GS", 3: "HS", 4: "DS", 5: "CS"}.get(prog_type, "?")
    return "?"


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
                _define_abbrev(br, abbrevs_by_block.setdefault(blockinfo_target, []))
            else:
                _define_abbrev(br, cur_abbrevs)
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
                v = _read_abbrev_op(br, ot, oa)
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


def encode_vbr6_exact(val: int, bitlen: int) -> int:
    """Encode `val` into an exact `bitlen`-bit VBR6 sequence (multiple of 6 bits)."""
    bits, natural_len = encode_vbr6(val)
    if natural_len > bitlen or (bitlen % 6) != 0:
        raise ValueError(f"Value 0x{val:08x} needs {natural_len} VBR6 bits, cannot fit in {bitlen}")
    if natural_len == bitlen:
        return bits
    nchunks = bitlen // 6
    out = 0
    for k in range(nchunks):
        ch = (val >> (5 * k)) & 0x1F
        if k < nchunks - 1:
            ch |= 0x20
        out |= ch << (6 * k)
    return out


def patch_bits_inplace(buf: bytearray, bitpos: int, bitlen: int, new_bits: int) -> None:
    byte_idx = bitpos >> 3
    bit_off = bitpos & 7
    need_bytes = (bit_off + bitlen + 7) >> 3
    cur = int.from_bytes(buf[byte_idx:byte_idx + need_bytes], "little")
    mask = ((1 << bitlen) - 1) << bit_off
    cur = (cur & ~mask) | ((new_bits << bit_off) & mask)
    buf[byte_idx:byte_idx + need_bytes] = cur.to_bytes(need_bytes, "little")


def inject_srgb_to_22_in_dxbc(dxbc: bytes):
    """
    Pure-Python LLVM 3.7 DXIL bitcode transform:
    Injects `c = pow(sRGB_OETF(c), 2.2)` for each RGB channel directly before
    Ubisoft's Inverse Reinhard luma Dot3 -> (1.0001 - c) stage.
    Returns (new_dxbc_bytes, info_str) or (None, error_reason).
    """
    bc, _ = extract_dxil_bitcode(dxbc)
    if bc is None or bc[:4] != b"BC\xc0\xde":
        return None, "no_bc"

    br = _BitReader(bc, 32)
    abbrevs_by_block = {}
    stack = []
    cur_block = None
    cur_aw = 2
    cur_abbrevs = []

    types = []
    void_ty_id = None
    float_ty_id = None
    i32_ty_id = None
    func_type_ids = []
    mod_consts = []
    symtab = {}

    mod_len_word_bit = None
    func_enter_bit = None
    func_end_bit = None
    func_aw = None

    func_consts = []
    func_insts = []
    in_func = False
    func_count_seen = 0
    extra_subblocks_in_func = []

    while br.bitpos < br.nbits:
        rec_start = br.bitpos
        aid = br.read(cur_aw)
        if aid == 0:
            br.align32()
            if cur_block == 12:
                func_end_bit = br.bitpos
                in_func = False
            if not stack:
                break
            cur_block, cur_aw, cur_abbrevs = stack.pop()
        elif aid == 1:
            bid = br.read_vbr(8)
            naw = br.read_vbr(4)
            br.align32()
            len_bit = br.bitpos
            _ = br.read(32)
            if bid == 8:
                mod_len_word_bit = len_bit
            elif bid == 12:
                func_count_seen += 1
                if func_count_seen > 1:
                    return None, "multi_func"
                func_enter_bit = rec_start
                func_aw = naw
                in_func = True
            elif in_func and bid != 11:
                extra_subblocks_in_func.append(bid)
            stack.append((cur_block, cur_aw, cur_abbrevs))
            cur_block, cur_aw = bid, naw
            cur_abbrevs = list(abbrevs_by_block.get(bid, []))
            if bid == 0:
                bt = None
                while True:
                    sub = br.read(cur_aw)
                    if sub == 0:
                        br.align32()
                        cur_block, cur_aw, cur_abbrevs = stack.pop()
                        break
                    elif sub == 2:
                        _define_abbrev(br, abbrevs_by_block.setdefault(bt, []))
                    elif sub == 3:
                        c = br.read_vbr(6)
                        no = br.read_vbr(6)
                        os_ = [br.read_vbr(6) for _ in range(no)]
                        if c == 1 and os_:
                            bt = os_[0]
        elif aid == 2:
            _define_abbrev(br, cur_abbrevs)
        else:
            if aid == 3:
                code = br.read_vbr(6)
                no = br.read_vbr(6)
                ops = [br.read_vbr(6) for _ in range(no)]
            else:
                vals = [_read_abbrev_op(br, ot, oa) for ot, oa in cur_abbrevs[aid - 4]]
                code, ops = vals[0], vals[1:]

            if cur_block == 17:
                # TYPE_BLOCK: NUMENTRY (1) and STRUCT_NAME (19) do NOT allocate a type ID
                if code not in (1, 19):
                    tid = len(types)
                    types.append((code, ops))
                    if code == 2:
                        void_ty_id = tid
                    elif code == 3:
                        float_ty_id = tid
                    elif code == 7 and ops and ops[0] == 32:
                        i32_ty_id = tid
            elif cur_block == 8:
                if code in (7, 9):  # GLOBALVAR / ALIAS
                    func_type_ids.append(None)
                elif code == 8:  # FUNCTION
                    func_type_ids.append(ops[0])
            elif cur_block == 11 and not in_func:
                mod_consts.append((code, ops))
            elif cur_block == 14 and not in_func:
                if code == 1 and len(ops) >= 2:
                    vid = ops[0]
                    name_arr = ops[1] if isinstance(ops[1], list) else ops[1:]
                    if aid != 3:
                        s = "".join(_decode_char6(c) for c in name_arr)
                    else:
                        s = "".join(chr(c) for c in name_arr)
                    symtab[s] = vid
            elif cur_block == 11 and in_func:
                func_consts.append((code, ops))
            elif cur_block == 12 and in_func:
                func_insts.append((code, ops))

    if extra_subblocks_in_func:
        return None, f"extra_subblocks:{extra_subblocks_in_func}"
    if func_enter_bit is None or func_end_bit is None or float_ty_id is None:
        return None, "missing_func_or_float_ty"
    if len(bc) * 8 - func_end_bit > 64:
        return None, f"trailing_after_func:{len(bc) * 8 - func_end_bit}bits"

    void_fn_vids = set()
    for fvid, ftid in enumerate(func_type_ids):
        if ftid is not None and ftid < len(types):
            tc, tops = types[ftid]
            if tc == 21 and len(tops) >= 2:
                retty = tops[1][0] if isinstance(tops[1], list) else tops[1]
                if retty == void_ty_id:
                    void_fn_vids.add(fvid)
            elif tc == 9 and len(tops) >= 3:
                retty = tops[2][0] if isinstance(tops[2], list) else tops[2]
                if retty == void_ty_id:
                    void_fn_vids.add(fvid)

    unary_fn_vid = symtab.get("dx.op.unary.f32")
    dot3_fn_vid = symtab.get("dx.op.dot3.f32")
    if unary_fn_vid is None or dot3_fn_vid is None:
        return None, "missing_dxop_syms"

    vid = len(func_type_ids)
    int_const_val = {}
    float_const_val = {}
    cur_ty = None
    for code, ops in mod_consts:
        if code == 1:
            cur_ty = ops[0]
        else:
            if code == 4 and cur_ty == i32_ty_id:
                int_const_val[vid] = _decode_svbr(ops[0])
            elif code == 6 and cur_ty == float_ty_id:
                float_const_val[vid] = ops[0]
            vid += 1
    cur_ty = None
    for code, ops in func_consts:
        if code == 1:
            cur_ty = ops[0]
        else:
            if code == 4 and cur_ty == i32_ty_id:
                int_const_val[vid] = _decode_svbr(ops[0])
            elif code == 6 and cur_ty == float_ty_id:
                float_const_val[vid] = ops[0]
            vid += 1
    first_inst_vid = vid

    log_op_vid = next((v for v, val in int_const_val.items() if val == 23), None)
    exp_op_vid = next((v for v, val in int_const_val.items() if val == 21), None)
    if log_op_vid is None or exp_op_vid is None:
        return None, f"missing_i32_ops:{log_op_vid},{exp_op_vid}"

    fvals = set(float_const_val.values())
    if F_GAMMA_22 in fvals and F_SRGB_SLOPE in fvals and F_SRGB_THRESH in fvals:
        return None, "already_patched"

    SUPPORTED_CODES = {1, 2, 3, 10, 11, 12, 15, 16, 26, 28, 29, 34}
    inst_vids = []
    cur_vid = first_inst_vid
    unary_fnty_id = None
    for code, ops in func_insts:
        if code not in SUPPORTED_CODES:
            return None, f"unsupported_opcode:{code}"
        produces = True
        if code in (1, 10, 11, 12, 15):
            produces = False
        elif code == 34:
            has_fnty = bool(ops[1] & (1 << 15))
            fn_pos = 3 if has_fnty else 2
            fn_vid = cur_vid - ops[fn_pos]
            if fn_vid in void_fn_vids:
                produces = False
            if fn_vid == unary_fn_vid and has_fnty:
                unary_fnty_id = ops[2]
        inst_vids.append((cur_vid, produces))
        if produces:
            cur_vid += 1

    if unary_fnty_id is None:
        return None, "no_unary_fnty"

    # Anchor: `dot3(satR, satG, satB, 0.212639, 0.715169, 0.072192)` right before `1.0001 - x`
    target_dot3_idx = None
    sat_vids = None
    for idx_i, (code, ops) in enumerate(func_insts):
        if code != 34:
            continue
        ivid, _ = inst_vids[idx_i]
        has_fnty = bool(ops[1] & (1 << 15))
        fn_pos = 3 if has_fnty else 2
        if ivid - ops[fn_pos] != dot3_fn_vid:
            continue
        args = [ivid - o for o in ops[fn_pos + 1:]]
        if len(args) != 7:
            continue
        if (
            float_const_val.get(args[4]) == F_LUMA_R
            and float_const_val.get(args[5]) == F_LUMA_G
            and float_const_val.get(args[6]) == F_LUMA_B
        ):
            has_invr_next = False
            for j in range(idx_i + 1, min(len(func_insts), idx_i + 10)):
                cj, oj = func_insts[j]
                jvid, _ = inst_vids[j]
                if cj == 2 and float_const_val.get(jvid - oj[0]) == F_INVR_10001:
                    has_invr_next = True
                    break
            if has_invr_next:
                target_dot3_idx = idx_i
                sat_vids = (args[1], args[2], args[3])
                break

    if target_dot3_idx is None:
        return None, "no_invr_dot3_found"

    insert_before_idx = target_dot3_idx
    insert_vid = inst_vids[insert_before_idx][0]
    if not all(sv < insert_vid for sv in sat_vids):
        return None, "sat_vids_not_before_dot3"

    K_const = len(INJ_SRGB22_FLOATS)
    new_const_vids = {fv: first_inst_vid + k for k, fv in enumerate(INJ_SRGB22_FLOATS)}
    need_settype_float = cur_ty != float_ty_id

    N_ins = 33
    base_ins_vid = insert_vid + K_const
    ins_records = []
    out_vids = []
    v_cursor = base_ins_vid
    for old_sv in sat_vids:
        x_v = old_sv + K_const
        # 1. le = fcmp fast ole x, 0.0031308
        v_le = v_cursor; v_cursor += 1
        ins_records.append((v_le, 28, [v_le - x_v, v_le - new_const_vids[F_SRGB_THRESH], 5, 31]))
        # 2. lin = fmul fast x, 12.92
        v_lin = v_cursor; v_cursor += 1
        ins_records.append((v_lin, 2, [v_lin - x_v, v_lin - new_const_vids[F_SRGB_SLOPE], 2, 31]))
        # 3. lg = call unary(23 [Log], x)
        v_lg = v_cursor; v_cursor += 1
        ins_records.append((v_lg, 34, [0, 32768, unary_fnty_id, v_lg - unary_fn_vid, v_lg - log_op_vid, v_lg - x_v]))
        # 4. lgp = fmul fast lg, 1/2.4
        v_lgp = v_cursor; v_cursor += 1
        ins_records.append((v_lgp, 2, [v_lgp - v_lg, v_lgp - new_const_vids[F_SRGB_INVG], 2, 31]))
        # 5. pw = call unary(21 [Exp], lgp)
        v_pw = v_cursor; v_cursor += 1
        ins_records.append((v_pw, 34, [0, 32768, unary_fnty_id, v_pw - unary_fn_vid, v_pw - exp_op_vid, v_pw - v_lgp]))
        # 6. hi1 = fmul fast pw, 1.055
        v_hi1 = v_cursor; v_cursor += 1
        ins_records.append((v_hi1, 2, [v_hi1 - v_pw, v_hi1 - new_const_vids[F_SRGB_SCALE], 2, 31]))
        # 7. hi = fadd fast hi1, -0.055
        v_hi = v_cursor; v_cursor += 1
        ins_records.append((v_hi, 2, [v_hi - v_hi1, v_hi - new_const_vids[F_SRGB_NEG_B], 0, 31]))
        # 8. srgb = select le, lin, hi
        v_srgb = v_cursor; v_cursor += 1
        ins_records.append((v_srgb, 29, [v_srgb - v_lin, v_srgb - v_hi, v_srgb - v_le]))
        # 9. lg2 = call unary(23 [Log], srgb)
        v_lg2 = v_cursor; v_cursor += 1
        ins_records.append((v_lg2, 34, [0, 32768, unary_fnty_id, v_lg2 - unary_fn_vid, v_lg2 - log_op_vid, v_lg2 - v_srgb]))
        # 10. lg2p = fmul fast lg2, 2.2
        v_lg2p = v_cursor; v_cursor += 1
        ins_records.append((v_lg2p, 2, [v_lg2p - v_lg2, v_lg2p - new_const_vids[F_GAMMA_22], 2, 31]))
        # 11. out = call unary(21 [Exp], lg2p)
        v_out = v_cursor; v_cursor += 1
        ins_records.append((v_out, 34, [0, 32768, unary_fnty_id, v_out - unary_fn_vid, v_out - exp_op_vid, v_out - v_lg2p]))
        out_vids.append(v_out)

    assert v_cursor == base_ins_vid + N_ins
    sat_remap = {sat_vids[0]: out_vids[0], sat_vids[1]: out_vids[1], sat_vids[2]: out_vids[2]}

    def map_old_vid(old_v: int, is_after_insert: bool) -> int:
        if old_v < first_inst_vid:
            return old_v
        if is_after_insert and old_v in sat_remap:
            return sat_remap[old_v]
        if old_v < insert_vid:
            return old_v + K_const
        return old_v + K_const + N_ins

    def remap_inst(old_cur_vid: int, new_cur_vid: int, code: int, ops, is_after: bool):
        def r(rel_op: int) -> int:
            old_t = old_cur_vid - rel_op
            new_t = map_old_vid(old_t, is_after)
            res = new_cur_vid - new_t
            assert res > 0, f"non-positive rel vid: code={code} old={old_cur_vid}->{old_t} new={new_cur_vid}->{new_t}"
            return res

        if code == 2:
            return [r(ops[0]), r(ops[1])] + ops[2:]
        if code == 3:
            return [r(ops[0]), ops[1], ops[2]]
        if code == 10:
            return [r(ops[0])] if ops else []
        if code == 11:
            return ops if len(ops) == 1 else [ops[0], ops[1], r(ops[2])]
        if code == 12:
            res = [ops[0], r(ops[1]), ops[2]]
            for k in range(3, len(ops), 2):
                res.append(ops[k])
                res.append(ops[k + 1])
            return res
        if code == 15:
            return []
        if code == 16:
            res = [ops[0]]
            for k in range(1, len(ops), 2):
                old_t = old_cur_vid - _decode_svbr(ops[k])
                new_t = map_old_vid(old_t, is_after)
                res.append(_encode_svbr(new_cur_vid - new_t))
                res.append(ops[k + 1])
            return res
        if code == 26:
            return [r(ops[0])] + ops[1:]
        if code == 28:
            return [r(ops[0]), r(ops[1])] + ops[2:]
        if code == 29:
            return [r(ops[0]), r(ops[1]), r(ops[2])]
        if code == 34:
            has_fnty = bool(ops[1] & (1 << 15))
            fn_pos = 3 if has_fnty else 2
            return list(ops[:fn_pos]) + [r(o) for o in ops[fn_pos:]]
        raise RuntimeError(f"Unhandled LLVM opcode {code}")

    # Copy exact module bitcode prefix up to FUNCTION_BLOCK start
    bw = _BitWriter()
    full_bytes = func_enter_bit >> 3
    rem_bits = func_enter_bit & 7
    bw.buf.extend(bc[:full_bytes])
    if rem_bits:
        bw.write(bc[full_bytes] & ((1 << rem_bits) - 1), rem_bits)

    mod_aw = 3
    bw.write(1, mod_aw)
    bw.write_vbr(12, 8)
    bw.write_vbr(func_aw, 4)
    bw.align32()
    new_func_len_byte_off = len(bw.buf)
    bw.write(0, 32)
    func_body_start_byte = len(bw.buf)

    assert func_insts[0][0] == 1
    _write_unabbrev(bw, func_aw, 1, func_insts[0][1])

    # Function-local CONSTANTS_BLOCK with 6 appended float constants
    bw.write(1, func_aw)
    bw.write_vbr(11, 8)
    bw.write_vbr(4, 4)
    bw.align32()
    const_len_byte_off = len(bw.buf)
    bw.write(0, 32)
    const_body_start_byte = len(bw.buf)
    for c, ops in func_consts:
        _write_unabbrev(bw, 4, c, ops)
    if need_settype_float:
        _write_unabbrev(bw, 4, 1, [float_ty_id])
    for fv in INJ_SRGB22_FLOATS:
        _write_unabbrev(bw, 4, 6, [fv])
    bw.write(0, 4)
    bw.align32()
    struct.pack_into("<I", bw.buf, const_len_byte_off, (len(bw.buf) - const_body_start_byte) // 4)

    for idx_i in range(1, len(func_insts)):
        if idx_i == insert_before_idx:
            for _, ic, iops in ins_records:
                _write_unabbrev(bw, func_aw, ic, iops)
        code, ops = func_insts[idx_i]
        old_ivid, _ = inst_vids[idx_i]
        is_after = idx_i >= insert_before_idx
        new_ivid = old_ivid + K_const + (N_ins if is_after else 0)
        new_ops = remap_inst(old_ivid, new_ivid, code, ops, is_after)
        _write_unabbrev(bw, func_aw, code, new_ops)

    bw.write(0, func_aw)
    bw.align32()
    struct.pack_into("<I", bw.buf, new_func_len_byte_off, (len(bw.buf) - func_body_start_byte) // 4)

    bw.write(0, mod_aw)
    bw.align32()
    new_bc = bytearray(bw.finish())

    assert (mod_len_word_bit & 31) == 0
    mod_len_byte_off = mod_len_word_bit >> 3
    struct.pack_into("<I", new_bc, mod_len_byte_off, (len(new_bc) - (mod_len_byte_off + 4)) // 4)
    new_bc_bytes = bytes(new_bc)

    # Rebuild DXBC container with updated DXIL chunk + container signature
    cc = struct.unpack_from("<I", dxbc, 28)[0]
    offs = [struct.unpack_from("<I", dxbc, 32 + 4 * i)[0] for i in range(cc)]
    chunks = []
    for off in offs:
        tag = dxbc[off:off + 4]
        sz = struct.unpack_from("<I", dxbc, off + 4)[0]
        body = dxbc[off + 8:off + 8 + sz]
        if tag in (b"DXIL", b"ILDB"):
            ver, _, dmagic, dver, bcoff, _ = struct.unpack_from("<6I", body, 0)
            assert bcoff == 16
            new_body_len = 24 + len(new_bc_bytes)
            assert new_body_len % 4 == 0
            new_hdr = struct.pack("<6I", ver, new_body_len // 4, dmagic, dver, 16, len(new_bc_bytes))
            body = new_hdr + new_bc_bytes
        chunks.append((tag, body))

    hdr_sz = 32 + 4 * len(chunks)
    new_offs = []
    cur = hdr_sz
    for _, body in chunks:
        new_offs.append(cur)
        cur += 8 + len(body)
    out = bytearray(cur)
    out[0:4] = b"DXBC"
    struct.pack_into("<III", out, 20, 1, cur, len(chunks))
    for i, o in enumerate(new_offs):
        struct.pack_into("<I", out, 32 + 4 * i, o)
    for (tag, body), o in zip(chunks, new_offs):
        out[o:o + 4] = tag
        struct.pack_into("<I", out, o + 4, len(body))
        out[o + 8:o + 8 + len(body)] = body
    sign_dxbc_inplace(out)
    return bytes(out), f"ok delta_dxbc=+{len(out) - len(dxbc)}B"


# =============================================================================
# Archive Scanning & Parallel Patch / Verify Workers
# =============================================================================

def _classify_shader(dec: bytes, dxbc: bytes, recs):
    """
    Classify a DX12 shader into (category, state) where state is 'unpatched' or 'patched',
    or return (None, None) if not a target shader.
    """
    fvals = {r[0] for r in recs}

    # 1. HDRLighting_Apply PQ dither shaders
    if b"GlobalNoiseSampler2D" in dec:
        r1 = [r for r in recs if r[0] == OLD_F1]
        r2 = [r for r in recs if r[0] == OLD_F2]
        if len(r1) == 1 and len(r2) == 1 and r1[0][2] == 36 and r2[0][2] == 36:
            return "dither", "unpatched"
        if OLD_F1 not in fvals and OLD_F2 not in fvals and F_TINY in fvals:
            cnt_tiny = sum(1 for r in recs if r[0] == F_TINY)
            if F_DITHER_10BIT in fvals or cnt_tiny >= 2:
                return "dither", "patched"

    if b"HDROutput" not in dec:
        return None, None

    stage = get_dxbc_stage(dxbc)

    # 2. CS HDRColorGradingLUTs (3D Scene LUT: 33 active HDR LUT builders)
    if stage == "CS" and b"HDRColorGradingLUTs" in dec and F_INVR_10001 in fvals:
        if F_SRGB_SLOPE not in fvals:
            return "gamma_cs", "unpatched"
        if F_SRGB_SLOPE in fvals and F_SRGB_THRESH in fvals and F_GAMMA_22 in fvals:
            return "gamma_cs", "patched"
        return None, None

    # 3. PS FireUiPrimitive 3D LUT (300 shaders: portraits, CCTV/drone feeds, menu previews)
    if stage == "PS" and b"FireUiPrimitive" in dec and F_INVR_10001 in fvals and F_INV_1292 not in fvals:
        if F_SRGB_SLOPE not in fvals and F_SRGB_EOTF_TH not in fvals:
            return "gamma_ps3d", "unpatched"
        if F_SRGB_SLOPE in fvals and F_SRGB_THRESH in fvals and F_GAMMA_22 in fvals:
            return "gamma_ps3d", "patched"
        return None, None

    # 4. PS FireUiPrimitive + PS Primitive UI / HUD / Overlays (597 shaders: sRGB EOTF -> pure 2.2)
    if stage == "PS" and F_INV_1292 in fvals:
        ok_unpatched = True
        for fv, exp_blen in UI_EOTF_EXPECTED_BLEN.items():
            matches = [r for r in recs if r[0] == fv]
            if len(matches) != 1 or matches[0][2] != exp_blen:
                ok_unpatched = False
                break
        if ok_unpatched:
            return "gamma_ui", "unpatched"
        if (
            F_SRGB_EOTF_TH not in fvals
            and F_SRGB_EOTF_B not in fvals
            and F_GAMMA_24 not in fvals
            and F_GAMMA_22 in fvals
            and sum(1 for r in recs if r[0] == F_TINY) >= 2
        ):
            return "gamma_ui", "patched"
        return None, None

    # 5. PS GPUParticlesRender (2 shaders: 2.4 -> 2.2)
    if stage == "PS" and b"GPUParticlesRender" in dec and F_SRGB_SLOPE in fvals:
        r24 = [r for r in recs if r[0] == F_GAMMA_24]
        if len(r24) == 1 and r24[0][2] == 42:
            return "gamma_part", "unpatched"
        if F_GAMMA_24 not in fvals and F_GAMMA_22 in fvals:
            return "gamma_part", "patched"

    return None, None


def _worker_scan_chunk(args):
    dat_path, dat_sz, chunk = args
    unpatched = {c: [] for c in CATEGORIES}
    patched = {c: [] for c in CATEGORIES}
    dx12_count = 0
    with open(dat_path, "rb") as f:
        for entry in chunk:
            idx, off, csz, usz, sch, in_tail, tail_idx, nh = entry
            if csz < 64 or usz < 64 or off + csz > dat_sz or sch not in (0, 3):
                continue
            f.seek(off)
            if not is_likely_dx12(f.read(24), sch):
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
            if b"GlobalNoiseSampler2D" not in dec and b"HDROutput" not in dec:
                continue
            bo, bs = struct.unpack_from("<II", dec, 8)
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
            cat, state = _classify_shader(dec, dxbc, recs)
            if cat is not None:
                if state == "unpatched":
                    unpatched[cat].append(entry)
                else:
                    patched[cat].append(entry)
    return dx12_count, unpatched, patched


def scan_archive(data_dir: str, archive_name: str, workers: int):
    fat_path = os.path.join(data_dir, f"{archive_name}.fat")
    dat_path = os.path.join(data_dir, f"{archive_name}.dat")
    entries = parse_fat_entries(fat_path)
    dat_sz = os.path.getsize(dat_path)
    chunk_sz = max(1, (len(entries) + workers - 1) // workers)
    tasks = [(dat_path, dat_sz, entries[k:k + chunk_sz]) for k in range(0, len(entries), chunk_sz)]
    dx12_tot = 0
    unpatched = {c: [] for c in CATEGORIES}
    patched = {c: [] for c in CATEGORIES}
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for dc, u, p in ex.map(_worker_scan_chunk, tasks):
            dx12_tot += dc
            for c in CATEGORIES:
                unpatched[c].extend(u[c])
                patched[c].extend(p[c])
    for c in CATEGORIES:
        unpatched[c].sort(key=lambda e: e[1])
        patched[c].sort(key=lambda e: e[1])
    return dx12_tot, unpatched, patched


def _patch_inplace_constants(dxbc: bytes, repl_map: dict, expected_blens: dict) -> bytes:
    bc, bc_start = extract_dxil_bitcode(dxbc)
    if bc is None:
        raise RuntimeError("Missing DXIL bitcode chunk")
    recs = find_float_records(bc)
    bc_mut = bytearray(bc)
    for fv, new_fv in repl_map.items():
        matches = [r for r in recs if r[0] == fv]
        exp_blen = expected_blens[fv]
        if len(matches) != 1 or matches[0][2] != exp_blen:
            raise RuntimeError(f"Unexpected constant 0x{fv:08x} layout: {matches}")
        new_bits = encode_vbr6_exact(new_fv, exp_blen)
        patch_bits_inplace(bc_mut, matches[0][1], exp_blen, new_bits)
    dxbc_mut = bytearray(dxbc)
    dxbc_mut[bc_start:bc_start + len(bc_mut)] = bc_mut
    return sign_dxbc_inplace(dxbc_mut)


def _worker_patch_chunk(args):
    dat_path, items, dither_pair, sdk_paths = args
    validator = OptionalDxilValidator(*sdk_paths) if sdk_paths else None
    results = []
    with open(dat_path, "rb") as f:
        for cat, entry in items:
            idx, off, csz, usz, sch, in_tail, tail_idx, nh = entry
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

            bo, bs = struct.unpack_from("<II", dec, 8)
            dxbc = dec[bo:bo + bs]
            if compute_dxbc_hash(dxbc) != dxbc[4:20]:
                raise RuntimeError(f"Vanilla DXBC hash verification failed at idx={idx}")

            if cat == "dither":
                new_f1, new_f2 = dither_pair
                signed_dxbc = _patch_inplace_constants(
                    dxbc,
                    {OLD_F1: new_f1, OLD_F2: new_f2},
                    {OLD_F1: 36, OLD_F2: 36},
                )
                grows = False
            elif cat == "gamma_ui":
                signed_dxbc = _patch_inplace_constants(dxbc, UI_EOTF_REPL, UI_EOTF_EXPECTED_BLEN)
                grows = False
            elif cat == "gamma_part":
                signed_dxbc = _patch_inplace_constants(dxbc, PARTICLE_REPL, {F_GAMMA_24: 42})
                grows = False
            elif cat in ("gamma_cs", "gamma_ps3d"):
                signed_dxbc, msg = inject_srgb_to_22_in_dxbc(dxbc)
                if signed_dxbc is None:
                    raise RuntimeError(f"LLVM 3.7 bitcode gamma injection failed at idx={idx} ({cat}): {msg}")
                grows = True
            else:
                raise RuntimeError(f"Unknown patch category: {cat}")

            if validator is not None:
                st = validator.validate_readonly(signed_dxbc)
                if st != 0:
                    raise RuntimeError(f"dxil.dll validation failed at idx={idx} ({cat}): 0x{st & 0xFFFFFFFF:08x}")

            if not grows:
                dec_patched = dec[:bo] + signed_dxbc + dec[bo + bs:]
                assert len(dec_patched) == usz
                inplace_raw = None
                if sch == 0:
                    inplace_raw = dec_patched + raw[usz:]
                else:
                    mod_positions = {k for k in range(usz) if dec[k] != dec_patched[k]}
                    p2_overlap = any(
                        any(ms <= mp < me for mp in mod_positions)
                        for ms, me in info["p2_match_ranges"]
                    )
                    if not p2_overlap:
                        vlen = info["varint_len"]
                        p1o = info["p1_stop_out"]
                        p1i = info["p1_stop_in"]
                        vm = extract_vanilla_p1_matches(raw, vlen, p1i)
                        new_prefix, _ = compress_prefix_exact_size(dec_patched, p1o, p1i - vlen, vm)
                        if new_prefix is not None:
                            cand = raw[:vlen] + new_prefix + raw[p1i:]
                            if len(cand) == csz:
                                rt_dec, rt_info = dec_lz4lw_inplace(cand, usz)
                                if rt_dec == dec_patched and rt_info["p1_stop_out"] == p1o and rt_info["p1_min_gap"] >= 16:
                                    inplace_raw = cand
                if inplace_raw is not None:
                    results.append((
                        "inplace", cat, idx, off, csz, usz, sch, in_tail, tail_idx, nh,
                        hashlib.sha256(raw).digest(),
                        hashlib.sha256(inplace_raw).digest(),
                        raw, inplace_raw,
                    ))
                else:
                    # Seamless fallback to append if an in-place shader cannot fit in old_csz
                    app_raw, app_sch = compress_lz4lw_appended(dec_patched)
                    results.append((
                        "append", cat, idx, off, len(app_raw), usz, app_sch, in_tail, tail_idx, nh,
                        hashlib.sha256(raw).digest(),
                        hashlib.sha256(app_raw).digest(),
                        b"", app_raw,
                    ))
            else:
                dec_patched = rebuild_dx12_wrapper(dec, signed_dxbc)
                new_usz = len(dec_patched)
                app_raw, app_sch = compress_lz4lw_appended(dec_patched)
                results.append((
                    "append", cat, idx, off, len(app_raw), new_usz, app_sch, in_tail, tail_idx, nh,
                    hashlib.sha256(raw).digest(),
                    hashlib.sha256(app_raw).digest(),
                    b"", app_raw,
                ))
    return results


def _worker_verify_disk_chunk(args):
    dat_path, chunk, dither_pair, sdk_paths = args
    validator = OptionalDxilValidator(*sdk_paths) if sdk_paths else None
    ok = 0
    with open(dat_path, "rb") as f:
        for cat, idx, off, csz, usz, sch, pat_h in chunk:
            f.seek(off)
            raw = f.read(csz)
            if hashlib.sha256(raw).digest() != pat_h:
                raise RuntimeError(f"Disk SHA-256 mismatch at idx={idx} ({cat})")
            if sch == 0:
                dec = raw[:usz]
            else:
                dec, info = dec_lz4lw_inplace(raw, usz)
                if dec is None or info["p1_stop_out"] != usz - info["v"] or info["p1_min_gap"] < 16:
                    raise RuntimeError(f"Disk LZ4LW decode check failed at idx={idx} ({cat})")
            bo, bs = struct.unpack_from("<II", dec, 8)
            dxbc = dec[bo:bo + bs]
            if compute_dxbc_hash(dxbc) != dxbc[4:20]:
                raise RuntimeError(f"Disk DXBC hash check failed at idx={idx} ({cat})")
            if validator is not None:
                st = validator.validate_readonly(dxbc)
                if st != 0:
                    raise RuntimeError(f"Disk dxil.dll validation failed at idx={idx} ({cat}): 0x{st & 0xFFFFFFFF:08x}")
            bc, _ = extract_dxil_bitcode(dxbc)
            recs = find_float_records(bc)
            fvals = {r[0] for r in recs}
            if cat == "dither":
                ef1, ef2 = dither_pair
                if OLD_F1 in fvals or OLD_F2 in fvals or ef1 not in fvals or ef2 not in fvals:
                    raise RuntimeError(f"Disk dither constants mismatch at idx={idx}")
            elif cat in ("gamma_cs", "gamma_ps3d"):
                if not all(fv in fvals for fv in INJ_SRGB22_FLOATS):
                    raise RuntimeError(f"Disk injected gamma constants missing at idx={idx} ({cat})")
            elif cat == "gamma_ui":
                if F_SRGB_EOTF_TH in fvals or F_SRGB_EOTF_B in fvals or F_GAMMA_24 in fvals or F_GAMMA_22 not in fvals:
                    raise RuntimeError(f"Disk UI gamma constants mismatch at idx={idx}")
            elif cat == "gamma_part":
                if F_GAMMA_24 in fvals or F_GAMMA_22 not in fvals:
                    raise RuntimeError(f"Disk particle gamma constant mismatch at idx={idx}")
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


def _fmt_cat_status(unp: int, pat: int) -> str:
    if unp == 0 and pat > 0:
        return f"PATCHED ({pat})"
    if unp > 0 and pat == 0:
        return f"VANILLA ({unp} unpatched)"
    if unp > 0 and pat > 0:
        return f"PARTIAL ({pat} patched, {unp} unpatched)"
    return "none found"


def cmd_status(game_dir: str, workers: int) -> None:
    data_dir = os.path.join(game_dir, "data_win64")
    t0 = time.time()
    print(f"Scanning {os.path.join(data_dir, 'patch.dat')} ...")
    dx12_tot, unp, pat = scan_archive(data_dir, "patch", workers)
    print(f"Done in {time.time() - t0:.1f}s (DX12 shaders scanned: {dx12_tot})")
    print("\n  HDR PQ Dither Fix:")
    print(f"    HDRLighting_Apply (PS)      : {_fmt_cat_status(len(unp['dither']), len(pat['dither']))}")
    print("\n  HDR 2.2 Gamma Fix:")
    print(f"    Scene 3D LUT (CS)           : {_fmt_cat_status(len(unp['gamma_cs']), len(pat['gamma_cs']))}")
    print(f"    UI 3D LUT (FireUiPrimitive) : {_fmt_cat_status(len(unp['gamma_ps3d']), len(pat['gamma_ps3d']))}")
    print(f"    UI / HUD / Overlays (PS)    : {_fmt_cat_status(len(unp['gamma_ui']), len(pat['gamma_ui']))}")
    print(f"    GPU Particles (PS)          : {_fmt_cat_status(len(unp['gamma_part']), len(pat['gamma_part']))}")

    d_pat = len(unp["dither"]) == 0 and len(pat["dither"]) > 0
    g_unp = sum(len(unp[c]) for c in GAMMA_CATEGORIES)
    g_pat_n = sum(len(pat[c]) for c in GAMMA_CATEGORIES)
    g_pat = g_unp == 0 and g_pat_n > 0

    if d_pat and g_pat:
        overall = "FULLY PATCHED (PQ Dither + 2.2 Gamma)"
    elif d_pat and g_pat_n == 0:
        overall = "DITHER PATCHED ONLY (Gamma is vanilla)"
    elif not d_pat and g_pat:
        overall = "GAMMA PATCHED ONLY (Dither is vanilla)"
    elif len(pat["dither"]) == 0 and g_pat_n == 0:
        overall = "VANILLA (unpatched)"
    else:
        overall = "PARTIALLY PATCHED"
    print(f"\nOverall status: {overall}")


def cmd_patch(
    game_dir: str,
    dither_mode: str,
    gamma_mode: str,
    backup_path: str,
    keep_cache: bool,
    dry_run: bool,
    workers: int,
) -> None:
    if dither_mode == "keep" and gamma_mode == "keep":
        raise RuntimeError("Nothing selected to patch (both --dither keep and --gamma keep were specified).")

    check_game_not_running()
    data_dir = os.path.join(game_dir, "data_win64")
    dat_path = os.path.join(data_dir, "patch.dat")
    fat_path = os.path.join(data_dir, "patch.fat")
    dither_pair = DITHER_MODES.get(dither_mode)

    sdk_paths = find_windows_sdk_dxil()
    if sdk_paths:
        print("Windows SDK dxil.dll detected: extra read-only DXIL validation enabled.")
    else:
        print("Using built-in pure-Python DXBC MD5 signing (no Windows SDK required).")

    t0 = time.time()
    print(f"\n[1/4] Scanning {dat_path} for target DX12 HDR shaders...")
    dx12_tot, unp, pat = scan_archive(data_dir, "patch", workers)
    print(f"      Scanned {dx12_tot} DX12 shaders in {time.time() - t0:.1f}s:")
    print(f"        PQ Dither    : {len(unp['dither'])} unpatched, {len(pat['dither'])} patched")
    print(
        f"        HDR Gamma    : "
        f"{len(unp['gamma_cs'])} CS LUT, {len(unp['gamma_ps3d'])} PS 3D-LUT, "
        f"{len(unp['gamma_ui'])} UI/HUD, {len(unp['gamma_part'])} Particles unpatched "
        f"({sum(len(pat[c]) for c in GAMMA_CATEGORIES)} already patched)"
    )

    work_items = []
    if dither_mode != "keep":
        for e in unp["dither"]:
            work_items.append(("dither", e))
    if gamma_mode != "keep":
        for c in GAMMA_CATEGORIES:
            for e in unp[c]:
                work_items.append((c, e))

    if not work_items:
        already = (len(pat["dither"]) if dither_mode != "keep" else 0) + (
            sum(len(pat[c]) for c in GAMMA_CATEGORIES) if gamma_mode != "keep" else 0
        )
        if already:
            print(f"\nAll selected fixes are already applied ({already} patched shaders detected). Nothing to do.")
        else:
            print("\nNo matching unpatched HDR shaders were found in patch.dat.")
        return

    if not dry_run and os.path.exists(backup_path):
        raise RuntimeError(
            f"Backup file already exists at:\n  {backup_path}\n"
            "Refusing to overwrite an existing vanilla backup. To switch options or add new fixes cleanly,\n"
            "run 'restore' first and then 'patch' again (or pass --backup <new_path>)."
        )

    plan_desc = []
    if dither_mode != "keep":
        plan_desc.append(f"dither={dither_mode}")
    if gamma_mode != "keep":
        plan_desc.append(f"gamma={gamma_mode}")
    print(f"\n[2/4] Building, signing, and LZ4LW compressing {len(work_items)} shaders ({', '.join(plan_desc)})...")
    t1 = time.time()
    work_items.sort(key=lambda it: it[1][1])
    chunk_sz = max(1, (len(work_items) + workers - 1) // workers)
    tasks = [
        (dat_path, work_items[k:k + chunk_sz], dither_pair, sdk_paths)
        for k in range(0, len(work_items), chunk_sz)
    ]
    inplace_res = []
    append_res = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for res in ex.map(_worker_patch_chunk, tasks):
            for item in res:
                if item[0] == "inplace":
                    inplace_res.append(item)
                else:
                    append_res.append(item)
    inplace_res.sort(key=lambda r: r[3])  # sort by off
    append_res.sort(key=lambda r: r[2])   # sort by idx
    assert len(inplace_res) + len(append_res) == len(work_items)
    for k in range(len(inplace_res) - 1):
        assert inplace_res[k][3] + inplace_res[k][4] <= inplace_res[k + 1][3], "Overlapping in-place DAT spans!"
    app_bytes = sum(r[4] for r in append_res)
    print(
        f"      Built & verified {len(work_items)}/{len(work_items)} shaders in {time.time() - t1:.1f}s "
        f"({len(inplace_res)} in-place, {len(append_res)} appended [{app_bytes / (1024 * 1024):.2f} MB])."
    )

    if dry_run:
        # Also validate FAT5 update logic in memory during dry-run!
        if append_res:
            orig_fat = open(fat_path, "rb").read()
            cur_off = os.path.getsize(dat_path)
            sim_updates = []
            for r in append_res:
                _, _, idx, _, new_csz, new_usz, new_sch, in_tail, tail_idx, nh, _, _, _, _ = r
                sim_updates.append((idx, nh, new_csz, new_usz, cur_off, new_sch, in_tail, tail_idx))
                cur_off += new_csz
            _ = build_updated_fat(orig_fat, sim_updates)
        print("\nDRY-RUN SUCCESS: All shader, LZ4LW, DXBC, and FAT5 checks passed. No files were modified.")
        return

    orig_dat_sz = os.path.getsize(dat_path)
    orig_fat_bytes = open(fat_path, "rb").read()
    orig_fat_sha = hashlib.sha256(orig_fat_bytes).digest()

    # Plan appended offsets and updated patch.fat in memory before touching disk
    fat_modified = len(append_res) > 0
    append_plan = []
    cur_off = orig_dat_sz
    for r in append_res:
        _, cat, idx, _, new_csz, new_usz, new_sch, in_tail, tail_idx, nh, _, pat_h, _, app_raw = r
        append_plan.append((cat, idx, cur_off, new_csz, new_usz, new_sch, in_tail, tail_idx, nh, pat_h, app_raw))
        cur_off += new_csz
    patched_dat_sz = cur_off

    if fat_modified:
        fat_updates = [
            (idx, nh, new_csz, new_usz, new_off, new_sch, in_tail, tail_idx)
            for _, idx, new_off, new_csz, new_usz, new_sch, in_tail, tail_idx, nh, _, _ in append_plan
        ]
        new_fat_bytes = build_updated_fat(orig_fat_bytes, fat_updates)
        patched_fat_sha = hashlib.sha256(new_fat_bytes).digest()
    else:
        new_fat_bytes = None
        patched_fat_sha = orig_fat_sha

    # Check write access before creating backup so PermissionError is reported immediately
    try:
        with open(dat_path, "r+b"):
            pass
        if fat_modified:
            with open(fat_path, "r+b"):
                pass
    except PermissionError:
        raise PermissionError(
            f"Permission denied writing to:\n  {data_dir}\n"
            "Please right-click Command Prompt / PowerShell -> 'Run as administrator' and re-run this script."
        )

    print(f"\n[3/4] Writing & verifying vanilla backup -> {backup_path} ...")
    os.makedirs(os.path.dirname(os.path.abspath(backup_path)), exist_ok=True)
    stored_fat = orig_fat_bytes if fat_modified else b""
    bak_flags = 1 if fat_modified else 0
    hdr_struct = struct.Struct("<8sIQQII32s32s")
    rec_struct = struct.Struct("<IQIII32s32s")

    with open(backup_path, "wb") as bf:
        bf.write(hdr_struct.pack(
            BACKUP_MAGIC_V3,
            len(inplace_res),
            orig_dat_sz,
            patched_dat_sz,
            len(stored_fat),
            bak_flags,
            orig_fat_sha,
            patched_fat_sha,
        ))
        if stored_fat:
            bf.write(stored_fat)
        for r in inplace_res:
            _, _, idx, off, csz, usz, sch, _, _, _, orig_h, pat_h, orig_raw, _ = r
            bf.write(rec_struct.pack(idx, off, csz, usz, sch, orig_h, pat_h))
            bf.write(orig_raw)
        bf.flush()
        os.fsync(bf.fileno())

    # Verify backup file integrity before writing a single byte to game archives
    with open(backup_path, "rb") as bf:
        hdr = hdr_struct.unpack(bf.read(hdr_struct.size))
        assert hdr == (
            BACKUP_MAGIC_V3, len(inplace_res), orig_dat_sz, patched_dat_sz,
            len(stored_fat), bak_flags, orig_fat_sha, patched_fat_sha,
        )
        if stored_fat:
            assert hashlib.sha256(bf.read(len(stored_fat))).digest() == orig_fat_sha
        for r in inplace_res:
            _, _, idx, off, csz, usz, sch, _, _, _, orig_h, pat_h, _, _ = r
            meta = rec_struct.unpack(bf.read(rec_struct.size))
            assert meta == (idx, off, csz, usz, sch, orig_h, pat_h)
            assert hashlib.sha256(bf.read(csz)).digest() == orig_h

    bak_mb = os.path.getsize(backup_path) / (1024 * 1024)
    print(f"      Backup verified ({bak_mb:.2f} MB). Applying changes to game archives...")

    with open(dat_path, "r+b") as f:
        for r in inplace_res:
            _, _, idx, off, csz, _, _, _, _, _, _, _, orig_raw, new_raw = r
            f.seek(off)
            if f.read(csz) != orig_raw:
                raise RuntimeError(f"Pre-write disk mismatch at idx={idx} off=0x{off:x}")
            f.seek(off)
            f.write(new_raw)
        if append_plan:
            f.seek(0, os.SEEK_END)
            assert f.tell() == orig_dat_sz, "patch.dat size changed unexpectedly before append!"
            for _, _, exp_off, _, _, _, _, _, _, _, app_raw in append_plan:
                assert f.tell() == exp_off
                f.write(app_raw)
        f.flush()
        os.fsync(f.fileno())

    assert os.path.getsize(dat_path) == patched_dat_sz, "patch.dat final size mismatch!"

    if fat_modified:
        tmp_fat = fat_path + ".hdrfix.tmp"
        with open(tmp_fat, "wb") as tf:
            tf.write(new_fat_bytes)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_fat, fat_path)
        assert hashlib.sha256(open(fat_path, "rb").read()).digest() == patched_fat_sha
    else:
        assert hashlib.sha256(open(fat_path, "rb").read()).digest() == orig_fat_sha

    print(f"\n[4/4] Re-reading & verifying all {len(work_items)} patched shaders from disk (via patch.fat)...")
    disk_fat = {e[0]: e for e in parse_fat_entries(fat_path)}
    verify_items = []
    for r in inplace_res:
        _, cat, idx, off, csz, usz, sch, _, _, _, _, pat_h, _, _ = r
        fe = disk_fat[idx]
        assert fe[1] == off and fe[2] == csz and fe[3] == usz and fe[4] == sch
        verify_items.append((cat, idx, off, csz, usz, sch, pat_h))
    for cat, idx, new_off, new_csz, new_usz, new_sch, _, _, _, pat_h, _ in append_plan:
        fe = disk_fat[idx]
        assert fe[1] == new_off and fe[2] == new_csz and fe[3] == new_usz and fe[4] == new_sch
        verify_items.append((cat, idx, new_off, new_csz, new_usz, new_sch, pat_h))

    v_chunk = max(1, (len(verify_items) + workers - 1) // workers)
    v_tasks = [
        (dat_path, verify_items[k:k + v_chunk], dither_pair, sdk_paths)
        for k in range(0, len(verify_items), v_chunk)
    ]
    verified = 0
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for okc in ex.map(_worker_verify_disk_chunk, v_tasks):
            verified += okc
    assert verified == len(work_items)

    if not keep_cache:
        clear_pipeline_caches()

    print(f"\nSUCCESS! Patched and verified {verified} DX12 HDR shaders in {time.time() - t0:.1f}s.")
    if fat_modified:
        print(f"  patch.fat : updated ({len(append_plan)} overflow tail entries added)")
        print(f"  patch.dat : {orig_dat_sz:,} -> {patched_dat_sz:,} bytes (+{patched_dat_sz - orig_dat_sz:,} bytes)")
    else:
        print("  patch.fat : untouched")
        print(f"  patch.dat : exact original size preserved ({orig_dat_sz:,} bytes)")
    print(f"  Backup    : {backup_path}")
    print("\nReminder: Keep this patch for Single-Player / Campaign only.")
    print("          Run 'restore' (or Verify Files in Ubisoft Connect) before playing Online mode.")


def cmd_restore(game_dir: str, backup_path: str, force: bool, keep_cache: bool = False) -> None:
    check_game_not_running()
    data_dir = os.path.join(game_dir, "data_win64")
    dat_path = os.path.join(data_dir, "patch.dat")
    fat_path = os.path.join(data_dir, "patch.fat")
    if not os.path.isfile(backup_path):
        raise RuntimeError(f"Backup file not found: {backup_path}")

    rec_struct = struct.Struct("<IQIII32s32s")
    with open(backup_path, "rb") as bf:
        magic = bf.read(8)
        bf.seek(0)
        if magic == BACKUP_MAGIC_V2:
            _, count, orig_dat_sz, orig_fat_sha = struct.unpack("<8sIQ32s", bf.read(52))
            patched_dat_sz = orig_dat_sz
            orig_fat_bytes = b""
            bak_flags = 0
            patched_fat_sha = orig_fat_sha
        elif magic == BACKUP_MAGIC_V3:
            hdr_struct = struct.Struct("<8sIQQII32s32s")
            (
                _, count, orig_dat_sz, patched_dat_sz,
                orig_fat_sz, bak_flags, orig_fat_sha, patched_fat_sha,
            ) = hdr_struct.unpack(bf.read(hdr_struct.size))
            orig_fat_bytes = bf.read(orig_fat_sz)
            if orig_fat_sz and hashlib.sha256(orig_fat_bytes).digest() != orig_fat_sha:
                raise RuntimeError("Backup file is corrupted (patch.fat SHA-256 mismatch)")
        else:
            raise RuntimeError(f"Unrecognized backup file format: {magic!r}")

        records = []
        for _ in range(count):
            idx, off, csz, usz, sch, orig_h, pat_h = rec_struct.unpack(bf.read(rec_struct.size))
            orig_raw = bf.read(csz)
            if hashlib.sha256(orig_raw).digest() != orig_h:
                raise RuntimeError(f"Backup file is corrupted at idx={idx}")
            records.append((idx, off, csz, orig_h, pat_h, orig_raw))

    cur_dat_sz = os.path.getsize(dat_path)
    if cur_dat_sz not in (orig_dat_sz, patched_dat_sz) and not force:
        raise RuntimeError(
            f"patch.dat size mismatch (disk={cur_dat_sz:,}, backup expects {patched_dat_sz:,} or {orig_dat_sz:,})."
        )
    need_truncate = cur_dat_sz != orig_dat_sz

    cur_fat_sha = hashlib.sha256(open(fat_path, "rb").read()).digest()
    need_fat_restore = False
    if bak_flags & 1:
        if cur_fat_sha == orig_fat_sha:
            need_fat_restore = False
        elif cur_fat_sha == patched_fat_sha or force:
            need_fat_restore = True
        else:
            raise RuntimeError(
                "patch.fat does not match either vanilla or expected patched hash. "
                "Re-run with --force to overwrite anyway, or use Ubisoft Connect 'Verify files'."
            )

    print(f"Verified backup integrity ({len(records)} in-place entries, fat_restore={need_fat_restore}, truncate={need_truncate}).")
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

    if not to_restore and not need_fat_restore and not need_truncate:
        print(f"Game archives are already vanilla ({already_orig} entries verified). Nothing to restore.")
        return

    try:
        if need_fat_restore:
            tmp_fat = fat_path + ".hdrfix.tmp"
            with open(tmp_fat, "wb") as tf:
                tf.write(orig_fat_bytes)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_fat, fat_path)

        with open(dat_path, "r+b") as f:
            for _, off, _, _, _, orig_raw in to_restore:
                f.seek(off)
                f.write(orig_raw)
            if need_truncate:
                f.truncate(orig_dat_sz)
            f.flush()
            os.fsync(f.fileno())
    except PermissionError:
        raise PermissionError(
            f"Permission denied writing to:\n  {data_dir}\n"
            "Please right-click Command Prompt / PowerShell -> 'Run as administrator' and re-run this script."
        )

    # Full post-restore verification
    assert os.path.getsize(dat_path) == orig_dat_sz, "Post-restore patch.dat size mismatch!"
    if bak_flags & 1:
        assert hashlib.sha256(open(fat_path, "rb").read()).digest() == orig_fat_sha, "Post-restore patch.fat hash mismatch!"
    with open(dat_path, "rb") as f:
        for idx, off, csz, orig_h, _, _ in records:
            f.seek(off)
            if hashlib.sha256(f.read(csz)).digest() != orig_h:
                raise RuntimeError(f"Post-restore verification failed at idx={idx}")

    if not keep_cache:
        clear_pipeline_caches()
    print(
        f"\nSUCCESS! Restored {len(to_restore)} in-place entries"
        f"{', patch.fat' if need_fat_restore else ''}"
        f"{', and truncated patch.dat' if need_truncate else ''} to exact vanilla state."
    )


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
        description="Watch Dogs: Legion — DX12 HDR Fix (PQ Dither + 2.2 Gamma standalone archive patcher)."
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
        choices=["10bit", "off", "keep"],
        default="10bit",
        help="HDR PQ dither fix: '10bit' (+/-0.5 LSB = 1/1024, default), 'off' (~0), or 'keep' (do not touch).",
    )
    parser.add_argument(
        "--gamma",
        choices=["2.2", "keep"],
        default="2.2",
        help="HDR gamma fix: '2.2' (fix LUT/UI/particle sRGB->2.2 mismatch, default) or 'keep' (do not touch).",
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
    gamma_mode = args.gamma

    try:
        if interactive:
            print("=" * 72)
            print(" Watch Dogs: Legion — DX12 HDR Fix (PQ Dither + 2.2 Gamma Patcher)")
            print("=" * 72)
            game_dir = args.game_dir if is_valid_game_dir(args.game_dir) else _prompt_game_dir(detect_game_dir())
            print("\nChoose an action:")
            print("  1) Patch game: Full HDR Fix — 10-bit dither + 2.2 gamma (recommended)")
            print("  2) Patch game: Full HDR Fix — dither OFF + 2.2 gamma")
            print("  3) Patch game: HDR PQ dither fix only (10-bit, keep vanilla gamma)")
            print("  4) Patch game: HDR 2.2 gamma fix only (keep current dither)")
            print("  5) Restore vanilla game files from backup")
            print("  6) Check current patch status")
            print("  7) Dry-run test (verify full fix without modifying any files)")
            choice = input("\nSelect [1-7]: ").strip()
            if choice == "1":
                action, dither_mode, gamma_mode = "patch", "10bit", "2.2"
            elif choice == "2":
                action, dither_mode, gamma_mode = "patch", "off", "2.2"
            elif choice == "3":
                action, dither_mode, gamma_mode = "patch", "10bit", "keep"
            elif choice == "4":
                action, dither_mode, gamma_mode = "patch", "keep", "2.2"
            elif choice == "5":
                action = "restore"
            elif choice == "6":
                action = "status"
            elif choice == "7":
                action, dither_mode, gamma_mode = "dry-run", "10bit", "2.2"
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
            cmd_patch(game_dir, dither_mode, gamma_mode, args.backup, args.keep_cache, dry_run=True, workers=args.workers)
        elif action == "patch":
            cmd_patch(game_dir, dither_mode, gamma_mode, args.backup, args.keep_cache, dry_run=False, workers=args.workers)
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
