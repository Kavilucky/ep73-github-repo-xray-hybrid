"""Разбор чужого репозитория (эпизод 73, пример). Только стандартная библиотека.

Код из репозитория НЕ исполняется и не импортируется: файлы только читаются как текст.
Что умеет: безопасно распаковать архив, построить дерево и граф импортов, нарезать код по границам
функций и классов (Python: модуль ast; остальные языки: запасная нарезка окнами по строкам), сверить команды
из README с Dockerfile, файлами зависимостей и скриптами, собрать запрос к модели, разобрать её ответ,
пометить неподтвержденное янтарным предупреждением и собрать сообщения Telegram.

Проба без сервера и моделей:  python core.py sample_repo
"""
import ast
import io
import json
import os
import posixpath
import re
import shlex
import sys
import zipfile

LIMITS = {
    "max_files": 3000,              # файлов в архиве, больше не читаем
    "max_file_bytes": 200_000,      # файл крупнее пропускаем
    "max_total_bytes": 40_000_000,  # суммарный размер распакованного текста
    "chunk_chars": 3000,            # предел размера фрагмента (функция или окно)
    "max_chunks": 500,              # предел фрагментов на разбор (векторы и база)
    "window_overlap": 3,            # строк перекрытия при запасной нарезке окнами
    "prompt_chars": 9000,           # предел запроса к модели в символах (при NUM_CTX 8192)
}

LOCK_NAMES = {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "pipfile.lock",
              "cargo.lock", "composer.lock", "gemfile.lock", "go.sum", "uv.lock"}
BINARY_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".mp4", ".mov", ".mp3", ".wav", ".pdf",
              ".zip", ".gz", ".tar", ".7z", ".woff", ".woff2", ".ttf", ".eot", ".exe", ".dll", ".so", ".bin", ".jar",
              ".pyc", ".class", ".o", ".a", ".db", ".sqlite", ".parquet", ".onnx", ".pt")
GENERATED_EXT = (".min.js", ".min.css", ".map", ".snap")
GENERATED_DIRS = ("node_modules/", "vendor/", "dist/", "build/", "__pycache__/", ".git/", ".venv/", "venv/", ".idea/")
CODE_EXT = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".go", ".rs", ".java", ".kt", ".cs", ".php", ".rb", ".c", ".h",
            ".cpp", ".hpp", ".sh", ".sql", ".swift", ".scala")
JS_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs")
URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})(?:/tree/([A-Za-z0-9_./-]{1,100}))?")


def squash(s):
    return re.sub(r"\s+", " ", str(s)).strip()


def parse_repo_url(text):
    """Достает владельца, репозиторий и ветку из текста сообщения. Только https://github.com."""
    for m in URL_RE.finditer(str(text)):
        owner, repo, ref = m.group(1), m.group(2), m.group(3)
        if repo.endswith(".git"):
            repo = repo[:-4]
        if ".." in owner or ".." in repo or owner.startswith(".") or repo.startswith(".") or not repo:
            continue
        if ref and (".." in ref or ref.startswith("/") or ref.endswith("/")):
            ref = None
        return {"owner": owner, "repo": repo, "ref": ref, "full": f"{owner}/{repo}"}
    return None


def skip_reason(name):
    low = name.lower()
    base = posixpath.basename(low)
    if base in LOCK_NAMES:
        return "lock-файл"
    if low.endswith(BINARY_EXT):
        return "бинарный файл или картинка"
    if low.endswith(GENERATED_EXT) or any(("/" + low).find("/" + d) >= 0 for d in GENERATED_DIRS):
        return "сгенерированный или вендорный файл"
    return None


def _clean_path(raw):
    p = raw.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p) or any(part == ".." for part in p.split("/")):
        return None
    return posixpath.normpath(p)


