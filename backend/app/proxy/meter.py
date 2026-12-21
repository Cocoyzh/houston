"""从厂商的响应里读出这一次调用的用量（P0）。只旁听，不改内容。

流式响应里用量出现两次：开头 message_start 有输入（输出只是占位的小数字），
结尾 message_delta 有最终的输出。都是"到目前为止"的值，所以每一项取见过的最大值。
"""

import json

from app.services.usage import UsageTotals

_FIELDS = {
    "input_tokens": "input_tokens",
    "cache_read_input_tokens": "cache_read_tokens",
    "cache_creation_input_tokens": "cache_write_tokens",
    "output_tokens": "output_tokens",
}


class Meter:
    def __init__(self, *, streaming: bool) -> None:
        self._streaming = streaming
        self._buffer = bytearray()
        self._seen = dict.fromkeys(_FIELDS.values(), 0)

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        if not self._streaming:
            return
        # 网络分段和行没有关系，一行可能分两次到：只处理完整的行，剩下的留着等下一段
        *lines, rest = self._buffer.split(b"\n")
        self._buffer = bytearray(rest)
        for line in lines:
            if line.startswith(b"data:") and b'"usage"' in line:
                self._read(line[5:])

    def totals(self) -> UsageTotals:
        if not self._streaming:
            self._read(self._buffer)
            self._buffer.clear()
        return UsageTotals(calls=1, **self._seen)

    def _read(self, raw: bytes) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        for holder in (data, data.get("message")):
            usage = holder.get("usage") if isinstance(holder, dict) else None
            if not isinstance(usage, dict):
                continue
            for theirs, ours in _FIELDS.items():
                value = usage.get(theirs)
                if isinstance(value, int) and value > self._seen[ours]:
                    self._seen[ours] = value
