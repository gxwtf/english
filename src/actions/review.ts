'use server';

/**
 * 复习状态相关的 Server Actions
 *
 * 主要职责：
 *   - recordReviewFromQuestion: 题目批改完成后，反推每道小题对应的 wordId 和 quality，
 *     批量更新 WordReviewState（SM-2 状态 + errorCount）
 *   - getReviewStats / getWordReviewState / getBatchReviewStates: UI 展示用
 */

import { prisma } from '@/lib/db';
import { getAuthUser } from '@/actions/auth';
import { loadReviewSettings } from '@/actions/review-settings';
import { sm2InitState, sm2Update } from '@/lib/spaced-repetition/sm2';
import {
  clampErrorCount,
  decayErrorCount,
} from '@/lib/spaced-repetition/weights';
import { gradeResultToQuality, type SubQuestionGrade } from '@/lib/spaced-repetition/quality';
import type { QuestionType } from '@/types/word';
import { elapsedRatio } from '@/lib/spaced-repetition/study-queue';
import { asStudyJson, lockStudyUser, readStudyQuestion, updateStudyProgress } from '@/lib/spaced-repetition/study-queue-store';

/**
 * 题目批改完成后调用：从 questionContent + lastAnswer + gradingResult 反推
 * 每道小题对应的 wordId 和 quality，批量更新 WordReviewState
 *
 * 调用点：在 markQuestionAsAnswered 之后
 */
export async function recordReviewFromQuestion(questionId: string): Promise<void> {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');

  // 仅 ANSWERED 状态才记录复习
  if (q.status !== 'ANSWERED') return;

  const questionType = q.questionType as QuestionType;
  const wordIds = q.wordIds as number[];
  if (!wordIds || wordIds.length === 0) return;

  const questionContent = q.questionContent as any;
  if (!questionContent?.questions || !Array.isArray(questionContent.questions)) return;

  const lastAnswer = (q.lastAnswer as Record<string, unknown>) ?? {};
  const gradingResult = (q.gradingResult as any[]) ?? [];

  // 加载所有 wordIds 对应的 Word，建立 text.toLowerCase() → wordId 映射
  const words = await prisma.word.findMany({
    where: { id: { in: wordIds } },
    select: { id: true, text: true },
  });
  const textToWordId = new Map<string, number>();
  for (const w of words) {
    textToWordId.set(w.text.toLowerCase(), w.id);
  }

  // 已知 wordIds 集合（用于校验反推的 wordId 是否在题目词池内）
  const wordIdSet = new Set(wordIds);

  // 对每道小题，反推 wordId 和 quality
  const updates: Array<{ wordId: number; quality: number }> = [];

  for (let i = 0; i < questionContent.questions.length; i++) {
    const subQuestion = questionContent.questions[i];
    if (!subQuestion) continue;

    // 1. 反推 wordId
    const wordId = inferWordId(questionType, subQuestion, textToWordId, wordIdSet);
    if (wordId == null) continue;  // 无法反推，跳过

    // 2. 反推 quality
    const grade = inferSubGrade(questionType, i, subQuestion, lastAnswer, gradingResult);
    const quality = gradeResultToQuality(questionType, grade);
    if (quality == null) continue;  // 无法判分，跳过（放弃视为 quality=1，不会为 null）

    updates.push({ wordId, quality });
  }

  if (updates.length === 0) return;

  if (readStudyQuestion(q.studyQueue)) {
    await prisma.$transaction(async tx => {
      await lockStudyUser(tx, user.userId);
      const current = await tx.questionQueue.findUniqueOrThrow({ where: { id: q.id } });
      const study = readStudyQuestion(current.studyQueue);
      const attempt = q.answeredAt?.toISOString() ?? q.updatedAt.toISOString();
      const currentAttempt = current.answeredAt?.toISOString() ?? current.updatedAt.toISOString();
      if (!study || current.status !== 'ANSWERED' || currentAttempt !== attempt || study.gradedAt === attempt) return;
      await updateStudyProgress(tx, user.userId, study, updates.map(({ wordId, quality }) => ({ wordId, correct: quality >= 3 })), new Date());
      await tx.questionQueue.update({ where: { id: q.id }, data: { studyQueue: asStudyJson({ ...study, gradedAt: attempt }) } });
    });
    return;
  }

  // 历史题目与关闭队列时继续使用原有的即时复习记录。
  await prisma.$transaction(async (tx) => {
    // 遗忘权重 f(t) 以「答题时间」为基准，而不是题目生成/批改完成时间。
    // answeredAt 在用户提交答案时写入；缺失时（历史数据/异常）回退到当前时间。
    const now = q.answeredAt ?? new Date();

    // 一次查所有需要更新的 state
    const existingStates = await tx.wordReviewState.findMany({
      where: {
        userId: user.userId,
        wordId: { in: updates.map((u) => u.wordId) },
      },
    });
    const stateMap = new Map(existingStates.map((s) => [s.wordId, s]));

    // 收集需要 upsert 的数据
    const upserts = updates.map(({ wordId, quality }) => {
      const existing = stateMap.get(wordId);
      const prevState = existing
        ? {
            repetitions: existing.repetitions,
            ef: existing.ef,
            interval: existing.interval,
          }
        : sm2InitState();

      const newState = sm2Update(prevState, quality);

      const newErrorCount =
        quality >= 3
          ? decayErrorCount(existing?.errorCount ?? 1)
          : clampErrorCount((existing?.errorCount ?? 1) + 1);

      return {
        userId: user.userId,
        wordId,
        repetitions: newState.repetitions,
        ef: newState.ef,
        interval: newState.interval,
        errorCount: newErrorCount,
        totalReviews: (existing?.totalReviews ?? 0) + 1,
        correctReviews: (existing?.correctReviews ?? 0) + (quality >= 3 ? 1 : 0),
        lastReviewedAt: now,
      };
    });

    // 批量 upsert
    for (const data of upserts) {
      await tx.wordReviewState.upsert({
        where: {
          userId_wordId: { userId: data.userId, wordId: data.wordId },
        },
        update: {
          repetitions: data.repetitions,
          ef: data.ef,
          interval: data.interval,
          errorCount: data.errorCount,
          totalReviews: data.totalReviews,
          correctReviews: data.correctReviews,
          lastReviewedAt: data.lastReviewedAt,
        },
        create: data,
      });
    }
  });
}

