# Watch Dogs: Legion — DX12 HDR Fix (PQ Dither + 2.2 Gamma)

A standalone, zero-dependency Python patcher that fixes Ubisoft's two DX12 HDR shader bugs directly in the game's archive (`data_win64\patch.dat` & `patch.fat`) — **no ReShade, RenoDX, or DLL injection required**.

Because it patches the game's own DXIL shaders directly instead of hooking DXGI or replacing runtime render passes, ray-traced reflections, DLSS, and engine post-processing behave identically to vanilla.

---

## The Two Bugs Fixed

### 1. Oversized Static PQ Dithering (4,224 `HDRLighting_Apply` pixel shaders)

When HDR is enabled (`HDROutputEnable="1"` in `WD3_GamerProfile.xml`), the Disrupt engine bakes ST.2084 PQ `[0..1]` into its 3D color-grading LUT and outputs to a 10-bit `DXGI_FORMAT_R10G10B10A2_UNORM` buffer.

Across all **4,224** DX12 `HDRLighting_Apply` pixel shader permutations in `patch.dat`, Ubisoft applies a static screen-space dither directly to the PQ values:

```hlsl
SV_Target.rgb = color + (0.03125f - saturate(color) * 0.015625f) * (GlobalNoiseSampler2D[pixel] - 0.5f);
```

- `0.03125` (`1/32`) down to `0.015625` (`1/64`) in PQ space is **16× to 32× larger** than a single 10-bit PQ code step (`1/1023 ≈ 0.0009775`).
- Across bright skies and smooth gradients, this injects roughly `±11` full 10-bit PQ steps of repeating, screen-locked tiled grain — even with DLSS off.
- In SDR, the engine uses normal `±0.5/255` (±0.5 LSB) sRGB dithering, which is invisible.

### 2. HDR Gamma / EOTF Mismatch — Washed-Out Shadows (932 HDR shaders)

Watch Dogs: Legion's color-grading LUTs and UI assets are authored for **sRGB-encoded output displayed on a 2.2-gamma monitor**, where linear color `x` produces physical light `pow(sRGB_OETF(x), 2.2)`. In HDR mode, Ubisoft's shaders omit or misapply that conversion across **4 shader groups**:

| Shader Group | Count | Vanilla HDR Bug | Fix Applied |
|---|---:|---|---|
| `CS HDRColorGradingLUTs` (3D Scene LUT) | 33 | Feeds linear LUT output `x` straight into Inverse Reinhard → PQ without `pow(sRGB_OETF(x), 2.2)` | Injects exact `pow(sRGB_OETF(c), 2.2)` in LLVM 3.7 DXIL bitcode before Inverse Reinhard |
| `PS FireUiPrimitive` 3D LUT (portraits, CCTV/drone feeds) | 300 | Same Inverse Reinhard → PQ path missing `pow(sRGB_OETF(x), 2.2)` | Injects exact `pow(sRGB_OETF(c), 2.2)` in LLVM 3.7 DXIL bitcode |
| `PS FireUiPrimitive` + `PS Primitive` (UI / HUD / overlays) | 597 | Decodes sRGB UI with piecewise sRGB EOTF (`v / 12.92` linear toe + `2.4` power) instead of `pow(v, 2.2)` | Patches 4 float constants in-place to exact pure `pow(v, 2.2)` |
| `PS GPUParticlesRender` | 2 | Applies `pow(sRGB_OETF(x), 2.4)` instead of `2.2` | Patches `2.4f → 2.2f` in-place |

#### Near-Black Luminance Impact (Scene 3D LUT at 140-nit Paper White)

| Linear LUT value `x` | Vanilla HDR | SDR / Fixed 2.2 HDR | Vanilla HDR Error |
|---:|---:|---:|---:|
| `0.0005` | `0.070 nits` | `0.0021 nits` | **32.9× too bright** |
| `0.0010` | `0.140 nits` | `0.0098 nits` | **14.3× too bright** |
| `0.00313` | `0.440 nits` | `0.121 nits` | **3.65× too bright** |
| `0.0050` | `0.703 nits` | `0.298 nits` | **2.36× too bright** |
| `0.0200` | `2.86 nits` | `2.29 nits` | `+25%` |
| `0.1800` (midgrey) | `30.7 nits` | `31.2 nits` | `-1.3%` (preserved) |
| `1.0000` (peak white) | Peak nits | Peak nits | **Exact match (0%)** |

Peak highlight luminance and midtone exposure are preserved; only the washed-out near-black shadow floor and lifted dark UI elements are corrected.

---

## How the Patcher Works

