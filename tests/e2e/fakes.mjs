// Fake Telegram Bot API + fake Gemini for end-to-end tests. No dependencies: node tests/e2e/fakes.mjs
// - POST /bot<token>/sendMessage            records outgoing Telegram messages (GET/DELETE /_sent to read/clear)
// - POST .../models/<m>:generateContent     plays the Router, Dispatcher and QA agents with fixed answers
// Point n8n at it with the Telegram credential's Base URL and the Gemini credential's Host: http://127.0.0.1:8899
import { createServer } from 'node:http';

const PORT = Number(process.env.FAKES_PORT ?? 8899);
const sent = [];
const geminiLog = [];

const reply = (parts) => ({
  candidates: [{ content: { role: 'model', parts }, finishReason: 'STOP', index: 0 }],
  usageMetadata: { promptTokenCount: 100, candidatesTokenCount: 20, totalTokenCount: 120 },
});
const call = (name, args) => reply([{ functionCall: { name, args } }]);
const text = (t) => reply([{ text: t }]);

function lastUserText(contents) {
  for (const c of [...contents].reverse())
    for (const p of c.parts ?? []) if (c.role === 'user' && p.text) return p.text;
  return '';
}

function gemini(req) {
  const system = JSON.stringify(req.systemInstruction ?? '') + JSON.stringify(req.contents?.[0] ?? '');
  const tools = (req.tools ?? []).flatMap((t) => t.functionDeclarations ?? []);
  const format = tools.find((t) => /format_final/i.test(t.name));
  const tool = tools.find((t) => !/format_final/i.test(t.name));
  const toolResults = (req.contents ?? []).flatMap((c) => c.parts ?? []).filter((p) => p.functionResponse);
  const msg = lastUserText(req.contents ?? []);
  let answer;

  if (system.includes('Router agent')) {
    if (msg.includes('BADJSON')) return text('Sorry, I am not able to answer in that format.');
    // like the real Router: the location can come from earlier messages (chat memory), and it asks when there's none
    const conversation = (req.contents ?? []).filter((c) => c.role === 'user').flatMap((c) => c.parts ?? []).map((p) => p.text ?? '').join('\n');
    const location = conversation.match(/room\s*(\d+)|\b(lobby|pool|gym)\b/i)?.slice(1).find(Boolean) ?? '';
    const base = { category: 'hvac', urgency: 'normal', summary: 'AC not cooling', location };
    answer = /thank/i.test(msg) ? { ...base, needs_ticket: false, category: 'other', summary: 'Guest said thanks', reply: "You're welcome!" }
      : !location ? { ...base, needs_ticket: false, reply: 'Sorry about that! Which room or area is this in?' }
      : { ...base, needs_ticket: true, reply: 'Sorry about that, a technician is on the way.' };
  } else if (system.includes('Dispatcher agent')) {
    if (!toolResults.length && tool) {
      const key = Object.keys(tool.parameters?.properties ?? { category: 1 })[0] ?? 'category';
      return call(tool.name, { [key]: 'hvac' });
    }
    const rows = JSON.stringify(toolResults);
    // prefer the technician the e2e run created, else the first one listed
    const e2e = rows.match(/\\?"id\\?":\s*\\?"?(\d+)\\?"?,\s*\\?"name\\?":\s*\\?"E2E/);
    const first = rows.match(/\\?"id\\?":\s*\\?"?(\d+)/);
    answer = { technician_id: Number((e2e ?? first)?.[1] ?? 0), reason: 'fewest open jobs' };
  } else if (system.includes('QA agent')) {
    const pass = /replaced|repaired/i.test(msg);
    answer = { pass, reason: pass ? 'note describes a repair matching the fault' : 'note does not describe a fix' };
  } else {
    return text('unknown agent');
  }

  if (format) {
    const props = format.parameters?.properties ?? {};
    return call(format.name, props.output && !(Object.keys(answer)[0] in props) ? { output: answer } : answer);
  }
  return text('```json\n' + JSON.stringify({ output: answer }) + '\n```');
}

createServer(async (req, res) => {
  let body = '';
  for await (const chunk of req) body += chunk;
  const json = (code, data) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(data)); };
  const url = new URL(req.url, 'http://x');

  if (url.pathname === '/_sent') {
    if (req.method === 'DELETE') sent.length = 0;
    return json(200, sent);
  }
  if (url.pathname === '/_gemini') return json(200, geminiLog);
  if (req.method === 'POST' && /^\/bot[^/]+\/sendMessage$/.test(url.pathname)) {
    const m = req.headers['content-type']?.includes('json') ? JSON.parse(body) : Object.fromEntries(new URLSearchParams(body));
    sent.push({ to: String(m.chat_id), text: m.text });
    return json(200, { ok: true, result: { message_id: sent.length, chat: { id: m.chat_id }, text: m.text } });
  }
  if (req.method === 'POST' && /:(stream)?[gG]enerateContent$/.test(url.pathname)) {
    // "QUOTA" in a conversation makes the primary (lite) model answer like an exhausted free tier
    if (url.pathname.includes('flash-lite') && body.includes('QUOTA')) {
      geminiLog.push({ path: url.pathname, request: JSON.parse(body), response: '429' });
      return json(429, { error: { code: 429, status: 'RESOURCE_EXHAUSTED', message: 'You exceeded your current quota' } });
    }
    const out = gemini(JSON.parse(body));
    geminiLog.push({ path: url.pathname, request: JSON.parse(body), response: out });
    if (url.pathname.includes('stream')) {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      return res.end(`data: ${JSON.stringify(out)}\r\n\r\n`);
    }
    return json(200, out);
  }
  json(404, { error: `fake has no route for ${req.method} ${url.pathname}` });
}).listen(PORT, '127.0.0.1', () => console.log(`fakes listening ${PORT}`));
