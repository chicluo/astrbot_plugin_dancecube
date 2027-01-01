<div align="center">

<img src="logo.png" width="120" alt="舞小鲸" />

# 舞小鲸 · 舞立方查询

**查分、曲库、成绩导出，一条指令搞定，还能推算战力。**

[![License](https://img.shields.io/badge/License-PolyForm%20Noncommercial-1f6feb)](https://polyformproject.org/licenses/noncommercial/1.0.0)
[![Version](https://img.shields.io/badge/dynamic/yaml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fchicluo%2Fastrbot_plugin_dancecube%2Fmain%2Fmetadata.yaml&query=%24.version&label=version&color=2ea043&cacheSeconds=300)](https://github.com/chicluo/astrbot_plugin_dancecube)
[![AstrBot](https://img.shields.io/badge/AstrBot-%E2%89%A54.30.0-6f42c1)](https://github.com/AstrBotDevs/AstrBot)
[![Platform](https://img.shields.io/badge/QQ-aiocqhttp%20%7C%20qq__official-4f9cf9)]()
[![AstrBot Market](https://img.shields.io/badge/AstrBot-%E6%8F%92%E4%BB%B6%E5%B8%82%E5%9C%BA-6f42c1)](https://cloud.astrbot.app/plugin/chicluo/astrbot_plugin_dancecube)
[![powered by dsh](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)

</div>

> 「舞小鲸」＝舞立方 ＋ DeepSeek 的鲸：整个插件由 DeepSeek 编写，连这份说明也是——它只是换个名字游过来。
>
> 体验群：**566567000**

## 功能

| 指令 | 作用 |
|---|---|
| `/舞立方登录` | 扫码绑定舞立方账号 |
| `/手机号登录 [手机号]` | 手机号 + 图形验证码 + 短信验证码登录。**首次必须私聊**并带手机号；登录成功后记住号码，之后群里直接发 `/手机号登录` 即可复用 |
| `/图形验证码 <码>` | 手动输入图形验证码。多数情况插件会用 OCR 自动识别并直接发短信，只有识别失败时才需要这一步 |
| `/短信验证码 <码>` | 输入收到的短信码完成登录，**5 分钟内有效** |
| `/mydc` | 个人信息图（积分 / 全连率 / 排名 / 金币 / 天梯） |
| `/查看 <对方ID>` | 查看他人信息图（复用 `/mydc` 模板）；看不到的字段显示「已隐藏」；查自己的 ID 等同 `/mydc`。查询他人按会话开关，默认关闭：`/查看 开`（群聊仅主控可开，私聊自己可开）/ `/查看 关` / `/查看 状态` |
| `/myrt` | B15 + R15 战力分析图；追加 `<对方ID>` 时 R15 换成 **N15 最新记录**（取全量成绩的 `RecordTime` 倒序前 15 条，每条谱面一条）。填自己的 ID 也出 N15，其余字段照「查自己」给 |
| `/myrtb30` / `/myrtb50` / `/myrtap30` | B30 / B50 / AP30 战力分析图；末尾加 `<对方ID>` 可生成他人图（对方隐藏则拒绝） |
| `/myrtr12` | R12 滚动池推算图：列出池内 12 条成绩、轮动规则，并给出预测总战力与官方值的差（BETA） |
| `/曲目 <曲名或ID>` | 曲库查询：音乐ID / 定数 / 物量 / 时长 / 比特率（简繁互搜） |
| `/曲目 官谱全表` | 导出官谱全表 xlsx（每个谱面一行） |
| `/曲目 自制谱全表` | 导出自制谱全表 xlsx（每个商品一行，含时长与码率） |
| `/导出成绩 [官谱\|自制谱\|天梯\|天梯S5\|全民星\|战队] [对方ID]` | 导出成绩为 xlsx；带范围时只导对应来源。天梯可加分赛季（`天梯S5`），含逐局分数变化与结算后总分；全民星含分数变化；战队含分数与对手 ID。末尾加对方 ID 可导出他人成绩（对方隐藏时拒绝） |
| `/收藏 增加\|添加 <曲目ID>` | 加进游戏内收藏；先查账号可见曲库，看不见的（自制谱/未解锁/已下架）直接拒绝 |
| `/收藏 删除\|移除 <曲目ID>` | 从游戏内收藏移除 |
| `/收藏 导出` | 导出收藏曲目的成绩表，格式与 `/导出成绩` 一致 |
| `/曲库补全` | 批量探测缺时长/码率的自制谱（仅主控）；拉取期间单曲查询会提示稍后再试 |
| `/曲目推送 开` / `关` / `状态` | 谱面更新推送：每天 10:05–10:25 检测到新增/下架时通知（开关仅主控可用） |
| `/立即推送` | 立刻刷新曲库并推送变更，不等定时（仅主控） |
| `/舞立方退出` | 清除登录凭证 |

**关于两条验证码指令**：

- 等验证码时**直接回复那条码**就行，插件按当前进度自动判断是图形码还是短信码。群里要先叫醒机器人——`@机器人` 或带 `/`（如 `/1a2b3`）都行；私聊直接发（`1a2b3`）即可。开了全量消息的群，不 @ 也能收到消息，但裸数字不算唤醒，得带 `/`。两条指令本身保留，流程中断时用它续上。
- 这套捷径只用插件公开 API（`event_message_type` 过滤 + `is_at_or_wake_command` 唤醒标记），AstrBot **4.30.0 及以上**原生支持，**不需要修改 AstrBot 框架**；市场安装版和本地版行为一致。

## 快速开始

> 手机号登录的图形验证码会尽量用 OCR 自动识别：装了 `ddddocr`（或
> `rapidocr_onnxruntime`）就完全自动，一个都没装也能用——识别不出来时
> 插件会把验证码图片发出来，发 `/图形验证码 <码>` 手动输入即可。

1. 安装 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（要求 ≥ 4.30.0）；也可以直接从 AstrBot 插件市场搜索「舞小鲸」安装
2. 把本目录放进 `data/plugins/`
3. 安装依赖：`pip install -r requirements.txt`
4. 在面板里填好 `owner_qq`（`export_dir` 可留空），到群里发 `/舞立方登录`

> **Python 需要 3.12 或更高**。AstrBot 4.30.0 的 `requires-python` 是 `>=3.12`；插件代码语法基线虽是 3.10（`object | None` 注解），但实际运行环境按 AstrBot 的要求走。简繁互搜用的 OpenCC 预编译包从 3.10 起可用。

> ⚠️ **初次部署请用不常用的小号**：插件会调用官方接口拉曲库与成绩，存在被风控甚至封禁的风险；测试期间没遇到，但不代表不会发生。
>
> 拉曲库**只会用 `library_uids` 里指定的账号**（留空时只用最先登录的那个），不会拿群友的账号去刷。不同账号的官方曲库并不一致（实测能差 100 首以上），插件对这些账号取并集，让每个人都能查到别人机台上的曲子；想让曲库更全，就多登录几个你自己的小号，把它们的 ID 填进 `library_uids`。

## 配置

| 配置项 | 说明 |
|---|---|
| `owner_qq` | 机器人主人 QQ |
| `allowed_groups` | 允许使用的群标识，填 `*` 表示全部。**aiocqhttp 填真实群号；qq_official 填 group_openid**（形如 `C0A...`） |
| `allow_private` | 允许好友私聊使用（仅 aiocqhttp 有效，官方个人开发者没有 C2C 私聊权限） |
| `export_dir` | 成绩导出目录，可留空：留空时用 `plugin_data/astrbot_plugin_dancecube/export/`；填自定义路径时必须在该数据目录内，否则忽略 |
| `catalog_ttl_minutes` | 曲库全表缓存分钟数，默认 30 |
| `qr_timeout_seconds` | 扫码登录超时秒数 |
| `insecure_tls` | 关闭 HTTPS 证书校验，默认 `false`。**默认不要开启**，只有官方证书链确实出问题的老环境才临时打开 |
| `login_admin_only` | 只允许主人发起登录，默认 `false` |

## 换到别的 bot 框架

业务逻辑全在 `core/service.py`，**不依赖 AstrBot**（`core/` 里 `import astrbot` 为 0）。
`main.py` 这一层作为 AstrBot 入口，也只 import [`astrbot.api`](https://docs.astrbot.app) 下的公开接口
（不碰 `astrbot.core.*` 内部模块），因此框架小版本升级不会因为内部路径变化而崩。
接入其他框架只需要写一层翻译：

1. 构造 `DanceCubeService(config, data_dir, bundled_data_dir, notifier, logger)`；
2. 把消息整理成 `RequestContext(user_id, group_id, is_group, platform, text, origin, raw)`；
   `raw` 传框架的原始 event（可选，不传就是 `None`）。core 只把它原样透传给 notifier、不读任何属性，
   因此不破坏框架无关；QQ 官方通道要靠它才有被动回复能力（见第 4 步）；
3. `async for reply in service.song(ctx): ...`，把 `Text` / `Image` / `File` 自己发出去；
4. 登录完成后的通知走 `notifier(ctx, replies)`（没有就只记日志）。notifier 里能拿到 `ctx.raw` 时
   优先用它回包（被动回复，走原消息的上行额度），拿不到再按会话标识主动发送——
   QQ 官方通道在群聊里对主动消息限制很严，轮询几十秒后补发会被判「无权限」；
5. `origin` 是会话标识，格式建议 `平台实例:消息类型:会话`（AstrBot 的 UMO 就是这个形状）。
   它同时被 `bound_platform` / `per_platform` 用来判断「这条消息属于哪个机器人实例」，
   自定义格式时保持前缀稳定即可。

`examples/nonebot2_adapter.py` 是 NoneBot2（OneBot v11）的完整示例。
Koishi / Yunzai 这类非 Python 框架，建议把 core 包一层 FastAPI 当 HTTP 服务调，而不是重写。

三个要注意的差异：

- 群标识：`qq_official` 是 `group_openid`，OneBot 是数字群号，`allowed_groups` 要按平台填；
- 发文件：OneBot 有 `upload_group_file`（真群文件），官方 API 只有聊天富媒体；
- 多机器人：一个进程跑多个机器人账号时，用 `bound_platform`（只在一个实例响应）或
  `per_platform`（按实例分别配群白名单、主人等）隔离，否则同一指令会在所有账号上同时应答。

## 注意事项

- **Linux 需要中文字体**。插件按 `msyh.ttc` → `wqy-zenhei.ttc` → `NotoSansCJK` → `PingFang` 顺序找字体，一个都没有时图中中文会变成方块（日志会警告）。Debian/Ubuntu：`apt install fonts-wqy-zenhei`。
- 扫码登录需要用户在机器上操作，二维码会直接发到聊天里。**非本人请勿扫码**：扫码即授权该条指令的发起者使用你的账号，登录成功消息会回显绑定的角色，异常容易被发现；每次绑定都会写一条审计日志。
- 登录凭证以**明文 JSON** 存在 `plugin_data/astrbot_plugin_dancecube/tokens/` 下，插件会把目录收紧到 `0700`、文件收紧到 `0600`；部署在共享机器上时建议再确认一次权限。
- 同一用户 30 秒内只处理一次请求（登录单独 10 秒冷却、单独计时，扫码成功后立刻查询不会被拦）。
- 成绩导出目录必须存在，否则导出失败。
- **HTTPS 默认校验证书**。只有确实撞上官方证书链问题的老环境，才建议打开 `insecure_tls`——打开后 token 可能被同一网络里的中间人截获，启动日志会警告。
- 曲风统一取 `MusicCategoryNew`：`1 国语 / 2 粤语 / 3 韩文 / 4 欧美 / 6 其他`；官谱、自制谱都有，补充表里未回填的段位/下架曲留空。
- `/曲目` 是强制指令，不会被自然语言触发。
- **查询他人按每个群/私聊单独开关，默认关闭**（`/查看 开|关|状态`）：群聊只有主控能开关，私聊自己就能开关；没开时带对方 ID 的 `/查看`、`/导出成绩`、`/myrtb30|b50|ap30` 都会提示未开启，不影响查自己。状态存在 `plugin_data/astrbot_plugin_dancecube/other_query.json`。
- 曲库全表生成后会缓存在 `plugin_data/astrbot_plugin_dancecube/tmp/catalog/`，`catalog_ttl_minutes` 内再有人要就直接重发上次的文件，不重新拉库。
- **群文件容量查不了**：QQ 官方机器人 API 只有群信息（`/v2/groups/{group_openid}/info`）和群聊富媒体上传（`/v2/groups/{group_openid}/files`），没有群文件列表或容量接口；机器人发的文件走聊天富媒体、不落群文件空间，所以群文件满不会导致发送失败。发送失败时插件会把常见原因（超 200MB、限流、凭证过期）翻成人话提示。
- 插件自带一份曲库快照（`data/*.json`，约 4.3 MB），首次部署时自动复制到 `plugin_data`，不用等全量拉取；数据过期后会在 24 小时内自动刷新。
- **曲库快照也可以不用**：删掉 `data/` 目录后，插件会按原流程从官方接口拉取（官谱约 1 秒、自制谱约 1 分钟），前提是已经有人 `/舞立方登录` 过——拉取要借用一个已登录用户的 token。
- 难度标签与机型：`[初]` / `[中]` / `[高]` 经典三档，**二代机可玩**；`[S+]`（show+）和 `[秀]` 都**只能在秀机（舞立方秀）上玩**，二代机玩不了。
- 谱面更新推送：每天 **10:05–10:25** 之间的随机时刻刷新检测一次，**检测完立即推送**，不会半夜扰人；主控可随时用 `/立即推送` 手动触发一次「刷新 + 推送」。状态存在 `plugin_data/astrbot_plugin_dancecube/push_targets.json`。

## 开发花销

只算插件功能本身（按工具调用路径归属轮次，且只计自费线路，截至 2027-01-01）：

- 9,859 次请求
- Token 合计约 **33.39 亿**（自费 20.42 亿 ／ 免费线路 12.97 亿）
- 约 **¥56.80**（DeepSeek 峰谷价估算，不含部署运维与闲聊）
- 口径：先用 `tool/call` 里出现的项目路径判断每一轮属于哪个项目（按「会话 + 轮次」定位，避免不同会话的同号轮次互相覆盖），再按 `model/selection` 挑出自费线路计费；modelscope、trae 等免费线路的 token 不折算成钱
- 其中浮动价线路（`a6api-deepseek-flash`，239 次调用）已按渠道后台的实际扣费账单结算，计 **¥1.65**；这类线路的官方单价会变，不按固定倍率估算

## 许可证

[PolyForm Noncommercial 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0) —— **禁止商业使用**。

- 允许：个人学习、研究、测试、业余项目，以及慈善、教育、公共研究、公共安全、环保、政府机构等非商业使用；可以修改和再分发，但必须保留许可证文本与署名。
- 不允许：任何以盈利为目的的使用，包括但不限于付费服务、商业产品内置、以商业运营的机器人部署。
- **不提供商业授权**：本项目只供免费使用，不接受商业授权申请；任何商业用途一律不被许可。

> 说明：2026-11-17 之前以 MIT 发布的版本仍按当时的 MIT 授权，从本次变更（commit「docs: 许可证改为 PolyForm Noncommercial」）之后的版本起适用上述许可证。

> 依赖许可：openpyxl（MIT）、tinytag（MIT）、OpenCC（Apache-2.0），均为宽松许可，与本项目许可证不冲突，打包分发也不会引入传染性条款。**绘图不依赖 Pillow**——PNG 编解码、字体解析、光栅化和 JPEG 解码都是插件自带的（`core/raster.py`、`core/jpeg.py`）。（早期版本用的 mutagen 是 GPL-2.0-or-later，已替换；简繁互搜曾用 zhconv，因转换表源自 MediaWiki 的 GPLv2+，已换成 OpenCC。）

## 免责声明

- 本插件为**第三方非官方工具**，与舞立方游戏及其运营方无任何关联，未获得官方授权或认可。
- 本插件为**独立作品**，仅通过 AstrBot 公开 API 交互，**不包含 AstrBot 源代码**；AstrBot 本体遵循 AGPLv3，与本插件许可相互独立。
- 本项目**仅允许非商业用途**，具体范围见上文「许可证」；通过本插件生成的图片、表格等输出内容同样不得用于商业用途。
- 数据来自游戏官方接口或公开 WIKI，接口可能随时变更，不保证可用性；插件内置的曲库快照、曲目信息等数据版权归原权利人所有，仅作本地缓存与学习研究使用，不代表授权。
- 使用本插件产生的一切后果由使用者自行承担。
