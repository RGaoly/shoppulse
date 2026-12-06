(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.MerchantText = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  function stripInternalMarks(text) {
    return String(text || '')
      .replace(/\s*[（(]\s*R\d{3}\s*[）)]/g, '')
      .replace(/\bR\d{3}\b/gi, '')
      .replace(/\b(?:BLOCKED|BLOCK|UNKNOWN|PASS|WARN|RESTRICT|NEEDS_DATA|CLARIFICATION_NEEDED|BREAK_EVEN_CHECK)\b/g, '')
      .replace(/\b(?:clarification_needed|break_even_check)\b/g, '')
      .replace(/[ \t]+/g, ' ')
      .replace(/\s+([，。；：])/g, '$1')
      .replace(/已触发\s*[，,]\s*/g, '')
      .replace(/触发\s*[：:]\s*/g, '')
      .replace(/^[：:]\s*/, '')
      .replace(/^[·•]\s*/, '')
      .trim();
  }

  function merchantProse(text) {
    return stripInternalMarks(text)
      .replace(/(少了|减少了|下降了|下跌了|下滑了|少)\s*¥-/g, '$1 ¥')
      .replace(/¥-(\d)/g, '−¥$1');
  }

  function merchantRuleText(rule) {
    return stripInternalMarks(rule && rule.message ? rule.message : rule)
      .replace(/^触发\s*/, '');
  }

  return {merchantProse, merchantRuleText};
});
