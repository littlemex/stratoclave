import { execFileSync } from 'child_process';
import * as path from 'path';

// The pre-flight's own shell test (a stubbed `aws`), run here so that CI runs it.
test('the PrivateLink pre-flight passes its shell test', () => {
  const script = path.join(__dirname, '..', 'scripts', 'test-preflight-add-private-link.sh');
  const out = execFileSync('bash', [script], { encoding: 'utf8', env: { PATH: process.env.PATH ?? '' } });
  expect(out).toMatch(/passed, 0 failed/);
}, 60_000);
