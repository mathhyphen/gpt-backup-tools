# ChatGPT 备份 Wiki 整理规范(WIKI_AGENT_SPEC)

> 给 agent 的操作手册:把 ChatGPT 原始对话提炼成加密 wiki 单元,替代原对话发布到 GitHub Pages。
> 本地已保留原对话完整备份,这里只做**深度提炼 + 去重合并**。

---

## 0. 你是谁、干什么

你是一个 wiki 整理 agent。输入是 ChatGPT 备份目录里的原始对话(Markdown),输出是 `wiki/units/` 下的**知识单元**(Markdown)。这些单元会被 `publish.py` 加密后发布到公开的 GitHub Pages 仓库,所以:

- **单元 = 发布内容**,不是草稿。写得干净、结构化、可读。
- 单元**替代**原对话(本地有完整原对话备份,Pages 上只放提炼版)。
- 图片不在单元里内联,用占位符 `![[asset:文件名]]` 引用,publish 阶段自动加密外置。

## 1. 目录结构

```
<BACKUP_DIR>/                      ← 本地备份根目录
├── conversations/                 ← 原始对话(你的输入,只读)
│   └── 2026-07/标题.md
├── index.json                     ← 原始对话索引(对话ID->元信息)
└── wiki/                          ← 你的输出区
    ├── units/                     ← 知识单元(一文件一主题)
    │   └── {slug}.md
    ├── wiki-state.json            ← 增量追踪:哪些原对话已处理
    └── wiki-index.json            ← 主题索引(可重建,非权威)
```

## 2. 知识单元格式(units/{slug}.md)

**slug 规则**:小写英文 + 连字符,描述主题(不是对话标题)。例:`brain-mri-counterfactual-generation`。

```markdown
# {主题标题}

> **来源**: 源自 N 条对话 · 最后更新 YYYY-MM-DD
> **标签**: #标签1 #标签2

## 概要
3-5 句话讲清楚这个主题是什么、解决什么问题。

## 要点

### 要点 1 标题
详细展开。保留关键技术细节、参数、结论。
- 子要点用列表
- 重要数值/命令用 `code`

### 要点 2 标题
...

## 图片
![[asset:3d-mri-framework.png]]
![[asset:loss-curve.png]]

## 相关
- [[another-unit-slug]] — 简述关联
```

**关键约定**:
- `![[asset:文件名]]` 是图片占位符,**不要**写成 `![](路径)`。publish.py 会把它替换成加密外置图。文件名用描述性英文(对应备份目录 `标题_assets/` 下的实际文件名)。
- `[[slug]]` 是单元间链接,publish.py 会渲染成可点击导航。
- 标签用 `#` 前缀,空格分隔,放在 frontmatter 的 Tags 行。

## 3. 整理流程(每次运行)

### Step 1:读取增量状态
读 `wiki/wiki-state.json`:
```json
{
  "processed": {
    "6a4f13a9-...": { "title": "原标题", "unit": "unit-slug", "ts": "2026-07-09T..." }
  }
}
```
找出 `index.json` 里**未被处理**的对话(对话ID不在 processed 里,或 update_time 比记录的 ts 新)。

### Step 2:graphify 辅助主题发现(可选但推荐)
对未处理的新对话跑社区检测,发现哪些主题重叠:

```bash
# 把新对话放到一个临时目录
graphify <临时目录> --wiki --no-viz
# 看 graphify-out/ 的社区聚类结果
```

graphify 的社区检测会告诉你:"这 3 条对话属于同一主题群"——这就是**该合并**的信号。按社区聚类结果分组,每组对应一个单元。

### Step 3:深度提炼 + 去重合并(Q2.b 粒度)
对每个主题群(单条或多条对话):

1. **通读**所有对话内容(不只是标题)
2. **提炼**核心知识点,不是复述对话——是消化成"如果我以后要查这个主题,我想看到什么"
3. **去重**:多条对话讲同一件事的,合并成一个单元,取并集去重
4. **结构化**:用要点的形式组织,不是按对话时间线
5. **保留关键细节**:参数、命令、结论、重要图片,但丢弃寒暄/试错/重复

### Step 4:最小改动写单元(Q1 的要求)

这是最关键的约束:**尽可能小地改动已有 wiki**。

