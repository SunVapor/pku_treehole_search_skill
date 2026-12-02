"""Minimal PKU Treehole API client focused on authentication and search.

2026-12 修订：对齐树洞现行登录协议
- IAAA 密码需 RSA(PKCS#1 v1.5) 加密后提交
- 回调地址改为 /chapi/cas_iaaa_login?version=3&uuid=...&plat=web
- 请求统一携带 UUID 头 Web_PKUHOLE_2.0.0_WEB_UUID_...
- 短信验证改走 /chapi/api/jwt_send_msg 与 /chapi/api/jwt_msg_verify（JSON body）
- 登录态探测改用 v3 帖子接口（un_read 对短信验证不敏感）
"""

from __future__ import annotations

import base64
import json
import os
import random
import time
import uuid
from dataclasses import dataclass
from http.cookiejar import Cookie
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import requests

TREEHOLE_BASE = "https://treehole.pku.edu.cn"
IAAA_BASE = "https://iaaa.pku.edu.cn/iaaa"


@dataclass(frozen=True)
class TreeholeEndpoints:
    iaaa_public_key: str = f"{IAAA_BASE}/getPublicKey.do"
    oauth_login: str = f"{IAAA_BASE}/oauthlogin.do"
    cas_callback: str = f"{TREEHOLE_BASE}/chapi/cas_iaaa_login"
    version: str = f"{TREEHOLE_BASE}/chapi/version"
    unread: str = f"{TREEHOLE_BASE}/chapi/api/message/un_read"
    login_by_token: str = f"{TREEHOLE_BASE}/chapi/api/login_iaaa_check_token"
    login_by_message: str = f"{TREEHOLE_BASE}/chapi/api/jwt_msg_verify"
    send_message: str = f"{TREEHOLE_BASE}/chapi/api/jwt_send_msg"
    get_post: str = f"{TREEHOLE_BASE}/api/pku/{{post_id}}"
    get_comment: str = f"{TREEHOLE_BASE}/api/pku_comment_v3/{{post_id}}"
    search_posts: str = f"{TREEHOLE_BASE}/chapi/api/v3/hole/list_comments"
    probe: str = f"{TREEHOLE_BASE}/chapi/api/v3/hole/list_comments"


