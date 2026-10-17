// Keep the operation key until an HTTP response proves it finished.
// A network error may happen after the server committed a successful result.
export function aiRequestKey(scope, payload) {
  const storageKey = `ai-operation:${scope}`;
  const signature = JSON.stringify(payload);
  let saved;
  try { saved = JSON.parse(sessionStorage.getItem(storageKey)); } catch { /* unavailable storage */ }
  if (saved?.signature === signature && saved?.key) return saved.key;
  const key = crypto.randomUUID();
  try { sessionStorage.setItem(storageKey, JSON.stringify({ key, signature })); } catch { /* private mode */ }
  return key;
}

export function finishAiRequest(scope, error = null) {
  // 409 can mean the original worker is still running; preserve its key.
  if (error && (!error.status || error.outcomeUnknown || [408, 409, 504].includes(error.status))) return;
  try { sessionStorage.removeItem(`ai-operation:${scope}`); } catch { /* private mode */ }
}