/**
 * 单词卡片「会 / 不会」：队列中每张核心词卡只记一次；旧练习即时更新。
 */
export async function recordWordCardReview(wordId: number, known: boolean, questionId?: string) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const word = await prisma.word.findUnique({
    where: { id: wordId },
    select: { userId: true },
  });
  if (!word || word.userId !== user.userId) throw new Error('无权访问此单词');

  const quality = known ? 5 : 1;
  const now = new Date();

  const saved = await prisma.$transaction(async (tx) => {
    if (questionId) {
      await lockStudyUser(tx, user.userId);
      const question = await tx.questionQueue.findFirst({ where: { id: questionId, userId: user.userId, questionType: 'word-card' } });
      if (!question) throw new Error('单词卡片不存在');
      const study = readStudyQuestion(question.studyQueue);
      if (study) {
        if (!study.selections.some(entry => entry.wordId === wordId)) {
          return { known, state: null }; // 关联词不是队列中的考察词
        }
        const previous = study.cardMarks?.[wordId];
        if (previous === undefined) {
          await updateStudyProgress(tx, user.userId, study, [{ wordId, correct: known }], now);
          await tx.questionQueue.update({ where: { id: questionId }, data: {
            studyQueue: asStudyJson({ ...study, cardMarks: { ...study.cardMarks, [wordId]: known } }),
          } });
        }
        const state = await tx.wordReviewState.findUnique({ where: { userId_wordId: { userId: user.userId, wordId } } });
        return { known: previous ?? known, state };
      }
    }
    const existing = await tx.wordReviewState.findUnique({
      where: { userId_wordId: { userId: user.userId, wordId } },
    });

    const prevState = existing
      ? { repetitions: existing.repetitions, ef: existing.ef, interval: existing.interval }
      : sm2InitState();
    const newState = sm2Update(prevState, quality);

    const newErrorCount = known
      ? decayErrorCount(existing?.errorCount ?? 1)
      : clampErrorCount((existing?.errorCount ?? 1) + 1);

    const state = await tx.wordReviewState.upsert({
      where: { userId_wordId: { userId: user.userId, wordId } },
      update: {
        repetitions: newState.repetitions,
        ef: newState.ef,
        interval: newState.interval,
        errorCount: newErrorCount,
        totalReviews: (existing?.totalReviews ?? 0) + 1,
        correctReviews: (existing?.correctReviews ?? 0) + (known ? 1 : 0),
        lastReviewedAt: now,
      },
      create: {
        userId: user.userId,
        wordId,
        repetitions: newState.repetitions,
        ef: newState.ef,
        interval: newState.interval,
        errorCount: newErrorCount,
        totalReviews: 1,
        correctReviews: known ? 1 : 0,
        lastReviewedAt: now,
      },
    });
    return { known, state };
  });

  return {
    known: saved.known,
    interval: saved.state?.interval,
    lastReviewedAt: saved.state?.lastReviewedAt?.toISOString(),
  };
}

