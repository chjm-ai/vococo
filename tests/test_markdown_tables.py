"""用实际 Markdown 渲染器验证表格布局标记及换行边界。"""
import shutil
import subprocess
from pathlib import Path

import pytest


STATIC = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static"


def run_node(script, *args):
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node.js")
    result = subprocess.run([node, "-e", script, "--", *args], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return result.stdout


def render(source, *, chat=True):
    core = (STATIC / "app-core.js").read_text(encoding="utf-8")
    escape = next(line for line in core.splitlines() if line.startswith("const esc ="))
    renderer = (STATIC / "markdown.js").read_text(encoding="utf-8").split("\ninitDocPreview();", 1)[0]
    render_fn = "chatMdToHtml" if chat else "mdToHtml"
    script = "\n".join(['const location={origin:"https://vococo.example"};', escape, renderer,
                        f'process.stdout.write({render_fn}(process.argv[1]));'])
    return run_node(script, source)


def test_text_columns_keep_width_but_numeric_columns_stay_compact():
    html = render("| 项目 | 数量 | 变化 |\n| --- | --- | --- |\n"
                  "| 交付材料 | **1,024** | -12.5% |\n| 验收步骤 | — | `+3` |\n"
                  "| 待定 | | 0 |\n| 汇总 | ￥０ | 1.2e6 |\n| 补充 | １２ | ¥-2 |")
    assert 'class="md-table-scroll" role="region" aria-label="表格" tabindex="0"' in html
    assert '<th class="md-table-text">项目</th><th>数量</th><th>变化</th>' in html
    assert '<td><strong>1,024</strong></td><td>-12.5%</td>' in html
    assert '<td>—</td><td><code>+3</code></td>' in html
    assert '<td></td><td>0</td>' in html
    assert '<td>￥０</td><td>1.2e6</td>' in html
    assert '<td>１２</td><td>¥-2</td>' in html


def test_table_cell_colors_preserve_numeric_width_and_inline_formatting():
    html = render("| 状态 | 涨跌 |\n| --- | --- |\n"
                  "| [黄] **待确认** | [红] +2.35% |\n| [蓝] 进行中 | [绿]\t`-1.20%` |\n"
                  "| [灰] 未开始 | 0% |")
    assert '<th class="md-table-text">状态</th><th>涨跌</th>' in html
    assert '<td class="md-table-text" data-md-color="黄"><strong>待确认</strong></td>' in html
    assert '<td class="md-table-text" data-md-color="蓝">进行中</td>' in html
    assert '<td class="md-table-text" data-md-color="灰">未开始</td>' in html
    assert '<td data-md-color="红">+2.35%</td>' in html
    assert '<td data-md-color="绿"><code>-1.20%</code></td>' in html
    assert '<td>0%</td>' in html


def test_table_cell_colors_ignore_non_markers_and_keep_html_escaped():
    html = render("[红] 正文\n\n| [红] 表头 | 示例 |\n| --- | --- |\n"
                  "| [紫] 文字 | [红] |\n| [红]无空格 | 正文 [绿] 文字 |\n"
                  "| `[红] 代码` | [红](https://example.com) |\n"
                  "| [蓝] <em>仍是文本</em><br>下一行 | 保留 |")
    assert '<p>[红] 正文</p>' in html
    assert '>[红] 表头</th>' in html
    assert '>[紫] 文字</td>' in html and '>[红]</td>' in html
    assert '>[红]无空格</td>' in html and '>正文 [绿] 文字</td>' in html
    assert '<code>[红] 代码</code>' in html and '>红</a>' in html
    assert html.count('data-md-color=') == 1
    assert 'data-md-color="蓝">&lt;em&gt;仍是文本&lt;/em&gt;<br>下一行</td>' in html


def test_table_cell_colors_only_enable_in_chat_including_nested_lists():
    source = "- 明细\n  | 状态 | 涨跌 |\n  | --- | --- |\n  | [蓝] 进行中 | [红] +2.35% |"
    chat_html, preview_html = render(source), render(source, chat=False)
    assert 'data-md-color="蓝">进行中</td>' in chat_html
    assert '<td data-md-color="红">+2.35%</td>' in chat_html
    assert '<td class="md-table-text">[红] +2.35%</td>' in preview_html
    assert 'data-md-color' not in preview_html


def test_prose_gets_width_without_widening_stacked_labels_or_links():
    prose = "投手看完爆款仍然需要自己找人拍摄和剪辑，制作成本高。"
    multiline = "先确定负责人和交付时间<BR/>再记录可接受的替代方案<br />最后检查材料是否齐全"
    html = render("| 产品 | 说明 |\n| --- | --- |\n"
                  f"| **巨量即创 / 巨量创意**<br>**小红书聚光** | {prose} |\n"
                  f"| [入口](https://example.com/{'a' * 120})<br>说明 | {multiline} |\n"
                  "| https://example.com/catalog/parts/0123456789 | Check stock levels<br>Confirm lead times<br>Record any changes |\n"
                  "| TEK-4000-STAINLESS-SERIES-TEMPERATURE-SENSOR | — |")
    assert '<td class="md-table-text"><strong>巨量即创 / 巨量创意</strong><br><strong>小红书聚光</strong></td>' in html
    assert f'<td class="md-table-text md-table-long">{prose}</td>' in html
    assert html.count('<td class="md-table-text"><a href="https://example.com/') == 2
    assert '<td class="md-table-text">TEK-4000-STAINLESS-SERIES-TEMPERATURE-SENSOR</td>' in html
    assert '<td class="md-table-text md-table-long">先确定负责人和交付时间<br>再记录可接受的替代方案<br>最后检查材料是否齐全</td>' in html
    assert '<td class="md-table-text md-table-long">Check stock levels<br>Confirm lead times<br>Record any changes</td>' in html


def test_breaks_do_not_change_code_links_or_other_raw_html():
    html = render('正文第一行\n正文<br>第二行\n\n| 内容 | 示例 |\n| --- | --- |\n'
                  '| `保留<br>` [字面<br>链接](https://example.com) | '
                  'https://example.com<br>继续 &lt;br&gt; \\<br> <br title="标签"> <em>保持字面</em> |')
    assert '<p>正文第一行<br>正文&lt;br&gt;第二行</p>' in html
    assert '<code>保留&lt;br&gt;</code>' in html
    assert '>字面&lt;br&gt;链接</a>' in html
    assert '>https://example.com</a><br>继续' in html
    assert '&amp;lt;br&amp;gt;' in html
    assert '\\&lt;br&gt;' in html
    assert '&lt;br title=&quot;标签&quot;&gt; &lt;em&gt;保持字面&lt;/em&gt;' in html


def test_breaks_inside_raw_html_attributes_and_comments_stay_literal():
    html = render("| 内容 | 示例 |\n| --- | --- |\n"
                  "| <span title=\"<br>\" data-note='<BR />'>原文</span> <!-- <br> --><br>下一行 | 保留 |")
    assert '&lt;span title=&quot;&lt;br&gt;&quot; data-note=&#39;&lt;BR /&gt;&#39;&gt;原文&lt;/span&gt;' in html
    assert '&lt;!-- &lt;br&gt; --&gt;<br>下一行' in html
    assert html.count('<br>') == 1


def test_streaming_list_table_restores_scroll_and_focus_after_dom_replacement():
    old_html = render("- 明细\n  | 项目 | 数量 |\n  | --- | --- |\n  | 材料 | 1 |")
    assert '<ul><li>明细<div class="md-table-scroll"' in old_html
    preview = (STATIC / "preview.js").read_text(encoding="utf-8")
    helpers = preview[preview.index("function markdownTableScrollState"):preview.index("// 流式正文")]
    run_node(helpers + r'''
const assert=require("node:assert/strict");
const table=(header,scrollLeft)=>({
  querySelector:()=>({textContent:header}), scrollLeft, isConnected:false,
  focus(opts){assert.equal(opts.preventScroll,true); document.activeElement=this;},
});
const root=(listTables)=>({querySelectorAll:selector=>{
  assert.equal(selector,".md-table-scroll"); return listTables;
}});
const current=table("项目 数量",38), next=table("项目 数量",0);
const unchanged=table("保留表格",12), detachedCopy=table("保留表格",0);
const oldOther=table("旧表格",23), unrelated=table("新表格",0);
const document={activeElement:current};
const state=markdownTableScrollState(root([current,unchanged,oldOther]),root([next,detachedCopy,unrelated]));
next.isConnected=unrelated.isConnected=true;
document.activeElement=null;
restoreMarkdownTableScroll(state);
assert.equal(document.activeElement,next);
assert.equal(next.scrollLeft,38);
assert.equal(unchanged.scrollLeft,12);
assert.equal(detachedCopy.scrollLeft,0);
assert.equal(unrelated.scrollLeft,0);
''')
