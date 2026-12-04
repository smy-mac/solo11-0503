"""中文命令行入口。"""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

from . import audit, cell, gas, liquid
from .store import Store, dump


def filters(parser):
    parser.add_argument('--at', help='业务时点截止（含，须带时区）')
    parser.add_argument('--seq', type=int, help='提交序号截止（含）')


def parser():
    root = argparse.ArgumentParser(description='卫生填埋场离线交班台账', add_help=False)
    root.add_argument('-h', '--help', action='help', help='显示帮助')
    root.add_argument('--db', required=True, help='SQLite 台账路径')
    groups = root.add_subparsers(dest='group', required=True, title='命令')
    groups.add_parser('init', help='初始化或迁移数据库')
    groups.add_parser('demo', help='执行合成交班演练')
    filters(groups.add_parser('audit', help='复核分录、实物余额及交班限制'))
    descriptions = {'cell': '填埋施工', 'liquid': '集液抽送及外运', 'gas': '井组与火炬'}
    for name, module in (('cell', cell), ('liquid', liquid), ('gas', gas)):
        group = groups.add_parser(name, help=descriptions[name], description=descriptions[name])
        commands = group.add_subparsers(dest='action', required=True, title='业务操作')
        show = commands.add_parser('show', help='查询对象与关联证据')
        filters(show)
        show.add_argument('--id', help='实体身份')
        for action in module.ACTIONS:
            command = commands.add_parser(action, description=f'{descriptions[name]} · {action}')
            command.add_argument('--file', required=True, type=Path, help='UTF-8 JSON 请求文件')
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        with Store(args.db) as store:
            store.init()
            if args.group == 'init':
                result = {'schema': 3, 'state': 'ready'}
            elif args.group == 'demo':
                from .demo import run
                result = run(store)
            elif args.group == 'audit':
                store.db.execute('BEGIN')
                result = audit.audit(store.db, args.at, args.seq)
            elif args.action == 'show':
                store.db.execute('BEGIN')
                result = audit.show(store.db, args.group, args.at, args.seq, args.id)
            else:
                data = json.loads(args.file.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    raise ValueError('请求须为对象')
                result = store.execute(args.group + '.' + args.action, data)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        print(dump({'accepted': False, 'state': 'error', 'error': str(exc),
                    'reasons': ['storage_error' if isinstance(exc, sqlite3.Error) else 'invalid_payload']}))
        return 2
    print(dump(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
