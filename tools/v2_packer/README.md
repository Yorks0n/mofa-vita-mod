# V2 Balanced PSV-Speed Asset Packer

本目录提供两套跨平台（macOS / Linux）纯原生 C + Python 离线打包工具，用于生成 **V2 均衡极速档** 2 卷 `MOFAPAK1` 资源包（100% 原生 540p、**0 PVRTC2**、保留完整 EN/ZC/JA 三语与 1,306 张 CG，无需 Windows SDK `.exe` 或 NumPy）：

1. **[build_from_switch.py](build_from_switch.py)（推荐 · 一步直出）**：直接从 **Switch 原版 NSP（v0 本体 + 1.02 补丁）+ `prod.keys` + 澄空汉化 MOD + Switch 共享字体** 一步直出最终 V2 均衡极速版（`~2.21 GiB`，比官方 1.23 `4.69 GiB` 缩减 **`-52.9%`**），同时自动生成绑定好的 `language-ja.mrg` 与 `language-ja-ui/`，无需先制作 4.5 GiB 中间 HQ 包。
2. **[build_v2_assets.py](build_v2_assets.py)（已有 HQ 重打包）**：若你手里已有 1.23 HQ（或标准 1.23）三卷 PAK，直接无损重打包为 V2 均衡极速版（`2,117.62 MiB`，`-53.11%`，约 3 分钟），并可用 [verify_v2_pack.py](verify_v2_pack.py) 执行 8 门禁比特级校验。

> 本仓库不包含任何受版权保护的游戏原始文件、密钥、字体或打包成品，请自行合法准备输入。

---

## 依赖环境（macOS / Linux）

- **Python 3.10+** 与 **Pillow**（`pip install pillow`，无需 `numpy` 或 `ispc_texcomp`）
- **C 编译器**（`clang` / `gcc`）+ `lz4` 与 `zstd` 开发库：
  - macOS：`brew install lz4 zstd ffmpeg`
  - Ubuntu/Debian：`sudo apt install build-essential liblz4-dev libzstd-dev ffmpeg`
- **Switch 解包工具**（仅 `build_from_switch.py` 需要，若已自行解出 RomFS 可用 `--romfs` 跳过）：
  - `nstool`（推荐，macOS/Linux 原生编译）或 `hactool`
  - 若 `--mod` 直接传入 `.rar` 压缩包，需 `bsdtar`（macOS 自带）或 `unar` / `unrar` / `7zz`

首次运行脚本时会自动将 [libv2tool.c](libv2tool.c) 编译为本机共享库（`libv2tool.dylib` / `libv2tool.so`，含 Switch Tegra BNTX 反交错、BC4 解码、关联 Alpha 浮点 Lanczos3 下采样、感知加权 BC1/BC3 编码 + Vita Morton 交错 + POT 死区零填充、KDP1 块差分、KCOV 稀疏覆盖与 LZ4/Planar-Zstd 压缩）。

---

## 方式一：从 Switch 原版游戏数据一步直出 V2 平衡版（推荐）

### 准备输入
- Switch 日/港版 v0 本体 NSP（`010012A017F18000`）
- Switch 日/港版 1.02 更新 NSP（`010012A017F18800`，`v131072`）
- Switch `prod.keys`
- 澄空汉化 MOD（12 月 27 日更新版，可直接传 `.rar`/`.zip` 压缩包或已解压的 `010012A017F18000/romfs/` 目录）
- Switch 系统共享字体 3 个 `.bfttf`（通过 `--fonts-dir` 指定目录，或通过 `--firmware` 指向固件 `registered/` 目录自动提取）：
  - `nintendo_udsg-r_std_003.bfttf`
  - `nintendo_udsg-r_org_zh-cn_003.bfttf`
  - `nintendo_udsg-r_ext_zh-cn_003.bfttf`

### 执行一步直出命令

```bash
python3 tools/v2_packer/build_from_switch.py \
  --base "/path/to/WITCH ON THE HOLY NIGHT v0 (010012A017F18000) (BASE).nsp" \
  --update "/path/to/WITCH ON THE HOLY NIGHT v131072 (010012A017F18800) (UPD).nsp" \
  --keys "/path/to/prod.keys" \
  --mod "/path/to/魔夜澄空汉化mod(12月27日更新).rar" \
  --firmware "/path/to/Ryujinx/bis/system/Contents/registered" \
  --out-root "/path/to/output/WitchontheHolyNight" \
  --jobs 8
```

