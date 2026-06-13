#!/usr/bin/env python3
"""Слой 3 — веб (FastAPI): идентификация + персистентные диалоги (День 7).

Что нового по сравнению с day6:
  • простая идентификация пользователя — ввод имени (POST /login);
  • идентификация чата (сессии) — UUID, привязанный к пользователю;
  • история диалога хранится в SQLite (слой Store), а не только в памяти,
    поэтому переживает перезапуск приложения.

Память процесса (_agents) теперь лишь КЭШ живых Agent. Источник правды —
SQLite. Если после рестарта нужного Agent нет в кэше, он пересобирается из
БД (с восстановлением всей истории) — диалог продолжается бесшовно.

Эндпоинты:
  GET    /                          — HTML: ввод имени → список чатов → диалог;
  POST   /login    {name}           — найти/создать пользователя, отдать его чаты;
  POST   /session  {user_id}        — создать новый чат, вернуть session_id;
  GET    /session/{id}/messages     — история чата (для восстановления на экране);
  POST   /chat     {session_id, message} -> {session_id, reply};
  DELETE /session/{id}              — удалить чат вместе с историей.

Запуск:  uvicorn web:app --reload   →   http://127.0.0.1:8000
"""

from __future__ import annotations

import os

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from agent import Agent
from llm_client import LLMClient, LLMError
from store import Store

load_dotenv()

app = FastAPI(title="DeepSeek persistent agent — День 7")

# Один транспорт и одно хранилище на процесс; инъектируются в каждый Agent (DI).
_llm_client: LLMClient | None = None
_store: Store | None = None

# КЭШ живых Agent в памяти процесса: {session_id: Agent}. Это НЕ источник
# правды — при рестарте кэш пуст, и Agent пересобирается из SQLite.
_agents: dict[str, Agent] = {}


class LoginRequest(BaseModel):
    name: str


class NewSessionRequest(BaseModel):
    user_id: int


class ChatRequest(BaseModel):
    session_id: str
    message: str


@app.on_event("startup")
def _startup() -> None:
    global _llm_client, _store
    api_key = os.environ.get("DEEPSEEK_API_KEY", "")
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat")
    db_path = os.environ.get("DEEPSEEK_DB", "day7.db")
    _llm_client = LLMClient(api_key)  # LLMError при пустом ключе всплывёт тут
    _store = Store(db_path)
    app.state.model = model
    print(
        f"[startup] модель: {model}; ключ задан: {bool(api_key)}; БД: {db_path}",
        flush=True,
    )


def _get_agent(session_id: str) -> Agent:
    """Возвращает живой Agent из кэша или ПЕРЕСОБИРАЕТ его из SQLite.

    Именно здесь происходит восстановление контекста после перезапуска:
    конструктор Agent грузит всю историю чата из Store.
    """
    agent = _agents.get(session_id)
    if agent is not None:
        return agent
    owner_id = _store.session_owner(session_id)
    if owner_id is None:
        raise KeyError(session_id)
    user = _store.get_user(owner_id)
    agent = Agent(
        _llm_client,
        _store,
        session_id,
        user_name=user["name"] if user else None,
        model=app.state.model,
    )
    _agents[session_id] = agent
    print(
        f"[restore] чат {session_id} восстановлен из БД "
        f"({len(agent.messages) - 1} реплик)",
        flush=True,
    )
    return agent


@app.post("/login")
async def login(req: LoginRequest):
    """Идентификация по имени: находит/создаёт пользователя и его чаты."""
    name = req.name.strip()
    if not name:
        return JSONResponse(status_code=400, content={"error": "Введите имя."})
    user = _store.get_or_create_user(name)
    sessions = _store.list_sessions(user["id"])
    print(f"[login] {name} (id={user['id']}), чатов: {len(sessions)}", flush=True)
    return {"user": user, "sessions": sessions}


@app.post("/session")
async def new_session(req: NewSessionRequest):
    """Создаёт новый чат для пользователя."""
    if _store.get_user(req.user_id) is None:
        return JSONResponse(
            status_code=404, content={"error": "Пользователь не найден."}
        )
    session_id = _store.create_session(req.user_id)
    print(f"[session] новый чат {session_id} для user={req.user_id}", flush=True)
    return {"session_id": session_id}


