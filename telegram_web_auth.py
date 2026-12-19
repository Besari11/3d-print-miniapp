"""Telegram OIDC login and signed browser sessions for the standalone app."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode

import aiohttp
import jwt
from aiohttp import web

ISSUER = "https://oauth.telegram.org"
ROOT = Path(__file__).parent / "web"


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def install_web_auth(app, bot_token, base_url):
    base_url = base_url.rstrip("/")
    client_id = os.getenv("TELEGRAM_LOGIN_CLIENT_ID", "")
    client_secret = os.getenv("TELEGRAM_LOGIN_CLIENT_SECRET", "")
    key = hmac.digest(bot_token.encode(), b"davai-web-session-v1", "sha256")
    secure = base_url.startswith("https://")

    def seal(data, ttl):
        payload = encode(json.dumps({**data, "exp": int(time.time()) + ttl},
                                    separators=(",", ":")).encode())
        return payload + "." + encode(hmac.digest(key, payload.encode(), "sha256"))

    def unseal(value, purpose):
        try:
            payload, signature = value.split(".", 1)
            expected = encode(hmac.digest(key, payload.encode(), "sha256"))
            if not hmac.compare_digest(signature, expected):
                return None
            data = json.loads(decode(payload))
            if data["exp"] <= time.time() or data.get("purpose") != purpose:
                return None
            return data
        except (ValueError, TypeError, KeyError, UnicodeError):
            return None

    @web.middleware
    async def session_middleware(request, handler):
        session = unseal(request.cookies.get("davai_session", ""), "session")
        if session:
            request["web_user"] = session.get("user")
            # Cookie authentication must never authorize cross-origin writes.
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                if request.headers.get("Origin") != base_url:
                    raise web.HTTPForbidden(text="Некорректный источник запроса")
        return await handler(request)

    app.middlewares.append(session_middleware)

    def cookie(response, name, value, age):
        response.set_cookie(name, value, max_age=age, httponly=True,
                            secure=secure, samesite="Lax", path="/")

    async def login(request):
        if not client_id or not client_secret:
            raise web.HTTPServiceUnavailable(text="Вход через Telegram ещё не настроен")
        state, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = encode(hashlib.sha256(verifier.encode()).digest())
        params = {"client_id": client_id, "redirect_uri": base_url + "/auth/telegram/callback",
                  "response_type": "code", "scope": "openid profile telegram:bot_access",
                  "state": state, "nonce": nonce, "code_challenge": challenge,
                  "code_challenge_method": "S256"}
        response = web.HTTPFound(ISSUER + "/auth?" + urlencode(params))
        cookie(response, "davai_oauth", seal({"purpose": "oauth", "state": state,
                                             "verifier": verifier, "nonce": nonce}, 600), 600)
        return response

    async def callback(request):
        flow = unseal(request.cookies.get("davai_oauth", ""), "oauth")
        state = request.query.get("state", "")
        code = request.query.get("code", "")
        if not flow or not state or not code or not hmac.compare_digest(state, flow["state"]):
            raise web.HTTPBadRequest(text="Вход устарел. Начни заново с /app/")
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
                async with http.post(ISSUER + "/token", auth=aiohttp.BasicAuth(client_id, client_secret),
                                     data={"grant_type": "authorization_code", "code": code,
                                           "client_id": client_id, "code_verifier": flow["verifier"],
                                           "redirect_uri": base_url + "/auth/telegram/callback"}) as r:
                    r.raise_for_status()
                    token = (await r.json())["id_token"]
                async with http.get(ISSUER + "/.well-known/jwks.json") as r:
                    r.raise_for_status()
                    keys = (await r.json())["keys"]
            kid = jwt.get_unverified_header(token).get("kid")
            key_data = next(k for k in keys if k.get("kid") == kid and k.get("kty") == "RSA")
            public_key = jwt.PyJWK.from_dict(key_data).key
            claims = jwt.decode(token, public_key, algorithms=["RS256"], audience=client_id,
                                issuer=ISSUER, options={"require": ["exp", "iat", "sub", "iss", "aud"]})
            if not hmac.compare_digest(str(claims.get("nonce", "")), flow["nonce"]):
                raise ValueError("nonce")
            user_id = int(claims["id"])
            if user_id <= 0:
                raise ValueError("id")
            user = {"id": user_id, "first_name": str(claims.get("given_name") or claims.get("name") or "Клиент")[:80],
                    "username": str(claims.get("preferred_username") or "")[:80]}
        except (aiohttp.ClientError, TimeoutError, jwt.PyJWTError, ValueError, KeyError, StopIteration, TypeError):
            raise web.HTTPUnauthorized(text="Не удалось подтвердить вход. Начни заново с /app/")
        response = web.HTTPFound("/app/")
        response.del_cookie("davai_oauth", path="/")
        cookie(response, "davai_session", seal({"purpose": "session", "user": user}, 604800), 604800)
        return response

    async def session_info(request):
        user = request.get("web_user")
        return web.json_response({"user": user, "login_configured": bool(client_id and client_secret)},
                                 headers={"Cache-Control": "no-store"})

    async def logout(request):
        response = web.json_response({"ok": True})
        response.del_cookie("davai_session", path="/")
        return response

    async def public_file(request):
        name = request.match_info["name"]
        allowed = {"manifest.webmanifest", "sw.js", "icon-192.png", "icon-512.png", "apple-touch-icon.png", "offline.html"}
        if name not in allowed:
            raise web.HTTPNotFound()
        headers = {"Cache-Control": "no-cache"}
        if name == "sw.js":
            headers["Service-Worker-Allowed"] = "/"
            headers["Content-Type"] = "application/javascript"
        if name == "manifest.webmanifest":
            headers["Content-Type"] = "application/manifest+json"
        return web.FileResponse(ROOT / name, headers=headers)

    async def app_page(request):
        return web.FileResponse(ROOT / "app.html", headers={"Cache-Control": "no-store"})

    app.router.add_get("/app/", app_page)
    app.router.add_get("/auth/telegram", login)
    app.router.add_get("/auth/telegram/callback", callback)
    app.router.add_get("/api/session", session_info)
    app.router.add_post("/auth/logout", logout)
    app.router.add_get("/pwa/{name}", public_file)
