"""App 空间和动态详情。列表只发现 ID，详情核实作者、公开性和绝对时间。"""

import asyncio
import base64
from dataclasses import replace
from datetime import datetime
import re
import ssl
import struct
import time
from typing import Any
from urllib.parse import unquote, urlsplit
import zlib

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.message import DecodeError
from h2.connection import H2Connection
from h2.events import (
    ConnectionTerminated,
    DataReceived,
    PushedStreamReceived,
    ResponseReceived,
    StreamEnded,
    StreamReset,
    TrailersReceived,
)
from h2.exceptions import H2Error
from h2.settings import SettingCodes
from hpack import NeverIndexedHeaderTuple

from zhenxun.services.network_proxy import proxy_runtime

from . import app_api
from .auth import app
from .channels import (
    CST,
    DYNAMIC_TYPES,
    Item,
    Page,
    Unavailable,
    add_quote,
    number,
    picture,
    require,
    text,
    timestamp,
)
from .config import MODULE
from .network import MAX_BYTES, buvid_cookies, check_code, guarded, retry_after

HOST = "app.bilibili.com"
METHOD = "/bilibili.app.dynamic.v2.Dynamic/DynSpace"
DETAIL = "/bilibili.app.dynamic.v2.Dynamic/DynDetail"
OPUS = "/bilibili.app.dynamic.v2.Opus/OpusDetail"
APP_UA = (
    "Dalvik/2.1.0 (Linux; U; Android 13; Pixel 7 Build/TQ3A.230901.001) "
    "os/android model/Pixel 7 mobi_app/android_hd build/1450000 "
    "channel/bili innerVer/1450000 osVer/13 network/2"
)
KINDS = {
    1: "FORWARD",
    2: "AV",
    6: "WORD",
    7: "DRAW",
    8: "ARTICLE",
    9: "MUSIC",
    10: "COMMON_SQUARE",
    11: "COMMON_VERTICAL",
    13: "MEDIALIST",
    20: "UGC_SEASON",
}


