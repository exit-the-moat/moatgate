"""Tool-call parsing in the gateway (plan section 5b): one shared module, selected per plugin (``tool_parser``).

``qwen3`` and ``hermes`` both emit ``<tool_call>{"name": ..., "arguments": {...}}</tool_call>`` blocks in the text.
The streaming parser passes text through until it sees the start of a marker, holds back anything that could be the
beginning of one, then buffers the call and emits it once the closing tag arrives and the JSON parses.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass

OPEN, CLOSE = "<tool_call>", "</tool_call>"
_XML_FN_RE = re.compile(r"<function=([^>\s]+)>([\s\S]*?)(?:</function>|\Z)")
_XML_PARAM_RE = re.compile(r"<parameter=([^>\s]+)>\r?\n?([\s\S]*?)\r?\n?</parameter>")


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict

    @staticmethod
    def new(name: str, arguments: dict) -> "ToolCall":
        return ToolCall("call_" + uuid.uuid4().hex[:24], name, arguments)


def _coerce_xml_param(raw: str):
    s = raw.strip()
    if s and (s[0] in '{["-' or s[0].isdigit() or s in ("true", "false", "null")):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    return raw


def _parse_call(body: str) -> ToolCall | None:
    stripped = body.strip()
    try:
        d = json.loads(stripped)
        if isinstance(d, dict) and "name" in d:
            args = d.get("arguments", d.get("parameters", {}))
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"_raw": args}
            return ToolCall.new(str(d["name"]), args if isinstance(args, dict) else {"value": args})
    except json.JSONDecodeError:
        pass

    m = _XML_FN_RE.search(stripped)
    if not m:
        return None
    name = m.group(1).strip()
    inner = m.group(2)
    args = {pm.group(1).strip(): _coerce_xml_param(pm.group(2)) for pm in _XML_PARAM_RE.finditer(inner)}
    return ToolCall.new(name, args)


def parse_text(text: str) -> tuple[str, list[ToolCall]]:
    """Non-streaming: split text into the visible part and the tool calls."""
    p = StreamParser()
    out_text, calls = [], []
    for kind, val in p.feed(text) + p.finish():
        (out_text if kind == "text" else calls).append(val)
    return "".join(out_text).strip(), calls


class StreamParser:
    def __init__(self):
        self.buf = ""
        self.in_call = False

    def feed(self, delta: str) -> list[tuple[str, object]]:
        out: list[tuple[str, object]] = []
        self.buf += delta
        while True:
            if not self.in_call:
                i = self.buf.find(OPEN)
                if i >= 0:
                    if i:
                        out.append(("text", self.buf[:i]))
                    self.buf = self.buf[i + len(OPEN):]
                    self.in_call = True
                    continue
                # hold back a possible partial "<tool_call>" at the end
                hold = 0
                for k in range(1, len(OPEN)):
                    if self.buf.endswith(OPEN[:k]):
                        hold = k
                emit = self.buf[:len(self.buf) - hold] if hold else self.buf
                if emit:
                    out.append(("text", emit))
                self.buf = self.buf[len(emit):]
                return out
            j = self.buf.find(CLOSE)
            if j < 0:
                return out
            call = _parse_call(self.buf[:j])
            if call:
                out.append(("tool", call))
            else:  # unparseable: give the raw text back rather than losing it
                out.append(("text", OPEN + self.buf[:j] + CLOSE))
            self.buf = self.buf[j + len(CLOSE):]
            self.in_call = False

    def finish(self) -> list[tuple[str, object]]:
        out: list[tuple[str, object]] = []
        if self.in_call:
            call = _parse_call(self.buf)  # some models omit the closing tag at EOS
            out.append(("tool", call) if call else ("text", OPEN + self.buf))
        elif self.buf:
            out.append(("text", self.buf))
        self.buf, self.in_call = "", False
        return out


class StopWatcher:
    """Gateway-side stop sequences: cut the streamed text at the first match (plan section 5b)."""

    def __init__(self, stops: list[str] | None):
        self.stops = [s for s in (stops or []) if s]
        self.hold = max((len(s) for s in self.stops), default=1) - 1
        self.buf = ""
        self.hit: str | None = None

    def feed(self, delta: str) -> str:
        if self.hit is not None:
            return ""
        if not self.stops:
            return delta
        self.buf += delta
        first = None
        for s in self.stops:
            i = self.buf.find(s)
            if i >= 0 and (first is None or i < first[0]):
                first = (i, s)
        if first:
            out = self.buf[:first[0]]
            self.hit, self.buf = first[1], ""
            return out
        if len(self.buf) > self.hold:
            out, self.buf = self.buf[:len(self.buf) - self.hold], self.buf[len(self.buf) - self.hold:]
            return out
        return ""

    def finish(self) -> str:
        out, self.buf = ("" if self.hit is not None else self.buf), ""
        return out
