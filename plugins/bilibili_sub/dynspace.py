"""授权 DynSpace 对照。仅读取衔接和公开筛选所需的字段，不推算相对时间。"""

import asyncio
import base64
import re
import ssl
import struct
from typing import Any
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

from .auth import app
from .channels import Item, Page, Unavailable, number, require
from .config import MODULE
from .network import MAX_BYTES, check_code, guarded, retry_after

HOST = "app.bilibili.com"
METHOD = "/bilibili.app.dynamic.v2.Dynamic/DynSpace"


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
    define("Auth", (1, "access", "s"))
    define("Reply", (1, "cards", "*Card"), (2, "offset", "s"), (3, "more", "n"))
    define(
        "Card",
        (1, "kind", "n"),
        (3, "parts", "*Part"),
        (4, "meta", "Meta"),
        (5, "folded", "n"),
    )
    define(
        "Meta",
        (1, "did", "s"),
        (14, "uid", "n"),
        (21, "fans", "Fans"),
        (23, "audit", "n"),
    )
    define("Fans", (2, "restricted", "n"))
    define(
        "Part",
        (1, "kind", "n"),
        (2, "author", "Author"),
        (5, "content", "Content"),
        (10, "fold", "b"),
        (16, "unavailable", "b"),
        (33, "blocked", "b"),
    )
    define(
        "Author",
        (1, "uid", "n"),
        (3, "profile", "Profile"),
        (13, "pinned", "n"),
        (16, "fans", "Badge"),
    )
    define("Profile", (1, "uid", "n"))
    define("Badge", (1, "restricted", "n"))
    define("Content", (2, "video", "Video"))
    define("Video", (7, "aid", "n"))
    pool = descriptor_pool.DescriptorPool()
    pool.Add(schema)
    return tuple(
        message_factory.GetMessageClass(
            pool.FindMessageTypeByName("subscription." + kind)
        )
        for kind in ("Query", "Reply", "Auth")
    )


Query, Reply, Auth = _messages()


def project(raw: bytes, uid: int, page: int, offset: str) -> Page:
    try:
        doc = Reply.FromString(raw)
    except (DecodeError, UnicodeError, ValueError):
        raise Unavailable("schema") from None
    require(doc.cards, "empty")
    require(len(doc.cards) <= 100 and doc.more in (0, 1), "paging")
    if doc.more:
        require(
            re.fullmatch(r"[!-~]{1,256}", doc.offset) and offset != doc.offset, "paging"
        )
    hints = []
    for card in doc.cards:
        if card.kind not in (1, 2, 6, 7, 8, 9, 10, 11, 13, 20):
            continue
        if (
            card.meta.audit
            or card.meta.fans.restricted
            or card.folded
            or any(
                p.author.fans.restricted
                or p.kind in (10, 16, 33)
                or p.HasField("blocked")
                or p.HasField("unavailable")
                or p.HasField("fold")
                for p in card.parts
            )
        ):
            continue
        authors = [p.author for p in card.parts if p.HasField("author")]
        require(len(authors) == 1, "wrong_owner")
        author = authors[0]
        require(
            author.uid == card.meta.uid == uid and author.profile.uid in (0, uid),
            "wrong_owner",
        )
        require(author.pinned in (0, 1))
        did = number(card.meta.did)
        marker = key = f"dyn:{did}"
        if card.kind == 2:
            aids = [
                number(p.content.video.aid)
                for p in card.parts
                if p.content.HasField("video")
            ]
            require(len(aids) == 1)
            key = f"av:{uid}:{aids[0]}"
        hints.append(Item(uid, marker, key, "hint", 0, {}, bool(author.pinned)))
    require(hints, "unverified")
    return Page(hints, f"{page+1}:{doc.offset}" if doc.more else "")


def _header(headers, key: bytes, default=None):
    values = [v for k, v in headers if k == key]
    require(len(values) <= 1, "schema")
    return values[0] if values else default


def decode(headers, trailers, body: bytes) -> bytes:
    """必须收到正常结束状态；只接受有界的单消息响应。"""
    wait = retry_after(_header(headers, b"retry-after", b"").decode("ascii", "replace"))
    check_code(int(_header(headers, b":status", b"0")), wait, http=True)
    statuses = []
    for part in (headers, trailers):
        for name in (b"bili-status-code", b"grpc-status"):
            value = _header(part, name)
            if value is None:
                continue
            require(re.fullmatch(rb"-?[0-9]{1,8}", value))
            code = int(value)
            if name == b"bili-status-code":
                check_code(code, wait)
            else:
                statuses.append(code)
    if 16 in statuses:
        raise Unavailable("login")
    if 7 in statuses or 8 in statuses:
        raise Unavailable("denied", max(1800, wait))
    require(statuses and not any(statuses), "rpc")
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


async def _read(reader, writer, query: bytes, credential: dict) -> bytes:
    conn = H2Connection()
    conn.initiate_connection()
    conn.update_settings({SettingCodes.ENABLE_PUSH: 0})
    stream = conn.get_next_available_stream_id()
    frame = struct.pack(">BI", 0, len(query)) + query
    token = credential["access"]
    metadata = base64.b64encode(Auth(access=token).SerializeToString()).rstrip(b"=")
    conn.send_headers(
        stream,
        [
            (":method", "POST"),
            (":scheme", "https"),
            (":authority", HOST),
            (":path", METHOD),
            ("content-type", "application/grpc"),
            ("user-agent", "ZhenxunSubscription/2.0"),
            ("te", "trailers"),
            ("grpc-accept-encoding", "identity,gzip"),
            ("content-length", str(len(frame))),
            ("grpc-timeout", "12S"),
            NeverIndexedHeaderTuple("authorization", f"identify_v1 {token}"),
            NeverIndexedHeaderTuple("x-bili-metadata-bin", metadata),
            NeverIndexedHeaderTuple("x-bili-mid", str(credential["uid"])),
        ],
    )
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


async def dynspace(uid: int, cursor: str, credential: dict) -> Page:
    """只使用本插件显式获得的 App 授权，不借用 Web Cookie。"""
    require(credential.get("access") and credential.get("uid"), "login")
    index, offset = cursor.split(":", 1) if cursor else ("1", "")
    page = number(index)
    query = Query(uid=uid, zone=8, page=page, origin="space")
    if offset:
        query.offset = offset

    async def call():
        require(app.current is credential, "account_changed")
        policy = proxy_runtime.policy_snapshot()
        if policy.selected(MODULE) and not policy.bypasses(HOST):
            raise Unavailable("proxy")
        context = ssl.create_default_context()
        context.set_alpn_protocols(["h2"])
        reader, writer = await asyncio.open_connection(
            HOST, 443, ssl=context, server_hostname=HOST
        )
        try:
            require(
                writer.get_extra_info("ssl_object").selected_alpn_protocol() == "h2",
                "rpc",
            )
            require(app.current is credential, "account_changed")
            raw = await _read(reader, writer, query.SerializeToString(), credential)
        except H2Error:
            raise Unavailable("rpc") from None
        finally:
            writer.close()
        return project(raw, uid, page, offset)

    return await guarded("app", call)
