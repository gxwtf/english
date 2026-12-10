'use server';

import { prisma } from '@/lib/db';
import { getAuthUser } from '@/actions/auth';
import { createWordCardQuestion } from '@/actions/ai-question/word-card';
import { fetchEnrichedWords } from '@/actions/ai-question/utils';
import { embedGenerationOptions } from '@/actions/ai-question/shared-utils';
import { removeWordsFromQueue, sampleStudyWords, studyScope, type StudyQueueSettings } from '@/lib/spaced-repetition/study-queue';
import {
  asStudyJson, assertStudyScope, lockStudyUser, pickForStudy, readStudyEntries,
  readStudyQuestion, readStudySettings, validStudySettings,
} from '@/lib/spaced-repetition/study-queue-store';
import type { StudyPracticeSource, StudyPracticeRequest } from '@/types/study-practice';
import type { RelatedWordEntry } from '@/lib/word-selection';
import { fitStudyQuestion, requestedStudyCounts } from '@/lib/spaced-repetition/study-question-counts';

async function requireStudyUser() {
  const user = await getAuthUser();
  if (!user) throw new Error('请先登录');
  return user.userId;
}

async function resolveSource(userId: number, source: StudyPracticeSource) {
  if (source.sourceQuestionId) {
    const previous = await prisma.questionQueue.findFirst({
      where: { userId, id: source.sourceQuestionId },
      select: { id: true, studyQueue: true, wordIds: true, questionContent: true },
    });
    if (!previous) throw new Error('原练习不存在');
    const scope = readStudyQuestion(previous.studyQueue)?.scope ?? `practice:${previous.id}`;
    assertStudyScope(scope);
    const cardContent = previous.questionContent as { sourceWordbookIds?: number[] | null } | null;
    const bookIds = scope.startsWith('book:') || scope.startsWith('books:')
      ? scope.split(':')[1].split(',').map(Number) : cardContent?.sourceWordbookIds ?? null;
    return { scope, bookIds, wordIds: previous.wordIds };
  }
  const bookIds = (source.bookIds ?? []).filter(id => Number.isInteger(id) && id > 0 && id <= 2_147_483_647);
  const scope = studyScope(bookIds);
  assertStudyScope(scope);
  return { scope, bookIds: bookIds.length ? bookIds : null, wordIds: source.wordIds ?? [] };
}

export async function loadStudyQueueSettings(): Promise<StudyQueueSettings> {
  const userId = await requireStudyUser();
  const user = await prisma.user.findUniqueOrThrow({ where: { userId }, select: { studyQueueSettings: true } });
  return readStudySettings(user.studyQueueSettings);
}

export async function saveStudyQueueSettings(settings: StudyQueueSettings): Promise<StudyQueueSettings> {
  const userId = await requireStudyUser();
  if (!validStudySettings(settings)) throw new Error('k 须在 1–5，err 须为 1–5 的整数');
  const saved = { k: settings.k, err0: settings.err0 };
  await prisma.user.update({ where: { userId }, data: { studyQueueSettings: asStudyJson(saved) } });
  return saved;
}

export async function loadStudyQueueStatus(source: StudyPracticeSource) {
  const userId = await requireStudyUser();
  const { scope } = await resolveSource(userId, source);
  const [settings, queue] = await Promise.all([
    prisma.user.findUniqueOrThrow({ where: { userId }, select: { studyQueueSettings: true } }),
    prisma.studyQueue.findUnique({ where: { userId_scope: { userId, scope } } }),
  ]);
  return { size: readStudyEntries(queue?.entries).length };
}

export type StudyQueueWord = {
  wordId: number;
  text: string;
  meanings: { type?: string; content?: string }[];
  err: number;
  everWrong: boolean;
};

/**
 * 读取当前队列的全部单词，供用户查看 / 管理。
 * 只返回仍然存在的词（已删除的词会被顺手剔掉，避免队列数字虚高）。
 */
