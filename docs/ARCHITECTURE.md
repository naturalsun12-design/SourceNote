# SourceNote 架构与 API 说明

本文档保留了从 README 中下沉的架构、功能细节、插件规范、API 概览与已知限制。快速开始请先看仓库根目录的 [README](../README.md)。

## 1. 核心流程

```text
用户输入（链接 / 文件 / 正文）
        │
        ▼
  预检 / 上传校验（当前用户权限、配额、大小、时长）
        │
        ▼
  后台串行任务（按用户隔离 + 全局串行）
        │
        ├─ 字幕 / 语音转写 / 正文抓取 / 章节解析
        ├─ 证据归档（来源、定位信息、证据块编号）
        ├─ 统一后台模型笔记（7 类来源共用，失败时明确标注并回退抽取式）
        ├─ 验收评分（字数、压缩比、证据覆盖等）
        ├─ 无头 Chrome 渲染图文长图 PNG
        └─ 打包 Markdown / 原文 / 证据索引 / 评分 / ZIP
        │
        ▼
  任务中心：查看结果、下载产物、重跑、删除
```

每一份笔记中的观点都要求带 `[1]` 这类证据编号，可在结果页的「原文 / 转写稿」标签页回查。

## 2. 技术栈与模块

- **后端**：FastAPI + Uvicorn + SQLite
- **前端**：单文件 HTML + 内联 CSS / JavaScript，模板由 `server_template.html` 维护
- **内容处理**：yt-dlp、faster-whisper、feedparser、pypdf、BeautifulSoup、Pillow、qrcode、websocket-client、bcrypt
- **渲染 / 自动化**：Google Chrome / Chromium CDP（无头长图渲染与社区扫码登录）
- **AI 笔记**：OpenAI 兼容 Chat Completions 接口，默认 DeepSeek `deepseek-flash`（速度优先；可选 `deepseek-v4-pro`）

### 后端模块

| 模块 | 作用 |
|---|---|
| `server_app/main.py` | 路由、任务调度、登录 / 管理接口、任务结果与产物 |
| `server_app/auth_db.py` | SQLite 用户、会话、配额、设置与任务索引 |
| `server_app/content_service.py` | 录音 / 网页文章抓取、转写、证据与产物 |
| `server_app/rss_service.py` | RSS / Atom 解析、单篇回退抓取、RSS 证据归档 |
| `server_app/video_service.py` | yt-dlp（其他平台）、内置 B站公开 API 与抖音公开分享页的元数据 / 字幕探测、音频下载与转码、视频证据归档、B站评论归档 |
| `server_app/book_service.py` | EPUB / PDF / TXT / MD 解析、章节切分、书籍证据归档 |
| `server_app/community_service.py` | 社区平台识别、共享 Cookie、正文 / 评论抓取与粘贴兜底 |
| `server_app/community_qr_service.py` | 知乎 / 微博 / 小红书共享 Cookie 扫码登录与状态轮询 |
| `server_app/url_utils.py` | 从平台分享文案中提取干净 http(s) 链接（前后端一致规则） |
| `server_app/llm_service.py` | OpenAI 兼容模型笔记生成（含调控选项、长材料 map-reduce、引用校验）、任务内问答与改写、连接测试 |
| `server_app/note_options.py` | 笔记调控器选项定义、预设、归一化、长度预算与提示词指导生成 |
| `server_app/auto_note.py` | 抽取式笔记回退与证据组织 |
| `server_app/bili_service.py` | B站预检、登录态、环境自检；视频解析由内置 `video_service` 完成，不依赖仓库外脚本 |
| `server_app/render_long_image.py` | 无头 Chrome 渲染图文长图 |
| `server_app/manage_users.py` | 命令行管理脚本 |

### 用户体系与数据隔离

- 用户名 + 密码登录，密码使用哈希存储；Cookie 会话由后端校验。
- 注册默认邀请制；管理员可生成、停用邀请码或切换为开放注册。
- 每个用户拥有独立配额（默认 2GB）与最多任务记录数（默认 20 条）。
- 用户只能访问自己的任务、下载自己任务的产物；未登录访问受保护接口返回 `401`。
- 管理员可查看用户列表、任务统计、磁盘占用，停用 / 恢复账号、重置密码、调整配额。
- 原始录音、视频源文件等中间文件在任务结束后自动清理，仅保留转写文本与学习成果。
- 首次部署可使用 `python3 server_app/manage_users.py create-admin <用户名> <密码>` 创建管理员账号；部署后请第一时间修改管理员密码。
- 运行时数据库（`data/workbench.db`）、日志、备份与缓存均已通过 `.gitignore` 排除，不会随仓库提交。

