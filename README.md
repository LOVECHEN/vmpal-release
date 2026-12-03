# vmpal-release

**VMPal 官方安装包自动镜像 (macOS dmg + Windows exe + Linux AppImage → Releases) | Automated mirror of official VMPal installers.**

每天由 GitHub Actions 检查 [vmpal.com](https://vmpal.com/download) 的官方下载端点，发现新版本即下载官方原版安装包、计算 SHA-256，发布为一个 GitHub Release。**官方原版，未经任何修改，逐字节镜像**，仅作版本归档 / 离线留存。

浏览已镜像的版本：[GitHub Releases](../../releases)。

## 覆盖平台

| 平台 | tag 前缀 | 资产 |
|---|---|---|
| macOS (universal) | `macos-v` | `VMPal.dmg` |
| Windows | `windows-v` | `VMPalSetup.exe` |
| Linux (arm64 + x86_64) | `linux-v` | `VMPal-aarch64.AppImage`, `VMPal-x86_64.AppImage` |

每个 Release 内含官方安装包 + `SHA256SUMS.txt`。Releases 页面按**真实发布时间倒序**(最新版在最上),三个平台按实际发版日期交错排列——每个 Release 的时间取自官方安装包的 `Last-Modified`(与官方 changelog 的发布日期逐一吻合)。macOS 最新版标记为仓库的 **Latest** 置顶。按系统筛选可用 tag 前缀(`macos-` / `windows-` / `linux-`)或 workflow 的 `platform` 选项。

---

> Unaffiliated with TablePlus / VMPal. Binaries are the unmodified official builds, redistributed for archival / offline use.
