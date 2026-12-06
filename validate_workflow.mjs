// Прогон узлов Code из xray_n8n.json с подставными данными. Запуск: node validate_workflow.mjs
import { readFileSync } from 'node:fs';

const wf = JSON.parse(readFileSync(new URL('./xray_n8n.json', import.meta.url), 'utf8'));
const sql = readFileSync(new URL('./init.sql', import.meta.url), 'utf8');
const results = [];
const ok = (name, cond, extra = '') => { results.push(Boolean(cond)); console.log((cond ? 'PASS ' : 'FAIL ') + name + (cond ? '' : '  ' + JSON.stringify(extra))); };
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const node = (name) => wf.nodes.find((n) => n.name === name);
const run = async (name, json, nodes = {}) => new AsyncFunction('$json', '$', node(name).parameters.jsCode)(json, (n) => ({ item: { json: nodes[n] } }));

const names = wf.nodes.map((n) => n.name);
ok('все связи ведут на существующие узлы', Object.entries(wf.connections).every(([from, c]) => names.includes(from) && c.main.flat().every((l) => names.includes(l.node))));
ok('все узлы, кроме триггера, достижимы', names.filter((n) => n !== 'Telegram Trigger').every((n) => Object.values(wf.connections).some((c) => c.main.flat().some((l) => l.node === n))));
ok('идентификаторы подключений пустые', wf.nodes.every((n) => Object.values(n.credentials || {}).every((c) => c.id === '' && c.name === '')));
ok('нет webhookId и instanceId', !JSON.stringify(wf).match(/webhookId|instanceId/));
ok('данные выполнений не сохраняются', wf.settings.saveDataSuccessExecution === 'none' && wf.settings.saveDataErrorExecution === 'none');
ok('ссылки $(...) указывают на существующие узлы', [...JSON.stringify(wf).matchAll(/\$\('([^']+)'\)/g)].every((m) => names.includes(m[1])));
ok('у узлов уникальные имена и id', new Set(names).size === names.length && new Set(wf.nodes.map((n) => n.id)).size === names.length);
ok('в сценарии нет токена GitHub', !JSON.stringify(wf).includes('GITHUB_TOKEN'));
ok('токен бота только через $env', !/\d{6,}:[A-Za-z0-9_-]{20,}/.test(JSON.stringify(wf)) && JSON.stringify(wf).includes('$env.BOT_TOKEN'));
ok('ответ сервиса не теряется при ошибке сети', node('Analyze').onError === 'continueRegularOutput');
ok('разбор не обрывается по таймауту n8n раньше сервиса', node('Analyze').parameters.options.timeout >= 3600000);
const queries = wf.nodes.filter((n) => n.type.endsWith('postgres'));
ok('число параметров SQL совпадает', queries.every((n) => {
  const used = new Set(n.parameters.query.match(/\$\d/g));
  const inner = n.parameters.options.queryReplacement.match(/\{\{\s*\[([\s\S]*)\]\s*\}\}/)[1];
  let depth = 0, count = 1;
  for (const ch of inner) { if ('([{'.includes(ch)) depth++; else if (')]}'.includes(ch)) depth--; else if (ch === ',' && !depth) count++; }
  return used.size === count;
}));
ok('все функции из запросов есть в init.sql', queries.every((n) => sql.includes('CREATE FUNCTION ' + n.parameters.query.match(/SELECT (\w+)\(/)[1] + '(')));

const msg = (text, type = 'private', id = 7) => ({ message: { chat: { id, type }, text } });
let r = (await run('Route', msg('/start')))[0]?.json;
ok('/start отдает номер чата', r.type === 'start' && r.chatId === 7, r);
r = (await run('Route', msg('разбери https://github.com/octo/hello-world пожалуйста')))[0]?.json;
ok('ссылка на репозиторий находится', r.type === 'repo' && r.url === 'https://github.com/octo/hello-world' && r.chatId === 7, r);
r = (await run('Route', msg('https://github.com/octo/hello/tree/dev/x')))[0]?.json;
ok('ссылка с веткой', r.url === 'https://github.com/octo/hello/tree/dev/x', r);
ok('чужой хост игнорируется', (await run('Route', msg('https://evil.example/octo/hello'))).length === 0);
ok('github.com.evil.ru игнорируется', (await run('Route', msg('https://github.com.evil.ru/a/b'))).length === 0);
ok('http без s игнорируется', (await run('Route', msg('http://github.com/a/b'))).length === 0);
ok('групповой чат игнорируется', (await run('Route', msg('https://github.com/a/b', 'group'))).length === 0);
ok('обычный текст игнорируется', (await run('Route', msg('привет'))).length === 0);
ok('служебное обновление без сообщения игнорируется', (await run('Route', { edited_message: {} })).length === 0);

const state = { chat_id: 7 };
r = await run('Split Replies', { state: { replies: [{ chat_id: 7, text: 'a' }, { chat_id: 8, text: 'b' }] } });
ok('ответы базы разложены по сообщениям', r.length === 2 && r[1].json.body.chat_id === 8 && r[0].json.method === 'sendMessage', r);
ok('нет ответов: ничего не отправляется', (await run('Split Replies', { state: { event: 'none' } })).length === 0);
r = await run('Split Messages', {}, { 'Start Job': { state }, Analyze: { messages: [{ method: 'sendMessage', body: { chat_id: 7, text: 'x' } }] } });
ok('сообщения сервиса уходят как есть', r.length === 1 && r[0].json.body.text === 'x', r);
r = await run('Split Messages', {}, { 'Start Job': { state }, Analyze: { error: 'timeout' } });
ok('сервис не ответил: пользователь все равно получает сообщение', r.length === 1 && r[0].json.body.chat_id === 7 && r[0].json.body.text.includes('не удался'), r);

console.log('\n' + results.filter(Boolean).length + '/' + results.length);
process.exit(results.every(Boolean) ? 0 : 1);
