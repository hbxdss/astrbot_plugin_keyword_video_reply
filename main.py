"""关键词触发固定文字并发送 OpenList 视频。

设计要点：
1. 一个事件处理器内同时完成「发固定文字」和「发 OpenList 视频」，不依赖多个插件串联；
2. 命中第一条规则即停止匹配，同一条消息只处理一次，机器人自己发的消息不触发；
3. 优先用 OpenList 返回的 raw_url 直链发送（Video.fromURL），直链不可用/需认证时
   下载到临时目录再用 Video.fromFileSystem 发送，发送后清理临时文件；
4. 认证同时支持 Token 与账号密码，也支持完全匿名的 OpenList：只填账号密码时
   自动登录换取 Token，Token 优先级更高；一个凭据都不填则不带 Authorization 头请求；
5. 按 QQ 官方机器人视频大小限制主动降级：≤30MB 正常发送，30~200MB 改为发下载链接，
   >200MB 直接拦截且不下载；
6. 所有 OpenList 地址、账号、密码、Token 均从 WebUI 配置读取，代码中不硬编码。
"""

import asyncio
import json
import os
import tempfile
import time
from collections import OrderedDict
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain, Video
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_keyword_video_reply"
PLUGIN_VERSION = "1.0.1"

# QQ 官方机器人视频限制（MB），可在配置中覆盖
DEFAULT_SOFT_LIMIT_MB = 30
DEFAULT_HARD_LIMIT_MB = 200

# 同一条消息去重：最多记录多少条、记录保留多久（秒）
DEDUP_MAX_SIZE = 512
DEDUP_TTL = 120

# 临时文件未被 AstrBot 接管时的兜底删除延迟（秒）
FALLBACK_CLEANUP_DELAY = 30

# 临时目录清理：只清理超过这个时间的残留文件（秒）
TEMP_FILE_TTL = 1800

MATCH_MODES = ("contains", "exact", "both")
SEND_ORDERS = ("text_first", "video_first")


class OpenListError(Exception):
    """带用户可读提示的 OpenList 相关异常。"""

    def __init__(self, message: str, user_msg: str = "", passthrough: bool = False):
        super().__init__(message)
        self.user_msg = user_msg or "OpenList 服务暂时不可用"
        # passthrough=True 表示 user_msg 已经是完整提示，调用方不必再加前缀
        self.passthrough = passthrough


