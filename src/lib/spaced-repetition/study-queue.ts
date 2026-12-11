export const DAY_MS = 86_400_000;

/** 只存两个参数：窗口倍数和错误计数初值。走不走队列由出题时勾没勾「智能挑选单词」决定。 */
export interface StudyQueueSettings {
  k: number;
  err0: number;
}

export const DEFAULT_STUDY_QUEUE_SETTINGS: StudyQueueSettings = { k: 2, err0: 2 };

export interface StudyQueueSelection {
  wordId: number;
  token: string;
}

export interface StudyQueueEntry extends StudyQueueSelection {
  err: number;
  everWrong: boolean;
}

export interface StudyQueueQuestion {
  scope: string;
  selections: StudyQueueSelection[];
  gradedAt?: string;
  cardMarks?: Record<string, boolean>;
}

export interface StudyCandidate {
  id: number;
  review?: { lastReviewedAt: Date | null; interval: number };
}

export function studyScope(bookIds?: number[] | null): string {
  const ids = [...new Set(bookIds ?? [])].sort((a, b) => a - b);
  return ids.length === 0 ? 'all' : ids.length === 1 ? `book:${ids[0]}` : `books:${ids.join(',')}`;
}

export function elapsedRatio(review: NonNullable<StudyCandidate['review']>, now: Date): number {
  return review.lastReviewedAt
    ? Math.max(0, (now.getTime() - review.lastReviewedAt.getTime()) / (Math.max(1, review.interval) * DAY_MS))
    : 0;
}

/** Uniform sample without replacement; does not mutate the input. */
export function sampleStudyWords<T>(source: readonly T[], count: number, random = Math.random): T[] {
  const result = [...source];
  const end = Math.min(count, result.length);
  for (let i = 0; i < end; ++i) {
    const j = i + Math.floor(random() * (result.length - i));
    [result[i], result[j]] = [result[j], result[i]];
  }
  return result.slice(0, end);
}

export function pickStudyWords(input: {
  queue: readonly StudyQueueEntry[];
  pool: readonly StudyCandidate[];
  count: number;
  settings: StudyQueueSettings;
  useForgettingCurve: boolean;
  now: Date;
  makeToken: () => string;
  avoidWordIds?: readonly number[];
  random?: () => number;
}) {
  const { pool: rawPool, count, settings, useForgettingCurve, now, makeToken, random = Math.random } = input;
  const pool = new Map(rawPool.map(word => [word.id, word]));
  const queue = [...input.queue];
  const windowSize = Math.min(pool.size, Math.ceil(settings.k * count));
  const eligibleQueue = queue.filter(word => pool.has(word.wordId));
  const room = windowSize - eligibleQueue.length;
  if (room > 0) {
    const queued = new Set(eligibleQueue.map(entry => entry.wordId));
    const candidates = [...pool.values()].filter(word => !queued.has(word.id));
    const pick = (candidates: StudyCandidate[], room: number): StudyCandidate[] => {
      if (!useForgettingCurve) return sampleStudyWords(candidates, room, random);
      const fresh: StudyCandidate[] = [];
      const due: { word: StudyCandidate; priority: number }[] = [];
      for (const word of candidates) {
        if (!word.review?.lastReviewedAt) {
          fresh.push(word);
          continue;
        }
        const weight = elapsedRatio(word.review, now);
        if (weight >= 1) {
          // Exponential race: smaller keys win. Equivalent to successive weighted draws.
          due.push({ word, priority: -Math.log(Math.max(Number.MIN_VALUE, random())) / weight });
        }
      }
      due.sort((a, b) => a.priority - b.priority);
      const added = due.slice(0, room).map(({ word }) => word);
      return added.concat(sampleStudyWords(fresh, room - added.length, random));
    };
    const avoid = new Set(input.avoidWordIds);
    const added = pick(candidates.filter(word => !avoid.has(word.id)), room);
    if (added.length < room && avoid.size) {
      added.push(...pick(candidates.filter(word => avoid.has(word.id)), room - added.length));
    }
    for (const word of added) {
      const entry = { wordId: word.id, token: makeToken(), err: settings.err0, everWrong: false };
      queue.push(entry);
      eligibleQueue.push(entry);
    }
  }
  // 「不到期不复习」只是优先级，不是硬上限：到期词和新词凑不够本题要求的数量时，
  // 从池子里剩下的词中补足（越接近到期越优先），避免「单词本有 90 个词，
  // 但只有 32 个到期」时直接报错、一张卡片都出不来。
  if (eligibleQueue.length < count) {
    const queued = new Set(eligibleQueue.map(entry => entry.wordId));
    const avoid = new Set(input.avoidWordIds);
    const rest = [...pool.values()].filter(word => !queued.has(word.id));
    const urgency = (word: StudyCandidate) =>
      word.review?.lastReviewedAt ? elapsedRatio(word.review, now) : Number.POSITIVE_INFINITY;
    const ordered = [
      ...rest.filter(word => !avoid.has(word.id)),
      ...rest.filter(word => avoid.has(word.id)),
    ].sort((a, b) => urgency(b) - urgency(a));
    for (const word of ordered.slice(0, count - eligibleQueue.length)) {
      const entry = { wordId: word.id, token: makeToken(), err: settings.err0, everWrong: false };
      queue.push(entry);
      eligibleQueue.push(entry);
    }
  }
  const window = eligibleQueue.slice(0, windowSize);
  return { queue, window, selected: sampleStudyWords(window, count, random) };
}

