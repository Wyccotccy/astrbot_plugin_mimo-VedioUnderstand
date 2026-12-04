# astrbot_plugin_mimo_video

> MiMo 视频理解 ｜ 开发者：**Wyccotccy** ｜ 版本：v1.2.1

一个 AstrBot 插件：**当用户唤醒 AI 后发送（或引用回复）视频时，先用小米 MiMo 视频理解模型解析视频内容，把转述注入本轮对话上下文，再由主 AI 结合视频内容回复用户。**

## 功能特性

- 仅解析真正发给 AI 的视频：未唤醒时插件零介入、零消耗
- 支持 **@AI + 直接发送视频** 和 **@AI + 引用回复视频消息** 两种方式
- 阻塞式解析：转述注入 `req.prompt` 并随会话持久化，**视频内容参与后续上下文**（AI 能跨轮对比多轮视频）
- 纯 Base64 调用 MiMo（`thinking.type=disabled`，省 token 且防止思考占满输出额度）
- 视频超限可配置：`compress`（ffmpeg 压缩到 720P/10fps 后再传）或 `skip`（跳过并提示）
- 解析记录与统计持久化，提供 WebUI 自定义视图（统计卡片 + 记录列表 + 清空按钮）

## 安装

```bash
# 1. 安装 AstrBot（若未安装）
uv tool install astrbot --python 3.12
astrbot run   # WebUI 默认 http://<ip>:6185

# 2. 安装插件
#    把 astrbot_plugin_mimo_video/ 目录放入 AstrBot 的 data/plugins/ 下，
#    或在 WebUI「插件」页上传本 zip 包，然后重启 / 刷新插件页。

# 3. 配置：WebUI → 插件 → MiMo 视频理解 → 配置 → 填入 MiMo API Key
#    （API Key 申请：https://platform.xiaomimimo.com）
```

## 连接 NapCat（QQ / OneBot v11）

1. NapCat 开启**反向 WebSocket** 指向 AstrBot：`ws://<astrbot-ip>:6199/ws`
2. AstrBot WebUI → 消息平台 → 新建「aiocqhttp」适配器（默认配置即可）
3. NapCat 的 `message.post-format` 必须为 **array**
4. 使用较新版 NapCat（旧版视频段可能没有 `url` 字段，插件会明确报错）

## 配置项

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `api_key` | （空） | MiMo API Key，**必填** |
| `model` | `mimo-v2.6-flash` | 可选 `mimo-v2.6-pro` / `mimo-v2.6-pro-ultraspeed` |
| `fps` | `2.0` | 抽帧帧率 0.1~10，越高越精细、token 越多 |
| `media_resolution` | `default` | `default` / `max`（max 提升细节识别，更贵） |
| `max_videos` | `1` | 单条消息最多解析几个视频 |
| `timeout` | `180` | MiMo 请求超时（秒） |
| `max_video_mb` | `35` | 视频体积触发线（MB），超过则按 `size_exceed_action` 处理 |
| `size_exceed_action` | `compress` | `compress`=压缩到 720P/10fps 再 Base64（需宿主机有 ffmpeg）；`skip`=跳过解析并提示 |
| `describe_prompt` | （内置） | 视频转述任务的提示词 |
| `notify_progress` | `true` | 解析失败/超限时是否在聊天中提示（解析开始不提示，静默解析） |

## 使用

群里 `@机器人` 并带上视频（或引用一条视频消息），例如：

> @机器人 总结一下这个视频

机器人会静默解析视频（无进度提示），随后直接给出结合视频内容的回复。

## 注意事项

1. `@AI + 视频` 但不带任何文字时，AstrBot 可能不触发 LLM 流程——请随视频带一句话
2. 压缩模式依赖宿主机 **ffmpeg**（Docker 官方镜像自带；裸机需自行安装）
3. MiMo Base64 上限 50MB 字符串（对应原视频约 37MB），触发线默认 35MB
4. MiMo 支持格式：MP4 / MOV / AVI / WMV
5. API Key 错误 / 欠费 / 视频下载失败 → 聊天中收到明确提示，主流程不崩溃

## WebUI 视图

插件详情页 → dashboard 视图 → 「打开」：查看解析记录与统计（总次数 / 成功 / 失败 / token 用量 / 平均耗时），支持清空记录。数据存放于 `data/plugin_data/astrbot_plugin_mimo_video/history.json`（最多 200 条）。

## 技术细节

- 钩子：`@filter.on_llm_request()`，在主 LLM 请求前被 await（天然阻塞，且未唤醒消息不会进入）
- 注入：转述文本追加至 `req.prompt`，作为用户消息持久化进会话历史
- API：OpenAI 兼容格式，`POST https://api.xiaomimimo.com/v1/chat/completions`
- 视频消息段：`{"type": "video_url", "video_url": {"url": "data:video/mp4;base64,..."}}`

## 许可证

MIT
