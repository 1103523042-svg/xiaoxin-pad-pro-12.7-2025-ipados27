# Lenovo Xiaoxin Pad Pro 12.7 (2025) / TB375FC（BOE 屏幕）— iPadOS 27.0.1（24A446）

> **当前总体进度：约 70%（已完成 0→1 跨面板移植与稳定进系统运行）**  
> 在联想小新 Pad Pro 12.7 2025（`TB375FC` / `P98300DA2`，MT6897 天玑 8300，8+256，**BOE 京东方 `nt36532_dsi_vdo_144hz_boe_lcm_drv` 2944×1840**）上，已完成 UFS 4.0 VerifiedRoot + 8 核 SMP + Mali-G615 NativeMetal v11 + BOE 十指触控 + 实体按键/旋转全部点亮，**已成功启动并稳定运行 iPadOS 27.0.1 液态玻璃系统（已根治 `watchdogd` 自动重启）**。  
> 下一步主攻 **解锁 7.03 GiB 全量 8 GB 内存 + 120 Hz 硬件零拷贝（`mtk-zerocopy=1`）**。

---

## 实机里程碑展示

| iPadOS 27.0.1 液态玻璃锁屏（触控可用） | 苹果启动 Logo | 硬件子系统全点亮控制台日志 |
| :---: | :---: | :---: |
| ![iPadOS 27.0.1 Lock Screen](docs/images/03-ipados27-lockscreen.jpg) | ![Apple Boot Logo](docs/images/02-apple-boot-logo.jpg) | ![Hardware Bring-up Console](docs/images/01-hardware-bringup-console.jpg) |
| BOE 面板成功进入液态玻璃锁屏与登录页 | 跳过调试控制台后直接显示苹果 Logo | UFS VerifiedRoot、Mali-G615、BOE NT36532 触控与按键全部就绪 |

---

## 硬件规格与子系统进度

- **SoC**：MediaTek MT6897 / MT8792（天玑 8300：4×Cortex-A510 `cpu0..3` + 4×Cortex-A715 `cpu4..7`）
- **GPU**：ARM Mali-G615 MC5（Valhall CSF v2.5，`gpu_id=0xb8a31030`，纯自研 `NativeMetal-on-Mali-G615 v11`）
- **屏幕/触控**：BOE `nt36532_dsi_vdo_144hz_boe_lcm_drv`（`2944×1840`，扫描输出帧 1 @ `0xFD619000`）
- **存储/内存**：8 GiB LPDDR5X + 256 GiB UFS 4.0（Plan A 无损双系统布局，保留原厂 ColorOS `userdata`）
- **目标系统**：iPadOS 27.0.1（Build `24A446`，`iPad17,3` / `J820AP`，`arm64e`，`xnu-12377`）

| 子系统 | 状态 | 说明 |
| :--- | :--- | :--- |
| UEFI 引导链 & Plan A 无损双区存储 | ✅ 已完成 | `boot-uefi-menu-v7` + `XnuLz.efi` + `DarwinBoot`；保留原厂 ColorOS |
| 8 核 SMP + 内核底座 | ✅ 已完成 | 已永久修复 `cpu_common.c` `SIGPdisabled` 竞态与 `OSKext`/`OSMetaClass` 死锁 |
| Mali-G615 GPU + NativeMetal v11 | ✅ 已运行 | `air-to-valhall-mesa-nir`，零 Vulkan / 零 `m2v` 依赖 |
| BOE NT36532 十指触控 & Pencil 协议 | ✅ 已运行 | EINT9 中断实测可用，本地注入 `novatek_ts_fw_boe.bin` |
| 实体按键 & 旋转 | ✅ 已运行 | Power/Vol+/Vol- + `init-orient=3 rotation-hid=1` |
| 稳定性与防重启 | ✅ 已修复 | TOPRGU WDT + POSIX 38 项 `disabled.plist`（拦截 `watchdogd`）+ `[REBOOT-AUDIT]` |
| 内存窗口 | 🟡 4.0 GiB | 当前仅用高位 `0x130000000..0x230000000`，待解锁 **7.03 GiB** |
| 显示管线 | 🟡 60 Hz CPU blit | `mtk-zerocopy=0 early-retire=1 vsync=60`，解锁低 4 GiB 后升 **120 Hz 零拷贝** |
| Wi-Fi 6 / 音频 / 息屏休眠 / 蓝牙 | 🟡/⏳ | Wi-Fi 内核已加载待联网验收；音频、BOE `dsi-sleep=1`、蓝牙分阶段开启 |

