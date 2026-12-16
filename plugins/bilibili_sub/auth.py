"""Web 和 TV 授权互不借用；二维码只交给本次发起的管理员会话。"""

import asyncio
from dataclasses import dataclass, field
from hashlib import md5
from io import BytesIO
import json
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
from .network import COOKIES, PASSPORT, SITE, lookup, request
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


def app_configured() -> bool:
    return bool(os.getenv("ZX_BILI_APP_KEY") and os.getenv("ZX_BILI_APP_SECRET"))


def _tv_params(**values) -> dict:
    """仅使用部署方获准使用的 App 客户端配置。"""
    if not app_configured():
        raise InvalidAction("服务端尚未配置 App 授权，Web 登录不受影响。")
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
    path = DATA_DIR / ".identity"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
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


async def _web_credentials(cookies, token, valid) -> dict:
    clean = {k: _secret(v) for k, v in cookies.items() if k in COOKIES and v}
    require(clean.get("SESSDATA") and clean.get("bili_jct"), "credential")
    uid = number(clean.get("DedeUserID"))
    info = await lookup("/x/web-interface/nav", {}, cookies=clean, valid=valid)
    require(info.get("isLogin") is True and number(info.get("mid")) == uid, "login")
    return {"uid": uid, "cookies": clean, "refresh": _secret(token) if token else ""}


def _app_credentials(data: dict) -> dict:
    info = data["token_info"]
    uid = number(info["mid"])
    for cookie in (data.get("cookie_info") or {}).get("cookies") or []:
        if cookie.get("name") == "DedeUserID":
            require(number(cookie["value"]) == uid, "credential")
    return {
        "uid": uid,
        "access": _secret(info["access_token"]),
        "refresh": _secret(info["refresh_token"]),
        "expires": int(time.time()) + number(info["expires_in"]),
    }


async def _refresh_web(current: dict, valid):
    cookies = current["cookies"]
    check, _ = await request(WEB + "cookie/info", cookies=cookies, valid=valid)
    if not check["data"]["refresh"]:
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
        SITE + "/correspond/1/" + path, cookies=cookies, html=True, valid=valid
    )
    match = re.search(r'<div\s+id="1-name"\s*>([^<]+)</div>', raw)
    if not match:
        raise Unavailable("refresh")
    doc, new = await request(
        WEB + "cookie/refresh",
        cookies=cookies,
        valid=valid,
        post=True,
        form={
            "source": "main_web",
            "refresh_csrf": match[1].strip(),
            "csrf": cookies["bili_jct"],
            "refresh_token": current["refresh"],
        },
    )
    require(new.get("SESSDATA") and new.get("bili_jct"), "refresh")
    return await _web_credentials(
        cookies | new, _secret(doc["data"]["refresh_token"]), valid
    )


@dataclass(repr=False)
class Challenge:
    owner: str
    code: str
    deadline: float
    nonce: str = field(default_factory=lambda: secrets.token_hex(16))
    next_poll: float = 0
    state: str = "waiting"


