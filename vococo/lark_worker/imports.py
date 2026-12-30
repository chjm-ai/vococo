"""飞书批量策略。一个预检或一次任务一个进程，只向宿主申请受限动作。"""
import json
import sys
import time

ROWS_PER_WRITE = 40
MAX_WRITE_BYTES = 48 * 1024
VERIFY_DELAYS = (1, 3)


def request(op, **values):
    message = {'protocol': 1, 'op': op, **values}
    sys.stdout.buffer.write(json.dumps(message, ensure_ascii=False).encode() + b'\n')
    sys.stdout.buffer.flush()
    if op != 'done':
        return json.loads(sys.stdin.buffer.readline())


def stop(reason):
    request('stop', reason=reason)
    raise SystemExit(1)


def reads(op, **params):
    # 只重试读取。写入失败或响应不明时不能重发。
    for delay in (0, *VERIFY_DELAYS):
        if delay:
            time.sleep(delay)
        value = request(op, **params)
        if value is not None:
            yield value


def batches(rows):
    size, batch = 32, {}
    for rid, values in rows.items():
        for field, value in values.items():
            length = len(json.dumps({rid: {field: value}}, ensure_ascii=False).encode()) + 1
            if size + length > MAX_WRITE_BYTES or (rid not in batch and len(batch) >= ROWS_PER_WRITE):
                yield batch
                size, batch = 32, {}
            batch.setdefault(rid, []).append(field)
            size += length
    if batch:
        yield batch


def matches(actual, expected):
    return actual == expected or (isinstance(expected, str) and expected.startswith(('https://', 'http://'))
                                  and actual == f'[{expected}]({expected})')


def fill_rows(pending):
    for selection in batches(pending):
        patch = request('patch', selection=selection)
        if not patch:
            continue
        for actual in reads('rows'):
            if all(matches(actual[r][k], v) for r, row in patch.items() for k, v in row.items()):
                request('accept_fields')
                break
        else:
            stop('fields')


def match_images(plan):
    expected = [set(group) for group in plan['baseline']]
    seen = set()
    for cell, token in plan['items']:
        if token is None:
            continue
        if (cell, token) in seen:
            stop('duplicate')
        seen.add((cell, token))
        expected[cell].add(token)
    if not check_all(expected, plan['cells']):
        stop('missing')
    return expected


def check_all(expected, current):
    if len(current) != len(expected) or any(cell.keys() - target for target, cell in zip(expected, current)):
        stop('extra')
    return all(target == cell.keys() for target, cell in zip(expected, current))


def check_cell(index, expected):
    for observed in reads('cell', index=index):
        if observed.keys() - expected:
            stop('extra')
        if expected == observed.keys():
            return observed
    stop('missing')


def fill_images(items, expected):
    for index, (cell, verified) in enumerate(items):
        if verified is not None:
            continue
        check_cell(index, expected[cell])
        receipt = request('upload', index=index)
        token = receipt['token']
        expected[cell].add(token)
        observed = check_cell(index, expected[cell])
        if observed[token] not in (None, receipt['size']):
            stop('size')
        request('accept_image', index=index)
    for current in reads('cells'):
        if check_all(expected, current):
            return
    stop('missing')


def run(plan):
    if plan['protocol'] != 1:
        stop('protocol')
    expected = match_images(plan)
    if not plan['preview']:
        request('ready')
        fill_rows(plan['pending'])
        if plan['items']:
            fill_images(plan['items'], expected)
    request('done')


if __name__ == '__main__':
    run(json.loads(sys.stdin.buffer.readline()))
