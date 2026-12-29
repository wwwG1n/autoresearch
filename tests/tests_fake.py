import json
import types


class Fake:
    def __init__(self, reply="没问题\nVERDICT: APPROVED"):
        self.calls, self.reply = [], reply

    def __call__(self, cmd, stdin, timeout, cwd):
        if "--version" in cmd:
            return types.SimpleNamespace(stdout="1", stderr="", returncode=0)
        self.calls.append((cmd, stdin or " ".join(map(str, cmd))))
        cli = str(cmd[0])
        if "claude" in cli:
            out = json.dumps({"result": self.reply, "session_id": "c-1", "is_error": False})
        elif "agy" in cli:
            out = json.dumps({"status": "SUCCESS", "response": self.reply, "conversation_id": "g-1"})
        else:
            out = "\n".join(json.dumps(x) for x in (
                {"type": "thread.started", "thread_id": "x-1"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": self.reply}}, {"type": "turn.completed"}))
        return types.SimpleNamespace(stdout=out, stderr="", returncode=0)
