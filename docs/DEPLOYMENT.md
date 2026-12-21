# SourceNote 部署与开发指南

本文档包含本地运行、环境变量、前端构建与通用部署说明；仓库地址与项目简介见 [README](../README.md)。

## 1. 环境要求

- Python 3.10+（推荐 3.11）
- `ffmpeg`（音频抽取与语音转写）
- Google Chrome / Chromium（长图渲染与社区扫码需要，开启 CDP，默认 `http://127.0.0.1:9222`）
- 可选：Nginx（反向代理与上传大小限制）

## 2. 本地从零运行

```bash
git clone https://github.com/naturalsun12-design/SourceNote.git
cd SourceNote

# 1) 创建虚拟环境并安装 Python 依赖
python3 -m venv .venv
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# 2) 设置运行环境变量（按实际路径调整）
export WORKBENCH_BASE_DIR=/tmp/source-note-runtime
export WORKBENCH_DB="$WORKBENCH_BASE_DIR/data/workbench.db"
export WORKBENCH_CDP_BASE=http://127.0.0.1:9222
mkdir -p "$WORKBENCH_BASE_DIR/static/plugins" "$WORKBENCH_BASE_DIR/data"

# 3) 复制已构建的前端与插件
cp server_index.html "$WORKBENCH_BASE_DIR/static/index.html"
cp -r plugins/* "$WORKBENCH_BASE_DIR/static/plugins/"

# 4) 首次创建管理员账号（请替换为你的强密码）
cd server_app
python3 manage_users.py create-admin admin '<你的强密码>'

# 5) 启动后端
python3 -m uvicorn main:app --host 127.0.0.1 --port 8765
```

启动后访问 <http://127.0.0.1:8765/>。首次使用请登录管理员账号，在右上角「管理后台」配置 DeepSeek API Key 与社区共享 Cookie（敏感配置保存在后端 SQLite 中，不写入代码仓库）。

## 3. 环境变量

完整示例见 [`env.example`](../env.example)。

| 变量 | 说明 |
|---|---|
| `WORKBENCH_BASE_DIR` | 运行时根目录，包含 `static/`、`data/`、`outputs/`、`logs/`，需保证可写 |
| `WORKBENCH_DB` | SQLite 数据库路径（用户、任务、设置；不要提交到 Git） |
| `WORKBENCH_CDP_BASE` | 无头 Chrome DevTools Protocol 地址，默认 `http://127.0.0.1:9222` |
| `WHISPER_CACHE_DIR` | 可选，faster-whisper 模型缓存目录 |

## 4. 前端构建

仓库已包含构建产物 `server_index.html`（服务端版）与 `index.html`（静态预览版），快速开始无需重新构建。

### 构建服务端版

```bash
python3 build_server.py
# 生成 server_index.html，并注入 12 个插件清单
```

> `build_server.py` 会读取仓库外的示例素材文件（来自原作者本地工作目录）来注入演示数据；在干净克隆中直接运行可能因缺少示例素材而失败。普通使用者请直接使用仓库中已提交的 `server_index.html`；如需修改模板并重新构建，请按脚本中的路径自行准备示例素材。

### 构建静态预览版

```bash
python3 build_static_preview.py
# 生成单文件 index.html（内联示例数据，可离线打开；四类新来源在静态构建中保留界面预览）
```

如需发布静态预览，可将生成的 `index.html` 上传到任意静态托管服务。

## 5. 通用服务器部署示例

以下路径均为占位符，请替换为你自己的实际值；不要把真实服务器 IP、域名、管理员密码、DeepSeek API Key 或 Cookie 写入仓库。

1. 安装 Python 依赖：

   ```bash
   $WORKBENCH_BASE_DIR/venv/bin/pip install -r requirements.txt
   ```

2. 将 `server_index.html` 部署为 `$WORKBENCH_BASE_DIR/static/index.html`。
3. 将 `plugins/<id>/plugin.json` 同步到 `$WORKBENCH_BASE_DIR/static/plugins/<id>/`。
4. 将 `server_app/*.py` 同步到 `$WORKBENCH_BASE_DIR/app/`。
5. 如使用 Nginx，将 `client_max_body_size` 提升至 `320m`（视频上传 300MB、电子书 50MB）并 reload。
6. 将 `WORKBENCH_BASE_DIR`、`WORKBENCH_DB`、`WORKBENCH_CDP_BASE` 配入你的服务环境，重启后端服务与无头 Chrome 服务。

建议在服务端至少运行：

- 后端服务：FastAPI + Uvicorn，监听本地端口，由 Nginx 反向代理
- 无头 Chrome：开启 CDP，用于长图渲染与 B站 / 社区扫码登录
- Nginx：对外提供 HTTP / HTTPS 访问并限制上传体积

## 6. 备份与回滚

- 代码 / 前端发布前，建议将运行时的 `app/`、`static/` 与数据库备份到 `$WORKBENCH_BASE_DIR/backups/`。
- 回滚时，将备份中的 `app/`、`static/` 覆盖回 `$WORKBENCH_BASE_DIR/`，重启后端服务即可。
- 数据库改动采用新增 settings key 的方式，保持向前兼容；升级前仍建议同时备份 `workbench.db`。

## 7. 常见问题

- **长图渲染失败 / 扫码登录不可用**：确认 Chrome 已启动并开启 CDP，`WORKBENCH_CDP_BASE` 指向正确地址。
- **B站登录态显示 warn**：在 B站提取页或管理后台重新扫码登录；未登录时会尝试公开字幕 / faster-whisper 转写兜底。
- **视频 / 播客转写耗时较长**：CPU 环境下语速转写和长音频处理会较慢，任务采用全局串行执行。
- **社区抓取失败**：平台可能触发风控或页面改版，可更新共享 Cookie 或使用「粘贴正文」兜底。
- **扫描版 PDF 无内容**：当前不支持 OCR，请上传带文字层的 PDF 或转换后的文档。