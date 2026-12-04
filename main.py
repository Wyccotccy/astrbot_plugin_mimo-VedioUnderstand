"""astrbot_plugin_mimo_video - 基于 Xiaomi MiMo 视频理解模型的 QQ 视频解析插件。

工作流程：
1. 用户唤醒 AI 后发送带视频的消息（直接发送或引用回复视频消息均可）
2. on_llm_request 钩子在主 LLM 请求前被触发（阻塞式等待，直到视频解析完成）
3. 提取消息中的 Video 组件（含引用消息链），下载视频后以 Base64 方式调用 MiMo 视频理解 API
   - 视频超过 max_video_mb 时按 size_exceed_action 配置：压缩到 720P/10fps 后重试，或跳过
4. 将转述内容注入 req.prompt，随本轮对话参与上下文
5. 主 AI 基于视频内容回复用户
6. 每次解析记录写入 data/plugin_data，可在 WebUI 插件视图中查看记录与统计
"""

import asyncio
import base64
import json
import time
import uuid
from pathlib import Path

import httpx

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Reply, Video
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.api.web import json_response, request
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

PLUGIN_NAME = "astrbot_plugin_mimo_video"
MIMO_BASE_URL = "https://api.xiaomimimo.com/v1/chat/completions"
HISTORY_MAX = 200
DOWNLOAD_HARD_CAP_MB = 300  # 下载硬上限，防止异常大文件占满磁盘

# 视频扩展名 -> MIME 类型（MiMo 支持 MP4/MOV/AVI/WMV）
MIME_MAP = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".wmv": "video/x-ms-wmv",
}


class VideoTooLargeError(Exception):
    """视频超过大小上限且按配置无法继续处理。"""