@register(
    PLUGIN_NAME,
    "hbxdss",
    "关键词触发固定文字并发送 OpenList 视频，支持顺序配置与大小降级",
    PLUGIN_VERSION,
    "https://github.com/hbxdss/astrbot_plugin_keyword_video_reply",
)
class KeywordVideoReplyStar(Star):
    def __init__(self, context: Context, config: Any = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._session: Optional[aiohttp.ClientSession] = None
        self._token: Optional[str] = None
        self._token_lock = asyncio.Lock()
        self._seen: "OrderedDict[str, float]" = OrderedDict()
        self._background_tasks: set = set()
        self._last_sweep = 0.0

    async def terminate(self):
        """插件卸载/重载时释放连接池与后台任务。"""
        if self._session is not None and not self._session.closed:
            try:
                await self._session.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 关闭 HTTP 会话失败：{exc}")
        self._session = None
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()

    # ------------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------------
    def _get(self, key: str, default: Any = None) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:  # noqa: BLE001 - 配置对象异常时回退默认值
            value = default
        return default if value is None else value

    def _get_str(self, key: str, default: str = "") -> str:
        value = self._get(key, default)
        if value is None:
            return default
        return str(value).strip()

    def _get_int(self, key: str, default: int) -> int:
        value = self._get(key, default)
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _get_bool(self, key: str, default: bool) -> bool:
        value = self._get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        if isinstance(value, (int, float)):
            return bool(value)
        return default

    def _soft_mb(self) -> int:
        mb = self._get_int("qq_soft_limit_mb", DEFAULT_SOFT_LIMIT_MB)
        return mb if mb > 0 else DEFAULT_SOFT_LIMIT_MB

    def _hard_mb(self) -> int:
        hard = self._get_int("qq_hard_limit_mb", DEFAULT_HARD_LIMIT_MB)
        soft = self._soft_mb()
        if hard <= 0:
            hard = DEFAULT_HARD_LIMIT_MB
        # 保证硬限制大于软限制，否则降级逻辑无法生效
        return hard if hard > soft else soft + 1

    def _soft_limit(self) -> int:
        return self._soft_mb() * 1024 * 1024

    def _hard_limit(self) -> int:
        return self._hard_mb() * 1024 * 1024

    def _openlist_base(self) -> str:
        base = self._get_str("openlist_base_url")
        if not base:
            return ""
        if not base.startswith(("http://", "https://")):
            base = "http://" + base
        return base.rstrip("/")

    def _api_url(self, endpoint: str) -> str:
        base = self._openlist_base()
        if not base:
            raise OpenListError("未配置 openlist_base_url", "未配置 OpenList 服务地址")
        return base + endpoint

    # ------------------------------------------------------------------
    # 规则匹配
    # ------------------------------------------------------------------
    def _build_rules(self) -> List[Dict[str, Any]]:
        """构建规则列表：配置了 rules 时按顺序使用，否则用顶层关键词组成单条规则。"""
        rules: List[Dict[str, Any]] = []

        raw_rules = self._get("rules", [])
        if isinstance(raw_rules, list):
            for index, item in enumerate(raw_rules):
                rule = self._normalize_rule(item, source=f"rules[{index}]")
                if rule:
                    rules.append(rule)
        if rules:
            return rules

        default_rule = self._normalize_rule(
            {
                "keywords": self._get("keywords", []),
                "reply_text": self._get("reply_text", ""),
                "video_path": self._get("video_path", ""),
                "match_mode": self._get("match_mode", "contains"),
                "send_order": self._get("send_order", "text_first"),
            },
            source="default",
        )
        return [default_rule] if default_rule else []

    def _normalize_rule(self, item: Any, source: str = "") -> Optional[Dict[str, Any]]:
        if isinstance(item, str):
            try:
                item = json.loads(item)
            except (TypeError, ValueError):
                logger.warning(f"[{PLUGIN_NAME}] 规则 {source} 不是合法 JSON，已跳过")
                return None
        if not isinstance(item, dict):
            return None
        if item.get("enabled") is False:
            return None

        # 兼容两种写法：模板列表里是单数 keyword，顶层配置里是复数 keywords
        raw_keywords = item.get("keywords")
        if raw_keywords is None or raw_keywords == "" or raw_keywords == []:
            raw_keywords = item.get("keyword")
        keywords = self._as_keyword_list(raw_keywords)
        if not keywords:
            logger.warning(f"[{PLUGIN_NAME}] 规则 {source} 没有配置关键词，已跳过")
            return None

        match_mode = self._normalize_match_mode(item.get("match_mode"))
        send_order = self._normalize_send_order(item.get("send_order"))

        reply_text = item.get("reply_text")
        if reply_text is None or str(reply_text) == "":
            reply_text = self._get_str("reply_text", "")

        video_path = item.get("video_path")
        if not video_path:
            video_path = self._get_str("video_path", "")
        video_path = self._normalize_path(str(video_path))

        return {
            "source": source,
            "keywords": keywords,
            "match_mode": match_mode,
            "send_order": send_order,
            "reply_text": str(reply_text),
            "video_path": video_path,
        }

    @staticmethod
    def _as_keyword_list(value: Any) -> List[str]:
        keywords: List[str] = []
        if isinstance(value, str):
            # 兼容用户手填 "a,b" 或换行分隔的写法
            for piece in value.replace("，", ",").replace("\n", ",").split(","):
                piece = piece.strip()
                if piece:
                    keywords.append(piece)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                if item is None:
                    continue
                piece = str(item).strip()
                if piece:
                    keywords.append(piece)
        elif value is not None:
            piece = str(value).strip()
            if piece:
                keywords.append(piece)
        # 去重并保持顺序
        deduped: List[str] = []
        for keyword in keywords:
            if keyword not in deduped:
                deduped.append(keyword)
        return deduped

    def _normalize_match_mode(self, value: Any) -> str:
        mode = str(value or "").strip().lower()
        if mode not in MATCH_MODES:
            mode = self._get_str("match_mode", "contains").lower()
        return mode if mode in MATCH_MODES else "contains"

    def _normalize_send_order(self, value: Any) -> str:
        order = str(value or "").strip().lower()
        if order not in SEND_ORDERS:
            order = self._get_str("send_order", "text_first").lower()
        return order if order in SEND_ORDERS else "text_first"

    @staticmethod
    def _normalize_path(path: str) -> str:
        path = (path or "").strip()
        if not path:
            return ""
        if not path.startswith("/"):
            path = "/" + path
        return path

    def _match_rule(self, text: str) -> Optional[Dict[str, Any]]:
        """按顺序匹配，命中第一条即返回。"""
        for rule in self._build_rules():
            if self._rule_hit(rule, text):
                return rule
        return None

    @staticmethod
    def _rule_hit(rule: Dict[str, Any], text: str) -> bool:
        mode = rule.get("match_mode", "contains")
        lowered = text.casefold()
        for keyword in rule.get("keywords", []):
            target = keyword.casefold()
            if mode == "exact":
                if lowered == target:
                    return True
            elif mode == "both":
                if lowered == target or target in lowered:
                    return True
            else:  # contains
                if target in lowered:
                    return True
        return False

    # ------------------------------------------------------------------
    # 消息去重与自身消息过滤
    # ------------------------------------------------------------------
    def _is_self_message(self, event: AstrMessageEvent) -> bool:
        try:
            message_obj = getattr(event, "message_obj", None)
            self_id = str(getattr(message_obj, "self_id", "") or "")
            if not self_id:
                return False
            sender = getattr(message_obj, "sender", None)
            sender_id = str(getattr(sender, "user_id", "") or "")
            if sender_id and sender_id == self_id:
                return True
            try:
                return str(event.get_sender_id()) == self_id
            except Exception:  # noqa: BLE001
                return False
        except Exception:  # noqa: BLE001
            return False

    def _mark_seen(self, event: AstrMessageEvent) -> bool:
        """同一条消息只处理一次；返回 False 表示已经处理过。"""
        key = ""
        try:
            message_obj = getattr(event, "message_obj", None)
            key = str(getattr(message_obj, "message_id", "") or "")
            if key:
                key = f"{getattr(message_obj, 'self_id', '')}:{key}"
        except Exception:  # noqa: BLE001
            key = ""
        if not key:
            # 拿不到消息 ID 时退化为对象身份，AstrBot 不会对同一条消息重复派发同一处理器
            key = f"obj:{id(event)}"

        now = time.time()
        while self._seen:
            oldest_key = next(iter(self._seen))
            if now - self._seen[oldest_key] <= DEDUP_TTL:
                break
            self._seen.pop(oldest_key, None)

        if key in self._seen:
            logger.debug(f"[{PLUGIN_NAME}] 消息已处理过，跳过：{key}")
            return False

        self._seen[key] = now
        while len(self._seen) > DEDUP_MAX_SIZE:
            self._seen.popitem(last=False)
        return True

    # ------------------------------------------------------------------
    # 事件处理器：文字 + 视频在同一个处理器里完成
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_keyword_message(self, event: AstrMessageEvent) -> AsyncGenerator[Any, None]:
        try:
            if self._is_self_message(event):
                return
            text = (getattr(event, "message_str", "") or "").strip()
            if not text:
                return
            rule = self._match_rule(text)
            if rule is None:
                return
            if not self._mark_seen(event):
                return
        except Exception as exc:  # noqa: BLE001 - 预处理失败不影响机器人运行
            logger.error(f"[{PLUGIN_NAME}] 消息预处理失败：{exc}", exc_info=True)
            return

        reply_text = rule.get("reply_text") or ""
        text_first = rule.get("send_order", "text_first") != "video_first"

        try:
            # 1) text_first：先把固定文字发出去，再处理视频
            if text_first and reply_text:
                yield event.chain_result([Plain(reply_text)])

            # 2) 解析视频（可能涉及网络请求、下载）
            payload = await self._resolve_video(event, rule)

            # 3) 发送视频或降级提示
            async for result in self._emit_payload(event, payload):
                yield result

            # 4) video_first：视频之后再补发固定文字
            if not text_first and reply_text:
                yield event.chain_result([Plain(reply_text)])
        except Exception as exc:  # noqa: BLE001 - 任何异常都只提示、不崩溃
            logger.error(f"[{PLUGIN_NAME}] 处理消息失败：{exc}", exc_info=True)
            yield event.chain_result([Plain("视频发送失败，请稍后重试。")])

    async def _emit_payload(
        self, event: AstrMessageEvent, payload: Dict[str, Any]
    ) -> AsyncGenerator[Any, None]:
        component = payload.get("component")
        if payload.get("kind") == "video" and component is not None:
            yield event.chain_result([component])
            return
        text = payload.get("text") or ""
        if text:
            yield event.chain_result([Plain(text)])

    # ------------------------------------------------------------------
    # 视频解析：直链优先，失败则下载
    # ------------------------------------------------------------------
    async def _resolve_video(
        self, event: AstrMessageEvent, rule: Dict[str, Any]
    ) -> Dict[str, Any]:
        path = rule.get("video_path") or ""
        if not path:
            logger.warning(f"[{PLUGIN_NAME}] 规则 {rule.get('source')} 未配置 video_path")
            return self._text_payload("插件未配置视频路径，请联系管理员检查配置。")

        soft, hard = self._soft_limit(), self._hard_limit()

        try:
            info = await self._openlist_file_info(path)
        except OpenListError as exc:
            logger.warning(f"[{PLUGIN_NAME}] 获取文件信息失败 {path}：{exc}")
            return self._text_payload(f"视频获取失败：{exc.user_msg}")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 获取文件信息异常 {path}：{exc}", exc_info=True)
            return self._text_payload("视频获取失败：插件内部错误")

        size: Optional[int] = info.get("size")
        raw_url: str = info.get("raw_url") or ""

        # 下载前先按接口返回的大小判定，避免无效下载
        if size is not None and size > hard:
            logger.info(
                f"[{PLUGIN_NAME}] 视频超过硬限制，直接拦截：{path}（{self._fmt_size(size)}）"
            )
            return self._text_payload(self._too_large_text(size))

        if size is not None and size > soft:
            logger.info(
                f"[{PLUGIN_NAME}] 视频超过软限制，降级为下载链接：{path}（{self._fmt_size(size)}）"
            )
            return self._text_payload(self._link_text(path, raw_url, size))

        # 直链优先：Video.fromURL，由平台侧直接拉流
        if raw_url:
            direct_url = self._publicize(raw_url)
            if self._get_bool("verify_direct_url", True):
                ok, probed_size, content_type = await self._probe_url(direct_url)
            else:
                ok, probed_size, content_type = True, None, ""

            if ok and probed_size is not None and probed_size > hard:
                return self._text_payload(self._too_large_text(probed_size))
            if ok and probed_size is not None and probed_size > soft:
                return self._text_payload(self._link_text(path, raw_url, probed_size))
            if ok:
                try:
                    component = Video.fromURL(url=direct_url)
                    logger.info(
                        f"[{PLUGIN_NAME}] 使用直链发送视频：{direct_url}"
                        f"（type={content_type or 'unknown'}）"
                    )
                    return {"kind": "video", "component": component}
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[{PLUGIN_NAME}] 构造直链视频组件失败，转为下载：{exc}")

        # 兜底：下载到临时目录再发送
        return await self._download_and_build(event, path, raw_url, soft, hard)

    async def _download_and_build(
        self,
        event: AstrMessageEvent,
        path: str,
        raw_url: str,
        soft: int,
        hard: int,
    ) -> Dict[str, Any]:
        try:
            local_path, size = await self._download(path, raw_url, hard)
        except OpenListError as exc:
            if exc.passthrough:
                logger.info(f"[{PLUGIN_NAME}] 下载阶段终止：{exc}")
                return self._text_payload(exc.user_msg)
            logger.warning(f"[{PLUGIN_NAME}] 下载视频失败 {path}：{exc}")
            return self._text_payload(f"视频下载失败：{exc.user_msg}")
        except asyncio.TimeoutError:
            logger.warning(f"[{PLUGIN_NAME}] 下载视频超时：{path}")
            return self._text_payload("视频下载超时，请稍后重试。")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 下载视频异常 {path}：{exc}", exc_info=True)
            return self._text_payload("视频下载失败：插件内部错误")

        # 接口没给出大小时，以实际下载大小为准再判定一次
        if size > hard:
            self._drop_file(local_path)
            logger.info(f"[{PLUGIN_NAME}] 下载后超过硬限制，拦截：{path}（{self._fmt_size(size)}）")
            return self._text_payload(self._too_large_text(size))
        if size > soft:
            self._drop_file(local_path)
            logger.info(f"[{PLUGIN_NAME}] 下载后超过软限制，降级为链接：{path}（{self._fmt_size(size)}）")
            return self._text_payload(self._link_text(path, raw_url, size))

        try:
            component = Video.fromFileSystem(path=local_path)
        except Exception as exc:  # noqa: BLE001
            self._drop_file(local_path)
            logger.error(f"[{PLUGIN_NAME}] 构造本地视频组件失败：{exc}", exc_info=True)
            return self._text_payload("视频发送失败：无法读取本地文件。")

        self._track_temp_file(event, local_path)
        logger.info(f"[{PLUGIN_NAME}] 使用本地文件发送视频：{local_path}（{self._fmt_size(size)}）")
        return {"kind": "video", "component": component}

    # ------------------------------------------------------------------
    # 下载
    # ------------------------------------------------------------------
    async def _download(self, path: str, raw_url: str, hard: int) -> Tuple[str, int]:
        timeout_sec = self._get_int("download_timeout", 60)
        if timeout_sec <= 0:
            timeout_sec = 60

        self._sweep_temp_dir()
        target_dir = self._temp_dir()
        filename = os.path.basename(path.rstrip("/")) or "video.mp4"
        if "." not in filename:
            filename += ".mp4"
        local_path = os.path.join(
            target_dir, f"{int(time.time() * 1000)}_{os.getpid()}_{filename}"
        )

        token = await self._ensure_token()
        session = await self._get_session()

        candidates: List[str] = []
        if raw_url:
            candidates.append(raw_url)
        # OpenList 自身的下载接口，兼容 raw_url 需要额外签名/策略的场景
        try:
            candidates.append(self._api_url("/d" + quote(path, safe="/")))
        except OpenListError:
            pass

        last_error: Optional[OpenListError] = None
        for url in candidates:
            try:
                size = await self._stream_to_file(
                    session, url, local_path, token, timeout_sec, hard
                )
                return local_path, size
            except OpenListError as exc:
                last_error = exc
                self._drop_file(local_path)
                if exc.passthrough:
                    # 超过硬限制一类的确定性错误，没必要再换地址重试
                    raise
                logger.info(f"[{PLUGIN_NAME}] 下载失败，尝试下一个地址：{url} {exc}")
            except asyncio.TimeoutError:
                self._drop_file(local_path)
                last_error = OpenListError(
                    f"下载超时：{url}", f"下载超时（超过 {timeout_sec} 秒）"
                )
                logger.info(f"[{PLUGIN_NAME}] 下载超时：{url}")
            except Exception as exc:  # noqa: BLE001
                self._drop_file(local_path)
                last_error = OpenListError(f"下载异常：{url} {exc}", "下载失败：网络异常")
                logger.warning(f"[{PLUGIN_NAME}] 下载异常：{url} {exc}")

        raise last_error or OpenListError("没有可用的下载地址", "视频地址不可用")

    async def _stream_to_file(
        self,
        session: aiohttp.ClientSession,
        url: str,
        local_path: str,
        token: str,
        timeout_sec: int,
        hard: int,
    ) -> int:
        headers = {"User-Agent": f"AstrBot/{PLUGIN_NAME}/{PLUGIN_VERSION}"}
        if token:
            headers["Authorization"] = token
        timeout = aiohttp.ClientTimeout(total=timeout_sec, sock_connect=15)

        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        total = 0
        async with session.get(
            url, headers=headers, timeout=timeout, allow_redirects=True
        ) as resp:
            if resp.status in (401, 403):
                raise OpenListError(
                    f"HTTP {resp.status}：{url}", "OpenList 鉴权失败，请检查 Token 或账号密码"
                )
            if resp.status == 404:
                raise OpenListError(f"HTTP 404：{url}", "视频文件不存在，请检查 video_path")
            if resp.status >= 400:
                raise OpenListError(f"HTTP {resp.status}：{url}", f"下载失败（HTTP {resp.status}）")

            declared = resp.headers.get("Content-Length")
            if declared:
                try:
                    declared_size = int(declared)
                except (TypeError, ValueError):
                    declared_size = 0
                if declared_size > hard:
                    raise OpenListError(
                        f"文件过大：{declared_size}",
                        self._too_large_text(declared_size),
                        passthrough=True,
                    )

            with open(local_path, "wb") as fp:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    total += len(chunk)
                    if total > hard:
                        raise OpenListError(
                            f"文件超过硬限制：{total}",
                            self._too_large_text(total),
                            passthrough=True,
                        )
                    fp.write(chunk)

        if total == 0:
            raise OpenListError("下载内容为空", "下载失败：文件内容为空")
        return total

    # ------------------------------------------------------------------
    # OpenList API
    # ------------------------------------------------------------------
    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=120)
            )
        return self._session

    def _has_credentials(self) -> bool:
        """是否配置了可用凭据（Token 或完整的账号密码）。"""
        if self._get_str("openlist_token"):
            return True
        username = self._get_str("openlist_username")
        password = self._get("openlist_password", "")
        return bool(username and str(password or ""))

    async def _ensure_token(self, force_refresh: bool = False) -> str:
        """Token 优先；只有账号密码时自动登录换取 Token；都没配则按匿名访问。"""
        static_token = self._get_str("openlist_token")
        if not force_refresh:
            if static_token:
                return static_token
            if self._token:
                return self._token

        async with self._token_lock:
            if not force_refresh:
                if static_token:
                    return static_token
                if self._token:
                    return self._token

            username = self._get_str("openlist_username")
            password = self._get("openlist_password", "")
            password = "" if password is None else str(password)

            if not username or not password:
                if static_token:
                    # 无法刷新时退回配置里的 Token，交给调用方处理 401
                    return static_token
                if not username and not password:
                    # 一个凭据都没填：按匿名访问，不发送 Authorization 头
                    return ""
                raise OpenListError(
                    "账号或密码填写不完整",
                    "OpenList 用户名和密码需要同时填写（或改用 Token / 留空走匿名访问）",
                )

            self._token = await self._login(username, password)
            logger.info(f"[{PLUGIN_NAME}] 已使用账号密码登录 OpenList 获取 Token")
            return self._token

    async def _login(self, username: str, password: str) -> str:
        url = self._api_url("/api/auth/login")
        session = await self._get_session()
        timeout = aiohttp.ClientTimeout(total=20, sock_connect=10)
        try:
            async with session.post(
                url, json={"username": username, "password": password}, timeout=timeout
            ) as resp:
                text = await resp.text()
        except asyncio.TimeoutError as exc:
            raise OpenListError("登录 OpenList 超时", "登录 OpenList 超时") from exc
        except aiohttp.ClientError as exc:
            raise OpenListError(f"登录请求失败：{exc}", "无法连接 OpenList") from exc

        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise OpenListError(
                f"登录返回非 JSON：{text[:200]}", "OpenList 登录失败：返回数据异常"
            ) from exc

        if payload.get("code") != 200:
            message = payload.get("message") or payload.get("msg") or "登录失败"
            raise OpenListError(
                f"登录失败 code={payload.get('code')} message={message}",
                f"OpenList 登录失败：{message}",
            )

        data = payload.get("data") or {}
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise OpenListError("登录返回中没有 token", "OpenList 登录失败：未返回 Token")
        return str(token)

    async def _api_request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        retry: bool = True,
    ) -> Any:
        url = self._api_url(endpoint)
        token = await self._ensure_token()
        session = await self._get_session()
        headers = {"Content-Type": "application/json"}
        if token:
            # 匿名访问时不带 Authorization 头，避免空头部被 OpenList 判定为鉴权失败
            headers["Authorization"] = token
        timeout = aiohttp.ClientTimeout(total=30, sock_connect=10)

        try:
            async with session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403) and retry:
                    if not self._has_credentials():
                        # 匿名访问被拒：没有可用的凭据可刷新，直接给出可操作提示
                        raise OpenListError(
                            f"匿名访问被拒绝：HTTP {resp.status} {url}",
                            "该 OpenList 需要登录才能访问，请填写 Token 或账号密码",
                        )
                    logger.info(f"[{PLUGIN_NAME}] OpenList 鉴权失败，尝试刷新 Token 后重试")
                    await self._ensure_token(force_refresh=True)
                    return await self._api_request(
                        method, endpoint, params=params, json_body=json_body, retry=False
                    )
                status = resp.status
                text = await resp.text()
        except asyncio.TimeoutError as exc:
            raise OpenListError(f"请求超时：{url}", "连接 OpenList 超时") from exc
        except aiohttp.ClientError as exc:
            raise OpenListError(f"请求失败：{url} {exc}", "无法连接 OpenList") from exc

        if status >= 400:
            raise OpenListError(f"HTTP {status}：{text[:200]}", f"OpenList 返回 HTTP {status}")

        try:
            payload = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise OpenListError(
                f"返回非 JSON：{text[:200]}", "OpenList 返回了无法解析的内容"
            ) from exc

        if not isinstance(payload, dict):
            raise OpenListError("返回结构异常", "OpenList 返回数据异常")

        code = payload.get("code")
        if code != 200:
            message = payload.get("message") or payload.get("msg") or f"code={code}"
            raise OpenListError(
                f"接口失败 code={code} message={message}",
                self._friendly_api_message(str(message)),
            )
        return payload.get("data")

    @staticmethod
    def _friendly_api_message(message: str) -> str:
        lowered = message.lower()
        if "guest user is disabled" in lowered or "login please" in lowered:
            return "该 OpenList 不允许匿名访问，请填写 Token 或账号密码"
        if "not found" in lowered or "不存在" in message:
            return "视频文件不存在，请检查 video_path"
        if "password" in lowered:
            return "该路径需要密码，请在 OpenList 侧去掉访问密码"
        if "permission" in lowered or "denied" in lowered:
            return "OpenList 账号没有该路径的访问权限"
        return f"OpenList 返回错误：{message[:80]}"

    async def _openlist_file_info(self, path: str) -> Dict[str, Any]:
        data = await self._api_request(
            "POST", "/api/fs/get", json_body={"path": path, "password": ""}
        )
        if not isinstance(data, dict):
            raise OpenListError("fs/get 返回结构异常", "OpenList 返回数据异常")
        if data.get("is_dir"):
            raise OpenListError(f"{path} 是目录", "配置的视频路径指向目录而不是文件")

        size = data.get("size")
        try:
            size = int(size) if size is not None else None
        except (TypeError, ValueError):
            size = None

        return {
            "name": data.get("name") or "",
            "size": size,
            "raw_url": data.get("raw_url") or "",
        }

    # ------------------------------------------------------------------
    # 直链探测 / 公网地址替换
    # ------------------------------------------------------------------
    async def _probe_url(self, url: str) -> Tuple[bool, Optional[int], str]:
        """只拉 1 个字节，确认直链是否可用，并尽量拿到真实大小。"""
        session = await self._get_session()
        headers = {
            "Range": "bytes=0-0",
            "User-Agent": f"AstrBot/{PLUGIN_NAME}/{PLUGIN_VERSION}",
        }
        timeout = aiohttp.ClientTimeout(total=15, sock_connect=8)
        try:
            async with session.get(
                url, headers=headers, timeout=timeout, allow_redirects=True
            ) as resp:
                if resp.status not in (200, 206):
                    logger.info(
                        f"[{PLUGIN_NAME}] 直链不可用（HTTP {resp.status}），改为下载：{url}"
                    )
                    return False, None, ""

                content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                total: Optional[int] = None
                content_range = resp.headers.get("Content-Range") or ""
                if "/" in content_range:
                    try:
                        total = int(content_range.rsplit("/", 1)[1])
                    except (TypeError, ValueError):
                        total = None
                if total is None:
                    length = resp.headers.get("Content-Length")
                    if length:
                        try:
                            length_int = int(length)
                            # 206 时 Content-Length 只是本段长度，不能当文件大小
                            if not (resp.status == 206 and length_int <= 1):
                                total = length_int
                        except (TypeError, ValueError):
                            total = None

                if content_type.startswith("text/"):
                    logger.info(
                        f"[{PLUGIN_NAME}] 直链返回网页而不是视频（{content_type}），改为下载"
                    )
                    return False, total, content_type
                return True, total, content_type
        except Exception as exc:  # noqa: BLE001
            logger.info(f"[{PLUGIN_NAME}] 直链探测失败，改为下载：{exc}")
            return False, None, ""

    def _publicize(self, url: str) -> str:
        """把内网 API 地址替换成对外可访问的公网地址，供平台侧直接拉流。"""
        if not url:
            return url
        public_base = self._get_str("public_openlist_url")
        if not public_base:
            return url
        public_base = public_base.rstrip("/")
        internal_base = self._openlist_base()
        if internal_base and url.startswith(internal_base):
            return public_base + url[len(internal_base):]
        try:
            source = urlsplit(url)
            target = urlsplit(public_base)
            if target.scheme and target.netloc:
                return urlunsplit(
                    (target.scheme, target.netloc, source.path, source.query, source.fragment)
                )
        except Exception:  # noqa: BLE001
            pass
        return url

    def _public_link(self, path: str, raw_url: str) -> str:
        """降级时给用户的下载链接。

        raw_url 一般自带签名，匿名可直接下载，优先使用；没有 raw_url 时退回
        OpenList 自己的 /d/ 下载路径（需要该文件对外可访问）。
        """
        if raw_url:
            return self._publicize(raw_url)
        public_base = self._get_str("public_openlist_url")
        encoded = quote(path, safe="/")
        if public_base:
            return public_base.rstrip("/") + "/d" + encoded
        base = self._openlist_base()
        return base + "/d" + encoded if base else encoded

    # ------------------------------------------------------------------
    # 临时文件
    # ------------------------------------------------------------------
    def _temp_dir(self) -> str:
        custom = self._get_str("temp_dir")
        base = custom or os.path.join(tempfile.gettempdir(), PLUGIN_NAME)
        os.makedirs(base, exist_ok=True)
        return base

    def _track_temp_file(self, event: AstrMessageEvent, path: str) -> None:
        """优先交给 AstrBot 统一清理，否则延迟兜底删除。"""
        try:
            tracker = getattr(event, "track_temporary_local_file", None)
            if callable(tracker):
                tracker(path)
                return
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 交给 AstrBot 托管临时文件失败：{exc}")

        task = asyncio.create_task(self._delayed_remove(path))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _delayed_remove(self, path: str) -> None:
        try:
            await asyncio.sleep(FALLBACK_CLEANUP_DELAY)
            self._drop_file(path)
            logger.debug(f"[{PLUGIN_NAME}] 已清理临时视频文件：{path}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 清理临时文件失败 {path}：{exc}")

    @staticmethod
    def _drop_file(path: str) -> None:
        try:
            if path and os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass

    def _sweep_temp_dir(self) -> None:
        """定期清理历史残留，最多每 10 分钟扫一次。"""
        now = time.time()
        if now - self._last_sweep < 600:
            return
        self._last_sweep = now
        try:
            base = self._temp_dir()
            for name in os.listdir(base):
                full = os.path.join(base, name)
                try:
                    if os.path.isfile(full) and now - os.path.getmtime(full) > TEMP_FILE_TTL:
                        os.remove(full)
                except OSError:
                    continue
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[{PLUGIN_NAME}] 清理临时目录失败：{exc}")

    # ------------------------------------------------------------------
    # 文本工具
    # ------------------------------------------------------------------
    @staticmethod
    def _text_payload(text: str) -> Dict[str, Any]:
        return {"kind": "text", "text": text}

    @staticmethod
    def _fmt_size(size: Optional[int]) -> str:
        if not size or size <= 0:
            return "未知大小"
        value = float(size)
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024 or unit == "GB":
                if unit == "B":
                    return f"{int(value)} B"
                return f"{value:.1f} {unit}"
            value /= 1024
        return f"{value:.1f} GB"

    def _too_large_text(self, size: Optional[int]) -> str:
        return (
            f"文件过大，无法发送（当前 {self._fmt_size(size)}，"
            f"QQ 单条视频上限 {self._hard_mb()}MB）。"
        )

    def _link_text(self, path: str, raw_url: str, size: Optional[int]) -> str:
        link = self._public_link(path, raw_url)
        text = (
            f"这个视频有 {self._fmt_size(size)}，超过 QQ 单条视频 {self._soft_mb()}MB 的发送上限，"
            f"发不了视频，先给你下载链接："
        )
        if link:
            text += f"\n{link}"
        return text
