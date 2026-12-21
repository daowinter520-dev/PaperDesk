from pathlib import Path
import unittest

from kernel import paper_summary_skill
from paperdesk import report


class PaperSummarySkillTests(unittest.TestCase):
    def test_single_prompt_explains_beginner_friendly_causal_chain(self):
        prompt = paper_summary_skill.single_paper_prompt(
            '# 精读要求\n\n## 方法与关键公式\n解释方法。',
            '测试论文',
        )
        for phrase in ('研究问题与背景', '为什么值得解决', '现有方法与不足',
                       '论文的核心思路', '方法详解', '实验设置与结果', '局限与适用边界'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prompt)
        self.assertIn('不要使用整页 PDF 截图', prompt)
        self.assertIn('页码、表号或图号', prompt)
        self.assertNotIn('由 AI 生成', prompt)

    def test_daily_prompt_has_cross_paper_review_protocol(self):
        prompt = paper_summary_skill.daily_report_prompt(
            '2026-12-21', ['论文甲', '论文乙'], '重点关注可解释性')
        for phrase in ('共同关注的场景', '共同瓶颈', '跨论文对比',
                       '适用边界', '证据强弱', '真实原图'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, prompt)
        self.assertIn('重点关注可解释性', prompt)

    def test_excerpts_preserve_problem_to_evidence_chain(self):
        text = '''# 测试论文

## 一句话理解
这篇论文让不了解该方向的读者知道问题、办法和结果。

## 研究问题与背景
系统需要从长文档中找到与查询相关的证据，但输入很长且预算有限。

## 为什么值得解决
如果找不到关键证据，后续回答会缺少依据。

## 现有方法与不足
稀疏检索速度快但容易漏掉语义相关内容，密集检索更灵活但计算成本更高。

## 论文的核心思路
针对漏检和成本之间的冲突，论文引入分阶段筛选机制，先粗筛再精排。

## 方法与关键公式
先生成候选集合，再用交叉编码器重排，输出证据序列。

## 实验设置与主要结果
在公开测试集上与两种基线比较，表 2 显示该方法在主要指标上更好。

## 局限与适用边界
长文档分布变化时仍需要重新调参。
'''
        lines = dict(report.excerpts(text))
        self.assertIn('研究问题', lines['速读'])
        self.assertIn('现有方法与不足', lines['速读'])
        self.assertIn('分阶段筛选', lines['方法'])
        self.assertIn('表 2', lines['实验'])
        self.assertIn('重新调参', lines['边界'])

    def test_legacy_note_still_has_digest_sections(self):
        text = '''# 旧笔记

## 速读
这是一个面向新手的旧格式摘要，说明论文要解决的任务。

## 方法
方法先编码输入，再输出预测结果。

## 实验
实验在测试集上验证了方法的有效性。

## 局限
只适用于固定领域数据。
'''
        lines = dict(report.excerpts(text))
        self.assertEqual(set(lines), {'速读', '方法', '实验', '边界'})
        self.assertIn('摘要', lines['速读'])
        self.assertIn('编码输入', lines['方法'])

    def test_issue_adds_evidence_preserving_research_map_without_metadata(self):
        cards = [
            {'slug': 'a', 'title': '论文甲', 'lines': [
                ('速读', '研究问题：如何减少漏检。现有方法与不足：成本高。'),
                ('方法', '方法思路：分阶段筛选。'),
                ('实验', '实验结果：表 2 支持主要结论。'),
                ('边界', '局限：需要特定数据分布。'),
            ]},
            {'slug': 'b', 'title': '论文乙', 'lines': [
                ('速读', '研究问题：如何提升稳定性。'),
                ('方法', '方法思路：引入校准模块。'),
                ('实验', '实验结果：消融实验支持该模块。'),
                ('边界', '适用边界：小样本场景证据不足。'),
            ]},
        ]
        row = report.issue('2026-12-21', cards)
        self.assertIn('今日研究地图', row['html'])
        self.assertIn('论文甲', row['html'])
        self.assertIn('分阶段筛选', row['html'])
        self.assertIn('实验结果', row['html'])
        self.assertIn('研究问题', row['html'])
        self.assertIn('适用边界', row['html'])
        self.assertNotIn('由 AI 生成', row['html'])


if __name__ == '__main__':
    unittest.main()