def _messages() -> tuple[Any, ...]:
    """私有描述符池只投影订阅需要的字段，不注册其他插件的协议类型。"""
    schema = descriptor_pb2.FileDescriptorProto(
        name="subscription.proto",
        package="subscription",
        syntax="proto2",
    )
    field = descriptor_pb2.FieldDescriptorProto
    scalars = {"n": field.TYPE_INT64, "s": field.TYPE_STRING, "b": field.TYPE_BYTES}

    def define(name, *columns):
        msg = schema.message_type.add(name=name)
        for index, label, spec in columns:
            kind = spec.lstrip("*")
            entry = msg.field.add(
                name=label,
                number=index,
                type=scalars.get(kind, field.TYPE_MESSAGE),
                label=field.LABEL_REPEATED
                if spec.startswith("*")
                else field.LABEL_OPTIONAL,
            )
            if kind not in scalars:
                entry.type_name = ".subscription." + kind

    define(
        "Query",
        (1, "uid", "n"),
        (2, "offset", "s"),
        (4, "zone", "n"),
        (5, "page", "n"),
        (6, "origin", "s"),
    )
    define(
        "Auth",
        (1, "access", "s"),
        (2, "mobi_app", "s"),
        (4, "build", "n"),
        (7, "platform", "s"),
    )
    define("Reply", (1, "cards", "*Card"), (2, "offset", "s"), (3, "more", "n"))
    define(
        "DetailQuery",
        (2, "did", "s"),
        (8, "share", "s"),
        (9, "mode", "n"),
        (10, "zone", "n"),
    )
    define("DetailReply", (1, "item", "Card"))
    define(
        "OpusQuery",
        (2, "oid", "n"),
        (4, "share", "s"),
        (9, "mode", "n"),
        (10, "zone", "n"),
    )
    define("OpusReply", (1, "item", "Opus"))
    define(
        "Opus",
        (1, "did", "n"),
        (2, "kind", "n"),
        (4, "parts", "*Part"),
        (5, "meta", "Meta"),
    )
    define(
        "Card",
        (1, "kind", "n"),
        (3, "parts", "*Part"),
        (4, "meta", "Meta"),
    )
    define(
        "Meta",
        (1, "did", "s"),
        (3, "original", "s"),
        (14, "uid", "n"),
        (20, "summary", "Summary"),
        (21, "fans", "Fans"),
        (23, "audit", "n"),
    )
    define("Fans", (2, "restricted", "n"))
    define(
        "Part",
        (1, "kind", "n"),
        (2, "author", "Author"),
        (4, "desc", "Desc"),
        (5, "content", "Content"),
        (8, "extra", "Additional"),
        (10, "fold", "b"),
        (13, "quoted", "Quoted"),
        (14, "ad", "b"),
        (16, "unavailable", "b"),
        (30, "summary", "Summary"),
        (32, "paragraph", "Block"),
        (33, "blocked", "b"),
    )
    define(
        "Author",
        (1, "uid", "n"),
        (2, "published", "s"),
        (3, "profile", "Profile"),
        (13, "pinned", "n"),
        (16, "fans", "Badge"),
    )
    define("Profile", (1, "uid", "n"), (2, "name", "s"), (3, "face", "s"))
    define("Badge", (1, "restricted", "n"))
    define("Quoted", (1, "names", "*Word"), (3, "uid", "n"))
    define("Additional", (1, "kind", "n"), (3, "goods", "b"))
    define("Desc", (1, "nodes", "*Word"), (3, "text", "s"))
    define(
        "Content",
        (2, "video", "Video"),
        (6, "forward", "Forward"),
        (7, "draw", "Draw"),
        (8, "article", "Article"),
        (9, "music", "Music"),
        (10, "common", "Common"),
    )
    define("Video", (1, "title", "s"), (2, "cover", "s"), (7, "aid", "n"))
    define("Forward", (1, "item", "Card"))
    define("Article", (3, "title", "s"), (4, "desc", "s"), (5, "covers", "*s"))
    define("Music", (4, "title", "s"), (5, "cover", "s"))
    define("Common", (3, "title", "s"), (4, "desc", "s"), (5, "cover", "s"))
    define("Draw", (1, "images", "*Image"))
    define("Image", (1, "src", "s"))
    define(
        "Summary", (1, "title", "Para"), (2, "body", "Para"), (4, "covers", "*Image")
    )
    define("Block", (1, "para", "Para"), (2, "title", "n"))
    define("Para", (3, "text", "Text"), (4, "picture", "Pictures"))
    define("Pictures", (1, "draw", "Draw"))
    define("Text", (1, "nodes", "*Node"))
    define(
        "Node",
        (2, "raw", "s"),
        (3, "word", "Word"),
        (4, "emoji", "Inline"),
        (5, "link", "Inline"),
    )
    define("Inline", (1, "label", "Word"))
    define("Word", (1, "text", "s"))
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return tuple(
        message_factory.GetMessageClass(
            pool.FindMessageTypeByName("subscription." + kind)
        )
        for kind in (
            "Query",
            "Reply",
            "Auth",
            "DetailQuery",
            "DetailReply",
            "OpusQuery",
            "OpusReply",
        )
    )


Query, Reply, Auth, DetailQuery, DetailReply, OpusQuery, OpusReply = _messages()


def _decode(cls, raw: bytes):
    try:
        return cls.FromString(raw)
    except (DecodeError, UnicodeError, ValueError):
        raise Unavailable("schema") from None