def load_zip(data, limits=None):
    """Распаковывает архив GitHub в память: путь -> текст. Без записи на диск, без символьных ссылок и выхода из папки."""
    lim = dict(LIMITS, **(limits or {}))
    files, skipped, gaps = {}, [], []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = [i for i in z.infolist() if not i.is_dir()]
        if len(infos) > lim["max_files"]:
            gaps.append(f"в архиве {len(infos)} файлов, прочитаны первые {lim['max_files']}")
            infos = infos[:lim["max_files"]]
        total = 0
        for info in infos:
            clean = _clean_path(info.filename)
            if clean is None:
                skipped.append({"path": info.filename[:120], "reason": "небезопасный путь"})
                continue
            parts = clean.split("/", 1)
            path = parts[1] if len(parts) == 2 else parts[0]     # первая папка архива: «владелец-репозиторий-sha»
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                skipped.append({"path": path, "reason": "символьная ссылка"})
                continue
            why = skip_reason(path)
            if why:
                skipped.append({"path": path, "reason": why})
                continue
            if info.file_size > lim["max_file_bytes"]:
                skipped.append({"path": path, "reason": "файл крупнее предела"})
                continue
            if total + info.file_size > lim["max_total_bytes"]:
                gaps.append("достигнут предел суммарного размера, остальные файлы не прочитаны")
                break
            raw = z.read(info)
            if b"\x00" in raw[:4096]:
                skipped.append({"path": path, "reason": "бинарный файл"})
                continue
            try:
                files[path] = raw.decode("utf-8")
            except UnicodeDecodeError:
                skipped.append({"path": path, "reason": "не UTF-8"})
                continue
            total += info.file_size
    return files, skipped, gaps


def load_dir(root):
    """То же самое для локальной папки (проба и тесты)."""
    files, skipped = {}, []
    for dirpath, _, names in os.walk(root):
        for n in sorted(names):
            full = os.path.join(dirpath, n)
            path = os.path.relpath(full, root).replace(os.sep, "/")
            why = skip_reason(path)
            if why:
                skipped.append({"path": path, "reason": why})
                continue
            try:
                with open(full, encoding="utf-8") as f:
                    files[path] = f.read()
            except (UnicodeDecodeError, OSError):
                skipped.append({"path": path, "reason": "не UTF-8"})
    return files, skipped


def tree_summary(files):
    """Верхний уровень дерева: папка -> число файлов; расширения -> число файлов."""
    top, ext = {}, {}
    for p in files:
        head = p.split("/", 1)[0] if "/" in p else "(корень)"
        top[head] = top.get(head, 0) + 1
        e = posixpath.splitext(p)[1].lower() or "(без расширения)"
        ext[e] = ext.get(e, 0) + 1
    order = lambda d: sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))
    return {"files": len(files), "top": order(top)[:20], "ext": order(ext)[:12]}


# ---------- граф импортов ----------

def _module_names(path, files):
    """Возможные имена модуля Python для файла."""
    if not path.endswith(".py"):
        return []
    stem = path[:-3]
    dotted = stem.replace("/", ".")
    if dotted.endswith(".__init__"):
        dotted = dotted[: -len(".__init__")]
    names = [dotted]
    first = path.split("/", 1)[0]
    if "/" in path and f"{first}/__init__.py" not in files:   # раскладка src/…: пакет начинается глубже
        rest = dotted.split(".", 1)[1] if "." in dotted else ""
        if rest:
            names.append(rest)
    return [n for n in names if n]


def import_graph(files):
    """Ребра «файл -> файл внутри репозитория». Внешние пакеты в граф не попадают."""
    mods = {}
    for p in files:
        for n in _module_names(p, files):
            mods.setdefault(n, p)

    def resolve(name):
        parts = name.split(".")
        while parts:
            hit = mods.get(".".join(parts))
            if hit:
                return hit
            parts.pop()
        return None

    edges, unparsed = set(), []
    for path, text in files.items():
        if path.endswith(".py"):
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                unparsed.append(path)
                continue
            pkg = path.rsplit("/", 1)[0].replace("/", ".") if "/" in path else ""
            for node in ast.walk(tree):
                targets = []
                if isinstance(node, ast.Import):
                    targets = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        base = pkg.split(".") if pkg else []
                        base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
                        prefix = ".".join(base + ([node.module] if node.module else []))
                    else:
                        prefix = node.module or ""
                    subs = [f"{prefix}.{a.name}".strip(".") for a in node.names]
                    if prefix and not any(mods.get(x) and mods[x] != mods.get(prefix) for x in subs):
                        targets.append(prefix)    # «from пакет import имя»: сам пакет нужен, только если имя не модуль
                    targets += subs
                for t in targets:
                    dst = resolve(t)
                    if dst and dst != path:
                        edges.add((path, dst))
        elif path.endswith(JS_EXT):
            base = posixpath.dirname(path)
            for m in re.finditer(r"""(?:import\s[^'"]*?from\s*|import\s*|require\(\s*)['"](\.{1,2}/[^'"]+)['"]""", text):
                rel = posixpath.normpath(posixpath.join(base, m.group(1)))
                for cand in ("", ".js", ".jsx", ".ts", ".tsx", ".mjs", "/index.js", "/index.ts"):
                    if rel + cand in files and rel + cand != path:
                        edges.add((path, rel + cand))
                        break
    return sorted(edges), unparsed


