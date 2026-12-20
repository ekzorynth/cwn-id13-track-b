'use strict';
// InvoiceFlow mock-ai: ผลมาจากชื่อไฟล์ (X-Item-Name) · ไม่มี dependency
const http = require('http');

const PORT = Number(process.env.PORT || 8001);
const DELAY = Number(process.env.MOCK_DELAY_MS || 200);
const seen = new Map(); // ตัวนับ fail2 เมื่อไม่มี X-Attempt

function decodeName(h) {
  if (!h) return '';
  try { return decodeURIComponent(String(h)); } catch { return String(h); }
}

function money(cents) {
  const digits = cents.replace(/^0+(?=\d)/, '').padStart(3, '0');
  return digits.slice(0, -2) + '.' + digits.slice(-2);
}

function completion(name) {
  const [, net, vat, gross, missing] = /^n(\d+)_v(\d+)_g(\d+)_m([0-4])(?!\d)/i.exec(name)
    || ['', '10000', '700', '10700', '0'];
  const fields = ['invoice_no', 'invoice_date', 'seller', 'client'];
  const invoice = Object.fromEntries(fields.map((key, i) => [key, i < Number(missing) ? null : 'MOCK']));
  invoice.net = money(net);
  invoice.vat = money(vat);
  invoice.gross = /^0+$/.test(gross) ? null : money(gross);
  const content = JSON.stringify(invoice);
  const start = content.lastIndexOf('"gross":') + '"gross":'.length;
  const tokens = [content.slice(0, start), content.slice(start, -1), '}'];
  return {
    model: 'invoice',
    object: 'chat.completion',
    choices: [{
      index: 0,
      message: { role: 'assistant', content },
      logprobs: { content: tokens.map(token => ({ token, logprob: -0.10536 })) },
      finish_reason: 'stop',
    }],
  };
}

function send(res, code, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(code, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) });
  res.end(body);
}

http.createServer((req, res) => {
  const path = (req.url || '').split('?')[0];
  if (req.method === 'GET' && path === '/health') return send(res, 200, { status: 'ok' });
  if (req.method !== 'POST' || path !== '/v1/chat/completions') return send(res, 404, { error: 'not found' });
  req.resume();
  req.on('end', () => {
    const name = decodeName(req.headers['x-item-name']);
    const lower = name.toLowerCase();
    // slow1 = ครั้งแรกตอบช้ากว่า timeout 60 วินาทีของ Dispatcher ใช้ทดสอบ G5
    const delay = lower.includes('slow1') && Number(req.headers['x-attempt'] || 1) === 1 ? 70_000 : DELAY;
    setTimeout(() => {
      if (lower.includes('poison')) return send(res, 500, { error: 'poison' });
      if (lower.includes('fail2')) {
        let attempt = parseInt(req.headers['x-attempt'], 10);
        if (!Number.isFinite(attempt)) { attempt = (seen.get(name) || 0) + 1; seen.set(name, attempt); }
        if (attempt <= 2) return send(res, 500, { error: 'fail2', attempt });
      }
      const out = completion(name);
      if (lower.includes('badjson')) out.choices[0].message.content = 'invoice total is 107'; // โมเดลตอบไม่เป็น JSON
      send(res, 200, out);
    }, delay);
  });
}).listen(PORT, '0.0.0.0', () => console.log(`mock-ai listening on ${PORT}`));
