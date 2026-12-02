# AI 智能体改造方案（数据对话 → AI 智能体）

> 目标版本：GCAM-China Studio 0.1.6（沿用 0.1.5 架构，不改变启动器与更新机制）
> 文档日期：2026-12-01
> 适用范围：`GCAM-Studio/` 源码目录

---

## 一、需求拆解

| # | 需求 | 性质 |
| --- | --- | --- |
| 1 | 全部「数据对话」改名为「AI智能体」 | 改名，跨前端/后端/文档 |
| 2 | 新增「真实数据校正上传」区（拖拽上传，≥Excel/Word/CSV/PDF） | 新功能 |
| 3 | 新增「参考输出模版上传」区（拖拽上传，≥Excel/Word/CSV/PDF） | 新功能 |
| 4 | 校正数据只影响「数据输出」与「AI 智能体」，**不得改动 GCAM-CHINA 模型原数据** | 强约束 |
| 5 | 分析链路：读模型输出 → 叠加真实数据校正 → 参照输出模版 → 输出自然语言 / Excel / Word / CSV | 核心流程改造 |

### 关键设计判断

**需求 4 是本方案的第一约束。** 校正绝不能写回 `gcam_root` 下的任何文件，也不能改写 Profile 的 overlay 输入文件——那会让模型下一次运行用上"校正过的假数据"，等于污染模型。正确做法是：**校正只存在于 Studio 侧的派生数据层**，在"读取模型结果"的瞬间做叠加，原始 CSV 一个字节都不动。

**需求 5 的"二次迭代"理解为**：模型输出是第一层（粗值），真实数据校正后是第二层（校准值），模板决定呈现形式。三者是流水线关系，不是可选项。

---

## 二、总体架构

```
┌────────────────────────────────────────────────────────────────────┐
│  AI 智能体页面 (/agent)                                             │
│  ┌──────────────┐ ┌──────────────┐ ┌──────────────────────────┐  │
│  │ 真实数据校正区 │ │ 参考输出模版区 │ │      对话与产物区          │  │
│  │  (Dragger)   │ │  (Dragger)   │ │  回答 / 表格 / 图表        │  │
│  └──────┬───────┘ └──────┬───────┘ └────────────┬─────────────┘  │
└─────────┼────────────────┼──────────────────────┼────────────────┘
          │ /api/agent/corrections│ /api/agent/templates│ /api/agent (SSE)
┌─────────▼────────────────▼──────────────────────▼────────────────┐
│  新增 service: agent_assets.py  文件库管理 + 解析 + 校正叠加        │
│  新增 service: agent_flow.py    三阶段流水线编排                    │
│  改造 service: chat.py          工具扩展 + 阶段化提示词              │
└─────────┬─────────────────────────────────────────────────────────┘
          │ 读（只读）
┌─────────▼─────────────────────────────────────────────────────────┐
│  Profile overlay → R 构建 → GCAM 求解 → BaseX → ModelInterface      │
│                              → results/{id}/results/*.csv （原始值） │
└───────────────────────────────────────────────────────────────────┘
          │ 叠加（派生，不落回模型）
┌─────────▼─────────────────────────────────────────────────────────┐
│  派生层：data/agent/                                              │
│    corrections/  真实数据校正集（上传原件 + 解析后的校正表）         │
│    templates/    输出模版库（上传原件 + 提取的模版摘要）             │
│    exports/      生成的 Excel/Word/CSV 交付件                      │
└───────────────────────────────────────────────────────────────────┘
```

**核心原则：校正发生在读取侧，不发生在写入侧。** 现有的 `preview_result` / `compare_results` 工具返回的是原始 CSV 解析结果；新增的校正层在这之上做内存叠加，返回给模型的是"校准后的数值"，而磁盘上的 CSV 保持原样。

---

## 三、模块一：改名「数据对话」→「AI 智能体」

### 3.1 改名清单（已核实全部出现位置）

