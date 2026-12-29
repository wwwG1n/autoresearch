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


def checked(root, ho, reply="没有遗漏\nVERDICT: APPROVED", mine="APPROVED", n=1):
    """交接单二次确认一次（协作 agent 是模拟的）。返回 (结果, 模拟的协作 agent)。"""
    from ar import handoff_check
    p = root / "reviews" / f"handoff_mine_{ho}_{n}.md"
    p.write_text(f"第 {n} 次从头重读了交接单，对照了用户的要求、进展、在跑的任务和必要文件。" * 3 + f"\nVERDICT: {mine}\n", encoding="utf-8")
    f = Fake(reply)
    return handoff_check.run(root, ho, p, runner=f), f