/**
 * 从小题内容反推对应的 wordId
 */
function inferWordId(
  questionType: QuestionType,
  subQuestion: any,
  textToWordId: Map<string, number>,
  wordIdSet: Set<number>
): number | null {
  let text: string | undefined;

  switch (questionType) {
    case 'fill-blank':
      // questionContent.questions[i] = { sentence, answer, originalWord? }
      // 优先用 originalWord（form-change 模式下 answer 是变形）
      text = subQuestion.originalWord || subQuestion.answer;
      break;

    case 'definition-fill-blank':
      // questionContent.questions[i] = { definition, answer }
      text = subQuestion.answer;
      break;

    case 'translate':
      // questionContent.questions[i] = { id, chinese, referenceAnswers, keyWords }
      text = (subQuestion.keyWords && subQuestion.keyWords[0]) || undefined;
      break;

    case 'meaning-select':
    case 'meaning-select-en':
      // questionContent.questions[i] = { id, word, options, correctAnswer }
      text = subQuestion.word;
      break;

    case 'word-select-translate':
    case 'word-card':
    default:
      // 无法精确反推 wordId
      return null;
  }

  if (!text || typeof text !== 'string') return null;

  const wordId = textToWordId.get(text.toLowerCase());
  if (wordId == null || !wordIdSet.has(wordId)) return null;

  return wordId;
}

/**
 * 从小题内容 + lastAnswer + gradingResult 反推 SubQuestionGrade
 */
function inferSubGrade(
  questionType: QuestionType,
  index: number,
  subQuestion: any,
  lastAnswer: Record<string, unknown>,
  gradingResult: any[]
): SubQuestionGrade {
  // 用户答案：lastAnswer 可能用数字 key 或 index 序号
  const userAnswer = (lastAnswer[index] as string) ?? (lastAnswer[subQuestion.id] as string) ?? '';

  switch (questionType) {
    case 'fill-blank':
    case 'definition-fill-blank': {
      const abandoned = !userAnswer.trim();
      if (abandoned) return { abandoned: true };
      const standard = subQuestion.answer as string;
      if (questionType === 'fill-blank') {
        // 选词填空：优先采用批改时 AI 复核过的结论（允许同一词根的其它合法词形），
        // 老数据没有该字段时回退到精确匹配。
        const grade = gradingResult.find((g) => g.questionId === index);
        if (grade && typeof grade.isCorrect === 'boolean') return { isCorrect: grade.isCorrect };
        return { isCorrect: userAnswer.trim() === standard };
      }
      return { isCorrect: userAnswer.trim().toLowerCase() === standard.toLowerCase() };
    }

    case 'meaning-select':
    case 'meaning-select-en': {
      const abandoned = !userAnswer.trim();
      if (abandoned) return { abandoned: true };
      const isCorrect = userAnswer === subQuestion.correctAnswer;
      return { isCorrect };
    }

    case 'translate':
    case 'word-select-translate': {
      // 用 gradingResult 里的 score（来自 AI 批改）
      // gradingResult[i] 的 questionId 通常是 subQuestion.id（translate）或 index
      const grade = gradingResult.find(
        (g) => g.questionId === subQuestion.id || g.questionId === index
      );
      if (!grade) return { abandoned: !userAnswer.trim() };
      return {
        score: grade.score,
        maxScore: grade.maxScore,
        abandoned: !userAnswer.trim() && grade.score == null,
      };
    }

    case 'word-card':
    default:
      return { abandoned: true };
  }
}

