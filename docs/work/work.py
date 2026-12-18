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
        "discussion": "讨论",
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
            if args.dry_run and (args.command in ("tui", "list", "show", "check")
                                 or getattr(args, "op", None) in ("show", "list", "export")):
                raise ValueError("--dry-run 只用于写入命令")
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

            board = Board(args.file, expected_rev=args.rev, dry_run=args.dry_run)
            result = self._execute(board, args)
            if args.dry_run:
                if not args.json:
                    print(board.preview or "无变化")
                    return 0
                result = {"dry_run": True, "diff": board.preview, "result": result}
            if args.json:
                print(json.dumps(result, ensure_ascii=False, allow_nan=False))
            elif args.command in ("solution", "discussion") and args.op in ("list", "show", "export"):
                self._printEntries(args, result)
            else:
                self._printResult(args.op if args.command == "proposal" else args.command, result)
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
        parser.add_argument("--dry-run", action="store_true", help="预览改动，不写入")
        parser.add_argument("--rev", type=int, help="期望的议案版本")
        commands = parser.add_subparsers(dest="command")
        parser.set_defaults(command="tui")

        for group, label, operations in (
            ("proposal", "议案", "list show create edit delete"),
            ("solution", "方案", "list show add edit delete"),
            ("discussion", "讨论", "list show add insert edit delete export import"),
        ):
            sub = commands.add_parser(group, help=label, allow_abbrev=False).add_subparsers(dest="op", required=True)
            for op in operations.split():
                cmd = sub.add_parser(op, allow_abbrev=False)
                cmd.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
                if op not in ("list", "show", "export"):
                    cmd.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)
                    if op != "create":
                        cmd.add_argument("--rev", type=int, default=argparse.SUPPRESS)
                if group != "proposal" or op not in ("create", "list"):
                    cmd.add_argument("id", type=int, metavar="ID")
                if group != "proposal" and op in ("show", "insert", "edit", "delete"):
                    cmd.add_argument("number", type=int, metavar="楼层" if group == "discussion" else "方案编号")
                if group == "proposal":
                    if op in ("create", "edit"):
                        cmd.add_argument("--title", required=op == "create")
                        cmd.add_argument("--reason", required=op == "create")
                    if op == "list":
                        cmd.add_argument("--status", choices=(*self.STATUS_LABELS, "all"))
                elif op in ("add", "insert", "edit"):
                    body = cmd.add_mutually_exclusive_group(required=op != "edit")
                    body.add_argument("--body")
                    body.add_argument("--body-file", type=Path, help="正文文件，- 表示标准输入")
                    if group == "discussion":
                        cmd.add_argument("--author", choices=("user", "agent"), required=op != "edit")
                        cmd.add_argument("--at", help="补录的 UTC 时间")
                    else:
                        kind = cmd.add_mutually_exclusive_group(required=op == "add")
                        kind.add_argument("--architecture-mmd", type=Path, help="完整拟议类图，- 表示标准输入")
                        kind.add_argument("--no-architecture", action="store_true", help="普通方案，编辑时移除差异")
                elif group == "solution" and op == "show":
                    view = cmd.add_mutually_exclusive_group()
                    view.add_argument("--body", action="store_true")
                    view.add_argument("--architecture", action="store_true")
                elif op == "import":
                    cmd.add_argument("--file", dest="source", type=Path, default=Path("-"), help="讨论 JSON，默认标准输入")

        for name, help_text in (
            ("create", "提交议案"),
            ("list", "列出议案"),
            ("show", "查看最新方案和完整讨论"),
            ("update", "修订原帖"),
            ("edit", "按编号编辑方案"),
            ("add", "新增独立方案"),
            ("reply", "回复讨论"),
            ("delete", "撤下议案"),
            ("check", "核对已通过、待实施的方案"),
            ("complete", "提交完成报告"),
            ("tui", "打开交互审阅界面（默认）"),
        ):
            command = commands.add_parser(name, help=help_text, allow_abbrev=False)
            if name in ("show", "update", "edit", "add", "reply", "delete", "check", "complete"):
                command.add_argument("id", type=int, metavar="ID", help="议案编号")
            if name in ("create", "update"):
                command.add_argument("--title", required=name == "create", help="标题")
                command.add_argument("--reason", required=name == "create", help="背景和影响")
            if name == "edit":
                command.add_argument("number", type=int, metavar="NUMBER", help="方案编号，从 1 开始")
            if name in ("create", "edit", "add"):
                command.add_argument("--solution", required=name != "create", help="完整方案正文")
                kind = command.add_mutually_exclusive_group()
                kind.add_argument("--architecture-mmd", type=Path, metavar="PATH", help="拟议完整类图，- 表示标准输入")
                kind.add_argument("--no-architecture", action="store_true", help="声明方案不变更架构")
            if name == "reply":
                command.add_argument("--comment", required=True, help="补充说明")
            if name == "complete":
                command.add_argument("--report", required=True, help="实际改动、验证结果和范围")
            if name == "list":
                command.add_argument(
                    "--status", choices=(*self.STATUS_LABELS, "all"), help="筛选状态，默认隐藏已撤下议案",
                )
        return parser

    def _execute(self, board: Board, args: argparse.Namespace) -> list[dict] | dict:
        if args.command == "proposal":
            if args.op == "create":
                return board.create(args.title, args.reason)
            args.command = "update" if args.op == "edit" else args.op
        if args.command in ("solution", "discussion"):
            return self._entries(board, args)
        if args.command in ("create", "edit", "add"):
            plan = args.solution
            path = args.architecture_mmd
            if plan is None:
                if path or args.no_architecture:
                    raise ValueError("须同时提交 --solution")
            elif path:
                model = self._input(path)
                previous = None
                if args.command == "edit":
                    current = board.get(args.id)["solutions"][args.number - 1]
                    previous = current if isinstance(current, dict) else None
                plan = board.architectureSolution(plan, model, previous)
            elif not args.no_architecture:
                raise ValueError("架构方案须提供 --architecture-mmd PATH；普通方案须声明 --no-architecture")
        match args.command:
            case "create":
                return board.create(args.title, args.reason, [plan] if plan is not None else [])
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
                return board.update(args.id, title=args.title, reason=args.reason)
            case "edit":
                return board.edit(args.id, args.number, plan)
            case "add":
                return board.add(args.id, plan)
            case "reply":
                return board.reply(args.id, args.comment)
            case "delete":
                return board.delete(args.id)
            case "check":
                return board.check(args.id)
            case "complete":
                return board.complete(args.id, args.report)
            case _:
                raise ValueError(f"未知命令：{args.command}")

    @staticmethod
    def _input(path):
        return sys.stdin.read() if path == Path("-") else path.read_text(encoding="utf-8")

    def _entries(self, board, args):
        op = args.op
        number = getattr(args, "number", None)
        discussion = args.command == "discussion"
        if op in ("list", "show", "export"):
            post = board.get(args.id)
            if discussion:
                data = board.discussion(post)
            else:
                data = {"id": args.id, "rev": post["rev"], "entries": [
                    {"number": n, **(plan if isinstance(plan, dict) else {"solution": plan})}
                    for n, plan in enumerate(post["solutions"], 1)]}
            if op == "show":
                entry = next((e for e in data["entries"] if e["floor" if discussion else "number"] == number), None)
                if entry is None:
                    raise ValueError("指定条目不存在")
                if not discussion and args.architecture:
                    if "architecture_diff" not in entry:
                        raise ValueError("此方案没有架构差异")
                    return entry["architecture_diff"]
                if not discussion and args.body:
                    return entry["solution"]
                return {"id": args.id, "rev": post["rev"], **entry}
            return data
        if op == "import":
            document = json.loads(self._input(args.source), object_pairs_hook=Board._uniqueKeys)
            return board.discuss(args.id, op, document=document)
        if board.expected_rev is None:
            board.expected_rev = board.get(args.id)["rev"]
        if op == "delete":
            return (board.discuss if discussion else board.solutions)(args.id, op, number)
        path = getattr(args, "architecture_mmd", None)
        if path == args.body_file == Path("-"):
            raise ValueError("正文和类图不能同时读取标准输入")
        body = self._input(args.body_file) if args.body_file else args.body
        if discussion:
            if body is None and args.author is None and args.at is None:
                raise ValueError("请指定发言、作者或时间")
            return board.discuss(args.id, op, number, author=args.author, body=body, at=args.at)
        model = self._input(path) if path else None
        if op == "add":
            return board.add(args.id, board.architectureSolution(body, model) if path else body)
        if body is None and not path and not args.no_architecture:
            raise ValueError("请指定正文或架构变更")
        if path:
            current = board.get(args.id)["solutions"][number - 1]
            previous = current if isinstance(current, dict) else None
            if body is None:
                body = previous["solution"] if previous is not None else current
            plan = board.architectureSolution(body, model, previous)
            return board.edit(args.id, number, plan)
        return board.solutions(args.id, op, number, body=body, model=model, clear=args.no_architecture)

    def _printEntries(self, args, result):
        if args.op == "export":
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif isinstance(result, str):
            print(result, end="" if result.endswith("\n") else "\n")
        else:
            if sys.stdout.isatty():
                from markdown_view import Markdown
                self._markdown = Markdown()
            print(f"#{result['id']} · 版本 {result['rev']}")
            for item in result.get("entries", [result]):
                if args.command == "solution":
                    self._printSolution(item["number"], item if "architecture_diff" in item else item["solution"])
                else:
                    label = self.ACTION_LABELS[item["locked"]] + "（只读）" if "locked" in item else "讨论"
                    author = {"user": "用户", "agent": "Agent"}.get(item.get("author"), "")
                    print(f"第 {item['floor']} 楼 · {author} {label} · {item['at']}")
                    if item.get("body"):
                        self._printBody(item["body"], "  ")

    def _printResult(self, command: str, result: list[dict] | dict) -> None:
        if isinstance(result, list):
            if not result:
                print("没有符合条件的议案。")
            for proposal in result:
                self._printSummary(proposal, show_rev=False)
            return
        if command in ("show", "check") and sys.stdout.isatty():
            from markdown_view import Markdown

            self._markdown = Markdown()
        if command == "check":
            print(f"#{result['id']} · 通过 · 选定方案 {result['choice']}")
            print(indent(result["title"], "  "))
            if "architecture_diff" in result:
                self._printSolution(result["choice"], result)
            else:
                print(indent(result["solution"], "  "))
            return

        self._printSummary(result)
        if command != "show":
            return
        print("背景：")
        self._printBody(result["reason"], "  ")
        print("方案：" if result["solutions"] else "尚无方案")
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
        for record in history:
            action = record["action"]
            author = Board.author(record)
            print(f"  第 {record['rev']} 楼 · {author} · {self.ACTION_LABELS[action]} · {record['at']}")
            if record.get("comment"):
                self._printBody(record["comment"], "    ")
            if action == "approve":
                print(f"    选定方案 {record['choice']}")
            if action == "complete":
                print("    完成报告：")
                self._printBody(record["report"], "      ")

    def _printSummary(self, proposal: dict, *, show_rev: bool = True) -> None:
        status = self.STATUS_LABELS[proposal["status"]]
        title = proposal["title"].replace("\n", "\n  ")
        revision = f"第 {len(proposal['history'])} 楼 · " if show_rev else ""
        print(f"#{proposal['id']} · {revision}{status} · {title}")

    def _printSolution(
        self, number: int, solution: str | dict, *, prefix: str = "", chosen: bool = False,
    ) -> None:
        marker = f"{prefix}  {number}. "
        suffix = "（选定）" if chosen else ""
        if self._markdown is not None:
            width = max(15, min(92, os.get_terminal_size(sys.stdout.fileno()).columns - 1))
            print("\n".join(self._markdown.plan(solution, width, marker + suffix)))
            return
        if isinstance(solution, dict):
            print(f"{marker}{suffix}架构变更")
            print(solution["architecture_diff"])
            print("方案正文：")
            print(indent(solution["solution"], "  "))
            return
        text = solution.replace("\n", "\n" + " " * len(marker))
        print(f"{marker}{text}{suffix}")


if __name__ == "__main__":
    raise SystemExit(CLI().run())
