"""Сервис разбора репозитория (эпизод 73, пример). Порт наружу не публикуется: сервис видит только n8n.
Код из репозитория не исполняется: скачивается архив и читается как текст.

POST /analyze  {"url": "...", "chat_id": 1}  -> {"result": {...}, "messages": [...]}
GET  /health
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import core

MAX_BODY = 64 * 1024
API = "https://api.github.com"
OLLAMA = os.environ.get("OLLAMA_URL", "http://ollama:11434")
MODEL = os.environ.get("MODEL", "qwen2.5-coder:7b")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "bge-m3")
EMBED_DIM = 1024                      # размерность bge-m3 (сверьте с карточкой модели); должна совпадать с vector(1024) в init.sql
ALLOWED_HOSTS = ("codeload.github.com", "api.github.com")

_model_lock = threading.Lock()


def number(name, default):
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_zip(info, opener=None):
    """Архив репозитория. Токен уходит только на api.github.com; редирект на codeload идет без токена."""
    opener = opener or urllib.request.build_opener(_NoRedirect)
    url = f"{API}/repos/{info['owner']}/{info['repo']}/zipball" + (f"/{urllib.parse.quote(info['ref'], safe='/')}" if info["ref"] else "")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "repo-xray-bot", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        resp = opener.open(urllib.request.Request(url, headers=headers), timeout=60)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 307):
            loc = e.headers.get("Location", "")
            host = urllib.parse.urlparse(loc).hostname or ""
            if urllib.parse.urlparse(loc).scheme != "https" or host not in ALLOWED_HOSTS:
                raise ValueError("GitHub отправил архив на неожиданный адрес")
            resp = urllib.request.build_opener().open(urllib.request.Request(loc, headers={"User-Agent": "repo-xray-bot"}), timeout=120)
        elif e.code in (401, 403, 404):
            raise ValueError("репозиторий не найден или нет доступа (для приватного нужен токен с правом чтения)")
        else:
            raise
    limit = number("MAX_ZIP_MB", 50) * 1024 * 1024
    with resp:
        data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"архив больше {limit // 1024 // 1024} МБ, такой репозиторий не берем")
    return data


def ask(prompt):
    num_ctx = number("NUM_CTX", 8192)
    payload = {"model": MODEL, "prompt": prompt, "format": "json", "stream": False, "options": {"temperature": 0, "num_ctx": num_ctx}}
    req = urllib.request.Request(f"{OLLAMA}/api/generate", json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"})
    with _model_lock, urllib.request.urlopen(req, timeout=number("MODEL_TIMEOUT", 600)) as r:
        data = json.loads(r.read())
    if int(data.get("prompt_eval_count") or 0) >= num_ctx - 64 or data.get("done_reason") == "length":
        raise ValueError("запрос или ответ не поместился в окно контекста")
    return data.get("response", "")


def embed_texts(texts):
    """Векторы bge-m3 пачками по 16. Размерность сверяется: чужая размерность сломала бы таблицу."""
    out = []
    for i in range(0, len(texts), 16):
        payload = {"model": EMBED_MODEL, "input": [t[:6000] for t in texts[i:i + 16]]}
        req = urllib.request.Request(f"{OLLAMA}/api/embed", json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"})
        with _model_lock, urllib.request.urlopen(req, timeout=number("MODEL_TIMEOUT", 600)) as r:
            vecs = json.loads(r.read()).get("embeddings") or []
        if len(vecs) != len(payload["input"]) or any(len(v) != EMBED_DIM for v in vecs):
            raise ValueError(f"модель векторов вернула не {EMBED_DIM} чисел или не все фрагменты")
        out += [[round(x, 5) for x in v] for v in vecs]
    return out


def analyze(job, fetch=fetch_zip, model=ask, embed=embed_texts):
    """Никогда не бросает исключение: любая неудача попадает в gaps, а не в молчаливый «успех»."""
    started = time.monotonic()
    result = {"ok": False, "repo": "", "ref": "", "gaps": [], "amber": [], "map": {}, "chunks": [], "stats": {}}
    try:
        chat = int(job.get("chat_id") or 0)
    except (ValueError, TypeError):
        chat = 0
        result["gaps"].append("chat_id должен быть числом")
    try:
        if not isinstance(job.get("url"), str):
            raise ValueError("в запросе нет ссылки на репозиторий")
        info = core.parse_repo_url(job["url"])
        if not info:
            raise ValueError("в сообщении нет ссылки вида https://github.com/владелец/репозиторий")
        result.update(repo=info["full"], ref=info["ref"] or "")
        files, skipped, gaps = core.load_zip(fetch(info))
        if not files:
            raise ValueError("в архиве нет читаемых текстовых файлов")
        a = core.analyze_files(files, skipped, number("CHUNK_CHARS", 3000), number("MAX_CHUNKS", 500))
        result["gaps"] = gaps + a["gaps"]
        result["stats"] = a["stats"]
        result["amber"] = [f["text"] for f in a["verify"]["findings"]]
        result["chunks"] = a["chunks"]
        confirmed = [c["cmd"] for c in a["verify"]["commands"] if c["status"] == "confirmed"]
        try:
            mp, warns = core.parse_model(model(core.build_prompt(files, a)), files, confirmed)
            result["map"] = mp
            result["amber"] += warns
        except Exception as e:
            result["gaps"].append(f"модель не построила карту ({type(e).__name__}): остался разбор по правилам")
        try:
            vectors = embed([c["content"] for c in result["chunks"]]) if result["chunks"] else []
            for c, v in zip(result["chunks"], vectors):
                c["embedding"] = v
        except Exception as e:
            result["gaps"].append(f"векторы не построены ({type(e).__name__}): поиск по смыслу в базе не заработает")
        result["ok"] = True
    except ValueError as e:
        result["gaps"].append(str(e)[:200])
    except Exception as e:
        result["gaps"].append(f"не получить репозиторий из GitHub ({type(e).__name__})")
    result["duration_s"] = int(time.monotonic() - started)
    result["amber"] = result["amber"][:60]
    result["gaps"] = result["gaps"][:20]
    return {"result": result, "messages": core.card(result, chat)}


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200 if self.path == "/health" else 404, {"ok": self.path == "/health"})

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        if not 0 < size <= MAX_BODY:
            return self.reply(413, {"error": "слишком большой или пустой запрос"})
        try:
            body = json.loads(self.rfile.read(size))
            if self.path == "/analyze":
                return self.reply(200, analyze(body))
            return self.reply(404, {"error": "нет такого пути"})
        except ValueError as e:
            return self.reply(400, {"error": str(e)[:200]})
        except Exception as e:
            return self.reply(500, {"error": type(e).__name__})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT") or 9000)), Handler).serve_forever()
