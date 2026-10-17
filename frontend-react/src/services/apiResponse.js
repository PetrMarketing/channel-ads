export async function readApiResponse(response) {
  let data;
  try { data = await response.json(); }
  catch {
    throw Object.assign(new Error('Ответ сервера не получен. Повторите запрос для проверки результата без повторного списания.'), { status: response.status, outcomeUnknown: true });
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    throw Object.assign(new Error('Сервер вернул некорректный ответ. Повторите запрос для проверки результата.'), { status: response.status, outcomeUnknown: true });
  }
  if (!response.ok) {
    throw Object.assign(new Error(data.error || data.detail || `Ошибка сервера (${response.status})`), { status: response.status });
  }
  return data;
}
