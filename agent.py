#!/usr/bin/env python3
"""Слой 2 — Agent: STATEFUL диалог с ПЕРСИСТЕНТНОЙ историей (День 7).

Отличие от day6: история больше не живёт только в памяти. При создании Agent
ЗАГРУЖАЕТ историю своей сессии из Store (SQLite), а каждая новая реплика
(и пользователя, и ассистента) сразу дописывается в Store. Поэтому после
перезапуска процесса достаточно создать Agent с тем же session_id — и диалог
продолжится так, будто приложение не выключалось.

Зависимости инъектируются через конструктор (DI):
  • LLMClient — транспорт к LLM (как в day6);
  • Store     — персистентность (новое в day7).
Agent сам не создаёт ни HTTP-клиент, ни соединение с БД.

Системную реплику в БД НЕ храним: её агент собирает из промпта и имени
пользователя при каждом запуске (имя — простая идентификация day7).
"""

from __future__ import annotations

from llm_client import LLMClient
from store import Store

DEFAULT_SYSTEM_PROMPT = (
    "Ты дружелюбный ассистент. Отвечай кратко и по делу, "
    "помни контекст предыдущих сообщений в диалоге."
)


def build_system_prompt(user_name: str | None) -> str:
    """Системный промпт с учётом имени пользователя (идентификация day7)."""
    base = DEFAULT_SYSTEM_PROMPT
    if user_name:
        base += f" Твоего собеседника зовут {user_name}; обращайся к нему по имени."
    return base


class Agent:
    """Stateful-агент одного чата с историей, восстанавливаемой из Store."""

    def __init__(
        self,
        client: LLMClient,
        store: Store,
        session_id: str,
        user_name: str | None = None,
        system_prompt: str | None = None,
        model: str = "deepseek-chat",
        temperature: float = 0.7,
    ) -> None:
        self._client = client
        self._store = store
        self.session_id = session_id
        self.model = model
        self.temperature = temperature
        self.system_prompt = system_prompt or build_system_prompt(user_name)
        # ВОССТАНОВЛЕНИЕ КОНТЕКСТА: грузим прошлые реплики из БД и кладём
        # их после системной. Если чат новый — история пустая.
        history = store.load_messages(session_id)
        self.messages: list[dict] = [
            {"role": "system", "content": self.system_prompt},
            *history,
        ]

    def ask(self, text: str) -> str:
        """Обрабатывает реплику с учётом всей истории и СОХРАНЯЕТ её в БД."""
        # 1) реплика пользователя — в память и сразу в БД (переживёт сбой).
        self.messages.append({"role": "user", "content": text})
        self._store.append_message(self.session_id, "user", text)
        # 2) зовём LLM со всей историей — отсюда «память» о контексте.
        reply = self._client.chat(
            self.messages,
            model=self.model,
            temperature=self.temperature,
        )
        # 3) ответ ассистента — тоже в память и в БД.
        self.messages.append({"role": "assistant", "content": reply})
        self._store.append_message(self.session_id, "assistant", reply)
        return reply

    @property
    def turn_count(self) -> int:
        """Сколько реплик пользователя было в диалоге (для логов/отладки)."""
        return sum(1 for m in self.messages if m["role"] == "user")
