// Drive the pinned stock runtime and actual owned plugin through a loopback CLB route.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { pathToFileURL } from 'node:url';
const [runner, model, fixtureRoot, url, outcome] = process.argv.slice(2);
const base = new URL(url);
assert.equal(base.protocol, 'http:');
assert.equal(base.hostname, '127.0.0.1');
assert.ok(base.port && base.port !== '2455');
assert.equal(base.href, base.origin + '/v1');
const plugin = dirname(runner);
const { ownedResumeProfile, resumeModules } = await import(pathToFileURL(join(plugin, 'stock-stream-resume-probe.mjs')));
const { runSdk, verifyStock } = await import(pathToFileURL(join(plugin, 'stock-rc3-runtime.mjs')));
const { sha256 } = await verifyStock();
const key = process.env.CLB_JOINT_FIXTURE_KEY;
assert.ok(key);
const run = await runSdk('joint-resume-boundary-' + outcome, {
  config: ownedResumeProfile(base.href, {model, apiKeyEnv: 'CLB_JOINT_FIXTURE_KEY', zeroEventRetries: 1}),
  provider: 'clb', model, plugin: true, hostProbe: false, testModules: resumeModules,
  extraEnv: {CLB_JOINT_FIXTURE_KEY: key, CLB_STOCK_RESUME_OBSERVER: 'record', CLB_TASK5A_OBSERVE: '1'},
  fixtureRoot,
});
console.log(JSON.stringify({stockAsar: sha256, outcome, evidenceDir: run.dir}));
const activity = JSON.parse(await readFile(join(run.dir, 'task-5a-activity.json'), 'utf8'));
const frames = JSON.parse(await readFile(join(run.dir, 'task-3-live-observer.json'), 'utf8'));
const rows = type => run.journal.rows.filter(r => r.type === type);
const lifecycle = outcome === 'lifecycle_abort';
assert.deepEqual(rows('step/start').map(r => r.data.step), [1]);
assert.equal(rows('assistant/attempt').length, 1);
assert.equal(rows('llm/retry').length + rows('tool/call').length + rows('tool/result').length, 0);
assert.deepEqual(activity.middleware, []);
assert.equal(activity.errors.length, 1);
assert.deepEqual(activity.errors[0].decision, lifecycle ? {kind: 'retry'} : null);
if (lifecycle) assert.equal(activity.errors[0].failure.code, 'websocket_no_close_frame');
assert.equal(frames.filter(f => f.type === 'start').length, lifecycle ? 2 : 1);
assert.equal(rows('turn/end')[0].data.reason.kind, lifecycle ? 'completed' : 'error');
assert.deepEqual(rows('assistant/message').map(r => r.data.message.content), lifecycle ? [[{type: 'text', text: 'OK'}]] : []);
