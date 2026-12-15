#!/usr/bin/env python3
"""设计议事厅的命令行入口。"""

import argparse
import json
import os
from pathlib import Path
import sys
from textwrap import indent

from board import Board


class CLI:
    STATUS_LABELS = {
        "pending": "待审",
        "returned": "退回",
        "approved": "通过",
        "denied": "拒绝",
        "completed": "完成",
        "deleted": "撤下",
    }
    ACTION_LABELS = {
        "create": "提交",
        "update": "修订",
        "reply": "回复",
        "delete": "撤下",
        "approve": "通过",
        "comment": "退回",
        "deny": "拒绝",
        "complete": "完成",
    }

    def __init__(self) -> None:
        self._markdown = None

    def run(self, argv: list[str] | None = None) -> int:
        args = self._parser().parse_args(argv)
        try:
            if args.command == "tui":
                if args.json:
                    raise ValueError("交互审阅不支持 --json，请使用 list、show 或 check。")
                if (
                    os.name != "posix"
                    or not sys.stdin.isatty()
                    or not sys.stdout.isatty()
                    or os.environ.get("TERM") == "dumb"
                ):
                    raise ValueError("交互审阅需要 POSIX 终端。可改用 list 或 show 查看议案。")
                from feed import Feed

                Feed(Board(args.file)).run()
                return 0

            result = self._execute(Board(args.file), args)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, allow_nan=False))
            else:
                self._printResult(args.command, result)
            return 0
        except (ValueError, OSError) as exc:
            if args.json:
                print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            else:
                print(f"错误：{exc}", file=sys.stderr)
            return 1

    def _parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(description="AgentRig · 设计议事厅", allow_abbrev=False)
        parser.add_argument(
            "--file", type=Path, default=Path(__file__).resolve().with_name("proposals.jsonl"),
            metavar="PATH", help="指定议案清单（默认使用脚本旁的 proposals.jsonl）",
        )
        parser.add_argument("--json", action="store_true", help="以 JSON 输出命令结果")
        commands = parser.add_subparsers(dest="command")
        parser.set_defaults(command="tui")

        for name, help_text in (
            ("create", "提交议案"),
            ("list", "列出议案"),
            ("show", "查看最新方案和完整讨论"),
            ("update", "修订原帖"),
            ("reply", "回复或追加方案"),
            ("delete", "撤下议案"),
            ("check", "核对已通过、待实施的方案"),
            ("complete", "提交完成报告"),
            ("tui", "打开交互审阅界面（默认）"),
        ):
            command = commands.add_parser(name, help=help_text, allow_abbrev=False)
            if name in ("show", "update", "reply", "delete", "check", "complete"):
                command.add_argument("id", type=int, metavar="ID", help="议案编号")
            if name in ("create", "update"):
                command.add_argument("--title", required=name == "create", help="标题")
                command.add_argument("--reason", required=name == "create", help="背景和影响")
            if name in ("create", "update", "reply"):
                command.add_argument(
                    "--solution", dest="solutions", action="append", required=name == "create",
                    help="方案及代价，可重复指定",
                )
            if name == "reply":
                command.add_argument("--comment", default="", help="补充说明")
            if name == "complete":
                command.add_argument("--report", required=True, help="实际改动、验证结果和范围")
            if name == "list":
                command.add_argument(
                    "--status", choices=(*self.STATUS_LABELS, "all"), help="筛选状态，默认隐藏已撤下议案",
                )
        return parser

    def _execute(self, board: Board, args: argparse.Namespace) -> list[dict] | dict:
        match args.command:
            case "create":
                return board.create(args.title, args.reason, args.solutions)
            case "list":
                proposals = board.all()
                if args.status == "all":
                    return proposals
                if args.status is None:
                    return [p for p in proposals if p["status"] != "deleted"]
                return [p for p in proposals if p["status"] == args.status]
            case "show":
                return board.get(args.id)
            case "update":
                return board.update(args.id, title=args.title, reason=args.reason, solutions=args.solutions)
            case "reply":
                return board.reply(args.id, comment=args.comment, solutions=args.solutions)
            case "delete":
                return board.delete(args.id)
            case "check":
                return board.check(args.id)
            case "complete":
                return board.complete(args.id, args.report)
            case _:
                raise ValueError(f"未知命令：{args.command}")

    def _printResult(self, command: str, result: list[dict] | dict) -> None:
        if isinstance(result, list):
            if not result:
                print("没有符合条件的议案。")
            for proposal in result:
                self._printSummary(proposal, show_rev=False)
            return
        if command == "check":
            print(f"#{result['id']} · 第 {result['rev']} 楼 · 通过 · 选定方案 {result['choice']}")
            print(indent(result["title"], "  "))
            print(indent(result["solution"], "  "))
            return

        self._printSummary(result)
        if command != "show":
            return
        if sys.stdout.isatty():
            from markdown_view import Markdown

            self._markdown = Markdown()
        print("背景：")
        self._printBody(result["reason"], "  ")
        print("最新方案：")
        for number, solution in enumerate(result["solutions"], start=1):
            self._printSolution(number, solution, chosen=number == result["choice"])
        self._printHistory(result["history"])

    def _printBody(self, text: str, prefix: str) -> None:
        if self._markdown is None:
            print(indent(text, prefix))
            return
        width = max(15, min(92, os.get_terminal_size(sys.stdout.fileno()).columns - 1))
        print("\n".join(self._markdown.rows(text, width, prefix)))

    def _printHistory(self, history: list[dict]) -> None:
        print("完整讨论：")
        # 只重印被下一次修订覆盖的内容，沿用当时的方案编号。
        snapshots = (record for record in history if record["action"] in ("create", "update"))
        next_snapshot = next(snapshots, None)
        solution_count = 0
        for record in history:
            action = record["action"]
            print(f"  第 {record['rev']} 楼 · {self.ACTION_LABELS[action]} · {record['at']}")
            if action in ("create", "update"):
                next_snapshot = next(snapshots, None)
                solution_count = len(record["solutions"])
                if next_snapshot is None:
                    print("    见上方正文和最新方案。")
                else:
                    for key, label in (("title", "旧标题"), ("reason", "旧背景")):
                        if record[key] != next_snapshot[key]:
                            print(f"    {label}：")
                            self._printBody(record[key], "      ")
                    self._printReplacedSolutions(record["solutions"], 1, next_snapshot)
            if record.get("comment"):
                self._printBody(record["comment"], "    ")
            if action == "reply" and record["solutions"]:
                first = solution_count + 1
                solution_count += len(record["solutions"])
                numbers = "、".join(str(number) for number in range(first, solution_count + 1))
                print(f"    追加方案 {numbers}（当时编号）")
                if next_snapshot is not None:
                    self._printReplacedSolutions(record["solutions"], first, next_snapshot)
            if action == "approve":
                print(f"    选定方案 {record['choice']}")
            if action == "complete":
                print("    完成报告：")
                self._printBody(record["report"], "      ")

    def _printReplacedSolutions(self, solutions: list[str], first: int, next_snapshot: dict) -> None:
        next_solutions = next_snapshot["solutions"]
        for number, solution in enumerate(solutions, start=first):
            if number > len(next_solutions) or solution != next_solutions[number - 1]:
                self._printSolution(number, solution, prefix="    ")

    def _printSummary(self, proposal: dict, *, show_rev: bool = True) -> None:
        status = self.STATUS_LABELS[proposal["status"]]
        title = proposal["title"].replace("\n", "\n  ")
        revision = f"第 {proposal['rev']} 楼 · " if show_rev else ""
        print(f"#{proposal['id']} · {revision}{status} · {title}")

    def _printSolution(
        self, number: int, solution: str, *, prefix: str = "", chosen: bool = False,
    ) -> None:
        marker = f"{prefix}  {number}. "
        suffix = "（选定）" if chosen else ""
        if self._markdown is not None:
            self._printBody(solution, marker + suffix)
            return
        text = solution.replace("\n", "\n" + " " * len(marker))
        print(f"{marker}{text}{suffix}")


if __name__ == "__main__":
    raise SystemExit(CLI().run())