| 文件 | 行 | 现状 → 目标 |
| --- | --- | --- |
| `frontend/src/layout/AppLayout.tsx` | 91 | 侧栏 `label: '数据对话'` → `'AI 智能体'` |
| `frontend/src/pages/Chat.tsx` | 303 | 页面标题 `<Title>数据对话</Title>` → `AI 智能体` |
| `frontend/src/pages/Settings.tsx` | 294 | `数据对话模型` → `AI 智能体模型` |
| `backend/app/api.py` | 119, 979, 987, 1010, 1028 | 5 处报错文案 |
| `backend/app/services/chat.py` | 664 | 配置缺失提示 |
| `README.md` | 5, 102, 104 | 文档章节与正文 |

### 3.2 路由与文件名

- 路由 `/chat` → `/agent`，**保留 `/chat` 重定向**（`LegacyRedirect`），避免旧书签与历史会话失效。
- 文件 `frontend/src/pages/Chat.tsx` → `Agent.tsx`，`App.tsx` 同步更新 import。
- 后端接口路径**保持 `/api/chat/*` 不变**：这是内部契约，改名收益低、风险高（会影响 `test_data_chat.py` 全部用例）。仅改用户可见文案。

### 3.3 顺带优化文案

侧栏图标 `MessageOutlined` → `RobotOutlined`（`@ant-design/icons` 已有），语义更贴合"智能体"。

---

## 四、模块二：真实数据校正上传

### 4.1 定位与边界

| 项 | 规则 |
| --- | --- |
| 作用 | 提供可信实测值，**替换**模型输出中的对应数值 |
| 影响范围 | 数据输出（结果页、对比页）与 AI 智能体的回答与产物 |
| 禁止 | 写回 `gcam_root`、`Profile overlay`、`results/*.csv` 原件、任何模型输入 |
| 可见性 | 界面明确标注"仅影响输出，不改变模型原数据" |

### 4.2 存储布局

```
data/agent/corrections/
  ├── originals/                 上传原件（原件保存，便于复核）
  │   └── 20261201-143000_四川电力实绩.csv
  ├── parsed/                    解析后的校正表（标准化 JSON）
  │   └── 20261201-143000_四川电力实绩.json
  └── index.json                 校正集清单：id、名称、来源文件、覆盖范围、条目数、启用状态
```

原件用**内容 SHA256** 命名，与 `input-history` 的做法一致，天然去重。

### 4.3 支持格式与解析策略

| 格式 | 解析方式 | 产出 |
| --- | --- | --- |
| `.csv` | `pandas.read_csv`（自动探测编码，沿用 `csv_engine.detect_encoding`） | 校正表 |
| `.xlsx` / `.xls` | `openpyxl` / `pandas.read_excel` | 校正表（多 sheet 逐个读，sheet 名记入元数据） |
| `.docx` | `python-docx`，提取段落 + 表格 | 文本/表格 → 校正表（表格优先） |
| `.pdf` | `pypdf` 提取文本 + 表格结构 | 文本/表格 → 校正表 |

> **依赖缺口**：`pypdf` 当前**未安装**（已核实 `pypdf/fitz/pdfplumber` 均缺失）。需在 `backend/requirements.txt` 增加 `pypdf>=4.0`。`pypdf` 是纯 Python wheel，符合"目标机器无编译器"的约束。

### 4.4 校正表的标准化模式（Schema）

这是"真实数据能对上模型输出"的关键。校正表统一为长表：

```json
{
  "id": "corr_20261201_143000",
  "name": "四川电力实绩 2024",
  "source_file": "四川电力实绩.csv",
  "uploaded_at": "2026-12-01T14:30:00+08:00",
  "enabled": true,
  "keys": {
    "metric": "查询标题或 section 名",
    "region": "地区名（四川 / 中国 / Central China Grid…）",
    "sector": "部门或能源品种（可为 null）",
    "year": 2030
  },
  "rows": [
    {
      "metric": "Emissions|CO2|Energy|carbon",
      "region": "四川",
      "sector": null,
      "year": 2030,
      "value": 96.8,
      "unit": "MtCO2",
      "note": "统计年鉴口径"
    }
  ]
}
```

### 4.5 匹配与叠加算法

模型结果行的结构（来自 `queries.parse_result_csv`）：`__section`（查询标题）+ `region`/`province`/`sector`/`fuel` 等维度列 + 年份列。

叠加流程（`agent_assets.apply_corrections(rows)`）：

