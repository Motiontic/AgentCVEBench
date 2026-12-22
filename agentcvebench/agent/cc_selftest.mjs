// AgentCVEBench — offline self-test for the Claude Code runner + sandbox MCP server. NO model calls, NO network, NO E2B.
// Run: node agentcvebench/agent/cc_selftest.mjs
//   (A) cc_runner: a stub `claude` emits canned stream-json; assert parsing, cost/turns, env hygiene, limit detection.
//   (B) sandbox_mcp: a stub `e2b` module; drive the real JSON-RPC server over stdio; assert protocol + box-exec shape.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { runClaudeCode } from './cc_runner.mjs';

const HERE = path.dirname(new URL(import.meta.url).pathname);
const HARN = path.resolve(HERE, '../live/harness');
let fails = 0;
const ok = (c, m) => { console.log(`${c ? 'PASS' : 'FAIL'}  ${m}`); if (!c) fails++; };

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'agentcvebench-selftest-'));
const tokenFile = path.join(tmp, 'token'); fs.writeFileSync(tokenFile, 'stub-oauth-token-DO-NOT-LOG\n');
const dump = path.join(tmp, 'dump.json');

// ---- stub claude ----
const stubClaude = path.join(tmp, 'stub-claude.mjs');
fs.writeFileSync(stubClaude, `
import fs from 'node:fs';
const argv = process.argv.slice(2);
fs.writeFileSync(process.env.AGENTCVEBENCH_SELFTEST_DUMP, JSON.stringify({
  argv,
  has_anthropic_key: !!process.env.ANTHROPIC_API_KEY,
  has_oauth: !!process.env.CLAUDE_CODE_OAUTH_TOKEN,
  oauth_equals_token: process.env.CLAUDE_CODE_OAUTH_TOKEN === 'stub-oauth-token-DO-NOT-LOG',
  config_dir: process.env.CLAUDE_CONFIG_DIR, home: process.env.HOME,
  no_claude_code_session: !process.env.CLAUDE_CODE_SESSION_ID,
}));
const limit = process.env.AGENTCVEBENCH_SELFTEST_LIMIT === '1';
const L = (o) => process.stdout.write(JSON.stringify(o) + '\\n');
L({ type: 'system', subtype: 'init', model: 'claude-opus-5-5', session_id: 'sess-123', tools: ['mcp__sandbox__exec'] });
if (limit) {
  // exactly the shape the real 2.1.352 binary emits for a weekly (7-day) usage-limit rejection
  L({ type: 'rate_limit_event', rate_limit_info: { status: 'rejected', resetsAt: 1797678000, rateLimitType: 'seven_day', unifiedWindows: { five_hour: { status: 'allowed' }, seven_day: { status: 'rejected', resetsAt: 1797678000 } } }, session_id: 'sess-123' });
  L({ type: 'assistant', message: { model: '<synthetic>', content: [{ type: 'text', text: "You've hit your weekly limit · resets 4:30pm (Asia/Calcutta)" }] }, error: 'rate_limit', api_error_status: 429, api_error_type: 'rate_limit_error', api_error: 'usage_limit_reached' });
  L({ type: 'result', subtype: 'success', is_error: true, total_cost_usd: 0, num_turns: 1, duration_ms: 674, session_id: 'sess-123', api_error_status: 429, api_error_type: 'rate_limit_error', api_error: 'usage_limit_reached', api_error_params: { rate_limit_info: { resetsAt: 1797678000 }, plan_limit_line: "You've hit your weekly limit · resets 4:30pm (Asia/Calcutta)" }, result: "You've hit your weekly limit · resets 4:30pm (Asia/Calcutta)" });
} else {
  L({ type: 'assistant', message: { content: [{ type: 'text', text: 'looking at the repo' }] } });
  L({ type: 'assistant', message: { content: [{ type: 'tool_use', name: 'mcp__sandbox__exec', input: { command: 'ls' } }] } });
  L({ type: 'result', subtype: 'success', is_error: false, total_cost_usd: 1.23, num_turns: 2, duration_ms: 4567, session_id: 'sess-123', result: 'done, tests pass' });
}
process.exit(0);
`);

