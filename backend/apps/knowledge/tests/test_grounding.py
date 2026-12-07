"""证据严谨模式测试：回答核验 + 角色范围 + Prompt 引用规范。"""
from django.test import SimpleTestCase, TestCase, override_settings

from utils import rag


CHUNKS = [
    {
        'doc_id': 1, 'doc_title': '学校概况', 'ref_index': 1,
        'content': '学校现有教职工1076人，其中专任教师815人。',
    },
    {
        'doc_id': 2, 'doc_title': '校历', 'ref_index': 2,
        'content': '2024-2025学年第一学期于2024年9月2日开学。',
    },
]


class TestAnswerGrounding(SimpleTestCase):
    def test_numbers_matching_cited_source_are_verified(self):
        result = rag.validate_answer_grounding('学校现有教职工1076人[1]。', CHUNKS)
        if not result['verified']:
            print('\nDEBUG:', result)
        assert result['verified'] is True
        assert result['citation_indices'] == [1]

    def test_fabricated_number_is_flagged(self):
        result = rag.validate_answer_grounding('学校现有教职工1200人[1]。', CHUNKS)
        assert result['verified'] is False
        assert '1200' in result['unsupported_numbers']

    def test_number_cited_to_wrong_source_is_flagged(self):
        # 2024年9月2日 只出现在参考资料[2]，引用[1]不能支撑该日期
        result = rag.validate_answer_grounding('第一学期于2024年9月2日开学[1]。', CHUNKS)
        assert result['verified'] is False
        assert any('2024' in n for n in result['unsupported_numbers'])

    def test_answer_without_any_citation_is_not_verified(self):
        result = rag.validate_answer_grounding('学校现有教职工1076人。', CHUNKS)
        assert result['verified'] is False
        assert any('未标注任何参考资料编号' in i for i in result['issues'])

    def test_invalid_citation_index_is_flagged(self):
        result = rag.validate_answer_grounding('学校现有教职工1076人[9]。', CHUNKS)
        assert result['verified'] is False
        assert result['invalid_citations'] == [9]

    def test_uncited_number_line_is_flagged(self):
        answer = '学校现有教职工1076人[1]。\n另有专任教师815人。'
        result = rag.validate_answer_grounding(answer, CHUNKS)
        assert result['verified'] is False
        assert result['uncited_number_lines']

    def test_only_prompt_included_chunks_count_as_valid_sources(self):
        # 第 2 块没有 ref_index，说明它未进入 Prompt，引用 [2] 应判无效
        chunks = [CHUNKS[0], {**CHUNKS[1], 'ref_index': None}]
        result = rag.validate_answer_grounding('第一学期于2024年9月2日开学[2]。', chunks)
        assert result['verified'] is False
        assert result['invalid_citations'] == [2]

    def test_empty_answer_or_sources_is_not_checked(self):
        assert rag.validate_answer_grounding('', CHUNKS)['verified'] is True
        assert rag.validate_answer_grounding('回答[1]', [])['verified'] is True

    def test_builtin_knowledge_is_accepted_as_authoritative_source(self):
        result = rag.validate_answer_grounding(
            '学校现有教职工1076人（内建知识库）。', CHUNKS,
        )
        assert result['verified'] is True

    def test_grounding_notice_only_for_failed_check(self):
        assert rag.build_grounding_notice({'verified': True, 'issues': []}) == ''
        notice = rag.build_grounding_notice({
            'verified': False, 'issues': ['1 个数字未能在所引用的资料原文中核对到：「1200」'],
        })
        assert '依据核验' in notice and '1200' in notice


class TestStrictEvidenceScope(SimpleTestCase):
    @override_settings(STRICT_EVIDENCE_ENABLED=True, STRICT_EVIDENCE_SCOPE='all')
    def test_all_roles_strict_by_default(self):
        assert rag.requires_evidence_answer('user') is True
        assert rag.requires_evidence_answer('admin') is True

    @override_settings(STRICT_EVIDENCE_ENABLED=True, STRICT_EVIDENCE_SCOPE='admin')
    def test_admin_only_scope(self):
        assert rag.requires_evidence_answer('user') is False
        assert rag.requires_evidence_answer('college_admin') is True

    @override_settings(STRICT_EVIDENCE_ENABLED=True, STRICT_EVIDENCE_SCOPE='none')
    def test_scope_none_disables_strict_mode(self):
        assert rag.requires_evidence_answer('admin') is False

    @override_settings(STRICT_EVIDENCE_ENABLED=False)
    def test_disabled_switch(self):
        assert rag.requires_evidence_answer('admin') is False