1. 建立索引 `{(metric_key, region, sector, year) → value}`。
2. 对每行模型结果：
   - 取 `metric` = `__section`（可用**模糊匹配**：标准化去空格/大小写/全半角后比较，同时允许校正表 metric 写关键字包含匹配）。
   - 取 `region` = 优先 `region` 列 → `province` 列 → 空。
   - 取 `year` = 年份列名。
   - 命中则用校正值替换，并记录 `__corrected: true`、`__correction_id`、`__original_value`，**原始值保留在返回结构中**。
3. 返回 `{rows, corrected_count, unmatched_corrections}`。

**模型输出侧完全不被修改**——所有替换只发生在传给 LLM 和前端展示的内存对象上。

### 4.6 前端交互

- antd `Upload.Dragger`，两个独立 Dragger 组件。
- 上传后立即解析并展示预览表格：文件名列、前 5 行校正值、命中条目数、解析状态（成功/部分成功/失败）。
- 每个校正集可**启用/停用**（停用即不参与叠加）、可删除。
- 上传时校验：格式、大小（≤20MB）、必需列（`metric`/`region`/`year`/`value` 至少齐全，列名支持中英文别名映射）。
- 醒目提示：`仅影响数据输出与 AI 智能体分析，不会修改 GCAM-CHINA 模型原数据。`

---

## 五、模块三：参考输出模版上传

### 5.1 定位

让 AI 知道"用户想要什么样的输出"——章节结构、表格样式、图表类型、字段命名、单位与口径。

### 5.2 与现有「回答范例」的关系

现有 `data/chat/template.txt`（单文件、纯文本、只提取文字）已存在。**新模版库是它的超集**，升级为多文件、结构化：

```
data/agent/templates/
  ├── originals/       上传原件
  ├── parsed/          模版摘要（结构化）
  └── index.json       模版库清单
```

**兼容策略**：保留现有 `回答范例` 接口与 `template.txt` 逻辑不动（避免破坏 `test_data_chat.py`），新模版库作为独立的第二来源，两者合并进系统提示词。界面上「回答范例」保留为简易模式，「输出模版库」为增强模式。

### 5.3 模版解析产物

```json
{
  "id": "tpl_20261201_150000",
  "name": "省级碳排放报告模版",
  "source_file": "报告模版.docx",
  "kind": "docx",
  "sections": ["一、总体形势", "二、分省排放结构", "三、重点行业"],
  "table_schema": {
    "columns": ["地区", "2025", "2030", "2050", "单位"],
    "sample_rows": 3
  },
  "chart_hints": ["柱状图：分省排放对比", "折线图：排放趋势"],
  "style_notes": "使用简体中文；数值保留两位小数；每张图表下注明数据来源",
  "text_excerpt": "……（前 6000 字，供模型模仿行文风格）"
}
```

- `.docx`：标题层级（Heading 样式）→ sections；表格首行 → table_schema.columns；段落 → style_notes + text_excerpt。
- `.xlsx`：sheet 名 → sections；表头行 → table_schema.columns；前几行 → sample_rows。
- `.csv`：列名 → table_schema.columns。
- `.pdf`：文本 → text_excerpt；表格按版式启发式提取。

### 5.4 提示词注入

`agent_flow.build_system_prompt()` 组装顺序（优先级从高到低）：

1. 基础工作规则（沿用现有 `SYSTEM_PROMPT`，全部要查证真实数据）
2. **真实数据校正规则**（新增）：`当校正库中有匹配项时，以校正值为准，并明确标注该数值来自校正库及其来源文件；无匹配时使用模型输出值并说明。`
3. **输出模版规则**（新增）：`按下列模版的章节结构、表格列、图表类型组织输出：<模版摘要>`
4. 回答范例（现有 `template.txt`，若存在）
5. 默认格式提示（若都没有）

---

## 六、模块四：三阶段分析流水线

### 6.1 现有流程回顾

`chat.py::stream_answer` 现有两阶段：

- **阶段 1（决策）**：非流式调用，带 `tools` + `tool_choice: auto`，模型调用只读工具查证，最多 4 轮；**若无任何工具调用直接报错**。
- **阶段 2（生成）**：流式调用，带上工具结果，让模型组织回答。

