# 许可与第三方组件说明

本扩展的原创代码（后端 `backend/*.py`、前端 `ui/*`、脚本）基于 `zh8416/xiaomi-nas-plugin` 的 `plugins/iscsi`（作者 zh8416）移植改造，采用 **GPL-3.0-or-later**（随包 `LICENSE` 为 GPL-3.0 全文，按第 14 条允许采用后续版本）。

## 随包二进制

本机内核未编译 `CONFIG_TARGET_CORE`，无法使用 Linux LIO/targetcli，因此随包分发用户态 tgt 以及其 musl 动态加载器。这些二进制未做源码修改，按各自上游许可分发：

| 文件 | 用途 | 许可 | SHA-256 |
|---|---|---|---|
| `backend/bin/tgtd` | 用户态 iSCSI Target 守护进程（tgt 1.0.98） | GPL-2.0-or-later（Alpine 打包标为 GPL-2.0-only） | `92628eac633fe68762e80329908576dbf067b79c351b3bb49ece63efaee9c2be` |
| `backend/bin/tgtadm` | tgt 管理工具（tgt 1.0.98） | GPL-2.0-or-later（Alpine 打包标为 GPL-2.0-only） | `36bc4fa03065d3fe1edff02881955af1f717db84c952f55d2f43213caa6ac6e1` |
| `backend/bin/ld-musl-aarch64.so.1` | musl libc 动态加载器（1.2.4_git20230717） | MIT License | `bf03a0c3e4651af12450e6cc92a777658ac3d5f28469774c0c704e71947ca06f` |

### 源码出处与构建环境

- **tgt 1.0.98**：上游源码 https://github.com/fujita/tgt/tree/v1.0.98 （发布包 `https://github.com/fujita/tgt/archive/refs/tags/v1.0.98.tar.gz`）。
- **构建配方**：参照 Alpine Linux aports 的 `community/scsi-tgt/APKBUILD`（含 `ldflags.patch`、`reg.patch`），地址 https://gitlab.alpinelinux.org/alpine/aports/-/tree/3.19-stable/community/scsi-tgt 。
- **构建环境**：Alpine Linux 3.19 aarch64（musl 1.2.4_git20230717，GCC 13.2.1_git20231014）。二进制内嵌的 `.comment` 与路径字符串可复核：`GCC: (Alpine 13.2.1_git20231014) 13.2.1 20231014`、`/home/buildozer/aports/main/musl/src/83b858f83b658bd34eca5d8ad4d145f673ae7e5e`。因 Alpine 3.19 官方 `scsi-tgt` 包版本为 1.0.89，本插件随包二进制是在该环境下按上述配方编译的 1.0.98 版本。
- **musl 加载器**：来自 Alpine Linux 3.19 `main/musl` 包（musl 1.2.4_git20230717，https://gitlab.alpinelinux.org/alpine/aports/-/tree/3.19-stable/main/musl ，上游 https://musl.libc.org/ ）。设备系统为 glibc，`tgtd-start.sh` 显式通过该加载器启动 musl 链接的 `tgtd`。

上述二进制的许可文本与版权声明以其上游项目为准。完整源码可通过上述 tag / aports 分支取得。
