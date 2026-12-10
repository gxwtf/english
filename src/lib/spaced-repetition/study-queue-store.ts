import { randomUUID } from 'node:crypto';
import { prisma } from '@/lib/db';
import type { Prisma } from '@/generated/prisma/client';
import { sm2InitState, sm2Update } from './sm2';
import { clampErrorCount, decayErrorCount } from './weights';
import {
  advanceStudyQueue, DEFAULT_STUDY_QUEUE_SETTINGS, pickStudyWords, removeWordsFromQueue,
  restoreWordsToQueue, sampleStudyWords, type RemovedStudyEntry, type StudyQueueEntry,
  type StudyQueueQuestion, type StudyQueueSettings,
} from './study-queue';

export type { RemovedStudyEntry } from './study-queue';

export function validStudySettings(value: unknown): value is StudyQueueSettings {
  if (!value || typeof value !== 'object') return false;
  const { k, err0 } = value as StudyQueueSettings;
  return Number.isFinite(k) && k >= 1 && k <= 5 &&
    Number.isInteger(err0) && err0 >= 1 && err0 <= 5;
}

/**
 * 只取 k 和 err0。历史数据里可能还留着旧的 enabled 字段，直接忽略——
 * 队列开不开由出题时勾没勾决定，不再存账号级开关。
 */
export function readStudySettings(value: unknown): StudyQueueSettings {
  if (!value || typeof value !== 'object') return { ...DEFAULT_STUDY_QUEUE_SETTINGS };
  const { k, err0 } = value as StudyQueueSettings;
  const candidate = { k, err0 };
  return validStudySettings(candidate) ? candidate : { ...DEFAULT_STUDY_QUEUE_SETTINGS };
}

export function readStudyQuestion(value: unknown): StudyQueueQuestion | undefined {
  if (!value || typeof value !== 'object') return;
  const q = value as StudyQueueQuestion;
  if (typeof q.scope !== 'string' || !Array.isArray(q.selections)) return;
  return q;
}

export function readStudyEntries(value: unknown): StudyQueueEntry[] {
  return Array.isArray(value) ? value as StudyQueueEntry[] : [];
}

export function asStudyJson(value: StudyQueueSettings | StudyQueueQuestion | StudyQueueEntry[]): Prisma.InputJsonValue {
  return value as unknown as Prisma.InputJsonValue;
}

/** Serializes queue selection, grading and resets for one account, including across tabs. */
export async function lockStudyUser(tx: Prisma.TransactionClient, userId: number) {
  await tx.$queryRaw`SELECT "userId" FROM "User" WHERE "userId" = ${userId} FOR UPDATE`;
}

export async function pickForStudy(
  userId: number,
  scope: string,
  poolWordIds: number[],
  count: number,
  useForgettingCurve: boolean,
  options?: { wordbookFilterIds?: number[] | null },
) {
  return prisma.$transaction(async tx => {
    await lockStudyUser(tx, userId);
    const user = await tx.user.findUniqueOrThrow({ where: { userId }, select: { studyQueueSettings: true } });
    const settings = readStudySettings(user.studyQueueSettings);
    const key = { userId, scope };
    const stored = await tx.studyQueue.findUnique({ where: { userId_scope: key } });
    const queue = readStudyEntries(stored?.entries);
    // 巩固练习等「按指定 wordIds 重新出题」的场景不应该再按单词本过滤：
    // 这些词可能已经移出了原单词本，但它们确实是本次要练习的词。
    const bookIds = options && 'wordbookFilterIds' in options
      ? options.wordbookFilterIds ?? []
      : scope.startsWith('book:') || scope.startsWith('books:')
        ? scope.split(':')[1].split(',').map(Number)
        : [];
    const words = await tx.word.findMany({
      where: {
        userId, id: { in: [...new Set([...poolWordIds, ...queue.map(w => w.wordId)])] },
        ...(bookIds.length ? { wordbooks: { some: { wordbookId: { in: bookIds } } } } : {}),
      },
      select: { id: true, ...(useForgettingCurve ? {
        wordReviewStates: { where: { userId }, select: { interval: true, lastReviewedAt: true }, take: 1 },
      } : {}) },
    });
    const poolSet = new Set(poolWordIds);
    const pool = words.filter(word => poolSet.has(word.id));
    if (!useForgettingCurve) {
      // 这次不勾「智能挑选单词」：直接从词池随机取样，不读写队列
      return { wordIds: sampleStudyWords(pool, count).map(word => word.id), studyQueue: undefined };
    }
    const existing = new Set(words.map(word => word.id));
    const validQueue = queue.filter(entry => existing.has(entry.wordId));
    const picked = pickStudyWords({
      queue: validQueue, pool: pool.map(word => ({ id: word.id, review: word.wordReviewStates?.[0] })),
      count, settings, useForgettingCurve, now: new Date(), makeToken: randomUUID,
      avoidWordIds: stored?.avoidWordIds,
    });
    if (picked.queue.length !== queue.length || picked.queue.length !== validQueue.length) {
      const entries = asStudyJson(picked.queue);
      await tx.studyQueue.upsert({ where: { userId_scope: key }, create: { ...key, entries }, update: { entries, avoidWordIds: [] } });
    }
    const selections = picked.selected.map(({ wordId, token }) => ({ wordId, token }));
    const studyQueue: StudyQueueQuestion = { scope, selections };
    return { wordIds: selections.map(item => item.wordId), studyQueue };
  });
}