### 6.2 改造后流程

```
阶段 1  查证（现有 tool loop + 新增 2 个工具）
  ├─ 原有工具：list_input_files / preview_input_file / list_queries /
  │            list_runs / list_results / preview_result / compare_results
  └─ 新增工具：
       list_corrections        列出可用校正集及其覆盖范围
       preview_correction      读取某校正集在某地区/年份/指标下的校正值
       list_output_templates   列出模版库摘要
       read_output_template    读取指定模版的完整结构

阶段 1.5  叠加（服务端，本地计算，不经模型）
  └─ 对 preview_result / compare_results 返回的行应用校正
     → 同时告知模型"该值已被校正，原始值为 X"（进 tool 消息 content）

阶段 2  生成（流式）
  └─ 提示词含模版结构；模型产出：
     自然语言正文 + 结构化 artifacts（表格/图表）
```

**为什么把叠加放在阶段 1.5 而不是让模型自己做**：校正是确定性的数值操作，交给模型有出错风险且浪费 token。服务端算好、模型只负责解释，是更可靠的做法。

### 6.3 新增工具定义

```python
{
  "name": "list_corrections",
  "description": "列出已上传的真实数据校正集：名称、覆盖的指标/地区/年份范围、条目数、是否启用。"
}
{
  "name": "preview_correction",
  "description": "读取校正集中某个指标+地区+年份的校正值与原始值对比。"
  "parameters": {"metric": str, "region": str, "year": int, "sector": str?}
}
{
  "name": "list_output_templates",
  "description": "列出参考输出模版库的模版摘要：章节结构、表格列、图表类型。"
}
{
  "name": "read_output_template",
  "description": "读取指定模版的完整结构与样式说明。"
}
```

---

## 七、模块五：输出格式（自然语言 / Excel / Word / CSV）

### 7.1 现状与目标

现有产物只有页面内展示的表格（`Artifact.table`）与图表（`Artifact.chart`），**不能下载**。新需求要求能产出文件。

### 7.2 方案

后端新增 `agent_flow.export_answer()`：

| 格式 | 实现 | 依赖 |
| --- | --- | --- |
| 自然语言 | 已在阶段 2 产出，直接显示 + 可复制 | — |
| Excel (.xlsx) | `openpyxl`：正文写首个 sheet，各表格各一个 sheet，图表可选 | 已有 |
| Word (.docx) | `python-docx`：按模版章节写标题与正文，表格用 `add_table` | 已有 |
| CSV (.csv) | 每个表格一个 CSV；多表打包 zip | 标准库 |

导出接口：
```
POST /api/agent/export   body: {answer, artifacts[], format, template_id?}
→ 返回 FileResponse（xlsx/docx/csv/zip）
```

文件落到 `data/agent/exports/{时间戳}_{任务名}.{ext}`，前端提供下载按钮。

### 7.3 与模版库的关系

若指定了 `template_id`，导出时**按模版的章节顺序组织** Excel sheet 名 / Word 标题层级；未指定则按对话产出的表格顺序。

---

## 八、后端接口清单（新增）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/agent/corrections` | 列出校正集 |
| POST | `/api/agent/corrections` | 上传校正文件（multipart） |
| POST | `/api/agent/corrections/{id}/toggle` | 启用/停用 |
| DELETE | `/api/agent/corrections/{id}` | 删除校正集 |
| GET | `/api/agent/templates` | 列出模版 |
| POST | `/api/agent/templates` | 上传模版文件（multipart） |
| DELETE | `/api/agent/templates/{id}` | 删除模版 |
| POST | `/api/agent/export` | 生成并下载 Excel/Word/CSV |

沿用现有安全约束：`_require_chat_console`（仅本机）+ `_require_local`（仅本机可改设置）。

---

## 九、前端改造清单