def _public(card, *, detail=False) -> bool:
    """has_fold 表示下方还有折叠卡；当前卡只按自身模块和权限标志判断。"""
    if card.meta.fans.restricted or any(
        p.author.fans.restricted or p.kind == 33 or p.HasField("blocked")
        for p in card.parts
    ):
        return False
    require(
        not card.meta.audit
        and not any(
            p.kind in (10, 16) or p.HasField("unavailable") or p.HasField("fold")
            for p in card.parts
        ),
        "unverified",
    )
    if detail:
        require(card.meta.HasField("fans"), "unverified")
    return True


def _author(card, uid: int, *, detail=False):
    """空间允许缺少扩展 UID；详情必须同时核实扩展字段和发布人。"""
    authors = [p.author for p in card.parts if p.HasField("author")]
    require(len(authors) == 1, "wrong_owner")
    author = authors[0]
    require(
        author.uid == uid
        and author.profile.uid in (0, uid)
        and (card.meta.uid == uid or (not detail and not card.meta.uid)),
        "wrong_owner",
    )
    require(author.pinned in (0, 1))
    return author


def _aid(card) -> int:
    videos = [p.content.video for p in card.parts if p.content.HasField("video")]
    require(len(videos) == 1)
    return number(videos[0].aid)


def project(raw: bytes, uid: int, page: int, offset: str) -> Page:
    """单卡身份异常不影响同页可核实的线索，整页无有效线索时不推进进度。"""
    doc = _decode(Reply, raw)
    require(doc.cards, "empty")
    require(len(doc.cards) <= 100 and doc.more in (0, 1), "paging")
    if doc.more:
        require(
            re.fullmatch(r"[!-~]{1,256}", doc.offset) and offset != doc.offset, "paging"
        )
    hints = []
    reason = "unverified"
    for card in doc.cards:
        try:
            if card.kind not in KINDS or not _public(card):
                continue
            author = _author(card, uid)
            marker = f"dyn:{number(card.meta.did)}"
            key = f"av:{uid}:{_aid(card)}" if card.kind == 2 else marker
            hints.append(Item(uid, marker, key, "hint", 0, {}, bool(author.pinned)))
        except Unavailable as exc:
            if exc.reason != "unverified":
                reason = exc.reason
    require(hints, reason)
    return Page(hints, f"{page+1}:{doc.offset}" if doc.more else "")


def _publication(*labels: str) -> tuple[int, int]:
    """只接受含年月日的绝对时间，保留分钟精度供入队时判断时间边界。"""
    dates = []
    for label in labels:
        value = label.partition(" · ")[0].strip()
        if not re.fullmatch(r"\d{4}年\d{1,2}月\d{1,2}日 \d{1,2}:\d{2}(:\d{2})?", value):
            continue
        seconds = value.count(":") == 2
        fmt = "%Y年%m月%d日 %H:%M:%S" if seconds else "%Y年%m月%d日 %H:%M"
        try:
            when = datetime.strptime(value, fmt).replace(tzinfo=CST)
            ts = int(when.timestamp())
        except (ValueError, OSError, OverflowError):
            raise Unavailable("timestamp") from None
        dates.append((timestamp(ts, int(time.time())), 1 if seconds else 60))
    require(dates, "timestamp")
    best = min(dates, key=lambda pair: pair[1])
    require(all(t <= best[0] < t + width for t, width in dates), "conflict")
    return best


def _paragraph(para) -> str:
    return "".join(
        node.word.text or node.emoji.label.text or node.link.label.text or node.raw
        for node in para.text.nodes
    )


