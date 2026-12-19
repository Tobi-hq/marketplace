# InstaADE · InstaBox for Tobi（0.5.0）

> **语言：** [English](README.md) · 简体中文

独立的 Tobi Stable Tier v1 插件（`tobi-official/instaade`）。以 [InsForge/instaADE](https://github.com/InsForge/instaADE/tree/45e8064ac565a428a2c610973d5ccc9cc3ed8328) 的 Instabox v1 接口及机器生命周期为基础，使用 Python 和 Tobi SDK 重写。MIT 许可见 [LICENSE](LICENSE)。

## 核心特性

- **中英双语 WebView 控制台（`locales/*.yaml`）**：自动跟随 Tobi Desktop 语言设置（`tobi:context`），并在顶栏提供一键 `EN / 中文` 切换按钮。所有界面文案按语言拆分存放在 `locales/en.yaml` 与 `locales/zh-CN.yaml`，无需构建步骤即可直接编辑维护。
- **新建对话直接选择机器（Tobi `0.1.9+`）**：支持 `SandboxBackend.list_targets`，可在新建对话沙箱选择器与 Automations `sandbox_config` 中直接列出并选择 InstaBox 机器（名称、运行状态、规格）。
- **云机器交互终端 PTY（Tobi `0.1.7+`，macOS/Linux）**：通过 `POST /v1/machines/{id}/ssh-tokens` 签发 1 小时短效 SSH token，使用 `ssh-keyscan` 校验 `hostKeyFingerprint` 指纹钉扎，关闭/卸载时自动撤销 token。
- **快路径会话创建与原生检查点**：单次往返远程健康检查（60 秒缓存）、单命令原生 Git 检查点、非 Git 目录平滑降级。
- **左栏完整观测控制台**：
  - **实例卡片与硬件/磁盘扩容**：选用、启动、暂停、恢复、重命名、停止、删除及按模板/规格新建机器；支持运行中直接在线扩容 `/data` 磁盘（免重启）以及停机状态下调整 CPU/内存规格（按工作区 `allowedSpecs` 与 `maxDiskGiB` 上限校验）。
  - **实时状态监控**：只读固定脚本每 5 秒采样 CPU、内存、磁盘、负载、运行时长与 RSS 前 8 进程，绘制 90 次采样趋势图。
  - **端口转发管理**：通过官方 `instabox port-forward` 建立仅监听 `127.0.0.1` 的私有 SSH 隧道，不发布公网 URL。
  - **文件同步进度**：实时观测 Tobi Core `core_fallback` 代理读写与删除，内置敏感路径拦截（`.git`、`.venv`、`.ssh`、`.aws`、`.gnupg`、`.env`、`.npmrc` 等）。
  - **交互式拓扑图与实时日志**：可拖拽/缩放的 SVG 拓扑图、有界实时日志流以及 `remote_root` 下远程日志文件末尾 32 KB 追踪。

## 安装与第一次连接

1. **安装插件**：
   - **Tobi Desktop**：打开 **插件 → 插件市场（Marketplace）**，点击 **同步（Sync）**，搜索 `InstaBox` 或 `instaade` 并点击 **安装**。
   - **Tobi CLI**：
     ```bash
     tobi marketplace sync
     tobi plugin install tobi-official/instaade
     ```
2. **配置密钥**：在 **设置 → 插件 → InstaADE · InstaBox** 中保存 [InstaBox](https://instabox.sh) 的 `INSTABOX_API_KEY`（不要发到聊天中），然后执行 `/reload` 或重启 Tobi。
3. **打开控制台**：点击左栏 **InstaBox**，刷新列表并选用一台运行中的 Linux 机器（需包含 `bash`、`python3`；查看版本差异需 `git`）。
4. **新建云端对话**：选择 `instabox` 沙箱与「完全访问」，默认远程目录为 `/data/workspace`。

## 命令

```text
/instabox list
/instabox templates
/instabox create demo [模板ID]
/instabox use 机器ID
/instabox rename 机器ID 新名称
/instabox resize 机器ID [--size VCPUS:MEM_MIB] [--disk GIB]
/instabox suspend 机器ID
/instabox resume 机器ID
/instabox stop 机器ID --confirm
/instabox start 机器ID
/instabox delete 机器ID --confirm
```

## 本地端口映射

1. 在运行 Tobi 的电脑上安装官方 InstaBox CLI（如 `npm install -g instabox`），确认 `instabox port-forward --help` 支持 `--address`。
2. 如 Desktop 未继承终端 PATH，在插件设置 `instabox_cli` 填入官方二进制绝对路径（Windows 请选原生 `.exe` 而非 `.cmd`）。
3. 在沙箱内启动服务监听 `127.0.0.1`，然后在左栏 **InstaBox → 端口转发管理** 或右侧检查器添加映射。

## 多语言维护（`locales/`）

界面文案按语言独立存放在 YAML 文件中：
- `locales/en.yaml` — 英文
- `locales/zh-CN.yaml` — 简体中文

直接编辑对应 YAML 文件并重载插件即可生效，无需前端打包。

## 验证

```bash
PYTHONPATH="plugins/instaade/src:$(tobi plugin sdk-path)" pytest plugins/instaade/tests -v
ruff check plugins/instaade/
```