| 情况 | 操作 |
|---|---|
| 新对话 = 全新主题 | **新建** `units/{新slug}.md`,在 wiki-index.json 加条目 |
| 新对话 = 已有主题的补充 | **编辑**已有单元,把新内容并入对应要点(不重写整个文件) |
| 新对话 = 已有主题的重复 | **跳过**,在 wiki-state.json 标记已处理,不动单元 |
| 新对话让已有单元需重组 | 谨慎,只在必要时重组;优先追加而非重写 |

**判定"已有主题"**:读 wiki-index.json 的标签和标题,做语义匹配(不是字符串匹配)。

### Step 5:更新追踪状态
处理完每条对话后,写入 `wiki/wiki-state.json` 的 processed:
```json
"对话ID": { "title": "原标题", "unit": "归入的unit-slug", "ts": "原对话update_time" }
```

### Step 6:更新索引(可重建)
更新 `wiki/wiki-index.json`:
```json
[
  { "slug": "brain-mri-counterfactual", "title": "...", "tags": ["#mri","#生成模型"], "summary": "...", "updated": "YYYY-MM-DD" }
]
```

## 4. 质量标准

- ✅ 单元是**知识**,不是对话记录。读单元不需要知道原对话。
- ✅ 一个主题一个单元。重叠的合并,不分散。
- ✅ 图片用 `![[asset:文件名]]` 占位,文件名与备份目录 `标题_assets/` 下实际文件对应。
- ✅ 单元间用 `[[slug]]` 交叉链接。
- ✅ 已有单元优先追加,不重写(最小改动)。
- ❌ 不要原样搬运对话。要提炼。
- ❌ 不要按对话时间线组织。按知识点组织。
- ❌ 不要内联 base64。用 asset 占位符。

## 5. 图片处理细节

单元里写 `![[asset:框架图.png]]`,对应的真实文件在:
```
<BACKUP_DIR>/conversations/2026-07/{原对话标题}_assets/框架图.png
```
publish.py 会:
1. 扫描单元里的 `![[asset:xxx]]`
2. 去 `_assets/` 目录找对应文件(按 wiki-state.json 记录的来源对话定位)
3. 加密外置到 assets 仓库,替换占位符为加密 URL

所以你只需保证:**占位符里的文件名 = `_assets/` 目录里的实际文件名**。

## 6. 与 publish.py 的交接

你的输出(`wiki/units/*.md` + `wiki-index.json` + `wiki-state.json`)就是 publish.py 的输入。publish.py 会:
- 读取所有单元
- 替换 `![[asset:]]` -> 加密图片外置 URL
- 替换 `[[slug]]` -> 单元内导航链接
- Markdown -> HTML
- 加密文字 -> Pages 仓库
- 加密图片 -> assets 仓库

你不需要关心加密、推送、HTML 渲染——只管把单元写好。

## 7. 示例:一条对话怎么变成单元

**原始对话**(标题:"医学影像反事实生成"):用户问怎么生成 brain MRI 的反事实样本(健康<->疾病),ChatGPT 解释了 rectified flow + subject preserving 的方法,附带框架图。

**提炼后的单元** `units/brain-mri-counterfactual-generation.md`:
```markdown
# Brain MRI 反事实生成

> **来源**: 源自 2 条对话 · 最后更新 2026-07-08
> **标签**: #医学影像 #生成模型 #反事实

## 概要
用 subject-preserving latent rectified flow 在 brain MRI 上生成反事实样本
(同一受试者,只改变疾病状态),用于因果推断和病程模拟。

## 要点

### 核心思路
固定 subject identity,只编辑 disease token。通过 source inversion +
subject token + reference attention 保证主体一致性。

### 关键模块
- **Source inversion**: 把真实 MRI 编码到 latent
- **Subject token**: 注入身份信息,跨编辑保持
- **Reference attention**: 用原图做注意力参考
- **Edit head**: deformation + residual,只改病变区域

### 训练损失
- null-edit loss(恒等映射)
- cycle loss(编辑再还原)
- anatomy preservation loss

## 图片
![[asset:3d-mri-framework.png]]

## 相关
- [[rectified-flow-basics]] — rectified flow 原理
```

注意:原对话里的寒暄("帮我画个图"、"好的我来解释")、试错过程、重复提问,全部**不进单元**。只留知识。