def graph_hubs(edges, top=8):
    """Файлы, на которые ссылаются чаще всего."""
    deg = {}
    for _, dst in edges:
        deg[dst] = deg.get(dst, 0) + 1
    return sorted(deg.items(), key=lambda kv: (-kv[1], kv[0]))[:top]


def entrypoints(files, configs):
    found = []
    for p, t in files.items():
        if p.endswith(".py") and re.search(r"""if\s+__name__\s*==\s*['"]__main__['"]""", t):
            found.append(p)
    pkg = configs.get("package_json") or {}
    if pkg.get("main") and pkg["main"] in files:
        found.append(pkg["main"])
    return sorted(set(found))[:10]


# ---------- нарезка ----------

def _mk(path, symbol, start, end, lines, kind):
    return {"path": path, "symbol": symbol, "start": start, "end": end, "kind": kind,
            "content": "\n".join(lines[start - 1:end])}


def _cut_lines(path, symbol, start, end, lines, limit, kind):
    """Режет диапазон строк на куски до limit символов строго по границам строк."""
    out, cur_start, size = [], start, 0
    for i in range(start, end + 1):
        add = len(lines[i - 1]) + 1
        if size and size + add > limit:
            out.append((cur_start, i - 1))
            cur_start, size = i, 0
        size += add
    out.append((cur_start, end))
    return [_mk(path, symbol if len(out) == 1 else f"{symbol} (часть {n})", s, e, lines, kind if len(out) == 1 else "ast-part")
            for n, (s, e) in enumerate(out, 1)]


