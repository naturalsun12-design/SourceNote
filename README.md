# SourceNote · 知源工作台

> 把多源内容，变成可追溯、可验收的学习笔记。

SourceNote 是一个插件化的多用户 AI 内容学习工作台。它把散落在视频、播客、录音、网页、微信公众号、电子书、RSS 与问答社区里的内容，统一转换为带证据编号、可回查、可验收的学习笔记，并自动完成验收评分、图文长图与 ZIP 归档。

- **Source**：支持多源内容输入，统一进入证据归档流程
- **Note**：不止做摘要，而是产出可追溯、可验收、可下载的学习成果

当前版本：**v3.1.1**（2026-12-21）

- 作者：Toiler（GitHub：[@naturalsun12-design](https://github.com/naturalsun12-design)）
- 仓库地址：<https://github.com/naturalsun12-design/SourceNote>
- 在线演示：演示地址请联系作者获取（为避免服务器被扫描，仓库不公开具体 IP）
- 静态界面预览：<https://4msbk6xew9wa0.doubao.link/app/app_17mb6hq7mn5>
- 项目许可证：MIT License

> 静态预览链接用于演示界面与示例数据，不发起真实抓取、转写或写入任务；真实能力运行在自建服务器上。在线演示账号请向作者申请，不公开管理员账号与服务器信息。

![SourceNote 知源工作台项目简介图](docs/project-overview.png)

---

## 一、项目简介

SourceNote 面向需要长期处理多源内容、沉淀个人或团队知识的人。它把分散在视频、播客、录音、网页、公众号、电子书、RSS 与问答社区里的内容，统一转成带证据编号、可回查、可验收的学习笔记，并输出可下载的 Markdown、图文长图和 ZIP 归档。

项目采用 **FastAPI + SQLite + Nginx + 无头 Chrome** 架构，支持多用户账号、数据隔离、任务中心、管理后台、插件 Manifest 与后台串行任务，适合部署在自有服务器上使用。

### 目标人群

- 学生与自学者
- 教师 / 培训者
- 知识工作者
- 内容研究、运营与编辑人员
- 需要团队知识沉淀的小团队

### 解决的问题

- **来源分散**：文章、视频、播客、电子书各自为政，收藏多、消化少
- **长内容耗时**：长音视频与书籍难以快速抓住重点，也难回查原话
- **总结缺证据**：普通 AI 总结观点不可追溯、核实成本高
- **成果难验收**：缺少统一评分与可下载产物，学习成果难沉淀
- **自建流程复杂**：抓取、转写、笔记、渲染、归档往往需要拼装多套工具

### 支持哪些平台 / 来源

| 来源 | 支持内容 | 说明 |
|---|---|---|
| B 站 | 视频 / 图文 | 预检、字幕 / 图文提取、关键帧选择、学习笔记、长图 |
| 网页 / 微信公众号 | 公开文章与公众号文章 | 安全抓取正文、清洗证据块、生成笔记与长图 |
| 录音文件 | mp3 / m4a / wav 等 | ffmpeg + faster-whisper 带时间戳转写 |
| 视频 / 播客 | 境内平台链接、本地音视频 | 字幕优先，无字幕走 faster-whisper；单文件 ≤300MB、时长 ≤3 小时 |
| 书籍 / 电子书 | 文字版 PDF / EPUB / TXT / Markdown | 按章节解析、归档证据、概念拆解与行动清单；≤50MB |
| 新闻资讯 | RSS / Atom 订阅源、单篇公开文章 | 预检后勾选 1–5 篇，多篇汇总与来源引用 |
| 问答社区 | 知乎 / 微博 / 小红书 / 微信公众号 / 公开网页 | 正文 + 评论证据；管理员可配置共享 Cookie，失败时支持粘贴正文兜底 |

> 当前仅支持境内可达来源，不连接海外平台；互联网搜索与百科暂未接入。

### 可以做什么

- **转写与提取**：字幕 / 语音转写、正文清洗、书籍章节解析、证据块定位
- **证据化学习笔记**：DeepSeek 生成内容概览、核心观点、批判性审视、原话金句与行动清单
- **验收评分**：字数、压缩比、证据覆盖率等指标验收，观点带 `[1]` 类证据编号
- **产物导出**：Markdown、图文长图 PNG、原文 / 证据索引 / 评分、ZIP 归档
- **多用户与运营**：账号隔离、配额、任务中心、环境自检、管理后台、插件扩展
- **社区 Cookie 配置**：管理员可扫码登录知乎 / 微博 / 小红书并保存共享 Cookie，也保留手动粘贴兜底
- **分享文案识别**：B站 / 小红书 / 微博 / 公众号 / 视频 / RSS / 社区等链接输入框支持直接粘贴平台分享文案，自动识别并提取其中的 URL，清理前后中文、表情与标点后再进入预检

---

## 二、核心流程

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
        ├─ DeepSeek 证据化学习笔记（失败回退抽取式）
        ├─ 验收评分（字数、压缩比、证据覆盖等）
        ├─ 无头 Chrome 渲染图文长图 PNG
        └─ 打包 Markdown / 原文 / 证据索引 / 评分 / ZIP
        │
        ▼
  任务中心：查看结果、下载产物、重跑、删除
```

每一份笔记中的观点都要求带 `[1]` 这类证据编号，可在结果页的「原文 / 转写稿」标签页回查。

---

## 三、界面截图

### 任务结果与证据化学习笔记

![任务结果界面](docs/screenshots/workbench-result.png)

线上真实界面：左侧配置输入参数，右侧展示任务完成状态、笔记预览、验收评分、证据覆盖率，以及 Markdown / 长图 / 字幕 / 评分 / ZIP 下载入口。

### 管理后台与社区共享 Cookie

![管理后台界面](docs/screenshots/admin-panel.png)

线上真实界面：管理员后台「系统与配额」可查看磁盘占用、配置 AI 笔记模型、维护社区共享 Cookie（支持手动设置与知乎 / 微博 / 小红书扫码登录）。截图中的 Cookie 与 API Key 均只展示掩码，不包含明文凭据。

> 截图用于功能展示；示例账号、任务与内容不代表真实用户数据。

---

## 四、已实现能力

| 模块 | 状态 | 说明 |
|---|---|---|
| 用户登录与数据隔离 | ✅ 已上线 | 注册 / 登录 / 退出 / 改密；管理员可管理用户、停用账号、重置密码、设置配额与邀请码；每个用户的任务、产物与空间相互隔离 |
| B站视频 / 图文提取 | ✅ 已上线 | 预检（标题 / UP / 时长 / 字幕来源 / 密度 / 证据块 / 画面风险）→ 关键帧选择 → 后台串行执行 → 学习型笔记、评分、长图与 ZIP |
| 录音文件转学习笔记 | ✅ 已上线 | 上传 mp3 / m4a / wav 等录音，ffmpeg + faster-whisper 转写带时间戳全文，生成证据化笔记、评分与长图；任务结束后自动清理原始录音 |
| 网页 / 公众号文章转笔记 | ✅ 已上线 | 支持普通公网网页与微信公众号文章，安全抓取正文、清洗证据块、生成学习笔记、评分与长图 |
| 视频 / 播客转学习笔记 | ✅ 已上线 | 支持境内视频 / 播客链接（yt-dlp 字幕优先，无字幕走 faster-whisper）与 ≤300MB、≤3 小时本地音视频上传；B站链接引导使用专用 B 站功能 |
| 书籍 / 电子书拆解 | ✅ 已上线 | 上传 PDF（文字版）/ EPUB / TXT / Markdown，按章节解析并归档证据，生成概念拆解、原话金句、批判性审视与行动清单；支持「完整拆解 / 精简笔记」档位 |
| 新闻资讯 / RSS 转笔记 | ✅ 已上线 | 输入 RSS / Atom 订阅源或单篇公开文章链接，预检后勾选 1–5 篇，正文清洗、多篇汇总与来源引用 |
| 问答社区 / 论坛转笔记 | ✅ 已上线 | 支持知乎 / 微博 / 小红书 / 微信公众号及普通公开网页链接；管理员可扫码登录知乎 / 微博 / 小红书并保存全站共享 Cookie，也保留手动粘贴；抓取失败时支持粘贴正文与评论兜底 |
| AI 笔记模型（DeepSeek） | ✅ 已上线 | OpenAI 兼容接口，管理后台配置 Base URL / 模型 / API Key，支持连接测试；失败时回退抽取式笔记 |
| 任务中心 | ✅ 已上线 | 任务列表、实时进度、查看结果、重跑、取消、删除 |
| 环境自检 | ✅ 已上线 | 实时检测核心流程、ffmpeg、无头 Chrome CDP、B站登录态、faster-whisper、多源解析组件（feedparser / yt-dlp / pypdf）、社区共享 Cookie、磁盘空间、AI 笔记模型 |
| 管理后台 | ✅ 已上线 | 用户与配额管理、邀请码、注册开关、任务统计、磁盘占用、AI 模型配置与测试、社区共享 Cookie 配置（扫码登录 / 手动粘贴） |
| 设置 / 插件机制 | ✅ 已上线 | 插件 Manifest 驱动卡片与表单；支持前端注册自定义 Manifest、启停、工作台改名与本地显示重置 |

### 暂未实现（预留）

- 定时任务、文档工具、图片生成 / 编辑、图文长图生成（独立插件）、视频生成
- 扫描版 PDF 的 OCR 识别（无文字层的 PDF 会明确提示）
- 互联网搜索、百科等来源
- 海外平台来源

---

## 五、快速使用

1. 打开服务地址（本地启动默认为 `http://127.0.0.1:8765/`；线上演示地址请联系作者获取），使用邀请码注册账号并登录（或由管理员创建 / 重置账号）。
2. 从功能广场选择来源类型：B站、录音、网页 / 公众号、视频 / 播客、书籍、RSS 或社区问答。
3. 提交链接 / 上传文件 / 粘贴正文，先完成预检或上传校验；链接输入框支持直接粘贴带中文说明的平台分享文案，系统会自动提取其中的 `http://` / `https://` 链接并去掉无关文字。
4. 等待后台串行任务完成，在任务中心查看笔记、证据编号、验收评分与图文长图。
5. 下载 Markdown、长图 PNG、原文 / 证据索引 / 评分，或完整 ZIP 归档。
6. 管理员可在右上角「管理后台」维护用户、配额、邀请码、AI 模型与社区共享 Cookie。

---

## 六、插件清单

| ID | 名称 | 分类 | 状态 | 说明 |
|---|---|---|---|---|
| `bilibili-extract` | B站视频 / 图文信息提取 | 内容提取 | ready | 预检 + 关键帧选择 + 字幕 / 图文 / 笔记 / 长图 |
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
- `preview: true`：仅用于静态预览构建；服务器版构建中四类新来源为真实 `ready` 状态
- `inputSchema`：表单字段（`string` / `textarea` / `boolean` / `select` 等）
- `steps`：任务时间线步骤
- `handler`：后端执行器名称
- `tags` / `envRequirements`：搜索标签与环境依赖说明

新增插件：在 `plugins/<id>/plugin.json` 添加 Manifest → 重新执行 `python3 build_server.py` → 将新 Manifest 同步到服务器 `/opt/ai-workbench/static/plugins/<id>/`。

---

## 七、新来源配置与边界

### 1. 多源解析组件

服务器 venv 需要额外安装：

```bash
/opt/ai-workbench/venv/bin/pip install feedparser yt-dlp pypdf
```

- `feedparser`：RSS / Atom 解析（未安装时使用标准库兜底）
- `yt-dlp`：境内视频 / 播客链接元数据与字幕探测、音频下载
- `pypdf`：文字版 PDF 解析

### 2. 社区共享 Cookie

入口：管理员登录 → 右上角「管理后台」→「系统与配额」→「社区共享 Cookie」。

- 支持 **扫码登录**：知乎 / 微博 / 小红书卡片点击「扫码登录」，用对应平台手机 App 扫描二维码并确认，服务器自动保存 Cookie；二维码约 3 分钟有效，可刷新或取消
- 仍可 **手动粘贴 Cookie** 作为兜底；扫码失败、平台要求验证码 / 短信验证或页面改版时不会覆盖原有可用 Cookie
- 微信公众号不提供扫码：公开文章抓取通常无需 Cookie，也不建议把公众号后台登录态共享给全站；保持公开抓取或手动配置
- 可按 `default / zhihu / weibo / xiaohongshu / wechat` 分别配置；配置区会显示掩码、更新时间和配置方式（扫码 / 手动）
- **所有普通用户共用管理员配置的这一份 Cookie**，用户自己看不到也改不了 Cookie 原始值，前端和接口只返回掩码状态（如 `••••1234`）；扫码接口仅管理员可调用
- Cookie 保存在服务器 SQLite `settings` 表（`community_shared_cookie`），不会写入日志或前端；扫码截图只截取二维码区域
- 扫码会复用服务器无头 Chrome，全局同一时间只保留一个有效扫码会话；结束、取消或过期后自动关闭相关登录标签页
- 共享 Cookie 仅用于读取该账号可见的公开 / 已登录页面；抓取失败或遇登录墙时，界面会提示改用「粘贴正文」兜底
- 提示：共享的是个人账号登录态，建议使用专用低风险小号；不破解 DRM、不绕过付费墙，不保证第三方平台页面结构长期不变

### 3. 视频 / 播客

- 支持境内可直接访问的视频 / 播客页面与本地音视频上传（单文件 ≤300MB，时长 ≤3 小时）
- 字幕优先（多语言 VTT / SRT）；无字幕时下载音频并用 faster-whisper 转写
- B站链接由专用 `bilibili-extract` 插件处理，视频插件会明确引导，不重复实现
- 不连接海外平台

### 4. 书籍 / 电子书

- 支持 EPUB、文字版 PDF（>1000 页会拒绝）、TXT、Markdown；单文件 ≤50MB
- 无文字层的扫描版 PDF 不支持 OCR，会明确提示
- 提供「完整拆解 / 精简笔记」档位并控制字数预算
- 仅处理用户有权上传的个人文档

---

## 八、用户体系与数据隔离

- 用户名 + 密码登录，密码使用哈希存储；Cookie 会话由后端校验。
- 注册默认邀请制；管理员可在「管理后台」生成邀请码、停用邀请码或切换为开放注册。
- 每个用户拥有独立配额（默认 2GB）与最多任务记录数（默认 20 条）。
- 用户只能访问自己的任务、下载自己任务的产物；未登录访问 `/api/tasks` 返回 `401`。
- 管理员可查看用户列表、任务统计、磁盘占用，停用 / 恢复账号、重置密码、调整配额。
- 原始录音、视频源文件等中间文件在任务结束后自动清理，仅保留转写文本与学习成果。
- 首次部署需先执行 `python3 server_app/manage_users.py create-admin <用户名> <密码>` 创建管理员账号；**部署后请第一时间修改管理员密码**，README 不记录任何明文凭据。
- 本地/服务器运行时数据库（`data/workbench.db`）、日志、备份与缓存均已通过 `.gitignore` 排除，不会随仓库提交；部署时请使用独立数据库并定期备份。

---

## 九、AI 笔记模型配置（DeepSeek）

入口：登录管理员账号 → 右上角「管理后台」→「配置模型」。

- 接口类型：OpenAI 兼容的 Chat Completions 接口
- 默认 Base URL：`https://api.deepseek.com`
- 默认模型：`deepseek-chat`
- API Key 仅保存在服务器后端数据库，管理接口返回掩码，不会回传明文到前端
- 支持「测试连接」；未配置或调用失败时自动回退到抽取式笔记，不影响任务完成

---

## 十、目录结构

```text
AI能力工作台/
├── README.md                  # 本文档
├── .gitignore                 # 排除数据库、日志、缓存、密钥与运行产物
├── requirements.txt           # Python 依赖清单
├── env.example                # 运行环境变量示例（不含密钥）
├── LICENSE                    # MIT 许可证
├── docs/
│   ├── project-overview.html  # 项目简介图可编辑源文件
│   ├── project-overview.png   # 项目简介图 1920×1080
│   └── screenshots/           # 真实界面截图
│       ├── workbench-result.png
│       └── admin-panel.png
├── server_template.html       # 服务器版 / 静态版共享的前端模板（单文件内联 CSS + JS）
├── build_server.py            # 构建服务器版前端 → server_index.html
├── server_index.html          # 服务器版构建产物
├── preview_samples.py         # 四类新来源的静态示例数据（仅静态预览使用）
├── build_static_preview.py    # 构建静态预览单文件 → index.html
├── index.html                 # 豆包静态预览构建产物
├── template.html              # 早期 v1 模板（保留）
├── build.py                   # 早期 v1 静态构建脚本
├── plugins/
│   ├── audio-note/plugin.json
│   ├── bilibili-extract/plugin.json
│   ├── web-article/plugin.json
│   ├── video-note/plugin.json
│   ├── book-note/plugin.json
│   ├── rss-news/plugin.json
│   ├── community-note/plugin.json
│   ├── cron/plugin.json
│   ├── doc-tools/plugin.json
│   ├── image-gen/plugin.json
│   ├── long-image/plugin.json
│   └── video-gen/plugin.json
├── server_app/                # FastAPI 后端源码
│   ├── main.py                # 路由、任务调度、登录 / 管理接口
│   ├── auth_db.py             # SQLite 用户、会话、配额、设置
│   ├── content_service.py     # 录音 / 网页文章抓取、转写、证据与产物
│   ├── rss_service.py         # RSS / Atom 解析、单篇回退抓取、RSS 证据归档
│   ├── video_service.py       # yt-dlp 元数据 / 字幕探测、音频抽取、视频证据归档
│   ├── book_service.py        # EPUB / PDF / TXT / MD 解析、章节切分、书籍证据归档
│   ├── community_service.py   # 社区平台识别、共享 Cookie、正文 / 评论抓取与粘贴兜底
│   ├── community_qr_service.py # 社区共享 Cookie 扫码登录（知乎 / 微博 / 小红书，CDP 截图与状态轮询）
│   ├── url_utils.py           # 从平台分享文案中提取干净 http(s) 链接（前后端一致规则）
│   ├── llm_service.py         # OpenAI 兼容（DeepSeek）笔记生成与测试
│   ├── auto_note.py           # 抽取式笔记回退与证据组织
│   ├── bili_service.py        # B站预检、登录态、提取封装、环境自检
│   ├── render_long_image.py   # 无头 Chrome 渲染长图
│   └── manage_users.py        # 命令行管理脚本
└── data/                      # 本地开发数据目录（已列入 .gitignore，不提交）
```

服务器运行时目录（`/opt/ai-workbench`）：

```text
/opt/ai-workbench/
├── app/          # server_app 部署代码
├── static/       # index.html + plugins/
├── plugins/      # 预留目录
├── data/         # SQLite 数据库、任务索引、用户工作目录、临时文件
├── outputs/      # 任务产物归档
├── logs/         # 服务日志
├── backups/      # 部署备份
├── browsers/     # 无头 Chrome
├── bili-note/    # B站提取脚本与工作流
├── seed/         # 示例种子资源
└── venv/         # Python 虚拟环境
```

---

## 十一、后端 API 概览

| 分类 | 方法与路径 | 说明 |
|---|---|---|
| 健康检查 | `GET /api/health` | 返回服务名与版本号（当前 v3.1.1） |
| 认证 | `GET /api/auth/status` | 是否已初始化、是否开放注册、是否需邀请码 |
| 认证 | `POST /api/auth/register` / `POST /api/auth/login` / `POST /api/auth/logout` | 注册 / 登录 / 退出 |
| 认证 | `GET /api/auth/me` / `POST /api/auth/change-password` | 当前用户信息 / 修改密码 |
| 引导 | `GET /api/bootstrap` | 当前用户、插件、环境自检、任务列表、种子数据 |
| 插件 | `GET /api/plugins` | 读取 `static/plugins/*/plugin.json` |
| 环境 | `GET /api/env` | 服务器实时环境自检 |
| 任务 | `GET /api/tasks` / `GET /api/tasks/{id}` / `DELETE /api/tasks/{id}` | 任务列表 / 详情 / 删除 |
| 任务 | `POST /api/tasks/{id}/cancel` | 取消排队中或执行中的任务 |
| B站 | `POST /api/bili/preflight` / `POST /api/bili/tasks` | 预检 / 提交提取任务 |
| B站登录 | `POST /api/bili/login/qr` / `GET /api/bili/login/status` | 服务器无头浏览器扫码登录 |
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
| 管理 | `POST /api/admin/community-cookie/qr/start` | 发起社区平台扫码登录，返回二维码图片与 token（仅管理员；支持知乎 / 微博 / 小红书） |
| 管理 | `GET /api/admin/community-cookie/qr/status?token=...` | 轮询扫码状态，成功时自动保存共享 Cookie（仅管理员） |
| 管理 | `POST /api/admin/community-cookie/qr/cancel` | 取消扫码并释放浏览器登录标签页（仅管理员） |

---

## 十二、构建与发布

> 以下部署路径以 `/opt/ai-workbench/` 为例。服务器 IP、域名、管理员密码、DeepSeek API Key 与社区 Cookie 请通过独立环境或后台配置，**不要写入仓库或 README**。

### 1. 构建服务器版前端

```bash
# 在仓库根目录执行
python3 build_server.py
# 生成 server_index.html，并注入 12 个插件清单
```

### 2. 服务器部署示例（自建服务器）

1. 安装依赖：`/opt/ai-workbench/venv/bin/pip install -r requirements.txt`
2. 将 `server_index.html` 上传覆盖 `/opt/ai-workbench/static/index.html`
3. 将 `plugins/<id>/plugin.json` 同步到 `/opt/ai-workbench/static/plugins/<id>/`
4. 将 `server_app/*.py` 同步到 `/opt/ai-workbench/app/`
5. 将 `README.md` 与 `docs/` 同步到 `/opt/ai-workbench/`（便于文档与截图随版本更新）
6. 重启服务：`systemctl restart ai-workbench`
7. Nginx 需将 `client_max_body_size` 提升至 `320m`（视频上传 300MB、电子书 50MB）并 reload

服务器服务：

- `ai-workbench`：FastAPI + Uvicorn（`127.0.0.1:8000`，`systemctl status ai-workbench`）
- `ai-workbench-chrome`：无头 Chrome（CDP，长图渲染与 B站登录态）
- `nginx`：对外 80 端口反向代理到后端

### 3. 构建并发布豆包静态预览

```bash
# 在仓库根目录执行
python3 build_static_preview.py
# 生成单文件 index.html（内联示例数据，可离线打开；四类新来源在静态构建中保留界面预览）
```

如需更新原静态预览应用 `app_17mb6hq7mn5`，使用 `lark-cli apps +deploy --file-path ./index.html --app-id app_17mb6hq7mn5` 重新发布。

### 4. 本地从零运行（开发 / 自检）

环境要求：

- Python 3.10+（推荐 Python 3.11）
- `ffmpeg`（音频抽取与语音转写）
- Google Chrome / Chromium（长图渲染与社区扫码需要，开启 CDP，默认 `http://127.0.0.1:9222`）

```bash
# 以下命令在仓库根目录执行

# 1) 创建虚拟环境并安装 Python 依赖
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# 2) 构建服务器版前端，并准备可写的运行时目录
python3 build_server.py
export WORKBENCH_BASE_DIR=/tmp/ai-workbench-runtime
export WORKBENCH_DB="$WORKBENCH_BASE_DIR/data/workbench.db"
mkdir -p "$WORKBENCH_BASE_DIR/static" "$WORKBENCH_BASE_DIR/data"
cp server_index.html "$WORKBENCH_BASE_DIR/static/index.html"
cp -r plugins "$WORKBENCH_BASE_DIR/"

# 3) 首次创建管理员账号（请替换为你自己的强密码）
cd server_app
python3 manage_users.py create-admin admin '<你的强密码>'

# 4) 启动后端与页面
python3 -m uvicorn main:app --host 127.0.0.1 --port 8765
```

启动后访问 <http://127.0.0.1:8765/>。首次使用请登录管理员账号，在右上角「管理后台」配置 DeepSeek API Key 与社区共享 Cookie（这些敏感配置保存在服务器 SQLite 中，不写入代码仓库）。

可配置的环境变量见 `env.example`：`WORKBENCH_BASE_DIR` 指向运行时目录，需保证其中的 `static/`、`data/`、`outputs/`、`logs/` 可写；`WORKBENCH_DB` 可覆盖默认数据库路径；`WORKBENCH_CDP_BASE` 用于指定无头 Chrome CDP 地址。

---

## 十三、备份与回滚

服务器每次代码 / 前端发布前都会在 `/opt/ai-workbench/backups/` 保留快照，例如：

- `phase1_pre_20261220_201141.tar.gz`
- `phase2_ui_20261220_2111.tar.gz`
- `phase2_v3_pre_*.tar.gz`（v3.0.0 上线前备份）
- `phase2_v31_pre_*.tar.gz`（v3.1.0 上线前备份）

回滚时，将对应备份中的 `app/`、`static/` 解压覆盖回 `/opt/ai-workbench/`，再执行 `systemctl restart ai-workbench` 即可；数据库改动为新增 settings key，向前兼容。

---

## 十四、二期实现说明（已上线）

二期复用开源项目的思路，但统一拆件适配到现有工作台内核，不整套部署、不引入第二个任务系统：

| 来源 | 参考项目 | 实现方式 |
|---|---|---|
| 视频 / 播客 / 纪录片 | AI-Video-Transcriber（基线）、VideoNote-MCP（对比备选） | 自建 `video_service.py`：yt-dlp 识别境内平台、字幕优先、无字幕走 faster-whisper；仅保留转写与元数据 |
| 书籍 / 电子书 | book-distiller（仅借鉴拆书结构与方法论） | 自建 `book_service.py`：EPUB / PDF / TXT / MD 解析、章节证据与拆书模板；注意原项目为 CC BY-NC 4.0 非商用许可 |
| 新闻 / RSS | 自建轻量实现（feedparser + 现有正文提取） | 自建 `rss_service.py`：订阅源解析、条目选择、正文清洗、多篇汇总与来源引用 |
| 问答社区 / 论坛 | Tapestry（拆用爬虫库） | 自建 `community_service.py`：知乎 / 微博 / 小红书 / 公众号等公开内容正文 + 评论证据；支持全站共享 Cookie 与粘贴正文兜底 |

约束与边界：

- 当前只做境内可达来源，不连接海外平台；互联网搜索与百科暂后置
- 不做 DRM 破解、付费墙绕过或非公开内容采集
- 所有来源统一进入「证据归档 → DeepSeek 证据化笔记 → 验收评分 → 长图 → ZIP」同一内核
- 静态预览链接保留示例演示；真实功能在服务器上运行

---

## 十五、已知限制

- 服务器为 4 核 / 约 3.6GB 内存 / 无 GPU，语音转写与视频音频处理使用 CPU，长音视频耗时较长，全局任务串行执行。
- B站「网页 AI 字幕」依赖服务器浏览器登录态，未登录时环境自检会显示 `warn`；需要时在设置页扫码登录。
- yt-dlp 对部分平台可能触发风控 / 412，失败时请改用本地上传或对应专用插件。
- 社区扫码登录依赖平台官方登录页，若平台弹出验证码 / 短信验证、限制无头浏览器或改版，可能无法自动显示二维码或确认登录态；此时请改用手动粘贴 Cookie。二维码登录状态为内存会话，服务重启后会失效，需要重新获取。
- 社区平台（知乎 / 微博 / 小红书等）页面结构与反爬策略可能变化；共享 Cookie 也可能失效，需要管理员更新；失败时请使用「粘贴正文」兜底。
- 扫描版 PDF 无文字层时不支持 OCR；超过 1000 页的 PDF 会被拒绝。
- 静态预览链接中的新来源仍是示例数据，不是真实抓取结果。
- 网页文章抓取只支持公网可访问的正文页面，不支持需要登录、强动态渲染或非文章页面。
- 当前仅支持境内可达来源，不连接海外平台。
- README、简介图与截图不包含真实服务器 IP、服务器密码、API Key、Cookie 明文或用户隐私数据；运行时数据库、日志与备份已通过 `.gitignore` 排除。

---

## 十六、版本记录

- **v3.1.1**（2026-12-21）：链接输入支持直接粘贴平台分享文案，自动提取其中的 `http://` / `https://` 链接并清理前后中文、表情与标点；B站 / 网页 / 视频 / 播客 / RSS / 社区全部链接入口前后端保持一致提取，保留原有安全校验与手动输入能力。
- **v3.1.0**（2026-12-20）：社区共享 Cookie 支持二维码扫码登录（知乎 / 微博 / 小红书），新增管理后台扫码弹窗、状态轮询与手动粘贴兜底；优化小红书扫码浏览器环境适配。
- **v3.0.0**（2026-12-20）：二期四类真实来源上线——视频 / 播客、书籍 / 电子书、新闻 / RSS、问答社区 / 论坛；统一证据归档、笔记、评分与产物流程。
- 早期版本：一期已上线录音转写、网页 / 公众号文章、B站视频 / 图文提取、用户登录与数据隔离、管理后台。

---

## 十七、许可证与使用边界

- 本项目采用 **MIT License** 开源，详见仓库根目录 `LICENSE`。
- 项目中提到的第三方参考项目仅用于思路与架构参考，具体许可与版权归其各自作者所有；未复制不兼容许可证的代码。
- 本项目仅供合法合规的学习、研究与个人内容整理使用；不绕过 DRM 或付费墙，不采集非公开内容，不存储或传播他人隐私数据。
