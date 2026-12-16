"use strict";
// 2026-08-14 从 index.html 拆出(前端模块化):Markdown 渲染(mdToHtml)+ 文档预览分屏(openDocPreview)。
// 与内联脚本同属全局作用域(无构建步骤),加载顺序见 index.html。

// ── Markdown 渲染(内置,不依赖 CDN)────────────────────────────────────────
// 只预览本地文件和本站文档。外站文章常以 .html 结尾，不能仅凭后缀拦截。
const DOC_EXT_RE = /\.(md|markdown|txt|html?|pdf|xlsx?|docx|csv|tsv|json|log|ya?ml|py|jsx?|tsx?|sh|css|xml)(\?[^\s)]*)?$/i;
function httpUrl(target){
  if(!/^https?:\/\//i.test(target)) return null;
  try{ return new URL(target); }catch(e){ return null; }
}
function isDocUrl(target){
  const url=httpUrl(target);
  return url?.origin===location.origin && (DOC_EXT_RE.test(url.pathname) || url.pathname.startsWith("/pub/"));
}
function chatUrlLinkHtml(txt, target, asCode=false){
  const url=target.startsWith("/pub/") ? location.origin+target : target;
  if(isDocUrl(url)) return docLinkHtml(txt,url);
  const link='<a href="'+url+'" target="_blank" rel="noopener">'+txt+'</a>';
  return asCode ? "<code>"+link+"</code>" : link;
}
function isLocalDocPath(target){
  if(target.includes("\\\\") || target.startsWith("//")) return false;
  if(/^file:/i.test(target)){
    try{const uri=new URL(target);return !uri.host && !uri.search && !uri.hash && /^file:\/\/\//i.test(target);}catch(e){return false;}
  }
  return !/^[a-z][a-z0-9+.-]*:/i.test(target);
}
function isLocalHtmlPath(target){
  return isLocalDocPath(target) && /\.html?$/i.test(target);
}
function docLinkHtml(txt, target){
  const isHttp = /^https?:\/\//i.test(target);
  if(!isHttp && !isLocalDocPath(target)) return txt;
  const attr = isHttp ? 'data-doc-url="'+target+'"' : 'data-doc-path="'+target+'"';
  // href 留着当兜底:点击处理器(见 initDocPreview)正常都会 preventDefault 走站内预览,
  // 万一 JS 没跑起来,http 链接至少还能退化成新标签页打开;本地路径不写 href——
  // 写 href="#" 会被 iOS 长按菜单"拷贝链接"拿到(结果是域名/#,没用),不写 href
  // 的 <a> 不会触发 iOS 链接长按菜单,用户长按变成文字选中,可以正常拷贝路径文本。
  return '<a'+(isHttp?' href="'+target+'"':'')+' class="doclink" '+attr+(isHttp?' target="_blank" rel="noopener"':"")+'>'+ic("doc")+" "+txt+"</a>";
}
function inlineMd(t, mode){
  t = esc(t);
  // 占位机制:markdown 链接、反引号代码 两类都先抠出来存进 parts、原地留一个不会被后面
  // 的正则误伤的占位符,等其余处理(粗体/斜体/裸链接/裸路径)跑完再统一还原。反引号也要
  // 抠出来是因为:用户习惯把路径包一层反引号提高可读性(``/Users/xx/report.md``),但仍然
  // 期待它可点——不占位的话反引号会先转成 <code>...</code>,后面裸路径正则要求的"前面是
  // 空白/行首"边界会被 <code> 的 '>' 挡住,导致包了反引号的路径反而点不了(2026-07-30 踩过)。
  // 占位符数字外面包一层 \u0000 转义序列(NUL),不能像原来"L"+数字那样直接拼数字——
  // 中文行文里到处是"共 3 个文件"这种夹数字写法,朴素占位符会跟真实文本撞车。注意这里
  // 必须写 \u0000 转义序列,不能敲字面 NUL 字节——HTML5 解析器会把源码里的字面 NUL
  // 替换成 U+FFFD,写字面字节等于占位符在浏览器里直接失效(改这段踩过一次,直接编辑
  // 工具似乎会把 \u0000 文本解释成真实 NUL 字节,这行改动是用脚本写的,不是用 Edit)。
  const parts=[];
  const hold = html => { parts.push(html); return "\u0000"+(parts.length-1)+"\u0000"; };
  t = t.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g,(m,txt,url)=>{
    let html;
    if(/^https?:\/\//i.test(url) || url.startsWith("/pub/")) html = chatUrlLinkHtml(txt,url);
    else if(DOC_EXT_RE.test(url)) html = docLinkHtml(txt,url);   // 本地路径 + 文档后缀 → 预览
    else html = txt;   // 本地路径但不是文档、也不是外链 → 没法点,退化成纯文字,别留死链接
    return hold(html);
  });
  t = t.replace(/`([^`]+)`/g,(m,c)=>{
    if(httpUrl(c) || c.startsWith("/pub/")) return hold(chatUrlLinkHtml(c,c,true));
    if(DOC_EXT_RE.test(c) && c.includes("/")) return hold(docLinkHtml(c,c));
    return hold("<code>"+c+"</code>");
  });
  t = t.replace(/(^|[\s(])(file:\/\/\/[^\s<>()`"'&]+\.html?)/gi,(m,pre,p)=>pre+hold(docLinkHtml(p,p)));
  t = t.replace(/\*\*([^*]+)\*\*/g,"<strong>$1</strong>");
  t = t.replace(/\*([^*\n]+)\*/g,"<em>$1</em>");
  t = t.replace(/https?:\/\/(?:(?!&(?:lt|gt|quot|#39);)[^\s<])+/gi,m=>{
    const url=m.replace(/[.,)，。！？；、]+$/,"");
    return httpUrl(url) ? hold(chatUrlLinkHtml(url,url))+m.slice(url.length) : m;
  });
  // 裸本地路径:除了 /Users/xx/report.md 这种绝对路径,更常见的是 AI 直接写相对路径,
  // 比如 "00-inbox/2026-07-30_xxx.md"(没有 ./ 前缀)。分两支:①有 / ~/ ./ ../ 显式前缀的,
  // 后面随便接什么字符(文件名本身常带中文,比如用户这个案例);②没有显式前缀的裸相对路径,
  // 目录段限定 ASCII(字母/数字/-_.)——限制住是为了不把"路径是~/x.md"这种中文紧贴着路径、
  // 中间没空格的情况,把前面的中文字也一起吞进链接里(踩过一次,见此前 commit)。
  // 两支共同要求：前面必须是行首/空白/左括号,且路径里至少有一段目录(不然"看下 config.py"
  // 这种孤零零的文件名也会被当成链接,误伤太多)。
  t = t.replace(/(^|[\s(])((?:~\/|\.{1,2}\/|\/)[^\s<>()`"'&]+\.(?:md|markdown|txt|html?|pdf|csv|json|log|ya?ml|py|jsx?|tsx?|sh|css|xml)|[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*\/[^\s<>()`"'&]+\.(?:md|markdown|txt|html?|pdf|csv|json|log|ya?ml|py|jsx?|tsx?|sh|css|xml))/g,
    (m,pre,p)=>pre+docLinkHtml(p,p));
  // 链接和代码仍在占位符里，只还原表格里的无属性换行。
  if(mode==="table") t = tableLineBreaks(t);
  t = t.replace(/\u0000(\d+)\u0000/g,(m,i)=>parts[+i]);   // 还原 markdown 链接 / 反引号代码
  return t;
}
function tableLineBreaks(text){
  // 先按完整的已转义标签匹配，避免把引号属性或注释里的 <br> 当成换行。
  const tag=/&lt;!--.*?--&gt;|\\?&lt;\/?[a-z][\w:-]*(?=[ \t/]|&gt;)(?:&quot;(?:(?!&quot;).)*&quot;|&#39;(?:(?!&#39;).)*&#39;|(?!&lt;|&gt;|&quot;|&#39;).)*&gt;/gi;
  return text.replace(tag,raw=>/^&lt;br[ \t]*\/?&gt;$/i.test(raw)?"<br>":raw);
}
function fencedMarkdown(src, codes, streaming){
  const lines=src.split("\n"), output=[];
  for(let i=0;i<lines.length;i++){
    const opening=lines[i].match(/^ *(`{3,}|~{3,})([^\n]*)$/);
    if(!opening){ output.push(lines[i]); continue; }
    const indent=lines[i].match(/^ */)[0];
    const fence=opening[1], lang=opening[2].trim().toLowerCase(), body=[];
    const end=new RegExp("^ {0,"+(indent.length+3)+"}"+fence[0]+"{"+fence.length+",}[ \\t]*$");
    let closed=false;
    while(++i<lines.length){ if(end.test(lines[i])){closed=true;break;} body.push(lines[i]); }
    const source=body.map(line=>line.startsWith(indent)?line.slice(indent.length):line).join("\n");
    if(lang==="mermaid" || lang==="html") codes.push(previewCodeHtml(lang,source,closed,streaming));
    else codes.push('<div class="codeblock"><button class="codecopy" onclick="copyCodeBlock(this)" title="复制代码">'+ic("copy")+
      '</button><pre class="code"><code>'+esc(source.replace(/\n$/,""))+"</code></pre></div>");
    output.push(indent+" C"+(codes.length-1)+" ");
  }
  return output.join("\n");
}
function listMarker(line){
  const match=line.match(/^( *)([-*+]|\d+[.)]) +(.*)$/);
  if(!match) return null;
  return {indent:match[1].length, tag:/\d/.test(match[2])?"ol":"ul",
    start:parseInt(match[2],10), width:match[0].length-match[3].length, text:match[3]};
}
function collectListItem(lines, index, marker){
  const body=[marker.text]; let i=index+1;
  while(i<lines.length){
    if(!lines[i].trim()){
      let next=i+1; while(next<lines.length&&!lines[next].trim()) next++;
      const sibling=listMarker(lines[next]||"");
      if(next===lines.length || (!sibling && !/^ +\S/.test(lines[next]))) break;
      if(sibling && sibling.indent<=marker.indent) break;
      if(lines[next].search(/\S/)<=marker.indent) break;
      body.push(""); i++; continue;
    }
    if(lines[i].search(/\S/)<=marker.indent) break;
    // 保留子列表的相对缩进,不能 trim 后当作父项的普通续行。
    body.push(lines[i].slice(Math.min(marker.width,lines[i].search(/\S/)))); i++;
  }
  return {body:body.join("\n"), next:i};
}
function renderList(lines, index, codes, tableColors){
  const first=listMarker(lines[index]); let html="", i=index;
  while(i<lines.length){
    const marker=listMarker(lines[i]);
    if(!marker || marker.indent!==first.indent || marker.tag!==first.tag) break;
    const item=collectListItem(lines,i,marker);
    const content=mdToHtml(item.body,false,codes,tableColors).replace(/^<p>([\s\S]*?)<\/p>/,"$1");
    html+="<li>"+content+"</li>"; i=item.next;
    let next=i; while(next<lines.length&&!lines[next].trim()) next++;
    const sibling=listMarker(lines[next]||"");
    if(sibling && sibling.indent===first.indent && sibling.tag===first.tag) i=next;
  }
  const start=first.tag==="ol"&&first.start!==1?' start="'+first.start+'"':"";
  return {html:"<"+first.tag+start+">"+html+"</"+first.tag+">", next:i};
}
function parseMdTableCell(text, tableColors){
  const marker=tableColors && text.match(/^\[([红绿黄蓝灰])\][ \t]+(\S.*)$/);
  return marker ? {text:marker[2], color:marker[1]} : {text, color:""};
}
function mdTableCellNeedsWidth(html){
  // 按可见文字估算，长网址或编号本身可以断行，不应把整列撑开。
  const lengths=html.split("<br>").map(line=>line.replace(/<[^>]*>/g,"")
    .replace(/&(?:amp|lt|gt|quot|#39);/g,"x").replace(/[!-~]{25,}/g,token=>token.slice(0,16))
    .replace(/\s+/g," ").trim().replace(/[^\x00-\x7f]/gu,"xx").length);
  // 明显的长行和多行说明都留宽度；叠放几个短名称不算长文。
  return lengths.some(length=>length>=36) ||
    lengths.reduce((sum,length)=>sum+(length>=16 ? length : 0),0)>=52;
}
function renderMdTable(head, rows, tableColors){
  const cells=rows.map(row=>head.map((_,k)=>parseMdTableCell(row[k]||"",tableColors)));
  const numeric=/^(?:[-–—]|[+−-]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:e[+−-]?\d+)?%?)$/i;
  const textColumns=head.map((_,k)=>cells.some(row=>{
    const text=row[k].text.replace(/^(\*\*|\*|`)(.+)\1$/,"$2").trim().normalize("NFKC");
    const value=text.replace(/^([+−-]?)\s*[$¥€£]\s*/,"$1");
    return text!=="" && !numeric.test(value);
  }));
  const cell=(tag,{text,color},k)=>{
    const html=inlineMd(text,"table");
    const wide=tag==="td" && textColumns[k] && mdTableCellNeedsWidth(html);
    const size=wide ? "md-table-text md-table-long" : textColumns[k] ? "md-table-text" : "";
    return "<"+tag+(size?' class="'+size+'"':"")+(color?' data-md-color="'+color+'"':"")+">"+html+"</"+tag+">";
  };
  const header=head.map((text,k)=>cell("th",{text},k)).join("");
  const body=cells.map(row=>"<tr>"+row.map((entry,k)=>cell("td",entry,k)).join("")+"</tr>").join("");
  return '<div class="md-table-scroll" role="region" aria-label="表格" tabindex="0"><table><thead><tr>'+header+
    '</tr></thead><tbody>'+body+'</tbody></table></div>';
}
function chatMdToHtml(src, streaming=false){
  return mdToHtml(src,streaming,null,true);
}
function mdToHtml(src, streaming=false, listCodes=null, tableColors=false){
  src = (src||"").replace(/\r\n/g,"\n");
  const codes=listCodes||[];
  if(!listCodes) src = fencedMarkdown(src,codes,streaming);
  const L = src.split("\n"); let out=""; let i=0; let para=[];
  const flush=()=>{ if(para.length){ out+="<p>"+para.map(inlineMd).join("<br>")+"</p>"; para=[]; } };
  const sepRe=/^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{1,}:?\s*)+\|?\s*$/;
  while(i<L.length){
    let ln=L[i];
    const cm=ln.match(/^ +C(\d+) $/);
    if(cm){ flush(); out+=codes[+cm[1]]; i++; continue; }
    if(!ln.trim()){ flush(); i++; continue; }
    let m;
    if(m=ln.match(/^(#{1,6})\s+(.*)$/)){ flush(); const n=m[1].length; out+="<h"+n+">"+inlineMd(m[2])+"</h"+n+">"; i++; continue; }
    if(/^\s*(---|\*\*\*|___)\s*$/.test(ln)){ flush(); out+="<hr>"; i++; continue; }
    // 表格
    if(ln.includes("|") && i+1<L.length && sepRe.test(L[i+1])){
      flush();
      const cells=r=>r.replace(/^\s*\|/,"").replace(/\|\s*$/,"").split("|").map(c=>c.trim());
      const head=cells(ln); i+=2; const rows=[];
      while(i<L.length && L[i].includes("|") && L[i].trim()){ rows.push(cells(L[i])); i++; }
      out+=renderMdTable(head,rows,tableColors); continue;
    }
    if(m=ln.match(/^\s*>\s?(.*)$/)){ flush(); const q=[]; while(i<L.length&&(m=L[i].match(/^\s*>\s?(.*)$/))){ q.push(m[1]); i++; } out+="<blockquote>"+q.map(inlineMd).join("<br>")+"</blockquote>"; continue; }
    if(listMarker(ln)){
      flush();
      const list=renderList(L,i,codes,tableColors);
      out+=list.html; i=list.next; continue;
    }
    para.push(ln); i++;
  }
  flush();
  return out;
}

// ── 文档预览分屏(右侧滑出)────────────────────────────────────────────────
// 触发源有两处:1) 聊天正文里的 .doclink(见 inlineMd/docLinkHtml,事件委托在 #wrap 上)
// 2) 工具卡片里可点的文件路径(见 tool-card.js 的 toolCardShell 第 5 个参数)。
// 两种链接分两条取数路径:http(s) 链接直接拿 URL 打(同源 /pub/ 页面也走真实 URL,
// 保证页内相对资源能正常加载);本地文件路径没有可直接访问的 URL(会挡在鉴权后面),
// 走 /doc/preview 接口带 X-Auth-Token 头取 blob。
const DP = {objUrl:null};
function extOf(u){ const m=(u||"").match(/\.([a-z0-9]+)(?:\?.*)?$/i); return m ? m[1].toLowerCase() : ""; }
function dpRevoke(){ if(DP.objUrl){ URL.revokeObjectURL(DP.objUrl); DP.objUrl=null; } }
// hideDocPreviewPanel 只管隐藏 DOM(切会话离开当前视图用,不清该会话记住的面板状态);
// closeDocPreview 是用户主动关闭(点 X / Esc),连同 S.docPreview[S.conv] 一并清掉。
function hideDocPreviewPanel(){
  $("#docPreview").hidden = true;
  dpRevoke();
  $("#dpBody").innerHTML = "";
}
function closeDocPreview(){
  delete S.docPreview[S.conv];
  hideDocPreviewPanel();
  if(typeof syncAgentHeader==="function") syncAgentHeader();   // Agent 面板开着的话接回来
}
async function openDocPreview({kind, target, title, highlight=""}){
  if(kind==="path" && isLocalHtmlPath(target) && $("#wrap")) return openLocalHtmlPreview(null,target,title);
  const conv=S.conv, state={kind, target, title, highlight};
  S.docPreview[conv] = state;
  dpRevoke();
  if(typeof hideAgentPanel==="function") hideAgentPanel();   // 两个右侧栏不同时占位
  $("#docPreview").hidden = false;
  $("#dpTitle").textContent = title || target;
  $("#dpUrlText").textContent = kind==="artifact" ? title : target;
  $("#dpCopyBtn").hidden = !target || kind==="artifact";
  $("#dpCopyBtn").onclick = ()=>{
    if(!target) return;
    navigator.clipboard.writeText(target).then(()=>{
      const old = $("#dpCopyBtn").innerHTML;
      $("#dpCopyBtn").innerHTML = ic("save");
      setTimeout(()=>$("#dpCopyBtn").innerHTML = old, 1200);
    }).catch(()=>{});
  };
  const body = $("#dpBody");
  body.innerHTML = '<div class="dp-loading">'+DOTS+'</div>';
  const url=kind==="url" ? httpUrl(target) : null;
  $("#dpOpenBtn").hidden = !url;
  $("#dpOpenBtn").onclick = url ? ()=>window.open(url.href, "_blank", "noopener") : null;
  $("#dpWinBtn").hidden = kind==="url" && url?.origin!==location.origin;
  // 独立窗口:走真实页面 /doc-preview.html,不是当前对话内的分屏——token 不经 URL(那是
  // 明确的安全红线,见 web_auth.py),独立窗口靠同源共享的 localStorage 自己取 token。
  $("#dpWinBtn").onclick = ()=>{
    const params = new URLSearchParams({kind, target, title: title||target, highlight});
    if(S.conv) params.set("conv", S.conv);
    window.open("/doc-preview.html?"+params.toString(), "_blank",
      "noopener,width=980,height=860,menubar=no,toolbar=no,location=no,status=no");
    closeDocPreview();
  };
  $("#dpDlBtn").hidden = true;
  if(kind==="url"){ renderDocUrl(target, highlight); return; }
  try{
    const endpoint=kind==="artifact"
      ? "/artifacts/"+encodeURIComponent(target)+"/download?"+new URLSearchParams({conv:conv||""})
      : "/doc/preview?"+new URLSearchParams({conv:conv||"",path:target});
    const office=/^(xlsx?|csv|tsv|docx)$/.test(extOf(kind==="artifact" ? title : target));
    if(office) prepareOfficeDownload(endpoint,kind==="artifact" ? title : target);
    const resp = await api(endpoint+(office ? "&format=office" : ""));
    const content=resp.ok ? (office ? await resp.json() : await resp.blob()) : null;
    if(S.conv!==conv || S.docPreview[conv]!==state || $("#docPreview").hidden) return;
    if(!resp.ok){
      let msg = "预览失败("+resp.status+")";
      try{ const j=await resp.json(); if(j.error) msg=j.error; }catch(e){}
      body.innerHTML = '<div class="dp-err">'+esc(msg)+'</div>';
      return;
    }
    if(office) renderOfficePreview(content,body);
    else renderDocBlob(content, kind==="artifact" ? title : target, highlight);
  }catch(e){
    if(S.conv!==conv || S.docPreview[conv]!==state || $("#docPreview").hidden) return;
    body.innerHTML = '<div class="dp-err">加载失败,检查一下网络</div>';
  }
}
// 本站发布页用真实 URL 加载相对资源；不允许 iframe 直接导航顶层页面。
const DP_URL_SANDBOX = 'sandbox="allow-scripts allow-same-origin allow-popups allow-forms"';
function highlightPreviewText(body, text){
  const phrase = (text||"").trim();
  if(!phrase) return;
  const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  let node;
  while((node = walker.nextNode())){
    const start = node.data.indexOf(phrase);
    if(start < 0) continue;
    const fragment = document.createDocumentFragment();
    fragment.append(node.data.slice(0, start));
    const mark = document.createElement("mark");
    mark.className = "dp-highlight"; mark.textContent = phrase; fragment.append(mark);
    fragment.append(node.data.slice(start + phrase.length));
    node.parentNode.replaceChild(fragment, node);
    requestAnimationFrame(()=>mark.scrollIntoView({block:"center", behavior:"smooth"}));
    return;
  }
}

function renderDocUrl(target, highlight=""){
  const body=$("#dpBody"), url=httpUrl(target);
  if(url?.origin!==location.origin){
    body.innerHTML = '<div class="dp-err">'+(url ? '外部链接不支持站内预览，请点右上角「在新标签页打开」。' : '预览地址无效。')+'</div>';
    return;
  }
  const ext=extOf(url.pathname);
  if(ext==="md"||ext==="markdown"||ext==="txt"){
    fetch(url.href).then(r=>r.text()).then(txt=>{
      if(ext==="txt"){ body.innerHTML=""; const pre=el("pre","dp-text"); pre.textContent=txt; body.append(pre); }
      else body.innerHTML='<div class="dp-md bubble">'+mdToHtml(txt)+'</div>';
      highlightPreviewText(body, highlight);
    }).catch(()=>{ body.innerHTML='<div class="dp-err">读取失败，请点右上角「在新标签页打开」。</div>'; });
    return;
  }
  if(/^(png|jpe?g|gif|webp|svg)$/.test(ext)){ body.innerHTML='<img class="dp-img" src="'+esc(url.href)+'">'; return; }
  body.innerHTML='<iframe class="dp-frame" '+DP_URL_SANDBOX+' src="'+esc(url.href)+'"></iframe>';
}
function prepareOfficeDownload(endpoint,filename){
  const button=$("#dpDlBtn"); button.hidden=false;
  button.onclick=async()=>{
    button.disabled=true;
    try{
      const response=await api(endpoint);
      if(!response.ok) throw new Error("下载失败，请稍后重试");
      const url=URL.createObjectURL(await response.blob());
      const link=document.createElement("a"); link.href=url; link.download=filename.split("/").pop();
      document.body.append(link); link.click(); link.remove();
      setTimeout(()=>URL.revokeObjectURL(url),4000);
    }catch(error){ alert(error.message||"下载失败，请稍后重试"); }
    finally{ button.disabled=false; }
  };
}
function officeTable(sheet){
  const wrap=el("div","dp-office-grid"), table=document.createElement("table");
  const rows=sheet.rows||[];
  if(!rows.length){ wrap.textContent="空表格"; return wrap; }
  const head=document.createElement("tr"); head.append(el("th"));
  const columns=Math.max(0,...rows.map(row=>row.length));
  for(let col=0;col<columns;col++){
    const th=el("th"); let n=col+1, label="";
    while(n){ n--; label=String.fromCharCode(65+n%26)+label; n=Math.floor(n/26); }
    th.textContent=label; head.append(th);
  }
  const thead=document.createElement("thead"); thead.append(head); table.append(thead);
  const tbody=document.createElement("tbody");
  rows.forEach((row,index)=>{
    const tr=document.createElement("tr"), number=el("th"); number.textContent=String(index+1); tr.append(number);
    for(let col=0;col<columns;col++){ const td=el("td"); td.textContent=row[col]??""; tr.append(td); }
    tbody.append(tr);
  });
  table.append(tbody); wrap.append(table); return wrap;
}
function officeNote(text){ const note=el("p","dp-office-note"); note.textContent=text; return note; }
function renderOfficePreview(data,body){
  body.replaceChildren(); const root=el("div","dp-office"); body.append(root);
  root.append(officeNote(data.note||"只读预览"));
  if(data.kind==="spreadsheet"){
    const tabs=el("div","dp-office-tabs"), content=el("div","dp-office-content");
    tabs.setAttribute("role","group"); tabs.setAttribute("aria-label","工作表"); root.append(tabs,content);
    (data.sheets||[]).forEach((sheet,index)=>{
      const button=el("button"); button.type="button"; button.textContent=sheet.name;
      button.setAttribute("aria-pressed",String(index===0));
      const select=()=>{
        for(const tab of tabs.children) tab.setAttribute("aria-pressed",String(tab===button));
        content.replaceChildren(officeTable(sheet));
        if(sheet.truncated) content.append(officeNote("此工作表已截断，请下载查看完整内容。"));
      };
      button.onclick=select; tabs.append(button); if(index===0) select();
    });
    if(!data.sheets?.length) content.append(officeNote("没有可预览的工作表。"));
  }else{
    for(const block of data.blocks||[]){
      if(block.type==="table"){
        root.append(officeTable(block));
        if(block.truncated) root.append(officeNote("此表格已截断，请下载查看完整内容。"));
      }else if(block.type==="image" && /^data:image\/png;base64,/.test(block.src)){
        const image=el("img","dp-img"); image.src=block.src; image.alt="文档图片"; root.append(image);
      }else{ const paragraph=el("p"); paragraph.textContent=block.text||""; root.append(paragraph); }
    }
    if(!data.blocks?.length) root.append(officeNote("文档无可预览内容。"));
  }
  if(data.truncated) root.append(officeNote("内容已截断，请下载查看完整文件。"));
}
function renderDocBlob(blob, target, highlight=""){
  const body=$("#dpBody"), ctype=(blob.type||"").split(";")[0].trim(), ext=extOf(target);
  $("#dpDlBtn").hidden=false;
  $("#dpDlBtn").onclick=()=>{
    const u=URL.createObjectURL(blob);
    const a=document.createElement("a"); a.href=u; a.download=target.split("/").pop()||"download";
    document.body.append(a); a.click(); a.remove();
    setTimeout(()=>URL.revokeObjectURL(u), 4000);
  };
  const isMd = ext==="md"||ext==="markdown"||ctype==="text/markdown";
  const textExts=["txt","json","log","py","js","jsx","ts","tsx","sh","yml","yaml","css","xml","csv","ini"];
  if(isMd){
    blob.text().then(txt=>{ body.innerHTML='<div class="dp-md bubble">'+mdToHtml(txt)+'</div>'; highlightPreviewText(body, highlight); });
  } else if(ctype==="text/html"||ext==="html"||ext==="htm"){
    blob.text().then(txt=>{ body.replaceChildren(makeSafePreviewFrame(txt)); });
  } else if(ctype.startsWith("text/")||textExts.includes(ext)){
    blob.text().then(txt=>{ body.innerHTML=""; const pre=el("pre","dp-text"); pre.textContent=txt; body.append(pre); highlightPreviewText(body, highlight); });
  } else if(ctype.startsWith("image/")||/^(png|jpe?g|gif|webp|svg)$/.test(ext)){
    // 附件下载固定为二进制类型，SVG 作为图片加载时需要明确 MIME。
    if(ext==="svg") blob=blob.slice(0,blob.size,"image/svg+xml");
    DP.objUrl=URL.createObjectURL(blob); body.innerHTML='<img class="dp-img" src="'+DP.objUrl+'">';
  } else if(ctype==="application/pdf"||ext==="pdf"){
    // Safari 对 <iframe src="blob:...">渲染 PDF 是已知 WebKit 老毛病,整页空白(2026-08-25 排查确认);
    // <embed> 走插件式渲染路径,Safari/Chrome/Firefox 都认,换掉 iframe 即可。
    DP.objUrl=URL.createObjectURL(blob); body.innerHTML='<embed class="dp-frame" type="application/pdf" src="'+DP.objUrl+'">';
  } else {
    body.innerHTML='<div class="dp-err">这种文件类型暂不支持预览,点右上角下载看</div>';
  }
}
function initDocPreview(){
  $("#dpOpenBtn").innerHTML=ic("external");
  $("#dpWinBtn").innerHTML=ic("newwin");
  $("#dpDlBtn").innerHTML=ic("download");
  $("#dpCopyBtn").innerHTML=ic("copy");
  $("#dpClose").innerHTML=ic("close");
  $("#dpClose").onclick=closeDocPreview;
  document.addEventListener("keydown", e=>{ if(e.key==="Escape" && !$("#docPreview").hidden) closeDocPreview(); });
  $("#wrap").addEventListener("click", e=>{
    const a=e.target.closest("a.doclink");
    if(!a) return;
    e.preventDefault();
    const url=a.dataset.docUrl, path=a.dataset.docPath, title=a.textContent.trim();
    if(url) openDocPreview({kind:"url", target:url, title});
    else if(path && isLocalHtmlPath(path)) openLocalHtmlPreview(a,path,title);
    else if(path) openDocPreview({kind:"path", target:path, title});
  });
}
initDocPreview();

// ── 预览面板宽度可拖拽调整(拖左边缘,记住上次宽度)──────────────────────────
// 移动端(#docPreview 变 position:fixed 全屏,见 styles.css)没有 #dpResize,下面的
// 逻辑靠 handle 判空自然跳过,不用另写媒体查询分支。
const DP_WIDTH_KEY = "vococo_docpreview_width";
const DP_WIDTH_MIN = 320, DP_WIDTH_MAX_VW = 0.92;
function initDocPreviewResize(){
  const panel = $("#docPreview"), handle = $("#dpResize");
  if(!panel || !handle) return;
  const clamp = w => Math.max(DP_WIDTH_MIN, Math.min(innerWidth*DP_WIDTH_MAX_VW, w));
  const saved = parseInt(localStorage.getItem(DP_WIDTH_KEY)||"", 10);
  if(saved) panel.style.width = clamp(saved)+"px";
  let startX=0, startW=0;
  const onMove = e => { panel.style.width = clamp(startW + (startX - e.clientX))+"px"; };
  const onUp = () => {
    document.removeEventListener("pointermove", onMove);
    document.removeEventListener("pointerup", onUp);
    document.body.style.cursor=""; document.body.style.userSelect="";
    localStorage.setItem(DP_WIDTH_KEY, Math.round(panel.getBoundingClientRect().width));
  };
  handle.addEventListener("pointerdown", e=>{
    startX = e.clientX; startW = panel.getBoundingClientRect().width;
    document.body.style.cursor="col-resize"; document.body.style.userSelect="none";
    document.addEventListener("pointermove", onMove);
    document.addEventListener("pointerup", onUp);
    e.preventDefault();
  });
}
initDocPreviewResize();