def _summary(card) -> dict:
    """优先采用 Opus 正文段落，缺失时取描述或摘要；不保留原始链接和响应。"""
    title = desc = ""
    blocks, images = [], []
    summary = card.meta.summary
    for p in card.parts:
        if p.HasField("summary"):
            summary = p.summary
        if p.HasField("desc"):
            desc = p.desc.text or "".join(node.text for node in p.desc.nodes)
        if p.HasField("paragraph"):
            part = p.paragraph
            content = _paragraph(part.para)
            if part.title:
                title = content
            elif content:
                blocks.append(content)
            images.extend(x.src for x in part.para.picture.draw.images)
        if p.HasField("content"):
            main = p.content
            images.extend(x.src for x in main.draw.images)
            for field in ("article", "common", "video", "music"):
                if main.HasField(field):
                    media = getattr(main, field)
                    title = title or media.title
                    desc = desc or getattr(media, "desc", "")
                    images.extend(media.covers if field == "article" else [media.cover])
    if not images:
        images = [img.src for img in summary.covers]
    return {
        "title": text(title or _paragraph(summary.title)),
        "body": text("\n".join(blocks) or desc or _paragraph(summary.body), 1800),
        "images": list(dict.fromkeys(url for x in images if (url := picture(x))))[:9],
    }


def _promoted(card) -> bool:
    return any(
        p.HasField("ad") or p.extra.kind in (2, 6) or p.extra.HasField("goods")
        for p in card.parts
    )


def _quote(card, payload: dict) -> bool:
    """只取与外卡引用 ID 一致且公开的原文；不展开多层转发。"""
    originals = [
        p.content.forward.item for p in card.parts if p.content.HasField("forward")
    ]
    require(len(originals) == 1, "unverified")
    original = originals[0]
    require(number(original.meta.did) == number(card.meta.original), "conflict")
    if not _public(original, detail=True):
        return False
    require(original.kind in KINDS and original.kind != 1, "unverified")
    authors = [p.quoted for p in original.parts if p.HasField("quoted")]
    require(
        len(authors) == 1 and authors[0].uid == number(original.meta.uid),
        "wrong_owner",
    )
    name = "".join(node.text for node in authors[0].names).removeprefix("@")
    quote = _summary(original)
    require(any(quote.values()), "unverified")
    add_quote(payload, quote, text(name, 80))
    payload["ad"] |= _promoted(original)
    return True


async def detail(uid: int, marker: str) -> Item | None:
    """以无身份的公开详情核对空间线索；图文和专栏另核对 Opus 的作者与内容。"""
    did = marker.removeprefix("dyn:")
    opts = {"share": "dt.opus-detail.0.0.pv", "mode": 3, "zone": 8}
    raw = await rpc(DETAIL, DetailQuery(did=did, **opts), {})
    card = _decode(DetailReply, raw).item
    require(card.meta.did == did, "conflict")
    author = _author(card, uid, detail=True)
    if not _public(card, detail=True):
        return None
    require(card.kind in KINDS, "unverified")
    if card.kind == 2:
        video = await app_api.video_detail(uid, f"av:{_aid(card)}")
        if not video:
            return None
        return replace(
            video, marker=marker, payload={**video.payload, "ad": _promoted(card)}
        )
    item = card
    labels = [author.published]
    if card.kind in (7, 8):
        raw = await rpc(OPUS, OpusQuery(oid=number(did), **opts), {})
        item = _decode(OpusReply, raw).item
        require(item.did == int(did) and item.meta.did == did, "conflict")
        require(item.kind == (1 if card.kind == 8 else 0), "conflict")
        labels.append(_author(item, uid, detail=True).published)
        if not _public(item, detail=True):
            return None
    published, precision = _publication(*labels)
    payload = _summary(item)
    require(card.kind == 1 or any(payload.values()), "unverified")
    payload.update(
        label=DYNAMIC_TYPES[KINDS[card.kind]],
        author=text(author.profile.name, 80),
        avatar=picture(author.profile.face),
        url=f"https://t.bilibili.com/{did}",
        ad=_promoted(card) or _promoted(item),
        precision=precision,
    )
    if card.kind == 1 and not _quote(card, payload):
        return None
    return Item(uid, marker, marker, "dynamic", published, payload, bool(author.pinned))


def _header(headers, key: bytes, default=None):
    values = [v for k, v in headers if k == key]
    require(len(values) <= 1, "schema")
    return values[0] if values else default


