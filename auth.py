from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

if os.name == "nt":
    import msvcrt
else:
    import fcntl


PASSWORD_ROUNDS = 260_000
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")


class RegistrationUnavailable(ValueError):
    pass


class AuthStore:
    def __init__(self, path: Path):
        self.path = path

    def _read(self, *, strict: bool = False) -> dict[str, dict]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if strict:
                raise OSError("无法读取白名单账号文件") from exc
            return {}
        if not isinstance(value, dict):
            if strict:
                raise OSError("白名单账号文件必须是 JSON 对象")
            return {}
        return value

    @contextmanager
    def _edit(self):
        # The CLI and the running HTTP server can both write this file.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(f"{self.path.name}.lock")
        with lock_path.open("a+b") as lock:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            users = self._read(strict=True)
            yield users
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f"{self.path.name}.", suffix=".tmp", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                try:
                    json.dump(users, handle, ensure_ascii=False, indent=2)
                    handle.close()
                    temporary.replace(self.path)
                finally:
                    handle.close()
                    temporary.unlink(missing_ok=True)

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

    @staticmethod
    def _valid_username(username: str) -> str:
        username = username.strip()
        if not USERNAME_PATTERN.fullmatch(username):
            raise ValueError("用户名需为 2-32 位字母、数字、下划线、短横线或点号")
        return username

    def _new_credentials(self, password: str) -> dict:
        if len(password) < 8:
            raise ValueError("密码至少需要 8 位")
        return {"password": self.hash_password(password), "createdAt": datetime.now().isoformat(timespec="seconds")}

    def allow_user(self, username: str) -> None:
        username = self._valid_username(username)
        with self._edit() as users:
            if username in users:
                raise ValueError("用户名已存在")
            users[username] = {}

    def create_user(self, username: str, password: str) -> None:
        username = self._valid_username(username)
        with self._edit() as users:
            if username in users:
                raise ValueError("用户名已存在")
            users[username] = self._new_credentials(password)

    def register_user(self, username: str, password: str) -> None:
        username = self._valid_username(username)
        with self._edit() as users:
            record = users.get(username)
            if not isinstance(record, dict) or record.get("password") not in (None, ""):
                raise RegistrationUnavailable("用户名未开放注册或已注册，请核对用户名")
            record.update(self._new_credentials(password))

    def authenticate(self, username: str, password: str) -> bool:
        record = self._read().get(username.strip())
        encoded = record.get("password") if isinstance(record, dict) else None
        return isinstance(encoded, str) and bool(encoded) and self.verify_password(password, encoded)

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
    parser.add_argument("action", choices=["add", "allow"], help="add 直接建号，allow 预留用户名供网页注册")
    parser.add_argument("username", help="用户名")
    args = parser.parse_args()
    store = AuthStore(Path(__file__).resolve().parent / "data" / "users.json")
    try:
        if args.action == "allow":
            store.allow_user(args.username)
        else:
            first = getpass.getpass("密码（至少 8 位）：")
            second = getpass.getpass("再次输入密码：")
            if first != second:
                raise ValueError("两次密码不一致")
            store.create_user(args.username, first)
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    action = "预留白名单用户名" if args.action == "allow" else "添加白名单账号"
    print(f"已{action}：{args.username.strip()}")
