import { readFileSync } from 'fs';
import { join } from 'path';

import { LIMIT_CONTEXT_KEYS, limitEnvFromContext } from '../lib/limit-context';

const from = (context: Record<string, unknown>) => {
  const warnings: string[] = [];
  const env = limitEnvFromContext(
    (key) => context[key],
    (w) => warnings.push(w),
  );
  return { env, warnings };
};

test('a context value becomes the backend variable, numbers as strings', () => {
  const { env, warnings } = from({ maxActiveKeysPerUser: 20, apiKeyDeriveRateLimit: '5/hour' });
  expect(env).toEqual({
    STRATOCLAVE_MAX_ACTIVE_KEYS_PER_USER: '20',
    STRATOCLAVE_API_KEY_DERIVE_RATE_LIMIT: '5/hour',
  });
  expect(warnings).toEqual([]);
});

test('nothing set leaves the backend defaults', () => {
  expect(from({})).toEqual({ env: {}, warnings: [] });
});

test.each([0, '0', ''])('%p is not applied, and says so', (value) => {
  const { env, warnings } = from({ maxActiveKeysPerUser: value });
  expect(env).toEqual({});
  expect(warnings).toHaveLength(1);
  expect(warnings[0]).toContain('maxActiveKeysPerUser');
});

test('every key is documented, and the app uses this wiring', () => {
  const docs = readFileSync(join(__dirname, '../../docs/DEPLOYMENT.md'), 'utf8');
  for (const key of Object.values(LIMIT_CONTEXT_KEYS)) {
    expect(docs).toContain(`\`${key}\``);
  }
  const app = readFileSync(join(__dirname, '../bin/iac.ts'), 'utf8');
  expect(app).toContain('...limitEnvFromContext(');
});
