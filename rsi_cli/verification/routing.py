"""Read one normalized ticket from stdin. Decide a next action, never execute it."""
import hashlib
import json
import sys

VERSION = 'performance/1'
SIDES = {'prefill': 'p', 'decode': 'd'}
# Ordered rules. The first unmet condition stops advancement.
GATES = (
    ('correctness', 'check_correctness', 'development'),
    ('dev_gain', 'test_prof_{}', 'development'),
    ('bench', 'bench_{}', 'verification'),
    ('acc', 'acc_{}', 'verification'),
)


def present(x):
    return isinstance(x, str) and bool(x.strip())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def decision(action, reason, **context):
    return dict(policy=VERSION, action=action, reason=reason, **context)


def route(t):
    if not isinstance(t, dict) or t.get('type') != 'Performance':
        return decision('manual_review', '仅支持性能优化工单')
    required = ('id', 'stage', 'module', 'problem_key', 'baseline')
    missing = [k for k in required if not present(t.get(k))]
    if missing or t['stage'] not in SIDES:
        return decision('clarify', '补齐工单和基线，阶段须为 prefill 或 decode', missing=missing)
    side = SIDES[t['stage']]
    identity = [VERSION] + [t[k] for k in required]
    parent = t.get('parent')
    history = t.get('history')
    if not isinstance(history, dict) or history.get('complete') is not True or not present(history.get('ref')):
        return decision('recall', '需要完整检索快照，不能把查询失败当作无匹配')
    rows = history.get('items')
    if not isinstance(rows, list) or not all(isinstance(r, dict) and present(r.get('id')) for r in rows):
        return decision('recall', '历史检索结果格式错误')
    if parent is not None and (not present(parent) or parent == t['id'] or not any(r['id'] == parent for r in rows)):
        return decision('recall', '缺少有效父工单记录')
    hits = sorted({r['id'] for r in rows if r['id'] != t['id'] and (
        r['id'] == parent or r.get('problem_key') == t['problem_key'] or
        (r.get('stage'), r.get('module')) == (t['stage'], t['module']))})
    if hits:
        key = digest([identity, parent, history['ref'], hits])
        review = t.get('reuse')
        if (not isinstance(review, dict) or review.get('key') != key
                or review.get('decision') not in ('reuse', 'extend', 'distinct')
                or not present(review.get('ref'))):
            return decision('review_reuse', '复核已有实现、失败边界与本次差异', hits=hits, key=key)
    if not present(t.get('candidate')):
        return decision('prepare_candidate', '准备候选，不自动创建工作树')
    if not present(t.get('gate_version')):
        return decision('clarify', '需要固定验收规则版本')
    scope = digest([identity, t['candidate'], t['gate_version']])
    evidence = t.get('evidence', {})
    if not isinstance(evidence, dict):
        return decision('check_evidence', '证据格式错误', scope=scope)
    previous = None
    for gate, action, owner in GATES:
        context = dict(scope=scope, gate=gate, previous=previous)
        if gate not in evidence:
            return decision(action.format(side), '该步骤尚未提供证据', owner=owner, **context)
        item = evidence[gate]
        if (not isinstance(item, dict) or item.get('scope') != scope or not present(item.get('ref'))
                or item.get('previous') != previous or item.get('result') not in ('pass', 'fail')):
            return decision('check_evidence', '证据不完整、结论不确定或不属于本轮', **context)
        if item['result'] == 'fail':
            break
        previous = item['ref']
    key = digest([scope, gate, evidence])
    lesson = t.get('lesson')
    if not isinstance(lesson, dict) or lesson.get('key') != key or not present(lesson.get('ref')):
        return decision('record_lesson', '记录结论、适用边界、失败条件和可复用资产',
                        result=item['result'], key=key, **context)
    if item['result'] == 'fail':
        return decision('return_to_development', '未通过，不推进验收', **context)
    return decision('ready_for_review', '证据齐备，等待独立评审', scope=scope)


if __name__ == '__main__':
    print(json.dumps(route(json.load(sys.stdin)), ensure_ascii=False, indent=2))
