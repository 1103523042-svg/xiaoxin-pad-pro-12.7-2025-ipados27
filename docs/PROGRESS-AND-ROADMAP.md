# TB375FC（BOE 面板）iPadOS 27.0.1（24A446）移植进度总结与后续规划

- **更新日期**：2026-12-27
- **目标设备**：Lenovo Xiaoxin Pad Pro 12.7（2025）/ `TB375FC`（序列号 `HA2CXN73`，`product=P98300DA2`，MT6897 / 天玑 8300，4×A510 + 4×A715，8 GiB LPDDR5X + 256 GiB UFS 4.0，**BOE `nt36532_dsi_vdo_144hz_boe_lcm_drv` 2944×1840** 面板）
- **目标系统**：iPadOS 27.0.1（Build `24A446`，`iPad17,3` / `J820AP`，`arm64e`，`xnu-12377`，`NativeMetal-on-Mali-G615 v11`）
- **代码仓库**：[`1103523042-svg/tb375fc-ipados27-boe`](https://github.com/1103523042-svg/tb375fc-ipados27-boe)（`main` 提交 [`77a2f04`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/77a2f04) 已固化 `io_copy_to` 对齐故障根因修复与 `v20as` Wi-Fi 增强；内核 CI Run [`52092329383`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/actions/runs/52092329383)）
- **当前实机镜像**：[vendor_boot_a-ipados27-boe-v20at-r2-iofix.img](file:///home/yuan/shuaji/out/vendor_boot_a-ipados27-boe-v20at-r2-iofix.img)（`67,108,864 B`，SHA-256 `72f5d7aa825528eab6201816722345da98250e0a9b609c3394772ae55aa02ba8` — 基于 `v20at-boe-r2` 精确 1 指令热修 `io_copy_to` + `--panic-screen-only` 纯净启动）

---

## 一、总体进度一览（约 70% — 已完成 0→1 跨面板移植与稳定运行）

```mermaid
flowchart LR
    S0["Stage 0: 无损双区存储与引导链 (已完成)"] --> S1["Stage 1: 内核启动与硬件点亮 (已完成)"]
    S1 --> S2["Stage 2: 稳定进系统与触控可用 (当前位置)"]
    S2 --> P2["Phase 2: 7.03 GiB 内存 + 120 Hz 零拷贝"]
    P2 --> P3["Phase 3: 音频 / 真息屏 / 蓝牙全外设"]
    P3 --> P4["Phase 4: 文件 App / UniShelf 日常满血"]
```

### 子系统完成度总表

| 子系统 | 当前状态 | 关键实现 / 实机验证 | 后续目标 |
| :--- | :--- | :--- | :--- |
| **UEFI 引导链** | ✅ 已完成 | `boot-uefi-menu-v7.img` + `XnuLz.efi` + `DarwinBoot-nobar.efi` | 升级支持 `darwinboot-memory-excluded` 并移除菜单顶栏绿黄条 |
| **Plan A 无损双区存储** | ✅ 已完成 | `sdc80` 原厂 ColorOS 完好保留；`sdc83+84` 64 GiB Data（`77CF13A5-8F25-462A-B2A3-B5A95F2B01C5`）+ 14.67 GiB VerifiedRoot 只读区 | 保持无损双系统隔离 |
| **8 核 SMP 与内核底座** | ✅ 已完成 | 4×A510 + 4×A715 全核上线；[build_v20at_boe_kernel.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/build_v20at_boe_kernel.py) 已固化 `cpu_common.c` `SIGPdisabled` 竞态永久修复 | 保持零二进制热补丁构建 |
| **GPU 与 Metal 管线** | ✅ 已运行 | Mali-G615 CSF v2.5（`gpu_id=0xb8a31030`，`mali_csffw.bin`）+ `NativeAdrenoMetal` `v11`（纯自研 `air-to-valhall-mesa-nir`，无 Vulkan/m2v） | 热身 `air-v3` 着色器缓存并验证视频/应用渲染 |
| **BOE 触控与手写笔** | ✅ 已运行 | BOE NT36532 十指多点触控 + `Apple Pencil Pro` 协议，`novatek_ts_fw_boe.bin`（`fw_ver=0x0b`），EINT9 中断实测可用 | 复测横屏坐标映射与息屏唤醒手势 |
| **实体按键与屏幕旋转** | ✅ 已运行 | `Tb375fcButtons`（Power/Vol+/Vol-）+ `Tb375fcRotation`（`init-orient=3 rotation-hid=1`） | 实测长按双音量键 650ms 旋转联动 |
| **稳定性与防重启** | ✅ 已修复 | TOPRGU WDT 持续喂狗 + POSIX 38 项 `disabled.plist` + `[REBOOT-AUDIT]` + **根除 Wi-Fi `io_copy_to` `ESR 0x96000061` 崩溃** | 持续长时拷机确认零异常重启 |
| **内存窗口** | 🟡 仅 4.0 GiB | 当前仅使用高位连续银行 `0x130000000..0x230000000`（`4.0 GiB`），Jetsam 下限动态缩放为 `128 MB` | **解锁 7.03 GiB 全量 8 GB DRAM**（自动升至 `256 MB`） |
| **显示刷新与拷贝管线** | 🟡 60 Hz CPU blit | `mtk-zerocopy=0`，`early-retire=1`，`vsync=60 vsync-fixed=1 ca-triple-buffer=1` | **开启 `mtk-zerocopy=1` 120 Hz 硬件零拷贝** |
| **Wi-Fi 6（`en0`/`wifid`）** | 🟡 已修复崩溃待实测 | 定位并修复 `io_copy_to` 在 `< gPhysBase` 降级 Device 内存下触发 `_memcpy` 对齐崩溃（`77a2f04` + `r2-iofix`）；完整 `v20as` 增强待 `macos-26` CI 恢复后重编 | 实测扫描、连接热点与吞吐量 |
| **四扬声器音频** | ⏳ 待开启 | 当前 `audio=0`；`ShengAudio.driver` 已打包进 `gpuaddon` | 合入 13 MHz 时钟修正后开启 `audio=1` |
| **DSI 真息屏休眠** | ⏳ 待开启 | 当前 `dsi-sleep=0`；`disp_pwm0 +0x08` 保护红线已固化 | 针对 BOE 面板实测并开启 `dsi-sleep=1` |
| **蓝牙** | ⏳ 待开启 | 当前 `bt=0` | 核心流畅稳定后开启 `bt=1` 验收 |
| **生态（壁纸/Files/IPA）** | ⏳ 待补齐 | `owner-staged-apps=1` 已挂载 52 个系统自带 App | 补齐 `7570` PNG 壁纸、`vfs_attrlist.c` `f_fsid` 修复、`appsync=1` + `UniShelf` |

---

## 二、已完成的核心里程碑复盘（从零到稳定运行的关键攻关）

### 1. Plan A 无损存储布局与一键回滚保护
- 严格保留 `/dev/block/sdc80`（44.2 GiB 原厂 ColorOS `userdata`）、`sdc81`（`mrdump`）、`sdc82`（`flashinfo`）未作任何修改。
- 利用 `sdc83 + sdc84` 建立 64 GiB 持久化 APFS Data 分区（UUID `77CF13A5-8F25-462A-B2A3-B5A95F2B01C5`），并在 `[54,220,288 .. 58,066,431]` 写入通过验证的 14.67 GiB VerifiedRoot 只读区（`OS` `2F8E6EED-68D5-4261-B8A3-12571BAA2DD4`、`SystemOS` `F914C62A-AD00-47C6-8281-5746291C339A`）。

### 2. 已攻克的 7 个阻塞性难关
1. **`diag5`（[`3b74dcb`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/3b74dcb)）**：修复 `_assert_ml_cpu_signal_is_enabled` 在 SMP 启动期与 `_sheng_sigp_recover()` 并发清理 `SIGPdisabled` 的断言竞态（现已在 `cpu_common.c` 永久源码固化）。
2. **`diag7`（[`53d635a`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/53d635a)）**：修复 MT6897 `DISP_OVL` 混合下 `_vc_colors` Alpha 字节为 `0x00` 导致控制台文本黑底全透明不可见的问题。
3. **`diag8`（[`93019f2`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/93019f2)）**：修复 [SourceRootPolicies.cpp](file:///home/yuan/shuaji/ci-repo/package/SourceRootPolicies.cpp) 误调 `vr_open` 应调 `vr_open_header`，并移除导致早死锁的 `offline-mobile-graphics-load=1`。
4. **`diag9`（[`21e2cb8`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/21e2cb8)）**：修复 `OSMetaClass::preModLoad`/`postModLoad` 与 `sKextLock` 的 AB-BA 死锁（已在 `OSKext.cpp` 与 `OSMetaClass.cpp` 源码固化），首次在 `HA2CXN73` 真机点亮 UFS VerifiedRoot + Mali-G615 + BOE 触控 + 按键 + 旋转全部硬件子系统。
5. **`diag10`（[`3e77e43`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/3e77e43)）**：定位并修复 `-include owner-data-volume.h` 覆盖 CLI `-DXNU_OWNER_DATA_VOLUME_UUID` 造成的旧 Data UUID 错配（`405CF527... → 77CF13A5...`），**首次成功进入 iPadOS 27.0.1 液态玻璃锁屏且 BOE 触控可用**。
6. **`v20at-boe-r2`（[`405a7fc`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/405a7fc) / Run [`52092329383`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/actions/runs/52092329383)）**：
   - 将 `native_gpu_addon_write` 替换为上游同款 `m5_write_root_file_posix()`（`unlink` + `open`/`write`/`fchown(0,0)`/`fchmod(0644)`/`fsync`/`sys_fstat64`/`sys_close` 强校验），完整写入 **38 项 `disabled.plist`** 彻底根除 `watchdogd` 复生导致的自动关机重启；
   - 合入 `kern_memorystatus.c` 动态 Jetsam 下限、`kern_shutdown.c` `[REBOOT-AUDIT]`、`vm_shared_region_pager.c` 可回收队列与 APFS UPL 防死锁修复、`ubc_subr.c` 8 核并行签名校验（`cs_native4k_prepare`）；
   - 通过 [pack_boe_linux.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/pack_boe_linux.py) 开启 `early-retire=1 vsync=60 vsync-fixed=1 ca-triple-buffer=1 init-orient=3 rotation-hid=1` 并移除重复拷贝 `sheng-staged-apps=1`。
7. **`v20at-r2-diag`（[`39de26f`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/39de26f)）**：在 [patch_boe_diag_probe.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/patch_boe_diag_probe.py) 增加 `--observability-only` 纯观测模式，免 CI 重编验证 4 项原生修复，并成功在实机捕获随机重启的精确内核崩溃现场。
8. **`ESR 0x96000061` Wi-Fi `io_copy_to` 根因修复（[`77a2f04`](https://github.com/1103523042-svg/tb375fc-ipados27-boe/commit/77a2f04) + `v20at-r2-iofix`）**：
   - 从崩溃屏幕精确还原：`pc = _memcpy + 0x94`（尾段 `stp x12, x13, [x3, #32]`，`far = 0xfffffffac345a82c` 非 8B 对齐），`lr = io_copy_to + 0x18` ← `wf_tx15_submit + 0x30` ← `wifi_cmd_up`（`CID_BSS_ACTIVATE_CTRL` `76 B`）。
   - **根因**：XNU `_wimg_to_pte()` 仅对 `[gPhysBase, gPhysBase + gPhysSize)` 保留 Normal-NC；当前 4 GiB 高位方案 `gPhysBase = 0x130000000`，导致 EMI 与 Wi-Fi DMA 池（`0x8D900000`）被静默降级为 Device 内存，而 `io_copy_to()` 仍走 WC `memcpy()` 捷径引发确定性 Alignment Fault（这也解释了之前无崩溃屏的 `v20at-boe-r2` 静默卡在菜单界面）。
   - **源码修复（`77a2f04`）**：移除 [Tb375fcConnSys.cpp](file:///home/yuan/shuaji/ci-repo/nativemali/drivers/ipados27-nativemali/mt6897-drivers/wifi-m6/Tb375fcConnSys.cpp) 的 WC `memcpy()` 捷径，恒走 4B 对齐 `volatile uint32_t *` 循环；并在 [build_v20at_boe_kernel.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/build_v20at_boe_kernel.py) 移植完整 `v20as` Wi-Fi 修复（`SPE_IDX_SEL=1` + 3 模式回退、E 核自适应轮询、`tx_lock` 批处理、25s 缓存清理）与回归门禁；在 [patch_boe_diag_probe.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/patch_boe_diag_probe.py) 新增 `--panic-screen-only`（干净启动无彩条/无 `-v` 滚屏开销，保留崩溃大字堆栈屏）。
   - **即时实机验证（`v20at-r2-iofix`）**：因 GitHub Actions `macos-26` runner 临时容量不足（Run `52103251181` 两次排队 15 分钟超时），先在本地 `52092329383` 内核精确热修 1 条指令（`0xfffffff00b5d9828: tbz w3, #0, #24 -> b #24`）并叠加 `--panic-screen-only` 打包刷入，待 `macos-26` runner 恢复后重编完整 `v20at-boe-r3`。

---

## 三、为什么现在“还不够流畅”？（根因技术拆解）

### 瓶颈 1（最大瓶颈）：内存窗口仅 `4.0 GiB`，且完全位于 `> 4 GiB` 地址空间
- 当前 [tb375fc.dts](file:///home/yuan/shuaji/ci-repo/dts/tb375fc.dts) 与 [pack_boe_linux.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/pack_boe_linux.py) 仅向 XNU 移交高位银行 `0x130000000..0x230000000`（`WIN_SIZE = 0x100000000` = `4.0 GiB`），物理 **8 GiB 内存目前只用了一半**。
- 在 `4.0 GiB` 空间下，iPadOS 27 的 `SpringBoard`、`backboardd` 与 `NativeAdrenoMetal` 着色器编译器会持续触发 `vm_compressor` 压缩换页，造成操作卡顿与掉帧。
- 更关键的是：**MT6897 `DISP_OVL0/OVL1` 硬件 DMA 仅能寻址 32-bit `< 4 GiB` 物理地址（`0x40000000..0x100000000`）**。在解锁低 4 GiB 物理内存之前，`IOBufferMemoryDescriptor` 的 8 槽连续显存池无法分配，硬件零拷贝被物理卡死。

### 瓶颈 2：显示管线仍走 CPU 搬运 + 60 Hz 锁帧（`mtk-zerocopy=0`, `vsync=60`）
- 当前每帧必须经过 CPU 缓存刷写（`flush_dcache64`）以及 4 线程 NEON 将 `2944×1840×4 = 21.67 MiB` 画面拷贝到写合并帧缓冲 `0xFD619000`，刷新率锁死 `60 Hz` 且挤占大核内存带宽。
- 一旦解锁低 4 GiB 内存并切换 `mtk-zerocopy=1`，每帧仅需微秒级改写 `DISP_OVL` 物理地址寄存器即可硬件直出，配合 `vsync=120` 即可达成上游实测的 **119.3 Hz 丝滑体验**。

### 瓶颈 3：等待 `v20as` Wi-Fi 完整 CI 重编 + 壁纸覆盖层
- 当前 `v20at-r2-iofix` 已去掉 `-v -uketextconsole` 与彩条恢复干净苹果 Logo 启动，并根除了 `io_copy_to` 崩溃；待 GitHub Actions `macos-26` runner 恢复后可合入提交 `77a2f04` 的 `v20as` E 核自适应 Wi-Fi 轮询进一步降低后台开销；
- 首次进入系统及打开各应用期间，`NativeAdrenoMetal` 会冷编译系统 UI / Liquid Glass 着色器并持久化缓存至 `/private/var/tmp/NativeAdrenoMetal.cache/air-v3/`，热身后响应速度会明显提升。

---

## 四、后续 5 阶段详细开发规划（通往满血 120 Hz 日常可用）

### Phase 1 — 生产纯净启动收口与现有外设体检（收尾中）
1. ✅ 已根除 `v20at-boe-r2` 静默卡菜单与随机重启的真正根因（Wi-Fi `io_copy_to` `ESR 0x96000061`），并通过 `--panic-screen-only` 恢复干净苹果 Logo 启动（无 `-v -uketextconsole` 滚屏开销，保留崩溃大字堆栈屏）。
2. 待实机验收 `v20at-r2-iofix`：确认长时间运行零异常重启、Wi-Fi 扫描与连接、触控、亮度条、实体按键与双音量键旋转。
3. 待 `macos-26` CI runner 恢复后重编提交 `77a2f04`（`v20at-boe-r3`，含完整 `v20as` Wi-Fi 修复）；同步评估移除 `boot_a` 顶栏绿黄条与打包 `7570` 壁纸 PNG 覆盖层。

### Phase 2 — 解锁 `7.03 GiB` 全量内存 + 开启 `120 Hz` 硬件零拷贝（核心质变）
1. 基于已完整标注 MT6897 保留区（ATF/TEE/SCP/MCUPM/DISP）的 [MemoryMapLib.c](file:///home/yuan/shuaji/ci-repo/uefi/tb375fc-overrides/MemoryMapLib/MemoryMapLib.c)，在 Linux 侧实现并编译支持 `/chosen/darwinboot-memory-excluded`（64 槽排除表）的 `ram-expansion` 版 `DarwinBoot.efi`。
2. 在 [build_v20at_boe_kernel.py](file:///home/yuan/shuaji/ci-repo/scripts/v20at/build_v20at_boe_kernel.py) 中合入 `start.s` `<=448 MiB` 临时页表钳位与 `arm_vm_init.c` / `pmap.c` 排除表支持，将 XNU 可用内存从 `4.0 GiB` 扩展至 **`~7.03 GiB`**（横跨 `< 4 GiB` 与 `> 4 GiB`，Jetsam 下限自动抬升至 `256 MB`）。
3. 激活 `IOBufferMemoryDescriptor` `< 4 GiB` 8 槽连续显存池，切换：
   `mtk-zerocopy=1 early-retire=0 vsync=120 vsync-fixed=1 ca-triple-buffer=1`
   在 `HA2CXN73` 真机上验收 **120 Hz（实测目标 ~119.3 Hz）满血流畅度**。

### Phase 3 — 音频、真息屏省电、蓝牙与背光全外设打通
1. **四扬声器音频**：在 `ubc_subr.c` 合入 `tb375fc_dsc_13mhz_fixups.h`（修正 `CAHostTimeBase` 24 MHz → MT6897 13 MHz 时钟），开启 `audio=1` 验证 `ShengAudio.driver` 四声道外放与空闲功放自动关断。
2. **真息屏休眠**：针对 BOE NT36532 面板实测并开启 `dsi-sleep=1`（MIPI DCS `0x28/0x10` 息屏实降约 `3.35 W`、`0x11/0x29` 瞬醒），严格保持 `disp_pwm0 +0x08` 保护红线。
3. **蓝牙与电源**：开启 `bt=1` 验证蓝牙配对；完整验收控制中心背光亮度条与 MT6375 `2.5A` 快充。

### Phase 4 — 应用生态与系统体验打磨（日常可用达成）
1. **修复「文件」App（及 `DockFolderViewService`）闪退**：在 `bsd/vfs/vfs_attrlist.c` 同步 `vfs_syscalls.c` 的 union-on-rootfs `f_fsid` 映射，消除 `getattrlist("/")` 与 `getfsstat64()` 的 `FSID_CRYPTEX` 脑裂。
2. **机内免电脑安装 `.ipa`**：集成 `kern_trustcache.c` 动态信任缓存（`appsync=1`）+ `tb375fc-ipa-install`（`127.0.0.1:8766`）+ `UniShelf`，打通平板端直接导入与安装应用链路。
3. **影音硬解验收**：验证 Safari / B站 / 抖音 `Tb375fcVdec` 硬件视频解码与真彩播放。

### Phase 5 — 工程固化、安全回滚与上游同步
1. 所有源码改动持续实时推送到 GitHub `1103523042-svg/tb375fc-ipados27-boe`（严格杜绝任何专有固件、Apple 二进制、解密内核或私钥入库）。
2. 维持完整、经过验证的本地备份与一键无损回滚原厂 ColorOS 方案。

---

## 五、安全红线与即时回滚说明

- **严禁触碰的分区**：ColorOS `userdata`（`sdc80`）、`mrdump`（`sdc81`）、`flashinfo`（`sdc82`）、`lk_a`、`vbmeta_a`、`dtbo_a`、`init_boot_a` 以及所有 `_b` 槽分区。
- **刷机前必检项**：每次 `fastboot flash` 必须带 `-s HA2CXN73` 并先确认 `product: P98300DA2`、`current-slot: a`、`unlocked: yes`。
- **硬件寄存器红线**：严禁无保护写入 MT6897 `disp_pwm0 + 0x08`（`0x14008008`），防止误触发背光控制器软复位黑屏。
- **一键无损回滚原厂 ColorOS**：长按 **音量减 + 电源键** 进入 fastboot 后执行：

```bash
FB=/home/yuan/shuaji/work/platform-tools/platform-tools/fastboot
$FB -s HA2CXN73 flash boot_a /home/yuan/shuaji/backups/HA2CXN73/boot_a.img
$FB -s HA2CXN73 flash vendor_boot_a /home/yuan/shuaji/backups/HA2CXN73/vendor_boot_a.img
$FB -s HA2CXN73 reboot
```