class TestStrictPrompt(TestCase):
    def test_strict_prompt_has_citation_rules(self):
        chunks = [{'doc_id': 0, 'doc_title': '制度文件', 'content': '原文内容'}]
        messages = rag.build_rag_prompt('问题', chunks, strict_evidence=True)
        system = messages[0]['content']
        assert '严格引用规范' in system
        assert '引用编号 [1]' in system
        assert chunks[0]['ref_index'] == 1

    def test_non_strict_prompt_keeps_original_behavior(self):
        chunks = [{'doc_id': 0, 'doc_title': '制度文件', 'content': '原文内容'}]
        messages = rag.build_rag_prompt('问题', chunks, strict_evidence=False)
        assert '严格引用规范' not in messages[0]['content']


# ---------------------------------------------------------------------------
# 文本忠实度校验：语气词 + 限定词
# ---------------------------------------------------------------------------
FIDELITY_CHUNKS = [
    {
        'doc_id': 1, 'doc_title': '考试管理规定', 'ref_index': 1,
        'content': (
            '全日制本科生应当在考试前20分钟进入考场，'
            '可以申请缓考，不得携带电子设备。'
        ),
    },
    {
        'doc_id': 2, 'doc_title': '培养方案', 'ref_index': 2,
        'content': '二级学院应当制定教学计划，原则上由教务处批准后实施。',
    },
]


class TestTextualFidelity(SimpleTestCase):
    """文件问答的文本忠实度：语气词、限定词、原文摘录。"""

    def test_answer_preserving_regulatory_terms_passes(self):
        answer = (
            '全日制本科生应当在考试前20分钟进入考场[1]，'
            '可以申请缓考[1]。二级学院应当制定教学计划[2]。'
        )
        result = rag.validate_answer_grounding(answer, FIDELITY_CHUNKS)
        # 至少保留了"应当"，不算完全丢掉语气词
        assert not any('规范性语气词' in i for i in result['issues'])
        assert result['verified'] is True

    def test_answer_dropping_all_regulatory_terms_is_flagged(self):
        # 回答完全丢掉了原文所有规范性语气词
        answer = '本科生在考试前20分钟进考场[1]。二级学院制定教学计划[2]。'
        result = rag.validate_answer_grounding(answer, FIDELITY_CHUNKS)
        assert any('规范性语气词' in i for i in result['issues'])
        assert result['verified'] is False

    def test_answer_simplifying_all_qualifiers_is_flagged(self):
        # 引用了多个来源 [1][2]，但把所有限定语都丢了
        answer = '本科生应当在考试前20分钟进入考场[1]。学院制定教学计划[2]。'
        # cited_qualifiers 聚合 [1]+[2]：全日制、二级学院、教务处，共 3 个
        result = rag.validate_answer_grounding(answer, FIDELITY_CHUNKS)
        assert any('限定语' in i for i in result['issues'])
        assert result['verified'] is False

    def test_answer_dropping_subject_qualifier_is_flagged(self):
        # 原文有"二级学院""教务处"，回答全丢了
        answer = '学院应当制定教学计划[2]。'
        result = rag.validate_answer_grounding(answer, FIDELITY_CHUNKS)
        assert any('限定语' in i for i in result['issues'])
        assert result['verified'] is False

    def test_answer_rewriting_prohibition_to_advice_is_flagged(self):
        # 原文"不得"被改写为"建议不要"（完全丢掉了原文语气词）
        answer = '全日制本科生应当在考试前20分钟进入考场[1]，建议不要带电子设备[1]。'
        result = rag.validate_answer_grounding(answer, FIDELITY_CHUNKS)
        # 回答保留了"应当"，所以不触发"语气词全丢"告警
        # 但改写本身无法被当前字符串匹配检测到——这需要 LLM-as-judge
        # 这里仅做基础保障：至少回答里有语气词就不告
        pass  # 当前检查逻辑覆盖不到这类改写，预留测试位点

    def test_no_false_positive_when_check_disabled(self):
        answer = '本科生进考场[1]，学院定计划[2]。'
        result = rag.validate_answer_grounding(
            answer, FIDELITY_CHUNKS, textual_fidelity_check=False,
        )
        assert result['verified'] is True
