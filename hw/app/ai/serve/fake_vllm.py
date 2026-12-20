#!/usr/bin/env python3
"""fake_vllm · เซิร์ฟเวอร์แทน vLLM สำหรับซ้อม cluster.sh · NGINX · eval · loadgen โดยไม่มี GPU (InvoiceFlow)

    python3 ai/serve/fake_vllm.py --port 8001 --model Qwen/Qwen3-VL-2B-Instruct --max-num-seqs 256

รับคำขอแบบเดียวกับ vLLM (OpenAI chat completions) ไลบรารีมาตรฐานของ Python อย่างเดียว:
  POST /v1/chat/completions   stream: false -> คำตอบเต็ม · stream: true -> SSE ทีละ token จบด้วย [DONE]
                              logprobs: true -> choices[].logprobs.content ทุก token (top_logprobs ตามคำขอ)
                              stream_options.include_usage -> chunk สุดท้ายมี usage (choices ว่าง) แบบ vLLM
  GET  /health                200 (body ว่างแบบ vLLM)
  GET  /v1/models             {"data":[{"id":"invoice","root":"<--model>","max_model_len":...}]} (cluster.sh ใช้ตรวจโมเดล)
  GET  /metrics               vllm:num_requests_running / vllm:num_requests_waiting

คำตอบเป็น JSON 7 ช่องตามโจทย์ · logprob รวมของ token ในค่าช่อง gross = -0.10536 จึงได้ conf_pct = 90 เหมือน mock-ai
เวลา: รอคิวตาม --max-num-seqs (เหมือน scheduler ของ vLLM) · token แรกหลัง --ttft-ms · token ถัดไปทุก --tpot-ms
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import signal
import socket
import sys
import time
import uuid

ANSWER = {"invoice_no": "40378170", "invoice_date": "10/15/2012",
          "seller": "Patel, Thompson and Montgomery 356 Kyle Vista New James, MA 46228",
          "client": "Jackson, Odonnell and Jackson 267 John Track Suite 841 Jenniferville, PA 98601",
          "net": "$ 8 250,00", "vat": "$ 575,67", "gross": "$ 8 825,67"}
MAIN_LOGPROB = -0.10536          # ผลรวมของ token ในค่าช่อง gross -> exp() = 0.90
OTHER_LOGPROB = -0.0005


def build_tokens() -> tuple[str, list[tuple[str, float]]]:
    """แบ่งข้อความคำตอบเป็น token สั้น ๆ โดยขอบ token ตรงกับขอบค่าช่อง gross พอดี"""
    text = json.dumps(ANSWER, ensure_ascii=False)
    m = re.search(r'"gross"\s*:\s*"([^"]*)"', text)
    a, b = m.start(1), m.end(1)

    def chunks(s: str) -> list[str]:
        return re.findall(r"\s?[A-Za-z]+|\s?\d{1,3}|\s?[^\sA-Za-z\d]|\s", s)

    head, value, tail = chunks(text[:a]), chunks(text[a:b]), chunks(text[b:])
    assert "".join(head + value + tail) == text
    toks = [(t, OTHER_LOGPROB) for t in head]
    toks += [(t, MAIN_LOGPROB / len(value)) for t in value]
    toks += [(t, OTHER_LOGPROB) for t in tail]
    return text, toks


TEXT, TOKENS = build_tokens()


def http_chunk(payload: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(payload), payload)


def sse(obj) -> bytes:
    return http_chunk(b"data: " + json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode() + b"\n\n")


def plain(status: bytes, obj, ctype: bytes = b"application/json") -> bytes:
    body = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
    return b"HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n%s" % (status, ctype, len(body), body)


SSE_HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\n"
            b"Cache-Control: no-cache\r\nTransfer-Encoding: chunked\r\n\r\n")


def lp_entry(tok: str, lp: float, top: int) -> dict:
    e = {"token": tok, "logprob": lp, "bytes": list(tok.encode())}
    e["top_logprobs"] = [dict(e)] if top else []
    return e


class Server:
    def __init__(self, a):
        self.a = a
        self.sem = asyncio.Semaphore(a.max_num_seqs)
        self.running = 0
        self.waiting = 0

    async def chat(self, writer, body: bytes):
        try:
            req = json.loads(body or b"{}")
        except ValueError:
            writer.write(plain(b"400 Bad Request", {"error": {"message": "invalid JSON"}}))
            return
        if req.get("model") != self.a.served_model_name:
            writer.write(plain(b"404 Not Found", {"error": {"message": f"The model `{req.get('model')}` does not exist."}}))
            return
        stream = bool(req.get("stream", False))
        want_lp = bool(req.get("logprobs", False))
        top = int(req.get("top_logprobs") or 0)
        max_tokens = int(req.get("max_tokens") or 256)
        toks = TOKENS[:max_tokens]
        finish = "stop" if len(toks) == len(TOKENS) else "length"
        prompt_tokens = 1200 + len(json.dumps(req.get("messages", ""))) // 4000   # ภาพ 1280 px ~ 1.2k token
        usage = {"prompt_tokens": prompt_tokens, "completion_tokens": len(toks),
                 "total_tokens": prompt_tokens + len(toks)}
        rid, created, model = "chatcmpl-" + uuid.uuid4().hex, int(time.time()), self.a.served_model_name
        ttft, tpot = self.a.ttft_ms / 1000.0, self.a.tpot_ms / 1000.0
        loop = asyncio.get_running_loop()

        self.waiting += 1
        async with self.sem:
            self.waiting -= 1
            self.running += 1
            try:
                t0 = loop.time()
                if not stream:
                    await asyncio.sleep(ttft + tpot * max(0, len(toks) - 1))
                    choice = {"index": 0, "message": {"role": "assistant", "content": "".join(t for t, _ in toks)},
                              "logprobs": {"content": [lp_entry(t, lp, top) for t, lp in toks]} if want_lp else None,
                              "finish_reason": finish}
                    writer.write(plain(b"200 OK", {"id": rid, "object": "chat.completion", "created": created,
                                                   "model": model, "choices": [choice], "usage": usage}))
                    await writer.drain()
                    return
                base = {"id": rid, "object": "chat.completion.chunk", "created": created, "model": model}
                inc_usage = bool((req.get("stream_options") or {}).get("include_usage"))
                await asyncio.sleep(ttft)
                writer.write(SSE_HEAD + sse(dict(base, choices=[{"index": 0, "delta": {"role": "assistant", "content": ""},
                                                                 "logprobs": None, "finish_reason": None}])))
                for k, (tok, lp) in enumerate(toks):
                    d = t0 + ttft + k * tpot - loop.time()       # ตารางเวลาแบบสัมบูรณ์ ตื่นช้าไม่สะสม
                    if d > 0:
                        await asyncio.sleep(d)
                    last = k == len(toks) - 1
                    writer.write(sse(dict(base, choices=[{
                        "index": 0, "delta": {"content": tok},
                        "logprobs": {"content": [lp_entry(tok, lp, top)]} if want_lp else None,
                        "finish_reason": finish if last else None}])))
                    await writer.drain()
                if inc_usage:
                    writer.write(sse(dict(base, choices=[], usage=usage)))
                writer.write(http_chunk(b"data: [DONE]\n\n") + b"0\r\n\r\n")
                await writer.drain()
            finally:
                self.running -= 1

    async def handle(self, reader, writer):
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            while True:
                try:
                    raw = await reader.readuntil(b"\r\n\r\n")
                except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                    return
                lines = raw.split(b"\r\n")
                parts = lines[0].split()
                if len(parts) < 2:
                    return
                method, path = parts[0], parts[1].split(b"?")[0]
                clen, close = 0, False
                for h in lines[1:]:
                    k, _, v = h.partition(b":")
                    k = k.strip().lower()
                    if k == b"content-length":
                        clen = int(v)
                    elif k == b"connection" and v.strip().lower() == b"close":
                        close = True
                body = await reader.readexactly(clen) if clen else b""
                if method == b"POST" and path == b"/v1/chat/completions":
                    await self.chat(writer, body)
                elif path == b"/health":
                    writer.write(plain(b"200 OK", b""))
                elif path == b"/v1/models":
                    writer.write(plain(b"200 OK", {"object": "list", "data": [{
                        "id": self.a.served_model_name, "object": "model", "created": int(time.time()),
                        "owned_by": "vllm", "root": self.a.model, "parent": None,
                        "max_model_len": self.a.max_model_len}]}))
                elif path == b"/metrics":
                    n = self.a.served_model_name
                    writer.write(plain(b"200 OK", (
                        f'vllm:num_requests_running{{model_name="{n}"}} {self.running}.0\n'
                        f'vllm:num_requests_waiting{{model_name="{n}"}} {self.waiting}.0\n').encode(), b"text/plain"))
                else:
                    writer.write(plain(b"404 Not Found", {"error": {"message": "not found"}}))
                await writer.drain()
                if close:
                    return
        except (ConnectionError, asyncio.CancelledError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8001)
    ap.add_argument("--model", default="Qwen/Qwen3-VL-2B-Instruct", help="path ที่ vLLM เปิด (แสดงเป็น root)")
    ap.add_argument("--served-model-name", default="invoice")
    ap.add_argument("--max-num-seqs", type=int, default=256)
    ap.add_argument("--max-model-len", type=int, default=8192)
    ap.add_argument("--ttft-ms", type=float, default=150.0)
    ap.add_argument("--tpot-ms", type=float, default=8.0)
    a = ap.parse_args()

    async def run():
        srv = Server(a)
        server = await asyncio.start_server(srv.handle, a.host, a.port, backlog=4096, limit=1 << 26)
        print(f"fake_vllm {a.host}:{a.port} model={a.model} served={a.served_model_name} "
              f"max_num_seqs={a.max_num_seqs} ttft={a.ttft_ms}ms tpot={a.tpot_ms}ms", flush=True)
        async with server:
            await server.serve_forever()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
