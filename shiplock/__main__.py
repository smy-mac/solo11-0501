"""Offline ledger CLI."""
import argparse
import json
from pathlib import Path
from . import audit, demo, equipment, navigation, water
from .store import Store

HELP = dict(zip('configure register apply group cancel enter exit sound-draft review reissue plan release transfer issue receipt defect isolate repair witness restore'.split(),
                '装载配置 登记船舶 受理申请 核定编组 撤下待进船 实际进闸 实际离闸 复测吃水 复核循环 载船暂停改签 水量预留 释放预留 实际转水 动作发令 动作回执 登记缺陷 隔离设备 检修工单 行程见证 设备复役'.split()))


def database(parser):
    parser.add_argument('--db', required=True, help='SQLite 文件路径')


def main(argv=None):
    parser = argparse.ArgumentParser(description='船闸实航与省水循环台账')
    root = parser.add_subparsers(dest='domain', required=True, title='命令组')
    for name, detail in [('init', '初始化空库'), ('demo', '运行合成交班演练'), ('audit', '重放并核对账目')]:
        sub = root.add_parser(name, help=detail, description=detail)
        database(sub)
        if name == 'audit':
            sub.add_argument('--seq', type=int, help='截至提交序号')
    for module, detail in [(navigation, '通航'), (water, '水量'), (equipment, '设备')]:
        name = module.__name__.split('.')[-1]
        group = root.add_parser(name, help=detail, description=detail)
        operations = group.add_subparsers(dest='operation', required=True, title='业务操作')
        query = operations.add_parser('show', help='查询业务记录')
        database(query)
        query.add_argument('--seq', type=int, help='截至提交序号')
        query.add_argument('--kind', help='实体类型')
        query.add_argument('--id', help='实体标识')
        for operation in module.COMMANDS:
            sub = operations.add_parser(operation, help=HELP[operation], description=HELP[operation])
            database(sub)
            sub.add_argument('--command-id', required=True, help='全库唯一命令标识')
            sub.add_argument('--at', required=True, help='带时区的业务时间')
            sub.add_argument('--received', required=True, help='带时区的接收时间')
            sub.add_argument('--expected', type=int, required=True, help='目标实体预期版本，新建为 0')
            sub.add_argument('--data', required=True, help='JSON 对象，或 @ 加 JSON 文件路径')
    args = parser.parse_args(argv)
    if hasattr(args, 'data'):
        try:
            payload = json.loads(Path(args.data[1:]).read_text() if args.data.startswith('@') else args.data)
            if not isinstance(payload, dict):
                raise ValueError('载荷须是 JSON 对象')
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    with Store(args.db) as store:
        if args.domain == 'init':
            result = {'ok': True, 'code': 'OK', 'schema': 1}
        elif args.domain == 'demo':
            result = demo.demo(store)
        elif args.domain == 'audit':
            result = audit.check(store, args.seq)
        elif args.operation == 'show':
            result = audit.show(store, args.domain, args.seq, args.kind, args.id)
        else:
            result = store.command(args.domain, args.operation, payload, command_id=args.command_id,
                                   at=args.at, received=args.received, expected=args.expected)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
