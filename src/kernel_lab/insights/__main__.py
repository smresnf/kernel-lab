"""Kernel Lab 离线分析。所有输入来自指定目录，不连接模型、集群或注册表。"""

import argparse
import os
from pathlib import Path

from . import catalog, compiles, encode, history


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze", help="按项目冻结已结束的验收及可校验的反例")
    freeze.add_argument("root", type=Path, help="runs 目录")
    freeze.add_argument("project")
    freeze.add_argument("output", type=Path)
    freeze.set_defaults(func=history.freeze)
    score = commands.add_parser("score", help="对比固定评测集、独立标注和指定试验")
    score.add_argument("root", type=Path, help="评测目录")
    score.add_argument("--report", type=Path, help="默认使用历史观测")
    score.add_argument("--labels", type=Path)
    score.add_argument("--first", type=int, help="仅回放每次验收实际出场的前 N 人，无法推断缩减后的耗时")
    score.set_defaults(func=history.score)
    draft = commands.add_parser("regression", help="用已审核的模板转换反例，只生成草稿和来源记录")
    draft.add_argument("root", type=Path, help="评测目录")
    draft.add_argument("key", help="运行编号/验收编号")
    draft.add_argument("name", help="反例归档名")
    draft.add_argument("template", type=Path, help="含一个 {{probe}} 占位符的原生测试文件")
    draft.add_argument("target", type=Path, help="全新目录")
    draft.add_argument("--property", required=True, dest="property_text", help="需保持的性质")
    draft.add_argument("--before", help="只保留这个唯一标记之前的内容")
    draft.set_defaults(func=history.regression)
    query = commands.add_parser("search", help="按特征查询固定样本，输出 JSON Lines")
    query.add_argument("index", type=Path)
    query.add_argument("--require", action="append", default=[])
    query.add_argument("--exclude", action="append", default=[])
    query.add_argument("--extractor")
    query.set_defaults(func=catalog.search)
    builds = commands.add_parser("builds", help="比较两个 Ninja 构建目录和发布记录")
    builds.add_argument("previous", type=Path)
    builds.add_argument("current", type=Path)
    builds.add_argument("previous_meta", type=Path)
    builds.add_argument("meta", type=Path)
    builds.add_argument("project")
    builds.add_argument("output", type=Path)
    builds.add_argument("--cold", type=Path)
    builds.add_argument("--source", default="/work", help="编译时的源码根路径")
    builds.add_argument("--build-root", help="编译时 Ninja 的工作目录，默认使用实际构建目录")
    builds.add_argument("--targets", type=Path, help="每行一个目标文件相对路径")
    builds.set_defaults(func=compiles.analyze)
    args = vars(parser.parse_args())
    fn = args.pop("func")
    command = args.pop("command")
    try:
        result = fn(**args)
        for value in result if command == "search" else [result]:
            print(encode(value).decode())
    except (KeyError, TypeError, OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
