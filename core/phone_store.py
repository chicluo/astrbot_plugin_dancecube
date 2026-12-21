"""记住每个 QQ 上次登录用的手机号（手机号登录用）。

JSON 结构：``{"<QQ>": {"phone": "<11位手机号>", "updated_at": 123}}``。

为什么不塞进 token 文件：`/舞立方退出` 会删 token，但手机号该留着——
下次登录直接复用，少一次明文输入、也少一次进日志的机会。
文件本身在 plugin_data 下，不进 Git。
"""
import json
import time
from pathlib import Path

from . import NullLogger
from .safe import safe_error


class PhoneStore:
    def __init__(self, path, logger=None):
        self.path = Path(path)
        self.logger = logger or NullLogger()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            self.logger.warning(
                "[dancecube] 记住的手机号读取失败（%s）：%s",
                self.path.name, safe_error(e))
            return {}

    def _save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(self.path)

    def get(self, uid):
        """返回记过的手机号，没有就是空串。"""
        uid = str(uid or "").strip()
        if not uid:
            return ""
        ent = self._load().get(uid) or {}
        return str(ent.get("phone") or "")

    def set(self, uid, phone):
        uid = str(uid or "").strip()
        if not uid:
            return False
        data = self._load()
        data[uid] = {"phone": str(phone), "updated_at": int(time.time())}
        self._save(data)
        return True

    def drop(self, uid):
        uid = str(uid or "").strip()
        data = self._load()
        if uid not in data:
            return False
        data.pop(uid, None)
        self._save(data)
        return True
