"""
jobkit – общие детали для фоновых задач. Только стандартная библиотека Python 3.9+.
Положи этот файл рядом со скриптом задачи и импортируй: from jobkit import Job

Что даёт:
  job.go / job.force      – флаги --go (действовать) и --force (повторить сегодня)
  job.log("...")           – строка в лог с датой и временем
  job.env("TG_BOT_TOKEN")  – значение из .env рядом со скриптом или из окружения
  job.state                – словарь, который переживает перезапуски (_state.json)
  job.done_today() / job.mark_done_today()
  job.wait_for_network([...адреса])  – ждёт сеть после сна и VPN
  job.fetch(url)           – GET с таймаутом и повторами
  job.send_telegram(text)  – отправка себе в Telegram с повторами, длинное режется
  with job.lock(): ...     – защита от двух одновременных запусков
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

USER_AGENT = "Mozilla/5.0 (automation script)"
HTTP_TIMEOUT = 25
TELEGRAM_LIMIT = 3900          # у Telegram предел 4096 символов, оставляем запас под теги
TELEGRAM_ATTEMPTS = 6
TELEGRAM_RETRY_SECONDS = 20
STATE_KEEP = 500               # сколько последних «уже обработано» помнить в каждом списке


class Job:
    def __init__(self, name: str, base_dir: Path):
        self.name = name
        self.dir = Path(base_dir)
        self.go = "--go" in sys.argv
        self.force = "--force" in sys.argv
        self._env = self._read_env_file(self.dir / ".env")
        self.state_file = self.dir / "_state.json"
        self.state = self._load_state()

    # ─── лог ──────────────────────────────────────────────────────────────
    def log(self, message: str) -> None:
        print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)

    # ─── секреты ──────────────────────────────────────────────────────────
    @staticmethod
    def _read_env_file(path: Path) -> dict:
        values = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    values[key.strip()] = value.strip().strip('"').strip("'")
        return values

    def env(self, key: str, required: bool = True) -> str:
        value = self._env.get(key) or os.environ.get(key, "")
        if required and not value:
            self.log(f"Не заполнено {key} в .env рядом со скриптом. Останавливаюсь.")
            sys.exit(2)
        return value

    # ─── состояние ────────────────────────────────────────────────────────
    def _load_state(self) -> dict:
        if self.state_file.exists():
            try:
                return json.loads(self.state_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.log("_state.json повреждён, начинаю с пустого (старый сохранён рядом)")
                self.state_file.rename(self.state_file.with_suffix(".broken.json"))
        return {}

    def save_state(self) -> None:
        trimmed = {k: (v[-STATE_KEEP:] if isinstance(v, list) else v) for k, v in self.state.items()}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(trimmed, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.state_file)  # запись целиком: сбой посередине не испортит файл

    def seen(self, bucket: str, item_id: str) -> bool:
        return item_id in self.state.get(bucket, [])

    def remember(self, bucket: str, item_id: str) -> None:
        self.state.setdefault(bucket, []).append(item_id)

    def done_today(self) -> bool:
        return datetime.date.today().isoformat() in self.state.get("done_dates", [])

    def mark_done_today(self) -> None:
        self.remember("done_dates", datetime.date.today().isoformat())
        self.save_state()

    # ─── защита от двойного запуска ───────────────────────────────────────
    @contextmanager
    def lock(self, stale_minutes: int = 90):
        lock_file = self.dir / "_lock"
        if lock_file.exists():
            age_min = (time.time() - lock_file.stat().st_mtime) / 60
            if age_min < stale_minutes:
                self.log(f"Уже идёт другой запуск ({age_min:.0f} мин). Выхожу.")
                sys.exit(0)
            self.log("Нашёл старый замок от упавшего запуска, продолжаю")
        lock_file.write_text(str(os.getpid()), encoding="utf-8")
        try:
            yield
        finally:
            lock_file.unlink(missing_ok=True)  # это наш служебный файл-замок, не данные ученика

    # ─── сеть ─────────────────────────────────────────────────────────────
    def wait_for_network(self, urls: list, max_minutes: int = 25, step_seconds: int = 30) -> bool:
        """После сна компьютера VPN и сеть поднимаются не сразу. Ждём, пока ответят все адреса."""
        deadline = time.time() + max_minutes * 60
        while True:
            failed = []
            for url in urls:
                try:
                    urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=10)
                except urllib.error.HTTPError:
                    pass  # сервер ответил ошибкой, но ответил: сеть есть
                except Exception as error:
                    failed.append(f"{urllib.parse.urlsplit(url).netloc}: {error}")
            if not failed:
                return True
            if time.time() > deadline:
                self.log("Сеть так и не поднялась: " + "; ".join(failed)[:300])
                return False
            time.sleep(step_seconds)

    def fetch(self, url: str, attempts: int = 3, headers: dict | None = None) -> str:
        last_error = None
        for attempt in range(1, attempts + 1):
            try:
                request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
                with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                    return response.read().decode("utf-8", errors="replace")
            except Exception as error:
                last_error = error
                time.sleep(5 * attempt)
        raise RuntimeError(f"{urllib.parse.urlsplit(url).netloc}: {last_error}")

    # ─── Telegram ─────────────────────────────────────────────────────────
    @staticmethod
    def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list:
        parts, current = [], ""
        for paragraph in text.split("\n\n"):
            while len(paragraph) > limit:            # очень длинный абзац режем жёстко
                parts.append(paragraph[:limit])
                paragraph = paragraph[limit:]
            candidate = f"{current}\n\n{paragraph}" if current else paragraph
            if len(candidate) > limit:
                parts.append(current)
                current = paragraph
            else:
                current = candidate
        if current:
            parts.append(current)
        return parts

    def send_telegram(self, text: str, parse_mode: str = "HTML") -> bool:
        """Отправить себе (TG_BOT_TOKEN, TG_CHAT_ID). Токен в лог не попадает никогда."""
        token, chat_id = self.env("TG_BOT_TOKEN"), self.env("TG_CHAT_ID")
        if not self.go:
            self.log(f"[просмотр] ушло бы в Telegram {len(text)} символов:\n{text[:1500]}")
            return True
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        for part in self.split_message(text):
            if not self._send_part(url, chat_id, part, parse_mode):
                # частая причина – ошибка в HTML-разметке: пробуем ещё раз простым текстом
                if not parse_mode or not self._send_part(url, chat_id, part, None):
                    return False
        return True

    def _send_part(self, url: str, chat_id: str, text: str, parse_mode) -> bool:
        data = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}
        if parse_mode:
            data["parse_mode"] = parse_mode
        body = urllib.parse.urlencode(data).encode()
        for attempt in range(1, TELEGRAM_ATTEMPTS + 1):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data=body), timeout=HTTP_TIMEOUT) as response:
                    if json.load(response).get("ok"):
                        return True
            except urllib.error.HTTPError as error:
                reason = error.read().decode("utf-8", errors="replace")[:200]
                self.log(f"Telegram отказал (попытка {attempt}): {error.code} {reason}")
                if error.code == 400:
                    return False  # ошибка в тексте или chat id: повторять бессмысленно
            except Exception as error:
                self.log(f"Telegram недоступен (попытка {attempt}): {type(error).__name__}")
            time.sleep(TELEGRAM_RETRY_SECONDS)
        return False
