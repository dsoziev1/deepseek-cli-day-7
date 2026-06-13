# День 7 — агент с сохранением контекста (SQLite)

Развитие дня 6: агент теперь **сохраняет и восстанавливает историю диалога
между запусками**. История лежит в SQLite, поэтому после перезапуска
приложения диалог продолжается так, будто агент не выключался.

Добавлено:
- **идентификация пользователя** — простой ввод имени;
- **идентификация чата (сессии)** — UUID, привязанный к пользователю;
- **персистентность в SQLite** — пользователи, чаты и все сообщения.

## Архитектура (4 слоя)

| Слой | Файл | Ответственность |
|------|------|------------------|
| 0. Персистентность | `store.py` | `Store` — SQLite: пользователи, сессии, сообщения. Читает/пишет строки, ничего не знает про LLM. **Новое в day7.** |
| 1. Транспорт | `llm_client.py` | `LLMClient.chat(messages)` — один httpx-запрос к DeepSeek. Полный лог JSON-обмена (`DEEPSEEK_LOG_BODIES`). |
| 2. Агент | `agent.py` | `Agent` — **stateful + persistent**: при создании грузит историю из `Store`, при каждой реплике дописывает в `Store`. `LLMClient` и `Store` инъектируются (DI). |
| 3. Веб | `web.py` | FastAPI: вход по имени, список чатов, диалог. Кэш живых `Agent` в памяти, источник правды — SQLite. |

**Источник правды — SQLite, а не память процесса.** Память (`_agents`) —
лишь кэш; после рестарта `Agent` пересобирается из БД с полной историей.

## Схема БД (`store.py`)

```
users    (id, name UNIQUE, created_at)
sessions (id=UUID, user_id→users, title, created_at)
messages (id, session_id→sessions, role, content, created_at)
```

Системную реплику в БД не храним — агент собирает её из промпта и имени
пользователя при каждом запуске. В `messages` лежат только `user`/`assistant`.

## Поток работы

1. Ввод имени → `POST /login` → находит/создаёт пользователя, отдаёт его чаты.
2. Выбор чата или «+ Новый чат» → `POST /session`.
3. Открытие чата → `GET /session/{id}/messages` подтягивает историю на экран.
4. Сообщение → `POST /chat` → агент отвечает с учётом всего контекста и
   сохраняет обе реплики в SQLite.

## Эндпоинты

- `POST /login` `{name}` → `{user, sessions}`
- `POST /session` `{user_id}` → `{session_id}`
- `GET /session/{id}/messages` → `{messages: [{role, content}]}`
- `POST /chat` `{session_id, message}` → `{session_id, reply}`
- `DELETE /session/{id}` → удаляет чат и историю
- `GET /` → HTML (вход → чаты → диалог)

## Запуск

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # впишите DEEPSEEK_API_KEY
uvicorn web:app --reload      # → http://127.0.0.1:8000
```

## Проверка сохранения контекста (главное в задаче)

```bash
# 1) вход — создаём пользователя и чат
curl -s localhost:8000/login -H 'Content-Type: application/json' \
  -d '{"name":"Денис"}'                       # -> user.id
curl -s localhost:8000/session -H 'Content-Type: application/json' \
  -d '{"user_id":1}'                          # -> session_id

# 2) начинаем диалог
curl -s localhost:8000/chat -H 'Content-Type: application/json' \
  -d '{"session_id":"<id>","message":"Запомни число 42."}'

# 3) ПЕРЕЗАПУСКАЕМ uvicorn (Ctrl+C, снова uvicorn web:app)

# 4) продолжаем тот же чат — агент помнит, хотя процесс был перезапущен
curl -s localhost:8000/chat -H 'Content-Type: application/json' \
  -d '{"session_id":"<тот же id>","message":"Какое число я просил запомнить?"}'
# -> "Вы просили запомнить число 42."
```

История пережила рестарт, потому что хранится в `day7.db`, а `Agent`
восстанавливается из неё на лету.

## Только stdlib для БД

SQLite — модуль `sqlite3` из стандартной библиотеки, новых зависимостей нет
(`requirements.txt` тот же, что в day6).