export interface RemovedStudyEntry {
  entry: StudyQueueEntry;
  /** 原位置，撤回时按原位置插回 */
  index: number;
}

/** 删词 / 移出单词本时把词从队列里摘掉，同时记下它原来的位置以便撤回。 */
export function removeWordsFromQueue(queue: readonly StudyQueueEntry[], wordIds: ReadonlySet<number>) {
  const remaining: StudyQueueEntry[] = [];
  const removed: RemovedStudyEntry[] = [];
  queue.forEach((entry, index) => {
    if (wordIds.has(entry.wordId)) removed.push({ entry, index });
    else remaining.push(entry);
  });
  return { remaining, removed };
}

/** 撤回删除时把之前摘掉的词按原位置插回；队列里已有的词不重复插入。 */
export function restoreWordsToQueue(queue: readonly StudyQueueEntry[], removed: readonly RemovedStudyEntry[]) {
  const next = [...queue];
  for (const { entry, index } of [...removed].sort((a, b) => a.index - b.index)) {
    if (next.some(queued => queued.wordId === entry.wordId)) continue;
    next.splice(Math.min(index, next.length), 0, entry);
  }
  return next;
}

/** At most one outcome per word per attempt; if it appeared twice, an error takes priority. */
export function advanceStudyQueue(
  queue: readonly StudyQueueEntry[],
  selections: readonly StudyQueueSelection[],
  outcomes: readonly { wordId: number; correct: boolean }[],
) {
  const tokens = new Map(selections.map(({ wordId, token }) => [wordId, token]));
  const results = new Map<number, boolean>();
  for (const { wordId, correct } of outcomes) {
    results.set(wordId, (results.get(wordId) ?? true) && correct);
  }
  const remaining: StudyQueueEntry[] = [];
  const graduated: StudyQueueEntry[] = [];
  for (const entry of queue) {
    const correct = results.get(entry.wordId);
    if (correct === undefined || tokens.get(entry.wordId) !== entry.token) {
      remaining.push(entry);
      continue;
    }
    const updated = { ...entry, err: entry.err + (correct ? -1 : 1), everWrong: entry.everWrong || !correct };
    (updated.err === 0 ? graduated : remaining).push(updated);
  }
  return { remaining, graduated };
}