export async function loadStudyQueueWords(source: StudyPracticeSource): Promise<{
  scope: string;
  graduated: number;
  entries: StudyQueueWord[];
}> {
  const userId = await requireStudyUser();
  const { scope } = await resolveSource(userId, source);
  const queue = await prisma.studyQueue.findUnique({ where: { userId_scope: { userId, scope } } });
  const entries = readStudyEntries(queue?.entries);
  const words = entries.length
    ? await prisma.word.findMany({
        where: { userId, id: { in: entries.map(entry => entry.wordId) } },
        select: { id: true, text: true, meanings: true },
      })
    : [];
  const byId = new Map(words.map(word => [word.id, word]));
  return {
    scope,
    graduated: queue?.graduated ?? 0,
    entries: entries
      .filter(entry => byId.has(entry.wordId))
      .map(entry => {
        const word = byId.get(entry.wordId)!;
        return {
          wordId: entry.wordId,
          text: word.text,
          meanings: (word.meanings as { type?: string; content?: string }[]) ?? [],
          err: entry.err,
          everWrong: entry.everWrong,
        };
      }),
  };
}

/** 从队列里移除指定单词（只动这一条队列，不影响长期复习状态）。 */
export async function removeStudyQueueWords(source: StudyPracticeSource, wordIds: number[]) {
  const userId = await requireStudyUser();
  const { scope } = await resolveSource(userId, source);
  const ids = new Set(wordIds.filter(id => Number.isInteger(id) && id > 0));
  if (!ids.size) return { removed: 0 };
  return prisma.$transaction(async tx => {
    await lockStudyUser(tx, userId);
    const where = { userId_scope: { userId, scope } };
    const queue = await tx.studyQueue.findUnique({ where });
    if (!queue) return { removed: 0 };
    const { remaining, removed } = removeWordsFromQueue(readStudyEntries(queue.entries), ids);
    if (!removed.length) return { removed: 0 };
    await tx.studyQueue.update({
      where,
      data: {
        entries: asStudyJson(remaining),
        // 主动移出的词先让位，补队时优先换别的词
        avoidWordIds: [...new Set([...queue.avoidWordIds, ...removed.map(item => item.entry.wordId)])],
      },
    });
    return { removed: removed.length };
  });
}

/** 清空当前队列。下次出题时补齐；刚清掉的一批词会先让位给别的词。 */
export async function clearStudyQueue(source: StudyPracticeSource) {
  const userId = await requireStudyUser();
  const { scope } = await resolveSource(userId, source);
  await prisma.$transaction(async tx => {
    await lockStudyUser(tx, userId);
    const where = { userId_scope: { userId, scope } };
    const queue = await tx.studyQueue.findUnique({ where });
    const entries = readStudyEntries(queue?.entries);
    // 清空后下一批优先换别的词：把这一批和之前让位的词都记进避让名单
    const avoidWordIds = [...new Set([...(queue?.avoidWordIds ?? []), ...entries.map(entry => entry.wordId)])];
    await tx.studyQueue.upsert({
      where,
      create: { userId, scope, entries: [], avoidWordIds },
      update: { entries: [], avoidWordIds },
    });
  });
  return { cleared: true };
}

export async function resetStudyQueue(source: StudyPracticeSource) {
  const userId = await requireStudyUser();
  const { scope } = await resolveSource(userId, source);
  await prisma.$transaction(async tx => {
    await lockStudyUser(tx, userId);
    const where = { userId_scope: { userId, scope } };
    const queue = await tx.studyQueue.findUnique({ where });
    const entries = readStudyEntries(queue?.entries);
    if (entries.length) {
      await tx.studyQueue.update({ where, data: { entries: [], avoidWordIds: entries.map(entry => entry.wordId) } });
    }
  });
}