> - 若已有提取好的 3 个 `.bfttf` 字体，可用 `--fonts-dir /path/to/fonts` 替代 `--firmware`。
> - 若已用其他工具提取好合并后的 Switch RomFS，可用 `--romfs /path/to/romfs` 跳过 `--base`/`--update`/`--keys`。
> - 若 `nstool`/`hactool` 不在 `PATH` 中，可用 `--extractor /path/to/nstool` 指定路径。
> - 加 `--keep-work` 可保留中间解包与音频转码缓存，方便二次调试（首次运行需约 28 GiB 临时空间，提取完 RomFS 后会自动删除 20 GiB 临时 NCA）。
> - 默认同时生成日文补充包 `language-ja.mrg` 与 `language-ja-ui/`（不需要可加 `--skip-ja`），并自动同步本仓库的 `knife/knife/data/vita*` 绑定索引以供编译配套 VPK。

### 一步直出核心流水线（0 妥协画质 + 极致压缩）
1. **100% 原生 540p 纯 DXT（0 PVRTC2）**：按 `tools/source_replay/recipe.json.gz` 恢复 `scale = 1.0` 全尺寸剧情图与 `504×504`（+4px 保护边）`KQTL` 瓦片；关联 Alpha 浮点 Lanczos3 下采样避免透明黑边；感知权重（`R:3, G:6, B:1`）PCA + 4 轮加权最小二乘 + `±1` RGB565 精修单次直出 BC1/BC3；POT 死区零填充零损省体积。
2. **1-Base GPU 1D LUT 调色去重**：剧情与存档缩略图仅编码 `grade=0` 原色基准，直接跳过 3,400+ 份调色副本，PSV 端由 `grade_lut.cg` 零显存单 Pass 实时调色。
3. **`jallpachd` 精准裁剪 + `KRED` 跨库重定向**：完整保留 `cgtab.rs` 全部 1,306 张 CG 鉴赏图与独有项，像素与 `jallpac` 一致的 585 张 CG 改用 16 字节 `KRED` 重定向。
4. **`KDP1` 4×4 DXT 块差分 MST + `KCOV` 稀疏覆盖 + `KSEMRG1` 音效库**：热立绘走 `NXZ4` LZ4-9、冷 CG/根节点走 `NXZS` Field-Planar Zstd-19；自动生成全库 35,600+ 张纹理稀疏裁剪表 `kcov.bin`；`witch.bfsar` 转为 `se.mrg`（901 Opus + 15 短促零延迟 PCM16 + 9,470 流索引）。

---

## 方式二：从已有 1.23 HQ 三卷 PAK 无损重打包

```bash
python3 tools/v2_packer/build_v2_assets.py \
  --hq-root /path/to/WitchontheHolyNight_HQ/WitchontheHolyNight \
  --out-root /path/to/WitchontheHolyNight_V2/WitchontheHolyNight
```

执行独立 8 门禁比特级校验：

```bash
python3 tools/v2_packer/verify_v2_pack.py \
  --hq-root /path/to/WitchontheHolyNight_HQ/WitchontheHolyNight \
  --v2-root /path/to/WitchontheHolyNight_V2/WitchontheHolyNight
```

---

## 构建配套 V2 VPK

完成上述任一方式的资源打包（默认已同步 `knife/knife/data/vita*` 绑定清单）后，按主仓库 [构建文档](../../doc/03-构建与工具链.md) 编译与本次资源清单严格匹配的 VPK：

```bash
export KNIFE_BUILD_TAG=v2-fast
export KNIFE_VITA_OPTIMIZATIONS="hardware-test,viewport-reject,group-mask-reject,ps-normal-multiply,live-alpha-coverage,cold-cohort,save-bgm-focus,shader-cap-batch,transition-textures,group-mask-clip,coverage-materials,group-opaque-mask,stage-opaque-cover,group-opaque-overwrite,transparent-draw-reject,stage-alpha-region"
bash tools/build-vita.sh game release
```
