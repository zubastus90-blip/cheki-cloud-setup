#!/usr/bin/env python3
"""Phone-friendly Cloud Shell setup for Cheki Firebase and Gemini."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORT = 8080
MAX_INDEX = 40
PACKAGE = "ru.cheki"
SERVICES = [
    "cloudresourcemanager.googleapis.com",
    "firebase.googleapis.com",
    "serviceusage.googleapis.com",
    "firestore.googleapis.com",
    "firebaserules.googleapis.com",
    "identitytoolkit.googleapis.com",
    "generativelanguage.googleapis.com",
    "apikeys.googleapis.com",
]

STATE = {
    "running": False,
    "progress": "",
    "error": "",
    "payload": "",
    "needTerms": False,
    "audienceUrl": "",
    "projectId": "",
}
LOCK = threading.Lock()
QUOTA_PROJECT = None


class SetupError(Exception):
    def __init__(self, message: str, need_terms: bool = False):
        super().__init__(message)
        self.need_terms = need_terms


def set_state(**kwargs):
    with LOCK:
        STATE.update(kwargs)


def log(text: str):
    print(f"[cheki] {text}", flush=True)


def progress(text: str):
    log(text)
    set_state(progress=text)


def gcloud(*args: str) -> str:
    try:
        result = subprocess.run(
            ["gcloud", *args],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as error:
        raise SetupError(
            "В Cloud Shell нет команды gcloud. Откройте обычный Cloud Shell, не Ephemeral Mode."
        ) from error
    except OSError as error:
        raise SetupError(f"Не удалось запустить gcloud: {error}") from error
    if result.returncode != 0:
        raise SetupError((result.stderr or result.stdout or "gcloud error").strip())
    return (result.stdout or "").strip()


def expected_email() -> str:
    return (os.environ.get("CHEKI_EMAIL") or "").strip()


def expected_sha() -> str:
    return (os.environ.get("CHEKI_SHA") or "").strip()


def preview_url(port: int = PORT) -> str:
    host = (os.environ.get("WEB_HOST") or "").strip()
    if not host:
        return ""
    return f"https://{port}-{host}"


def account_email() -> str:
    try:
        value = gcloud("config", "get-value", "account")
    except SetupError:
        return ""
    if value.lower() in ("", "(unset)", "unset", "none"):
        return ""
    return value


def ensure_assets():
    html = ROOT / "index.html"
    rules = ROOT / "firestore.rules"
    if not html.exists() or html.read_text(encoding="utf-8") != INDEX_HTML:
        html.write_text(INDEX_HTML, encoding="utf-8")
    if not rules.exists() or rules.read_text(encoding="utf-8") != FIRESTORE_RULES:
        rules.write_text(FIRESTORE_RULES, encoding="utf-8")


def access_token() -> str:
    try:
        token = gcloud("auth", "print-access-token")
    except SetupError as error:
        detail = str(error).strip()
        hint = (
            "Если в шапке Cloud Shell виден бейдж EPHEMERAL, откройте Cloud Shell из Чеки заново: "
            "для доступа Google нужен обычный режим."
        )
        if detail:
            raise SetupError(f"Cloud Shell не выдал доступ Google: {detail}. {hint}") from error
        raise SetupError(f"Cloud Shell не выдал доступ Google. Подтвердите Authorize и повторите. {hint}") from error
    if not token:
        raise SetupError("Cloud Shell не выдал доступ Google. Подтвердите Authorize и повторите.")
    return token


def request(method: str, token: str, url: str, body=None, allow_404=False, allow_409=False):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if QUOTA_PROJECT:
        headers["X-Goog-User-Project"] = QUOTA_PROJECT
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            raw = response.read().decode("utf-8") or "{}"
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", "replace")
        if error.code == 404 and allow_404:
            return None
        if error.code == 409:
            raise FileExistsError(raw)
        message = raw
        try:
            parsed = json.loads(raw)
            message = parsed.get("error", {}).get("message") or raw
        except Exception:
            pass
        need_terms = error.code in (401, 403) and any(
            marker in (message or "").lower()
            for marker in (
                "permission",
                "terms",
                "tos",
                "firebase",
                "caller does not have",
            )
        )
        raise SetupError(message or f"Cloud ответил {error.code}", need_terms=need_terms) from error


def get(token, url, allow_404=False):
    return request("GET", token, url, allow_404=allow_404)


def post(token, url, body, allow_409=False):
    return request("POST", token, url, body, allow_409=allow_409)


def patch(token, url, body):
    return request("PATCH", token, url, body)


def delete(token, url):
    return request("DELETE", token, url, allow_404=True)


def wait_operation(token: str, operation: dict, prefix: str):
    if not isinstance(operation, dict):
        return operation
    name = str(operation.get("name") or "")
    if operation.get("done") or "DONE_OPERATION" in name:
        if operation.get("error"):
            raise SetupError(str(operation["error"]))
        return operation.get("response") or operation
    if not name.startswith("operations/") and operation.get("done", True) and "operations" not in operation:
        if operation.get("error"):
            raise SetupError(str(operation["error"]))
        return operation
    if not name:
        return operation
    for attempt in range(80):
        current = get(token, prefix + name.lstrip("/"))
        if current.get("done"):
            if current.get("error"):
                raise SetupError(str(current["error"]))
            return current.get("response") or current
        time.sleep(min(1.5 + attempt * 0.15, 4))
    raise SetupError("Операция Google заняла слишком много времени")


def project_id(index: int) -> str:
    return f"cheki{index}"


def display_name(index: int) -> str:
    return "cheki" if index <= 1 else f"cheki{index}"


def project_index(value: str):
    if not value.startswith("cheki"):
        return None
    suffix = value[5:]
    return int(suffix) if suffix.isdigit() and int(suffix) >= 1 else None


def owns_active(token: str, pid: str) -> bool:
    body = get(token, f"https://cloudresourcemanager.googleapis.com/v3/projects/{pid}", allow_404=True)
    if not body:
        return False
    state = body.get("state") or ""
    return state in ("", "ACTIVE")


def find_cheki_project(token: str):
    found = []
    try:
        firebase = get(token, "https://firebase.googleapis.com/v1beta1/projects?pageSize=100", allow_404=True) or {}
        for item in firebase.get("results") or []:
            pid = item.get("projectId") or ""
            if project_index(pid) and owns_active(token, pid):
                found.append(pid)
    except SetupError:
        pass
    try:
        search = get(token, "https://cloudresourcemanager.googleapis.com/v3/projects:search?pageSize=100", allow_404=True) or {}
        for item in search.get("projects") or []:
            pid = item.get("projectId") or ""
            state = item.get("state") or ""
            if project_index(pid) and state in ("", "ACTIVE"):
                found.append(pid)
    except SetupError:
        pass
    if not found:
        for index in range(1, MAX_INDEX + 1):
            pid = project_id(index)
            try:
                if owns_active(token, pid):
                    found.append(pid)
            except SetupError:
                pass
    unique = sorted(set(found), key=lambda value: project_index(value) or 999)
    return unique[0] if unique else None


def create_cloud_project(token: str) -> str:
    global QUOTA_PROJECT
    progress("Создаём проект Google Cloud")
    last_error = ""
    for index in range(1, MAX_INDEX + 1):
        pid = project_id(index)
        try:
            operation = post(
                token,
                "https://cloudresourcemanager.googleapis.com/v3/projects",
                {"projectId": pid, "displayName": display_name(index)},
            )
            wait_operation(token, operation, "https://cloudresourcemanager.googleapis.com/v3/")
            return pid
        except FileExistsError:
            if owns_active(token, pid):
                return pid
            last_error = pid
        except SetupError as error:
            if owns_active(token, pid):
                return pid
            message = str(error)
            last_error = message
            if "already exists" in message.lower() or "already in use" in message.lower():
                continue
            raise
    raise SetupError("Не удалось подобрать свободное имя проекта cheki. " + last_error)


def enable_service(token: str, pid: str, service: str):
    operation = post(
        token,
        f"https://serviceusage.googleapis.com/v1/projects/{pid}/services/{service}:enable",
        {},
    )
    wait_operation(token, operation, "https://serviceusage.googleapis.com/v1/")


def enable_services(token: str, pid: str):
    global QUOTA_PROJECT
    progress("Включаем сервисы Firebase")
    QUOTA_PROJECT = None
    enable_service(token, pid, "serviceusage.googleapis.com")
    enabled = set()
    listed = get(
        token,
        f"https://serviceusage.googleapis.com/v1/projects/{pid}/services?filter=state:ENABLED&pageSize=200",
        allow_404=True,
    ) or {}
    for item in listed.get("services") or []:
        name = ((item.get("config") or {}).get("name") or item.get("name") or "").split("/")[-1]
        if name:
            enabled.add(name)
    for service in SERVICES:
        if service not in enabled:
            enable_service(token, pid, service)
    QUOTA_PROJECT = pid


def firebase_ready(token: str, pid: str) -> bool:
    body = get(token, f"https://firebase.googleapis.com/v1beta1/projects/{pid}", allow_404=True)
    return bool(body and (body.get("projectId") or body.get("name")))


def add_firebase(token: str, pid: str):
    progress("Подключаем Firebase")
    if firebase_ready(token, pid):
        return
    try:
        operation = post(token, f"https://firebase.googleapis.com/v1beta1/projects/{pid}:addFirebase", {})
        wait_operation(token, operation, "https://firebase.googleapis.com/v1beta1/")
    except FileExistsError:
        return
    except SetupError as error:
        if "already exists" in str(error).lower():
            return
        if error.need_terms or "permission" in str(error).lower():
            raise SetupError(
                "Этот Google-аккаунт ещё не принял условия Firebase. Откройте условия, нажмите Accept и повторите.",
                need_terms=True,
            ) from error
        raise


def has_database(token: str, pid: str) -> bool:
    return get(token, f"https://firestore.googleapis.com/v1/projects/{pid}/databases/(default)", allow_404=True) is not None


def deploy_rules(token: str, pid: str):
    progress("Загружаем правила доступа")
    rules = (ROOT / "firestore.rules").read_text(encoding="utf-8")
    ruleset = post(
        token,
        f"https://firebaserules.googleapis.com/v1/projects/{pid}/rulesets",
        {"source": {"files": [{"name": "firestore.rules", "content": rules}]}},
    )
    release_name = f"projects/{pid}/releases/cloud.firestore"
    try:
        post(
            token,
            f"https://firebaserules.googleapis.com/v1/projects/{pid}/releases",
            {"name": release_name, "rulesetName": ruleset["name"]},
        )
    except FileExistsError:
        patch(
            token,
            f"https://firebaserules.googleapis.com/v1/{release_name}",
            {"release": {"name": release_name, "rulesetName": ruleset["name"]}},
        )
    except SetupError as error:
        if "already exists" not in str(error).lower():
            raise
        patch(
            token,
            f"https://firebaserules.googleapis.com/v1/{release_name}",
            {"release": {"name": release_name, "rulesetName": ruleset["name"]}},
        )


def android_app_name(token: str, pid: str):
    body = get(token, f"https://firebase.googleapis.com/v1beta1/projects/{pid}/androidApps", allow_404=True) or {}
    for app in body.get("apps") or []:
        if app.get("packageName") == PACKAGE:
            return app.get("name")
    return None


def ensure_android_app(token: str, pid: str) -> str:
    existing = android_app_name(token, pid)
    if existing:
        return existing
    try:
        operation = post(
            token,
            f"https://firebase.googleapis.com/v1beta1/projects/{pid}/androidApps",
            {"displayName": "cheki", "packageName": PACKAGE},
        )
        created = wait_operation(token, operation, "https://firebase.googleapis.com/v1beta1/") or {}
    except FileExistsError:
        created = {}
    return created.get("name") or android_app_name(token, pid) or (_ for _ in ()).throw(SetupError("Не удалось зарегистрировать приложение"))


def parse_sha(raw: str):
    text = raw or ""
    sha1 = ""
    sha256 = ""
    match1 = re.search(r"SHA-?1\s*=\s*([0-9A-Fa-f:]{40,})", text, re.I)
    match256 = re.search(r"SHA-?256\s*=\s*([0-9A-Fa-f:]{64,})", text, re.I)
    if match1:
        sha1 = match1.group(1).replace(":", "")
    if match256:
        sha256 = match256.group(1).replace(":", "")
    if sha1 and sha256:
        return sha1.lower(), sha256.lower()
    for line in text.replace(",", "\n").splitlines():
        compact = line.strip().replace(":", "").replace(" ", "")
        if len(compact) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in compact):
            sha1 = sha1 or compact
        elif len(compact) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in compact):
            sha256 = sha256 or compact
    return sha1.lower(), sha256.lower()


def post_sha(token: str, app_name: str, digest: str, cert_type: str):
    if not digest:
        return
    try:
        post(
            token,
            f"https://firebase.googleapis.com/v1beta1/{app_name}/sha",
            {"shaHash": digest, "certType": cert_type},
        )
    except FileExistsError:
        return
    except SetupError as error:
        if "already exists" not in str(error).lower():
            raise


def add_signing_sha(token: str, app_name: str, sha1: str, sha256: str):
    if not sha1:
        raise SetupError("Вставьте SHA-1 приложения из буфера Чеки")
    post_sha(token, app_name, sha1, "SHA_1")
    post_sha(token, app_name, sha256, "SHA_256")
    listed = get(token, f"https://firebase.googleapis.com/v1beta1/{app_name}/sha", allow_404=True) or {}
    hashes = [
        (item.get("shaHash") or "").replace(":", "").lower()
        for item in listed.get("certificates") or []
    ]
    if sha1 not in hashes:
        raise SetupError("Не удалось зарегистрировать SHA-1 приложения")


def web_app_id(token: str, pid: str):
    body = get(token, f"https://firebase.googleapis.com/v1beta1/projects/{pid}/webApps", allow_404=True) or {}
    apps = body.get("apps") or []
    return (apps[0].get("appId") if apps else "") or None


def ensure_web_app(token: str, pid: str) -> str:
    existing = web_app_id(token, pid)
    if existing:
        return existing
    try:
        operation = post(
            token,
            f"https://firebase.googleapis.com/v1beta1/projects/{pid}/webApps",
            {"displayName": "cheki"},
        )
        created = wait_operation(token, operation, "https://firebase.googleapis.com/v1beta1/") or {}
    except FileExistsError:
        created = {}
    return created.get("appId") or web_app_id(token, pid) or (_ for _ in ()).throw(SetupError("Не удалось зарегистрировать веб-приложение Firebase"))


def enable_google_sign_in(token: str, pid: str, email: str, force=False):
    existing = get(
        token,
        f"https://identitytoolkit.googleapis.com/admin/v2/projects/{pid}/defaultSupportedIdpConfigs/google.com",
        allow_404=True,
    ) or {}
    if existing.get("clientId") and not force:
        return
    web_id = ensure_web_app(token, pid)
    provider_config = {"publicDisplayName": "cheki"}
    if email:
        provider_config["customerSupportEmail"] = email
    operation = post(
        token,
        "https://firebase.googleapis.com/v1alpha/firebase:provisionFirebaseApp",
        {
            "parent": f"projects/{pid}",
            "appNamespace": web_id,
            "webInput": {},
            "firebaseAuthInput": {
                "googleSigninProviderMode": "PROVIDER_ENABLED",
                "googleSigninProviderConfig": provider_config,
            },
        },
    )
    wait_operation(token, operation, "https://firebase.googleapis.com/v1beta1/")
    created = get(
        token,
        f"https://identitytoolkit.googleapis.com/admin/v2/projects/{pid}/defaultSupportedIdpConfigs/google.com",
        allow_404=True,
    ) or {}
    if not created.get("clientId"):
        raise SetupError("Firebase не включил вход Google")


def has_android_oauth(token: str, app_name: str) -> bool:
    raw = get(token, f"https://firebase.googleapis.com/v1beta1/{app_name}/config", allow_404=True) or {}
    contents = raw.get("configFileContents") or ""
    return 1 in oauth_types(contents)


def wait_for_android_oauth(token: str, app_name: str, attempts: int) -> bool:
    for attempt in range(attempts):
        if has_android_oauth(token, app_name):
            return True
        time.sleep(min(1.5 + attempt * 0.2, 4))
    return has_android_oauth(token, app_name)


def recreate_sha1(token: str, app_name: str, sha1: str):
    if not sha1:
        return
    listed = get(token, f"https://firebase.googleapis.com/v1beta1/{app_name}/sha", allow_404=True) or {}
    for item in listed.get("certificates") or []:
        if (item.get("shaHash") or "").replace(":", "").lower() != sha1:
            continue
        name = item.get("name") or ""
        if name:
            try:
                delete(token, f"https://firebase.googleapis.com/v1beta1/{name}")
            except Exception:
                pass
    time.sleep(1.5)
    post_sha(token, app_name, sha1, "SHA_1")


def refresh_google_sign_in(token: str, pid: str, email: str):
    try:
        patch(
            token,
            f"https://identitytoolkit.googleapis.com/admin/v2/projects/{pid}/defaultSupportedIdpConfigs/google.com?updateMask=enabled",
            {"enabled": False},
        )
    except Exception:
        pass
    time.sleep(1.5)
    enable_google_sign_in(token, pid, email, force=True)


def ensure_android_oauth(token: str, pid: str, app_name: str, email: str, sha1: str):
    if has_android_oauth(token, app_name):
        return
    progress("Обновляем ключ входа Google")
    recreate_sha1(token, app_name, sha1)
    if wait_for_android_oauth(token, app_name, 4):
        return
    refresh_google_sign_in(token, pid, email)
    if not wait_for_android_oauth(token, app_name, 8):
        raise SetupError("Google ещё не создал ключ входа для этого приложения. Подождите и нажмите Повторить.")


def decode_config(contents: str) -> dict:
    trimmed = (contents or "").strip()
    if trimmed.startswith("{"):
        return json.loads(trimmed)
    return json.loads(base64.b64decode(trimmed).decode("utf-8"))


def oauth_types(contents: str):
    try:
        decoded = decode_config(contents)
        clients = (((decoded.get("client") or [{}])[0]).get("oauth_client")) or []
        return [item.get("client_type") for item in clients]
    except Exception:
        return []


def parse_google_services(contents: str) -> dict:
    decoded = decode_config(contents)
    client = (decoded.get("client") or [{}])[0]
    web_client = ""
    for item in client.get("oauth_client") or []:
        if item.get("client_type") == 3:
            web_client = item.get("client_id") or ""
    if not web_client:
        other = (
            (((client.get("services") or [{}])[0]).get("appinvite_service") or {}).get("other_platform_oauth_client")
            or []
        )
        for item in other:
            if item.get("client_type") == 3:
                web_client = item.get("client_id") or ""
    return {
        "projectId": (decoded.get("project_info") or {}).get("project_id") or "",
        "appId": ((client.get("client_info") or {}).get("mobilesdk_app_id")) or "",
        "apiKey": (((client.get("api_key") or [{}])[0]).get("current_key")) or "",
        "webClientId": web_client,
        "oauthTypes": oauth_types(contents),
    }


def read_config(token: str, app_name: str) -> dict:
    last = {}
    for attempt in range(12):
        raw = get(token, f"https://firebase.googleapis.com/v1beta1/{app_name}/config") or {}
        last = parse_google_services(raw.get("configFileContents") or "")
        if last.get("webClientId") and 1 in last.get("oauthTypes", []):
            return last
        time.sleep(min(1.5 + attempt * 0.2, 4))
    if not last.get("webClientId"):
        raise SetupError("Firebase не выдал ключ входа Google. Откройте консоль и включите вход Google.")
    if 1 not in last.get("oauthTypes", []):
        raise SetupError("Google ещё не создал ключ входа для этого приложения. Подождите и нажмите ещё раз.")
    return last


def api_key_live(api_key: str) -> bool:
    if not api_key:
        return False
    req = urllib.request.Request(
        f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={api_key}",
        data=b'{"returnSecureToken":true}',
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        raw = error.read().decode("utf-8", "replace")
    lowered = raw.lower()
    return "api key expired" not in lowered and "api key not valid" not in lowered


def restore_deleted_keys(token: str, pid: str):
    body = get(
        token,
        f"https://apikeys.googleapis.com/v2/projects/{pid}/locations/global/keys?showDeleted=true",
        allow_404=True,
    ) or {}
    for item in body.get("keys") or []:
        name = item.get("name") or ""
        display = item.get("displayName") or ""
        if not name or not item.get("deleteTime"):
            continue
        if "android key" not in display.lower() and "browser key" not in display.lower():
            continue
        try:
            operation = post(token, f"https://apikeys.googleapis.com/v2/{name}:undelete", {})
            wait_operation(token, operation, "https://apikeys.googleapis.com/v2/")
        except Exception:
            pass
    time.sleep(2)


def create_firebase_api_key(token: str, pid: str) -> str:
    operation = post(
        token,
        f"https://apikeys.googleapis.com/v2/projects/{pid}/locations/global/keys",
        {"displayName": "cheki-firebase"},
    )
    done = wait_operation(token, operation, "https://apikeys.googleapis.com/v2/") or operation
    name = done.get("name") or ((done.get("response") or {}).get("name") or "")
    if "/keys/" not in name:
        name = (done.get("response") or {}).get("name") or ""
    if not name:
        raise SetupError("Не удалось восстановить ключ Firebase")
    key_body = get(token, f"https://apikeys.googleapis.com/v2/{name}/keyString") or {}
    key = key_body.get("keyString") or ""
    if not key:
        raise SetupError("Firebase не выдал ключ приложения")
    return key


def ensure_live_api_key(token: str, pid: str, app_name: str) -> dict:
    config = read_config(token, app_name)
    if api_key_live(config.get("apiKey") or ""):
        return config
    restore_deleted_keys(token, pid)
    config = read_config(token, app_name)
    if api_key_live(config.get("apiKey") or ""):
        return config
    config["apiKey"] = create_firebase_api_key(token, pid)
    return config


def find_gemini_key(token: str, pid: str):
    body = get(
        token,
        f"https://apikeys.googleapis.com/v2/projects/{pid}/locations/global/keys",
        allow_404=True,
    ) or {}
    keys = body.get("keys") or []
    for item in keys:
        name = item.get("name") or ""
        display = item.get("displayName") or ""
        if not name:
            continue
        if display.lower() == "cheki" or "gemini" in display.lower():
            key_body = get(token, f"https://apikeys.googleapis.com/v2/{name}/keyString", allow_404=True) or {}
            if key_body.get("keyString"):
                return key_body["keyString"]
    if len(keys) == 1 and keys[0].get("name"):
        key_body = get(token, f"https://apikeys.googleapis.com/v2/{keys[0]['name']}/keyString", allow_404=True) or {}
        return key_body.get("keyString")
    return None


def create_gemini_key(token: str, pid: str) -> str:
    operation = post(
        token,
        f"https://apikeys.googleapis.com/v2/projects/{pid}/locations/global/keys",
        {
            "displayName": "cheki",
            "restrictions": {"apiTargets": [{"service": "generativelanguage.googleapis.com"}]},
        },
    )
    done = wait_operation(token, operation, "https://apikeys.googleapis.com/v2/") or operation
    name = done.get("name") or ((done.get("response") or {}).get("name") or "")
    if "/keys/" not in name:
        name = (done.get("response") or {}).get("name") or ""
    if not name:
        raise SetupError("Не удалось создать ключ Gemini")
    key_body = get(token, f"https://apikeys.googleapis.com/v2/{name}/keyString") or {}
    key = key_body.get("keyString") or ""
    if not key:
        raise SetupError("Gemini не выдал ключ")
    return key


def ensure_gemini_key(token: str, pid: str) -> str:
    global QUOTA_PROJECT
    progress("Включаем Gemini")
    previous_quota = QUOTA_PROJECT
    QUOTA_PROJECT = None
    try:
        enable_service(token, pid, "serviceusage.googleapis.com")
        enable_service(token, pid, "generativelanguage.googleapis.com")
        enable_service(token, pid, "apikeys.googleapis.com")
    finally:
        QUOTA_PROJECT = previous_quota or pid
    progress("Ищем ключ Gemini")
    existing = find_gemini_key(token, pid)
    if existing:
        return existing
    progress("Создаём ключ Gemini")
    return create_gemini_key(token, pid)


def encode_payload(data: dict) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return "cheki2." + encoded


def prepare_owner(token: str, email: str, sha_raw: str) -> dict:
    global QUOTA_PROJECT
    sha1, sha256 = parse_sha(sha_raw)
    progress("Ищем базу этого аккаунта")
    pid = find_cheki_project(token)
    if not pid:
        pid = create_cloud_project(token)
    enable_services(token, pid)
    add_firebase(token, pid)
    progress("Проверяем базу")
    if not has_database(token, pid):
        progress("Создаём базу")
        try:
            operation = post(
                token,
                f"https://firestore.googleapis.com/v1/projects/{pid}/databases?databaseId=(default)",
                {"type": "FIRESTORE_NATIVE", "locationId": "eur3"},
            )
            wait_operation(token, operation, "https://firestore.googleapis.com/v1/")
        except FileExistsError:
            pass
    deploy_rules(token, pid)
    progress("Регистрируем приложение")
    app_name = ensure_android_app(token, pid)
    add_signing_sha(token, app_name, sha1, sha256)
    progress("Включаем вход Google")
    enable_google_sign_in(token, pid, email)
    ensure_android_oauth(token, pid, app_name, email, sha1)
    progress("Получаем ключи проекта")
    config = ensure_live_api_key(token, pid, app_name)
    gemini = ensure_gemini_key(token, pid)
    return {
        "mode": "owner",
        "projectId": config["projectId"],
        "apiKey": config["apiKey"],
        "appId": config["appId"],
        "webClientId": config["webClientId"],
        "geminiKey": gemini,
    }


def prepare_gemini(token: str) -> dict:
    global QUOTA_PROJECT
    progress("Ищем проект ключа Gemini")
    pid = find_cheki_project(token)
    if not pid:
        pid = create_cloud_project(token)
        enable_services(token, pid)
    else:
        QUOTA_PROJECT = pid
    gemini = ensure_gemini_key(token, pid)
    return {"mode": "gemini", "geminiKey": gemini, "projectId": pid}


def run_setup(mode: str, sha_raw: str):
    global QUOTA_PROJECT
    QUOTA_PROJECT = None
    set_state(running=True, progress="Готовим доступ Google", error="", payload="", needTerms=False, audienceUrl="", projectId="")
    log(f"Старт настройки: режим={mode}")
    try:
        token = access_token()
        email = account_email()
        wanted = expected_email()
        log(f"Аккаунт Cloud Shell: {email or 'неизвестен'}")
        log(f"Почта из Чеки: {wanted or 'не задана'}")
        if wanted and email and wanted.lower() != email.lower():
            raise SetupError(
                f"Cloud Shell открыт как {email}, а в Чеки выбрана почта {wanted}. Выйдите из другой почты и откройте Cloud Shell снова."
            )
        if mode == "gemini":
            result = prepare_gemini(token)
        else:
            result = prepare_owner(token, email, sha_raw or expected_sha())
        project = result.get("projectId") or ""
        audience = f"https://console.cloud.google.com/auth/audience?project={project}" if project else ""
        payload = encode_payload(result)
        log(f"Облако готово: project={project or '-'} payload={payload[:24]}...")
        set_state(
            running=False,
            progress="Облако готово. Нажмите «Вернуться в приложение».",
            payload=payload,
            audienceUrl=audience,
            projectId=project,
        )
    except SetupError as error:
        log(f"Ошибка настройки: {error}")
        set_state(running=False, error=str(error), needTerms=error.need_terms, progress="")
    except FileExistsError:
        log("Ошибка настройки: облако уже частично создано")
        set_state(running=False, error="Облако уже частично создано. Нажмите Повторить.", progress="")
    except Exception as error:
        log(f"Ошибка настройки: {error}")
        set_state(running=False, error=str(error), progress="")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def send_json(self, payload, code=200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/api/account"):
            self.send_json({
                "account": account_email(),
                "expected": expected_email(),
                "sha": expected_sha(),
            })
            return
        if self.path.startswith("/api/status"):
            with LOCK:
                self.send_json(dict(STATE))
            return
        path = ROOT / "index.html"
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if not self.path.startswith("/api/start"):
            self.send_json({"error": "unknown"}, 404)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        with LOCK:
            if STATE["running"]:
                self.send_json(dict(STATE))
                return
        thread = threading.Thread(
            target=run_setup,
            args=(body.get("mode") or "owner", body.get("sha") or ""),
            daemon=True,
        )
        thread.start()
        time.sleep(0.2)
        with LOCK:
            self.send_json(dict(STATE))


INDEX_HTML = '<!DOCTYPE html>\n<html lang="ru">\n<head>\n  <meta charset="utf-8">\n  <meta name="viewport" content="width=device-width, initial-scale=1">\n  <title>Подготовка облака Чеки</title>\n  <style>\n    :root { color-scheme: light; }\n    body {\n      margin: 0;\n      font-family: sans-serif;\n      background: #f6f3ee;\n      color: #1d1b16;\n    }\n    main {\n      max-width: 520px;\n      margin: 0 auto;\n      padding: 20px 16px 40px;\n    }\n    h1 { font-size: 1.6rem; margin: 0 0 12px; }\n    p, label { font-size: 1.05rem; line-height: 1.4; }\n    .card {\n      background: #fff;\n      border-radius: 16px;\n      padding: 16px;\n      margin: 12px 0;\n      box-shadow: 0 1px 4px rgba(0,0,0,.08);\n    }\n    .muted { color: #5c574c; }\n    input, textarea, select {\n      width: 100%;\n      box-sizing: border-box;\n      font-size: 1rem;\n      padding: 12px;\n      margin-top: 6px;\n      border: 1px solid #c9c2b4;\n      border-radius: 10px;\n    }\n    button {\n      width: 100%;\n      font-size: 1.15rem;\n      padding: 16px;\n      margin-top: 12px;\n      border: 0;\n      border-radius: 12px;\n      background: #2f6f4e;\n      color: #fff;\n    }\n    button.secondary { background: #ece7dc; color: #1d1b16; }\n    button:disabled { opacity: .55; }\n    .error { color: #9b2c2c; }\n    a { color: #1d4f91; }\n    #progress { white-space: pre-wrap; }\n    #back {\n      position: sticky;\n      bottom: 12px;\n    }\n  </style>\n</head>\n<body>\n  <main>\n    <h1>Подготовка облака</h1>\n    <p class="muted">Эта страница создаёт базу Firebase и ключ Gemini в вашем аккаунте Google. Приложение Чеки само облако не создаёт.</p>\n\n    <div class="card">\n      <div>Аккаунт Cloud Shell</div>\n      <strong id="account">Проверяем…</strong>\n      <p class="muted" id="expected">Почта должна совпадать с почтой, выбранной в Чеки.</p>\n    </div>\n\n    <div class="card">\n      <label>Режим\n        <select id="mode">\n          <option value="owner">Владелец: база семьи и ключ Gemini</option>\n          <option value="gemini">Второй телефон: только ключ Gemini</option>\n        </select>\n      </label>\n      <label>SHA-1 и SHA-256 из приложения\n        <textarea id="sha" rows="4" placeholder="Вставьте текст из буфера Чеки"></textarea>\n      </label>\n      <button id="paste" class="secondary" type="button">Вставить из буфера</button>\n      <button id="start" type="button">Подготовить облако</button>\n      <p id="progress" class="muted"></p>\n      <p id="error" class="error"></p>\n      <p id="terms" hidden>\n        Firebase просит принять условия.\n        <a href="https://firebase.google.com/terms" target="_blank" rel="noopener">Открыть условия Firebase</a>\n      </p>\n      <p id="audience" hidden>\n        Опубликуйте доступ Google, иначе вход может отозваться через 7 дней.\n        <a id="audienceLink" href="#" target="_blank" rel="noopener">Открыть Audience</a>\n      </p>\n      <button id="retry" class="secondary" type="button" hidden>Повторить</button>\n      <button id="back" type="button" hidden>Вернуться в приложение</button>\n    </div>\n  </main>\n  <script>\n    const accountEl = document.getElementById(\'account\');\n    const modeEl = document.getElementById(\'mode\');\n    const shaEl = document.getElementById(\'sha\');\n    const progressEl = document.getElementById(\'progress\');\n    const errorEl = document.getElementById(\'error\');\n    const termsEl = document.getElementById(\'terms\');\n    const audienceEl = document.getElementById(\'audience\');\n    const audienceLink = document.getElementById(\'audienceLink\');\n    const startBtn = document.getElementById(\'start\');\n    const retryBtn = document.getElementById(\'retry\');\n    const backBtn = document.getElementById(\'back\');\n    let payload = \'\';\n    let timer = null;\n    let pollFailures = 0;\n\n    async function loadAccount() {\n      try {\n        const response = await fetch(\'/api/account\');\n        const data = await response.json();\n        accountEl.textContent = data.account || \'Не удалось узнать почту\';\n        if (data.expected) {\n          document.getElementById(\'expected\').textContent = \'В Чеки выбрана почта \' + data.expected;\n          if (data.account && data.account.toLowerCase() !== data.expected.toLowerCase()) {\n            errorEl.textContent = \'Cloud Shell открыт другой почтой. Вернитесь в Чеки и откройте Cloud Shell снова.\';\n            startBtn.disabled = true;\n          }\n        }\n        if (data.sha && !shaEl.value.trim()) {\n          shaEl.value = data.sha;\n        }\n      } catch (error) {\n        accountEl.textContent = \'Ошибка соединения со страницей\';\n      }\n    }\n\n    function looksLikeSha(text) {\n      const value = (text || \'\').toUpperCase();\n      return value.includes(\'SHA1\') || value.includes(\'SHA-1\') || value.includes(\'CHEKI-SHA\');\n    }\n\n    async function pasteSha() {\n      try {\n        const text = await navigator.clipboard.readText();\n        if (!looksLikeSha(text)) {\n          errorEl.textContent = \'В буфере нет SHA. Нажмите в Чеки «Скопировать SHA» и вернитесь сюда.\';\n          return;\n        }\n        shaEl.value = text;\n        errorEl.textContent = \'\';\n      } catch (error) {\n        errorEl.textContent = \'Не удалось прочитать буфер. Вставьте SHA вручную.\';\n      }\n    }\n\n    function showStatus(data) {\n      progressEl.textContent = data.progress || \'\';\n      errorEl.textContent = data.error || \'\';\n      termsEl.hidden = !data.needTerms;\n      retryBtn.hidden = !(data.needTerms || data.error);\n      if (data.audienceUrl) {\n        audienceEl.hidden = false;\n        audienceLink.href = data.audienceUrl;\n      }\n      if (data.payload) {\n        payload = data.payload;\n        backBtn.hidden = false;\n        startBtn.disabled = false;\n        backBtn.scrollIntoView({ behavior: \'smooth\', block: \'center\' });\n      }\n    }\n\n    async function poll() {\n      try {\n        const response = await fetch(\'/api/status\');\n        if (!response.ok) {\n          throw new Error(\'HTTP \' + response.status);\n        }\n        const data = await response.json();\n        pollFailures = 0;\n        showStatus(data);\n        if (data.running) {\n          timer = setTimeout(poll, 1000);\n        } else {\n          startBtn.disabled = false;\n        }\n      } catch (error) {\n        pollFailures += 1;\n        if (pollFailures <= 3) {\n          timer = setTimeout(poll, 2000);\n          return;\n        }\n        errorEl.textContent = \'Потеряна связь со страницей настройки. Нажмите «Повторить».\';\n        retryBtn.hidden = false;\n        startBtn.disabled = false;\n      }\n    }\n\n    async function start() {\n      if (timer) {\n        clearTimeout(timer);\n        timer = null;\n      }\n      pollFailures = 0;\n      errorEl.textContent = \'\';\n      startBtn.disabled = true;\n      retryBtn.hidden = true;\n      backBtn.hidden = true;\n      try {\n        const response = await fetch(\'/api/start\', {\n          method: \'POST\',\n          headers: { \'Content-Type\': \'application/json\' },\n          body: JSON.stringify({ mode: modeEl.value, sha: shaEl.value }),\n        });\n        if (!response.ok) {\n          throw new Error(\'HTTP \' + response.status);\n        }\n        const data = await response.json();\n        showStatus(data);\n        poll();\n      } catch (error) {\n        errorEl.textContent = \'Не удалось запустить настройку. Проверьте Cloud Shell и нажмите «Повторить».\';\n        retryBtn.hidden = false;\n        startBtn.disabled = false;\n      }\n    }\n\n    async function returnToApp() {\n      if (!payload) return;\n      try {\n        await navigator.clipboard.writeText(payload);\n        window.location.href = \'cheki://setup\';\n      } catch (error) {\n        errorEl.textContent = \'Не удалось скопировать автоматически. Скопируйте код вручную и вставьте в Чеки: \' + payload;\n      }\n    }\n\n    document.getElementById(\'paste\').onclick = pasteSha;\n    startBtn.onclick = start;\n    retryBtn.onclick = start;\n    backBtn.onclick = returnToApp;\n    loadAccount();\n  </script>\n</body>\n</html>\n'

FIRESTORE_RULES = "rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n    function signedIn() {\n      return request.auth != null;\n    }\n\n    function familyData(familyId) {\n      return get(/databases/$(database)/documents/families/$(familyId)).data;\n    }\n\n    function isMember(familyId) {\n      return signedIn()\n        && request.auth.uid in familyData(familyId).memberUids;\n    }\n\n    function isJoiningSelf() {\n      return signedIn()\n        && resource.data.memberUids is list\n        && request.resource.data.memberUids is list\n        && !(request.auth.uid in resource.data.memberUids)\n        && request.auth.uid in request.resource.data.memberUids\n        && request.resource.data.memberUids.hasAll(resource.data.memberUids)\n        && request.resource.data.memberUids.size() == resource.data.memberUids.size() + 1\n        && request.resource.data.ownerUid == resource.data.ownerUid\n        && request.resource.data.diff(resource.data).affectedKeys().hasOnly(['memberUids']);\n    }\n\n    match /families/{familyId} {\n      allow get: if signedIn();\n      allow list: if signedIn() && request.auth.uid in resource.data.memberUids;\n      allow create: if signedIn()\n        && request.resource.data.ownerUid == request.auth.uid\n        && request.resource.data.memberUids is list\n        && request.resource.data.memberUids.size() == 1\n        && request.auth.uid in request.resource.data.memberUids;\n      allow update: if (signedIn() && request.auth.uid in resource.data.memberUids)\n        || isJoiningSelf();\n      allow delete: if false;\n    }\n\n    match /families/{familyId}/{document=**} {\n      allow read, write: if isMember(familyId);\n    }\n\n    match /invites/{code} {\n      allow read: if signedIn();\n      allow create: if signedIn()\n        && request.resource.data.createdBy == request.auth.uid\n        && request.resource.data.familyId is string\n        && isMember(request.resource.data.familyId);\n      allow update, delete: if false;\n    }\n\n    match /users/{uid} {\n      allow read, write: if signedIn() && request.auth.uid == uid;\n    }\n  }\n}\n"

def ensure_output():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def page_alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=3) as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
    except Exception:
        return False
    return "running" in body and "progress" in body


def start_server():
    for port in range(PORT, PORT + 10):
        if page_alive(port):
            return None, port
        try:
            return ThreadingHTTPServer(("0.0.0.0", port), Handler), port
        except OSError:
            continue
    raise SetupError(
        f"Порты {PORT}-{PORT + 9} заняты. Закройте лишние процессы в Cloud Shell и запустите команду снова."
    )


def print_link(port: int):
    url = preview_url(port)
    if url:
        print("Откройте ссылку:")
        print(url)
    if port != PORT:
        print(f"Страница работает на порту {port}. В Web Preview выберите порт {port}.")
    else:
        print("Или нажмите Web Preview и выберите порт 8080.")
    print("После подготовки облака нажмите «Вернуться в приложение».")


def main():
    ensure_output()
    os.environ.setdefault("CLOUDSDK_CORE_DISABLE_PROMPTS", "1")
    try:
        ensure_assets()
        os.chdir(ROOT)
        server, port = start_server()
    except SetupError as error:
        print(f"[cheki] Ошибка запуска: {error}", flush=True)
        raise SystemExit(1)
    except OSError as error:
        print(f"[cheki] Ошибка запуска: {error}", flush=True)
        raise SystemExit(1)
    if server is None:
        log("Страница настройки уже запущена в этом Cloud Shell.")
        log("Если скрипт обновлялся, остановите старый запуск (Ctrl+C) и повторите команду.")
        print_link(port)
        return
    log("Страница настройки готова.")
    log(f"Аккаунт: {account_email() or 'неизвестен'}")
    log(f"Ожидаемая почта: {expected_email() or 'не задана'}")
    log(f"SHA из Чеки: {'есть' if expected_sha() else 'нет'}")
    print_link(port)
    server.serve_forever()


if __name__ == "__main__":
    main()