完整技术复盘、**“为什么目前还不够流畅”的三大根因拆解**以及 **5 阶段后续路线图** 请阅读：👉 **[docs/PROGRESS-AND-ROADMAP.md](docs/PROGRESS-AND-ROADMAP.md)**。

---

## 仓库结构

```text
.
├── docs/
│   ├── PROGRESS-AND-ROADMAP.md   # 总体进度、根因拆解与 5 阶段后续规划
│   └── images/                   # 实机里程碑照片（已剥离 EXIF）
├── scripts/v20at/
│   ├── build_v20at_boe_kernel.py # BOE 面板 XNU 24A446 内核构建与验证脚本（含 DMCA-clean 占位符）
│   ├── pack_boe_linux.py         # 纯 Linux vendor_boot_a 打包与 5 项全链路校验脚本
│   ├── patch_boe_diag_probe.py   # 纯观测模式（--observability-only）彩条/异常/控制台探针
│   └── patch_fw_const.py         # 本地固件占位符生成与操作者本机回填工具
├── patches/xnu-12377/            # XNU 12377 适配补丁序列
├── package/                      # VerifiedRoot 策略解析、UFS 与板级桩代码
├── dts/ & soc/mt6897/            # 设备树（tb375fc.dts / mt6897.dtsi）
├── uefi/                         # XnuLzPkg 与 MemoryMapLib / DarwinBoot 覆写参考
├── nativemali/                   # NativeMetal-on-Mali-G615 v11 驱动、编译器与用户态组件源码
└── .github/workflows/            # macOS-26 CI 构建工作流（仅输出收件人公钥加密产物）
```

---

## 构建与复现概览

1. **云端/macOS CI 内核构建**（详见 `.github/workflows/m2-kernel-v20at-boe.yml`）：
   - 自动拉取固定版本的 `UniXNU/UniXNU` 与 `24A446` 构建输入，调用 `scripts/v20at/build_v20at_boe_kernel.py` 编译含确定性非零占位符的内核，并使用操作者公钥加密输出。
2. **操作者本机注入闭源固件与打包（Linux）**：
   - 使用操作者私钥解密 CI 产物，通过 `scripts/v20at/patch_fw_const.py patch-kernel` 回填本机提取的 `mali_csffw.bin` 与 `novatek_ts_fw_boe.bin`。
   - 调用 `scripts/v20at/pack_boe_linux.py` 生成 64 MiB `vendor_boot_a` 镜像，并通过内外 FAT `fsck.fat -n`、`LzmaDec.c`、`DarwinBoot.c` C 校验和 `test-kernel-parser.py`。
3. **刷机安全红线**：
   - 仅刷写 `vendor_boot_a`，严禁触碰原厂 ColorOS `userdata`、`mrdump`、`flashinfo`、`lk_a`、`vbmeta_a`、`dtbo_a`、`init_boot_a` 与 `_b` 槽；严禁无保护写入 MT6897 `disp_pwm0 + 0x08`（`0x14008008`）。

---

## 开源合规与致谢

- 本仓库源代码遵循 **`BSD-2-Clause-Patent`** 协议（见 [LICENSE](LICENSE) 与 [NOTICE.md](NOTICE.md)）。
- **本仓库不包含任何 Apple 专有文件/IPSW 成员、MediaTek/Novatek 闭源固件二进制、解密内核镜像、分区备份或私钥。**
- 上游致谢：[UniXNU/UniXNU](https://github.com/UniXNU/UniXNU)、[liimagination/UniXNU-tb375fc](https://github.com/liimagination/UniXNU-tb375fc)、`billyham07/UniXNU-tb375fc`、`UniXNU/UniXNU-sheng`、`UniXNU/VerifiedRoot` 与 `Allenwdk/UniXNU-uke`。