@app.get("/session/{session_id}/messages")
async def get_messages(session_id: str):
    """История чата для восстановления на экране (без системной реплики)."""
    if _store.session_owner(session_id) is None:
        return JSONResponse(status_code=404, content={"error": "Чат не найден."})
    return {"session_id": session_id, "messages": _store.load_messages(session_id)}


@app.post("/chat")
async def chat(req: ChatRequest):
    """Основной эндпоинт. Достаёт/восстанавливает Agent и зовёт ask()."""
    message = req.message.strip()
    if not message:
        return JSONResponse(status_code=400, content={"error": "Пустое сообщение."})
    try:
        agent = _get_agent(req.session_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"error": "Чат не найден."})

    try:
        # ask() — блокирующий httpx + запись в SQLite: уводим в threadpool,
        # чтобы не подвешивать event loop FastAPI.
        reply = await run_in_threadpool(agent.ask, message)
    except LLMError as e:
        return JSONResponse(status_code=502, content={"error": str(e)})

    print(
        f"[chat] {req.session_id} ход #{agent.turn_count}: "
        f"{message[:50]!r} -> {reply[:50]!r}",
        flush=True,
    )
    return {"session_id": req.session_id, "reply": reply}


@app.delete("/session/{session_id}")
async def delete_session(session_id: str):
    """Удаляет чат и его историю из БД и из кэша."""
    _agents.pop(session_id, None)
    deleted = _store.delete_session(session_id)
    return {"deleted": deleted, "session_id": session_id}


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return PAGE


PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DeepSeek — День 7: сохранение контекста</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 820px; margin: 22px auto;
         padding: 0 16px; background: #0f1117; color: #e6e6e6; }
  h1 { font-size: 1.25rem; }
  .hint { color: #8a8f98; font-size: .82rem; }
  .card { border: 1px solid #2a2d38; border-radius: 8px; padding: 14px;
          background: #1a1d27; margin: 12px 0; }
  #log { min-height: 280px; }
  .msg { margin: 8px 0; padding: 8px 12px; border-radius: 8px; white-space: pre-wrap;
         word-wrap: break-word; line-height: 1.45; }
  .user { background: #20304d; }
  .bot  { background: #1f2630; }
  .err  { background: #3a1f24; color: #ff9b9b; }
  .role { font-size: .72rem; color: #8a8f98; display: block; margin-bottom: 2px; }
  .row { display: flex; gap: 8px; }
  input { flex: 1; padding: 10px; font-size: 1rem; border-radius: 8px;
          border: 1px solid #333; background: #1a1d27; color: #e6e6e6; }
  button { padding: 10px 16px; font-size: .95rem; border: 0; border-radius: 8px;
           background: #4f7cff; color: #fff; cursor: pointer; }
  button:disabled { opacity: .5; cursor: default; }
  button.sec { background: #3a3f4b; }
  .sess { display: flex; justify-content: space-between; align-items: center;
          gap: 8px; padding: 8px 10px; border: 1px solid #2a2d38; border-radius: 8px;
          margin: 6px 0; cursor: pointer; background: #161922; }
  .sess:hover { border-color: #4f7cff; }
  .sess .meta { font-size: .74rem; color: #8a8f98; white-space: nowrap; }
  .pill { font-size: .72rem; background: #20304d; padding: 2px 8px; border-radius: 99px; }
  .hidden { display: none; }
  #who { font-weight: 600; }
</style>
</head>
<body>
  <h1>День 7 — агент с сохранением контекста (DeepSeek)</h1>
  <p class="hint">История диалога хранится в SQLite. Перезапустите сервер,
    войдите под тем же именем, откройте тот же чат — агент помнит всё.</p>

  <!-- Экран 1: вход по имени -->
  <div id="loginCard" class="card">
    <div class="row">
      <input id="name" placeholder="Ваше имя…" autocomplete="off">
      <button onclick="login()">Войти</button>
    </div>
  </div>

  <!-- Экран 2: список чатов -->
  <div id="sessionsCard" class="card hidden">
    <p>Привет, <span id="who"></span>! Ваши чаты:</p>
    <div id="sessions"></div>
    <div class="row" style="margin-top:10px">
      <button onclick="newChat()">+ Новый чат</button>
      <button class="sec" onclick="logout()">Сменить пользователя</button>
    </div>
  </div>

  <!-- Экран 3: диалог -->
  <div id="chatCard" class="card hidden">
    <p class="hint">Чат: <span id="sid"></span></p>
    <div id="log" class="card"></div>
    <div class="row">
      <input id="msg" placeholder="Сообщение… Enter — отправить" autocomplete="off">
      <button id="send" onclick="send()">Отправить</button>
      <button class="sec" onclick="backToList()">← К чатам</button>
    </div>
  </div>

<script>
let user = null;        // {id, name}
let sessionId = null;   // активный чат

const $ = id => document.getElementById(id);
function show(id, on){ $(id).classList.toggle('hidden', !on); }
function esc(s){ return (s ?? '').toString()
  .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }

function add(role, text, cls){
  const d = document.createElement('div');
  d.className = 'msg ' + cls;
  d.innerHTML = '<span class="role">' + esc(role) + '</span>' + esc(text);
  $('log').appendChild(d);
  $('log').scrollTop = $('log').scrollHeight;
}

async function login(){
  const name = $('name').value.trim();
  if(!name) return;
  const r = await fetch('/login', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({name})});
  const data = await r.json();
  if(!r.ok){ alert(data.error || 'Ошибка входа'); return; }
  user = data.user;
  $('who').textContent = user.name;
  show('loginCard', false); show('sessionsCard', true); show('chatCard', false);
  renderSessions(data.sessions);
}

function renderSessions(sessions){
  const box = $('sessions'); box.innerHTML = '';
  if(!sessions.length){ box.innerHTML = '<p class="hint">Пока нет чатов — создайте новый.</p>'; return; }
  for(const s of sessions){
    const div = document.createElement('div');
    div.className = 'sess';
    const preview = s.first_user_msg ? esc(s.first_user_msg.slice(0,60)) : '(пустой чат)';
    div.innerHTML = '<span>' + preview + '</span>' +
      '<span class="meta"><span class="pill">' + s.msg_count + ' сообщ.</span> ' +
      esc(s.created_at) + '</span>';
    div.onclick = () => openChat(s.id);
    box.appendChild(div);
  }
}

async function refreshSessions(){
  const r = await fetch('/login', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({name: user.name})});
  const data = await r.json();
  renderSessions(data.sessions);
}

async function newChat(){
  const r = await fetch('/session', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify({user_id: user.id})});
  const data = await r.json();
  if(!r.ok){ alert(data.error || 'Ошибка'); return; }
  openChat(data.session_id);
}

async function openChat(sid){
  sessionId = sid;
  $('sid').textContent = sid;
  $('log').innerHTML = '';
  show('sessionsCard', false); show('chatCard', true);
  // ВОССТАНОВЛЕНИЕ: подтягиваем историю чата из БД и рисуем.
  const r = await fetch('/session/' + sid + '/messages');
  const data = await r.json();
  for(const m of (data.messages || [])){
    add(m.role === 'user' ? 'вы' : 'агент', m.content, m.role === 'user' ? 'user' : 'bot');
  }
  $('msg').focus();
}

async function send(){
  const text = $('msg').value.trim();
  if(!text) return;
  add('вы', text, 'user');
  $('msg').value = '';
  $('send').disabled = true;
  try{
    const r = await fetch('/chat', {method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({session_id: sessionId, message: text})});
    const data = await r.json();
    if(!r.ok){ add('ошибка', data.error || ('HTTP '+r.status), 'err'); return; }
    add('агент', data.reply, 'bot');
  }catch(e){ add('ошибка', 'Сетевая ошибка: ' + e, 'err'); }
  finally{ $('send').disabled = false; $('msg').focus(); }
}

function backToList(){
  show('chatCard', false); show('sessionsCard', true);
  refreshSessions();
}
function logout(){
  user = null; sessionId = null;
  show('sessionsCard', false); show('chatCard', false); show('loginCard', true);
  $('name').focus();
}

$('name').addEventListener('keydown', e => { if(e.key==='Enter') login(); });
$('msg').addEventListener('keydown', e => { if(e.key==='Enter') send(); });
$('name').focus();
</script>
</body>
</html>
"""