## 3. 支持来源与边界

### 多源解析组件

- `feedparser`：RSS / Atom 解析（未安装时使用标准库兜底）
- `yt-dlp`：其他境内视频 / 播客链接元数据与字幕探测、音频下载
- 内置 B站公开 API 解析：`x/web-interface/view`、`playurl`、公开字幕与公开评论（通过公开 `buvid3/buvid4` Cookie 访问，无需部署额外脚本）
- 内置抖音公开分享页解析：`iesdouyin.com/share/video/{id}/` 的 `window._ROUTER_DATA` 读取标题 / 作者 / 时长 / 视频流标识，优先下载 480p 流并用 ffmpeg 提取音频；不依赖浏览器签名 Cookie，yt-dlp 仅作兜底
- `pypdf`：文字版 PDF 解析

### 社区共享 Cookie

入口：管理员登录 → 右上角「管理后台」→「系统与配额」→「社区共享 Cookie」。

- 支持知乎 / 微博 / 小红书扫码登录：点击对应平台「扫码登录」，用手机 App 扫描二维码并确认；二维码约 3 分钟有效，可刷新或取消。
- 保留手动粘贴 Cookie 作为兜底；扫码失败、验证码 / 短信验证或页面改版时不会覆盖原有可用 Cookie。
- 微信公众号不提供扫码，公开文章抓取通常无需 Cookie。
- 可按 `default / zhihu / weibo / xiaohongshu / wechat` 分别配置，区间显示掩码、更新时间和配置方式（扫码 / 手动）。
- 所有普通用户共用管理员配置的这份 Cookie；前端和接口只返回掩码状态（如 `••••1234`），扫码接口仅管理员可调用。
- 共享 Cookie 与 `llm_api_key` 均以 `enc:v1:` 密文保存在后端 SQLite `settings` 表，由 `secret_box.py` 使用本机 `secret.key`（0600）或 `WORKBENCH_SECRET_KEY` 加解密；不写入日志或前端。请妥善备份 `secret.key`，丢失后需在后台重新填写 API Key / Cookie。
- 共享 Cookie 仅用于读取该账号可见的公开 / 已登录页面；抓取失败或遇登录墙时，界面提示改用「粘贴正文」兜底。
- 提示：共享的是个人账号登录态，建议使用专用低风险小号；不破解 DRM、不绕过付费墙，不保证第三方平台页面结构长期不变。

### 视频 / 播客与书籍

- 视频 / 播客：支持境内可直接访问的页面与本地音视频上传（单文件 ≤300MB，时长 ≤3 小时）；字幕优先（多语言 VTT / SRT），无字幕时下载音频并使用 faster-whisper 转写。B站链接在「视频 / 播客」与「B站专用」入口均可解析，内置公开 API 获取音视频流与字幕；单个 B站视频最多处理 1 个分 P（`?p=N` 指定）。抖音视频使用公开分享页专用解析（支持 `v.douyin.com` 短链、`modal_id` 与分享文案），优先下载 480p 流提取音频转写；抖音图文 / 图集与直播暂不支持，会返回明确提示。
- 书籍 / 电子书：支持 EPUB、文字版 PDF（>1000 页会拒绝）、TXT、Markdown；单文件 ≤50MB；无文字层的扫描版 PDF 不支持 OCR；提供「完整拆解 / 精简笔记」档位并控制字数预算；仅处理用户有权上传的个人文档。
- 统一笔记引擎：B站、录音、网页 / 公众号、视频 / 播客、电子书、RSS、问答社区均调用同一后台模型（OpenAI 兼容接口，默认 DeepSeek）。任务数据记录 `noteEngine`（`llm` / `extractive`）、`noteModel` 与 `fallbackReason`，前端结果页展示实际引擎与回退原因。

### AI 笔记模型配置

入口：登录管理员账号 → 右上角「管理后台」→「配置模型」。

- 接口类型：OpenAI 兼容 Chat Completions 接口
- 默认 Base URL：`https://api.deepseek.com`
- 默认模型：`deepseek-flash`（实测接口模型列表：`deepseek-flash`、`deepseek-v4-pro`）
- API Key 仅保存在后端数据库，管理接口返回掩码，不会回传明文到前端
- 支持「测试连接」；未配置、未启用或调用失败时明确标注原因并回退到抽取式笔记，不影响任务完成

### 暂未实现（预留）