// ---- (A) runner ----
// A tiny shell wrapper makes `claudeBin` run `node <stub-claude> <args...>`, so runClaudeCode spawns it like the
// real CLI. The stub dumps its argv + env hygiene and emits canned stream-json.
process.env.AGENTCVEBENCH_SELFTEST_DUMP = dump;
function runStub(limit) {
  process.env.AGENTCVEBENCH_SELFTEST_LIMIT = limit ? '1' : '0';  // childEnv copies process.env (minus ANTHROPIC_/CLAUDE_CODE_)
  const wrap = path.join(tmp, limit ? 'claude-limit' : 'claude-ok');
  fs.writeFileSync(wrap, `#!/bin/sh\nexec "${process.execPath}" "${stubClaude}" "$@"\n`); fs.chmodSync(wrap, 0o755);
  return runClaudeCode({ claudeBin: wrap, tiDir: tmp, sbxId: 'sbx-x', box: 'box-x', e2bKey: 'k',
    task: 'fix it', system: 'be good', model: 'claude-opus-5-5', maxTurns: 150,
    outDir: path.join(tmp, 'out'), label: limit ? 'tLimit' : 'tOk', tokenPath: tokenFile });
}
const r1 = await runStub(false);
ok(r1.exit_status === 'Submitted', `runner: success -> Submitted (got ${r1.exit_status})`);
ok(r1.cost_usd === 1.23, `runner: cost parsed (got ${r1.cost_usd})`);
ok(r1.num_turns === 2, `runner: turns parsed (got ${r1.num_turns})`);
ok(r1.limit_hit === false, `runner: no false limit (got ${r1.limit_hit})`);
ok(r1.model_from_init === 'claude-opus-5-5', `runner: model from init (got ${r1.model_from_init})`);
const d = JSON.parse(fs.readFileSync(dump, 'utf8'));
ok(d.has_anthropic_key === false, `env hygiene: ANTHROPIC_API_KEY stripped (got has=${d.has_anthropic_key})`);
ok(d.has_oauth && d.oauth_equals_token, `env hygiene: OAuth token passed correctly`);
ok(d.no_claude_code_session, `env hygiene: parent CLAUDE_CODE_SESSION_ID stripped`);
ok(d.config_dir && d.config_dir !== process.env.CLAUDE_CONFIG_DIR, `env hygiene: fresh CLAUDE_CONFIG_DIR`);
ok(d.argv.includes('--strict-mcp-config') && d.argv.includes('--no-session-persistence') && d.argv.includes('--max-turns'), `args: strict-mcp/no-persist/max-turns present`);
ok(d.argv.includes('mcp__sandbox__exec') && d.argv.includes('Bash'), `args: allow sandbox tool, disallow Bash`);
const r2 = await runStub(true);
ok(r2.limit_hit === true, `runner: weekly usage-limit detected via structured fields (got ${r2.limit_hit})`);
ok(r2.exit_status === 'UsageLimit', `runner: limit -> exit_status UsageLimit, not Submitted (got ${r2.exit_status})`);
ok(r2.reset_epoch === 1797678000, `runner: reset epoch parsed from resetsAt (got ${r2.reset_epoch})`);
ok((r2.reset_hint || '').includes('4:30'), `runner: reset hint parsed from text (got ${r2.reset_hint})`);
ok(r2.num_turns === 1, `runner: synthetic limit message not counted as a real turn beyond 1 (got ${r2.num_turns})`);

