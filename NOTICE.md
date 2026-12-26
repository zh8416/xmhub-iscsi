# 许可与第三方组件说明

本扩展的原创代码（后端 `backend/*.py`、前端 `ui/*`、脚本）基于 `zh8416/xiaomi-nas-plugin` 的 `plugins/iscsi`（作者 zh8416）移植改造，采用 **GPL-3.0-or-later**（随包 `LICENSE` 为 GPL-3.0 全文，按第 14 条允许采用后续版本）。

随包分发的 ARM64 原生二进制来自上游项目，未做源码修改，按其原许可分别适用：

| 组件 | 用途 | 许可 | 来源 |
|---|---|---|---|
| `tgtd`、`tgtadm`（tgt 1.0.98） | 用户态 iSCSI Target 与管理工具 | GPL-2.0-or-later（上游 tgt 项目） | https://github.com/fujita/tgt |
| `ld-musl-aarch64.so.1`（musl libc） | 上述 musl 链接二进制的动态加载器 | MIT License | https://musl.libc.org/ |

上述二进制的许可文本与版权声明以其上游项目为准。本机内核未编译 `CONFIG_TARGET_CORE`，因此不能直接使用 Linux LIO/targetcli，必须随包携带用户态 tgt。

SHA-256 摘要可在首次发布时记录于此，便于机主核对随包二进制完整性。
