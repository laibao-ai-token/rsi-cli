"""Post-candidate verification gate policy. Pure decision, never executes."""
import hashlib
import json

VERSION = 'performance/2'
SIDES = {'prefill': 'p', 'decode': 'd'}
# Ordered gates after a candidate exists. Issue recall belongs to rsi issue.
GATES = (
    ('dev_gain', 'test_prof_{}', 'development'),
    ('bench', 'bench_{}', 'verification'),
    ('acc', 'acc_{}', 'verification'),
)


def present(value):
    return isinstance(value, str) and bool(value.strip())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def decision(action, reason, **context):
    return dict(policy=VERSION, action=action, reason=reason, **context)


def gate(ticket):
    if not isinstance(ticket, dict) or ticket.get('type') != 'Performance':
        return decision('manual_review', '仅支持性能优化工单')
    required = ('id', 'stage', 'module', 'problem_key', 'baseline', 'candidate', 'gate_version')
    missing = [key for key in required if not present(ticket.get(key))]
    if missing or ticket.get('stage') not in SIDES:
        return decision('clarify', '补齐候选、基线、门控版本和阶段（prefill 或 decode）', missing=missing)
    side = SIDES[ticket['stage']]
    scope = digest([VERSION] + [ticket[key] for key in required])
    evidence = ticket.get('evidence', {})
    if not isinstance(evidence, dict):
        return decision('check_evidence', '证据格式错误', scope=scope)
    previous = None
    last_gate = None
    last_item = None
    for name, action, owner in GATES:
        context = dict(scope=scope, gate=name, previous=previous)
        if name not in evidence:
            return decision(action.format(side), '该验证步骤尚未提供证据', owner=owner, **context)
        item = evidence[name]
        if (not isinstance(item, dict) or item.get('scope') != scope or not present(item.get('ref'))
                or item.get('previous') != previous or item.get('result') not in ('pass', 'fail', 'inconclusive')):
            return decision('check_evidence', '证据不完整、结论不确定或不属于本轮', **context)
        last_gate, last_item = name, item
        if item['result'] == 'inconclusive':
            return decision(action.format(side), '证据波动或未触发目标路径，需复测', owner=owner, **context)
        if item['result'] == 'fail':
            break
        previous = item['ref']
    key = digest([scope, last_gate, evidence])
    lesson = ticket.get('lesson')
    if not isinstance(lesson, dict) or lesson.get('key') != key or not present(lesson.get('ref')):
        return decision('record_lesson', '记录结论、适用边界、失败条件和可复用资产',
                        result=last_item['result'], key=key, scope=scope, gate=last_gate, previous=previous)
    if last_item['result'] == 'fail':
        return decision('return_to_development', '未通过，不推进验收',
                        scope=scope, gate=last_gate, previous=previous)
    return decision('ready_for_review', '证据齐备，等待独立评审', scope=scope)