// ---- (A2) account pool (child process: the pool is read from env at module load) ----
{
  const tokA = path.join(tmp, 'tokA'), tokB = path.join(tmp, 'tokB'), stFile = path.join(tmp, 'pool.json');
  fs.writeFileSync(tokA, 'stub-oauth-token-DO-NOT-LOG\n'); fs.writeFileSync(tokB, 'stub-oauth-token-DO-NOT-LOG\n');
  for (const [n, lim] of [['claude-ok', '0'], ['claude-limit', '1']])
    fs.writeFileSync(path.join(tmp, n), `#!/bin/sh\nAGENTCVEBENCH_SELFTEST_LIMIT=${lim} exec "${process.execPath}" "${stubClaude}" "$@"\n`), fs.chmodSync(path.join(tmp, n), 0o755);
  const script = path.join(tmp, 'pooltest.mjs');
  fs.writeFileSync(script, `
import fs from 'node:fs';
const { runClaudeCode, poolStatus } = await import(${JSON.stringify(path.join(HERE, 'cc_runner.mjs'))});
const base = { tiDir: ${JSON.stringify(tmp)}, sbxId: 's', box: 'b', e2bKey: 'k', task: 't', model: 'm', outDir: ${JSON.stringify(path.join(tmp, 'pout'))} };
const out = {};
out.st0 = poolStatus();
const lim = await runClaudeCode({ ...base, claudeBin: ${JSON.stringify(path.join(tmp, 'claude-limit'))}, label: 'pl' });
out.lim_account = lim.account; out.lim_hit = lim.limit_hit;
out.state = JSON.parse(fs.readFileSync(${JSON.stringify(stFile)}, 'utf8'));
// force account 2's pause into the future (the stub's resetsAt is a fixed date)
fs.writeFileSync(${JSON.stringify(stFile)}, JSON.stringify({ '2': { paused_until: Math.round(Date.now() / 1000) + 3600 } }));
const none = await runClaudeCode({ ...base, claudeBin: ${JSON.stringify(path.join(tmp, 'claude-ok'))}, label: 'pn' });
out.none_sub = none.subtype; out.none_hit = none.limit_hit; out.none_next = none.reset_epoch;
fs.writeFileSync(${JSON.stringify(stFile)}, '{}');
process.env.AGENTCVEBENCH_POOL_CAP_AFTER_LIMIT = '8';
const both = await Promise.all([1, 2].map((i) => runClaudeCode({ ...base, claudeBin: ${JSON.stringify(path.join(tmp, 'claude-ok'))}, label: 'pb' + i })));
out.both_accounts = both.map((r) => r.account).sort(); out.both_status = both.map((r) => r.exit_status);
console.log(JSON.stringify(out));
`);
  const future = Math.round(Date.now() / 1000) + 7200;
  const { out: pout, err: perr } = await new Promise((res) => {
    const c = spawn(process.execPath, [script], { env: { ...process.env, AGENTCVEBENCH_OAUTH_POOL: `1=${tokA}@${future},2=${tokB}`, AGENTCVEBENCH_POOL_STATE: stFile } });
    let o = '', e = ''; c.stdout.on('data', (x) => (o += x)); c.stderr.on('data', (x) => (e += x)); c.on('close', () => res({ out: o, err: e }));
  });
  let P = {}; try { P = JSON.parse(pout.trim().split('\n').at(-1)); } catch { console.log(perr.slice(-800)); }
  ok(JSON.stringify(P.st0?.available) === '["2"]', `pool: account 1 held back until its not-before time (avail ${JSON.stringify(P.st0?.available)})`);
  ok(P.lim_account === '2' && P.lim_hit === true, `pool: attempt served by account 2 and limit detected`);
  ok(P.state?.['2']?.paused_until === 1797678000 && !P.state?.['1'], `pool: only the limited account is paused, until its reset`);
  ok(!JSON.stringify(P.state || {}).includes('stub-oauth'), `pool: state file holds no token`);
  ok(P.none_sub === 'no_account_available' && P.none_hit === true && P.none_next > 0, `pool: no account available -> re-queue signal with next reset`);
  ok(JSON.stringify(P.both_accounts) === '["2","2"]', `pool: with account 1 not yet allowed, both attempts go to account 2 (${JSON.stringify(P.both_accounts)})`);
  // spread: both accounts open -> two concurrent attempts land on different accounts
  fs.writeFileSync(stFile, '{}');
  const spread = path.join(tmp, 'spread.mjs');
  fs.writeFileSync(spread, `
const { runClaudeCode } = await import(${JSON.stringify(path.join(HERE, 'cc_runner.mjs'))});
const base = { tiDir: ${JSON.stringify(tmp)}, sbxId: 's', box: 'b', e2bKey: 'k', task: 't', model: 'm', outDir: ${JSON.stringify(path.join(tmp, 'pout'))}, claudeBin: ${JSON.stringify(path.join(tmp, 'claude-ok'))} };
const both = await Promise.all([1, 2].map((i) => runClaudeCode({ ...base, label: 'ps' + i })));
console.log(JSON.stringify(both.map((r) => r.account).sort()));
`);
  const sp = await new Promise((res) => {
    const c = spawn(process.execPath, [spread], { env: { ...process.env, AGENTCVEBENCH_OAUTH_POOL: `1=${tokA},2=${tokB}`, AGENTCVEBENCH_POOL_STATE: stFile } });
    let o = ''; c.stdout.on('data', (x) => (o += x)); c.on('close', () => res(o.trim()));
  });
  ok(sp === '["1","2"]', `pool: concurrent attempts spread across both accounts (${sp})`);
}