def decode(headers, trailers, body: bytes) -> bytes:
    """必须收到正常结束状态；只接受有界的单消息响应。"""
    wait = max(
        retry_after(_header(part, b"retry-after", b"").decode("ascii", "replace"))
        for part in (headers, trailers)
    )
    status = _header(headers, b":status", b"")
    require(re.fullmatch(rb"[0-9]{3}", status), "rpc")
    check_code(int(status), wait, http=True)
    statuses = []
    codes = []
    for part in (headers, trailers):
        for name in (b"bili-status-code", b"grpc-status"):
            value = _header(part, name)
            if value is None:
                continue
            require(re.fullmatch(rb"-?[0-9]{1,8}", value))
            code = int(value)
            if name == b"bili-status-code":
                codes.append(code)
            else:
                statuses.append(code)
    if 7 in statuses or 8 in statuses:
        raise Unavailable("denied", wait, status=200)
    for code in codes:
        check_code(code, wait)
    if 16 in statuses:
        raise Unavailable("login", wait, status=200)
    if not statuses or any(statuses):
        raise Unavailable("rpc", wait, status=200)
    require(
        _header(headers, b"content-type", b"").split(b";")[0]
        in (b"application/grpc", b"application/grpc+proto")
    )
    require(len(body) >= 5)
    flag, size = struct.unpack_from(">BI", body)
    require(flag in (0, 1) and len(body) == size + 5 and size <= MAX_BYTES)
    data = body[5:]
    if flag:
        require(_header(headers, b"grpc-encoding") == b"gzip")
        unpack = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            data = unpack.decompress(data, MAX_BYTES + 1)
        except zlib.error:
            raise Unavailable("schema") from None
        require(unpack.eof and len(data) <= MAX_BYTES and not unpack.unused_data)
    require(data, "empty")
    return data


async def _read(
    reader, writer, method: str, query: bytes, credential: dict, buvid: str = ""
) -> bytes:
    conn = H2Connection()
    conn.initiate_connection()
    conn.update_settings({SettingCodes.ENABLE_PUSH: 0})
    stream = conn.get_next_available_stream_id()
    frame = struct.pack(">BI", 0, len(query)) + query
    meta = Auth(**app_api.PROTOCOL)
    if credential:
        meta.access = credential["access"]
    metadata = base64.b64encode(meta.SerializeToString()).rstrip(b"=")
    headers = [
        (":method", "POST"),
        (":scheme", "https"),
        (":authority", HOST),
        (":path", method),
        ("content-type", "application/grpc"),
        ("accept", "application/grpc"),
        ("app-key", meta.mobi_app),
        NeverIndexedHeaderTuple("x-bili-metadata-bin", metadata),
        ("user-agent", APP_UA),
        ("te", "trailers"),
        ("grpc-accept-encoding", "identity,gzip"),
        ("content-length", str(len(frame))),
        ("grpc-timeout", "12S"),
    ]
    if buvid:
        headers.append(("buvid", buvid))
    if credential:
        headers.extend(
            [
                NeverIndexedHeaderTuple("authorization", f"identify_v1 {meta.access}"),
                NeverIndexedHeaderTuple("x-bili-mid", str(credential["uid"])),
            ]
        )
    conn.send_headers(stream, headers)
    conn.send_data(stream, frame, end_stream=True)
    headers, trailers = [], []
    body = bytearray()
    received = 0
    while True:
        if data := conn.data_to_send():
            writer.write(data)
            await writer.drain()
        chunk = await reader.read(65536)
        received += len(chunk)
        require(chunk and received <= MAX_BYTES + 262144, "rpc")
        for event in conn.receive_data(chunk):
            if isinstance(
                event, StreamReset | ConnectionTerminated | PushedStreamReceived
            ):
                raise Unavailable("rpc")
            if getattr(event, "stream_id", stream) != stream:
                continue
            if isinstance(event, ResponseReceived):
                headers = event.headers
            elif isinstance(event, TrailersReceived):
                trailers = event.headers
            elif isinstance(event, DataReceived):
                body.extend(event.data)
                require(len(body) <= MAX_BYTES + 5, "too_large")
                conn.acknowledge_received_data(event.flow_controlled_length, stream)
            elif isinstance(event, StreamEnded):
                return decode(headers, trailers, bytes(body))


