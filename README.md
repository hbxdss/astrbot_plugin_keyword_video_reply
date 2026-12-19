# astrbot_plugin_keyword_video_reply

关键词触发固定文字并发送 OpenList 视频，支持顺序配置与大小降级。

一条消息命中关键词后，**在同一个事件处理器里**同时完成两件事：

1. 发送一段固定文字（`reply_text`）；
2. 从 OpenList 取出指定视频，作为视频消息发出去。

不需要「关键词回复插件 + OpenList 插件」两个插件串联，也不会出现「文字发了、视频没了」的半截回复。

---

## 功能特性

- **单插件闭环**：文字与视频由同一个处理器按配置顺序发出。
- **关键词匹配**：支持 `contains`（包含）、`exact`（精确）、`both`（两者都启用）；命中第一条规则后停止匹配后续规则。
- **多规则顺序匹配**：`rules` 列表按顺序逐条匹配，可给不同关键词配不同视频。
- **发送顺序可配**：`text_first`（默认，先文字后视频）/ `video_first`（先视频后文字）。
- **直链优先**：优先使用 OpenList `/api/fs/get` 返回的 `raw_url`，通过 `Video.fromURL` 交给平台侧拉流。
- **下载兜底**：直链不可用、需要认证或返回网页时，自动下载到临时目录后用 `Video.fromFileSystem` 发送，发送后清理临时文件。
- **双认证方式**：Token 与账号密码都支持；只填账号密码时插件自动登录换取 Token，Token 优先级更高，鉴权失效会自动刷新一次。
- **公网地址替换**：API 在内网、对外需要公网域名时配置 `public_openlist_url`，插件自动替换直链与下载链接的地址。
- **QQ 视频大小主动降级**（见下表），不依赖平台自动降级，也不会先下载再报错。
- **异常全部软处理**：获取失败、认证失败、下载超时、文件不存在都给用户一句简短提示并写日志，不会让插件崩溃。
- **同一条消息只处理一次**，机器人自己发出的消息不触发。

### QQ 官方机器人视频大小策略

| 视频大小 | 插件行为 |
| --- | --- |
| ≤ 30MB（软限制） | 正常使用 `Video` 组件发送 |
| 30MB < 大小 ≤ 200MB | 不发视频，主动降级为「视频下载链接 + 文字提示」 |
| > 200MB（硬限制） | 直接拦截，**不下载**，提示「文件过大，无法发送」 |

大小判定顺序：先用 `/api/fs/get` 返回的 `size` 判定 → 直链探测时用 `Content-Range` / `Content-Length` 复核 → 下载结束后再用实际字节数兜底。任一环节超过硬限制立即中断，不会白下载、也不会把平台报错抛给用户。

软/硬限制可在 WebUI 中调整（默认 30MB / 200MB）。

---

## 目录结构

```
astrbot_plugin_keyword_video_reply/
├── main.py              # 插件主体：事件处理器 + OpenList 客户端 + 大小降级
├── metadata.yaml         # 插件元数据（name/author/version/desc 必填）
├── _conf_schema.json     # WebUI 配置表单
├── requirements.txt      # 第三方依赖
├── README.md
├── LICENSE
└── .gitignore
```

---

## 安装

1. 把本仓库放到 AstrBot 的插件目录：

   ```bash
   cd AstrBot/data/plugins
   git clone https://github.com/hbxdss/astrbot_plugin_keyword_video_reply.git
   ```

2. 重启 AstrBot，或在 WebUI「插件」页重载插件；
3. 打开插件配置，填写 OpenList 地址与认证信息，保存。

也可以在 WebUI「插件 → 从链接安装」中直接填仓库地址安装。

---

## 配置说明

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `keywords` | list | `["来点视频"]` | 触发关键词列表 |
| `match_mode` | string | `contains` | `contains` / `exact` / `both` |
| `reply_text` | text | `这就把视频发给你，稍等一下～` | 固定回复文字，留空则只发视频 |
| `send_order` | string | `text_first` | `text_first` / `video_first` |
| `video_path` | string | `/movies/demo.mp4` | OpenList 中的视频绝对路径 |
| `rules` | template_list | `[]` | 多规则，按顺序匹配，命中即停 |
| `openlist_base_url` | string | `http://127.0.0.1:5244` | 插件访问 OpenList 的 API 地址 |
| `public_openlist_url` | string | 空 | OpenList 公网地址，用于替换直链/下载链接 |
| `openlist_token` | string（secret） | 空 | 优先级最高的认证方式 |
| `openlist_username` | string | 空 | 账号密码认证 |
| `openlist_password` | string（secret） | 空 | 账号密码认证 |
| `download_timeout` | int | `60` | 下载总超时（秒） |
| `verify_direct_url` | bool | `true` | 发送前用 Range 请求探测直链可用性 |
| `qq_soft_limit_mb` | int | `30` | 超过则降级为下载链接 |
| `qq_hard_limit_mb` | int | `200` | 超过则直接拦截 |
| `temp_dir` | string | 空 | 临时下载目录，留空用系统临时目录 |

