import fs from "node:fs/promises";
import { pathToFileURL } from "node:url";
const { Presentation, PresentationFile } = await import(pathToFileURL("C:/Program Files/WindowsApps/OpenAI.CodexPrimaryRuntime.v26-1214-906-0_26.1214.906.0_x64__3k8sg7r9htsxt/dependencies/node/node_modules/@oai/artifact-tool/dist/artifact_tool.mjs").href);

const OUT = "E:/lwy-1/prog/sia-master/.pptx-build";
const DRAFT = `${OUT}/sia-pipelines-draft.pptx`;
const W = 1280;
const H = 720;
const FONT = "Microsoft YaHei";

const C = {
  navy: "#0B1220",
  navy2: "#14213D",
  blue: "#2457A6",
  teal: "#1FA6A0",
  tealLight: "#DDF4F1",
  orange: "#F08A24",
  orangeLight: "#FFF0DE",
  ink: "#152238",
  muted: "#607080",
  line: "#D9E1EA",
  bg: "#F7F9FC",
  white: "#FFFFFF",
  red: "#C94B4B",
  green: "#2C8C64",
};

function addText(slide, text, x, y, w, h, style = {}, name) {
  const shape = slide.shapes.add({
    geometry: "textbox",
    name,
    position: { left: x, top: y, width: w, height: h },
    fill: "none",
    line: { style: "solid", fill: "none", width: 0 },
  });
  shape.text = text;
  shape.text.insets = 0;
  shape.text.style = {
    fontFamily: FONT,
    fontSize: style.fontSize || "17pt",
    color: style.color || C.ink,
    bold: style.bold || false,
    italic: style.italic || false,
    align: style.align || "left",
    verticalAlign: style.verticalAlign || "top",
  };
  return shape;
}

function rect(slide, x, y, w, h, fill, line = "none", radius = 0, name) {
  return slide.shapes.add({
    geometry: radius ? "roundRect" : "rect",
    name,
    position: { left: x, top: y, width: w, height: h },
    fill,
    line: { style: "solid", fill: line, width: line === "none" ? 0 : 1 },
    borderRadius: radius || undefined,
  });
}

function circle(slide, x, y, d, fill, line = "none", name) {
  return slide.shapes.add({
    geometry: "ellipse",
    name,
    position: { left: x, top: y, width: d, height: d },
    fill,
    line: { style: "solid", fill: line, width: line === "none" ? 0 : 1 },
  });
}

function line(slide, x1, y1, x2, y2, color, width = 2) {
  return slide.shapes.add({
    geometry: "line",
    position: { left: x1, top: y1, width: x2 - x1, height: y2 - y1 },
    fill: "none",
    line: { style: "solid", fill: color, width },
  });
}

function arrow(slide, x, y, w, h, fill) {
  return slide.shapes.add({
    geometry: "rightArrow",
    position: { left: x, top: y, width: w, height: h },
    fill,
    line: { style: "solid", fill, width: 0 },
  });
}

function title(slide, kicker, heading, subtitle, accent = C.blue, dark = false) {
  addText(slide, kicker.toUpperCase(), 64, 42, 500, 22, { fontSize: "11pt", color: dark ? "#AFC3E1" : accent, bold: true });
  addText(slide, heading, 64, 72, 1110, 58, { fontSize: "28pt", color: dark ? C.white : C.navy2, bold: true }, "Title");
  if (subtitle) addText(slide, subtitle, 64, 136, 1120, 42, { fontSize: "15pt", color: dark ? "#CBD6E7" : C.muted }, "Subtitle");
  line(slide, 64, 192, 1216, 192, dark ? "#33435F" : C.line, 1);
}

function footer(slide, text = "SIA · Pipeline Design · 2026-12-17") {
  line(slide, 64, 680, 1216, 680, C.line, 1);
  addText(slide, text, 64, 690, 800, 18, { fontSize: "9pt", color: C.muted });
}

function node(slide, x, y, w, h, label, sub, fill, textColor = C.ink) {
  rect(slide, x, y, w, h, fill, fill, 12);
  addText(slide, label, x + 16, y + 15, w - 32, 26, { fontSize: "16pt", color: textColor, bold: true });
  if (sub) addText(slide, sub, x + 16, y + 48, w - 32, h - 56, { fontSize: "11pt", color: textColor === C.white ? "#D9E6F5" : C.muted });
}