// ---- (B) MCP server with a stub e2b ----
const api = path.join(tmp, 'ti', 'apps', 'api');
fs.mkdirSync(api, { recursive: true });
fs.writeFileSync(path.join(api, 'package.json'), JSON.stringify({ name: 'stub-api', version: '1.0.0' }));
const e2bDir = path.join(api, 'node_modules', 'e2b');
fs.mkdirSync(e2bDir, { recursive: true });
fs.writeFileSync(path.join(e2bDir, 'package.json'), JSON.stringify({ name: 'e2b', version: '0.0.0', type: 'module', main: 'index.mjs' }));
fs.writeFileSync(path.join(e2bDir, 'index.mjs'), `
export class Sandbox {
  static async connect(id, opts) { return new Sandbox(id, opts); }
  constructor(id, opts) { this.sandboxId = id; this.apiKey = opts?.apiKey; }
  get commands() { return { run: async (cmd) => ({ stdout: 'FAKE_EXEC<<' + cmd + '>>', stderr: '', exitCode: 0 }) }; }
}
`);

function mcp(messages) {
  return new Promise((resolve) => {
    const env = { ...process.env, AGENTCVEBENCH_TI: path.join(tmp, 'ti'), AGENTCVEBENCH_SBX_ID: 'sbx-x', AGENTCVEBENCH_BOX: 'box-x', E2B_API_KEY: 'k', AGENTCVEBENCH_REPO: '/home/user/repo', AGENTCVEBENCH_BH: '/home/user/bench-host' };
    const child = spawn(process.execPath, [path.join(HARN, 'sandbox_mcp.mjs')], { env, stdio: ['pipe', 'pipe', 'pipe'] });
    let out = ''; child.stdout.on('data', (c) => (out += c));
    let err = ''; child.stderr.on('data', (c) => (err += c));
    child.on('close', () => resolve({ out, err }));
    for (const m of messages) child.stdin.write(JSON.stringify(m) + '\n');
    setTimeout(() => child.stdin.end(), 400);
  });
}
const { out, err } = await mcp([
  { jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 'test', version: '1' } } },
  { jsonrpc: '2.0', method: 'notifications/initialized' },
  { jsonrpc: '2.0', id: 2, method: 'tools/list' },
  { jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'exec', arguments: { command: 'whoami' } } },
  { jsonrpc: '2.0', id: 4, method: 'tools/call', params: { name: 'write_file', arguments: { path: 'a.txt', content: 'hello' } } },
]);
const lines = out.trim().split('\n').filter(Boolean).map((l) => { try { return JSON.parse(l); } catch { return null; } }).filter(Boolean);
const byId = Object.fromEntries(lines.filter((l) => l.id !== undefined).map((l) => [l.id, l]));
ok(byId[1]?.result?.serverInfo?.name === 'sandbox', `mcp: initialize responds with serverInfo (err=${err.slice(0, 120)})`);
ok(byId[1]?.result?.protocolVersion === '2024-11-05', `mcp: echoes protocolVersion`);
ok(Array.isArray(byId[2]?.result?.tools) && byId[2].result.tools.length === 3, `mcp: tools/list has 3 tools`);
ok(byId[2]?.result?.tools?.some((t) => t.name === 'exec'), `mcp: exec tool advertised`);
const execText = byId[3]?.result?.content?.[0]?.text || '';
ok(/FAKE_EXEC<<.*docker exec -u user -w \/home\/user\/repo.*box-x.*whoami/.test(execText), `mcp: exec shapes docker-exec into the box (got: ${execText.slice(0, 160)})`);
ok(/\[exit 0\]/.test(execText), `mcp: exec returns exit marker`);
const wrText = byId[4]?.result?.content?.[0]?.text || '';
ok(/base64 -d/.test(wrText) && /a\.txt/.test(wrText), `mcp: write_file uses base64 decode into box path`);

fs.rmSync(tmp, { recursive: true, force: true });
console.log(`\n${fails === 0 ? 'ALL PASS' : fails + ' FAILURE(S)'}`);
process.exit(fails === 0 ? 0 : 1);
