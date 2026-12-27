#!/usr/bin/env python3
"""End-to-end smoke test for Ostium.

Runs a temporary gateway against local mock upstreams (stdlib only) and checks
seeding, auth, weighted load balancing, failover, caching, streaming, key
management, admin API, settings and persistence across a restart.

Usage: python3 tests/smoke_test.py [path-to-ostium]
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BINARY = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "ostium")

PASSED = []


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    PASSED.append(msg)
    print("  ok  " + msg)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def parse_sse(text):
    """Returns [(event_name, parsed_data), ...] from an SSE body."""
    events = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        ev, data = None, []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if ev and data:
            try:
                events.append((ev, json.loads("\n".join(data))))
            except Exception:
                pass
    return events


# ----------------------------------------------------------------- mock upstreams


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mock-upstream/1.0"

    def log_message(self, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": "mock/model-a"}, {"id": "mock/model-b"}]})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw)
        except Exception:
            body = {}
        name = self.server.mock_name
        if self.server.mock_fail:
            self._send_json(500, {"error": {"message": "mock upstream " + name + " is down"}})
            return
        content = "hi from " + name
        self.server.last_body = body
        has_tools = isinstance(body.get("tools"), list) and len(body.get("tools")) > 0
        if has_tools:
            tool_json = "{\"city\":\"Dhaka\"}"
            if body.get("stream"):
                chunks = [
                    {"id": "mock-stream", "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [
                         {"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": ""}}]}}]},
                    {"id": "mock-stream", "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": tool_json[:8]}}]}}]},
                    {"id": "mock-stream", "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": tool_json[8:]}}]}}]},
                    {"id": "mock-stream", "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                    {"id": "mock-stream", "object": "chat.completion.chunk", "choices": [],
                     "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
                ]
            else:
                self._send_json(200, {
                    "id": "mock-tool", "object": "chat.completion", "model": body.get("model", "mock/model-a"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": tool_json}}]},
                        "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                })
                return
        elif body.get("stream"):
            chunks = [
                {"id": "mock-stream", "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}}]},
                {"id": "mock-stream", "object": "chat.completion.chunk", "choices": [],
                 "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}},
            ]
        if body.get("stream"):
            payload = ""
            for c in chunks:
                payload += "data: " + json.dumps(c) + "\n\n"
            payload += "data: [DONE]\n\n"
            data = payload.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
            return
        self._send_json(200, {
            "id": "mock-" + name,
            "object": "chat.completion",
            "model": body.get("model", "mock/model-a"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        })


def start_mock(name, fail=False):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    srv.daemon_threads = True
    srv.mock_name = name
    srv.mock_fail = fail
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# ----------------------------------------------------------------- http helpers


class Client:
    def __init__(self, base):
        self.base = base
        self.admin_token = None
        self.key = None

    def req(self, method, path, body=None, headers=None, raw_body=None, timeout=30):
        h = {}
        if body is not None:
            raw_body = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if raw_body is not None:
            h["Content-Length"] = str(len(raw_body))
            h.setdefault("Content-Type", "application/json")
        if headers:
            h.update(headers)
        request = urllib.request.Request(self.base + path, data=raw_body, headers=h, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read().decode("utf-8", "replace")

    def admin(self, method, path, body=None):
        return self.req(method, "/admin/api" + path, body=body, headers={"X-Admin-Token": self.admin_token})

    def chat(self, model, content="hello", key=None, extra=None, no_cache=False, stream=False):
        body = {"model": model, "messages": [{"role": "user", "content": content}]}
        if extra:
            body.update(extra)
        if stream:
            body["stream"] = True
        headers = {"Authorization": "Bearer " + (key or self.key)}
        if no_cache:
            headers["X-No-Cache"] = "1"
        return self.req("POST", "/v1/chat/completions", body=body, headers=headers)


def start_gateway(port, data_dir, env_extra=None):
    env = dict(os.environ)
    for k in ("RELACE_API_KEY", "GATEWAY_ADMIN_TOKEN", "PORT", "DATA_DIR"):
        env.pop(k, None)
    if env_extra:
        env.update(env_extra)
    log = open(os.path.join(data_dir, "gateway.log"), "ab")
    proc = subprocess.Popen([BINARY, "-p", str(port), "-d", data_dir], cwd=ROOT, env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    client = Client("http://127.0.0.1:%d" % port)
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            st, _, _ = client.req("GET", "/health", timeout=1)
            if st == 200:
                break
        except Exception:
            pass
        if proc.poll() is not None:
            raise RuntimeError("gateway exited early; see " + os.path.join(data_dir, "gateway.log"))
        time.sleep(0.05)
    else:
        proc.kill()
        raise RuntimeError("gateway did not become healthy")
    with open(os.path.join(data_dir, "admin_token")) as f:
        client.admin_token = f.read().strip()
    st, _, body = client.admin("GET", "/keys")
    assert st == 200, body
    client.key = json.loads(body)["keys"][0]["key"]
    return proc, client


def stop_gateway(proc):
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


# ----------------------------------------------------------------- test


def run():
    if not os.path.exists(BINARY):
        raise SystemExit("binary not found: %s (run `make` first)" % BINARY)

    mocks = {
        "alpha": start_mock("alpha"),
        "beta": start_mock("beta"),
        "down": start_mock("down", fail=True),
    }
    mock_url = {k: "http://127.0.0.1:%d/v1" % s.server_address[1] for k, s in mocks.items()}
    mock_port = {k: s.server_address[1] for k, s in mocks.items()}

    tmp = tempfile.mkdtemp(prefix="gw-smoke-")
    data_dir = os.path.join(tmp, "data")
    os.makedirs(data_dir)
    port = free_port()
    procs = []
    try:
        print("\n[1] first run, seeding and auth")
        proc, c = start_gateway(port, data_dir)
        procs.append(proc)

        st, _, _ = c.req("GET", "/health")
        check(st == 200, "GET /health returns 200")
        st, h, body = c.req("GET", "/")
        check(st == 200 and "Ostium" in body and "c-llm-gateway" not in body, "embedded web UI is served at /")

        st, _, body = c.req("POST", "/v1/chat/completions", body={"model": "mock/model-a", "messages": []})
        check(st == 401 and "invalid_api_key" in body, "missing API key is rejected with 401 OpenAI error")
        st, _, _ = c.chat("mock/model-a", key="sk-gw-nope")
        check(st == 401, "invalid API key is rejected with 401")
        st, _, _ = c.req("GET", "/admin/api/providers")
        check(st == 401, "admin API requires the admin token")

        st, _, body = c.admin("GET", "/providers")
        provs = json.loads(body)["providers"]
        seeded = [p for p in provs if p["id"] == "relace"]
        check(len(provs) == 1 and seeded and len(seeded[0]["models"]) == 9, "first run seeds only the Relace provider with 9 models")
        check(not seeded[0]["enabled"] and not seeded[0]["has_key"], "Relace is seeded disabled when RELACE_API_KEY is not set")
        check(not any(p["name"].lower() in ("amd", "zro") for p in provs), "no amd or zro provider is present")

        print("\n[2] provider management")
        ids = {}
        for name, key in (("Mock Alpha", "alpha"), ("Mock Beta", "beta")):
            st, _, body = c.admin("POST", "/providers", {"name": name, "base_url": mock_url[key], "api_key": "test",
                                                         "models": ["mock/*"], "weight": 50})
            check(st == 201, "add provider " + name)
            ids[key] = json.loads(body)["id"]
        st, _, body = c.admin("PUT", "/providers/" + ids["alpha"], {"models": ["mock/*", "alpha-only/*"]})
        check(st == 200, "update provider model patterns")
        st, _, body = c.admin("POST", "/providers", {"name": "Mock Down", "base_url": mock_url["down"], "api_key": "test",
                                                     "models": ["fail/*"], "weight": 100})
        check(st == 201, "add failing provider")
        fail_id = json.loads(body)["id"]
        st, _, body = c.admin("POST", "/providers", {"name": "Mock Good", "base_url": mock_url["alpha"], "api_key": "test",
                                                     "models": ["fail/*"], "weight": 1})
        check(st == 201, "add failover provider")
        good_id = json.loads(body)["id"]

        st, _, body = c.admin("POST", "/providers", {"name": "Bad URL", "base_url": "ftp://nope"})
        check(st == 400, "invalid base_url is rejected")
        st, _, body = c.admin("GET", "/providers")
        shares = {p["id"]: p["share_pct"] for p in json.loads(body)["providers"]}
        check(abs(shares[ids["alpha"]] - shares[ids["beta"]]) < 0.01, "equal weights produce equal global share")

        st, _, body = c.admin("POST", "/providers/%s/test" % ids["alpha"])
        t = json.loads(body)
        check(st == 200 and t["ok"] and t["status"] == 200 and len(t["models"]) == 2, "provider connection test reports upstream models")
        st, h, body = c.req("GET", "/v1/models", headers={"Authorization": "Bearer " + c.key})
        check(st == 200 and any(m["id"] == "mock/*" for m in json.loads(body)["data"]), "GET /v1/models lists provider model patterns")

        print("\n[3] load balancing and failover")
        counts = {ids["alpha"]: 0, ids["beta"]: 0}
        for i in range(80):
            st, h, body = c.chat("mock/model-b", "balance %d" % i, no_cache=True)
            if st != 200:
                raise AssertionError("load balance request failed: %s %s" % (st, body))
            counts[h["x-gateway-provider"]] += 1
        a, b = counts.get(ids["alpha"], 0), counts.get(ids["beta"], 0)
        check(a + b == 80 and a >= 20 and b >= 20, "weighted 50/50 split routes both providers (%d/%d of 80)" % (a, b))

        st, _, _ = c.admin("PUT", "/providers/%s" % ids["beta"], {"weight": 0})
        check(st == 200, "update provider weight")
        providers = set()
        for i in range(20):
            st, h, _ = c.chat("mock/model-b", "only alpha %d" % i, no_cache=True)
            providers.add(h.get("x-gateway-provider"))
        check(providers == {ids["alpha"]}, "zero-weight provider receives no traffic")
        c.admin("PUT", "/providers/%s" % ids["beta"], {"weight": 50})

        ok = 0
        for i in range(20):
            st, h, body = c.chat("fail/model", "failover %d" % i, no_cache=True)
            if st == 200 and json.loads(body)["choices"][0]["message"]["content"] == "hi from alpha":
                ok += 1
        check(ok == 20, "all 20 requests succeed through failover from a failing provider")
        st, _, body = c.admin("GET", "/stats")
        s = json.loads(body)
        check(s["failovers"] >= 15 and s["upstream_errors"] >= 15, "failover and upstream error counters are incremented (%d failovers)" % s["failovers"])
        check(s["upstream_requests"] == 80 + 20 + 20 + s["upstream_errors"],
              "upstream request counter counts every attempt (120 ok + %d failed)" % s["upstream_errors"])

        print("\n[4] caching")
        prompt = {"max_tokens": 12, "temperature": 0.0}
        st, h1, body1 = c.chat("mock/model-a", "cache me", extra=prompt)
        check(st == 200 and h1.get("x-gateway-cache") == "MISS", "first cacheable request is a MISS")
        st, h2, body2 = c.chat("mock/model-a", "cache me", extra=prompt)
        check(st == 200 and h2.get("x-gateway-cache") == "HIT" and body1 == body2 and h2.get("x-gateway-provider") == h1.get("x-gateway-provider"),
              "identical request is served from cache with the same body and provider")
        check(int(h2.get("x-gateway-latency-ms", "999")) < 50, "cache hit bypasses upstream (latency header is tiny)")

        # same JSON with reordered keys and extra whitespace must hit the same entry
        raw = ('{ "temperature": 0.0,  "max_tokens": 12, "messages": [ {"role":"user","content":"cache me"} ],'
               ' "model": "mock/model-a" }').encode()
        st, h3, body3 = c.req("POST", "/v1/chat/completions", raw_body=raw,
                              headers={"Authorization": "Bearer " + c.key, "Content-Type": "application/json"})
        check(st == 200 and h3.get("x-gateway-cache") == "HIT" and body3 == body1, "cache key canonicalizes JSON key order and whitespace")

        st, h, _ = c.chat("mock/model-a", "cache me", extra=prompt, no_cache=True)
        check(h.get("x-gateway-cache") == "BYPASS", "X-No-Cache: 1 bypasses the cache")
        st, h, _ = c.chat("mock/model-a", "cache me", extra={"max_tokens": 13, "temperature": 0.0})
        check(h.get("x-gateway-cache") == "MISS", "different parameters produce a separate cache entry")

        print("\n[5] streaming")
        st, h, body = c.chat("mock/model-b", "stream me", stream=True)
        check(st == 200 and h.get("x-gateway-cache") == "BYPASS" and h.get("content-type", "").startswith("text/event-stream"),
              "streaming response is SSE and bypasses the cache")
        check("data: " in body and "[DONE]" in body and "hi from" in body, "SSE chunks and [DONE] are relayed")
        st, _, body = c.admin("GET", "/stats")
        s = json.loads(body)
        # streaming mock reports prompt 5 + completion 2; non-miss cached requests did not add these
        check(s["total_tokens"] > 0 and s["cache_hits"] >= 2 and s["cache_misses"] >= 2 and s["cache_stores"] >= 2,
              "tokens and cache counters are populated (hits=%d misses=%d stores=%d)" % (s["cache_hits"], s["cache_misses"], s["cache_stores"]))
        check(s["cached_tokens_saved"] == s["cache_hits"] * 10, "tokens saved by cache equals hits x cached tokens")

        print("\n[6] cache admin")
        st, _, body = c.admin("GET", "/cache")
        cache = json.loads(body)
        check(cache["entries_count"] >= 2 and len(cache["entries"]) == cache["entries_count"], "cache entries are listed")
        h = cache["entries"][0]["hash"]
        st, _, _ = c.admin("DELETE", "/cache/" + h)
        check(st == 200, "delete single cache entry")
        st, _, _ = c.admin("DELETE", "/cache")
        check(st == 200, "clear cache")
        st, _, body = c.admin("GET", "/cache")
        check(json.loads(body)["entries_count"] == 0, "cache is empty after clear")

        print("\n[7] API key management")
        st, _, body = c.admin("POST", "/keys", {"name": "ci-key"})
        newkey = json.loads(body)
        check(st == 201 and newkey["key"].startswith("sk-gw-"), "create API key")
        check(c.chat("mock/model-a", "new key", key=newkey["key"])[0] == 200, "new key can call /v1")
        check(c.admin("PUT", "/keys/" + newkey["id"], {"enabled": False})[0] == 200, "disable API key")
        check(c.chat("mock/model-a", "disabled key", key=newkey["key"])[0] == 401, "disabled key is rejected")
        check(c.admin("PUT", "/keys/" + newkey["id"], {"enabled": True})[0] == 200, "re-enable API key")
        check(c.chat("mock/model-a", "enabled key", key=newkey["key"])[0] == 200, "re-enabled key works")
        st, _, body = c.admin("GET", "/keys")
        k = [x for x in json.loads(body)["keys"] if x["id"] == newkey["id"]][0]
        check(k["stats"]["requests"] == 2 and k["stats"]["total_tokens"] == 20, "per-key request and token counters are tracked")
        check(c.admin("DELETE", "/keys/" + newkey["id"])[0] == 200, "delete API key")
        check(c.chat("mock/model-a", "deleted key", key=newkey["key"])[0] == 401, "deleted key is rejected")
        st, _, body = c.admin("GET", "/keys")
        check(all(k["enabled"] for k in json.loads(body)["keys"]), "default key remains")

        print("\n[8] toggles, settings and reset")
        check(c.admin("PUT", "/providers/%s" % ids["alpha"], {"enabled": False})[0] == 200, "disable provider via toggle")
        check(c.chat("alpha-only/model", "disabled", no_cache=True)[0] == 503, "disabled provider receives no traffic")
        check(c.admin("PUT", "/providers/%s" % ids["alpha"], {"enabled": True})[0] == 200, "re-enable provider")
        check(c.chat("alpha-only/model", "enabled", no_cache=True)[0] == 200, "re-enabled provider serves traffic")

        st, _, body = c.admin("GET", "/settings")
        settings = json.loads(body)
        check(settings["cache_enabled"] is True and settings["cache_ttl_sec"] == 3600, "default settings are exposed")
        check(c.admin("PUT", "/settings", {"cache_enabled": False})[0] == 200, "disable cache via settings")
        st, h, _ = c.chat("mock/model-a", "cache off")
        check(h.get("x-gateway-cache") == "BYPASS", "cache is bypassed when disabled")
        check(c.admin("PUT", "/settings", {"cache_enabled": True, "cache_ttl_sec": 600, "max_retries": 1})[0] == 200, "update settings")
        st, _, body = c.admin("GET", "/settings")
        check(json.loads(body)["cache_ttl_sec"] == 600, "settings changes persist")

        st, _, _ = c.admin("POST", "/stats/reset")
        check(st == 200, "reset statistics")
        st, _, body = c.admin("GET", "/stats")
        check(json.loads(body)["requests_total"] == 0, "statistics are zeroed after reset")

        print("\n[9] persistence across restart")
        st, h1, _ = c.chat("mock/model-a", "persist me", extra={"max_tokens": 9})
        check(st == 200 and h1.get("x-gateway-cache") == "MISS", "store a cache entry before shutdown")
        st, h2, _ = c.chat("mock/model-a", "persist me", extra={"max_tokens": 9})
        check(h2.get("x-gateway-cache") == "HIT", "cache hit before shutdown")
        stop_gateway(proc)
        procs.remove(proc)
        check(os.path.exists(os.path.join(data_dir, "state.json")) and os.path.exists(os.path.join(data_dir, "cache.json")),
              "state.json and cache.json are written on shutdown")

        proc, c2 = start_gateway(port, data_dir)
        procs.append(proc)
        c2.admin_token, c2.key = c.admin_token, c.key
        st, _, body = c2.admin("GET", "/providers")
        names = sorted(p["name"] for p in json.loads(body)["providers"])
        check("Mock Alpha" in names and "Mock Beta" in names and "Relace" in names, "providers survive restart")
        st, _, body = c2.admin("GET", "/settings")
        check(json.loads(body)["cache_ttl_sec"] == 600, "settings survive restart")
        st, h, _ = c2.chat("mock/model-a", "persist me", extra={"max_tokens": 9})
        check(st == 200 and h.get("x-gateway-cache") == "HIT", "cache entries survive restart")

        print("\n[10] Anthropic Messages API compatibility")
        ah = {"x-api-key": c2.key, "anthropic-version": "2023-06-01"}
        st, _, body = c2.req("POST", "/v1/messages", headers=ah, body={
            "model": "alpha-only/model", "max_tokens": 32,
            "messages": [{"role": "user", "content": "hello anthropic"}]})
        d = json.loads(body)
        check(st == 200 and d.get("type") == "message" and d.get("role") == "assistant"
              and d["content"][0]["type"] == "text" and d["content"][0]["text"] == "hi from alpha",
              "non-streaming /v1/messages returns an Anthropic message using x-api-key auth")
        check(d.get("stop_reason") == "end_turn" and d["usage"]["input_tokens"] == 7 and d["usage"]["output_tokens"] == 3,
              "Anthropic response carries stop_reason and token usage")

        st, _, body = c2.req("POST", "/v1/messages", headers={"x-api-key": "sk-gw-wrong"}, body={
            "model": "alpha-only/model", "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}]})
        e = json.loads(body)
        check(st == 401 and e.get("type") == "error" and e["error"]["type"] == "authentication_error",
              "bad x-api-key gets an Anthropic-shaped 401 authentication_error")

        weather_tool = {"name": "get_weather", "description": "weather lookup",
                        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}
        trans = {
            "model": "alpha-only/model", "max_tokens": 100,
            "system": [{"type": "text", "text": "sys1"}],
            "messages": [
                {"role": "user", "content": "what is the weather?"},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "let me check"},
                    {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Dhaka"}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "rainy"}]},
                    {"type": "text", "text": "thanks"}]},
            ],
            "tools": [weather_tool],
            "tool_choice": {"type": "tool", "name": "get_weather"},
        }
        st, _, body = c2.req("POST", "/v1/messages", headers=ah, body=trans)
        d = json.loads(body)
        sent = mocks["alpha"].last_body
        smsgs = sent.get("messages", [])
        check([m.get("role") for m in smsgs] == ["system", "user", "assistant", "tool", "user"],
              "Anthropic system / tool_use / tool_result blocks translate to OpenAI messages")
        check(smsgs[0].get("content") == "sys1" and smsgs[2]["tool_calls"][0]["function"]["name"] == "get_weather"
              and smsgs[2]["tool_calls"][0]["function"]["arguments"] == "{\"city\":\"Dhaka\"}"
              and smsgs[3].get("tool_call_id") == "toolu_1" and smsgs[3].get("content") == "rainy"
              and smsgs[4].get("content") == "thanks",
              "tool_use and tool_result fields are mapped correctly")
        check(sent.get("tools", [{}])[0].get("function", {}).get("name") == "get_weather"
              and sent.get("tool_choice", {}).get("function", {}).get("name") == "get_weather",
              "tools and tool_choice are mapped to OpenAI format")
        tu = [b for b in d.get("content", []) if b.get("type") == "tool_use"]
        check(st == 200 and len(tu) == 1 and tu[0]["name"] == "get_weather" and tu[0]["input"] == {"city": "Dhaka"}
              and d.get("stop_reason") == "tool_use" and d["usage"]["input_tokens"] == 12,
              "OpenAI tool_calls translate back to Anthropic tool_use blocks")

        st, h, body = c2.req("POST", "/v1/messages", headers=ah, body={
            "model": "alpha-only/model", "max_tokens": 32, "stream": True,
            "messages": [{"role": "user", "content": "stream anthropic"}]})
        ev = parse_sse(body)
        names = [x[0] for x in ev]
        text = "".join(x[1]["delta"].get("text", "") for x in ev if x[0] == "content_block_delta")
        md = [x[1] for x in ev if x[0] == "message_delta"]
        check(st == 200 and h.get("content-type", "").startswith("text/event-stream") and names[0] == "message_start"
              and "content_block_start" in names and "content_block_stop" in names and names[-1] == "message_stop"
              and text == "hi from alpha",
              "streaming /v1/messages emits Anthropic SSE events with translated text")
        check(bool(md) and md[0]["delta"]["stop_reason"] == "end_turn" and md[0]["usage"]["output_tokens"] == 2
              and md[0]["usage"]["input_tokens"] == 5, "Anthropic stream ends with stop_reason and usage")

        st, h, body = c2.req("POST", "/v1/messages", headers=ah, body={
            "model": "alpha-only/model", "max_tokens": 64, "stream": True,
            "messages": [{"role": "user", "content": "weather?"}], "tools": [weather_tool]})
        ev = parse_sse(body)
        names = [x[0] for x in ev]
        starts = [x[1] for x in ev if x[0] == "content_block_start"]
        tstart = [s for s in starts if s.get("content_block", {}).get("type") == "tool_use"]
        partial = "".join(x[1]["delta"].get("partial_json", "") for x in ev if x[0] == "content_block_delta")
        md = [x[1] for x in ev if x[0] == "message_delta"]
        check(st == 200 and bool(tstart) and tstart[0]["content_block"]["name"] == "get_weather"
              and json.loads(partial) == {"city": "Dhaka"},
              "streaming tool calls emit tool_use start and input_json_delta fragments")
        check(bool(md) and md[0]["delta"]["stop_reason"] == "tool_use" and md[0]["usage"]["output_tokens"] == 8
              and names[-1] == "message_stop",
              "streaming tool call ends with stop_reason tool_use and usage")

        st, _, body = c2.req("POST", "/v1/messages/count_tokens", headers=ah, body={
            "model": "alpha-only/model", "max_tokens": 32, "messages": [{"role": "user", "content": "count me"}]})
        check(st == 200 and json.loads(body).get("input_tokens", 0) > 0, "count_tokens returns an input token estimate")

        st, _, body = c2.req("POST", "/v1/messages", headers={"Authorization": "Bearer " + c2.key}, body={
            "model": "alpha-only/model", "max_tokens": 16, "messages": [{"role": "user", "content": "bearer auth"}]})
        check(st == 200 and json.loads(body).get("type") == "message", "Bearer auth also works on /v1/messages")

        print("\nAll %d smoke checks passed.\n" % len(PASSED))
    finally:
        for p in procs:
            stop_gateway(p)
        for s in mocks.values():
            s.shutdown()
            s.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        run()
    except AssertionError as e:
        print("\nFAILED: %s\n" % e, file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print("\nERROR: %s\n" % e, file=sys.stderr)
        sys.exit(1)