1. **Dynamically scans** `data_win64\patch.dat` via `patch.fat` (main + overflow tail table) for every affected DX12 shader permutation (**5,156** shaders total, no hardcoded hash lists or redistributed game shaders).
2. **In-place constant patching (4,823 shaders):**
   - **PQ Dither (`4,224`):** patches `0.03125f` and `0.015625f` in-place to `1/1024` (`±0.5 LSB` 10-bit PQ) and `2^-123` (~`0.0f`), or both to `2^-123` (`--dither off`).
   - **UI / HUD (`597`) & GPU Particles (`2`):** patches piecewise sRGB EOTF / `2.4f` constants in-place to exact pure `pow(v, 2.2)`.
   - Re-compresses with exact-size LZ4LW so these entries overwrite in-place with zero size change.
3. **Pure-Python LLVM 3.7 DXIL bitcode injection (333 3D-LUT shaders):**
   - Rewrites each shader's `FUNCTION_BLOCK` in pure Python to append the 6 sRGB→2.2 constants and inject `pow(sRGB_OETF(c), 2.2)` per RGB channel before Inverse Reinhard, updating the `0xacdc7599` DX12 shader wrapper header.
   - Compresses with SIMD-safe Disrupt LZ4LW (`sch=3`), appends the 333 entries (~2.51 MB total) to `patch.dat`, and links them through Disrupt's native FAT5 v13 overflow tail table in `patch.fat` (leaving original bytes untouched for instant truncation-based restore).
4. **Pure-Python DXBC modified MD5 signing:** produces bit-identical signatures to Microsoft `dxil.dll` with zero external tools. If the Windows 10/11 SDK is installed, it automatically runs read-only `IDxcValidator::Validate(..., flags=0)` on every patched shader both in memory and after reading back from disk.
5. **SHA-256 verified backup & exact restore:** saves a single verified backup (`wdl_hdr_dither_backup.bin`, ~44 MB) containing original `patch.fat` and all overwritten in-place bytes before modifying a single byte, and moves the old DX12 PSO cache (`*_pipelines.bin`) aside. `restore` restores both `patch.dat` and `patch.fat` bit-for-bit to vanilla.
6. **`DuniaDemo_clang_64_dx12.dll` is never modified.**

---

## Requirements

- **Python 3.8+** (standard library only — **no `pip install` and no Windows SDK required**).
- *Watch Dogs: Legion* (PC DX12, Ubisoft Connect / Steam / Epic).

---

## Usage

Close *Watch Dogs: Legion* first. If the game is installed under `C:\Program Files (x86)\...`, open **Command Prompt / PowerShell as Administrator**.

### Interactive Menu (easiest)
```bash
python wdl_hdr_dither_fix.py
```

### Command Line
```bash
# Apply Full HDR Fix: 10-bit (+/-0.5 LSB) PQ dither + 2.2 HDR gamma (recommended)
python wdl_hdr_dither_fix.py patch

# Full HDR Fix with PQ dithering completely disabled
python wdl_hdr_dither_fix.py patch --dither off

# Apply PQ dither fix only (leaves patch.fat untouched and patch.dat exact size)
python wdl_hdr_dither_fix.py patch --gamma keep

# Apply HDR 2.2 gamma fix only (leaves PQ dither untouched)
python wdl_hdr_dither_fix.py patch --dither keep

# Check current patch status across all shader groups
python wdl_hdr_dither_fix.py status

# Test everything in memory without modifying any game files
python wdl_hdr_dither_fix.py dry-run

# Restore exact original vanilla patch.dat and patch.fat from backup
python wdl_hdr_dither_fix.py restore
```

If auto-detection doesn't find your install folder, pass `--game-dir`:
```bash
python wdl_hdr_dither_fix.py patch --game-dir "D:\Games\Watch Dogs Legion"
```

---

## Notes & Safety

- **Single-Player / Campaign only:** Restore vanilla files (`python wdl_hdr_dither_fix.py restore` or Ubisoft Connect **Verify files**) before launching **Online mode**, as BattlEye checks archive integrity.
- **Switching options / upgrading from v1.0:** If you already have a backup from an earlier run, run `python wdl_hdr_dither_fix.py restore` first (takes ~2 seconds; backwards-compatible with v1.0 `WDLBAK02` backups), delete or move the old backup file, and run `patch` with your desired flags so your backup always holds pristine vanilla files.
- **First launch after patching:** Because the old DX12 pipeline cache is moved aside (`*_pipelines.bin.bak`), expect brief shader/PSO compilation stutter for the first minute while fresh pipelines cache.
- **Game updates / Verify Files:** Verifying game files in Ubisoft Connect or Steam will cleanly revert `patch.dat` and `patch.fat` to vanilla.