/**
 * 获取用户的复习统计（用于 UI 展示）
 * 内部从 getAuthUser 拿 userId，无需调用方传
 */
export async function getReviewStats(): Promise<{
  due: number;
  newWords: number;
  total: number;
  errorTotal: number;
}> {
  const user = await getAuthUser();
  if (!user) return { due: 0, newWords: 0, total: 0, errorTotal: 0 };
  const userId = user.userId;

  // 应用「一键复习范围设置」：custom 时只统计所选单词本内的单词
  const scope = await loadReviewSettings();
  const scopedWordbookIds = scope.mode === 'custom' ? scope.wordbookIds : null;
  const wordWhere = {
    userId,
    ...(scopedWordbookIds
      ? { wordbooks: { some: { wordbookId: { in: scopedWordbookIds } } } }
      : {}),
  };

  // 总词数
  const total = await prisma.word.count({ where: wordWhere });

  // 有复习状态的词数
  const reviewedCount = await prisma.wordReviewState.count({
    where: { userId, word: wordWhere },
  });

  // 新词数 = 总词数 - 已复习词数
  const newWords = Math.max(0, total - reviewedCount);

  // 和队列补词一致：距上次复习满一个复习间隔才算到期。
  const now = new Date();
  const allStates = await prisma.wordReviewState.findMany({
    where: { userId, word: wordWhere },
    select: { lastReviewedAt: true, interval: true, errorCount: true },
  });

  let due = 0;
  let errorTotal = 0;
  for (const s of allStates) {
    if (!s.lastReviewedAt) continue;
    if (elapsedRatio(s, now) >= 1) {
      due++;
    }
    errorTotal += s.errorCount;
  }

  return { due, newWords, total, errorTotal };
}

/**
 * 获取单个词的复习状态
 */
export async function getWordReviewState(
  wordId: number
): Promise<{
  repetitions: number;
  ef: number;
  interval: number;
  errorCount: number;
  totalReviews: number;
  correctReviews: number;
  lastReviewedAt: Date | null;
} | null> {
  const user = await getAuthUser();
  if (!user) return null;

  return prisma.wordReviewState.findUnique({
    where: {
      userId_wordId: { userId: user.userId, wordId },
    },
    select: {
      repetitions: true,
      ef: true,
      interval: true,
      errorCount: true,
      totalReviews: true,
      correctReviews: true,
      lastReviewedAt: true,
    },
  });
}

/**
 * 批量获取多个词的复习状态（用于单词列表展示到期徽章）
 */
export async function getBatchReviewStates(
  wordIds: number[]
): Promise<Array<{ wordId: number; lastReviewedAt: Date | null; interval: number; errorCount: number; ef: number; repetitions: number }>> {
  const user = await getAuthUser();
  if (!user) return [];

  const states = await prisma.wordReviewState.findMany({
    where: {
      userId: user.userId,
      wordId: { in: wordIds },
    },
    select: {
      wordId: true,
      lastReviewedAt: true,
      interval: true,
      errorCount: true,
      ef: true,
      repetitions: true,
    },
  });

  return states;
}
