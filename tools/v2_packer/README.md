# V2 Balanced PSV-Speed Asset Packer

本目录包含将 `mofa-vita` 1.23 HQ（3 卷 PAK，约 `4.52 GiB`）无损重打包为 **V2 均衡极速档**（2 卷 PAK，约 `2.12 GiB`，体积缩减 **`-53.11%`**，保留 100% 原生 540p、0 PVRTC2、原始 `voice.mrg`/`bgm.mrg`/`movie/` 及 EN/ZC/JA 三语）的离线工具链。

> 本工具仅处理你自行合法准备的游戏数据，仓库不包含任何受版权保护的游戏资源。

## 依赖环境（macOS / Linux）

- Python 3.10+
- C 编译器（`clang` 或 `gcc`）
- `lz4` 与 `zstd` 开发库（macOS: `brew install lz4 zstd ffmpeg`；Ubuntu/Debian: `sudo apt install liblz4-dev libzstd-dev ffmpeg`）

首次运行脚本时会自动将 `libv2tool.c` 编译为本机共享库（`libv2tool.dylib` / `libv2tool.so`，已被 `.gitignore` 忽略）。

## 1. 生成 V2 资源包（不会修改原始 HQ 目录）

```bash
python3 tools/v2_packer/build_v2_assets.py \
  --hq-root /path/to/WitchontheHolyNight_HQ/WitchontheHolyNight \
  --out-root /path/to/WitchontheHolyNight_V2/WitchontheHolyNight
```

常用参数：
- `--hq-root`：原版 1.23 HQ 数据目录（包含 `assets/data00..02.pak`、`assets/vita-540p-assets.json` 及可选 `language-ja.mrg`、`language-ja-ui/`）
- `--out-root`：V2 输出目录（自动生成 `assets/data00.pak`、`assets/data01.pak`、`assets/vita-540p-assets.json` 与重绑定后的日语扩展）
- `--staging-dir`：可选临时暂存目录（默认 `<out-root>/.v2_staging`，打包完成后自动清理）
- `--no-sync-repo`：仅重打包，不覆盖本仓库 `knife/knife/data/vita*` 绑定索引
- `--ffmpeg`：指定 `ffmpeg` 可执行路径（默认自动从 `PATH` 查找）
- `--jobs`：并行线程数（默认 `min(8, CPU核心数)`）

## 2. 独立 8 门禁比特级校验

```bash
python3 tools/v2_packer/verify_v2_pack.py \
  --hq-root /path/to/WitchontheHolyNight_HQ/WitchontheHolyNight \
  --v2-root /path/to/WitchontheHolyNight_V2/WitchontheHolyNight
```

会逐项校验：
1. 体积与 2 卷 `MOFAPAK1` 完整性（≤ HQ 的 50%）
2. Manifest SHA-256 与 `language-ja.mrg` 绑定一致性
3. `allui.mrg`（`KATL` v2 + `NXZ4` + `KREF`）100% 成员比特级一致
4. `savethumb.mrg`（`KHD2` + `NXZ4`）随机 500 项比特级一致
5. `jallpac`（含 `KDP1` 4×4 DXT 块差分 + Field-Planar Zstd-19 / LZ4-9）比特级一致
6. `jallpachd`（含 `KRED` 跨库重定向）比特级一致
7. `kcov.bin` 全库 36,116 张纹理稀疏裁剪表结构校验
8. `se.mrg`（`KSEMRG1` 916 音效 + 9,470 流索引）完整性校验

## 3. 构建配套 V2 VPK

完成资源同步（或直接使用仓库已同步的 V2 绑定）后，按主仓库 [构建文档](../../doc/03-构建与工具链.md) 运行：

```bash
export KNIFE_BUILD_TAG=v2-fast
export KNIFE_VITA_OPTIMIZATIONS="hardware-test,viewport-reject,group-mask-reject,ps-normal-multiply,live-alpha-coverage,cold-cohort,save-bgm-focus,shader-cap-batch,transition-textures,group-mask-clip,coverage-materials,group-opaque-mask,stage-opaque-cover,group-opaque-overwrite,transparent-draw-reject,stage-alpha-region"
bash tools/build-vita.sh game release
```
