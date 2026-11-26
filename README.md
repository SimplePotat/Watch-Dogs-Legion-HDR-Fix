# Watch Dogs: Legion — DX12 HDR PQ Dither Fix

A standalone, zero-dependency Python patcher that fixes Ubisoft's oversized static HDR dithering noise directly in the game's DX12 shaders (`data_win64\patch.dat`) — **no ReShade, RenoDX, or DLL injection required**.

## The Bug

When HDR is enabled (`HDROutputEnable="1"` in `WD3_GamerProfile.xml`), the Disrupt engine bakes ST.2084 PQ `[0..1]` into its 3D color-grading LUT and outputs to a 10-bit `DXGI_FORMAT_R10G10B10A2_UNORM` buffer.

Across all **4,224** DX12 `HDRLighting_Apply` pixel shader permutations in `patch.dat`, Ubisoft applies a static screen-space dither directly to the PQ values:

```hlsl
SV_Target.rgb = color + (0.03125f - saturate(color) * 0.015625f) * (GlobalNoiseSampler2D[pixel] - 0.5f);
```

- `0.03125` (`1/32`) down to `0.015625` (`1/64`) in PQ space is **16× to 32× larger** than a single 10-bit PQ code step (`1/1023 ≈ 0.0009775`).
- Across bright skies and smooth gradients, this injects roughly `±11` full 10-bit PQ steps of repeating, screen-locked tiled noise — even with DLSS off.
- In SDR, the engine uses normal `±0.5/255` (±0.5 LSB) sRGB dithering, which is invisible.

## What This Patcher Does

1. **Dynamically scans** `data_win64\patch.dat` for every DX12 `HDRLighting_Apply` PQ-dither shader permutation (all 4,224 variants, not just a handful of hardcoded hashes).
2. **Patches the two float constants in-place** inside each shader's LLVM 3.7 DXIL `CONSTANTS_BLOCK` (preserving exact 36-bit VBR6 width and leaving 3D LUT math completely untouched):
   - **10-bit mode (default, recommended):**
     - `0.03125f` (`1/32`) → `0.0009765625f` (`1/1024`, i.e., `±0.5 LSB` of 10-bit PQ — prevents banding without visible noise)
     - `0.015625f` (`1/64`) → `2^-123` (effectively `0.0f`)
   - **Off mode (`--dither off`):** sets both constants to `2^-123` (effectively disables the PQ dither completely).
3. **Re-signs every DXBC/DXIL container** using pure-Python DXBC modified MD5 (byte-for-byte identical to Microsoft `dxil.dll`; if the Windows SDK is installed, it also runs read-only `IDxcValidator` verification automatically).
4. **Re-compresses with exact-size LZ4LW** so every patched entry keeps its exact original compressed byte length:
   - `patch.fat` is **not modified at all**.
   - `patch.dat` stays at its **exact original byte size**.
   - `DuniaDemo_clang_64_dx12.dll` is **not modified at all**.
5. **Saves a SHA-256 verified compact backup** (`wdl_hdr_dither_backup.bin`, ~37 MB) before writing a single byte to `patch.dat`, and moves the old DX12 PSO cache (`*_pipelines.bin`) aside so the game builds fresh pipelines on next launch.

## Requirements

- **Python 3.8+** (standard library only — **no `pip install` and no Windows SDK required**).
- *Watch Dogs: Legion* (PC DX12, Ubisoft Connect / Steam / Epic).

## Usage

Close *Watch Dogs: Legion* first. If the game is installed under `C:\Program Files (x86)\...`, open **Command Prompt / PowerShell as Administrator**.

### Interactive Menu (easiest)
```bash
python wdl_hdr_dither_fix.py
```

### Command Line
```bash
# Apply recommended 10-bit (+/-0.5 LSB) HDR dither fix
python wdl_hdr_dither_fix.py patch

# Or disable HDR PQ dithering completely
python wdl_hdr_dither_fix.py patch --dither off

# Check whether your install is vanilla or patched
python wdl_hdr_dither_fix.py status

# Test everything without modifying any game files
python wdl_hdr_dither_fix.py dry-run

# Restore exact original vanilla bytes from backup
python wdl_hdr_dither_fix.py restore
```

If auto-detection doesn't find your install folder, pass `--game-dir`:
```bash
python wdl_hdr_dither_fix.py patch --game-dir "D:\Games\Watch Dogs Legion"
```

## Notes & Safety

- **Single-Player / Campaign only:** Restore vanilla files (`python wdl_hdr_dither_fix.py restore` or Ubisoft Connect **Verify files**) before launching **Online mode**, as BattlEye checks archive integrity.
- **First launch after patching:** Because the old DX12 pipeline cache is moved aside (`*_pipelines.bin.bak`), expect brief shader/PSO compilation stutter for the first minute while fresh pipelines cache.
- **Game updates / Verify Files:** Verifying game files in Ubisoft Connect or Steam will cleanly revert `patch.dat` to vanilla.
