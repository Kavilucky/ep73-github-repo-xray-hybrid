-- Эпизод 73, пример. SQL на живом PostgreSQL не запускался: проверьте на тестовой базе.
-- Выполняется только при первом запуске пустой базы. Нужен образ с pgvector (pgvector/pgvector:pg16).

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE users (
  chat_id bigint PRIMARY KEY,                 -- номер личного чата с ботом
  name    text NOT NULL,
  active  boolean NOT NULL DEFAULT true
);
-- INSERT INTO users (chat_id, name) VALUES (111111111, 'Разработчик');

CREATE TABLE jobs (
  id          bigserial PRIMARY KEY,
  chat_id     bigint NOT NULL REFERENCES users,
  url         text NOT NULL,
  repo        text NOT NULL DEFAULT '',
  status      text NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
  map         jsonb NOT NULL DEFAULT '{}',    -- карта архитектуры от модели (после разбора ответа)
  amber       jsonb NOT NULL DEFAULT '[]',    -- неподтвержденное: янтарные предупреждения
  gaps        jsonb NOT NULL DEFAULT '[]',    -- что не удалось
  stats       jsonb NOT NULL DEFAULT '{}',
  duration_s  int NOT NULL DEFAULT 0,
  started_at  timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz
);

CREATE TABLE chunks (
  id         bigserial PRIMARY KEY,
  job_id     bigint NOT NULL REFERENCES jobs ON DELETE CASCADE,
  path       text NOT NULL,
  symbol     text NOT NULL,                   -- функция, класс или «строки a-b» при нарезке окнами
  start_line int NOT NULL,
  end_line   int NOT NULL,
  kind       text NOT NULL CHECK (kind IN ('ast', 'ast-part', 'module', 'window')),
  content    text NOT NULL,
  embedding  vector(1024)                     -- bge-m3: 1024 числа; NULL, если векторы не построились
);
CREATE INDEX chunks_job ON chunks (job_id);
CREATE INDEX chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);

CREATE FUNCTION say(p_chat bigint, p_text text) RETURNS jsonb LANGUAGE sql AS $$
  SELECT jsonb_build_object('event', 'none', 'replies', jsonb_build_array(jsonb_build_object('chat_id', p_chat, 'text', p_text)));
$$;

-- Ссылка из Telegram. Чужие чаты не запускают разбор; одновременно у одного чата идет один разбор.
CREATE FUNCTION start_job(p_chat bigint, p_url text) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
  j jobs%ROWTYPE;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM users WHERE chat_id = p_chat AND active) THEN
    RETURN jsonb_build_object('event', 'none');
  END IF;
  IF EXISTS (SELECT 1 FROM jobs WHERE chat_id = p_chat AND status = 'running' AND started_at > now() - interval '2 hours') THEN
    RETURN say(p_chat, 'Прошлый разбор еще идет. Дождитесь карты и пришлите ссылку снова.');
  END IF;
  INSERT INTO jobs (chat_id, url) VALUES (p_chat, left(p_url, 300)) RETURNING * INTO j;
  RETURN jsonb_build_object('event', 'started', 'job_id', j.id, 'chat_id', p_chat, 'url', j.url);
END $$;

-- Результат разбора. Фрагменты пишутся вместе с векторами; если векторов нет, строка сохраняется с NULL.
CREATE FUNCTION save_job(p_job bigint, p_result jsonb) RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
  j jobs%ROWTYPE;
BEGIN
  SELECT * INTO j FROM jobs WHERE id = p_job FOR UPDATE;
  IF j.id IS NULL OR j.status <> 'running' THEN
    RETURN jsonb_build_object('event', 'none');
  END IF;
  UPDATE jobs SET
    status      = CASE WHEN COALESCE((p_result->>'ok')::boolean, false) THEN 'done' ELSE 'failed' END,
    repo        = left(COALESCE(p_result->>'repo', ''), 200),
    map         = COALESCE(p_result->'map', '{}'::jsonb),
    amber       = COALESCE(p_result->'amber', '[]'::jsonb),
    gaps        = COALESCE(p_result->'gaps', '["сервис разбора не ответил"]'::jsonb),
    stats       = COALESCE(p_result->'stats', '{}'::jsonb),
    duration_s  = COALESCE((p_result->>'duration_s')::int, 0),
    finished_at = now()
  WHERE id = p_job;
  DELETE FROM chunks WHERE job_id = p_job;
  INSERT INTO chunks (job_id, path, symbol, start_line, end_line, kind, content, embedding)
  SELECT p_job, e->>'path', e->>'symbol', (e->>'start')::int, (e->>'end')::int, e->>'kind', e->>'content',
         CASE WHEN jsonb_typeof(e->'embedding') = 'array' THEN (e->'embedding')::text::vector END
  FROM jsonb_array_elements(COALESCE(p_result->'chunks', '[]'::jsonb)) e;
  RETURN jsonb_build_object('event', 'saved', 'job_id', p_job);
END $$;

-- Поиск по смыслу внутри одного разбора. p_query: вектор запроса текстом, например '[0.1,0.2,...]' (1024 числа).
CREATE FUNCTION search_chunks(p_job bigint, p_query text, p_k int DEFAULT 5)
RETURNS TABLE (path text, symbol text, start_line int, end_line int, distance real) LANGUAGE sql STABLE AS $$
  SELECT c.path, c.symbol, c.start_line, c.end_line, (c.embedding <=> p_query::vector)::real
  FROM chunks c WHERE c.job_id = p_job AND c.embedding IS NOT NULL
  ORDER BY c.embedding <=> p_query::vector LIMIT LEAST(GREATEST(p_k, 1), 50);
$$;
