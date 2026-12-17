"""Web 和 TV 授权互不借用；二维码只交给本次发起的管理员会话。"""

import asyncio
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import md5, sha256
from io import BytesIO
import json
from math import ceil
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import qrcode

from zhenxun.services.log import logger

from .channels import InvalidAction, Unavailable, number, require
from .config import DATA_DIR
from .network import (
    COOKIES,
    PASSPORT,
    SITE,
    auth_cooldowns,
    lookup,
    request,
)
from .subscriptions import enabled_profile, instance_active

WEB = PASSPORT + "/x/passport-login/web/"
TV = PASSPORT + "/x/passport-tv-login/qrcode/"
WEB_SCAN = {
    ("account.bilibili.com", "/h5/account-h5/auth/scan-web"),
    ("passport.bilibili.com", "/h5-app/passport/login/scan"),
}
RSA_KEY = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg
Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71
nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40
JNrRuoEUXpabUzGB8QIDAQAB
-----END PUBLIC KEY-----"""


@lru_cache(maxsize=1)
def _sdk_signer():
    """复用 SDK 的请求签名，网络和登录状态由本插件管理。"""
    try:
        from bilibili_api.utils.network import _enc_sign
    except Exception:
        return None
    return _enc_sign if callable(_enc_sign) else None


def _app_client() -> str:
    """区分扫码和续期使用的客户端，显式指定时不切换到其他客户端。"""
    key = os.getenv("ZX_BILI_APP_KEY")
    secret = os.getenv("ZX_BILI_APP_SECRET")
    if key or secret:
        return sha256(key.encode()).hexdigest() if key and secret else ""
    return "sdk" if _sdk_signer() else ""


def app_configured() -> bool:
    return bool(_app_client())


def signed_params(**values) -> dict:
    """用部署方配置或 SDK 签名扫码、续期和公开资料请求。"""
    client = _app_client()
    if not client:
        raise InvalidAction("电视端登录暂不可用，请检查插件依赖和客户端配置。")
    if client == "sdk":
        signer = _sdk_signer()
        if not signer:
            raise InvalidAction("电视端登录组件不可用。")
        return signer({"ts": int(time.time()), **values})
    args = dict(
        sorted(
            {
                "appkey": os.environ["ZX_BILI_APP_KEY"],
                "ts": int(time.time()),
                **values,
            }.items()
        )
    )
    raw = urlencode(args) + os.environ["ZX_BILI_APP_SECRET"]
    args["sign"] = md5(raw.encode(), usedforsecurity=False).hexdigest()
    return args


def _secret(value) -> str:
    require(
        isinstance(value, str)
        and 0 < len(value) <= 4096
        and value.isascii()
        and value.isprintable(),
        "credential",
    )
    return value


def _qr_link(data: object, *, web: bool) -> tuple[str, str]:
    """校验扫码入口，确保 Web 二维码与本次轮询使用同一登录码。"""
    if not isinstance(data, dict):
        raise Unavailable("qr")
    link = _secret(data.get("url"))
    code = _secret(data.get("qrcode_key" if web else "auth_code"))
    require(len(link) <= 2048 and not any(c in link for c in "\\ #"), "qr")
    try:
        parsed = urlsplit(link)
        query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        raise Unavailable("qr") from None
    require(parsed.scheme == "https" and parsed.path and query, "qr")
    if web:
        require((parsed.netloc, parsed.path) in WEB_SCAN, "qr")
        require(query.get("qrcode_key") == [code], "qr")
    else:
        require(parsed.netloc == "passport.bilibili.com", "qr")
    return link, code


def _vault() -> Fernet:
    key = os.getenv("ZX_BILI_STORAGE_KEY")
    if key:
        return Fernet(key.encode())
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = DATA_DIR / ".identity"
    if not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as out:
                out.write(Fernet.generate_key())
    return Fernet(path.read_bytes())


def _save(path: Path, data: dict):
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    protected = _vault().encrypt(json.dumps(data).encode())
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(protected)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


async def _verify_web(uid: int, cookies: dict, valid, *, background: bool = False):
    """核对 Web 登录账号，不把网络错误或响应格式变化当作掉线。"""
    info = await lookup(
        "/x/web-interface/nav",
        {},
        cookies=cookies,
        valid=valid,
        verify_login=True,
        background=background,
    )
    if type(info.get("isLogin")) is not bool:
        raise Unavailable("schema", status=200, code=0)
    if not info["isLogin"] or number(info.get("mid")) != uid:
        raise Unavailable("login", status=200, code=0)


def _web_grant(cookies, token, url=None) -> dict:
    """只接受响应中的 Cookie，跨域票据只用于区分授权不完整的原因。"""
    clean = {k: _secret(v) for k, v in cookies.items() if k in COOKIES and v}
    if not {"SESSDATA", "bili_jct", "DedeUserID"} <= clean.keys():
        if isinstance(url, str) and len(url) <= 4096:
            try:
                link = urlsplit(url)
                if (
                    link.scheme == "https"
                    and link.netloc == "passport.biligame.com"
                    and link.path == "/x/passport-login/web/crossDomain"
                    and parse_qs(link.query, max_num_fields=32).get("ticket")
                ):
                    raise Unavailable("ticket", status=200, code=0)
            except ValueError:
                pass
        raise Unavailable("credential", status=200, code=0)
    return {
        "uid": number(clean["DedeUserID"]),
        "cookies": clean,
        "refresh": _secret(token) if token else "",
    }


async def _verified_web(grant: dict, valid, *, background: bool = False) -> dict:
    """仅在服务端确认账号与凭据一致后生成可保存的登录信息。"""
    await _verify_web(grant["uid"], grant["cookies"], valid, background=background)
    return {**grant, "verified_at": int(time.time())}


def _app_credentials(data: dict) -> dict:
    require(isinstance(data, dict), "credential")
    info = data.get("token_info")
    jar = data.get("cookie_info") or {}
    if not isinstance(info, dict) or not isinstance(jar, dict):
        raise Unavailable("credential", status=200, code=0)
    uid = number(info.get("mid"))
    cookies = jar.get("cookies") or []
    require(isinstance(cookies, list), "credential")
    for cookie in cookies:
        require(isinstance(cookie, dict), "credential")
        if cookie.get("name") == "DedeUserID":
            require(number(cookie.get("value")) == uid, "credential")
    return {
        "uid": uid,
        "client": _app_client(),
        "access": _secret(info.get("access_token")),
        "refresh": _secret(info.get("refresh_token")),
        "expires": int(time.time()) + number(info.get("expires_in")),
    }


async def _refresh_web(current: dict, valid):
    cookies = current["cookies"]
    check, _ = await request(
        WEB + "cookie/info", cookies=cookies, valid=valid, background=True
    )
    info = check.get("data")
    if not isinstance(info, dict) or type(info.get("refresh")) is not bool:
        raise Unavailable("schema")
    if not info["refresh"]:
        return None
    require(current["refresh"], "login")
    public_key = serialization.load_pem_public_key(RSA_KEY)
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise Unavailable("refresh")
    algo = hashes.SHA256()
    path = public_key.encrypt(
        f"refresh_{int(time.time() * 1000)}".encode(),
        padding.OAEP(mgf=padding.MGF1(algo), algorithm=algo, label=None),
    ).hex()
    raw, _ = await request(
        SITE + "/correspond/1/" + path,
        cookies=cookies,
        html=True,
        valid=valid,
        background=True,
    )
    match = re.search(r'<div\s+id="1-name"\s*>([^<]+)</div>', raw)
    if not match:
        raise Unavailable("refresh")
    doc, new = await request(
        WEB + "cookie/refresh",
        cookies=cookies,
        valid=valid,
        post=True,
        background=True,
        form={
            "source": "main_web",
            "refresh_csrf": match[1].strip(),
            "csrf": cookies["bili_jct"],
            "refresh_token": current["refresh"],
        },
    )
    require(new.get("SESSDATA") and new.get("bili_jct"), "refresh")
    grant = _web_grant(cookies | new, _secret(doc["data"]["refresh_token"]))
    return await _verified_web(grant, valid, background=True)


def _login_issue(stage: str, error: Unavailable) -> str:
    """只展示本地原因和状态码，不转发平台消息、授权地址或凭据。"""
    reason = {
        "ticket": "返回跨域票据，但缺少完整登录凭据",
        "credential": "登录凭据不完整或不匹配",
        "login": "登录未通过，请核对手机或账号状态",
        "denied": "平台拒绝了请求",
        "paused": "接口暂不可用",
    }.get(error.reason, error.label)
    detail = []
    if error.status is not None:
        detail.append(f"HTTP {error.status}")
    if error.code is not None and abs(error.code) < 10**9:
        detail.append(f"业务码 {error.code}")
    if error.wait:
        detail.append(f"冷却 {error.wait} 秒")
    suffix = f"（{'，'.join(detail)}）" if detail else ""
    return f"{stage}：{reason}{suffix}。"


@dataclass(repr=False)
class Challenge:
    owner: str
    code: str
    deadline: float
    client: str = ""
    nonce: str = field(default_factory=lambda: secrets.token_hex(16))
    next_poll: float = 0
    state: str = "waiting"
    failures: int = 0
    message: str = ""
    pending: dict | None = None

    @property
    def paused(self) -> bool:
        return self.failures >= 3

    def report(self) -> dict:
        """仅返回当前会话的可展示状态，不暴露待核验的授权材料。"""
        result: dict = {"state": self.state}
        if self.message:
            result.update(
                message=self.message,
                paused=self.paused,
                retry_after=max(0, ceil(self.next_poll - time.monotonic())),
                confirmed=self.pending is not None,
            )
        return result

    def defer(self, message: str, *, wait: int = 0, skipped: bool = False) -> dict:
        """按上游冷却和本轮退避中更晚的时间重试，未出网不计入失败次数。"""
        changed = message != self.message
        self.message = message
        if not skipped:
            self.failures += 1
        delay = max(2, wait, 0 if self.paused else 3 * self.failures)
        self.next_poll = time.monotonic() + delay
        if changed or self.failures == 3:
            action = "暂停自动检查" if self.paused else f"{delay} 秒后重试"
            logger.warning(f"B站订阅扫码：{message} {action}")
        return self.report()


class Account:
    def __init__(self, kind: str):
        self.kind = kind
        self._login: Challenge | None = None
        self._data: dict | None = None
        self._lock = asyncio.Lock()
        self._check_at = 0
        self._error = ""
        self._verified_at = 0
        self._start_after = 0.0
        self._manual_after = 0.0
        self._verifying = False
        self._last_issue = ""
        self._version = 0
        self.revision = secrets.token_hex(12)

    @property
    def path(self) -> Path:
        return DATA_DIR / f"{self.kind}.bin"

    def _load(self) -> dict:
        if self._data is not None:
            return self._data
        try:
            stored = (
                json.loads(_vault().decrypt(self.path.read_bytes()))
                if self.path.exists()
                else {}
            )
            if not isinstance(stored, dict):
                raise ValueError
            self._data = stored
        except (InvalidToken, ValueError, OSError):
            self._error = "storage"
            self._data = {}
        return self._data

    def _store(self, data: dict):
        if not instance_active():
            raise InvalidAction("插件状态已变化，请重新操作。")
        try:
            _save(self.path, data)
        except (ValueError, OSError):
            raise InvalidAction(
                "授权保存失败，请检查数据目录权限及加密密钥。"
            ) from None
        self._data = data
        self._error = ""
        self._verified_at = data.get("verified_at", 0)
        self._start_after = 0.0
        self._manual_after = 0.0
        self._last_issue = ""
        self._version += 1
        self.revision = secrets.token_hex(12)
        self._check_at = time.time() + 3600

    def status(self) -> dict:
        data = self._load()
        self.expire()
        expires = data.get("expires", 0)
        uid = str(data.get("uid", ""))
        state = "valid" if uid else "missing"
        if data.get("invalid") or (expires and expires <= time.time()):
            state = "expired"
        elif uid and not self._compatible(data):
            state = "changed"
        return {
            "state": self._error or state,
            "account": "**" + uid[-3:] if len(uid) > 3 else ("***" if uid else ""),
            "expires": expires,
            "available": self.kind == "web" or app_configured(),
            "authorized_at": data.get("authorized_at", 0),
            "verified_at": self._verified_at or data.get("verified_at", 0),
            "start_wait": max(0, ceil(self._start_after - time.monotonic())),
            "verify_wait": max(0, ceil(self._manual_after - time.monotonic())),
            "renewed_at": data.get("renewed_at", 0),
            "last_issue": self._last_issue,
            "refreshable": bool(data.get("refresh")) and state == "valid",
        }

    def _compatible(self, data: dict) -> bool:
        if self.kind == "web":
            return True
        client = _app_client()
        if "client" not in data:
            return bool(client) and client != "sdk"
        return bool(client) and data["client"] == client

    @property
    def current(self) -> dict:
        data = self._load()
        if not data or not self._compatible(data):
            return {}
        if data.get("invalid") or data.get("expires", float("inf")) <= time.time():
            return {}
        return data

    def invalidate(self, original: dict):
        if not original or self._data is not original or not instance_active():
            return
        invalid = {**original, "invalid": True}
        try:
            self._store(invalid)
        except InvalidAction:
            self._data = invalid
            self._error = "storage"
            self._version += 1
            self.revision = secrets.token_hex(12)
            logger.warning(f"B站订阅 {self.kind} 未能保存授权失效状态，请检查目录权限")
        logger.warning(f"B站订阅 {self.kind} 登录已失效，请在管理页重新扫码")

    def expire(self):
        if self._login and self._login.deadline <= time.monotonic():
            self._login = None
            logger.info(f"B站订阅 {self.kind} 扫码会话已过期")

    @property
    def verifying(self) -> bool:
        """仅在实际请求 Web 账号核验接口时让后台采集避让。"""
        return self._verifying

    async def start(self, owner: str) -> tuple[str, bytes, int]:
        """每种授权一次只保留一份短时挑战。替换授权前保留仍有效的旧登录。"""
        self.expire()
        if self._lock.locked() or (self._login and self._login.owner != owner):
            raise InvalidAction("已有进行中的授权操作，请稍后重试。")
        if self._login and self._login.pending is not None:
            raise InvalidAction("手机已确认，请先完成账号核验或取消本次登录。")
        if self._start_after > time.monotonic():
            wait = max(1, ceil(self._start_after - time.monotonic()))
            raise InvalidAction(f"操作过于频繁，请 {wait} 秒后再申请二维码。")
        async with self._lock:
            self._version += 1
            version = self._version
            if not await enabled_profile():
                raise InvalidAction("插件已停用。")
            scope = "login" if self.kind == "web" else "tv"
            if pause := auth_cooldowns(scope).get(scope):
                name = "Web" if self.kind == "web" else "App"
                issue = f"{name} 登录接口冷却中，{pause.wait} 秒后可重新申请二维码。"
                logger.warning(f"B站订阅未出码：{issue}")
                raise InvalidAction(issue)
            if version != self._version or not instance_active():
                raise InvalidAction("本次登录已取消，请重新申请。")
            self._login = None
            try:
                result = await self._generate(owner, version)
                self._start_after = time.monotonic() + 5
                return result
            except Unavailable as error:
                issue = _login_issue("申请二维码", error)
                logger.warning(f"B站订阅 {self.kind} {issue}")
                raise InvalidAction(issue) from None

    async def _generate(self, owner: str, version: int):
        client = ""
        if self.kind == "web":
            doc, _ = await request(WEB + "qrcode/generate", qr="generate")
            ttl = 150
        else:
            client = _app_client()
            doc, _ = await request(
                TV + "auth_code",
                post=True,
                form=signed_params(local_id="0"),
                qr="generate",
            )
            ttl = 60
        link, code = _qr_link(doc.get("data"), web=self.kind == "web")
        if not instance_active() or version != self._version:
            raise InvalidAction("本次登录已取消，请重新申请。")
        image = BytesIO()
        qrcode.make(link, box_size=6, border=4).save(image)
        self._login = Challenge(owner, code, time.monotonic() + ttl, client=client)
        asyncio.get_running_loop().call_later(ttl, self.expire)
        logger.info(f"B站订阅 {self.kind} 等待扫码，有效期 {ttl} 秒")
        return self._login.nonce, image.getvalue(), ttl

    def cancel(self, owner: str, nonce: str):
        if self._login and self._login.owner == owner and self._login.nonce == nonce:
            self._version += 1
            self._login = None

    async def _accepts(self, scan: Challenge) -> bool:
        enabled = await enabled_profile()
        self.expire()
        if not enabled or (self.kind == "app" and scan.client != _app_client()):
            self.cancel(scan.owner, scan.nonce)
        return self._login is scan

    async def _scan_status(self, scan: Challenge, valid):
        """Web 的扫码状态在 data 内，电视端在响应外层。"""
        if self.kind == "web":
            doc, cookies = await request(
                WEB + "qrcode/poll",
                params={"qrcode_key": scan.code},
                qr="web",
                valid=valid,
            )
            return doc["data"]["code"], doc["data"], cookies
        doc, _ = await request(
            TV + "poll",
            post=True,
            form=signed_params(local_id="0", auth_code=scan.code),
            qr="app",
            valid=valid,
        )
        return doc["code"], doc.get("data"), {}

    async def poll(self, owner: str, nonce: str, *, manual=False) -> dict:
        """串行检查当前会话。扫码已确认后只能重试账号核验，不重复兑换。"""
        async with self._lock:
            self.expire()
            scan = self._login
            if not scan or scan.owner != owner or scan.nonce != nonce:
                return {"state": "expired"}

            def valid():
                return (
                    self._login is scan
                    and time.monotonic() < scan.deadline
                    and instance_active()
                    and (self.kind == "web" or scan.client == _app_client())
                )

            if not valid():
                self.cancel(owner, nonce)
                return {"state": "expired"}
            if time.monotonic() < scan.next_poll or (scan.paused and not manual):
                return scan.report()
            scan.next_poll = time.monotonic() + 2
            stage = "检查扫码状态"
            try:
                if scan.pending is None:
                    code, data, cookies = await self._scan_status(scan, valid)
                    require(valid(), "account_changed")
                    if code in (86101, 86039, 86090):
                        scan.failures = 0
                        scan.message = ""
                        if code == 86090 and scan.state != "scanned":
                            logger.info(f"B站订阅 {self.kind} 已扫码，等待手机确认")
                        scan.state = "scanned" if code == 86090 else "waiting"
                        return scan.report()
                    if code == 86038:
                        self._login = None
                        logger.info(f"B站订阅 {self.kind} 二维码已过期（业务码 86038）")
                        return {
                            "state": "expired",
                            "message": "二维码已过期，请重新申请。",
                        }
                    if code != 0:
                        return scan.defer(
                            f"扫码状态暂未识别（HTTP 200，业务码 {code}），"
                            "请核对手机提示。"
                        )
                    stage = "接收授权"
                    if not isinstance(data, dict):
                        raise Unavailable("credential", status=200, code=0)
                    scan.code = ""
                    scan.failures = 0
                    scan.message = ""
                    scan.state = "scanned"
                    scan.pending = (
                        _web_grant(cookies, data.get("refresh_token"), data.get("url"))
                        if self.kind == "web"
                        else _app_credentials(data)
                    )
                    logger.info(f"B站订阅 {self.kind} 已收到手机确认")
                credentials = scan.pending
                if self.kind == "web":
                    stage = "核验 Web 账号"
                    self._verifying = True
                    try:
                        credentials = await _verified_web(credentials, valid)
                    finally:
                        self._verifying = False
                if not await self._accepts(scan):
                    return {"state": "expired"}
                stage = "保存授权"
                credentials["authorized_at"] = int(time.time())
                self._store(credentials)
                self._login = None
                logger.info(f"B站订阅 {self.kind} 登录已保存")
                return {"state": "done"}
            except Unavailable as error:
                if not valid():
                    self.cancel(owner, nonce)
                    return {"state": "expired"}
                issue = _login_issue(stage, error)
                transient = error.reason == "network" or (
                    error.reason == "upstream"
                    and error.status in (408, 500, 502, 503, 504)
                )
                if error.wait and self.kind == "web" and scan.pending is not None:
                    skipped = error.reason == "paused"
                    wait = error.wait if skipped else error.wait + 1
                    if time.monotonic() + max(3, wait) + 3 < scan.deadline:
                        return scan.defer(
                            "账号核验接口要求稍候，无需重新扫码。",
                            wait=wait,
                            skipped=skipped,
                        )
                    issue += "本次授权未保存，请关闭弹窗后重试。"
                elif not error.wait and transient:
                    return scan.defer(issue)
                logger.warning(f"B站订阅 {self.kind} {issue}")
                self.cancel(owner, nonce)
                raise InvalidAction(issue) from None
            except Exception as exc:
                logger.warning(
                    f"B站订阅 {self.kind} {stage}未完成：{type(exc).__name__}"
                )
                self.cancel(owner, nonce)
                raise

    def clear(self):
        if not instance_active():
            raise InvalidAction("插件状态已变化，请重新操作。")
        self._version += 1
        self._login = None
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            raise InvalidAction("本地授权清除失败，请检查文件权限。") from None
        self._data = {}
        self._error = ""
        self._verified_at = 0
        self._start_after = 0.0
        self._manual_after = 0.0
        self._last_issue = ""
        self.revision = secrets.token_hex(12)

    async def verify(self):
        """在当前管理员会话中主动核对已保存的 Web 授权。"""
        self.expire()
        old = self.current
        if self.kind != "web" or not old:
            raise InvalidAction("请先扫码登录 Web。")
        if self._login or self._lock.locked():
            raise InvalidAction("正在处理授权，请稍后再试。")
        if self._manual_after > time.monotonic():
            wait = max(1, ceil(self._manual_after - time.monotonic()))
            raise InvalidAction(f"刚刚已核验过，请 {wait} 秒后再试。")
        async with self._lock:
            if pause := auth_cooldowns("verify").get("verify"):
                raise InvalidAction(
                    f"Web 账号核验接口冷却中，{pause.wait} 秒后可重试。"
                )
            self._verifying = True
            try:
                await _verify_web(old["uid"], old["cookies"], lambda: self._data is old)
                require(
                    await enabled_profile() and self._data is old, "account_changed"
                )
            except Unavailable as err:
                if err.reason == "login":
                    self.invalidate(old)
                elif self._data is old:
                    self._last_issue = err.label
                raise
            finally:
                self._verifying = False
            self._manual_after = time.monotonic() + 5
            self._verified_at = int(time.time())
            self._last_issue = ""

    async def maintain(self):
        """服务端要求更新或 App 授权接近过期时，串行完成校验和凭据轮换。"""
        self._load()
        self.expire()
        if (
            not self._data
            or self._data.get("invalid")
            or not self._compatible(self._data)
            or not instance_active()
            or self._login
            or self._check_at > time.time()
            or self._lock.locked()
        ):
            return
        async with self._lock:
            old = self._data
            version = self._version
            self._check_at = time.time() + 3600
            try:
                if self.kind == "web":
                    new = await _refresh_web(old, lambda: self._data is old)
                    if new is None and self._data is old:
                        self._verified_at = int(time.time())
                        self._last_issue = ""
                elif old["expires"] < time.time() + 7200:
                    doc, _ = await request(
                        PASSPORT + "/api/v2/oauth2/refresh_token",
                        post=True,
                        background=True,
                        valid=lambda: self._data is old and self._compatible(old),
                        form=signed_params(
                            access_key=old["access"], refresh_token=old["refresh"]
                        ),
                    )
                    new = _app_credentials(doc["data"])
                else:
                    return
                if not new or not await enabled_profile() or self._version != version:
                    return
                require(old["uid"] == new["uid"], "credential")
                require(self._compatible(old), "account_changed")
                new["authorized_at"] = old.get("authorized_at", 0)
                new["renewed_at"] = int(time.time())
                self._store(new)
                if self.kind == "web":
                    await request(
                        WEB + "confirm/refresh",
                        post=True,
                        background=True,
                        cookies=new["cookies"],
                        valid=lambda: self._data is new,
                        form={
                            "csrf": new["cookies"]["bili_jct"],
                            "refresh_token": old["refresh"],
                        },
                    )
            except Unavailable as err:
                if err.reason == "login" and version == self._version:
                    self.invalidate(old)
                elif self._data is old:
                    if err.reason != "paused":
                        self._last_issue = err.label
                    if err.wait:
                        self._check_at = time.time() + err.wait
                raise


web = Account("web")
app = Account("app")
accounts = {"web": web, "app": app}
