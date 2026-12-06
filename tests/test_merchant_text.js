const test = require('node:test');
const assert = require('node:assert/strict');
const {merchantProse, merchantRuleText} = require('../frontend/merchant_text.js');

test('owner summary hides internal rule identifiers but keeps the refusal', () => {
  const text = merchantProse('已拒绝该请求：涉及合规禁区（R009），ShopPulse 严禁建议刷单。');
  assert.equal(text, '已拒绝该请求：涉及合规禁区，ShopPulse 严禁建议刷单。');
  assert.doesNotMatch(text, /R009|BLOCKED|BLOCK/);
});

test('owner rule text removes protocol details and preserves the business reason', () => {
  assert.equal(
    merchantRuleText({message: '触发 R007：真实模式下缺少历史广告增量率依据，暂不能直接判定是否赚钱。'}),
    '真实模式下缺少历史广告增量率依据，暂不能直接判定是否赚钱。',
  );
  assert.equal(
    merchantRuleText({message: '触发产能熔断 R003：平均出杯 8.21 分钟 > 6.00 分钟，禁止新增投广。'}),
    '产能熔断：平均出杯 8.21 分钟 > 6.00 分钟，禁止新增投广。',
  );
  assert.equal(
    merchantRuleText({message: '触发合规禁区 R009：严禁建议或执行「删差评」类违规操作。'}),
    '合规禁区：严禁建议或执行「删差评」类违规操作。',
  );
});

test('owner prose hides internal statuses and keeps established money formatting', () => {
  const text = merchantProse('NEEDS_DATA R007：扣优惠后收入少了 ¥-3438.40，日均经营利润 ¥-639.67');
  assert.doesNotMatch(text, /NEEDS_DATA|R007|BLOCKED|CLARIFICATION_NEEDED/);
  assert.match(text, /少了 ¥3438.40/);
  assert.match(text, /−¥639.67/);
});
