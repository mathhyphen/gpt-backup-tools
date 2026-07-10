#!/usr/bin/env python3
"""Build a 3D knowledge graph page from ChatGPT backup wiki units.

Reads wiki/units/*.md and wiki/wiki-index.json, then writes graph.json,
graph.html, and graph.js into the Pages site directory.

Usage:
  python build_wiki_graph.py
  python build_wiki_graph.py --backup-dir /path/to/backup --site-dir ./site
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import defaultdict
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except AttributeError:
    pass

SCRIPT_DIR = Path(__file__).parent.resolve()
BACKUP_DIR = Path(os.environ.get("CHATGPT_BACKUP_DIR") or (Path.home() / "chatgpt-backup-data"))
SITE_DIR = Path(os.environ.get("CHATGPT_PUBLISH_SITE") or (SCRIPT_DIR / "site"))

DOMAIN_GROUPS = {
    "医学影像": 1,
    "生成模型": 2,
    "agent": 3,
    "wiki": 3,
    "Docker": 4,
    "Linux": 4,
    "远程开发": 4,
    "论文阅读": 5,
    "论文投稿": 5,
    "ppt": 5,
    "FreeSurfer": 6,
    "FastSurfer": 6,
    "脑区分割": 6,
    "DataLoader": 7,
    "DDP": 7,
    "WandB": 7,
}

GRAPH_HTML = r'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>3D Knowledge Graph</title>
  <style>
    *{margin:0;padding:0;box-sizing:border-box}
    body{background:#0a0a0f;color:#d8d0ea;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;overflow:hidden;height:100vh}
    #graph-container{position:fixed;inset:0;width:100vw;height:100vh}
    #info{position:fixed;top:20px;left:20px;z-index:10;pointer-events:none}
    #info h1{font-size:20px;font-weight:700;color:#f1ecff;text-shadow:0 0 20px rgba(100,80,200,.55)}
    #info p{font-size:13px;color:#a99cc8;margin-top:5px}
    #tooltip{position:fixed;z-index:30;background:rgba(15,15,30,.94);border:1px solid rgba(120,100,220,.45);border-radius:8px;padding:10px 14px;font-size:13px;max-width:320px;pointer-events:none;opacity:0;transition:opacity .15s;box-shadow:0 4px 20px rgba(0,0,0,.6)}
    #tooltip.visible{opacity:1}
    #tooltip .tt-title{color:#f1ecff;font-weight:650;margin-bottom:4px}
    #tooltip .tt-type{display:inline-block;font-size:11px;padding:2px 7px;border-radius:4px;background:rgba(120,100,220,.22);color:#c6b8f0;margin-bottom:5px}
    #tooltip .tt-community{font-size:12px;color:#a496c2}
    #controls{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);z-index:20;display:flex;gap:10px;align-items:center}
    #controls button,#controls a{background:#161225;border:1px solid rgba(150,130,255,.45);color:#eee9ff;padding:9px 16px;border-radius:8px;font-size:14px;line-height:1;cursor:pointer;transition:all .2s;text-decoration:none;box-shadow:0 8px 24px rgba(0,0,0,.38)}
    #controls button:hover,#controls a:hover{background:#241b3e;border-color:rgba(190,170,255,.7)}
    #search-box{background:#100d1b;border:1px solid rgba(150,130,255,.45);color:#eee9ff;padding:9px 13px;border-radius:8px;font-size:14px;width:240px;outline:none;box-shadow:0 8px 24px rgba(0,0,0,.38)}
    #search-box:focus{border-color:rgba(205,188,255,.75)}
    #search-box::placeholder{color:#7f739d}
    #legend{position:fixed;right:16px;top:20px;bottom:20px;width:320px;z-index:15;display:flex;flex-direction:column;gap:5px;background:rgba(10,10,18,.88);border:1px solid rgba(120,100,220,.3);border-radius:12px;padding:12px;overflow:auto;box-shadow:0 16px 42px rgba(0,0,0,.46)}
    .legend-title{position:sticky;top:-12px;background:#0b0a12;color:#f1ecff;font-size:15px;font-weight:700;padding:2px 0 10px;margin-bottom:2px;border-bottom:1px solid rgba(120,100,220,.22)}
    .legend-item{display:flex;align-items:center;gap:8px;padding:7px 8px;border-radius:8px;cursor:pointer;font-size:14px;color:#ded7f0;background:rgba(255,255,255,.025);border:1px solid transparent;min-height:34px}
    .legend-item:hover{background:rgba(100,80,200,.18);border-color:rgba(140,120,240,.25)}
    .legend-item.active{background:rgba(100,80,200,.28);border-color:rgba(165,145,255,.52);color:#fff}
    .legend-dot{width:10px;height:10px;border-radius:50%;flex-shrink:0;box-shadow:0 0 10px currentColor}
    .legend-item span:last-child{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    #loading{position:fixed;inset:0;width:100vw;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;z-index:100;background:#0a0a0f;color:#c0b8d0;transition:opacity .5s}
    #loading.hidden{opacity:0;pointer-events:none}
    .loader{width:32px;height:32px;border:2px solid rgba(100,80,200,.2);border-top-color:#8870d0;border-radius:50%;animation:spin .8s linear infinite;margin-bottom:12px}
    @keyframes spin{to{transform:rotate(360deg)}}
    @media (max-width:900px){#legend{width:260px;right:10px}.legend-item{font-size:12px}#controls{left:12px;right:282px;transform:none;justify-content:flex-start;flex-wrap:wrap}#search-box{width:180px}}
  </style>
</head>
<body>
  <div id="loading"><div class="loader"></div><div>Loading knowledge graph...</div></div>
  <div id="info"><h1>🧠 3D Knowledge Graph</h1><p>知识单元 · 概念节点 · 关系网络</p></div>
  <div id="legend"></div>
  <div id="tooltip"><div class="tt-title"></div><div><span class="tt-type"></span></div><div class="tt-community"></div></div>
  <div id="controls">
    <button id="btn-auto">自动旋转</button>
    <a href="index.html">← 返回首页</a>
    <input id="search-box" type="text" placeholder="搜索节点...">
  </div>
  <div id="graph-container"></div>

  <script src="https://cdn.jsdelivr.net/npm/three@0.128.0/build/three.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/3d-force-graph@1.70.0/dist/3d-force-graph.min.js"></script>
  <script src="graph.js"></script>
</body>
</html>
'''

GRAPH_JS = r'''var COM_LABELS={0:"Diffusion & Signal",1:"Gen Model Training",2:"Medical Image Gen",3:"Dev Tools",4:"Wavelet & Quality",5:"Paper Workflow",6:"Brain Parcellation",7:"Infrastructure",8:"Rectified Flow",9:"Image Post-Proc",10:"Early Diagnosis",11:"Cortical Pipeline",12:"LaTeX & Submission",13:"Deep Learning",14:"Self-Supervised 3D"};
function c(n){var h=((Number(n)||0)*137.508)%360;return "hsl("+h.toFixed(1)+",82%,62%)";}

setTimeout(function(){var d=document.getElementById("loading");if(d&&d.className.indexOf("hidden")<0){d.innerHTML="<div style=color:#f72585>Timeout - <a href=graph.html style=color:#4cc9f0>retry</a></div>"}},12000);
fetch("graph.json").then(function(r){return r.json()}).then(function(raw){
  var gd={nodes:[],links:[]};
  raw.nodes.forEach(function(n){var t=n.type||n.file_type||"concept";gd.nodes.push({id:n.id,name:n.label||n.name||n.id.replace(/_/g," "),group:n.community!=null?n.community:(n.group!=null?n.group:0),val:t==="document"?12:(n.val||3),type:t})});
  (raw.links||[]).forEach(function(l){gd.links.push({source:l.source,target:l.target,value:l.weight||l.value||1})});

  var leg=document.getElementById("legend");
  leg.innerHTML='<div class="legend-title">知识节点</div>';
  var listNodes=gd.nodes.filter(function(n){return n.type==="document"});
  if(!listNodes.length){listNodes=gd.nodes.slice().sort(function(a,b){return (b.val||0)-(a.val||0)}).slice(0,120)}
  listNodes.sort(function(a,b){return a.name.localeCompare(b.name,"zh-Hans-CN")}).forEach(function(n){var d=document.createElement("div");d.className="legend-item";d.setAttribute("data-node",n.id);d.innerHTML='<span class="legend-dot" style="background:'+c(n.group)+'"></span><span>'+n.name+'</span>';leg.appendChild(d)});

  var focusedId=null, focusedGroup=null, nodeById={};
  gd.nodes.forEach(function(n){nodeById[n.id]=n});
  function sid(v){return typeof v==="object"?v.id:v}
  function sameGroup(n){return focusedGroup==null||n.group===focusedGroup}
  function updateLegend(){leg.querySelectorAll(".legend-item").forEach(function(item){var n=nodeById[item.getAttribute("data-node")];item.classList.toggle("active",!!n&&focusedGroup!=null&&n.group===focusedGroup)})}
  function resetFocus(){focusedId=null;focusedGroup=null;updateLegend();graph.nodeColor(function(n){return c(n.group)}).nodeVal("val").linkColor(function(l){var g=(l.source&&l.source.group!=null)?l.source.group:0;return c(g)}).linkOpacity(.55).linkWidth(function(l){return Math.max(1,Math.min((l.value||1)*1.5,3))});graph.zoomToFit(500,80)}
  function applyFocus(id,node){if(focusedId===id){resetFocus();return}focusedId=id;focusedGroup=node.group;updateLegend();graph.nodeColor(function(n){return sameGroup(n)?c(n.group):"rgba(70,66,88,.20)"}).nodeVal(function(n){if(focusedGroup==null)return n.val;return sameGroup(n)?(n.type==="document"?24:12):1}).linkColor(function(l){var a=nodeById[sid(l.source)],b=nodeById[sid(l.target)],hit=a&&b&&a.group===focusedGroup&&b.group===focusedGroup;return hit?c(focusedGroup):"rgba(80,76,100,.12)"}).linkOpacity(focusedGroup==null?.55:.68).linkWidth(function(l){var a=nodeById[sid(l.source)],b=nodeById[sid(l.target)],hit=a&&b&&a.group===focusedGroup&&b.group===focusedGroup;return hit?2.8:.28});graph.autoRotate=false;btn.textContent="停止";graph.centerAt(node.x||0,node.y||0,700);graph.zoom(2.6,700)}

  var graph=ForceGraph3D({controlType:"orbit"})(document.getElementById("graph-container"))
    .graphData(gd).nodeId("id")
    .nodeColor(function(n){return c(n.group)}).nodeVal("val").nodeRelSize(5).nodeOpacity(.98)
    .linkColor(function(l){var g=(l.source&&l.source.group!=null)?l.source.group:0;return c(g)})
    .linkOpacity(.55).linkWidth(function(l){return Math.max(1,Math.min((l.value||1)*1.5,3))})
    .backgroundColor("#0a0a0f").showNavInfo(false).enableNodeDrag(false).width(window.innerWidth).height(window.innerHeight)
    .onNodeClick(function(n){applyFocus(n.id,n)})
    .onNodeHover(function(n){
      var t=document.getElementById("tooltip");
      if(n){t.querySelector(".tt-title").textContent=n.name;t.querySelector(".tt-type").textContent=n.type==="document"?"知识单元":"概念节点";t.querySelector(".tt-community").textContent=COM_LABELS[n.group]||"社区 "+n.group;t.classList.add("visible")}else{t.classList.remove("visible")}
    })
    .d3AlphaDecay(.02).d3VelocityDecay(.3);

  graph.autoRotate=true;window.GR=graph;
  var ang=0;setInterval(function(){if(graph.autoRotate){ang+=.003;var c=graph.cameraPosition();var r=Math.sqrt(c.x*c.x+c.z*c.z);graph.cameraPosition({x:r*Math.sin(ang),y:c.y,z:r*Math.cos(ang)},{x:0,y:0,z:0})}},20);

  var rt,ce=document.getElementById("graph-container");
  ce.addEventListener("mousedown",function(){graph.autoRotate=false;btn.textContent="停止";clearTimeout(rt)});
  ce.addEventListener("mouseup",function(){rt=setTimeout(function(){graph.autoRotate=true;btn.textContent="自动旋转"},3000)});
  ce.addEventListener("wheel",function(){graph.autoRotate=false;btn.textContent="停止";clearTimeout(rt);rt=setTimeout(function(){graph.autoRotate=true;btn.textContent="自动旋转"},3000)});
  ce.addEventListener("mousemove",function(e){var t=document.getElementById("tooltip");t.style.left=(e.clientX+16)+"px";t.style.top=(e.clientY+16)+"px"});

  var btn=document.getElementById("btn-auto");
  btn.onclick=function(){graph.autoRotate=!graph.autoRotate;this.textContent=graph.autoRotate?"自动旋转":"停止"};

  leg.querySelectorAll(".legend-item").forEach(function(item){item.onclick=function(){var id=this.getAttribute("data-node");var n=gd.nodes.find(function(x){return x.id===id});if(n)applyFocus(id,n)}});

  document.getElementById("search-box").oninput=function(){
    var q=this.value;if(!q){resetFocus();return}
    var ql=q.toLowerCase(),match={};gd.nodes.forEach(function(n){if(n.name.toLowerCase().indexOf(ql)>=0)match[n.id]=true});
    graph.nodeColor(function(n){return match[n.id]?c(n.group):"rgba(60,50,80,.3)"}).nodeVal(function(n){return match[n.id]?(n.type==="document"?18:6):1});
    for(var i=0;i<gd.nodes.length;i++){var f=gd.nodes[i];if(match[f.id]){graph.centerAt(f.x||0,f.y||0,600);graph.zoom(2.5,600);break}}
  };

  document.getElementById("loading").classList.add("hidden");
  graph.cameraPosition({x:0,y:0,z:520},{x:0,y:0,z:0},0);
  setTimeout(function(){graph.zoomToFit(600,80)},500);
  setTimeout(function(){graph.zoomToFit(600,80)},1800);
  setTimeout(function(){graph.zoomToFit(600,80)},3500);
  graph.onEngineStop(function(){graph.zoomToFit(600,80)});
  window.addEventListener("resize",function(){setTimeout(function(){graph.width(window.innerWidth).height(window.innerHeight);graph.zoomToFit(400,80)},100)});
}).catch(function(err){
  var el=document.getElementById("loading");
  if(el){el.innerHTML="<div style='color:#f72585;font-size:14px;padding:20px;text-align:left;max-width:500px'><b>Graph Error</b><br>"+err.message+"<br><br><i>Check console (F12) for details</i><br><br><a href='graph.html' style='color:#4cc9f0'>Retry</a> | <a href='index.html' style='color:#4cc9f0'>Back</a></div>";}
  console.error("Graph error:",err);
});
'''


def group_for(tags: list[str]) -> int:
    joined = " ".join(tags)
    for key, group in DOMAIN_GROUPS.items():
        if key in joined:
            return group
    return 20 + (sum(ord(ch) for ch in joined) % 40)


def safe_summary(units_dir: Path, slug: str) -> str:
    path = units_dir / f"{slug}.md"
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    match = re.search(r"## 概要\s+(.+?)(?:\n## |\Z)", text, re.S)
    if not match:
        return ""
    return " ".join(match.group(1).strip().split())[:220]


def load_index(wiki_dir: Path, units_dir: Path) -> list[dict]:
    index_path = wiki_dir / "wiki-index.json"
    if index_path.exists():
        return json.loads(index_path.read_text(encoding="utf-8"))

    rows = []
    for md_path in sorted(units_dir.glob("*.md")):
        text = md_path.read_text(encoding="utf-8")
        title_match = re.search(r"^#\s+(.+)$", text, re.M)
        tags = sorted(set(re.findall(r"#[\w\u4e00-\u9fff-]+", text)))[:12]
        rows.append({
            "slug": md_path.stem,
            "title": title_match.group(1).strip() if title_match else md_path.stem,
            "tags": tags,
        })
    return rows


def build_graph(backup_dir: Path) -> dict:
    wiki_dir = backup_dir / "wiki"
    units_dir = wiki_dir / "units"
    if not units_dir.exists():
        raise FileNotFoundError(f"wiki units directory not found: {units_dir}")

    index = load_index(wiki_dir, units_dir)
    index_by_slug = {row["slug"]: row for row in index if row.get("slug")}

    nodes: list[dict] = []
    links: list[dict] = []
    seen: set[str] = set()

    def add_node(node: dict) -> None:
        if node["id"] in seen:
            return
        seen.add(node["id"])
        nodes.append(node)

    for row in index:
        slug = row.get("slug")
        if not slug:
            continue
        tags = row.get("tags") or []
        group = group_for(tags)
        title = row.get("title") or slug
        add_node({
            "id": slug,
            "name": title,
            "label": title,
            "type": "document",
            "group": group,
            "community": group,
            "val": 6,
            "tags": tags,
            "summary": safe_summary(units_dir, slug),
        })
        for tag in tags[:8]:
            tag_id = "tag:" + tag.lstrip("#")
            add_node({
                "id": tag_id,
                "name": tag,
                "label": tag,
                "type": "concept",
                "group": group,
                "community": group,
                "val": 2,
            })
            links.append({"source": slug, "target": tag_id, "type": "tag", "value": 0.6})

    for md_path in units_dir.glob("*.md"):
        slug = md_path.stem
        text = md_path.read_text(encoding="utf-8")
        for target in re.findall(r"\[\[([a-z0-9-]+)\]\]", text):
            if target in index_by_slug and target != slug:
                links.append({"source": slug, "target": target, "type": "related", "value": 2})

    by_tag: dict[str, list[str]] = defaultdict(list)
    for row in index:
        slug = row.get("slug")
        if not slug:
            continue
        for tag in (row.get("tags") or [])[:6]:
            by_tag[tag].append(slug)
    for tag, slugs in by_tag.items():
        if len(slugs) < 2 or len(slugs) > 12:
            continue
        for source, target in zip(slugs, slugs[1:]):
            links.append({"source": source, "target": target, "type": "shared-tag", "value": 0.8})

    dedup = []
    keys = set()
    for link in links:
        key = (link["source"], link["target"], link.get("type"))
        if key in keys:
            continue
        keys.add(key)
        dedup.append(link)

    return {
        "directed": False,
        "multigraph": False,
        "graph": {
            "name": "ChatGPT Backup Wiki Knowledge Graph",
            "source": "sanitized wiki units only",
            "units": len(index),
        },
        "nodes": nodes,
        "links": dedup,
    }


def write_graph_site(graph: dict, site_dir: Path) -> None:
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "graph.json").write_text(json.dumps(graph, ensure_ascii=False, indent=2), encoding="utf-8")
    (site_dir / "graph.html").write_text(GRAPH_HTML, encoding="utf-8")
    (site_dir / "graph.js").write_text(GRAPH_JS, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a 3D knowledge graph page from wiki units.")
    parser.add_argument("--backup-dir", type=Path, default=BACKUP_DIR, help="backup root containing wiki/units")
    parser.add_argument("--site-dir", type=Path, default=SITE_DIR, help="Pages site output directory")
    parser.add_argument("--copy-to", type=Path, default=None, help="optional extra directory to copy graph.json into")
    args = parser.parse_args()

    graph = build_graph(args.backup_dir)
    write_graph_site(graph, args.site_dir)
    if args.copy_to:
        args.copy_to.mkdir(parents=True, exist_ok=True)
        shutil.copy2(args.site_dir / "graph.json", args.copy_to / "graph.json")

    doc_count = sum(1 for node in graph["nodes"] if node.get("type") == "document")
    print(f"[OK] Wrote {args.site_dir / 'graph.json'}")
    print(f"[OK] Wrote {args.site_dir / 'graph.html'}")
    print(f"[OK] Wrote {args.site_dir / 'graph.js'}")
    print(f"[OK] Graph nodes={len(graph['nodes'])} documents={doc_count} links={len(graph['links'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
