'use strict';
const assert=require('node:assert/strict'), Reading=require('../paperdesk/static/reader');
const libs={markdownit:require('../paperdesk/static/vendor/markdown-it.umd.min'),katex:require('../paperdesk/static/vendor/katex.min')};
const slug='1234567812345678';
const r=Reading.render({slug,year:'2020',links:{'PDF 全文':'https://arxiv.org/pdf/2005.11401v4'},text:`---
title: hidden
---
# Test
## 方法
> [!abstract] 摘要
> 含 $x_i$ 和 **加粗**

$$
\\sum_{i=1}^N x_i
$$

![架构](../assets/${slug}/fig1-p2-111111111111.png)

![外部](https://example.org/image.png)

<script>alert(1)</script>

| 模型 | EM |
| --- | --- |
| A | 44.5 |
| B | 41.5 |

[本地 PDF](../originals/${slug}.pdf)

原文第 7 页 · 图 3 · [本地 PDF](../originals/${slug}.pdf#page=7)

[其他论文](../originals/0000000000000000.pdf#page=7)`},libs);
assert.equal(r.html.match(/class="local-original"/g).length,2);
assert.deepEqual(r.images,['fig1-p2-111111111111.png']);
for(const value of ['class="callout abstract"','class="equation"','<math ','#page=2','--value:44.5%','href="#part-0"','class="local-original"'])assert.ok(r.html.includes(value),value);
for(const value of ['<script>','https://example.org/image.png','title: hidden'])assert.ok(!r.html.includes(value));
const portable=Reading.portable(r.html,'','x</title><script>alert(1)</script>');
assert.equal(portable.match(/<script>/g).length,1);
assert.ok(!portable.includes('data-op="save"')&&!portable.includes('#local-pdf'));
assert.ok(portable.includes('原文第 7 页 · 图 3'));
new Function(portable.match(/<script>([^]*?)<\/script>/)[1]);
console.log('Reader render & export checks passed');
