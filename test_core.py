"""Локальные проверки core.py и service.py на подставных данных. Модели, сеть и Docker не нужны.
Запуск: python test_core.py"""
import io
import json
import os
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer

import core
import service

HERE = os.path.dirname(os.path.abspath(__file__))
results = []


def ok(name, cond, extra=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  " + repr(extra)))


def make_zip(entries, symlinks=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
        for name, target in symlinks:
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o120777 << 16)
            z.writestr(info, target)
    return buf.getvalue()


sample, _ = core.load_dir(os.path.join(HERE, "sample_repo"))
info = core.analyze_files(sample, limit=450)

# --- адрес репозитория
p = core.parse_repo_url("смотри https://github.com/octo/hello-world, пожалуйста")
ok("адрес: владелец и репозиторий", p and p["full"] == "octo/hello-world", p)
ok("адрес: ветка", core.parse_repo_url("https://github.com/a/b/tree/dev/x")["ref"] == "dev/x")
ok("адрес: .git отрезается", core.parse_repo_url("https://github.com/a/b.git")["repo"] == "b")
ok("адрес: не GitHub отклоняется", core.parse_repo_url("https://evil.example/a/b") is None)
ok("адрес: http отклоняется", core.parse_repo_url("http://github.com/a/b") is None)
ok("адрес: .. отклоняется", core.parse_repo_url("https://github.com/../b") is None)
ok("адрес: чужой хост со вставкой", core.parse_repo_url("https://github.com.evil.ru/a/b") is None)
ok("адрес: пустая строка", core.parse_repo_url("") is None)

# --- распаковка архива
z = make_zip({"o-r-sha/README.md": "# x", "o-r-sha/app.py": "print(1)", "o-r-sha/logo.png": "\x89PNG",
              "o-r-sha/package-lock.json": "{}", "o-r-sha/node_modules/a/i.js": "x", "o-r-sha/../evil.py": "x",
              "o-r-sha/bin.dat": b"ab\x00cd", "o-r-sha/big.txt": "x" * 300_000, "o-r-sha/latin.txt": "привет".encode("cp1251")},
             symlinks=[("o-r-sha/link", "/etc/passwd")])
files, skipped, gaps = core.load_zip(z)
ok("архив: читаются текстовые файлы без корневой папки", set(files) == {"README.md", "app.py"}, sorted(files))
reasons = {s["path"]: s["reason"] for s in skipped}
ok("архив: картинка пропущена", "logo.png" in reasons)
ok("архив: lock-файл пропущен", reasons.get("package-lock.json") == "lock-файл")
ok("архив: node_modules пропущен", "node_modules/a/i.js" in reasons)
ok("архив: выход из папки пропущен", any(s["reason"] == "небезопасный путь" for s in skipped), skipped)
ok("архив: символьная ссылка пропущена", reasons.get("link") == "символьная ссылка", reasons)
ok("архив: бинарный по нулевому байту пропущен", "bin.dat" in reasons)
ok("архив: крупный файл пропущен", reasons.get("big.txt") == "файл крупнее предела")
ok("архив: не UTF-8 пропущен", reasons.get("latin.txt") == "не UTF-8")
f2, _, g2 = core.load_zip(make_zip({f"r/f{i}.py": "x=1" for i in range(10)}), {"max_files": 4})
ok("архив: предел числа файлов", len(f2) == 4 and g2, (len(f2), g2))
f3, _, g3 = core.load_zip(make_zip({f"r/f{i}.py": "x" * 100 for i in range(10)}), {"max_total_bytes": 450})
ok("архив: предел суммарного размера", len(f3) == 4 and g3, (len(f3), g3))
try:
    core.load_zip(b"not a zip")
    bad = False
except zipfile.BadZipFile:
    bad = True
ok("архив: не zip распознается", bad)

# --- дерево и граф
tree = core.tree_summary(sample)
ok("дерево: верхний уровень", dict(tree["top"]).get("app") == 8 and tree["files"] == len(sample), tree["top"])
edges = set(info["edges"])
ok("граф: относительный импорт main -> orders", ("app/main.py", "app/orders.py") in edges, sorted(edges))
ok("граф: from . import db -> db.py", ("app/orders.py", "app/db.py") in edges)
ok("граф: вложенный пакет utils.dates", ("app/payments.py", "app/utils/dates.py") in edges)
ok("граф: js импорт ./api.js", ("web/static/app.js", "web/static/api.js") in edges)
ok("граф: нет ссылок на __init__ из-за from . import", not any(d == "app/__init__.py" for _, d in edges), sorted(edges))
ok("граф: внешние пакеты не попадают", all(d in sample for _, d in edges))
ok("граф: главный узел db.py", info["hubs"][0][0] == "app/db.py", info["hubs"])
ok("точки входа: main.py", "app/main.py" in info["entrypoints"], info["entrypoints"])
broken = {"a.py": "def f(:\n  pass\n"}
e2, un = core.import_graph(broken)
ok("граф: сломанный Python отмечается, не падает", un == ["a.py"] and e2 == [])
srcfiles = {"src/pkg/__init__.py": "", "src/pkg/a.py": "from pkg import b\n", "src/pkg/b.py": ""}
ok("граф: раскладка src/", ("src/pkg/a.py", "src/pkg/b.py") in core.import_graph(srcfiles)[0])

# --- нарезка по границам
pay = sample["app/payments.py"]
chs = core.chunk_python("app/payments.py", pay, 3000)
names = [c["symbol"] for c in chs]
ok("нарезка: функции отдельными фрагментами", {"convert", "apply_discount", "pay"} <= set(names), names)
body = next(c for c in chs if c["symbol"] == "apply_discount")["content"]
ok("нарезка: функция целиком от def до return", body.startswith("def apply_discount") and body.rstrip().endswith("return round(result, 2)"))
ok("нарезка: у фрагмента верные строки", all(pay.splitlines()[c["start"] - 1] in c["content"] for c in chs))
ok("нарезка: модульный фрагмент с импортами", any(c["kind"] == "module" and "import" in c["content"] for c in chs))
orders = core.chunk_python("app/orders.py", sample["app/orders.py"], 3000)
ok("нарезка: класс целиком при малом размере", any(c["symbol"] == "Order" and "def checkout" in c["content"] for c in orders), [c["symbol"] for c in orders])
small = core.chunk_python("app/orders.py", sample["app/orders.py"], 150)
ok("нарезка: крупный класс делится по методам", {"Order.checkout", "Order.status"} <= {c["symbol"] for c in small}, [c["symbol"] for c in small])
ok("нарезка: размер фрагмента в пределе", all(len(c["content"]) <= 150 + 120 for c in small))
parts = core.chunk_python("app/payments.py", pay, 300)
ok("нарезка: длинная функция делится по строкам, помечено частью", any(c["kind"] == "ast-part" for c in parts))
ok("нарезка: ни одна строка кода не потеряна", set(l for c in parts for l in c["content"].splitlines()) >= set(l for l in pay.splitlines() if l.strip()))
deco = "@staticmethod\ndef f():\n    return 1\n"
ok("нарезка: декоратор входит во фрагмент", core.chunk_python("x.py", deco, 3000)[0]["content"].startswith("@staticmethod"))
ok("нарезка: равные куски рвут функцию", core.broken_by_naive(pay, 450) >= 1, core.broken_by_naive(pay, 450))
w = core.chunk_window("a.js", "\n".join(f"line {i}" for i in range(1, 60)), 120, overlap=2)
ok("окна: покрывают файл от первой до последней строки", w[0]["start"] == 1 and w[-1]["end"] == 59, [(c["start"], c["end"]) for c in w])
ok("окна: перекрытие строк", all(w[i + 1]["start"] <= w[i]["end"] for i in range(len(w) - 1)))
ok("окна: пустой файл", core.chunk_window("a.js", "", 100) == [])
fchunks, note = core.chunk_file("a.js", "function a() {}\n", 100)
ok("запасной путь: не Python нарезается окнами и помечается", fchunks[0]["kind"] == "window" and note and "окнами" in note)
fchunks, note = core.chunk_file("a.py", "def f(:\n pass\n", 100)
ok("запасной путь: сломанный Python режется окнами", fchunks and fchunks[0]["kind"] == "window" and note)
ok("текстовые файлы без кода не режутся", core.chunk_file("README.md", "# x\n", 100) == ([], None))
many, notes, dropped = core.chunk_repo({f"m{i}.py": "def f():\n    return 1\n" for i in range(10)}, 3000, 4)
ok("предел фрагментов: лишние считаются", len(many) == 4 and dropped == 6, (len(many), dropped))

# --- конфиги
cfg = info["configs"]
ok("конфиг: Dockerfile разобран", cfg["dockerfile"]["from"] == ["python:3.12-slim"] and cfg["dockerfile"]["expose"] == ["8000"] and cfg["dockerfile"]["cmd"] == "python -m app.main", cfg["dockerfile"])
ok("конфиг: requirements", cfg["requirements"]["names"] == ["flask", "requests"])
ok("конфиг: Makefile цели", cfg["makefile"]["targets"] == ["lint", "run"])
pj = core.parse_configs({"package.json": '{"main":"server.js","scripts":{"build":"x"},"dependencies":{"a":"1"}}'})["package_json"]
ok("конфиг: package.json", pj["main"] == "server.js" and "build" in pj["scripts"] and pj["deps"] == ["a"])
ok("конфиг: сломанный package.json не падает", "package_json_error" in core.parse_configs({"package.json": "{"}))
ok("конфиг: compose сервисы", core.parse_configs({"docker-compose.yml": "services:\n  web:\n    image: x\n  db:\n    image: y\n"})["compose"]["services"] == ["web", "db"])
dfm = core.parse_dockerfile('FROM node:20 AS b\nRUN npm ci \\\n && npm run build\nCMD ["node","server.js"]\n')
ok("Dockerfile: строки с переносом и JSON-CMD", dfm["cmd"] == "node server.js" and "npm ci" in dfm["run"][0] and dfm["from"] == ["node:20"], dfm)

# --- сверка README
cmds = {c["cmd"]: c for c in info["verify"]["commands"]}
ok("сверка: верная команда подтверждена", cmds["pip install -r requirements.txt"]["status"] == "confirmed")
ok("сверка: нет requirements-dev.txt", cmds["pip install -r requirements-dev.txt"]["status"] == "contradicted")
ok("сверка: нет run.py", cmds["python run.py"]["status"] == "contradicted")
ok("сверка: нет compose-файла", cmds["docker compose up"]["status"] == "contradicted")
ok("сверка: docker build подтвержден Dockerfile", cmds["docker build -t shop ."]["status"] == "confirmed")
ok("сверка: нет цели make test", cmds["make test"]["status"] == "contradicted")
ok("сверка: нет package.json для npm", cmds["npm run build"]["status"] == "contradicted")
kinds = [f["kind"] for f in info["verify"]["findings"]]
ok("сверка: версия Python расходится с Dockerfile", "python_version" in kinds)
ok("сверка: порт расходится с Dockerfile", "port" in kinds)
v = lambda c, files, cfg_=None: core.verify_command(c, files, core.parse_configs(files) if cfg_ is None else cfg_)[0]
ok("сверка: python -m модуль есть", v("python -m app.main", sample) == "confirmed")
ok("сверка: python -m модуля нет", v("python -m app.nope", sample) == "contradicted")
ok("сверка: npm start по main", v("npm start", {"package.json": '{"main":"a.js"}'}) == "confirmed")
ok("сверка: npm run test без скрипта", v("npm run test", {"package.json": '{"scripts":{}}'}) == "contradicted")
ok("сверка: docker run не проверяется по файлам", v("docker run -p 80:80 nginx", {}) == "unconfirmed")
ok("сверка: неизвестная команда не подтверждается", v("go run .", {}) == "unconfirmed")
ok("сверка: pip install пакета из requirements", v("pip install flask", sample) == "confirmed")
ok("сверка: pip install чужого пакета не подтвержден", v("pip install django", sample) == "unconfirmed")
ok("сверка: путь с ./", v("python ./app/main.py", sample) == "confirmed", core.verify_command("python ./app/main.py", sample, cfg))
ok("сверка: кривая кавычка не падает", v("python 'x", {}) == "unconfirmed")
df_bad = {"Dockerfile": "FROM python:3.12\nCOPY nothing.txt .\nCMD [\"python\", \"missing.py\"]\n", "README.md": "```\npython x.py\n```\n"}
fk = [f["kind"] for f in core.verify_readme(df_bad, core.parse_configs(df_bad))["findings"]]
ok("сверка: Dockerfile запускает несуществующий файл", "dockerfile_cmd" in fk, fk)
ok("сверка: Dockerfile копирует несуществующий путь", "dockerfile_copy" in fk, fk)
ok("сверка: нет README", core.verify_readme({"a.py": ""}, {})["findings"][0]["kind"] == "no_readme")
ok("README: команды из блоков и из кавычек", [c["cmd"] for c in core.readme_commands("```\n$ pip install x\n# комментарий\n```\nили `make run`\n")] == ["pip install x", "make run"])

# --- запрос к модели и ответ
prompt = core.build_prompt(sample, info)
ok("запрос: укладывается в предел", len(prompt) <= core.LIMITS["prompt_chars"], len(prompt))
ok("запрос: подтвержденная команда есть, чужая нет", "pip install -r requirements.txt" in prompt and "python run.py" not in prompt.split("ПОДТВЕРЖДЁННЫЕ")[1].split("НАЧАЛО")[0])
ok("запрос: README с оговоркой", "может быть устаревшим" in prompt)
confirmed = [c["cmd"] for c in info["verify"]["commands"] if c["status"] == "confirmed"]
good = json.dumps({"summary": "Магазин", "components": [{"name": "Платежи", "role": "оплата", "files": ["app/payments.py", "app/ghost.py"]}],
                   "run": [{"step": "зависимости", "command": "pip install -r requirements.txt"}, {"step": "старт", "command": "python run.py"}], "unknown": ["схема БД"]})
mp, warns = core.parse_model("Вот ответ: " + good + " конец", sample, confirmed)
ok("ответ: JSON найден среди текста", mp["summary"] == "Магазин")
ok("ответ: несуществующий файл отброшен и помечен", mp["components"][0]["files"] == ["app/payments.py"] and any("ghost.py" in w for w in warns), warns)
ok("ответ: подтвержденная команда принята", mp["run"][0]["confirmed"] is True)
ok("ответ: выдуманная команда помечена, не принята", mp["run"][1]["confirmed"] is False and any("python run.py" in w for w in warns), warns)
mp2, w2 = core.parse_model("не json", sample, confirmed)
ok("ответ: не JSON дает пустую карту и предупреждение", mp2["components"] == [] and w2)
ok("ответ: JSON не объект", core.parse_model("[1,2]", sample, confirmed)[0]["components"] == [])

# --- сообщение Telegram
res = {"repo": "o/r", "map": mp, "amber": ["a1", "a2"], "gaps": ["g"], "stats": info["stats"], "duration_s": 7}
msg = core.card(res, 5)[0]
ok("сообщение: адресат и метод", msg["method"] == "sendMessage" and msg["body"]["chat_id"] == 5)
t = msg["body"]["text"]
ok("сообщение: янтарный блок", "🟡 ЯНТАРНОЕ ПРЕДУПРЕЖДЕНИЕ" in t and "🟡 a1" in t)
ok("сообщение: в «как запустить» только подтвержденное", "python run.py" not in t.split("🟡")[0] and "pip install -r requirements.txt" in t)
ok("сообщение: оговорка про железо", "зависит от железа" in t)
ok("сообщение: ограничение длины Telegram", len(core.card({"repo": "x", "amber": ["я" * 300] * 40}, 1)[0]["body"]["text"]) <= 3900)

# --- сервис: адрес архива, токен, редиректы
class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False

def redirect_to(loc):
    class O:
        def open(self, req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": loc}, None)
    return O()

for loc, expect in (("http://codeload.github.com/x", False), ("https://evil.example/x", False)):
    try:
        service.fetch_zip({"owner": "o", "repo": "r", "ref": None}, redirect_to(loc))
        passed = False
    except ValueError:
        passed = True
    ok(f"сервис: редирект на {loc} отклонен", passed)
seen = {}
class Spy:
    def open(self, req, timeout=0):
        seen["auth"] = req.get_header("Authorization")
        seen["url"] = req.full_url
        return FakeResp(b"zipbytes")
os.environ["GITHUB_TOKEN"] = "tok123"
service.fetch_zip({"owner": "o", "repo": "r", "ref": "dev/x"}, Spy())
ok("сервис: токен только в запросе к api.github.com", seen["auth"] == "Bearer tok123" and seen["url"].startswith("https://api.github.com/repos/o/r/zipball/dev/x"), seen)
del os.environ["GITHUB_TOKEN"]
class NotFound:
    def open(self, req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 404, "x", {}, None)
try:
    service.fetch_zip({"owner": "o", "repo": "r", "ref": None}, NotFound())
    nf = ""
except ValueError as e:
    nf = str(e)
ok("сервис: 404 объясняется про приватный репозиторий", "токен" in nf, nf)
os.environ["MAX_ZIP_MB"] = "1"
class Huge:
    def open(self, req, timeout=0): return FakeResp(b"x" * (1024 * 1024 + 5))
try:
    service.fetch_zip({"owner": "o", "repo": "r", "ref": None}, Huge()); huge = False
except ValueError:
    huge = True
ok("сервис: слишком большой архив отклонен", huge)
del os.environ["MAX_ZIP_MB"]

# --- сервис: разбор целиком на подставных данных
zipdata = make_zip({"o-r-abc/" + p: t for p, t in sample.items()})
vec = [0.1] * service.EMBED_DIM
out = service.analyze({"url": "https://github.com/o/r", "chat_id": 9}, lambda i: zipdata, lambda pr: good, lambda texts: [vec for _ in texts])
r = out["result"]
ok("разбор: успех, репозиторий назван", r["ok"] and r["repo"] == "o/r")
ok("разбор: фрагменты с векторами", r["chunks"] and all(len(c["embedding"]) == 1024 for c in r["chunks"]))
ok("разбор: янтарное включает сверку README и выдумку модели", any("run.py" in a for a in r["amber"]) and any("Python 3.8" in a for a in r["amber"]) and any("ghost.py" in a for a in r["amber"]), r["amber"])
ok("разбор: сообщение для чата 9", out["messages"][0]["body"]["chat_id"] == 9)
def boom(prompt): raise TimeoutError()
out = service.analyze({"url": "https://github.com/o/r", "chat_id": 9}, lambda i: zipdata, boom, lambda t: [vec for _ in t])
ok("разбор: модель упала, остался разбор по правилам, это видно", out["result"]["ok"] and any("модель не построила карту" in g for g in out["result"]["gaps"]) and out["result"]["chunks"])
def noembed(t): raise ConnectionError()
out = service.analyze({"url": "https://github.com/o/r", "chat_id": 9}, lambda i: zipdata, lambda p: good, noembed)
ok("разбор: векторов нет, фрагменты сохранены без них, это видно", out["result"]["chunks"] and "embedding" not in out["result"]["chunks"][0] and any("векторы не построены" in g for g in out["result"]["gaps"]))
badvec = lambda t: [[0.1] * 3 for _ in t]
def wrongdim(t):
    if any(len(v) != service.EMBED_DIM for v in badvec(t)): raise ValueError("размерность")
out = service.analyze({"url": "https://github.com/o/r", "chat_id": 9}, lambda i: zipdata, lambda p: good, wrongdim)
ok("разбор: чужая размерность вектора не попадает в базу", "embedding" not in out["result"]["chunks"][0])
out = service.analyze({"url": "привет", "chat_id": 9})
ok("разбор: нет ссылки, сеть не трогается", not out["result"]["ok"] and "ссылки" in out["result"]["gaps"][0])
def nofetch(i): raise ConnectionError()
out = service.analyze({"url": "https://github.com/o/r", "chat_id": 9}, nofetch)
ok("разбор: GitHub недоступен, не успех", not out["result"]["ok"] and out["result"]["gaps"])
out = service.analyze({"url": "https://github.com/o/r", "chat_id": 9}, lambda i: make_zip({"r/logo.png": "x"}))
ok("разбор: нет текстовых файлов, не успех", not out["result"]["ok"])

out = service.analyze({"chat_id": "не число", "url": 5})
ok("разбор: мусорные данные не роняют сервис", not out["result"]["ok"] and out["result"]["gaps"], out)

# --- сервис по HTTP
srv = ThreadingHTTPServer(("127.0.0.1", 0), service.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
ok("HTTP: /health", json.loads(urllib.request.urlopen(base + "/health").read())["ok"] is True)
def post(path, body, raw=False):
    req = urllib.request.Request(base + path, body if raw else json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        return urllib.request.urlopen(req).status, None
    except urllib.error.HTTPError as e:
        return e.code, None
ok("HTTP: /analyze без ссылки отвечает 200 с объяснением", post("/analyze", {"url": "нет", "chat_id": 1})[0] == 200)
ok("HTTP: неизвестный путь 404", post("/nope", {})[0] == 404)
ok("HTTP: битый JSON 400", post("/analyze", b"{", raw=True)[0] == 400)
ok("HTTP: пустое тело 413", post("/analyze", b"", raw=True)[0] == 413)
srv.shutdown()

print(f"\n{sum(results)}/{len(results)}")
sys.exit(0 if all(results) else 1)
