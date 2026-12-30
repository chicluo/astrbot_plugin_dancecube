"""舞立方（Dance Cube）QQ 机器人插件 —— AstrBot 入口。

命令：
  /舞立方登录  —— 生成二维码，仅触发者扫码；成功后记住该 QQ 的 token 并展示个人信息
  /手机号登录  —— 手机号 + 图形验证码 + 短信验证码登录；不带号码时复用上次用过的
  /图形验证码  —— 手动补输入图形验证码（OCR 自动识别失败时用）
  /短信验证码  —— 输入收到的短信码，5 分钟内有效
                  两条都有「直接回复」的捷径：等码时回 /<码>（私聊可省斜杠），
                  插件按当前进度判断是图形码还是短信码；两条指令本体重在保底
  /mydc        —— 个人信息图（积分 / 全连率 / 全国排名 / 金币 / 游玩次数 / 天梯）
  /查看        —— 查看他人信息（/查看 <对方ID>），复用 /mydc 的卡片模板；
                  /查看 开|关|状态 管理当前群/私聊的开关（默认关，群聊仅主控可开）
  /myrt        —— B15 + R15 战力分析图（他人没有 R15，改给 B15 + N15 最新记录）
  /myrtb30     —— B30 战力分析图
  /myrtb50     —— B50 战力分析图
  /myrtap30    —— AP30 战力分析图
                  （以上四条末尾加 <对方ID> 可生成他人图；R15 只给本人，他人走全量成绩的 RecordTime 出 N15）
  /曲目        —— 曲库查询 / 官谱全表 / 自制谱全表
  /曲库补全    —— 批量探测缺时长/码率的自制谱（仅主控）；期间单曲查询会提示稍后再试
  /导出成绩    —— 导出成绩为 xlsx；参数：官谱 / 自制谱 / 天梯[S5] / 全民星 / 战队，
                  末尾加 <对方ID> 可导出他人成绩（对方隐藏则拒绝）
  /收藏        —— 增加/删除 <曲目ID>（添加/移除同名）或导出收藏曲目的成绩表
  /舞立方退出  —— 清除当前 QQ 的 token

业务逻辑全在 `core/service.py`，这一层只做「AstrBot 事件 ↔ RequestContext/Reply」
的翻译。换其他 bot 框架时，照这个文件再写一个 adapter 即可，core 不用动。

权限：好友私聊可用（仅 aiocqhttp）；群聊需群标识在 allowed_groups 配置里，
      aiocqhttp 填真实群号，qq_official 填 group_openid。
"""
import logging
from pathlib import Path

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, star
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .core.service import (
    DanceCubeService,
    File,
    Image,
    RequestContext,
    Text,
    file_send_hint,
    safe_error,
)

PLUGIN_NAME = "astrbot_plugin_dancecube"


