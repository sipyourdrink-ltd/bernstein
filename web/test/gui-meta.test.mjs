// The sidebar build chip links to the source of the running build: the exact
// commit when the server reports one, the repository otherwise. A placeholder
// such as "unknown" is never shown or linked as if it were a commit.

import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';
import test, { after } from 'node:test';
import { createServer } from 'vite';

const vite = await createServer({
  root: fileURLToPath(new URL('..', import.meta.url)),
  configFile: fileURLToPath(new URL('../vite.config.ts', import.meta.url)),
  server: { middlewareMode: true, hmr: false },
  appType: 'custom',
  logLevel: 'silent',
});
after(() => vite.close());

const { REPO_URL, buildSourceUrl, formatGuiMetaLabel } = await vite.ssrLoadModule('/src/lib/guiMeta.ts');

const SHA = '0123456789abcdef0123456789abcdef01234567';
const loaded = (data) => ({ data, isFetching: false, isFetched: true, isError: false });

test('build chip links to the exact commit the server runs', () => {
  assert.equal(buildSourceUrl({ commit: SHA }), `${REPO_URL}/tree/${SHA}`);
  assert.equal(REPO_URL, 'https://github.com/sipyourdrink-ltd/bernstein');
});

test('build chip falls back to the repository without a real commit', () => {
  for (const commit of [undefined, '', 'unknown', 'main', 'x'.repeat(7)]) {
    assert.equal(buildSourceUrl(commit === undefined ? undefined : { commit }), REPO_URL);
  }
});

test('label shows version and short sha, and drops a placeholder commit', () => {
  assert.equal(formatGuiMetaLabel(loaded({ version: '2.1.0', commit: SHA, build_time: '' })), 'v2.1.0 · 0123456');
  assert.equal(formatGuiMetaLabel(loaded({ version: '2.1.0', commit: 'unknown', build_time: '' })), 'v2.1.0');
});
