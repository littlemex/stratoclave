/**
 * Backend limits an operator sets in CDK context, so that a tightened figure
 * survives the next deploy. Unset means the backend's default (DEPLOYMENT.md).
 */
export const LIMIT_CONTEXT_KEYS: Readonly<Record<string, string>> = {
  STRATOCLAVE_MAX_ACTIVE_KEYS_PER_USER: 'maxActiveKeysPerUser',
  STRATOCLAVE_API_KEY_DERIVE_RATE_LIMIT: 'apiKeyDeriveRateLimit',
  STRATOCLAVE_API_KEY_REPLACE_RATE_LIMIT: 'apiKeyReplaceRateLimit',
  STRATOCLAVE_API_KEY_REPLACE_OWNER_RATE_LIMIT: 'apiKeyReplaceOwnerRateLimit',
  STRATOCLAVE_API_KEY_ROTATE_RATE_LIMIT: 'apiKeyRotateRateLimit',
  STRATOCLAVE_API_KEY_DERIVED_CALLER_RATE_LIMIT: 'apiKeyDerivedCallerRateLimit',
  STRATOCLAVE_API_KEY_DERIVED_OWNER_RATE_LIMIT: 'apiKeyDerivedOwnerRateLimit',
  BILLING_WRITE_RATE_LIMIT: 'billingWriteRateLimit',
  STRATOCLAVE_THROTTLE_MAX_ATTEMPTS: 'throttleMaxAttempts',
  OPENAI_TRANSPORT_NONSTREAM_READ_TIMEOUT_SECONDS: 'openaiNonstreamReadTimeoutSeconds',
};

export function limitEnvFromContext(
  get: (key: string) => unknown,
  warn: (message: string) => void,
): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [name, key] of Object.entries(LIMIT_CONTEXT_KEYS)) {
    const value = get(key);
    if (value === undefined || value === null) continue;
    const text = String(value);
    // None of these limits can be zero: the backend would fall back to its
    // default, which is the opposite of what writing 0 meant.
    if (text === '' || text === '0') {
      warn(`context ${key}=${JSON.stringify(value)} is not applied: the backend default stays`);
      continue;
    }
    env[name] = text;
  }
  return env;
}