@register(
    PLUGIN_NAME,
    "user",
    "使用小米 MiMo 视频理解模型解析用户发送给 AI 的视频（含引用），并将转述注入对话上下文",
    "1.2.1",
)
class MimoVideoUnderstander(Star):
    """在主 LLM 请求前拦截并解析视频，把转述注入提示词。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.data_dir / "history.json"

        # 注册 WebUI 视图使用的后端 API（路由必须以插件名为前缀）
        context.register_web_api(
            f"/{PLUGIN_NAME}/records",
            self.web_records,
            ["GET"],
            "获取视频解析记录与统计",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/clear",
            self.web_clear,
            ["POST"],
            "清空视频解析记录",
        )

    # ---------- 阶段钩子：LLM 请求前 ----------

    @filter.on_llm_request()
    async def inject_video_description(self, event: AstrMessageEvent, req: ProviderRequest):
        """唤醒 AI 的消息中若包含视频（直接发送或引用），先同步解析视频再放行主流程。"""
        items = self._collect_videos(event.message_obj.message)
        if not items:
            return

        api_key = str(self.config.get("api_key") or "").strip()
        if not api_key:
            logger.warning(f"[{PLUGIN_NAME}] 检测到视频但未配置 MiMo API Key，跳过解析。")
            await self._notify(
                event,
                "检测到你发送了视频，但尚未配置 MiMo API Key，无法解析视频内容。请在 WebUI 插件配置中填写。",
            )
            return

        max_videos = max(1, int(self.config.get("max_videos") or 1))
        items = items[:max_videos]
        logger.info(f"[{PLUGIN_NAME}] 唤醒消息中检测到 {len(items)} 个视频，开始解析（阻塞主流程）。")

        model = self.config.get("model") or "mimo-v2.6-flash"
        descriptions: list[str] = []
        for idx, (video, from_reply) in enumerate(items, start=1):
            source = "引用消息" if from_reply else "直接发送"
            started = time.time()
            try:
                desc, usage, elapsed = await self._describe_video(api_key, video.url)
                descriptions.append(f"【视频 {idx}】\n{desc.strip()}")
                self._append_history(
                    {
                        "id": uuid.uuid4().hex,
                        "time": int(time.time()),
                        "platform": event.platform_meta.name if event.platform_meta else "",
                        "session_id": event.session_id,
                        "sender": event.get_sender_name(),
                        "source": source,
                        "model": model,
                        "status": "success",
                        "description": desc,
                        "usage": usage,
                        "elapsed": round(time.time() - started, 2),
                    }
                )
                logger.info(f"[{PLUGIN_NAME}] 视频 {idx}（{source}）解析完成，耗时 {elapsed:.1f}s。")
            except VideoTooLargeError as e:
                logger.warning(f"[{PLUGIN_NAME}] 视频 {idx}（{source}）{e}")
                self._append_history(
                    {
                        "id": uuid.uuid4().hex,
                        "time": int(time.time()),
                        "platform": event.platform_meta.name if event.platform_meta else "",
                        "session_id": event.session_id,
                        "sender": event.get_sender_name(),
                        "source": source,
                        "model": model,
                        "status": "failed",
                        "error": str(e),
                        "usage": None,
                        "elapsed": round(time.time() - started, 2),
                    }
                )
                await self._notify(event, f"视频 {idx} {e}")
            except Exception as e:
                logger.error(f"[{PLUGIN_NAME}] 视频 {idx}（{source}）解析失败: {e}")
                self._append_history(
                    {
                        "id": uuid.uuid4().hex,
                        "time": int(time.time()),
                        "platform": event.platform_meta.name if event.platform_meta else "",
                        "session_id": event.session_id,
                        "sender": event.get_sender_name(),
                        "source": source,
                        "model": model,
                        "status": "failed",
                        "error": str(e)[:500],
                        "usage": None,
                        "elapsed": round(time.time() - started, 2),
                    }
                )
                await self._notify(event, f"视频 {idx} 解析失败：{e}")

        if not descriptions:
            return

        # 注入用户提示词，随本轮对话写入上下文（req.prompt 会作为用户消息被持久化）
        base_prompt = (req.prompt or "").strip()
        if not base_prompt:
            base_prompt = "（用户发送了视频，请结合以下视频内容进行总结或回应）"
        injection = (
            "以下是视频理解模型对用户本次发送视频的内容转述，"
            "请结合这些信息回答用户：\n\n" + "\n\n".join(descriptions)
        )
        req.prompt = f"{base_prompt}\n\n{injection}"

    # ---------- 视频提取 ----------

    @staticmethod
    def _collect_videos(chain) -> list[tuple[Video, bool]]:
        """从消息链提取 (Video, 是否来自引用)。回复引用中的视频同样收集。"""
        items: list[tuple[Video, bool]] = []
        for comp in chain or []:
            if isinstance(comp, Video):
                items.append((comp, False))
            elif isinstance(comp, Reply):
                for video, _ in MimoVideoUnderstander._collect_videos(
                    getattr(comp, "chain", None)
                ):
                    items.append((video, True))
        return items

    # ---------- 视频获取（仅 Base64 模式） ----------

    async def _describe_video(self, api_key: str, video_url: str) -> tuple[str, dict, float]:
        """解析单个视频：下载 -> 大小检查（超限按配置压缩/跳过）-> Base64 -> MiMo。

        Returns:
            (转述文本, token 用量, 耗时秒)
        """
        if not video_url:
            raise RuntimeError("视频消息未包含下载 URL（请确认 NapCat 版本较新）")
        started = time.time()
        data_url = await self._video_to_base64(video_url)
        content, usage = await self._call_mimo(api_key, data_url)
        return content, usage, time.time() - started

    async def _video_to_base64(self, url: str) -> str:
        """下载视频并转为 MiMo 要求的 data URL。

        超过 max_video_mb 时按 size_exceed_action 配置：
        - compress: ffmpeg 压缩到 720P/10fps 后重新检查
        - skip: 抛出 VideoTooLargeError（调用方通知用户并跳过）
        """
        max_mb = max(0.01, float(self.config.get("max_video_mb") or 35))
        max_bytes = max_mb * 1024 * 1024
        timeout = int(self.config.get("timeout") or 180)

        src = self.data_dir / f"dl_{uuid.uuid4().hex}{self._guess_ext(url)}"
        created: list[Path] = [src]
        try:
            await self._download(url, src, max_bytes)
            size_mb = src.stat().st_size / 1024 / 1024
            if src.stat().st_size > max_bytes:
                action = str(self.config.get("size_exceed_action") or "compress")
                if action == "skip":
                    raise VideoTooLargeError(
                        f"大小 {size_mb:.1f}MB 超过上限 {max_mb}MB，已按配置跳过解析。"
                    )
                logger.info(f"[{PLUGIN_NAME}] 视频 {size_mb:.1f}MB 超限，开始压缩到 720P/10fps。")
                src = await self._compress_video(src)
                created.append(src)
                size_mb = src.stat().st_size / 1024 / 1024
                if src.stat().st_size > max_bytes:
                    raise VideoTooLargeError(
                        f"压缩后仍为 {size_mb:.1f}MB（上限 {max_mb}MB），已跳过解析。"
                    )
                logger.info(f"[{PLUGIN_NAME}] 压缩完成：{size_mb:.1f}MB。")
            b64 = base64.b64encode(src.read_bytes()).decode()
            mime = MIME_MAP.get(src.suffix.lower(), "video/mp4")
            return f"data:{mime};base64,{b64}"
        finally:
            # 只清理本次调用创建的临时文件，避免影响并发处理中的其他消息
            for p in created:
                try:
                    p.unlink()
                except OSError:
                    pass

    async def _download(self, url: str, dest: Path, max_bytes: int):
        """流式下载视频到本地文件，超过硬上限直接报错。"""
        hard_cap = DOWNLOAD_HARD_CAP_MB * 1024 * 1024
        timeout = int(self.config.get("timeout") or 180)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"视频下载失败，HTTP {resp.status_code}")
                with open(dest, "wb") as f:
                    total = 0
                    async for chunk in resp.aiter_bytes(1024 * 256):
                        total += len(chunk)
                        if total > hard_cap:
                            raise RuntimeError(
                                f"视频体积超过 {DOWNLOAD_HARD_CAP_MB}MB 下载硬上限，已中止"
                            )
                        f.write(chunk)

    async def _compress_video(self, src: Path) -> Path:
        """ffmpeg 压缩到 720P/10fps（保持宽高比，最高 1280 宽）。"""
        out = src.with_name(f"cmp_{src.name}.mp4")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src),
            "-vf", "scale=w=min(1280\\,iw):h=-2,fps=10",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
            "-c:a", "aac", "-b:a", "64k", "-ac", "1",
            "-movflags", "+faststart",
            str(out),
        ]
        timeout = int(self.config.get("compress_timeout") or 300)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except FileNotFoundError:
            raise VideoTooLargeError(
                "视频超过大小上限，且服务器未安装 ffmpeg 无法压缩，已跳过解析。"
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise VideoTooLargeError("ffmpeg 压缩超时，已跳过解析。")
        if proc.returncode != 0:
            raise RuntimeError(
                "ffmpeg 压缩失败: " + (stderr or b"").decode(errors="ignore")[-300:]
            )
        return out

    # ---------- MiMo 调用 ----------

    async def _call_mimo(self, api_key: str, video_url: str) -> tuple[str, dict]:
        """调用 MiMo 视频理解 API（Base64 data URL），返回 (内容转述, token 用量)。"""
        fps = float(self.config.get("fps") or 2.0)
        fps = min(max(fps, 0.1), 10.0)
        media_resolution = self.config.get("media_resolution") or "default"
        model = self.config.get("model") or "mimo-v2.6-flash"
        timeout = int(self.config.get("timeout") or 180)
        describe_prompt = str(
            self.config.get("describe_prompt") or "请详细转述这段视频的内容。"
        )

        payload = {
            "model": model,
            # 视频转述是固定摘要任务，直接关闭深度思考（MiMo 默认开启）：
            # 省推理 token，且避免思考耗尽 max_completion_tokens 导致 content 为空
            "thinking": {"type": "disabled"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "video_url",
                            "video_url": {"url": video_url},
                            "fps": fps,
                            "media_resolution": media_resolution,
                        },
                        {"type": "text", "text": describe_prompt},
                    ],
                }
            ],
            "max_completion_tokens": 1024,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(MIMO_BASE_URL, json=payload, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"MiMo API 返回 {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as e:
            raise RuntimeError(f"MiMo 响应格式异常: {data}") from e
        content = message.get("content")
        if not content:
            raise RuntimeError("MiMo 返回了空内容")

        raw_usage = data.get("usage") or {}
        details = raw_usage.get("prompt_tokens_details") or {}
        usage = {
            "total_tokens": raw_usage.get("total_tokens"),
            "video_tokens": details.get("video_tokens"),
            "audio_tokens": details.get("audio_tokens"),
        }
        return str(content), usage

    @staticmethod
    def _guess_ext(url: str) -> str:
        path = url.split("?")[0]
        dot = path.rfind(".")
        if dot != -1:
            ext = path[dot:].lower()
            if len(ext) <= 5:
                return ext
        return ".mp4"

    # ---------- 解析记录持久化 ----------

    def _load_history(self) -> list[dict]:
        try:
            if self.history_file.is_file():
                data = json.loads(self.history_file.read_text(encoding="utf-8"))
                return data if isinstance(data, list) else []
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 读取解析记录失败: {e}")
        return []

    def _append_history(self, record: dict):
        """追加一条解析记录（内存中保存最近 HISTORY_MAX 条）。"""
        try:
            history = self._load_history()
            history.insert(0, record)
            history = history[:HISTORY_MAX]
            tmp = self.history_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.history_file)
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 写入解析记录失败: {e}")

    # ---------- WebUI 后端 API ----------

    async def web_records(self):
        """视图 API：返回解析记录与统计。"""
        records = self._load_history()
        success = sum(1 for r in records if r.get("status") == "success")
        failed = sum(1 for r in records if r.get("status") == "failed")
        total_tokens = sum(
            (r.get("usage") or {}).get("total_tokens") or 0
            for r in records
            if r.get("status") == "success"
        )
        total_elapsed = sum(r.get("elapsed") or 0 for r in records)
        return json_response(
            {
                "records": records,
                "stats": {
                    "total": len(records),
                    "success": success,
                    "failed": failed,
                    "total_tokens": total_tokens,
                    "avg_elapsed": round(total_elapsed / len(records), 2) if records else 0,
                },
            }
        )

    async def web_clear(self):
        """视图 API：清空解析记录。"""
        try:
            self.history_file.write_text("[]", encoding="utf-8")
        except Exception as e:
            logger.error(f"[{PLUGIN_NAME}] 清空解析记录失败: {e}")
            return json_response({"ok": False, "message": str(e)})
        logger.info(f"[{PLUGIN_NAME}] 已通过 WebUI 清空解析记录（操作者: {request.username}）。")
        return json_response({"ok": True})

    # ---------- 工具 ----------

    async def _notify(self, event: AstrMessageEvent, text: str):
        """向用户发送进度提示（可关）。失败不影响主流程。"""
        if not bool(self.config.get("notify_progress", True)):
            return
        try:
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"[{PLUGIN_NAME}] 发送进度提示失败: {e}")

    async def terminate(self):
        """插件卸载/停用时调用。"""
