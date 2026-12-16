from tortoise import fields

from zhenxun.services.db_context import Model


class BiliSub(Model):
    """来源主表。保留 1.x 的原始设置和进度列供升级读取。"""

    id = fields.IntField(pk=True, generated=True, auto_increment=True)
    """数据库自增ID，用于删除和配置"""
    uid = fields.BigIntField(unique=True)
    """正数为用户 UID，负数为番剧季编号的相反数"""
    room_id = fields.BigIntField(null=True, unique=True)
    """B站直播间ID"""
    uname = fields.CharField(255, null=True)
    """UP主/主播名称"""

    last_dynamic_timestamp = fields.BigIntField(null=True, default=0)
    """最新动态时间戳"""
    last_video_timestamp = fields.BigIntField(null=True, default=0)
    """最新视频时间戳"""
    live_status = fields.IntField(null=True, default=0)
    """直播状态 0:未开播 1:直播中"""

    push_dynamic = fields.BooleanField(default=True)
    """是否推送动态"""
    push_video = fields.BooleanField(default=True)
    """是否推送视频"""
    push_live = fields.BooleanField(default=True)
    """是否推送直播"""

    at_all_dynamic = fields.BooleanField(default=False)
    """是否在推送动态时@全体"""
    at_all_video = fields.BooleanField(default=False)
    """是否在推送视频/番剧时@全体"""
    at_all_live = fields.BooleanField(default=False)
    """是否在推送直播时@全体"""

    class Meta(Model.Meta):
        table = "bilisub"
        table_description = "B站订阅信息表"


class BiliSubTarget(Model):
    """只在首次导入时读取的 1.x 会话关系。"""

    id = fields.IntField(pk=True, generated=True, auto_increment=True)
    """自增ID"""
    subscription = fields.ForeignKeyField("models.BiliSub", related_name="targets")
    """关联的订阅信息"""
    target_id = fields.CharField(255)
    """订阅目标ID (e.g., 'group_123456', 'private_789012')"""

    class Meta(Model.Meta):
        table = "bilisub_target"
        table_description = "B站订阅关系表"
        unique_together = ("subscription", "target_id")


class BiliBinding(Model):
    """订阅目标。历史目标缺少账号，在认领前不参加采集和投递。"""

    id = fields.IntField(pk=True)
    source_id = fields.IntField(index=True)
    target = fields.CharField(128)
    generation = fields.CharField(32, unique=True)
    revision = fields.IntField(default=1)
    since = fields.BigIntField()
    options = fields.JSONField(default=dict)
    pending = fields.BooleanField(default=False)

    class Meta(Model.Meta):
        table = "bilisub_binding"
        unique_together = (("source_id", "target"),)


class BiliCursor(Model):
    """每个来源独立维护已核实边界和中途分页草稿。0 号来源为账号级任务。"""

    id = fields.IntField(pk=True)
    source_id = fields.IntField()
    channel = fields.CharField(32)
    identity = fields.CharField(64, default="")
    revision = fields.IntField(default=0)
    started = fields.BigIntField(default=0)
    checked = fields.BigIntField(default=0)
    verified = fields.BigIntField(default=0)
    due = fields.BigIntField(default=0)
    failures = fields.IntField(default=0)
    state = fields.CharField(48, default="initial")
    anchors = fields.JSONField(default=list)
    pins = fields.JSONField(default=list)
    draft = fields.JSONField(default=dict)

    class Meta(Model.Meta):
        table = "bilisub_cursor"
        unique_together = (("source_id", "channel"),)
        indexes = (("channel", "due"),)


class BiliHint(Model):
    """尚未核对发布时间的 App 线索，单条详情失败不阻塞其他动态。"""

    id = fields.IntField(pk=True)
    source_id = fields.IntField()
    marker = fields.CharField(64)
    key = fields.CharField(96)
    identity = fields.CharField(64)
    started = fields.BigIntField()
    due = fields.BigIntField(default=0)
    failures = fields.IntField(default=0)
    reason = fields.CharField(48, default="")

    class Meta(Model.Meta):
        table = "bilisub_hint"
        unique_together = (("source_id", "marker", "identity"),)
        indexes = (("identity", "due"),)


class BiliEvent(Model):
    """已确认的内容身份。投稿列表和同作者的直接投稿动态共用一条事件。"""

    id = fields.IntField(pk=True)
    source_id = fields.IntField()
    key = fields.CharField(96)
    kind = fields.CharField(16)
    published = fields.BigIntField()
    discovered = fields.BigIntField()
    baseline = fields.BooleanField(default=False)
    payload = fields.JSONField(default=dict)

    class Meta(Model.Meta):
        table = "bilisub_event"
        unique_together = (("source_id", "key"),)
        indexes = (("source_id", "kind", "published"),)


class BiliDelivery(Model):
    """按绑定代次隔离的投递。手动补发使用单独的业务批号。"""

    id = fields.IntField(pk=True)
    event_id = fields.IntField(index=True)
    binding_id = fields.IntField(index=True)
    generation = fields.CharField(32)
    replay = fields.CharField(32, default="")
    operator = fields.CharField(64, default="")
    target = fields.CharField(128)
    state = fields.CharField(24, default="queued")
    reason = fields.CharField(64, default="")
    attempts = fields.IntField(default=0)
    due = fields.BigIntField(default=0)
    updated = fields.BigIntField()
    owner = fields.CharField(32, default="")
    receipt = fields.CharField(64, default="")

    class Meta(Model.Meta):
        table = "bilisub_delivery"
        unique_together = (("event_id", "generation", "replay"),)
        indexes = (("state", "due"),)
