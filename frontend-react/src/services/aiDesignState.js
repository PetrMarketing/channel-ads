// Persisted state always wins over an interrupted browser request.
export function designStep(s) {
  if (['completed', 'failed', 'cancelled'].includes(s.status)) return 'done';
  if (s.lm_content || s.status === 'lm_generated') return 'lm_preview';
  if (s.lm_ideas?.length) return 'lm_choose_idea';
  if (['applied', 'choose_lm', 'lm_uploaded', 'lm_idea_chosen'].includes(s.status)) return 'lm_survey';
  if (s.avatars?.length || s.descriptions?.length) return 'choose';
  return 'survey';
}
export function publicationNote(status) {
  return status && status !== 'published'
    ? 'Лид-магнит сохранён. Публикация закрепа не подтверждена; проверьте канал перед повторной отправкой.' : '';
}
