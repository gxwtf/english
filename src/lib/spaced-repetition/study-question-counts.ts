import type { StudyPracticeRequest } from '@/types/study-practice';

type Counts = { n: number; m: number };
const integer = (value: number | undefined, fallback: number, min: number, max: number) =>
  Math.min(max, Math.max(min, Number.isFinite(value) ? Math.floor(value!) : fallback));

export function requestedStudyCounts(options: StudyPracticeRequest, poolSize: number): Counts {
  const defaults = (value: { n?: number; m?: number } | undefined, maxN: number, maxTotal = maxN): Counts => {
    const n = integer(value?.n, 5, 1, maxN);
    return { n, m: integer(value?.m, 0, 0, maxTotal - n) };
  };
  switch (options.type) {
    case 'word-card': return { n: integer(options.wordCard?.n, poolSize, 1, poolSize), m: 0 };
    case 'translate': return defaults(options.translate, 5);
    case 'meaning-select': return defaults(options.meaningSelect, 10);
    case 'meaning-select-en': return defaults(options.meaningSelectEn, 10);
    case 'fill-blank': return defaults(options.fillBlank, 11);
    case 'definition-fill-blank': return defaults(options.definitionFillBlank, 11);
    case 'word-select-translate': return defaults(options.wordSelectTranslate, 5, 11);
    default: throw new Error('不支持的题目类型');
  }
}

/** Prioritize actual questions over distractors when fewer words are ready. */
export function fitStudyQuestion(input: StudyPracticeRequest, requested: Counts, available: number) {
  const n = Math.min(requested.n, available);
  const m = Math.min(requested.m, available - n);
  const actual = { n, m };
  const options: StudyPracticeRequest = { ...input };
  switch (input.type) {
    case 'word-card': options.wordCard = { ...input.wordCard, n }; break;
    case 'translate': options.translate = { n }; break;
    case 'meaning-select': options.meaningSelect = { n }; break;
    case 'meaning-select-en': options.meaningSelectEn = { n }; break;
    case 'fill-blank': options.fillBlank = actual; break;
    case 'definition-fill-blank': options.definitionFillBlank = actual; break;
    case 'word-select-translate': options.wordSelectTranslate = actual; break;
  }
  return { options, actual };
}
