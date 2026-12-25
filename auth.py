from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import argparse
import getpass
from datetime import datetime, timedelta
from pathlib import Path


PASSWORD_ROUNDS = 260_000
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")


class AuthStore:
    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _write(self, users: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(users, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    @staticmethod
    def hash_password(password: str) -> str:
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS)
        return "pbkdf2_sha256${}${}${}".format(
            PASSWORD_ROUNDS,
            base64.urlsafe_b64encode(salt).decode("ascii"),
            base64.urlsafe_b64encode(digest).decode("ascii"),
        )

    @staticmethod
    def verify_password(password: str, encoded: str) -> bool:
        try:
            algorithm, rounds, salt_text, digest_text = encoded.split("$", 3)
            if algorithm != "pbkdf2_sha256":
                return False
            salt = base64.urlsafe_b64decode(salt_text.encode("ascii"))
            expected = base64.urlsafe_b64decode(digest_text.encode("ascii"))
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(rounds))
            return hmac.compare_digest(actual, expected)
        except (ValueError, TypeError, UnicodeError):
            return False

    def create_user(self, username: str, password: str) -> None:
        username = username.strip()
        if not USERNAME_PATTERN.fullmatch(username):
            raise ValueError("用户名需为 2-32 位字母、数字、下划线、短横线或点号")
        if len(password) < 8:
            raise ValueError("密码至少需要 8 位")
        users = self._read()
        if username in users:
            raise ValueError("用户名已存在")
        users[username] = {"password": self.hash_password(password), "createdAt": datetime.now().isoformat(timespec="seconds")}
        self._write(users)

    def authenticate(self, username: str, password: str) -> bool:
        record = self._read().get(username.strip())
        return bool(record and self.verify_password(password, record.get("password", "")))

    def usernames(self) -> list[str]:
        return sorted(self._read())


class SessionStore:
    def __init__(self, max_age_hours: int = 24):
        self.max_age = timedelta(hours=max_age_hours)
        self.sessions: dict[str, tuple[str, datetime]] = {}

    def create(self, username: str) -> str:
        self.prune()
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (username, datetime.now() + self.max_age)
        return token

    def username(self, token: str | None) -> str | None:
        if not token:
            return None
        session = self.sessions.get(token)
        if not session:
            return None
        username, expires_at = session
        if expires_at <= datetime.now():
            self.sessions.pop(token, None)
            return None
        return username

    def delete(self, token: str | None) -> None:
        if token:
            self.sessions.pop(token, None)

    def prune(self) -> None:
        now = datetime.now()
        expired = [token for token, (_, expires_at) in self.sessions.items() if expires_at <= now]
        for token in expired:
            self.sessions.pop(token, None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="管理理财雷达白名单账号")
    parser.add_argument("action", choices=["add"], help="添加白名单账号")
    parser.add_argument("username", help="用户名")
    args = parser.parse_args()
    store = AuthStore(Path(__file__).resolve().parent / "data" / "users.json")
    first = getpass.getpass("密码（至少 8 位）：")
    second = getpass.getpass("再次输入密码：")
    if first != second:
        raise SystemExit("两次密码不一致")
    try:
        store.create_user(args.username, first)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(f"已添加白名单账号：{args.username}")
