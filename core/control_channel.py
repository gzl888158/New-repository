"""单一控制命令 IPC 通道（2-4 第三步：替换文件信号总线）。

dashboard / 运维 CLI 经 send_command() 向 data/control_commands.jsonl 追加命令
（含 request_id）；主进程 CommandDispatcher 按字节偏移轮询消费，经
ControlCommandGate 幂等去重 + 审计。过期命令（>expiry_seconds）不执行（记 expired），
防止重启重放陈旧危险命令；偏移丢失时从 0 重读，由幂等门 + 过期检查兜底。
手工运维：python -m core.control_channel risk_gate_reset '{"reason":"manual"}'
"""
import json
import os
import threading
import time
import uuid

CHANNEL_PATH = "./data/control_commands.jsonl"
OFFSET_PATH = "./data/control_channel_offset.json"
_send_lock = threading.Lock()


def send_command(action, payload=None, request_id=None, source="dashboard",
                 channel_path=CHANNEL_PATH) -> str:
    """追加一条控制命令（单行 JSONL，O_APPEND 单次 write 保证跨进程不交错）。返回 request_id。"""
    rid = request_id or uuid.uuid4().hex
    line = json.dumps({"ts": time.time(), "action": action, "request_id": rid,
                       "source": source, "payload": payload or {}}, ensure_ascii=False) + "\n"
    with _send_lock:
        fd = os.open(channel_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    return rid


class CommandDispatcher:
    """主进程侧命令消费器：偏移续读 + 过期丢弃 + 幂等门 + 审计（全部失败静默）。"""

    def __init__(self, gate, channel_path=CHANNEL_PATH, offset_path=OFFSET_PATH,
                 expiry_seconds=300.0):
        self._gate = gate
        self._channel_path = channel_path
        self._offset_path = offset_path
        self._expiry = expiry_seconds
        self._handlers = {}
        self._ino = 0
        try:
            with open(offset_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            self._offset = int(state.get("offset", 0))
            self._ino = int(state.get("ino", 0))
        except (OSError, ValueError, json.JSONDecodeError):
            self._offset = 0  # 无偏移：从头读，陈旧命令由 ts 过期检查丢弃

    def register(self, action, handler) -> None:
        self._handlers[action] = handler

    def _save_offset(self) -> None:
        try:
            tmp = self._offset_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"offset": self._offset, "ino": self._ino}, f)
            os.replace(tmp, self._offset_path)
        except OSError:
            pass

    def poll(self) -> None:
        """读取偏移后的全部新命令并逐条分发。"""
        try:
            st = os.stat(self._channel_path)
        except OSError:
            return
        if st.st_ino != self._ino:
            self._offset = 0  # 文件被删除重建/轮换：从头读（Windows ctime 隧道效应，用 ino 判定）
            self._ino = st.st_ino
        size = st.st_size
        if size < self._offset:
            self._offset = 0  # 文件被截断：从头读
        if size == self._offset:
            return
        try:
            with open(self._channel_path, "rb") as f:
                f.seek(self._offset)
                data = f.read()
                self._offset = f.tell()
        except OSError:
            return
        for raw in data.split(b"\n"):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self._dispatch_line(line)
        self._save_offset()

    def _dispatch_line(self, line: str) -> None:
        try:
            cmd = json.loads(line)
        except json.JSONDecodeError:
            self._gate.record("unknown", {"raw": line[:200]}, "malformed", source="control_channel")
            return
        action = str(cmd.get("action") or "unknown")
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
        request_id = cmd.get("request_id")
        source = cmd.get("source") or "control_channel"
        ts = cmd.get("ts")
        if isinstance(ts, (int, float)) and (time.time() - ts) > self._expiry:
            result = "expired"
        elif action not in self._handlers:
            result = "no_handler"
        elif not self._gate.should_process(request_id):
            result = "duplicate_skipped"
        else:
            try:
                result = self._handlers[action](payload)
            except Exception as e:
                result = f"error:{e}"
        self._gate.record(action, payload, result, request_id=request_id, source=source)


def _main(argv=None) -> int:
    import sys
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print('usage: python -m core.control_channel <action> [payload_json] [source]')
        return 2
    rid = send_command(args[0], json.loads(args[1]) if len(args) > 1 else {},
                       source=(args[2] if len(args) > 2 else "manual_cli"))
    print(f"sent action={args[0]} request_id={rid}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