async def _open_h2(proxy_url: str, context: ssl.SSLContext):
    """直连或通过 HTTP CONNECT 代理建立支持 ALPN h2 的 TLS 连接。"""
    if not proxy_url:
        return await asyncio.open_connection(
            HOST, 443, ssl=context, server_hostname=HOST
        )
    parsed = urlsplit(proxy_url)
    if parsed.scheme != "http" or not parsed.hostname:
        raise Unavailable("proxy")
    reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port or 80)
    try:
        lines = [f"CONNECT {HOST}:443 HTTP/1.1", f"Host: {HOST}:443"]
        if parsed.username is not None:
            cred = (
                f"{unquote(parsed.username)}:{unquote(parsed.password or '')}"
            ).encode()
            token = base64.b64encode(cred).decode("ascii")
            lines.append(f"Proxy-Authorization: Basic {token}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        await writer.drain()
        header = await reader.readuntil(b"\r\n\r\n")
        if len(header) > 8192:
            raise Unavailable("proxy")
        status_line = header.split(b"\r\n", 1)[0]
        if not re.match(rb"^HTTP/1\.[01]\s+200\b", status_line):
            raise Unavailable("proxy")
        if hasattr(writer, "start_tls"):
            await writer.start_tls(context, server_hostname=HOST)
        else:
            loop = asyncio.get_running_loop()
            transport = await loop.start_tls(
                writer.transport,
                writer._protocol,
                context,
                server_hostname=HOST,
            )
            writer._transport = transport
            reader.set_transport(transport)
        return reader, writer
    except Unavailable:
        writer.close()
        raise
    except Exception:
        writer.close()
        raise Unavailable("proxy") from None


async def rpc(method: str, query, credential: dict) -> bytes:
    """列表使用本插件授权；公开详情不发送身份信息。"""
    if method == METHOD:
        require(credential.get("access") and credential.get("uid"), "login")
    else:
        require(method in (DETAIL, OPUS) and not credential, "credential")

    def valid():
        require(not credential or app.current is credential, "account_changed")

    async def call():
        valid()
        policy = proxy_runtime.policy_snapshot()
        proxy_url = ""
        if policy.selected(MODULE) and not policy.bypasses(HOST):
            if not policy.proxy:
                raise Unavailable("proxy")
            proxy_url = policy.proxy
        context = ssl.create_default_context()
        context.set_alpn_protocols(["h2"])
        reader, writer = await _open_h2(proxy_url, context)
        try:
            require(
                writer.get_extra_info("ssl_object").selected_alpn_protocol() == "h2",
                "rpc",
            )
            valid()
            buvid = (await buvid_cookies()).get("buvid3", "")
            raw = await _read(
                reader, writer, method, query.SerializeToString(), credential, buvid
            )
        except H2Error:
            raise Unavailable("rpc") from None
        finally:
            writer.close()
        valid()
        return raw

    try:
        return await guarded(
            "app", call, source="DynSpace" if method == METHOD else "App 动态详情"
        )
    except Unavailable as exc:
        if not credential and exc.reason == "login":
            raise Unavailable("not_public") from None
        raise


async def dynspace(uid: int, cursor: str, credential: dict) -> Page:
    """检查账号所订阅的空间，按空间的历史偏移续页。"""
    index, offset = cursor.split(":", 1) if cursor else ("1", "")
    page = number(index)
    query = Query(uid=uid, zone=8, page=page, origin="space")
    if offset:
        query.offset = offset
    raw = await rpc(METHOD, query, credential)
    return project(raw, uid, page, offset)
