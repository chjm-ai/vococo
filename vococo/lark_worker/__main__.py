"""一个请求一个进程。只生成请求计划，不能通过输入指定可执行文件或导入模块。"""
import json
import sys

import documents
import tables


def prepare(request):
    args = request['args']
    enabled = set(request['enabled']) & tables._OPTIONAL_READS.keys()
    operation = args.get('operation', 'fetch')
    if operation == 'table_capabilities':
        menu = tables.capabilities(tables._OPTIONAL_READS.keys(), request['status'])
        menu['document_operations'] = {
            name: {'parameters': sorted(fields), 'access': access}
            for name, (fields, access) in documents.OPERATIONS.items()
        }
        menu['optional_reads'] = sorted(name for name, (_, _, access) in tables._OPTIONAL_READS.items() if not access)
        menu['base_create_note'] = 'folder-token 与 use-default-folder=true 二选一。'
        return {'menu': menu}
    if operation == 'table':
        command = tables.command_for(args, enabled)
        return {'argv': command.argv, 'content': '', 'write': command.write}
    argv, content = documents.command_for(args)
    return {'argv': argv, 'content': content, 'write': documents.OPERATIONS[operation][1] != 'read'}


if __name__ == '__main__':
    request = json.load(sys.stdin.buffer)
    try:
        response = prepare(request)
    except ValueError as exc:
        response = {'invalid': str(exc)}
    sys.stdout.buffer.write(json.dumps({'protocol': 1, **response}, ensure_ascii=False).encode())