def chunk_python(path, text, limit):
    """Фрагмент = функция или класс целиком. Крупный класс делится по методам, крупная функция по строкам."""
    tree = ast.parse(text)
    lines = text.splitlines()
    covered = [False] * (len(lines) + 2)
    chunks = []

    def span(node):
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        return start, node.end_lineno

    def take(node, prefix=""):
        start, end = span(node)
        name = prefix + node.name
        size = sum(len(lines[i - 1]) + 1 for i in range(start, end + 1))
        if isinstance(node, ast.ClassDef) and size > limit:
            methods = [n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
            head_end = (span(methods[0])[0] - 1) if methods else end
            chunks.extend(_cut_lines(path, name, start, max(start, head_end), lines, limit, "ast"))
            for i in range(start, max(start, head_end) + 1):
                covered[i] = True
            for m in methods:
                take(m, name + ".")
            return
        chunks.extend(_cut_lines(path, name, start, end, lines, limit, "ast"))
        for i in range(start, end + 1):
            covered[i] = True

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            take(node)
    # всё остальное: импорты, константы, запуск. Собираем в «модульные» фрагменты
    rest, run = [], None
    for i in range(1, len(lines) + 1):
        if not covered[i] and lines[i - 1].strip():
            run = [i, i] if run is None else [run[0], i]
        elif run is not None and (covered[i] or not lines[i - 1].strip()):
            if covered[i]:
                rest.append(tuple(run))
                run = None
    if run is not None:
        rest.append(tuple(run))
    for s, e in rest:
        chunks.extend(_cut_lines(path, "(модуль)", s, e, lines, limit, "module"))
    return sorted(chunks, key=lambda c: c["start"])


def chunk_window(path, text, limit, overlap=None):
    """Запасная нарезка для остальных языков: окна по строкам, по возможности на пустой строке, с перекрытием."""
    overlap = LIMITS["window_overlap"] if overlap is None else overlap
    lines = text.splitlines()
    if not lines:
        return []
    out, start = [], 1
    while start <= len(lines):
        size, end, last_blank = 0, start, None
        while end <= len(lines):
            add = len(lines[end - 1]) + 1
            if size and size + add > limit:
                break
            size += add
            if not lines[end - 1].strip():
                last_blank = end
            end += 1
        end -= 1
        if end < len(lines) and last_blank and last_blank > start + (end - start) * 0.6:
            end = last_blank
        out.append(_mk(path, f"строки {start}-{end}", start, end, lines, "window"))
        if end >= len(lines):
            break
        start = max(end + 1 - overlap, start + 1)
    return out


def chunk_file(path, text, limit=None):
    """Возвращает (фрагменты, заметка). Заметка непустая, если пришлось резать окнами."""
    limit = limit or LIMITS["chunk_chars"]
    if path.endswith(".py"):
        try:
            return chunk_python(path, text, limit), None
        except (SyntaxError, ValueError):
            return chunk_window(path, text, limit), f"{path}: Python не разобрался, нарезка окнами"
    if path.endswith(CODE_EXT):
        return chunk_window(path, text, limit), f"{path}: не Python, нарезка окнами без границ функций"
    return [], None


def chunk_repo(files, limit=None, max_chunks=None):
    """Все фрагменты кода репозитория. Возвращает (фрагменты, заметки, число отброшенных по пределу)."""
    max_chunks = max_chunks or LIMITS["max_chunks"]
    chunks, notes, dropped = [], [], 0
    for path in sorted(files):
        got, note = chunk_file(path, files[path], limit)
        if note:
            notes.append(note)
        for c in got:
            if len(chunks) < max_chunks:
                chunks.append(c)
            else:
                dropped += 1
    return chunks, notes, dropped


def naive_split(text, size):
    """Равные куски по числу символов: то, чего скрипт делать НЕ должен (ловушка 1 из ролика)."""
    return [text[i:i + size] for i in range(0, len(text), size)]


def broken_by_naive(text, size):
    """Сколько функций и классов верхнего уровня равные куски разрезали бы пополам."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return 0
    lines = text.splitlines(keepends=True)
    offsets, pos = [0], 0
    for ln in lines:
        pos += len(ln)
        offsets.append(pos)
    cuts = list(range(size, len(text), size))
    broken = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            a, b = offsets[node.lineno - 1], offsets[node.end_lineno]
            if any(a < c < b for c in cuts):
                broken += 1
    return broken


# ---------- конфиги сборки ----------

def parse_dockerfile(text):
    joined = re.sub(r"\\\s*\n", " ", text)
    d = {"from": [], "cmd": None, "entrypoint": None, "expose": [], "copy": [], "run": []}
    for raw in joined.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        word, _, rest = line.partition(" ")
        word, rest = word.upper(), rest.strip()
        if word == "FROM":
            d["from"].append(rest.split(" ")[0])
        elif word in ("CMD", "ENTRYPOINT"):
            try:
                value = " ".join(json.loads(rest)) if rest.startswith("[") else rest
            except ValueError:
                value = rest
            d["cmd" if word == "CMD" else "entrypoint"] = squash(value)
        elif word == "EXPOSE":
            d["expose"] += [p.split("/")[0] for p in rest.split()]
        elif word in ("COPY", "ADD"):
            d["copy"].append(rest)
        elif word == "RUN":
            d["run"].append(rest)
    return d


def parse_requirements(text):
    names = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            names.add(re.split(r"[<>=!~\[; ]", line, 1)[0].lower().replace("_", "-"))
    return names


def parse_configs(files):
    cfg = {}
    for p, t in files.items():
        base = posixpath.basename(p)
        if "/" in p and not base.lower().startswith("dockerfile"):
            continue
        if base.lower() == "dockerfile" or base.lower().startswith("dockerfile."):
            cfg.setdefault("dockerfile", {"path": p, **parse_dockerfile(t)})
        elif base == "requirements.txt":
            cfg["requirements"] = {"path": p, "names": sorted(parse_requirements(t))}
        elif base == "package.json":
            try:
                j = json.loads(t)
                cfg["package_json"] = {"path": p, "scripts": j.get("scripts") or {}, "main": j.get("main"),
                                       "deps": sorted(set((j.get("dependencies") or {}) | (j.get("devDependencies") or {})))}
            except ValueError:
                cfg["package_json_error"] = p
        elif base in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            cfg["compose"] = {"path": p, "services": re.findall(r"^  ([A-Za-z0-9_-]+):\s*$", t, re.M)}
        elif base == "Makefile":
            cfg["makefile"] = {"path": p, "targets": sorted(set(re.findall(r"^([A-Za-z0-9_.-]+):", t, re.M)))}
        elif base in ("pyproject.toml", "setup.py"):
            cfg["python_package"] = p
    return cfg


# ---------- сверка README с файлами ----------

CMD_START = re.compile(r"^(?:sudo\s+)?(?:pip3?|python3?|npm|yarn|pnpm|npx|node|docker(?:-compose)?|make|go|cargo|poetry|uv|bash|sh|\./)\b")


def find_readme(files):
    for p in files:
        if "/" not in p and p.lower().startswith("readme"):
            return p
    return None


def readme_commands(text):
    """Команды запуска из README: строки блоков кода и строки в обратных кавычках."""
    out, in_block = [], False
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("```"):
            in_block = not in_block
            continue
        cands = [line] if in_block else re.findall(r"`([^`]+)`", line)
        for c in cands:
            c = re.sub(r"^[$>]\s*", "", c.strip())
            if c and not c.startswith("#") and CMD_START.match(c):
                out.append({"cmd": squash(c), "line": n})
    seen, uniq = set(), []
    for c in out:
        if c["cmd"] not in seen:
            seen.add(c["cmd"])
            uniq.append(c)
    return uniq[:40]


def verify_command(cmd, files, cfg):
    """Статус команды: confirmed / contradicted / unconfirmed и причина. Саму команду никто не запускает."""
    try:
        t = shlex.split(cmd)
    except ValueError:
        return "unconfirmed", "команда не разобралась"
    if t and t[0] == "sudo":
        t = t[1:]
    if not t:
        return "unconfirmed", "пустая команда"
    head, args = t[0], t[1:]
    exists = lambda p: posixpath.normpath(p.lstrip("./") or ".") in files
    if head in ("pip", "pip3") or (head.startswith("python") and args[:2] == ["-m", "pip"]):
        args = args[2:] if head.startswith("python") else args
        if args[:1] == ["install"]:
            if "-r" in args and args.index("-r") + 1 < len(args):
                f = args[args.index("-r") + 1]
                return ("confirmed", f"файл {f} есть") if exists(f) else ("contradicted", f"файла {f} нет в репозитории")
            if any(a in (".", "-e") for a in args) and "python_package" in cfg:
                return "confirmed", f"есть {cfg['python_package']}"
            if any(a in (".", "-e") for a in args):
                return "contradicted", "нет pyproject.toml и setup.py"
            pkgs = [a.lower().replace("_", "-") for a in args[1:] if not a.startswith("-")]
            names = set((cfg.get("requirements") or {}).get("names", []))
            if pkgs and all(re.split(r"[<>=!~\[]", p, 1)[0] in names for p in pkgs):
                return "confirmed", "пакет есть в requirements.txt"
            return "unconfirmed", "пакета нет в файлах зависимостей"
    elif head.startswith("python"):
        if args[:1] == ["-m"] and len(args) > 1:
            mod = args[1].replace(".", "/")
            hit = exists(mod + ".py") or exists(mod + "/__main__.py") or exists(mod + "/__init__.py")
            return ("confirmed", f"модуль {args[1]} есть") if hit else ("contradicted", f"модуля {args[1]} нет")
        scripts = [a for a in args if a.endswith(".py")]
        if scripts:
            return ("confirmed", f"файл {scripts[0]} есть") if exists(scripts[0]) else ("contradicted", f"файла {scripts[0]} нет")
    elif head in ("npm", "yarn", "pnpm"):
        pkg = cfg.get("package_json")
        if not pkg:
            return "contradicted", "нет package.json"
        sub = args[:1]
        if sub in (["install"], ["ci"], ["i"]) or not sub:
            return "confirmed", "package.json есть"
        script = args[1] if sub == ["run"] and len(args) > 1 else (args[0] if args else "")
        if script in pkg["scripts"]:
            return "confirmed", f"скрипт {script} есть в package.json"
        if script == "start" and pkg.get("main"):
            return "confirmed", "start по main из package.json"
        return "contradicted", f"скрипта {script} нет в package.json"
    elif head == "node" and args:
        return ("confirmed", f"файл {args[0]} есть") if exists(args[0]) else ("contradicted", f"файла {args[0]} нет")
    elif head == "make":
        mk = cfg.get("makefile")
        if not mk:
            return "contradicted", "нет Makefile"
        target = next((a for a in args if not a.startswith("-")), None)
        if target is None or target in mk["targets"]:
            return "confirmed", "цель есть в Makefile"
        return "contradicted", f"цели {target} нет в Makefile"
    elif head == "docker-compose" or (head == "docker" and args[:1] == ["compose"]):
        return ("confirmed", f"есть {cfg['compose']['path']}") if "compose" in cfg else ("contradicted", "нет файла docker-compose")
    elif head == "docker" and args[:1] == ["build"]:
        return ("confirmed", "Dockerfile есть") if "dockerfile" in cfg else ("contradicted", "нет Dockerfile")
    elif head == "docker" and args[:1] == ["run"]:
        return "unconfirmed", "образ из внешнего реестра, по файлам не проверить"
    return "unconfirmed", "для такой команды нет правила проверки"


def verify_readme(files, cfg):
    """Сверка README с Dockerfile и файлами. Возвращает команды с вердиктами и список янтарных находок."""
    readme = find_readme(files)
    result = {"readme": readme, "commands": [], "findings": []}
    if not readme:
        result["findings"].append({"kind": "no_readme", "text": "README в корне не найден: описание запуска придется собирать из файлов"})
        return result
    text = files[readme]
    for c in readme_commands(text):
        status, why = verify_command(c["cmd"], files, cfg)
        result["commands"].append({**c, "status": status, "why": why})
    for c in result["commands"]:
        if c["status"] != "confirmed":
            result["findings"].append({"kind": "command_" + c["status"], "text": f"README (строка {c['line']}): «{c['cmd']}»: {c['why']}",
                                       "cmd": c["cmd"]})
    df = cfg.get("dockerfile")
    if df:
        m = re.search(r"python\s*(?:версии|version)?\s*(3\.\d+)", text, re.I)
        base = next((f for f in df["from"] if f.lower().startswith("python:")), None)
        if m and base:
            have = re.match(r"python:(3\.\d+)", base.lower())
            if have and have.group(1) != m.group(1):
                result["findings"].append({"kind": "python_version",
                                           "text": f"README называет Python {m.group(1)}, а Dockerfile собирается на {base}"})
        ports = set(re.findall(r"(?:localhost|127\.0\.0\.1|0\.0\.0\.0):(\d{2,5})", text)) | set(re.findall(r"(?:порт|port)\s*[:=]?\s*(\d{2,5})", text, re.I))
        if ports and df["expose"] and not ports & set(df["expose"]):
            result["findings"].append({"kind": "port", "text": f"README называет порт {', '.join(sorted(ports))}, а Dockerfile открывает {', '.join(df['expose'])}"})
        cmd = df["entrypoint"] or df["cmd"] or ""
        v, why = verify_command(cmd, files, cfg) if cmd else ("unconfirmed", "")
        if cmd and v == "contradicted":
            result["findings"].append({"kind": "dockerfile_cmd", "text": f"Dockerfile запускает «{cmd}»: {why}"})
        for c in df["copy"]:
            src = c.split()[0] if c.split() else ""
            if src and not src.startswith("--") and "*" not in src and src not in (".", "./") and not exists_path(src, files):
                result["findings"].append({"kind": "dockerfile_copy", "text": f"Dockerfile копирует «{src}», такого пути нет в репозитории"})
    return result


def exists_path(p, files):
    p = posixpath.normpath(p.lstrip("./") or ".")
    return p in files or any(f.startswith(p.rstrip("/") + "/") for f in files)


# ---------- модель и отчёт ----------

PROMPT = (
    "Ты помогаешь разработчику разобраться в чужом репозитории. Отвечай ТОЛЬКО одним JSON-объектом: "
    '{"summary": "2-3 предложения: что это за проект", '
    '"components": [{"name": "компонент", "role": "что делает, одна фраза", "files": ["путь/из/списка"]}], '
    '"run": [{"step": "шаг запуска", "command": "команда"}], "unknown": ["что неясно"]}. '
    "Все текстовые значения пиши на русском языке. Файлы называй только из списка ниже. Команды запуска бери ТОЛЬКО из списка подтверждённых команд; "
    "если подходящей нет, оставь run пустым и напиши об этом в unknown. README может быть устаревшим: "
    "ему верь только там, где команды подтверждены. Не придумывай файлы и команды.\n\n"
)


def build_prompt(files, info, limit=None):
    """Запрос к модели: сводка по дереву, граф, подтвержденные команды, начало README (с оговоркой)."""
    limit = limit or LIMITS["prompt_chars"]
    ver = info["verify"]
    parts = [PROMPT, "ФАЙЛЫ (первые 100):\n" + "\n".join(sorted(files)[:100]),
             "ГЛАВНЫЕ УЗЛЫ ГРАФА ИМПОРТОВ (файл: сколько файлов на него ссылается):\n" +
             ("\n".join(f"{p}: {n}" for p, n in info["hubs"]) or "(нет)"),
             "ТОЧКИ ВХОДА:\n" + ("\n".join(info["entrypoints"]) or "(не найдены)")]
    df = info["configs"].get("dockerfile")
    if df:
        parts.append(f"DOCKERFILE: from={df['from']}, cmd={df['entrypoint'] or df['cmd']}, expose={df['expose']}")
    ok = [c["cmd"] for c in ver["commands"] if c["status"] == "confirmed"]
    parts.append("ПОДТВЕРЖДЁННЫЕ КОМАНДЫ ЗАПУСКА:\n" + ("\n".join(ok) or "(нет)"))
    if ver["readme"]:
        parts.append("НАЧАЛО README (может быть устаревшим):\n" + files[ver["readme"]][:1200])
    text = "\n\n".join(parts)
    return text[:limit]


def parse_model(response, files, confirmed):
    """Разбор ответа модели. Несуществующие файлы и команды вне списка не принимаются, а помечаются янтарным."""
    warns = []
    try:
        s = str(response)
        data = json.loads(s[s.index("{"): s.rindex("}") + 1])
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, TypeError):
        return {"summary": "", "components": [], "run": [], "unknown": []}, ["ответ модели не разобрался как JSON"]
    comps = []
    for c in (data.get("components") or [])[:8]:
        if not isinstance(c, dict) or not str(c.get("name") or "").strip():
            continue
        good = []
        for f in (c.get("files") or [])[:8]:
            if f in files:
                good.append(f)
            else:
                warns.append(f"модель назвала файл «{str(f)[:80]}», которого нет в репозитории")
        comps.append({"name": squash(c["name"])[:80], "role": squash(c.get("role") or "")[:300], "files": good})
    confirmed_set = {squash(c) for c in confirmed}
    run = []
    for r in (data.get("run") or [])[:8]:
        if not isinstance(r, dict):
            continue
        cmd = squash(r.get("command") or "")
        ok = cmd in confirmed_set
        if cmd and not ok:
            warns.append(f"модель предложила команду «{cmd[:100]}», её нет среди подтвержденных по файлам")
        run.append({"step": squash(r.get("step") or "")[:200], "command": cmd[:200], "confirmed": ok})
    return {"summary": squash(data.get("summary") or "")[:600], "components": comps, "run": run,
            "unknown": [squash(u)[:200] for u in (data.get("unknown") or [])[:6] if isinstance(u, str)]}, warns


def clip(text, limit=3900):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def card(result, chat_id):
    """Сообщения Telegram. Все неподтвержденное идет отдельным янтарным блоком."""
    m, st = result.get("map") or {}, result.get("stats") or {}
    lines = [f"Разбор репозитория {result.get('repo', '?')}: карта архитектуры (черновик, модель может ошибаться)"]
    if m.get("summary"):
        lines += ["", m["summary"]]
    if m.get("components"):
        lines += ["", "Компоненты:"]
        lines += [f"• {c['name']}: {c['role']}" + (f" ({', '.join(c['files'][:3])})" if c["files"] else "") for c in m["components"]]
    steps = [r for r in m.get("run", []) if r["confirmed"]]
    if steps:
        lines += ["", "Как запустить (команды подтверждены файлами репозитория):"]
        lines += [f"{i}. {r['step']}: {r['command']}" for i, r in enumerate(steps, 1)]
    amber = list(result.get("amber") or [])
    if amber:
        lines += ["", "🟡 ЯНТАРНОЕ ПРЕДУПРЕЖДЕНИЕ: проверьте вручную, это не подтверждено файлами"]
        lines += [f"🟡 {a}" for a in amber[:12]]
        if len(amber) > 12:
            lines.append(f"🟡 … и еще {len(amber) - 12}")
    gaps = result.get("gaps") or []
    if gaps:
        lines += ["", "Не удалось:"] + [f"− {g}" for g in gaps[:6]]
    lines += ["", f"Файлов {st.get('files', 0)}, фрагментов {st.get('chunks', 0)} (по функциям Python {st.get('ast_files', 0)} файлов, окнами {st.get('window_files', 0)}), "
                  f"разбор занял {result.get('duration_s', 0)} с. Время зависит от железа и видеокарты."]
    return [{"method": "sendMessage", "body": {"chat_id": chat_id, "text": clip("\n".join(lines))}}]


def analyze_files(files, skipped=None, limit=None, max_chunks=None):
    """Статический разбор без моделей: всё, что скрипт знает о репозитории сам."""
    cfg = parse_configs(files)
    edges, unparsed = import_graph(files)
    max_chunks = max_chunks or LIMITS["max_chunks"]
    chunks, notes, dropped = chunk_repo(files, limit, max_chunks)
    verify = verify_readme(files, cfg)
    ast_files = {c["path"] for c in chunks if c["kind"] != "window"}
    window_files = {c["path"] for c in chunks if c["kind"] == "window"}
    gaps = list(notes[:5]) + [f"{p}: Python не разобрался, граф импортов неполный" for p in unparsed[:3]]
    if dropped:
        gaps.append(f"фрагментов больше предела {max_chunks}, не попало в базу: {dropped}")
    return {"configs": cfg, "tree": tree_summary(files), "edges": edges, "hubs": graph_hubs(edges), "entrypoints": entrypoints(files, cfg),
            "chunks": chunks, "verify": verify, "gaps": gaps, "skipped": skipped or [],
            "stats": {"files": len(files), "chunks": len(chunks), "ast_files": len(ast_files), "window_files": len(window_files),
                      "edges": len(edges), "dropped": dropped}}


DEMO_CHARS = 450


def demo(path):
    files, skipped = load_dir(path)
    info = analyze_files(files, skipped, limit=DEMO_CHARS)
    print(f"Файлов прочитано: {info['stats']['files']}, пропущено: {len(skipped)}")
    print("Дерево:", ", ".join(f"{k} ({v})" for k, v in info["tree"]["top"]))
    print(f"\nГраф импортов: {info['stats']['edges']} связей. Главные узлы:")
    for p, n in info["hubs"]:
        print(f"  {p}: на него ссылаются {n}")
    print(f"\nНарезка (предел {DEMO_CHARS} символов): {info['stats']['chunks']} фрагментов, по функциям Python {info['stats']['ast_files']} файлов, окнами {info['stats']['window_files']}")
    broken = sum(broken_by_naive(t, DEMO_CHARS) for p, t in files.items() if p.endswith(".py"))
    parts = sum(1 for c in info["chunks"] if c["kind"] == "ast-part")
    print(f"Равные куски по {DEMO_CHARS} символов разрезали бы функций и классов пополам: {broken}.")
    print(f"Нарезка по границам: функция целиком, и только функция длиннее предела делится по строкам (таких частей: {parts})")
    print("\nСверка README:")
    for c in info["verify"]["commands"]:
        print(f"  [{c['status']}] {c['cmd']}: {c['why']}")
    for f in info["verify"]["findings"]:
        if f["kind"] in ("python_version", "port", "dockerfile_cmd", "dockerfile_copy"):
            print("  🟡", f["text"])
    for g in info["gaps"]:
        print("  Заметка:", g)
    print("\n(Модели и сеть не использовались.)")


if __name__ == "__main__":
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    demo(sys.argv[1] if len(sys.argv) > 1 else "sample_repo")