class Account:
    def __init__(self, kind: str):
        self.kind = kind
        self._login: Challenge | None = None
        self._data: dict | None = None
        self._lock = asyncio.Lock()
        self._check_at = 0
        self._error = ""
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
        return {
            "state": self._error or state,
            "account": "**" + uid[-3:] if len(uid) > 3 else ("***" if uid else ""),
            "expires": expires,
            "available": self.kind == "web" or app_configured(),
            "refreshable": bool(data.get("refresh")),
        }

    @property
    def current(self) -> dict:
        data = self._load()
        if self.kind == "app" and not app_configured():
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

    async def start(self, owner: str) -> tuple[str, bytes, int]:
        """每种授权一次只保留一份短时挑战。替换授权前保留仍有效的旧登录。"""
        self.expire()
        if self._lock.locked() or (self._login and self._login.owner != owner):
            raise InvalidAction("已有进行中的授权操作，请稍后重试。")
        async with self._lock:
            self._version += 1
            version = self._version
            self._login = None
            if not await enabled_profile():
                raise InvalidAction("插件已停用。")
            return await self._generate(owner, version)

    async def _generate(self, owner: str, version: int):
        if self.kind == "web":
            doc, _ = await request(WEB + "qrcode/generate")
            ttl = 150
        else:
            doc, _ = await request(
                TV + "auth_code", post=True, params=_tv_params(local_id="0")
            )
            ttl = 60
        link, code = _qr_link(doc.get("data"), web=self.kind == "web")
        if not instance_active() or version != self._version:
            raise InvalidAction("本次登录已取消，请重新申请。")
        image = BytesIO()
        qrcode.make(link, box_size=6, border=4).save(image)
        self._login = Challenge(owner, code, time.monotonic() + ttl)
        return self._login.nonce, image.getvalue(), ttl

    def cancel(self, owner: str, nonce: str):
        if self._login and self._login.owner == owner and self._login.nonce == nonce:
            self._login = None

    async def _accepts(self, scan: Challenge) -> bool:
        enabled = await enabled_profile()
        self.expire()
        if not enabled:
            self.cancel(scan.owner, scan.nonce)
        return self._login is scan

    async def poll(self, owner: str, nonce: str) -> str:
        async with self._lock:
            self.expire()
            scan = self._login
            if (
                not scan
                or scan.owner != owner
                or scan.nonce != nonce
                or not instance_active()
            ):
                return "expired"
            if time.monotonic() < scan.next_poll:
                return scan.state
            scan.next_poll = time.monotonic() + 2

            def valid():
                return self._login is scan and time.monotonic() < scan.deadline

            try:
                if self.kind == "web":
                    doc, cookies = await request(
                        WEB + "qrcode/poll",
                        params={"qrcode_key": scan.code},
                        valid=valid,
                    )
                    code = doc["data"]["code"]
                else:
                    doc, cookies = await request(
                        TV + "poll",
                        post=True,
                        params=_tv_params(local_id="0", auth_code=scan.code),
                        accepted=(86038, 86039, 86090),
                        valid=valid,
                    )
                    code = doc["code"]
                require(type(code) is int, "qr")
                if not await self._accepts(scan):
                    return "expired"
                if code in (86101, 86039, 86090):
                    scan.state = "scanned" if code == 86090 else "waiting"
                    return scan.state
                if code == 86038:
                    self._login = None
                    return "expired"
                require(code == 0, "qr")
                data = doc["data"]
                if self.kind == "web":
                    credentials = await _web_credentials(
                        cookies, data.get("refresh_token"), valid
                    )
                else:
                    credentials = _app_credentials(data)
                if self.kind == "web" and not await self._accepts(scan):
                    return "expired"
                self._store(credentials)
                self._login = None
                return "done"
            except Exception:
                if self._login is scan:
                    self._login = None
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
        self.revision = secrets.token_hex(12)

    async def maintain(self):
        """服务端要求更新或 App 授权接近过期时，串行完成校验和凭据轮换。"""
        self._load()
        self.expire()
        if (
            not self._data
            or self._data.get("invalid")
            or (self.kind == "app" and not app_configured())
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
                elif old["expires"] < time.time() + 7200:
                    doc, _ = await request(
                        PASSPORT + "/api/v2/oauth2/refresh_token",
                        post=True,
                        valid=lambda: self._data is old,
                        params=_tv_params(
                            access_key=old["access"], refresh_token=old["refresh"]
                        ),
                    )
                    new = _app_credentials(doc["data"])
                else:
                    return
                if not new or not await enabled_profile() or self._version != version:
                    return
                require(old["uid"] == new["uid"], "credential")
                self._store(new)
                if self.kind == "web":
                    await request(
                        WEB + "confirm/refresh",
                        post=True,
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
                raise


web = Account("web")
app = Account("app")
accounts = {"web": web, "app": app}