- 定时任务、文档工具、图片生成 / 编辑、图文长图生成（独立插件）、视频生成
- 扫描版 PDF 的 OCR 识别（无文字层的 PDF 会明确提示）
- 互联网搜索、百科等来源
- 海外平台来源

## 4. 插件机制

### 内置插件

| ID | 名称 | 分类 | 状态 | 说明 |
|---|---|---|---|---|
| `bilibili-extract` | B站视频 / 图文信息提取 | 内容提取 | ready | 预检 + 关键帧选择 + 字幕 / 图文 / 评论 / 统一模型笔记 / 长图 |
| `audio-note` | 录音文件转学习笔记 | 内容提取 | ready | 上传录音 → 转写 → 笔记 → 长图 |
| `web-article` | 网页 / 公众号文章转笔记 | 内容提取 | ready | 网页 / 公众号正文提取 → 笔记 → 长图 |
| `video-note` | 视频 / 播客转学习笔记 | 内容提取 | ready | 境内平台链接 / 本地上传，字幕优先 / faster-whisper、时间戳证据 |
| `book-note` | 书籍 / 电子书拆解 | 内容提取 | ready | EPUB / PDF / TXT / MD，章节化拆书 |
| `rss-news` | 新闻资讯 / RSS 转笔记 | 内容提取 | ready | RSS / 新闻多篇汇总 |
| `community-note` | 问答社区 / 论坛转笔记 | 内容提取 | ready | 知乎 / 微博 / 小红书 / 公众号正文 + 评论，支持共享 Cookie 与粘贴兜底 |
| `cron` | 定时任务 | 效率工具 | coming_soon | 预留 |
| `doc-tools` | 文档工具 | 效率工具 | coming_soon | 预留 |
| `image-gen` | 图片生成 / 编辑 | 生成创作 | coming_soon | 预留 |
| `long-image` | 图文长图生成 | 生成创作 | coming_soon | 预留 |
| `video-gen` | 视频生成 | 生成创作 | coming_soon | 预留 |

### 插件 Manifest 字段

- 必填：`id`、`name`、`icon`、`category`、`description`、`version`、`status`（`ready` / `coming_soon` / `beta`）
- `preview: true`：仅用于静态预览构建；服务端构建中四类新来源为真实 `ready` 状态
- `inputSchema`：表单字段（`string` / `textarea` / `boolean` / `select` 等）
- `steps`：任务时间线步骤
- `handler`：后端执行器名称
- `tags` / `envRequirements`：搜索标签与环境依赖说明

新增插件：在 `plugins/<id>/plugin.json` 添加 Manifest → 重新生成前端构建产物 → 将新 Manifest 同步到运行时目录的 `static/plugins/<id>/`。

## 5. 后端 API 概览