/** Related words are context, not substitutes for missing target words. */
async function getRelatedEntries(wordIds: number[]): Promise<RelatedWordEntry[]> {
  const words = await fetchEnrichedWords(wordIds);
  const targets = new Set(words.map(word => word.text.toLowerCase()));
  const related = new Map<string, RelatedWordEntry>();
  for (const word of words) {
    for (const association of word.relatedWords) {
      const key = association.text.toLowerCase();
      if (targets.has(key)) continue;
      const entry = related.get(key) ?? { text: association.text, types: [], sourceWords: [] };
      if (!entry.types.includes(association.type)) entry.types.push(association.type);
      if (!entry.sourceWords.includes(word.text)) entry.sourceWords.push(word.text);
      related.set(key, entry);
    }
  }
  return sampleStudyWords([...related.values()], 2);
}

export async function createStudyPractice(source: StudyPracticeSource, request: StudyPracticeRequest) {
  const userId = await requireStudyUser();
  const { scope, bookIds, wordIds: sourceIds } = await resolveSource(userId, source);
  const pool = [...new Set(sourceIds.filter(id => Number.isInteger(id) && id > 0 && id <= 2_147_483_647))];
  if (!pool.length) return { ok: false as const, message: '当前范围内没有可练习的单词。' };
  const counts = requestedStudyCounts(request, pool.length);
  const required = counts.n + counts.m;
  // 巩固练习（sourceQuestionId）时，pool 就是上一次练习涉及的单词；
  // 不再按原单词本过滤，避免单词被移出单词本后这次练习被悄悄减题。
  // 巩固练习也不走背词队列：原范围的队列属于 book:/all，拿来抽词既会混入无关单词、
  // 又会把队列进度往后推，所以这里固定关闭（不看前端传的 useSpacedRepetition）。
  const useQueue = !source.sourceQuestionId && request.useSpacedRepetition !== false;
  const chosen = await pickForStudy(
    userId,
    scope,
    pool,
    required,
    useQueue,
    source.sourceQuestionId ? { wordbookFilterIds: null } : undefined,
  );
  const { wordIds, studyQueue } = chosen;
  if (!wordIds.length) return { ok: false as const, message: '队列为空，当前没有到期词或新词。' };
  // 绝不静默减少题目数量：用户指定了 9 道题 + 1 个干扰词，就不能只出 8 道。
  // 如果可用单词确实不够，明确告诉用户，而不是把 n/m 悄悄改小。
  if (wordIds.length < required) {
    return {
      ok: false as const,
      message: `当前只有 ${wordIds.length} 个可用单词，无法生成 ${counts.n} 道题 + ${counts.m} 个干扰词（共需 ${required} 个）。请减少题目数量，或补充单词后再试。`,
    };
  }
  const { options, actual } = fitStudyQuestion(request, counts, wordIds.length);
  if (actual.n !== counts.n || actual.m !== counts.m) {
    return {
      ok: false as const,
      message: `题目数量未能按设定生成（要求 ${counts.n} 道题 + ${counts.m} 个干扰词，可用单词 ${wordIds.length} 个）。请调整数量后重试。`,
    };
  }
  const relatedWordEntries = options.includeRelatedWords ? await getRelatedEntries(wordIds) : [];
  if (options.type === 'word-card') {
    const { id } = await createWordCardQuestion(wordIds, relatedWordEntries, {
      aiSentences: !!options.wordCard?.aiSentences,
      sentencesCollapsed: !!options.wordCard?.sentencesCollapsed,
      autoPlayAudio: !!options.wordCard?.autoPlayAudio,
      accent: options.wordCard?.accent,
      sourceWordbookIds: bookIds,
    });
    if (studyQueue) {
      await prisma.questionQueue.update({ where: { id, userId }, data: { studyQueue: asStudyJson(studyQueue) } });
    }
    return { ok: true as const, id };
  }
  const { id } = await prisma.questionQueue.create({
    data: {
      userId, wordIds, questionType: options.type, status: 'GENERATING',
      relatedWordEntries: embedGenerationOptions(relatedWordEntries, actual),
      studyQueue: studyQueue && asStudyJson(studyQueue),
    }, select: { id: true },
  });
  return { ok: true as const, id, pending: { questionId: id, questionType: options.type, wordIds, options, relatedWordEntries } };
}
