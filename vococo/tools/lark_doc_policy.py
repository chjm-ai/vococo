"""宿主核对获准的文档写入语义。独立版本不能为自己增加直通权限。"""
from __future__ import annotations

import re
from html import escape
from urllib.parse import urlsplit


def document_ref(value: str) -> str:
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9]+', value):
        return value
    url = urlsplit(value) if isinstance(value, str) else None
    host = (url.hostname or '') if url else ''
    if (not url or url.scheme != 'https' or url.username or url.password or url.port
            or not any(host == d or host.endswith('.' + d) for d in ('feishu.cn', 'larksuite.com'))
            or not re.fullmatch(r'/(docx|wiki)/[A-Za-z0-9]+/?', url.path)):
        raise ValueError('只接受飞书 HTTPS 文档链接或字母数字 token')
    return f'https://{host}{url.path}'


def _media(args):
    if args['operation'] == 'insert_video':
        title = args.get('title', '').strip() or '视频'
        name = title if title.lower().endswith('.mp4') else title + '.mp4'
        return f'<figure view-type="Preview"><source path="@./video.mp4" name="{escape(name)}"/></figure>'
    attributes = {'path': '@./image.png', 'caption': args.get('caption', '')}
    for key in ('width', 'height'):
        if key in args:
            attributes[key] = str(args[key])
    return '<img ' + ' '.join(f'{k}="{escape(v)}"' for k, v in attributes.items()) + '/>'


def _targets(args, mode):
    if mode in ('block_replace', 'block_delete'):
        keys = args.keys() & {'block_id', 'start_block_id', 'end_block_id'}
        if (keys not in ({'block_id'}, {'start_block_id', 'end_block_id'})
                or type(args.get('revision_id')) is not int or args['revision_id'] <= 0):
            raise ValueError('局部修改必须指明真实块和修订号。')
        result = []
        for key in sorted(keys):
            block = args[key]
            if not re.fullmatch(r'[A-Za-z0-9]{1,128}', block) or block in ('0', document_ref(args['doc']).split('/')[-1]):
                raise ValueError('块标识不正确。')
            result.extend(['--' + key.replace('_', '-'), block])
        return result
    if mode == 'block_insert_after':
        return ['--block-id', args['block_id']]
    if mode == 'str_replace':
        return ['--pattern', args['pattern']]
    return []


def same_write(args, argv, content):
    op = args['operation']
    prefix = ['docs', '+' + ('create' if op == 'create' else 'update'), '--as', 'user']
    markdown = ['--doc-format', 'markdown', '--content', '-']
    if op == 'create':
        title = ['--title', args['title']] if 'title' in args else []
        parent = ['--parent-token', document_ref(args['parent_token'])] if 'parent_token' in args else []
        return argv == prefix + markdown + title + parent and content == args['content']
    media = op in ('insert_image', 'insert_video')
    mode = 'block_insert_after' if media else args.get('mode', 'append')
    target = ['--doc', document_ref(args['doc']), '--command', mode, *_targets(args, mode)]
    revision = ['--revision-id', str(args.get('revision_id', -1))]
    if media:
        return (argv == prefix + target + ['--doc-format', 'xml', '--content', '-'] + revision
                and content == _media(args))
    if op != 'update' or content != args.get('content', ''):
        return False
    if mode in ('block_delete', 'block_replace'):
        return argv == prefix + target + revision + (markdown if mode == 'block_replace' else [])
    return mode in ('append', 'str_replace', 'block_insert_after', 'overwrite') and argv == prefix + markdown + target + revision
