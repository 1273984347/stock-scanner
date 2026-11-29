/**
 * 宏观门控状态契约（前端侧唯一真源）
 *
 * 状态名与 multiplier 语义来自后端 factors.py::evaluate_macro_gate；
 * tests/test_macro_gate_display_contract.py 用 AST 比对两侧，漂移即判红。
 *
 * 纪律：0 是合法值（BLOCK_NEW_RISK = 禁止开仓），禁止用 `||` 兜底成 1 / 0.7。
 */
const MACRO_GATE = Object.freeze({
  ALLOW_FULL: Object.freeze({ state: 'ALLOW_FULL', label: '通过', tone: 'up', textTone: 'text-up', alertTone: 'tag-up' }),
  ALLOW_REDUCED: Object.freeze({ state: 'ALLOW_REDUCED', label: '减仓', tone: '', textTone: 'text-warn', alertTone: 'tag-warn' }),
  BLOCK_NEW_RISK: Object.freeze({ state: 'BLOCK_NEW_RISK', label: '拦截', tone: 'down', textTone: 'text-down', alertTone: 'tag-down' }),
});

const UNKNOWN_GATE = Object.freeze({
  state: null, label: '未知', tone: '', textTone: 'text-warn', alertTone: 'tag-warn',
});

function macroGateInfo(state) {
  return Object.prototype.hasOwnProperty.call(MACRO_GATE, state) ? MACRO_GATE[state] : UNKNOWN_GATE;
}

/** 把比例值显示为百分比；0 保留为 0%，缺失显示 --。 */
function percentText(value, digits = 0) {
  if (value == null || !Number.isFinite(Number(value))) return '--';
  return (Number(value) * 100).toFixed(digits) + '%';
}

export { MACRO_GATE, macroGateInfo, percentText };