> `openlist_password` 与 `openlist_token` 在 Schema 中设置了 `secret: true`，WebUI 中会遮罩显示。注意这只是遮罩，不是加密存储，请勿把 `data/config/` 下的配置文件公开。

### 多规则示例

`rules` 非空时优先使用它，按列表顺序匹配，第一条命中的规则立即生效、不再继续匹配：

| 顺序 | keyword | reply_text | video_path |
| --- | --- | --- | --- |
| 1 | 猫猫视频 | 来啦，猫猫 | /movies/cat.mp4 |
| 2 | 狗狗视频 | 来啦，狗狗 | /movies/dog.mp4 |

规则里 `reply_text` / `video_path` 留空时，会沿用上方的全局同名配置；全局的 `match_mode` 与 `send_order` 对所有规则生效（也可以在配置 JSON 中给单条规则加 `match_mode` / `send_order` / `enabled` 字段做覆盖）。

> 提示：关键词之间存在包含关系时（例如「大视频」与「超大视频」），把更具体的规则排在前面，否则会被前一条包含匹配先命中。

---

## OpenList 准备

1. **地址**：`openlist_base_url` 填插件所在机器能访问的地址，例如 `http://127.0.0.1:5244` 或 `http://10.0.0.2:5244`，不要带结尾斜杠。
2. **认证**（二选一，Token 优先）：
   - Token：登录 OpenList →「个人资料 → 令牌」，或调用 `POST /api/auth/login` 拿 `data.token`；
   - 账号密码：只填 `openlist_username` / `openlist_password`，插件会自动登录换取 Token，并在鉴权失效时刷新。
3. **路径**：`video_path` 用 OpenList 里看到的绝对路径，如 `/movies/demo.mp4`。指向目录会提示「配置的视频路径指向目录」。
4. **公网访问**：如果 OpenList 在内网、而 QQ 服务器需要从公网拉流，填写 `public_openlist_url`（如 `https://pan.example.com`）。插件会：
   - 把 `raw_url` 中的内网地址替换为公网地址后再传给 `Video.fromURL`；
   - 降级时给出的下载链接同样使用公网地址：优先 `raw_url`（一般自带签名、匿名可下），没有 `raw_url` 时用 `{public_openlist_url}/d/{路径}`。

---

## 工作流程

```
收到消息
  └─ 过滤自身消息 → 取 event.message_str → 按顺序匹配规则 → 消息去重
       └─ 命中规则
            ├─ text_first：先 yield 文字结果
            ├─ /api/fs/get 取 size 与 raw_url
            │    ├─ size > 200MB  → 提示「文件过大，无法发送」，不下载
            │    ├─ 30MB < size  → 提示 + 下载链接
            │    └─ 其余 → 直链探测
            │          ├─ 可用 → Video.fromURL 发送
            │          └─ 不可用/需认证 → 下载临时文件 → Video.fromFileSystem 发送 → 清理
            └─ video_first：再 yield 文字结果
```

---

## 常见问题

**Q：视频发出去了，但播放失败 / 平台提示无法获取媒体？**
A：多数是直链对平台不可达。确认 `public_openlist_url` 填的是公网可访问地址；或临时关闭 `verify_direct_url` 之外，直接依赖下载兜底（下载模式要求 AstrBot 与协议端共享文件系统，例如同一台机器或同一个挂载目录）。

**Q：使用 aiocqhttp（OneBot）时视频发不出去？**
A：`Video.fromFileSystem` 要求协议端能读到同一路径的文件。请把 `temp_dir` 指向与协议端共享的目录，或在直链模式（`Video.fromURL`）下使用。

**Q：日志出现 `401/403`？**
A：Token 过期或账号密码错误。插件会自动尝试用账号密码刷新一次；两个都没配好时会直接给用户提示「OpenList 鉴权失败」。

**Q：怎么只回复文字、不发视频？**
A：本插件的定位是文字 + 视频，若要纯文字回复请用关键词回复类插件。把 `video_path` 留空时插件会提示管理员补配置。

---

## 发布流程

1. 把代码推送到 GitHub 公开仓库（仓库根目录即为插件目录，`metadata.yaml` 放在根目录）。
2. 注册 AstrBot Cloud 账号，前往插件发布页面提交插件。
3. 仓库 URL 使用 `https://github.com/{owner}/{repo}` 格式；`author` 和 `name` 必须与 `metadata.yaml` 中的值保持一致（两者共同组成插件 ID `author/name`）。
4. 发布后插件 ID（`author/name`）保持稳定，不要随意修改；后续升级只改 `version`，并按语义化版本递增。

发布前自检：

- [x] `metadata.yaml` 前四个字段 `name` / `author` / `version` / `desc` 均为非空字符串，`version` 用引号包裹；
- [x] `_conf_schema.json` 是合法 JSON，密码 / Token 字段带 `secret: true`；
- [x] 代码中没有硬编码 OpenList 地址、账号、密码、Token；
- [x] `.gitignore` 已排除 `__pycache__`、`.git`、`node_modules` 等；
- [x] 打包体积不超过 16MB（不要把视频、日志、虚拟环境提交进仓库）。

---

## 许可证

[MIT](./LICENSE)
