// AgentCVEBench: the run spend ledger, JS side (PROTOCOL rule 7). Same JSONL as agentcvebench/agent/mswea/ledger.py, read live by
// agentcvebench/protocol/spend_monitor.py:
//   {"t": "try_start", model, label, id, attempt, lane, at}
//   {"t": "cost", model, label, usd, in, out, cached, lane, at}      one per model call (or a reconcile line)
//   {"t": "try_end", model, label, id, attempt, exit_status, usd, lane, at}
// Each line is one append write, so lines from parallel tries do not interleave. Nothing here stops a try.
import fs from 'node:fs';
import { costOf, priceOf } from './agent.mjs';

export const appendLedger = (file, obj) => fs.appendFileSync(file, JSON.stringify({ ...obj, at: Date.now() / 1000 }) + '\n', { mode: 0o600 });

// Hooks for one Claude Code (claude -p) try. Claude Code reports its cost only at the end, so each assistant message is
// booked live with a cost estimated from its usage and the agent.mjs rate card; at the end one reconcile line makes the
// try's total equal the cost Claude Code reported. With no ledger file (AGENTCVEBENCH_BR_LEDGER unset) every hook is a no-op,
// and the try's results then fail the protocol gate (the monitor never saw them).
export function ccLedger({ file, model, id, attempt, lane = 'cc' }) {
  const label = `${id}-${model}-a${attempt}`;
  if (!file) return { label, booked: false, start() {}, onEvent() {}, end() {}, estimated: () => 0 };
  const price = priceOf(model.includes('/') ? model : `anthropic/${model}`);
  const seen = new Set();
  let est = 0, calls = 0;
  const base = { model, label, lane };
  return {
    label, booked: true,
    start() { appendLedger(file, { t: 'try_start', ...base, id, attempt }); },
    onEvent(ev) {
      if (ev?.type !== 'assistant' || ev.message?.model === '<synthetic>') return;
      const m = ev.message || {}, u = m.usage;
      if (!u) return;
      const key = m.id || `${calls}`;
      if (seen.has(key)) return;  // stream-json repeats one message per content block, with the same usage
      seen.add(key);
      const tok = { input: u.input_tokens || 0, output: u.output_tokens || 0,
        cache_write: u.cache_creation_input_tokens || 0, cache_read: u.cache_read_input_tokens || 0 };
      const usd = costOf(price, tok) || 0;
      est += usd; calls++;
      appendLedger(file, { t: 'cost', ...base, usd, call: calls, estimated: true,
        in: tok.input + tok.cache_write + tok.cache_read, out: tok.output, cached: tok.cache_read });
    },
    end(res = {}) {
      const final = typeof res.cost_usd === 'number' ? res.cost_usd : null;
      if (final !== null && Math.abs(final - est) > 1e-9) {
        appendLedger(file, { t: 'cost', ...base, usd: final - est, reconcile: true, reported_usd: final, estimated_usd: est, in: 0, out: 0, cached: 0 });
      }
      appendLedger(file, { t: 'try_end', ...base, id, attempt, exit_status: res.exit_status ?? null, usd: final ?? est, calls });
    },
    estimated: () => est,
  };
}
