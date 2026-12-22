# SourceNote · 知源工作台

### 把长视频、播客和长文，变成每条结论都能回到原文的学习笔记

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-v3.6.0-blue.svg)](docs/CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688.svg)](https://fastapi.tiangolo.com/)

SourceNote 面向学生、备考者和希望节省阅读时间的自学者：输入一个视频链接、一篇长文或一份录音，得到**带证据编号的结构化学习笔记**。每条核心结论都能点回原句或时间戳，先看结论，再决定要不要回看原内容。

**静态互动演示**：<https://naturalsun12-design.github.io/SourceNote/>（GitHub Pages，无需登录，包含真实数据形态与证据点查演示，不调用后端。）

**真实在线实例**：<http://101.34.82.94/>（公开演示实例，当前为邀请制；在 [Issues](https://github.com/naturalsun12-design/SourceNote/issues) 提交「申请体验」即可获取邀请码，无需加好友私聊。请勿上传隐私或敏感内容。）

![任务结果与证据化学习笔记](docs/screenshots/workbench-result.png)

任务结果页：粘贴 B 站链接后，右侧直接查看结构化笔记、证据覆盖率与验收评分，并导出 Markdown / 长图 PNG / 字幕原文 / 评分 JSON / ZIP。

[静态演示](https://naturalsun12-design.github.io/SourceNote/) · [30 秒看懂](#30-秒看懂它解决什么问题) · [支持来源](#支持的内容来源) · [快速开始](#快速开始) · [更多文档](#更多文档)

## 30 秒看懂它解决什么问题

| 你遇到的麻烦 | SourceNote 的做法 |
|---|---|
| 一条 40 分钟的视频、一篇长文，没时间从头看到尾 | 先转写 / 提取正文，再生成概览、核心观点、金句与行动清单 |
| 普通 AI 总结看起来不错，但不知道结论从哪来 | 结论带 `[1]` 类证据编号，在证据阅读器里回查原句或时间戳 |
| 看完就忘，笔记散落各处 | 输出方向、深度、章节结构和必含 / 排除项可调，可复用证据重新生成 |
| 不知道生成的笔记能不能用 | 自动验收字数、压缩比、证据覆盖率、章节完整度，并支持版本回滚与导出 |

**适合谁**

- 学生 / 备考者：把网课、讲座、播客变成可复习的结构化笔记。
- 自学者 / 研究者：快速判断一条长内容是否值得精读，并保留可核验出处。
- 内容整理者：把播客、访谈、公众号长文整理成带引用的摘要与素材。

**不适合谁**

- 需要逐帧视觉理解、直播实时转写或扫描版 PDF OCR 的场景（当前不支持）。
- 希望绕过付费墙、DRM、登录权限或批量采集非公开内容的场景（明确不支持）。

## 项目亮点

- **多源输入**：B站、网页 / 公众号、录音、视频 / 播客、电子书、RSS、问答社区统一接入。
- **证据化笔记**：观点带 `[1]` 类证据编号，可在原文 / 转写稿中回查；DeepSeek 失败时自动回退抽取式笔记。
- **可调控笔记**：输出方向、风格、深度、长度、必含 / 排除项与章节结构可调；支持复用已归档证据重新生成、版本历史回滚与任务内 AI 问答 / 改写。
- **验收与导出**：自动检查字数、压缩比、证据覆盖率、重复内容与章节完整度，输出 Markdown、长图 PNG、评分与完整 ZIP。
- **统一分析入口**：粘贴任意支持的内容链接，先预检再自动路由到对应来源，不需要先判断该点哪个功能。
- **多用户与运营**：账号隔离、配额、邀请码、任务中心、环境自检、IO / CPU 并发队列与管理后台。
- **分享文案识别**：粘贴平台分享文案时自动提取其中的 `http://` / `https://` 链接，清理前后中文、表情与标点。

## 支持的内容来源

| 来源 | 支持内容 | 关键说明 |
|---|---|---|
| B 站 | 视频 / 图文 | 预检、字幕 / 图文提取、关键帧选择、学习笔记与长图 |
| 网页 / 微信公众号 | 公开文章 | 清洗正文与证据块，生成笔记与长图 |
| 录音文件 | mp3 / m4a / wav 等 | ffmpeg + faster-whisper 带时间戳转写 |
| 视频 / 播客 | 境内平台链接（B站 / 抖音专用解析）、本地音视频 | 字幕优先，无字幕走 faster-whisper；抖音走公开分享页 480p 流；≤300MB、≤3 小时；图文 / 直播暂不支持 |
| 书籍 / 电子书 | 文字版 PDF / EPUB / TXT / Markdown | 按章节解析与归档证据；≤50MB，扫描版 PDF 不支持 OCR |
| 新闻资讯 | RSS / Atom 订阅源、单篇公开文章 | 勾选 1–5 篇，多篇汇总与来源引用 |
| 问答社区 | 知乎 / 微博 / 小红书 / 微信公众号 / 公开网页 | 正文 + 评论证据；共享 Cookie 或粘贴正文兜底 |

> 当前仅支持境内可达来源，不连接海外平台；不绕过 DRM 或付费墙，不采集非公开内容。

## 快速开始

环境要求：Python 3.10+、`ffmpeg`；生成图文长图时还需要 Google Chrome / Chromium。

```bash
git clone https://github.com/naturalsun12-design/SourceNote.git
cd SourceNote

python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

# 准备运行时目录（仓库已包含构建产物 server_index.html）
export WORKBENCH_BASE_DIR=/tmp/source-note-runtime
export WORKBENCH_DB="$WORKBENCH_BASE_DIR/data/workbench.db"
mkdir -p "$WORKBENCH_BASE_DIR/static/plugins" "$WORKBENCH_BASE_DIR/data"
cp server_index.html "$WORKBENCH_BASE_DIR/static/index.html"
cp -r plugins/* "$WORKBENCH_BASE_DIR/static/plugins/"

# 首次创建管理员账号（请替换为你的强密码）
cd server_app
python3 manage_users.py create-admin admin '<你的强密码>'

# 启动后端，默认访问 http://127.0.0.1:8765/
python3 -m uvicorn main:app --host 127.0.0.1 --port 8765
```

首次登录后，在右上角「管理后台」配置 DeepSeek API Key、模型与社区共享 Cookie。更多环境变量见 [`env.example`](env.example)，完整部署与排障说明见 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)。

## 更多文档

- [架构与 API 说明](docs/ARCHITECTURE.md)：核心流程、后端模块、插件机制、API 概览与已知限制
- [部署与开发指南](docs/DEPLOYMENT.md)：本地运行、构建、通用服务器部署与环境变量
- [版本记录](docs/CHANGELOG.md)：v3.6.0 及历史版本更新

## 参考项目与致谢

本项目在设计与实现过程中参考了以下开源项目的思路或公开文档，在此致谢：

| 项目 | 地址 | 许可证 | 参考方式 |
|---|---|---|---|
| AI-Video-Transcriber | <https://github.com/wendy7756/AI-Video-Transcriber> | Apache-2.0 | 视频字幕 / 转写流程思路参考，视频服务为自建实现 |
| VideoNote-MCP | <https://github.com/HuangYincan/VideoNote-MCP> | MIT | 产品流程与交互思路参考，未直接复制代码 |
| book-distiller | <https://github.com/Heybinshao/book-distiller> | CC BY-NC 4.0 | 仅借鉴拆书结构与模板思路，未复制其受限内容；非商用限制归原作者所有 |
| Tapestry | <https://github.com/NatsuFox/Tapestry> | MIT | 社区内容采集思路参考，社区服务为自建实现 |

> 以上项目名称、代码与文档版权归各自作者所有；本项目与上述项目不存在官方关联或背书关系。项目使用的 FastAPI、SQLite、yt-dlp、faster-whisper、feedparser、pypdf、BeautifulSoup、Pillow、qrcode、websocket-client、bcrypt 等开源依赖遵循各自许可证。

## 免责声明

1. **项目性质**：SourceNote 是个人开源学习与技术展示项目，不代表任何平台官方，也未获得 B站、微信公众号、知乎、微博、小红书、DeepSeek 等第三方平台的授权、认可或背书。
2. **合规使用**：使用者应遵守所在地区法律法规、目标网站服务条款、robots 协议及版权规定，仅处理自己有权访问的公开内容或自己上传的文件；不得绕过 DRM、付费墙或访问控制，不得抓取非公开个人信息或大规模滥用。
3. **第三方内容与商标**：项目提及的平台名称、商标、页面内容、视频、文章、评论等版权归各自权利人所有；本项目不主张对第三方内容的任何权利。
4. **AI 输出风险**：学习笔记、观点、评分等内容可能由 AI 模型生成，可能存在错误、遗漏或不准确；证据编号仅用于辅助定位，不构成事实保证，请使用者自行核验并对使用结果负责。
5. **配置与责任限制**：DeepSeek API Key、社区 Cookie、账号密码等由使用者自行配置和保管，不得提交到仓库；因配置不当、凭据泄露、账号封禁、数据丢失或第三方服务变化造成的损失由使用者自行承担。本项目按 MIT License“AS IS”提供，不附带任何明示或暗示担保。

## License

[MIT](LICENSE) © 2026 Toiler