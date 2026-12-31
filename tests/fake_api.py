#!/usr/bin/env python3
"""A stand-in assistant for testing PineComm without Hermes. Standard library only.

    python3 tests/fake_api.py --port 9642 --key test

It echoes the message. One that contains "slow" takes 8 seconds, one with "ask me" is answered with a question.
"hang" thinks forever and "ramble" talks forever, both until the caller hangs up (it prints "caller left").
"""
import argparse
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--port", type=int, default=9642)
parser.add_argument("--key", default="", help="required Bearer key (default: none needed)")
parser.add_argument("--model", default="hermes-agent")
args = parser.parse_args()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _key_ok(self):
        if not args.key or self.headers.get("Authorization") == "Bearer " + args.key:
            return True
        self._json(401, {"error": {"message": "Invalid API key"}})
        return False

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"status": "ok"})
        elif self.path == "/v1/models":
            if self._key_ok():
                self._json(200, {"object": "list", "data": [{"id": args.model, "object": "model"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path != "/v1/chat/completions":
            self._json(404, {"error": {"message": "not found"}})
            return
        if not self._key_ok():
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        text = json.loads(raw)["messages"][-1]["content"]
        if isinstance(text, list):
            text = " ".join(part.get("text", "[image]") for part in text)
        reply = "This is the fake assistant. You said: %s" % text.strip()
        if "ask me" in text.lower():
            reply = "Which one do you want, red or blue?"
        if "slow" in text.lower():
            time.sleep(8)
        endless = re.search(r"\b(hang|ramble)\b", text.lower())  # whole words: "change" is not "hang"
        if endless:
            delta = {"content": "word "} if endless.group(1) == "ramble" else {"reasoning": "hmm"}
            try:
                while True:
                    self.wfile.write(("data: %s\n\n" % json.dumps({"choices": [{"delta": delta}]})).encode())
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                print("caller left", flush=True)
                self.close_connection = True
                return
        for word in reply.replace(" ", " \0").split("\0"):
            chunk = {"choices": [{"delta": {"content": word}}]}
            self.wfile.write(("data: %s\n\n" % json.dumps(chunk)).encode())
            self.wfile.flush()
            time.sleep(0.05)
        self.wfile.write(b"data: [DONE]\n\n")
        self.close_connection = True


ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