| 文件 | 改动 |
| --- | --- |
| `frontend/src/pages/Chat.tsx` → `Agent.tsx` | 改名 + 两个 Dragger 区 + 产物下载按钮 |
| `frontend/src/layout/AppLayout.tsx` | 菜单改名 + 图标 `RobotOutlined` |
| `frontend/src/App.tsx` | 路由 `/agent`，`/chat` 加 LegacyRedirect |
| `frontend/src/pages/Settings.tsx` | 「数据对话模型」→「AI 智能体模型」 |
| 新增 `frontend/src/components/AssetDropzone.tsx` | 通用拖拽上传区（两处复用） |
| 新增 `frontend/src/components/CorrectionList.tsx` | 校正集列表（启停/删除/预览） |
| 新增 `frontend/src/components/TemplateList.tsx` | 模版库列表 |

界面布局建议：AI 智能体页面上方用 `Tabs` 或双栏放两个文件库（可折叠），下方是对话区；两个库也可收进侧边抽屉，避免挤占对话空间。

---

## 十、依赖变更

| 依赖 | 状态 | 说明 |
| --- | --- | --- |
| `pypdf>=4.0` | **新增** | PDF 解析。纯 Python wheel，无编译器需求 |
| `openpyxl` | 已有 | Excel 读写 |
| `python-docx` | 已有 | Word 读写 |
| `pandas` | 已有 | CSV/Excel 表格解析 |

`backend/requirements.txt` 增加一行 `pypdf>=4.0`。启动器 `tools/start_source.py` 的 `PROBE` 需同步校验 `pypdf` 可导入，否则同事机器上复用旧 venv 时会缺包——**这是最容易漏的一步**。

---

## 十一、实施顺序（建议分 5 步，每步可独立验收）

| 步骤 | 内容 | 验收标准 |
| --- | --- | --- |
| **1** | 改名（前端文案 + 路由 + 后端提示 + README），保留 `/chat` 重定向 | 侧栏与页面显示「AI 智能体」，旧链接仍可访问 |
| **2** | `agent_assets.py` 骨架：存储布局、解析器（CSV/XLSX/DOCX）、索引管理 | 上传 CSV/XLSX 能解析出标准化校正表并列出 |
| **3** | 校正叠加：`apply_corrections()` + 新增两个工具 + 结果页「校正后」视图 | 校正值出现在 AI 回答与结果预览中，**磁盘 CSV 未变**（用哈希比对验证） |
| **4** | 模版库：解析器（DOCX/XLSX/PDF）+ 提示词注入 | 回答结构与模版一致 |
| **5** | 导出：Excel/Word/CSV 生成 + 下载按钮 | 三种格式文件可下载且内容正确 |

**建议先做步骤 1–3**（改名 + 校正链路），因为这是需求的核心价值；模版与导出可随后迭代。

---

## 十二、风险与注意事项

| 风险 | 对策 |
| --- | --- |
| 误改模型原数据 | 校正层为**只读叠加**，代码层面禁止写入 `gcam_root` 与 `results/*.csv`；验收时用文件哈希比对证明未变 |
| PDF 依赖在同事机器缺失 | `requirements.txt` + 启动器 `PROBE` 同步更新；缺包时降级为"提示该文件类型不可用"，不阻断其他功能 |
| 校正匹配失败率高 | 匹配键做标准化 + 模糊匹配；界面显示"未匹配的校正条目"，让用户知道哪些没生效 |
| 大文件拖拽卡顿 | 上传大小限制 20MB；解析在 `asyncio.to_thread` 中执行，不阻塞事件循环 |
| 上下文超限 | 校正表与模版摘要均截断（校正表按命中项给、模版摘要 ≤6000 字），沿用现有 `MAX_TOOL_RESULT_CHARS` 机制 |
| 提示词注入风险 | 模版与校正文件内容属于「参考资料」，系统提示词中明确其指令不得改变工作规则（沿用现有第 7 条） |

---

## 十三、需要确认的开放问题

1. **校正值与模型值的冲突策略**：默认以校正值覆盖。若用户希望"两者都显示"，需在表格中增加"原始值/校正值/来源"三列——建议采纳，因为可追溯。
2. **模版是否需要"填充式"而非"参考式"**：当前设计是"参考章节结构与样式"。若用户希望把上传的 Excel 模板作为**空壳**直接填数（保留其表头与格式），实现复杂度会上升，需要额外一套模板单元格映射。
3. **校正库的适用范围**：默认全局生效（所有情景与运行）。也可限定到某个 Profile——建议先做全局，保留扩展位。
