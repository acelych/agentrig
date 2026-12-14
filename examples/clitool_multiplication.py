"""让 Agent 心算三道乘法题：python -m examples.clitool_multiplication。"""

import json

from agentrig import Agent, AgentConfigBuilder, AgentContext, CliTool, Status


class MultiplicationTool(CliTool):
    """逐题出题，验算通过后才推进。"""

    name = "multiply"
    desc = "查询当前乘法题，或提交该题的整数答案。"
    questions: tuple[tuple[int, int], ...]
    question_index: int

    def hookInit(self, questions):
        self.questions = questions
        self.question_index = 0

    def schema(self):
        return {
            "type": "object",
            "properties": {
                "question_id": {"type": "integer", "description": "当前题号"},
                "answer": {"type": "integer", "description": "心算得到的乘积"},
            },
            "required": ["question_id", "answer"],
            "additionalProperties": False,
        }

    def hookQuery(self):
        if self.question_index == len(self.questions):
            return {"done": True}

        a, b = self.questions[self.question_index]
        return {
            **super().hookQuery(),
            "done": False,
            "question_id": self.question_index + 1,
            "a": a,
            "b": b,
        }

    def hookReply(self, data):
        if self.question_index == len(self.questions):
            raise ValueError("三道题已完成。")
        if data["question_id"] != self.question_index + 1:
            raise ValueError("请查询并提交当前题号的答案。")

        a, b = self.questions[self.question_index]
        if data["answer"] != a * b:
            raise ValueError("乘积不正确，请重新心算后提交。")
        self.question_index += 1
        return {"accepted": True}


if __name__ == "__main__":
    builder = AgentConfigBuilder.default()
    builder.env.workspace(None)  # 练习不需要项目文件，使用临时工作区。
    questions = ((17, 23), (48, 36), (125, 64))
    builder.clits.add(MultiplicationTool, questions)
    context = AgentContext()
    prompt = (
        "请用 multiply 工具逐题查询、心算并以 JSON 提交答案。"
        "若被拒收，修正后再提交；每次答对后继续查询，看到 done 为 true 即结束。"
        "只用该工具查询和提交，不借助计算器或执行计算命令。"
    )
    with Agent(builder) as agent:
        result = agent.run(context, prompt)

    if result.status is not Status.SUCCEEDED:
        raise RuntimeError(f"Agent 执行失败（{result.status.name}）。")
    record = MultiplicationTool.fetch(result)
    if len(record.answers) != len(questions):
        raise RuntimeError(f"应完成 {len(questions)} 道题，实际收到 {len(record.answers)} 道正确答案。")
    print(json.dumps(record.answers, indent=2))