| 分类 | 方法与路径 | 说明 |
|---|---|---|
| 健康检查 | `GET /api/health` | 返回服务名与版本号（当前 v3.5.1；路由位于 `routers/auth.py`） |
| 认证 | `GET /api/auth/status` | 是否已初始化、是否开放注册、是否需邀请码 |
| 认证 | `POST /api/auth/register` / `POST /api/auth/login` / `POST /api/auth/logout` | 注册 / 登录 / 退出 |
| 认证 | `GET /api/auth/me` / `POST /api/auth/change-password` | 当前用户信息 / 修改密码 |
| 引导 | `GET /api/bootstrap` | 当前用户、插件、环境自检、任务列表、种子数据 |
| 插件 | `GET /api/plugins` | 读取运行时 `static/plugins/*/plugin.json` |
| 环境 | `GET /api/env` | 实时环境自检 |
| 任务 | `GET /api/tasks` / `GET /api/tasks/{id}` / `DELETE /api/tasks/{id}` | 任务列表 / 详情 / 删除 |
| 任务 | `POST /api/tasks/{id}/cancel` | 取消排队中或执行中的任务 |
| 笔记调控 | `GET /api/note-options` / `PUT /api/note-preferences` | 获取调控器目录与默认值 / 保存个人默认设置 |
| 笔记重生成 | `POST /api/tasks/{id}/note/regenerate` | 复用已归档证据按新参数重新生成笔记（限频，失败回退旧笔记） |
| 版本历史 | `GET /api/tasks/{id}/note/revisions` / `POST /api/tasks/{id}/note/revisions/{version}/restore` | 查看版本（含内容） / 回滚到历史版本 |
| AI 问答 | `POST /api/tasks/{id}/chat` / `GET /api/tasks/{id}/chat/history` / `DELETE /api/tasks/{id}/chat` | 任务内问答或生成改写草稿 / 历史 / 清空（仅任务所有者） |
| 应用改写 | `POST /api/tasks/{id}/note/apply` | 应用引用校验通过的改写稿并保存为新版本 |
| B站 | `POST /api/bili/preflight` / `POST /api/bili/tasks` | 预检 / 提交提取任务 |
| B站登录 | `POST /api/bili/login/qr` / `GET /api/bili/login/status` | 无头浏览器扫码登录 |
| 录音 | `POST /api/audio/tasks` | 上传录音并提交转写任务 |
| 网页文章 | `POST /api/web/preflight` / `POST /api/web/tasks` | 抓取预检 / 生成笔记 |
| 视频 / 播客 | `POST /api/video/preflight` / `POST /api/video/tasks` / `POST /api/video/upload` | 链接预检 / 提交链接任务 / 上传本地音视频 |
| 书籍 | `POST /api/book/tasks` | 上传电子书并提交拆解任务 |
| RSS / 资讯 | `POST /api/rss/preflight` / `POST /api/rss/tasks` | 订阅源预检 / 提交 1–5 篇汇总任务 |
| 社区 | `POST /api/community/preflight` / `POST /api/community/tasks` | 页面预检 / 提交抓取或粘贴正文任务 |
| 产物 | `GET /api/tasks/{id}/longimage.png` / `GET /api/tasks/{id}/files/{name}` | 下载长图 / 下载归档文件（ZIP 等） |
| 管理 | `/api/admin/users`、`/api/admin/invites`、`/api/admin/settings`、`/api/admin/tasks` | 用户、邀请码、设置、任务统计 |
| 管理 | `GET/PUT /api/admin/llm`、`POST /api/admin/llm/test` | 模型配置读取 / 保存 / 连接测试 |
| 管理 | `GET/PUT /api/admin/community-cookie` | 社区共享 Cookie 状态读取 / 手动配置或清除（仅管理员） |
| 管理 | `POST /api/admin/community-cookie/qr/start` | 发起社区平台扫码登录，返回二维码图片与 token（仅管理员） |
| 管理 | `GET /api/admin/community-cookie/qr/status?token=...` | 轮询扫码状态，成功时自动保存共享 Cookie（仅管理员） |
| 管理 | `POST /api/admin/community-cookie/qr/cancel` | 取消扫码并释放浏览器登录标签页（仅管理员） |

## 6. 已知限制

- 语音转写与视频音频处理使用 CPU，长音视频耗时较长，全局任务串行执行。
- B站「网页 AI 字幕」依赖浏览器登录态，未登录时环境自检会显示 `warn`；需要时在设置页扫码登录。
- yt-dlp 对部分平台可能触发风控 / 412，失败时请改用本地上传或对应专用插件；B站与抖音链接已改用内置公开页面 / API 解析，不依赖 yt-dlp 的登录态。
- 社区扫码登录依赖平台官方登录页，若平台弹出验证码 / 短信验证、限制无头浏览器或改版，可能无法自动显示二维码或确认登录态；此时请改用手动粘贴 Cookie。二维码登录状态为内存会话，服务重启后会失效，需要重新获取。
- 社区平台页面结构与反爬策略可能变化；共享 Cookie 也可能失效，需要管理员更新；失败时请使用「粘贴正文」兜底。
- 扫描版 PDF 无文字层时不支持 OCR；超过 1000 页的 PDF 会被拒绝。
- 网页文章抓取只支持公网可访问的正文页面，不支持需要登录、强动态渲染或非文章页面。
- 当前仅支持境内可达来源，不连接海外平台。
- 仍属单进程、单文件后端架构：`main.py` 尚未按 APIRouter 拆分；SQLite 仍是主要持久层与队列载体；yt-dlp 通用视频下载的完整重定向 IP 固定（防 DNS Rebinding）尚未实现，公网多租户部署前建议加出站代理或防火墙白名单。

## 7. 参考项目与许可证

- [AI-Video-Transcriber](https://github.com/wendy7756/AI-Video-Transcriber)（Apache-2.0）：视频字幕 / 转写流程思路参考。
- [VideoNote-MCP](https://github.com/HuangYincan/VideoNote-MCP)（MIT）：产品流程与交互思路参考。
- [book-distiller](https://github.com/Heybinshao/book-distiller)（CC BY-NC 4.0）：仅借鉴拆书结构与模板思路，非商用限制归原作者所有。
- [Tapestry](https://github.com/NatsuFox/Tapestry)（MIT）：社区内容采集思路参考，社区服务为自建实现。

以上项目名称、代码与文档版权归各自作者所有；本项目与上述项目不存在官方关联或背书关系。