class TreeholeClient:
    """Client for PKU Treehole interaction only (auth/search/post/comment)."""

    DEVICE_FILE = os.path.expanduser("~/.treehole_device_uuid.json")

    def __init__(
        self,
        cookies_file: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> None:
        self.session = requests.Session()
        self.endpoints = TreeholeEndpoints()
        self.cookies_file = cookies_file or os.path.expanduser("~/.treehole_cookies.json")
        self.authorization: Optional[str] = None

        ua = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0"
        )
        self.session.headers.update({"user-agent": ua})

        self._load_device_ids()
        self.session.headers.update({"uuid": self.full_uuid})
        self.load_cookies()
        self._sync_auth_header_from_cookie()

    # ------------------------------------------------------------------ device

    def _load_device_ids(self) -> None:
        short = full = None
        try:
            with open(self.DEVICE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            short = data.get("short") or None
            full = data.get("full") or None
        except (OSError, ValueError):
            pass

        if not short:
            short = uuid.uuid4().hex[-12:]
        if not full:
            # 仿照 Web 端格式：Web_PKUHOLE_2.0.0_WEB_UUID_<uuid 前 23 字符>-<短 id>
            full = f"Web_PKUHOLE_2.0.0_WEB_UUID_{str(uuid.uuid4())[:23]}-{short}"

        self.device_uuid = short
        self.full_uuid = full
        try:
            with open(self.DEVICE_FILE, "w", encoding="utf-8") as f:
                json.dump({"short": short, "full": full}, f)
            os.chmod(self.DEVICE_FILE, 0o600)
        except OSError:
            pass

    # ------------------------------------------------------------------- auth

    def _apply_auth_headers(self) -> None:
        if not self.authorization:
            return
        self.session.headers.update({"authorization": f"Bearer {self.authorization}"})
        xsrf = self.session.cookies.get("XSRF-TOKEN")
        if xsrf:
            self.session.headers.update({"x-xsrf-token": xsrf})
        self.session.headers.update({"uuid": self.full_uuid})

    def _sync_auth_header_from_cookie(self) -> None:
        token = self.session.cookies.get("pku_token")
        if token:
            self.authorization = token
            self._apply_auth_headers()

    def _set_pku_token(self, token: str) -> None:
        """写入 pku_token cookie（覆盖旧值），并同步请求头。"""
        self.authorization = token
        for c in list(self.session.cookies):
            if c.name == "pku_token":
                try:
                    self.session.cookies.clear(c.domain, c.path, c.name)
                except (KeyError, AttributeError):
                    pass
        self.session.cookies.set("pku_token", token, domain="treehole.pku.edu.cn", path="/")
        self._apply_auth_headers()

    def _iaaa_headers(self) -> Dict[str, str]:
        return {
            "x-requested-with": "XMLHttpRequest",
            "referer": f"{IAAA_BASE}/oauth.jsp",
            "origin": "https://iaaa.pku.edu.cn",
        }

    def get_public_key(self) -> str:
        resp = self.session.get(
            self.endpoints.iaaa_public_key,
            headers=self._iaaa_headers(),
            timeout=20,
        )
        resp.raise_for_status()
        body = resp.json()
        if not body.get("success") or not body.get("key"):
            raise RuntimeError(f"获取 IAAA 公钥失败: {body}")
        return body["key"]

    @staticmethod
    def encrypt_password(pem: str, password: str) -> str:
        """用 IAAA 公钥做 RSA PKCS#1 v1.5 加密，返回 Base64。"""
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import padding
        except ImportError as e:
            raise RuntimeError(
                "缺少依赖 cryptography，请先运行: pip install -r requirements.txt"
            ) from e

        public_key = serialization.load_pem_public_key(pem.encode())
        encrypted = public_key.encrypt(password.encode("utf-8"), padding.PKCS1v15())
        return base64.b64encode(encrypted).decode("ascii")

    def oauth_login(self, username: str, password: str, otp_code: str = "") -> Dict[str, Any]:
        pem = self.get_public_key()
        encrypted = self.encrypt_password(pem, password)
        redirect_url = (
            f"{TREEHOLE_BASE}/chapi/cas_iaaa_login"
            f"?version=3&uuid={self.device_uuid}&plat=web"
        )
        response = self.session.post(
            self.endpoints.oauth_login,
            headers=self._iaaa_headers(),
            data={
                "appid": "PKU Helper",
                "userName": username,
                "password": encrypted,
                "randCode": "",
                "smsCode": "",
                "otpCode": otp_code,
                "redirUrl": redirect_url,
            },
            timeout=25,
        )
        response.raise_for_status()
        return response.json()

    def treehole_callback(self, iaaa_token: str) -> Tuple[Optional[str], str]:
        """用 IAAA token 换取树洞 JWT，返回 (jwt, 错误信息)。"""
        params = {
            "version": "3",
            "uuid": self.device_uuid,
            "plat": "web",
            "_rand": str(random.random()),
            "token": iaaa_token,
        }
        resp = self.session.get(
            self.endpoints.cas_callback,
            params=params,
            timeout=25,
            allow_redirects=False,
        )

        token = None
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location", "")
            query = parse_qs(urlparse(location).query)
            token = (query.get("token") or [None])[0]
        if not token:
            token = self.session.cookies.get("pku_token")
        if not token:
            snippet = resp.text[:160].replace("\n", " ")
            return None, f"回调未返回 token（HTTP {resp.status_code}）: {snippet}"

        self._set_pku_token(token)

        # 访问 version 接口刷新会话 cookie（失败不影响登录）
        try:
            self.session.get(
                f"{self.endpoints.version}?t={int(time.time() * 1000)}",
                timeout=10,
            )
        except requests.RequestException:
            pass
        return token, ""

    def check_auth(self) -> Tuple[bool, Dict[str, Any]]:
        """用 v3 帖子接口探测登录态（对短信验证敏感）。"""
        try:
            resp = self.session.get(
                self.endpoints.probe,
                params={
                    "page": 1,
                    "limit": 1,
                    "comment_limit": 0,
                    "comment_stream": 1,
                },
                timeout=20,
            )
        except requests.RequestException as e:
            return False, {"_error": str(e)}

        try:
            body = resp.json()
        except ValueError:
            return False, {"_http": resp.status_code, "_text": resp.text[:160]}
        return bool(body.get("success")), body

    # 兼容旧调用
    def is_logged_in(self) -> bool:
        return self.check_auth()[0]

    def un_read(self) -> requests.Response:
        return self.session.get(
            self.endpoints.unread,
            params={"message_type": "int_msg"},
            timeout=20,
        )

    def send_message(self) -> requests.Response:
        response = self.session.post(
            self.endpoints.send_message,
            json={},
            timeout=20,
        )
        response.raise_for_status()
        return response

    def login_by_message(self, code: str) -> requests.Response:
        response = self.session.post(
            self.endpoints.login_by_message,
            json={"valid_code": code},
            timeout=20,
        )
        response.raise_for_status()
        body = response.json()
        token = body.get("token")
        if not token and isinstance(body.get("data"), dict):
            token = body["data"].get("token")
        if body.get("success") and token:
            self._set_pku_token(token)
        return response

    def login_by_token(self, token_or_code: str) -> requests.Response:
        response = self.session.post(
            self.endpoints.login_by_token,
            data={"code": token_or_code},
            timeout=20,
        )
        response.raise_for_status()
        body = response.json()
        token = None
        if body.get("success"):
            token = body.get("token")
            if not token and isinstance(body.get("data"), dict):
                token = body["data"].get("token")
        if token:
            self._set_pku_token(token)
        return response

    # --------------------------------------------------------------- queries

    def get_post(self, post_id: int) -> Dict[str, Any]:
        response = self.session.get(
            self.endpoints.get_post.format(post_id=post_id),
            timeout=20,
        )
        response.raise_for_status()
        return response.json()

    def get_comment(self, post_id: int, page: int = 1, limit: int = 15, sort: str = "asc") -> Dict[str, Any]:
        response = self.session.get(
            self.endpoints.get_comment.format(post_id=post_id),
            params={"page": page, "limit": limit, "sort": sort},
            timeout=20,
        )
        response.raise_for_status()
        return response.json()

    def search_posts(
        self,
        keyword: str,
        page: int = 1,
        limit: int = 30,
        comment_limit: int = 10,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        params = {
            "page": page,
            "limit": limit,
            "comment_limit": comment_limit,
            "keyword": keyword,
        }
        params.update(kwargs)

        response = self.session.get(self.endpoints.search_posts, params=params, timeout=20)
        response.raise_for_status()
        raw = response.json()

        if raw.get("code") != 20000:
            return {
                "success": False,
                "message": raw.get("message", "Unknown error"),
                "code": raw.get("code"),
                "data": {"data": [], "total": 0, "page": page, "limit": limit, "last_page": 0},
            }

        rows = raw.get("data", {}).get("list", [])
        for row in rows:
            row["comments"] = row.get("comment_list") or []

        total = raw.get("data", {}).get("total", 0)
        return {
            "success": True,
            "message": raw.get("message", "success"),
            "data": {
                "data": rows,
                "total": total,
                "page": page,
                "limit": limit,
                "last_page": (total + limit - 1) // limit if limit > 0 else 1,
            },
        }

    # --------------------------------------------------------------- cookies

    def save_cookies(self) -> None:
        cookies: list[Dict[str, Any]] = []
        for c in self.session.cookies:
            cookies.append(
                {
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path,
                    "expires": c.expires if c.expires else None,
                    "secure": c.secure,
                    "rest": {"HttpOnly": c.has_nonstandard_attr("HttpOnly")},
                }
            )

        with open(self.cookies_file, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)
        os.chmod(self.cookies_file, 0o600)

    def load_cookies(self) -> None:
        try:
            with open(self.cookies_file, "r", encoding="utf-8") as f:
                cookies = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            return

        self.session.cookies.clear()
        for c in cookies:
            try:
                cookie = Cookie(
                    version=0,
                    name=c["name"],
                    value=c["value"],
                    port=None,
                    port_specified=False,
                    domain=c["domain"],
                    domain_specified=bool(c["domain"]),
                    domain_initial_dot=c["domain"].startswith("."),
                    path=c["path"],
                    path_specified=bool(c["path"]),
                    secure=c["secure"],
                    expires=c["expires"],
                    discard=False,
                    comment=None,
                    comment_url=None,
                    rest=c.get("rest", {}),
                )
            except (KeyError, TypeError):
                continue
            self.session.cookies.set_cookie(cookie)

    # ---------------------------------------------------------------- login

    def _verify_sms(self, interactive: bool) -> bool:
        if not interactive:
            return False
        want = input("需要短信验证，发送验证码? (Y/n): ").strip().lower()
        if want not in ("", "y", "yes"):
            return False

        try:
            resp = self.send_message()
            body = resp.json()
        except Exception as e:  # noqa: BLE001
            print(f"发送短信失败: {e}")
            return False

        if body.get("success"):
            print("验证码已发送到绑定手机")
        else:
            msg = str(body.get("message", ""))
            if "过期" in msg:
                print(f"已有未过期验证码: {msg}")
            else:
                print(f"发送短信失败: code={body.get('code')} message={msg}")
                return False

        code = input("短信验证码: ").strip()
        if not code:
            return False
        try:
            result = self.login_by_message(code).json()
        except Exception as e:  # noqa: BLE001
            print(f"提交验证码失败: {e}")
            return False
        if not result.get("success"):
            print(f"短信验证失败: code={result.get('code')} message={result.get('message')}")
            return False
        print("短信验证通过")
        return True

    def ensure_login(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        interactive: bool = True,
    ) -> bool:
        """确保处于登录态；必要时走完整登录流程。"""
        ok, body = self.check_auth()
        if ok:
            return True

        if not (username and password):
            return False

        # 1. 取公钥
        print("[1/4] 获取 IAAA 公钥...")
        try:
            pem = self.get_public_key()
        except Exception as e:  # noqa: BLE001
            print(f"获取 IAAA 公钥失败: {e}")
            return False

        # 2. 提交 IAAA 登录
        print("[2/4] 提交 IAAA 登录...")
        try:
            result = self.oauth_login(username, password)
        except Exception as e:  # noqa: BLE001
            print(f"IAAA 登录请求失败: {e}")
            return False

        if not result.get("success"):
            errors = result.get("errors") or {}
            code = errors.get("code") if isinstance(errors, dict) else None
            msg = errors.get("msg") if isinstance(errors, dict) else None
            print(f"IAAA 拒绝登录: code={code} msg={msg}")
            if interactive and (code in ("E05", "E06") or (msg and ("令牌" in msg or "动态" in msg))):
                otp = input("手机令牌动态码: ").strip()
                if otp:
                    try:
                        result = self.oauth_login(username, password, otp_code=otp)
                    except Exception as e:  # noqa: BLE001
                        print(f"IAAA 登录请求失败: {e}")
                        return False
                    if not result.get("success"):
                        errors = result.get("errors") or {}
                        print(
                            "IAAA 拒绝登录: code={} msg={}".format(
                                errors.get("code"), errors.get("msg")
                            )
                        )
                        return False
            if not result.get("success"):
                return False

        iaaa_token = result.get("token")
        if not iaaa_token:
            print("IAAA 返回成功但缺少 token")
            return False

        # 3. 回调树洞换 JWT
        print("[3/4] 回调树洞换取会话...")
        token, err = self.treehole_callback(iaaa_token)
        if not token:
            print(f"树洞登录失败: {err}")
            return False

        # 4. 校验登录态 / 处理短信验证
        print("[4/4] 校验登录状态...")
        ok, body = self.check_auth()
        if ok:
            self.save_cookies()
            return True

        code = body.get("code")
        msg = str(body.get("message", ""))
        if code == 40002 or "短信" in msg:
            if self._verify_sms(interactive):
                ok, body = self.check_auth()
                if ok:
                    self.save_cookies()
                    return True
                print(f"验证后仍未登录: code={body.get('code')} message={body.get('message')}")
                return False
            return False

        if "令牌" in msg:
            if not interactive:
                return False
            otp = input("手机令牌验证码: ").strip()
            if otp:
                try:
                    self.login_by_token(otp)
                except Exception as e:  # noqa: BLE001
                    print(f"令牌验证失败: {e}")
                    return False
                ok, body = self.check_auth()
                if ok:
                    self.save_cookies()
                    return True

        print(f"登录校验失败: code={code} message={msg} http={body.get('_http')}")
        return False