class DanceCube(star.Star):
    def __init__(self, context: star.Context, config: AstrBotConfig) -> None:
        super().__init__(context, config)
        # AstrBot 4.28 起才给插件注入专用 logger（`Star.logger`）。更老的版本
        # （市场沙箱会拿 4.26.x 之类的最低版本试加载）没有这个属性，直接用它
        # 会 AttributeError，整个插件被判 import 失败。退到全局 logger 即可，
        # 日志少一层按插件过滤，但功能不受影响。
        if not getattr(self, "logger", None):
            self.logger = logging.getLogger("astrbot")
        base = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.service = DanceCubeService(
            config=config,
            data_dir=base,
            bundled_data_dir=Path(__file__).resolve().parent / "data",
            notifier=self._notify,
            logger=self.logger,
        )
        self.service.start()

    # ------------------------------------------------------------ 翻译层
    def _platform(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_platform_name() or "")
        except Exception:  # noqa: BLE001
            return ""

    def _ctx(self, event: AstrMessageEvent) -> RequestContext:
        try:
            message_type = event.get_message_type()
        except Exception:  # noqa: BLE001
            message_type = MessageType.OTHER_MESSAGE
        return RequestContext(
            user_id=str(event.get_sender_id() or ""),
            group_id=str(event.get_group_id() or ""),
            is_group=(message_type == MessageType.GROUP_MESSAGE),
            platform=self._platform(event),
            text=event.get_message_str() or "",
            origin=getattr(event, "unified_msg_origin", "") or "",
            raw=event,
        )

    async def _notify(self, ctx: RequestContext, replies) -> None:
        """登录/补全结束后把结果补发出去。

        优先用原始 event 走被动回复：QQ 官方通道在群聊里对「主动消息」的限制
        是上行 msg_id 必须在有效期内，轮询几十秒后才补发的消息早就过期了，
        直接调 send_message 会得到「主动消息失败, 无权限」（2026-11-26 实测）。
        拿不到 event 时（极少数调用方）才退回按会话标识主动推送。
        """
        chain = MessageChain()
        for r in replies:
            if isinstance(r, Text):
                chain.message(r.text)
            elif isinstance(r, Image):
                chain.file_image(r.path)
        if not chain.chain:
            return

        event = ctx.raw
        if event is not None:
            try:
                await event.send(chain)
                return
            except Exception as e:  # noqa: BLE001
                self.logger.warning(
                    "[dancecube] 被动回复失败，改走主动推送：%s", safe_error(e)
                )

        if not ctx.origin:
            return
        # send_message 在找不到平台时返回 False 而不抛异常（框架 star/context.py
        # 只打一条 WARN）。冷启动补推时平台还没注册完，就会落到这个分支——
        # 必须把 False 当成失败抛出去，否则上层会以为推成功了，进度也被写掉。
        # 发之前先把 qq_official 的 scene 缓存补上，不然框架会静默丢掉这条消息。
        self._ensure_push_scene(ctx.origin)
        ok = await self.context.send_message(ctx.origin, chain)
        if ok is False:
            raise RuntimeError("消息未送达：找不到会话 %s 对应的平台" % ctx.origin)

        # 还有一种更隐蔽的失败：平台在、但 qq_official 适配器认为「没有缓存
        # msg_id / 不知道 scene」，于是打一条 WARN 后直接 return，既不抛异常
        # 也让 send_message 返回 True。scene 已经在发送前补过（见
        # _ensure_push_scene），这里留一层事后核对：补写没成功、或者适配器
        # 结构变了，仍然按失败抛出去让调度下一分钟重试。
        # 查不到适配器就放行，不能因为探测失败误判。
        if not self._push_target_ready(ctx.origin):
            raise RuntimeError(
                "消息可能未送达：会话 %s 尚无可用的下行上下文"
                "（qq_official 需要 scene 缓存为 group）" % ctx.origin
            )

    def _ensure_push_scene(self, origin: str) -> None:
        """给 qq_official 群会话补写 scene 缓存，绕过「必须收到群消息才能推」。

        框架的 `send_by_session` 对群聊要求 `_session_scene[session_id] == "group"`，
        而这个缓存只在收到群消息时才由适配器填充；服务器重启后群里没人说话，
        定时推送就会被静默跳过（日志 `No cached msg_id ... skip`），
        `send_message` 仍返回 True。`remember_session_scene()` 是公开方法
        （AstrBot 4.29.4 起就有），所以这里自己补一次。

        只在 scene **缺失**时补。框架已经记成别的场景说明它不认为这是群，
        硬改会把消息发错地方，那种情况交给 `_push_target_ready` 按失败处理。
        任何异常都不影响发送本身——补不上就退回原来的行为。
        """
        try:
            parts = origin.split(":")
            if len(parts) < 3 or parts[1] != "GroupMessage":
                return
            session_id = ":".join(parts[2:])
            if not session_id:
                return
            inst = self.context.get_platform_inst(parts[0])
            if inst is None:
                return  # 平台还没注册完，send_message 会返回 False
            scenes = getattr(inst, "_session_scene", None)
            if not isinstance(scenes, dict):
                return  # 不是 qq_official 适配器，或者框架结构变了
            current = scenes.get(session_id)
            if current == "group":
                return  # 已经有了，不用动
            if current:
                self.logger.warning(
                    "[dancecube] 会话 %s 的 scene 已记为 %r，与消息类型对不上，不补写",
                    origin,
                    current,
                )
                return
            remember = getattr(inst, "remember_session_scene", None)
            if not callable(remember):
                return
            remember(session_id, "group")
            self.logger.info("[dancecube] 已补写群会话 scene：%s", origin)
        except Exception as e:  # noqa: BLE001
            self.logger.debug("[dancecube] 补写会话 scene 失败（忽略）：%s", safe_error(e))

    def _push_target_ready(self, origin: str) -> bool:
        """探测 qq_official 适配器是否已具备主动推送条件。

        发送前已经用 `_ensure_push_scene` 补过 scene，这里是事后核对：
        补写失败或适配器结构变了，仍然当作失败抛出去让调度重试。

        - 非 qq_official 的平台一律当成就绪（别的平台没有这个限制）
        - 拿不到适配器或私有属性时也当成就绪（不因探测本身失败而阻塞推送）
        - 群会话要求 scene 已缓存为 "group"；私聊/频道不受此限
        """
        try:
            parts = origin.split(":")
            if len(parts) < 2:
                return True
            platform_id, msg_type = parts[0], parts[1]
            if msg_type != "GroupMessage":
                return True

            inst = self.context.get_platform_inst(platform_id)
            if inst is None:
                return True  # 平台还没注册完，交给上层按失败处理
            name = ""
            try:
                name = str(inst.meta().name or "")
            except Exception:  # noqa: BLE001
                name = ""
            if "qq_official" not in name and "qqofficial" not in name:
                return True

            scenes = getattr(inst, "_session_scene", None)
            if not isinstance(scenes, dict):
                return True  # 结构对不上，不做判断
            session_id = ":".join(parts[2:]) if len(parts) > 2 else ""
            return scenes.get(session_id) == "group"
        except Exception:  # noqa: BLE001
            return True

    async def _emit(self, event: AstrMessageEvent, gen):
        """把 Service 的 Reply 流转成 AstrBot 的消息组件。"""
        pending = None  # 攒一条文本，和紧随其后的图片合并成一条消息
        async for r in gen:
            if isinstance(r, Text):
                if pending is not None:
                    yield event.plain_result(pending)
                    pending = None
                if r.flush:
                    # 这类是「马上告诉你正在干活」，攒着就白提示了
                    yield event.plain_result(r.text)
                else:
                    pending = r.text
            elif isinstance(r, Image):
                if pending is not None:
                    yield event.chain_result(
                        [
                            Comp.Plain(pending),
                            Comp.Image.fromFileSystem(r.path),
                        ]
                    )
                    pending = None
                else:
                    yield event.image_result(r.path)
            elif isinstance(r, File):
                if pending is not None:
                    yield event.plain_result(pending)
                    pending = None
                try:
                    await event.send(
                        MessageChain([Comp.File(name=r.name, file=r.path)])
                    )
                except Exception as e:  # noqa: BLE001
                    self.logger.warning("文件发送失败：%s", e)
                    yield event.plain_result(
                        "文件发送失败：%s\n详情：%s\n"
                        "官方接口不提供群文件容量查询，机器人发的文件也不占群文件空间，"
                        "所以群文件满不是这里的原因；反复失败请让管理员从本机取。"
                        % (file_send_hint(e), safe_error(e))
                    )
        if pending is not None:
            yield event.plain_result(pending)

    async def terminate(self):
        self.service.terminate()
        parent = getattr(super(), "terminate", None)
        if parent is not None:
            try:
                await parent()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 命令
    @filter.command("舞立方登录", alias={"dclogin"})
    async def dc_login(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.login(self._ctx(event))):
            yield r

    @filter.command("舞立方退出", alias={"dcquit"})
    async def dc_quit(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.quit(self._ctx(event))):
            yield r

    @filter.command("手机号登录", alias={"手机登录", "phonelogin"})
    async def dc_phone_login(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.phone_login(self._ctx(event), arg)):
            yield r

    @filter.command("图形验证码", alias={"图形码", "graphcode"})
    async def dc_graph_code(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.graph_code(self._ctx(event), arg)):
            yield r

    @filter.command("短信验证码", alias={"短信码", "smscode"})
    async def dc_sms_code(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.sms_code(self._ctx(event), arg)):
            yield r

    # 等验证码时直接回复验证码。单开一个高优先级 handler，而不是塞进上面两条
    # 指令里：验证码本身不带指令名，只能靠「该用户确有等待中的登录 + 格式吻合」
    # 认领，其余消息原样放行。priority=101：先于常见的 100 优先级拦截器执行，
    # 避免纯数字验证码被当成未知指令拦掉；没有这类拦截器的部署不受影响。
    @filter.event_message_type(filter.EventMessageType.ALL, priority=101)
    async def dc_code_reply(self, event: AstrMessageEvent):
        ctx = self._ctx(event)
        if ctx.is_group:
            # 群聊只认「真的把机器人叫醒」的消息：@、引用、或 / 前缀。
            # is_at_or_wake_command 只在这几种情况下为真；全量消息模式下裸消息
            # 只会被这个 ALL filter 匹配到（is_wake=True 但该标志为假），必须放行，
            # 免得把群里的数字吃掉。
            if not getattr(event, "is_at_or_wake_command", False):
                return
        text = event.get_message_str() or ""
        if not self.service.code_stage(ctx, text):
            return
        async for r in self._emit(event, self.service.quick_code(ctx, text)):
            yield r
        # 不能提前 stop_event：AstrBot 的调度器在每次 yield 之后都会检查
        # is_stopped()，提前置位会让后面所有回复（登录成功的提示图、图片）
        # 直接被丢掉。等本 handler 的回复全部走完再停，挡住后续 handler。
        event.stop_event()

    @filter.command("mydc", alias={"个人信息"})
    async def mydc(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.info_card(self._ctx(event))):
            yield r

    @filter.command("查看", alias={"查看信息"})
    async def dc_view(self, event: AstrMessageEvent, uid: str = ""):
        async for r in self._emit(
            event, self.service.view(self._ctx(event), uid)
        ):
            yield r

    @filter.command("myrt", alias={"战力分析"})
    async def myrt(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.ratio(self._ctx(event), "both")):
            yield r

    @filter.command("myrtb30", alias={"战力分析b30"})
    async def myrtb30(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.ratio(self._ctx(event), "b30")):
            yield r

    @filter.command("myrtb50", alias={"战力分析b50"})
    async def myrtb50(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.ratio(self._ctx(event), "b50")):
            yield r

    @filter.command("myrtap30", alias={"战力分析ap30"})
    async def myrtap30(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.ratio(self._ctx(event), "ap30")):
            yield r

    @filter.command("myrtr12", alias={"战力分析r12", "r12推算"})
    async def myrtr12(self, event: AstrMessageEvent):
        async for r in self._emit(event, self.service.ratio(self._ctx(event), "r12")):
            yield r

    @filter.command("曲目", alias={"查歌", "song", "音乐"})
    async def dc_song(self, event: AstrMessageEvent, name: str = ""):
        async for r in self._emit(event, self.service.song(self._ctx(event), name)):
            yield r

    @filter.command("导出成绩", alias={"dcxlsx", "成绩导出"})
    async def dc_xlsx(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.export(self._ctx(event), arg)
        ):
            yield r

    @filter.command("收藏", alias={"favorite", "我的收藏"})
    async def dc_favorite(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.favorite(self._ctx(event), arg)
        ):
            yield r

    @filter.command("曲目推送", alias={"谱面推送", "订阅谱面"})
    async def dc_push(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.push_toggle(self._ctx(event), arg)
        ):
            yield r

    @filter.command("立即推送", alias={"推送曲库", "曲库推送"})
    async def dc_push_now(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.push_now(self._ctx(event), arg)
        ):
            yield r

    @filter.command("曲库补全", alias={"补全时长", "拉取音频"})
    async def dc_backfill(self, event: AstrMessageEvent, arg: str = ""):
        async for r in self._emit(
            event, self.service.backfill(self._ctx(event), arg)
        ):
            yield r