/** Called with the user lock, in the same transaction as the question's attempt marker. */
export async function updateStudyProgress(
  tx: Prisma.TransactionClient,
  userId: number,
  question: StudyQueueQuestion,
  outcomes: readonly { wordId: number; correct: boolean }[],
  now: Date,
) {
  const key = { userId, scope: question.scope };
  const stored = await tx.studyQueue.findUnique({ where: { userId_scope: key } });
  if (!stored) return;
  const queue = readStudyEntries(stored.entries);
  const { remaining, graduated } = advanceStudyQueue(queue, question.selections, outcomes);
  if (remaining.length === queue.length && remaining.every((entry, i) => entry === queue[i])) return;
  await tx.studyQueue.update({ where: { userId_scope: key }, data: {
    entries: asStudyJson(remaining), graduated: { increment: graduated.length },
  } });
  for (const { wordId, everWrong } of graduated) {
    const word = await tx.word.findFirst({ where: { userId, id: wordId }, select: { id: true } });
    if (!word) continue;
    const where = { userId_wordId: { userId, wordId } };
    const old = await tx.wordReviewState.findUnique({ where });
    const state = sm2Update(old ?? sm2InitState(), everWrong ? 1 : 5);
    const data = {
      repetitions: state.repetitions, ef: state.ef, interval: state.interval,
      lastReviewedAt: now,
      errorCount: everWrong ? clampErrorCount((old?.errorCount ?? 1) + 1) : decayErrorCount(old?.errorCount ?? 1),
      totalReviews: (old?.totalReviews ?? 0) + 1,
      correctReviews: (old?.correctReviews ?? 0) + (everWrong ? 0 : 1),
    };
    await tx.wordReviewState.upsert({ where, create: { userId, wordId, ...data }, update: data });
  }
}

export function assertStudyScope(scope: string) {
  if (!/^(?:all|book:[1-9]\d*|books:[1-9]\d*(?:,[1-9]\d*)+|practice:[\w-]{1,70})$/.test(scope) || scope.length > 4096) {
    throw new Error('复习范围无效');
  }
  if (/^books?:/.test(scope) && scope.split(':')[1].split(',').some(id => Number(id) > 2_147_483_647)) {
    throw new Error('复习范围无效');
  }
}

/** 队列所属的单词本 ID；all 表示全部单词本的合并队列。 */
export function scopeBookIds(scope: string): number[] | null {
  assertStudyScope(scope);
  if (!scope.startsWith('book:')) return null;
  return scope.split(':')[1].split(',').map(Number);
}

/**
 * 从一批单词中找出「已经不在这些单词本的任何一条队列里该留的词」。
 * 判定标准：单词本身不存在，或不再属于该单词本。
 */
export async function findStaleQueueWords(
  tx: Prisma.TransactionClient,
  userId: number,
  scope: string,
  wordIds: number[],
) {
  const bookIds = scopeBookIds(scope);
  if (!bookIds || !wordIds.length) return new Set<number>();
  const alive = await tx.word.findMany({
    where: { userId, id: { in: wordIds }, wordbooks: { some: { wordbookId: { in: bookIds } } } },
    select: { id: true },
  });
  const aliveSet = new Set(alive.map(word => word.id));
  return new Set(wordIds.filter(id => !aliveSet.has(id)));
}

/**
 * 删词 / 移出单词本后同步清理队列。
 * 删除发生在单词本里时，只清理该单词本的队列；从所有单词本删除时清理全部队列。
 * 返回每个队列被摘掉的条目，便于撤回时原样插回。
 */
export async function detachWordsFromQueues(
  tx: Prisma.TransactionClient,
  userId: number,
  wordIds: Iterable<number>,
  bookIds: number[] | null,
) {
  const ids = new Set(wordIds);
  if (!ids.size) return [];
  const queues = await tx.studyQueue.findMany({
    where: bookIds ? { userId, scope: { in: bookIds.map(id => `book:${id}`) } } : { userId },
  });
  const snapshot: { scope: string; removed: RemovedStudyEntry[] }[] = [];
  for (const queue of queues) {
    const entries = readStudyEntries(queue.entries);
    const { remaining, removed } = removeWordsFromQueue(entries, ids);
    if (!removed.length) continue;
    snapshot.push({ scope: queue.scope, removed });
    await tx.studyQueue.update({
      where: { userId_scope: { userId, scope: queue.scope } },
      data: { entries: asStudyJson(remaining), avoidWordIds: queue.avoidWordIds.filter(id => !ids.has(id)) },
    });
  }
  return snapshot;
}

/** 撤回删除时把词插回各自队列（按删除时的位置）。 */
export async function attachWordsToQueues(
  tx: Prisma.TransactionClient,
  userId: number,
  snapshot: readonly { scope: string; removed: RemovedStudyEntry[] }[],
) {
  for (const { scope, removed } of snapshot) {
    const queue = await tx.studyQueue.findUnique({ where: { userId_scope: { userId, scope } } });
    if (!queue) continue;
    const entries = restoreWordsToQueue(readStudyEntries(queue.entries), removed);
    await tx.studyQueue.update({
      where: { userId_scope: { userId, scope } },
      data: { entries: asStudyJson(entries) },
    });
  }
}