function bullet(slide, x, y, color, head, body, width = 500) {
  circle(slide, x, y + 4, 12, color);
  addText(slide, head, x + 24, y, width, 24, { fontSize: "15pt", bold: true, color: C.ink });
  addText(slide, body, x + 24, y + 28, width, 42, { fontSize: "12pt", color: C.muted });
}

function addSource(slide, source) {
  addText(slide, `来源：${source}`, 64, 660, 1100, 16, { fontSize: "8.5pt", color: "#758396", italic: true });
}

function makeDeck() {
  const p = Presentation.create({ slideSize: { width: W, height: H } });

  // 1 Cover
  {
    const s = p.slides.add();
    s.background.fill = C.navy;
    // Abstract two-lane system diagram
    for (let i = 0; i < 9; i++) {
      const x = 730 + i * 48;
      line(s, x, 90 + (i % 3) * 90, x + 80, 170 + ((i + 1) % 3) * 90, i % 2 ? C.teal : C.orange, 2);
      circle(s, x - 8, 82 + (i % 3) * 90, 16, i % 2 ? C.teal : C.orange);
    }
    rect(s, 748, 330, 360, 146, "#172842", "#2B4267", 18);
    addText(s, "SIA", 782, 352, 96, 62, { fontSize: "38pt", color: C.white, bold: true });
    addText(s, "研究工作流内核", 782, 410, 240, 28, { fontSize: "16pt", color: "#BFD0E8" });
    addText(s, "自主实验  ×  论文阅读", 64, 110, 610, 80, { fontSize: "32pt", color: C.white, bold: true });
    addText(s, "从论文证据到实验验证的两条 Pipeline", 64, 208, 600, 44, { fontSize: "20pt", color: "#BFD0E8" });
    addText(s, "可持续运行 · 可审查 · 可追溯", 64, 284, 560, 34, { fontSize: "15pt", color: C.teal, bold: true });
    addText(s, "汇报稿", 64, 620, 200, 28, { fontSize: "13pt", color: "#AFC3E1" });
    addText(s, "2026-12-17", 64, 648, 200, 22, { fontSize: "11pt", color: "#8294B0", italic: true });
  }

  // 2 Why
  {
    const s = p.slides.add(); s.background.fill = C.bg;
    title(s, "01 / Why", "研究任务需要两条稳定的产线", "SIA 把探索性交给智能体，把不可逾越的边界交给内核", C.blue);
    bullet(s, 80, 244, C.orange, "任务链条长", "研究目标、材料、环境、运行、分析和交付彼此依赖，人工推进容易中断", 430);
    bullet(s, 80, 344, C.teal, "智能体需要边界", "执行能力很强，但资源、权限、费用和质量控制不能只靠提示词", 430);
    bullet(s, 80, 444, C.blue, "结论必须可回溯", "关键数字和判断需要回到原始论文、原始数据和独立审查记录", 430);
    rect(s, 650, 240, 510, 280, C.white, C.line, 16);
    addText(s, "SIA 的统一原则", 690, 270, 390, 30, { fontSize: "18pt", color: C.navy2, bold: true });
    addText(s, "智能体负责探索与执行", 690, 340, 390, 36, { fontSize: "21pt", color: C.orange, bold: true });
    line(s, 690, 392, 1100, 392, C.line, 2);
    addText(s, "内核负责边界、审查、记录与交付", 690, 420, 420, 58, { fontSize: "20pt", color: C.teal, bold: true });
    footer(s); addSource(s, "docs/experiment-pipeline.md；docs/paper-pipeline.md；ADR-0007");
  }

  // 3 Overview
  {
    const s = p.slides.add(); s.background.fill = C.white;
    title(s, "02 / Overview", "两条 Pipeline 共用一套治理底座", "领域流程不同，运行原则相同", C.blue);
    // two lanes
    rect(s, 74, 232, 1132, 126, C.orangeLight, "#F2C187", 14);
    rect(s, 74, 392, 1132, 126, C.tealLight, "#A8DDD6", 14);
    addText(s, "自主实验 Pipeline", 100, 248, 210, 28, { fontSize: "17pt", color: C.orange, bold: true });
    addText(s, "论文阅读 Pipeline", 100, 408, 210, 28, { fontSize: "17pt", color: C.teal, bold: true });
    const ex = ["研究目标", "实验设计", "正式测量", "分析审查", "证据交付"];
    const pa = ["主题检索", "获取全文", "精读取证", "独立审查", "知识发布"];
    for (let i = 0; i < 5; i++) {
      const x = 330 + i * 166;
      rect(s, x, 286, 132, 48, C.white, "#F2C187", 10);
      addText(s, ex[i], x, 300, 132, 22, { fontSize: "12pt", color: C.ink, bold: true, align: "center" });
      if (i < 4) arrow(s, x + 138, 301, 22, 18, C.orange);
      rect(s, x, 446, 132, 48, C.white, "#A8DDD6", 10);
      addText(s, pa[i], x, 460, 132, 22, { fontSize: "12pt", color: C.ink, bold: true, align: "center" });
      if (i < 4) arrow(s, x + 138, 461, 22, 18, C.teal);
    }
    rect(s, 74, 560, 1132, 54, C.navy2, C.navy2, 12);
    addText(s, "共享治理", 100, 576, 110, 22, { fontSize: "14pt", color: C.white, bold: true });
    addText(s, "沙箱  ·  资源与费用  ·  提问与叫停  ·  独立审查  ·  全程记录", 250, 576, 860, 22, { fontSize: "14pt", color: "#D7E4F4" });
    footer(s); addSource(s, "docs/experiment-pipeline.md；docs/paper-pipeline.md；sia/workflow.py");
  }

  // 4 Experiment intro
  {
    const s = p.slides.add(); s.background.fill = C.bg;
    title(s, "03 / Experiment", "自主实验 Pipeline 把研究目标变成可验证结果", "动手方设计和执行，独立把关方核验，内核守住验收底线", C.orange);
    rect(s, 72, 236, 350, 258, C.navy2, C.navy2, 16);
    addText(s, "输入", 104, 266, 100, 24, { fontSize: "14pt", color: "#AFC3E1", bold: true });
    addText(s, "研究目标", 104, 314, 250, 36, { fontSize: "23pt", color: C.white, bold: true });
    addText(s, "资源范围", 104, 366, 250, 32, { fontSize: "18pt", color: "#D0DCEC" });
    addText(s, "验收要求", 104, 412, 250, 32, { fontSize: "18pt", color: "#D0DCEC" });
    arrow(s, 448, 336, 88, 40, C.orange);
    rect(s, 574, 236, 634, 258, C.white, C.line, 16);
    addText(s, "角色分工", 610, 266, 180, 24, { fontSize: "14pt", color: C.orange, bold: true });
    bullet(s, 610, 314, C.orange, "动手方", "设计实验、实现、运行、分析", 500);
    bullet(s, 610, 382, C.teal, "独立把关方", "审查设计、实现、数据和结论", 500);
    bullet(s, 610, 450, C.blue, "内核", "资源、权限、验收、交付和审计", 500);
    footer(s); addSource(s, "docs/experiment-pipeline.md；kernel/experiments.py");
  }

  // 5 Experiment stages
  {
    const s = p.slides.add(); s.background.fill = C.white;
    title(s, "04 / Experiment", "自主实验 Pipeline 由七个阶段组成", "每个阶段都有可恢复现场和明确的进入条件", C.orange);
    const stages = [
      ["1", "研究计划", "问题、假设、指标、控制变量", C.orange],
      ["2", "环境检查", "节点、容器、磁盘、内存", C.orange],
      ["3", "校准 / Smoke", "验证运行时和实验矩阵", C.orange],
      ["4", "正式测量", "保留失败与完整原始记录", C.orange],
      ["5", "统计分析", "从原始数据重算结果", C.orange],
      ["6", "独立审查", "设计、实现、结论三重核验", C.orange],
      ["7", "证据交付", "报告、收据、manifest", C.orange],
    ];
    for (let i = 0; i < stages.length; i++) {
      const x = 70 + i * 165;
      circle(s, x + 48, 236, 54, C.orange);
      addText(s, stages[i][0], x + 48, 249, 54, 26, { fontSize: "18pt", color: C.white, bold: true, align: "center" });
      if (i < stages.length - 1) line(s, x + 102, 263, x + 164, 263, "#F2C187", 3);
      addText(s, stages[i][1], x, 318, 150, 28, { fontSize: "14pt", color: C.ink, bold: true, align: "center" });
      addText(s, stages[i][2], x, 354, 150, 62, { fontSize: "11pt", color: C.muted, align: "center" });
    }
    rect(s, 86, 470, 1110, 110, C.orangeLight, "#F2C187", 14);
    addText(s, "关键机制", 112, 496, 120, 24, { fontSize: "14pt", color: C.orange, bold: true });
    addText(s, "计划冻结 → 生成固定命令 → 宿主执行 → 原始记录重算 → 独立审查 → 原子发布", 260, 494, 880, 30, { fontSize: "17pt", color: C.ink, bold: true });
    addText(s, "失败、超时、中断和资源不足都保留现场，支持 resume 或补测", 260, 532, 850, 22, { fontSize: "12pt", color: C.muted });
    footer(s); addSource(s, "docs/experiment-pipeline.md");
  }

  // 6 Experiment controls
  {
    const s = p.slides.add(); s.background.fill = C.bg;
    title(s, "05 / Experiment", "实验 Pipeline 的可信度来自四个控制点", "这些控制点把研究过程从“能跑”提升到“能验收”", C.orange);
    const cards = [
      ["计划冻结", "缺少必选阶段或依赖成环时，计划直接拒绝", C.orange],
      ["运行隔离", "智能体不拿宿主凭据，宿主只执行经过审查的快照", C.blue],
      ["预算治理", "请求前预留，响应后按真实 usage 结算", C.teal],
      ["结果不可伪造", "退出码、passed 状态或报告文件都不足以单独通过", C.green],
    ];
    for (let i = 0; i < cards.length; i++) {
      const x = 80 + (i % 2) * 560;
      const y = 238 + Math.floor(i / 2) * 180;
      rect(s, x, y, 500, 140, C.white, C.line, 14);
      rect(s, x, y, 10, 140, cards[i][2], cards[i][2], 5);
      addText(s, cards[i][0], x + 34, y + 26, 400, 28, { fontSize: "18pt", color: C.navy2, bold: true });
      addText(s, cards[i][1], x + 34, y + 68, 420, 48, { fontSize: "13pt", color: C.muted });
    }
    footer(s); addSource(s, "docs/experiment-pipeline.md；ADR-0012");
  }

  // 7 Experiment output
  {
    const s = p.slides.add(); s.background.fill = C.white;
    title(s, "06 / Experiment", "实验 Pipeline 的终点是完整证据包", "正式报告由程序从原始记录重算，交付包绑定全部文件的 SHA-256", C.orange);
    rect(s, 72, 230, 520, 340, C.navy2, C.navy2, 16);
    addText(s, "当前案例", 106, 264, 160, 24, { fontSize: "14pt", color: "#AFC3E1", bold: true });
    addText(s, "180", 106, 308, 160, 54, { fontSize: "34pt", color: C.orange, bold: true });
    addText(s, "能力组正式测量", 264, 328, 250, 28, { fontSize: "16pt", color: C.white, bold: true });
    addText(s, "120", 106, 390, 160, 54, { fontSize: "34pt", color: C.teal, bold: true });
    addText(s, "暂停组正式测量", 264, 410, 250, 28, { fontSize: "16pt", color: C.white, bold: true });
    addText(s, "40 个有效配对  ·  135 项原始测试无失败或跳过", 106, 488, 420, 44, { fontSize: "13pt", color: "#D0DCEC" });
    rect(s, 642, 230, 560, 340, C.bg, C.line, 16);
    addText(s, "交付包", 676, 264, 160, 24, { fontSize: "14pt", color: C.orange, bold: true });
    const files = ["REPORT.md", "facts.json", "review.json", "experiment-plan.json", "原始收据与历史批次", "manifest.json"];
    files.forEach((f, i) => {
      circle(s, 680, 314 + i * 38, 10, i === files.length - 1 ? C.teal : C.orange);
      addText(s, f, 704, 306 + i * 38, 400, 24, { fontSize: "14pt", color: C.ink, bold: i === files.length - 1 });
    });
    footer(s); addSource(s, "README.md；docs/experiment-pipeline.md");
  }

  // 8 Paper intro
  {
    const s = p.slides.add(); s.background.fill = C.bg;
    title(s, "07 / Paper", "论文阅读 Pipeline 把资料变成带证据的知识", "从检索和全文获取，到逐篇精读、独立审查和持续积累", C.teal);
    rect(s, 72, 236, 350, 258, C.teal, C.teal, 16);
    addText(s, "输入", 104, 266, 100, 24, { fontSize: "14pt", color: "#D8F7F2", bold: true });
    addText(s, "主题检索", 104, 314, 250, 36, { fontSize: "23pt", color: C.white, bold: true });
    addText(s, "PDF / DOI / arXiv", 104, 366, 250, 32, { fontSize: "18pt", color: "#E1FAF7" });
    addText(s, "Zotero collection", 104, 412, 250, 32, { fontSize: "18pt", color: "#E1FAF7" });
    arrow(s, 448, 336, 88, 40, C.teal);
    rect(s, 574, 236, 634, 258, C.white, C.line, 16);
    addText(s, "阅读成果", 610, 266, 180, 24, { fontSize: "14pt", color: C.teal, bold: true });
    bullet(s, 610, 314, C.teal, "可追溯笔记", "方法、公式、实验、局限和研究启发", 500);
    bullet(s, 610, 382, C.orange, "证据记录", "每条关键结论绑定页码和原文短句", 500);
    bullet(s, 610, 450, C.blue, "主题问答", "基于多篇笔记和全文继续比较与提问", 500);
    footer(s); addSource(s, "docs/paper-pipeline.md；kernel/paper_template.md");
  }

  // 9 Paper stages
  {
    const s = p.slides.add(); s.background.fill = C.white;
    title(s, "08 / Paper", "论文阅读 Pipeline 由六个阶段组成", "阅读过程保留原文、证据和审查副本，发布后可继续复用", C.teal);
    const stages = [
      ["1", "收集查重", "arXiv、DOI、PDF 校验", C.teal],
      ["2", "获取全文", "PDF 下载与 Zotero 入库", C.teal],
      ["3", "PDF 解析", "pdftotext + 页码化", C.teal],
      ["4", "逐篇精读", "方法、实验、附录与局限", C.teal],
      ["5", "独立审查", "核对数字与结论边界", C.teal],
      ["6", "知识发布", "Obsidian 笔记与跨论文问答", C.teal],
    ];
    for (let i = 0; i < stages.length; i++) {
      const x = 100 + i * 183;
      circle(s, x + 54, 242, 54, C.teal);
      addText(s, stages[i][0], x + 54, 255, 54, 26, { fontSize: "18pt", color: C.white, bold: true, align: "center" });
      if (i < stages.length - 1) line(s, x + 108, 269, x + 182, 269, "#A8DDD6", 3);
      addText(s, stages[i][1], x, 324, 162, 30, { fontSize: "14pt", color: C.ink, bold: true, align: "center" });
      addText(s, stages[i][2], x, 362, 162, 56, { fontSize: "11pt", color: C.muted, align: "center" });
    }
    rect(s, 92, 474, 1096, 108, C.tealLight, "#A8DDD6", 14);
    addText(s, "阅读原则", 120, 500, 110, 24, { fontSize: "14pt", color: C.teal, bold: true });
    addText(s, "不把摘要改写成精读；关键结论附页码；无法核实的数字不写", 278, 500, 830, 30, { fontSize: "17pt", color: C.ink, bold: true });
    addText(s, "发布失败时复用已核验现场，不重复阅读", 278, 538, 650, 22, { fontSize: "12pt", color: C.muted });
    footer(s); addSource(s, "docs/paper-pipeline.md；kernel/paper_template.md");
  }

  // 10 Paper evidence chain
  {
    const s = p.slides.add(); s.background.fill = C.bg;
    title(s, "09 / Paper", "论文阅读的核心是把结论钉回原文", "原文定位通过不等于语义准确，独立审查仍是发布闸门", C.teal);
    const labels = [
      ["PDF 原文", C.navy2], ["带页码全文", C.blue], ["evidence.json", C.orange], ["独立审查", C.teal], ["Obsidian 笔记", C.green],
    ];
    for (let i = 0; i < labels.length; i++) {
      const x = 78 + i * 226;
      rect(s, x, 270, 178, 74, labels[i][1], labels[i][1], 14);
      addText(s, labels[i][0], x, 294, 178, 28, { fontSize: "16pt", color: C.white, bold: true, align: "center" });
      if (i < labels.length - 1) arrow(s, x + 186, 296, 30, 20, C.teal);
    }
    rect(s, 86, 406, 1110, 154, C.white, C.line, 14);
    addText(s, "每篇笔记至少回答", 116, 432, 220, 24, { fontSize: "15pt", color: C.teal, bold: true });
    const qs = ["做了什么", "为什么有效", "实验如何设置", "结论边界在哪里"];
    qs.forEach((q, i) => {
      circle(s, 120 + i * 255, 484, 12, i % 2 ? C.orange : C.teal);
      addText(s, q, 144 + i * 255, 474, 190, 28, { fontSize: "14pt", color: C.ink, bold: true });
    });
    footer(s); addSource(s, "docs/paper-pipeline.md；kernel/paper_template.md");
  }

  // 11 Comparison
  {
    const s = p.slides.add(); s.background.fill = C.white;
    title(s, "10 / Compare", "两条 Pipeline 产生两类互补证据", "论文阅读建立问题空间，自主实验验证问题空间", C.blue);
    const cols = [74, 342, 774];
    rect(s, cols[0], 230, 1132, 48, C.navy2, C.navy2, 8);
    addText(s, "维度", cols[0] + 18, 243, 200, 22, { fontSize: "13pt", color: C.white, bold: true });
    addText(s, "自主实验 Pipeline", cols[1] + 18, 243, 300, 22, { fontSize: "13pt", color: C.orange, bold: true });
    addText(s, "论文阅读 Pipeline", cols[2] + 18, 243, 300, 22, { fontSize: "13pt", color: C.teal, bold: true });
    const rows = [
      ["主要对象", "代码、环境、实验数据", "PDF、论文证据、研究笔记"],
      ["核心风险", "资源污染、实验失真、结论错误", "引用错误、数字误读、重复阅读"],
      ["关键门控", "环境检查、计划冻结、交付验收", "查重、全文解析、证据核验"],
      ["最终产物", "正式报告和完整证据包", "Obsidian 笔记、主题汇总和问答"],
      ["证据类型", "验证性证据", "知识性证据"],
    ];
    rows.forEach((r, i) => {
      const y = 278 + i * 66;
      rect(s, cols[0], y, 1132, 66, i % 2 ? C.bg : C.white, C.line, 0);
      addText(s, r[0], cols[0] + 18, y + 20, 220, 24, { fontSize: "13pt", color: C.navy2, bold: true });
      addText(s, r[1], cols[1] + 18, y + 16, 370, 36, { fontSize: "12pt", color: C.muted });
      addText(s, r[2], cols[2] + 18, y + 16, 370, 36, { fontSize: "12pt", color: C.muted });
    });
    footer(s); addSource(s, "docs/experiment-pipeline.md；docs/paper-pipeline.md");
  }

  // 12 Closed loop
  {
    const s = p.slides.add(); s.background.fill = C.bg;
    title(s, "11 / Closed loop", "两条 Pipeline 共同形成研究闭环", "知识输入实验，实验结果再反哺知识库", C.blue);
    // loop diagram
    rect(s, 114, 278, 330, 126, C.teal, C.teal, 18);
    addText(s, "论文阅读", 144, 300, 250, 32, { fontSize: "22pt", color: C.white, bold: true });
    addText(s, "方法 · 假设 · 指标 · 局限", 144, 348, 250, 24, { fontSize: "13pt", color: "#E1FAF7" });
    rect(s, 836, 278, 330, 126, C.orange, C.orange, 18);
    addText(s, "自主实验", 866, 300, 250, 32, { fontSize: "22pt", color: C.white, bold: true });
    addText(s, "测量 · 对照 · 分析 · 反证", 866, 348, 250, 24, { fontSize: "13pt", color: "#FFF5E8" });
    arrow(s, 486, 318, 260, 40, C.blue);
    arrow(s, 534, 430, 260, 40, C.blue);
    addText(s, "提取研究问题", 540, 288, 160, 24, { fontSize: "13pt", color: C.blue, bold: true, align: "center" });
    addText(s, "回写结果与后续问题", 540, 476, 210, 24, { fontSize: "13pt", color: C.blue, bold: true, align: "center" });
    rect(s, 414, 540, 450, 54, C.navy2, C.navy2, 12);
    addText(s, "可持续的研究记忆", 414, 556, 450, 24, { fontSize: "16pt", color: C.white, bold: true, align: "center" });
    footer(s); addSource(s, "docs/experiment-pipeline.md；docs/paper-pipeline.md");
  }

  // 13 Strengths and limits
  {
    const s = p.slides.add(); s.background.fill = C.white;
    title(s, "12 / Boundaries", "当前设计的价值与边界都很明确", "适合长任务和证据链工作，也保留了真实部署的限制", C.blue);
    rect(s, 74, 232, 530, 340, C.tealLight, "#A8DDD6", 16);
    addText(s, "设计优势", 108, 266, 180, 28, { fontSize: "19pt", color: C.teal, bold: true });
    bullet(s, 108, 322, C.teal, "可恢复", "暂停、提问、叫停、续做和补测都有持久化状态", 430);
    bullet(s, 108, 404, C.teal, "可审查", "实施方和把关方分离，审查副本不可回写实现区", 430);
    bullet(s, 108, 486, C.teal, "可追溯", "原始材料、原始数据、费用和交付清单都保留", 430);
    rect(s, 676, 232, 530, 340, C.orangeLight, "#F2C187", 16);
    addText(s, "当前边界", 710, 266, 180, 28, { fontSize: "19pt", color: C.orange, bold: true });
    bullet(s, 710, 322, C.orange, "论文侧", "当前主要支持文本型 PDF，不做 OCR", 430);
    bullet(s, 710, 404, C.orange, "检索侧", "自动检索主要接入 arXiv，问答依赖词匹配", 430);
    bullet(s, 710, 486, C.orange, "实验侧", "真实性仍依赖真实部署环境和节点状态", 430);
    footer(s); addSource(s, "docs/paper-pipeline.md；docs/experiment-pipeline.md");
  }

  // 14 Close
  {
    const s = p.slides.add(); s.background.fill = C.navy;
    addText(s, "SIA 的核心不是替研究者做决定", 76, 140, 700, 64, { fontSize: "31pt", color: C.white, bold: true });
    addText(s, "而是把研究过程变成可持续、可审查、可复现的系统", 76, 222, 840, 42, { fontSize: "20pt", color: "#BFD0E8" });
    line(s, 76, 322, 1160, 322, "#33435F", 1);
    const close = [
      ["01", "论文 Pipeline", "把资料变成带证据的知识", C.teal],
      ["02", "实验 Pipeline", "把问题变成可验证的结果", C.orange],
      ["03", "Kernel", "提供统一的安全、资源和审查底座", C.blue],
    ];
    close.forEach((v, i) => {
      const x = 78 + i * 370;
      addText(s, v[0], x, 386, 56, 28, { fontSize: "16pt", color: v[3], bold: true });
      addText(s, v[1], x, 430, 300, 28, { fontSize: "17pt", color: C.white, bold: true });
      addText(s, v[2], x, 470, 300, 44, { fontSize: "13pt", color: "#C7D5E8" });
    });
    addText(s, "谢谢", 76, 620, 120, 30, { fontSize: "16pt", color: C.teal, bold: true });
  }

  return p;
}

async function writeBlob(path, blob) {
  await fs.writeFile(path, new Uint8Array(await blob.arrayBuffer()));
}

async function main() {
  await fs.mkdir(OUT, { recursive: true });
  const presentation = makeDeck();
  for (const [i, slide] of presentation.slides.items.entries()) {
    await writeBlob(`${OUT}/slide-${String(i + 1).padStart(2, "0")}.png`, await presentation.export({ slide, format: "png", scale: 1 }));
  }
  await writeBlob(`${OUT}/montage.webp`, await presentation.export({ format: "webp", montage: true }));
  const pptx = await PresentationFile.exportPptx(presentation);
  await pptx.save(DRAFT);
  console.log(JSON.stringify({ draft: DRAFT, slides: presentation.slides.items.length, out: OUT }));
}

main().catch((err) => { console.error(err); process.exitCode = 1; });

