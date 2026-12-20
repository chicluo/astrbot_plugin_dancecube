"""按会话保存的开关（/查看 开/关/状态 用）。

JSON 结构：``{"<UMO>": {"enabled": true, "updated_at": 123}}``。
每个群/私聊各自一份，默认关闭；写入走临时文件 replace。
"""
import json
import time
from pathlib import Path

from . import NullLogger


class ToggleStore:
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
                "[dancecube] 开关状态读取失败（%s）：%s", self.path.name, e)
            return {}

    def _save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(self.path)

    def is_enabled(self, umo):
        umo = (umo or "").strip()
        if not umo:
            return False
        return bool((self._load().get(umo) or {}).get("enabled"))

    def set_enabled(self, umo, enabled):
        """返回目标是否存在（关闭不存在的会话返回 False）。"""
        umo = (umo or "").strip()
        if not umo:
            return False
        data = self._load()
        if umo not in data and not enabled:
            return False
        data[umo] = {"enabled": bool(enabled), "updated_at": int(time.time())}
        self._save(data)
        return True
