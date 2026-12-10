'use server';

import { prisma } from '@/lib/db';
import { getAuthUser } from '../auth';
import { QuestionType } from '@/types/word';
import { Meaning } from '@/types/dict';
import { normalizeMeanings } from '@/lib/meanings';
import { callOpenAI, parseThinkingContent } from '@/lib/openai';
import { aiQueue } from '@/lib/ai-queue';
import { startAIProgress, setAIProgress, getAIProgress } from '@/lib/ai-progress';
import { extractJSONFromAIContent, embedGenerationOptions, extractGenerationOptions } from './shared-utils';
import { recordReviewFromQuestion } from '@/actions/review';
import { query as queryDict } from '@/lib/dict/query';

/**
 * 鉴权+所有权检查辅助函数，消除重复的 getAuthUser + findUnique + 权限校验样板代码
 */
async function getAuthenticatedQuestion(questionId: string) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');
  const q = await prisma.questionQueue.findUnique({ where: { id: questionId } });
  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');
  return { user, question: q };
}


/**
 * Fetch words and enrich with all user-specific information.
 * Used by all question-type-specific Server Actions.
 *
 * Returns:
 * - id: 单词 ID
 * - text: 单词文本
 * - meanings: 用户不熟悉的释义列表
 * - tags: 用户添加的标签列表（包含标签 ID、名称、颜色）
 * - relatedWords: 关联词列表（包含关联词文本和关联类型：一词多义/不同形式）
 */
export async function fetchEnrichedWords(wordIds: number[]) {
  const words = await prisma.word.findMany({
    where: { id: { in: wordIds } },
    include: {
      wordTags: { include: { tag: true } },
    },
  });

  const allTexts = words.map(w => w.text);
  const allTextsLower = new Set(allTexts.map(t => t.toLowerCase()));
  // 关联关系（容易混淆 / 不同形式）本质对称，读取时同时纳入两个方向
  const allRelated = await prisma.relatedWord.findMany({
    where: {
      OR: [
        { wordText: { in: allTexts } },
        { relatedText: { in: allTexts } },
      ],
    },
  });

  const relatedByWordText = new Map<string, { relatedText: string; type: string }[]>();
  const seenRelated = new Set<string>();
  const pushRelated = (key: string, text: string, type: string) => {
    const dedupeKey = `${key}\u0000${text.toLowerCase()}\u0000${type}`;
    if (seenRelated.has(dedupeKey)) return;
    seenRelated.add(dedupeKey);
    if (!relatedByWordText.has(key)) {
      relatedByWordText.set(key, []);
    }
    relatedByWordText.get(key)!.push({ relatedText: text, type });
  };
  for (const rw of allRelated) {
    const wordKey = rw.wordText.toLowerCase();
    const relatedKey = rw.relatedText.toLowerCase();
    if (allTextsLower.has(wordKey)) pushRelated(wordKey, rw.relatedText, rw.type);
    if (allTextsLower.has(relatedKey)) pushRelated(relatedKey, rw.wordText, rw.type);
  }

  return words.map((w) => ({
    id: w.id,
    text: w.text,
    meanings: normalizeMeanings(w.meanings),
    tags: w.wordTags.map((wt) => ({
      id: wt.tag.id,
      name: wt.tag.name,
      colorId: wt.tag.colorId,
    })),
    relatedWords: (relatedByWordText.get(w.text.toLowerCase()) || []).map((rw) => ({
      text: rw.relatedText,
      type: rw.type,
    })),
  }));
}

/**
 * Load all question questions for the current user.
 */
export async function loadQuestionQueue() {
  const user = await getAuthUser();
  if (!user) return [];

  const questions = await prisma.questionQueue.findMany({
    where: { userId: user.userId },
    orderBy: { createdAt: 'desc' },
  });

  return questions.map((q) => ({
    id: q.id,
    questionType: q.questionType as QuestionType,
    status: q.status,
    questionContent: (q.questionContent as Record<string, unknown> | undefined) ?? undefined,
    lastAnswer: (q.lastAnswer as Record<string, unknown> | undefined) ?? undefined,
    wordIds: q.wordIds,
    relatedWordEntries: ((q.relatedWordEntries as object[] | null) ?? []).filter((e: any) => !e?._genOptions),
    createdAt: q.createdAt.toISOString(),
    updatedAt: q.updatedAt.toISOString(),
  }));
}

/**
 * Enqueue a new question into the database for the current user.
 */
export async function enqueueQuestion(
  questionContent: object,
  questionType: QuestionType,
  wordIds: number[],
  initialStatus?: 'GENERATED' | 'ANSWERED'
) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  if (!questionContent || !questionType || !wordIds?.length) {
    throw new Error('缺少题目内容、类型或单词列表');
  }

  const question = await prisma.questionQueue.create({
    data: {
      userId: user.userId,
      questionType: questionType as any,
      status: initialStatus || 'GENERATED',
      questionContent,
      wordIds,
    },
  });

  return {
    id: question.id,
    questionType: question.questionType as QuestionType,
    status: question.status,
    questionContent,
    wordIds,
    createdAt: question.createdAt.toISOString(),
    updatedAt: question.updatedAt.toISOString(),
  };
}

/**
 * Enqueue a pending question with GENERATING status.
 * This is used before the AI call to reserve the slot.
 */
export async function enqueuePendingQuestion(
  questionType: QuestionType,
  wordIds: number[],
  relatedWordEntries?: object[]
) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  if (!questionType || !wordIds?.length) {
    throw new Error('缺少题目类型或单词列表');
  }

  const question = await prisma.questionQueue.create({
    data: {
      userId: user.userId,
      questionType: questionType as any,
      status: 'GENERATING',
      wordIds,
      relatedWordEntries: relatedWordEntries && relatedWordEntries.length > 0 ? relatedWordEntries as any : undefined,
    },
  });

  return {
    id: question.id,
    questionType: question.questionType as QuestionType,
    status: question.status,
    questionContent: null as null | undefined,
    wordIds,
    relatedWordEntries: relatedWordEntries || [],
    createdAt: question.createdAt.toISOString(),
    updatedAt: question.updatedAt.toISOString(),
  };
}

/**
 * Update a generating question with AI-generated content.
 */
export async function updateQuestionWithContent(
  questionId: string,
  questionContent: object,
  questionType: QuestionType,
  wordIds: number[]
) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');
  if (q.status !== 'GENERATING') throw new Error('题目状态不允许更新');

  const updated = await prisma.questionQueue.update({
    where: { id: questionId },
    data: {
      questionType: questionType as any,
      status: 'GENERATED',
      questionContent,
      wordIds,
    },
  });

  return {
    id: updated.id,
    questionType: updated.questionType as QuestionType,
    status: updated.status,
    questionContent,
    wordIds,
    createdAt: updated.createdAt.toISOString(),
    updatedAt: updated.updatedAt.toISOString(),
  };
}

/**
 * Submit an answer for a question.
 */
export async function submitAnswer(questionId: string, answers: Record<string, unknown>) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  if (!answers) throw new Error('缺少作答内容');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');
  if (q.status !== 'GENERATED' && q.status !== 'GRADING' && q.status !== 'ANSWERED' && q.status !== 'GRADING_FAILED') throw new Error('题目尚未生成完毕或已作答');

  const updated = await prisma.questionQueue.update({
    where: { id: questionId },
    data: {
      lastAnswer: answers as any,
      status: 'GRADING',
      // 记录答题时间：遗忘权重 f(t) 的基准时间（而不是生成/批改时间）
      answeredAt: new Date(),
    },
  });

  return updated;
}

/**
 * Load a single question by ID.
 */
export async function loadQuestionById(questionId: string) {
  const { question: q } = await getAuthenticatedQuestion(questionId);

  return {
    id: q.id,
    questionType: q.questionType as QuestionType,
    status: q.status,
    questionContent: (q.questionContent as Record<string, unknown> | undefined) ?? undefined,
    gradingResult: (q.gradingResult as GradeResult[] | null) ?? null,
    lastAnswer: (q.lastAnswer as Record<string, unknown> | undefined) ?? undefined,
    wordIds: q.wordIds,
    relatedWordEntries: ((q.relatedWordEntries as object[] | null) ?? []).filter((e: any) => !e?._genOptions),
    createdAt: q.createdAt.toISOString(),
    updatedAt: q.updatedAt.toISOString(),
  };
  }
  
  /**
   * Mark a GENERATING question as FAILED.
   */
  export async function markQuestionAsFailed(questionId: string) {
  await getAuthenticatedQuestion(questionId);
  return prisma.questionQueue.update({
    where: { id: questionId },
    data: { status: 'FAILED' as any, questionContent: null as any },
  });
}

/**
 * 批改结果类型定义.
 */
export interface GradeResult {
  questionId: number;
  isCorrect?: boolean;
  score?: number;
  maxScore?: number;
  feedback?: string;
  standardAnswer: string;
}

/**
 * Save grading results to DB so they can be loaded later without re-grading.
 */
export async function saveGradingResult(questionId: string, results: GradeResult[]) {
  await getAuthenticatedQuestion(questionId);
  await prisma.questionQueue.update({
    where: { id: questionId },
    data: { gradingResult: results as any },
  });
}

/**
 * Load cached grading results from DB (for already-answered questions).
 * Returns null if no cached results exist.
 */
export async function loadGradingResult(questionId: string): Promise<GradeResult[] | null> {
  const { question: q } = await getAuthenticatedQuestion(questionId);
  const gradingResult = q.gradingResult as any;
  if (!gradingResult || !Array.isArray(gradingResult)) return null;
  return gradingResult as GradeResult[];
}

/**
 * Mark a GRADING question as ANSWERED after grading is complete.
 * 同时触发单词复习状态更新（遗忘曲线 + 错误权重）。
 * 复习状态更新失败不影响主流程。
 */
export async function markQuestionAsAnswered(questionId: string) {
  await getAuthenticatedQuestion(questionId);
  const updated = await prisma.questionQueue.update({
    where: { id: questionId },
    data: { status: 'ANSWERED' },
  });

  // 触发复习状态更新（异步，失败不阻塞主流程）
  try {
    await recordReviewFromQuestion(questionId);
  } catch (e) {
    console.error('更新单词复习状态失败:', e);
  }

  return updated;
}

/**
 * Mark a GRADING question as GRADING_FAILED when grading encounters an error.
 */
export async function markQuestionAsGradingFailed(questionId: string) {
  await getAuthenticatedQuestion(questionId);
  return prisma.questionQueue.update({
    where: { id: questionId },
    data: { status: 'GRADING_FAILED' },
  });
}

/**
 * AI 批量批改选词填空答案.
 * 为每道题生成 AI 点评，包括翻译和解释。
 */
export async function gradeFillBlankAnswerBatch(
  questionId: string,
  answers: Record<number, string>
): Promise<GradeResult[]> {
  const progressKey = `grade-${questionId}`;
  // 仅在没有进行中的进度时初始化，避免重复触发批改时把进度重置回起点
  const existingProgress = getAIProgress(progressKey);
  if (!existingProgress || existingProgress.done) {
    startAIProgress(progressKey, '正在准备批改...', 3);
  }
  return new Promise((resolve, reject) => {
    aiQueue.addTask(`grade-${questionId}`, async () => {
      try {
        const results = await doGradeFillBlankAnswerBatch(questionId, answers);
        resolve(results);
      } catch (error) {
        reject(error);
      }
    });
  });
}

interface FillBlankGradeItem {
  sentence?: string;
  /** 词义填空的题目字段（英文释义），与 sentence 二选一 */
  definition?: string;
  answer: string;
  originalWord?: string;
}

/** 构造选词填空 / 词义填空单题的点评 prompt，供正常批改与补点评共用。 */
function buildFillBlankGradingPrompts(
  questionType: string,
  question: FillBlankGradeItem,
  userAnswer: string,
): { systemPrompt: string; userPrompt: string; judgeWithAI: boolean; exactMatch: boolean } {
  const exactMatch = userAnswer === question.answer;
  if (questionType === 'definition-fill-blank') {
    return {
      exactMatch,
      judgeWithAI: false,
      systemPrompt: `你是一位专业的英语老师。请根据英文释义、标准答案单词和用户答案，生成一句点评。

## 点评要求：
- 解释这个单词的含义和用法（包括词性、常见语境、搭配等）
- 可以补充说明这个释义的关键特征
- 如果用户答对了，肯定用户的理解并简要说明单词特点
- 如果用户答错了，解释为什么用户错了（可能的原因：词义混淆、拼写错误、形近词干扰等）
- 点评要简洁明了，1-2 句话即可
- feedback 必须是非空的中文点评，不能返回空字符串

## 重要：
- 在生成点评之前，请先用 <reason> 和 </reason> 标签包裹你的思考过程
- 思考内容包括：释义分析、答案单词分析、用户答案分析
- 在 </reason> 之后再输出最终的 JSON 答案
- JSON 格式：{"feedback": "点评内容"}
- 只返回 JSON，不要其他文字`,
      userPrompt: `英文释义：${question.definition ?? question.sentence ?? ''}
标准答案单词：${question.answer}
用户答案：${userAnswer}
是否正确：${exactMatch ? '正确' : '错误'}`,
    };
  }

  return {
    exactMatch,
    judgeWithAI: true,
    systemPrompt: `你是一位专业的英语老师。请判断用户答案是否可接受，并生成一句点评。

## 判分要求（最重要）：
- 用户答案与标准答案完全一致（忽略首尾空格）时，判为正确。
- 用户答案与标准答案不同时，只有同时满足以下条件才判为正确：
  1. 它是标准答案对应单词的另一种正确词形（同一词根的时态、单复数、词性等变化），而不是另一个单词；
  2. 把它填入句子后，句子在语法和语义上都成立；
  3. 题目句子本身没有排除这种词形（例如句中已有明确的时间线索）。
- 如果题目句子缺少明确的时间/语境线索，用户的词形与标准答案不同但在语法上同样成立，应判为正确，并在点评中说明「本题句子存在歧义，两种形式都成立」。
- 不同单词（即使意思相近）、拼写错误、填入后语法不成立的词形，判为错误。

## 点评要求：
- 至少需要翻译这句话（中文）
- 解释为什么用这个词（包括词性、语境、搭配等）
- 如果判为错误，还需要解释为什么用户错了（可能的原因：词义混淆、语法错误、语境理解偏差等）
- 如果判为正确但词形与标准答案不同，要说明用户的词形为什么成立，以及标准答案采用的是哪种形式
- 点评必须只依据题目句子中实际出现的词句，不得虚构句子中没有的时间状语或语境
- 点评要简洁明了，1-2 句话即可
- feedback 必须是非空的中文点评，不能返回空字符串

## 重要：
- 在生成点评之前，请先用 <reason> 和 </reason> 标签包裹你的思考过程
- 思考内容包括：句子分析、答案分析、用户答案分析
- 在 </reason> 之后再输出最终的 JSON 答案
- JSON 格式：{"isCorrect": true, "feedback": "点评内容"}
- 只返回 JSON，不要其他文字`,
    userPrompt: `题目句子：${question.sentence ?? question.definition ?? ''}
标准答案：${question.answer}${question.originalWord && question.originalWord !== question.answer ? `（原词：${question.originalWord}）` : ''}
用户答案：${userAnswer}`,
  };
}

/**
 * 单题点评：AI 返回空 feedback / 解析失败时再要一次，仍为空则用可读的兜底句，
 * 确保每道题都有可见的解析，而不是留下空白的「AI 点评」。
 */
async function gradeFillBlankItem(
  questionType: string,
  question: FillBlankGradeItem,
  index: number,
  userAnswer: string,
): Promise<{ result: GradeResult; ok: boolean }> {
  const { systemPrompt, userPrompt, judgeWithAI, exactMatch } = buildFillBlankGradingPrompts(
    questionType,
    question,
    userAnswer,
  );
  const failureResult = (feedback: string): GradeResult => ({
    questionId: index,
    standardAnswer: question.answer,
    ...(judgeWithAI ? { isCorrect: exactMatch } : {}),
    feedback,
  });

  const tryOnce = async (prompt: string) => {
    const result = await callOpenAI(systemPrompt, {
      prompt,
      timeout: 180000,
    });
    const content = result?.content?.trim();
    if (!content) return null;
    try {
      return extractJSONFromAIContent(content, ['feedback']) as {
        feedback?: unknown;
        isCorrect?: boolean | string;
      };
    } catch (e) {
      console.error('JSON 解析失败，原始内容:', content.substring(0, 500));
      return null;
    }
  };

  let parsed: { feedback?: unknown; isCorrect?: boolean | string } | null = null;
  try {
    parsed = await tryOnce(userPrompt);
  } catch (apiError) {
    console.error('AI 点评 API 调用失败:', apiError);
    return { result: failureResult('AI 点评生成失败，请稍后点「重新批改」重试。'), ok: false };
  }

  const readFeedback = (value: { feedback?: unknown } | null): string =>
    typeof value?.feedback === 'string' ? value.feedback.trim() : '';

  if (!readFeedback(parsed)) {
    // 有些模型在「答案完全正确」时会返回 {"feedback": ""}；再明确要求一次非空点评。
    try {
      parsed = await tryOnce(
        `${userPrompt}

上一次返回的 feedback 是空字符串。请必须返回非空的中文点评（至少 15 个汉字），按要求的 JSON 格式输出。`,
      );
    } catch (apiError) {
      console.error('AI 空点评重试失败:', apiError);
    }
  }

  const feedback = readFeedback(parsed);
  if (!feedback) {
    // 重试仍为空：仍然给用户一句能看懂的解析，不能留空。
    const fallback = userAnswer
      ? `本题标准答案为 ${question.answer}。你的答案「${userAnswer}」与标准答案${exactMatch ? '一致' : '不一致'}，请对照题目句子理解该词在句中的用法。`
      : `本题标准答案为 ${question.answer}，你没有作答。请对照题目句子理解该词在句中的用法。`;
    console.warn('[fill-blank] AI 未返回有效点评，使用兜底解析:', question.answer);
    // 兜底解析本身就足以展示，不能因此把整题标记成「批改失败」。
    return { result: failureResult(fallback), ok: true };
  }

  const acceptedByAI =
    judgeWithAI && (parsed?.isCorrect === true || parsed?.isCorrect === 'true');
  return {
    ok: true,
    result: {
      questionId: index,
      standardAnswer: question.answer,
      ...(judgeWithAI ? { isCorrect: exactMatch || acceptedByAI } : {}),
      feedback,
    },
  };
}

async function doGradeFillBlankAnswerBatch(
  questionId: string,
  answers: Record<number, string>
): Promise<GradeResult[]> {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');
  if (q.status !== 'GRADING' && q.status !== 'ANSWERED' && q.status !== 'GRADING_FAILED') throw new Error('题目状态不允许批改');

  const questionContent = q.questionContent as any;
  if (!questionContent?.questions) {
    throw new Error('题目内容不完整');
  }

  const questions: Array<{
    sentence: string;
    answer: string;
    originalWord?: string;
  }> = Array.isArray(questionContent.questions)
    ? questionContent.questions
    : [];

  const results: GradeResult[] = [];
  let gradingSuccess = true;

  // 获取题目类型，用于区分不同题型的批改逻辑
  const questionType = q.questionType as string;

  const progressKey = `grade-${questionId}`;
  setAIProgress(progressKey, { percent: 5, stage: '正在读取题目...', total: questions.length, current: 0 });

  for (let i = 0; i < questions.length; i++) {
    setAIProgress(progressKey, {
      percent: Math.round((i / Math.max(1, questions.length)) * 85) + 5,
      stage: `AI 正在批改第 ${i + 1}/${questions.length} 题...`,
      current: i + 1,
      total: questions.length,
    });
    const question = questions[i];
    const userAnswer = answers[i]?.trim() || '';
    const graded = await gradeFillBlankItem(questionType, question, i, userAnswer);
    if (!graded.ok) gradingSuccess = false;
    results.push(graded.result);
  }

  setAIProgress(progressKey, { percent: 92, stage: '正在保存批改结果...' });

  try {
    await saveGradingResult(questionId, results);
  } catch (e) {
    console.error('保存批改结果失败:', e);
    gradingSuccess = false;
  }

  if (gradingSuccess) {
    try {
      await markQuestionAsAnswered(questionId);
    } catch (e) {
      console.error('更新题目状态为已作答失败:', e);
    }
    setAIProgress(progressKey, { percent: 100, stage: '批改完成', done: true });
  } else {
    try {
      await markQuestionAsGradingFailed(questionId);
    } catch (e) {
      console.error('更新题目状态为批改失败失败:', e);
    }
    setAIProgress(progressKey, { percent: 100, stage: '批改失败', done: true });
  }

  return results;
}

/**
 * 为已保存但缺少 AI 点评的题目补生成点评。
 * 用于修复历史数据：旧版本可能在 feedback 为空时仍把结果写库，
 * 页面因此只显示题目、不显示「AI 点评」。只补空项，不改动已有点评。
 */
export async function regradeMissingFeedback(questionId: string): Promise<GradeResult[] | null> {
  const user = await getAuthUser();
  if (!user) return null;

  const q = await prisma.questionQueue.findUnique({ where: { id: questionId } });
  if (!q) return null;
  if (q.userId !== user.userId) return null;
  if (q.status !== 'ANSWERED' && q.status !== 'GRADING_FAILED') return null;

  const content = q.questionContent as any;
  const questions: FillBlankGradeItem[] = Array.isArray(content?.questions) ? content.questions : [];
  const saved = q.gradingResult as GradeResult[] | null;
  if (!Array.isArray(saved) || saved.length === 0) return null;

  const missing = saved.filter(item => !item?.feedback || !String(item.feedback).trim());
  if (missing.length === 0) return null;

  const lastAnswer = (q.lastAnswer as Record<string, unknown> | null) ?? {};
  const questionType = q.questionType as string;
  let changed = false;
  const results = [...saved];

  for (const item of missing) {
    const index = Number(item.questionId);
    const question = questions[index];
    if (!question) continue;
    const userAnswer = String(lastAnswer[index] ?? '').trim();
    const graded = await gradeFillBlankItem(questionType, question, index, userAnswer);
    const at = results.findIndex(r => Number(r.questionId) === index);
    if (at >= 0) {
      results[at] = { ...results[at], ...graded.result };
      changed = true;
    }
  }

  if (!changed) return null;
  await saveGradingResult(questionId, results);
  return results;
}

/**
 * AI 批量批改翻译句子答案（统一提交模式）.
 * 如果用户放弃了某道题（空答案），只返回标准答案不评分.
 * 放弃的题目在 recordReviewFromQuestion 中视为 quality=1（错误），会更新遗忘曲线.
 */
export async function gradeTranslateAnswerBatch(
  questionId: string,
  answers: Record<number, string>
): Promise<GradeResult[]> {
  const progressKey = `grade-${questionId}`;
  // 仅在没有进行中的进度时初始化，避免重复触发批改时把进度重置回起点
  const existingProgress = getAIProgress(progressKey);
  if (!existingProgress || existingProgress.done) {
    startAIProgress(progressKey, '正在准备批改...', 3);
  }
  return new Promise((resolve, reject) => {
    aiQueue.addTask(`grade-${questionId}`, async () => {
      try {
        const results = await doGradeTranslateAnswerBatch(questionId, answers);
        resolve(results);
      } catch (error) {
        reject(error);
      }
    });
  });
}

async function doGradeTranslateAnswerBatch(
  questionId: string,
  answers: Record<number, string>
): Promise<GradeResult[]> {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');
  if (q.status !== 'GRADING' && q.status !== 'ANSWERED' && q.status !== 'GRADING_FAILED') throw new Error('题目状态不允许批改');

  const questionContent = q.questionContent as any;
  if (!questionContent?.questions) {
    throw new Error('题目内容不完整');
  }

  const questions: Array<{
    id: number;
    chinese: string;
    referenceAnswers: string;
    keyWords: string[];
  }> = Array.isArray(questionContent.questions)
    ? questionContent.questions.map((item: any) => ({
        id: item.id,
        chinese: item.chinese,
        referenceAnswers: item.referenceAnswers,
        keyWords: item.keyWords || [],
      }))
    : [];

  const results: GradeResult[] = [];

  let gradingSuccess = true;

  const progressKey = `grade-${questionId}`;
  setAIProgress(progressKey, { percent: 5, stage: '正在读取题目...', total: questions.length, current: 0 });

  for (let qi = 0; qi < questions.length; qi++) {
    const question = questions[qi];
    setAIProgress(progressKey, {
      percent: Math.round((qi / Math.max(1, questions.length)) * 85) + 5,
      stage: `AI 正在批改第 ${qi + 1}/${questions.length} 题...`,
      current: qi + 1,
      total: questions.length,
    });
    const userAnswer = answers[question.id]?.trim() || '';
    const isAbandoned = !userAnswer;

    if (isAbandoned) {
      // 放弃的题目，只返回标准答案
      results.push({
        questionId: question.id,
        standardAnswer: question.referenceAnswers,
      });
      continue;
    }

    // 正常作答，AI 评分
    const systemPrompt = `你是一位英语翻译批改老师。请根据中文原句、参考答案、必用关键词，对学生输入的英文翻译进行评分。

## 评分规则：
- 满分 10 分
- 评估翻译准确度（语义是否传达正确）、语法正确性、是否使用了必用单词
- 给出简短评语（中文，2-3 句话）

## 重要：
- 在生成批改之前，请先用 <reason> 和 </reason> 标签包裹你的思考过程
- 思考内容包括：学生答案分析、语法错误、词汇使用、评分理由
- 在 </reason> 之后再输出最终的 JSON 答案
- JSON 格式：{"score": 8, "maxScore": 10, "feedback": "简短评语", "standardAnswer": "参考答案"}
- 只返回 JSON，不要其他文字。确保 score 和 maxScore 是数字，不能是 "int" 或 "number" 等类型名。`;

    const userPrompt = `中文：${question.chinese}
参考：${question.referenceAnswers}
必用：${question.keyWords.length > 0 ? question.keyWords.join(', ') : '无'}
学生：${userAnswer}`;

    console.log(systemPrompt, userPrompt);

    let result: Awaited<ReturnType<typeof callOpenAI>>;
    try {
      result = await callOpenAI(systemPrompt, {
        prompt: userPrompt,
        timeout: 180000,
      });
    } catch (apiError) {
      console.error('AI 评分 API 调用失败:', apiError);
      gradingSuccess = false;
      // API 调用失败时，直接返回标准答案，不提供评分
      results.push({
        questionId: question.id,
        standardAnswer: question.referenceAnswers,
      });
      continue;
    }

    let content = result?.content?.trim();
    console.log(content);
    if (!content) {
      console.error('AI 返回内容为空');
      results.push({ questionId: question.id, standardAnswer: question.referenceAnswers });
      continue;
    }

    let parsed: { score: number; maxScore: number; feedback: string; standardAnswer?: string };
    try {
      parsed = extractJSONFromAIContent(content, ['score', 'maxScore', 'feedback']);
    } catch (e) {
      console.error('AI 返回的批改内容不是合法 JSON，返回标准答案');
      results.push({ questionId: question.id, standardAnswer: question.referenceAnswers });
      continue;
    }

    // 注意：score 可以为 0，所以要显式检查 undefined/null
    if (parsed.score == null || parsed.maxScore == null || !parsed.feedback) {
      console.error('批改内容缺少必填字段:', parsed);
      console.error('原始响应:', result.content?.substring(0, 1000));
      // 字段缺失，返回标准答案但不评分
      results.push({
        questionId: question.id,
        standardAnswer: question.referenceAnswers,
      });
      continue;
    }

    results.push({
      questionId: question.id,
      score: parsed.score,
      maxScore: parsed.maxScore,
      feedback: parsed.feedback,
      standardAnswer: parsed.standardAnswer || question.referenceAnswers,
    });
  }

  // Save grading results to DB so they can be loaded later without re-grading
  setAIProgress(progressKey, { percent: 92, stage: '正在保存批改结果...' });
  try {
    await saveGradingResult(questionId, results);
  } catch (e) {
    console.error('保存批改结果失败:', e);
    gradingSuccess = false;
  }

  // Update status based on grading success
  if (gradingSuccess) {
    try {
      await markQuestionAsAnswered(questionId);
    } catch (e) {
      console.error('更新题目状态为已作答失败:', e);
    }
    setAIProgress(progressKey, { percent: 100, stage: '批改完成', done: true });
  } else {
    try {
      await markQuestionAsGradingFailed(questionId);
    } catch (e) {
      console.error('更新题目状态为批改失败失败:', e);
    }
    setAIProgress(progressKey, { percent: 100, stage: '批改失败', done: true });
  }

  return results;
}

/**
 * AI 单个批改翻译句子答案（即时反馈模式）- 旧版，逐步废弃中.
 */
export async function gradeTranslateAnswerSingle(questionId: string, questionItemId: number, userAnswer: string) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');

  const questionContent = q.questionContent as any;
  if (!questionContent?.questions) {
    throw new Error('题目内容不完整');
  }

  const questions: Array<{
    id: number;
    chinese: string;
    referenceAnswers: string;
    keyWords: string[];
  }> = Array.isArray(questionContent.questions)
    ? questionContent.questions.map((item: any) => ({
        id: item.id,
        chinese: item.chinese,
        referenceAnswers: item.referenceAnswers,
        keyWords: item.keyWords || [],
      }))
    : [];

  const targetQuestion = questions.find(q => q.id === questionItemId);
  if (!targetQuestion) {
    throw new Error('题目不存在');
  }

  const systemPrompt = `你是一位专业的英语翻译批改老师。请根据中文原句、参考答案、必用关键词，对学生输入的英文翻译进行评分。

## 评分规则：
- 满分 10 分
- 评估翻译准确度（语义是否传达正确）、语法正确性、是否使用了必用单词
- 给出简短评语（中文，2-3 句话）

## 重要：
- 在生成批改之前，请先用 <reason> 和 </reason> 标签包裹你的思考过程
- 思考内容包括：学生答案分析、语法错误、词汇使用、评分理由
- 在 </reason> 之后再输出最终的 JSON 答案
- 直接输出 JSON，不要有其他文字

## 输出格式（必须是合法 JSON）：
{"score": 8, "maxScore": 10, "feedback": "评语"}`;

  const userPrompt = `请批改以下翻译练习：
中文：${targetQuestion.chinese}
参考答案：${targetQuestion.referenceAnswers}
必用单词：${targetQuestion.keyWords.join(', ')}
学生答案：${userAnswer}`;

  const result = await callOpenAI(systemPrompt, {
    prompt: userPrompt,
  });

  let content = result.content.trim();

  let parsed: { score: number; maxScore: number; feedback: string };
  try {
    parsed = extractJSONFromAIContent(content, ['score', 'maxScore', 'feedback']);
  } catch (e) {
    throw new Error(`AI 返回的批改内容不是合法 JSON: ${e instanceof Error ? e.message : String(e)}`);
  }

  if (!parsed.score || !parsed.maxScore || !parsed.feedback) {
    console.error('批改内容缺少必填字段:', parsed);
    throw new Error('AI 返回的批改缺少必填字段');
  }

  return {
    questionId: questionItemId,
    score: parsed.score,
    maxScore: parsed.maxScore,
    feedback: parsed.feedback,
  };
}

/**
 * AI 批量批改翻译句子答案（传统模式）。
 */
export async function gradeTranslateAnswer(questionId: string, answers: Record<number, string>) {
  const user = await getAuthUser();
  if (!user) throw new Error('未登录');

  const q = await prisma.questionQueue.findUnique({
    where: { id: questionId },
  });

  if (!q) throw new Error('题目不存在');
  if (q.userId !== user.userId) throw new Error('无权访问此题目');

  const questionContent = q.questionContent as any;
  if (!questionContent?.questions) {
    throw new Error('题目内容不完整');
  }

  const questions: Array<{
    id: number;
    chinese: string;
    referenceAnswers: string;
    keyWords: string[];
  }> = Array.isArray(questionContent.questions)
    ? questionContent.questions.map((item: any) => ({
        id: item.id,
        chinese: item.chinese,
        referenceAnswers: item.referenceAnswers,
        keyWords: item.keyWords || [],
      }))
    : [];

  const answersList = questions.map(q => ({
    ...q,
    userAnswer: answers[q.id] ?? '',
  }));

  const systemPrompt = `你是一位专业的英语翻译批改老师。请根据中文原句、参考答案、必用关键词，对学生输入的英文翻译进行评分。

## 评分规则：
- 满分 10 分
- 评估翻译准确度（语义是否传达正确）、语法正确性、是否使用了必用单词
- 给出简短评语（中文，2-3 句话）

## 重要：
- 在生成批改之前，请先用 <reason> 和 </reason> 标签包裹你的思考过程
- 思考内容包括：学生答案分析、语法错误、词汇使用、评分理由
- 在 </reason> 之后再输出最终的 JSON 答案

## 输出格式（必须是合法 JSON）：
{
  "scores": [
    {
      "questionId": 1,
      "score": 8,
      "maxScore": 10,
      "feedback": "评语"
    }
  ]
}

只返回 JSON，不要返回其他文字。`;

  const userPrompt = `请批改以下翻译练习：

${answersList.map((item, i) => `第 ${i + 1} 题:
  中文: ${item.chinese}
  参考答案: ${item.referenceAnswers}
  必用单词: ${item.keyWords.join(', ')}
  学生答案: ${item.userAnswer}`).join('\n---\n')}`;

  const result = await callOpenAI(systemPrompt, {
    prompt: userPrompt,
  });

  let content = result.content.trim();

  // 解析 <reason> 标签（深度思考模式）
  {
    const parsed = parseThinkingContent(content);
    content = parsed.content.trim();
  }

  const fenceMatch = content.match(/```(?:json)?\s*([\s\S]*?)```/);
  if (fenceMatch) {
    content = fenceMatch[1].trim();
  }

  let parsed: { scores: Array<{ questionId: number; score: number; maxScore: number; feedback: string }> };
  try {
    parsed = JSON.parse(content);
  } catch {
    throw new Error('AI 返回的批改内容不是合法 JSON');
  }

  if (!parsed.scores || !Array.isArray(parsed.scores)) {
    throw new Error('AI 返回的批改缺少 scores 字段');
  }

  return parsed.scores;
}

/**
 * Reset a FAILED question back to GENERATING for retry.
 */
export async function retryQuestion(questionId: string) {
  const { question: q } = await getAuthenticatedQuestion(questionId);
  if (q.status !== 'FAILED' as any) throw new Error('题目状态不允许重试');

  const updated = await prisma.questionQueue.update({
    where: { id: questionId },
    data: { status: 'GENERATING', questionContent: null as any },
  });

  const relatedEntries = (updated.relatedWordEntries as any[]) || [];
  const generationOptions = extractGenerationOptions(relatedEntries);

  return {
    id: updated.id,
    questionType: updated.questionType as QuestionType,
    status: updated.status,
    wordIds: updated.wordIds,
    relatedWordEntries: relatedEntries,
    generationOptions,
  };
}

export type QuestionWordMeaning = {
  text: string;
  meanings: Meaning[];
  isRelatedWord: boolean;
  sourceWords?: string[];
  // 该词在用户单词库中的 Word.id（仅当该词已存在时才有值）。
  // 用于在练习结果中编辑释义 / 删除单词。
  wordId?: number;
};

// embedGenerationOptions and extractGenerationOptions are imported from shared-utils.ts

export type QuestionWordMeaningsResult = {
  words: QuestionWordMeaning[];
  // 原题涉及的单词中被删除（已不存在）的核心词数量
  deletedWordCount: number;
};

export async function getQuestionWordMeanings(questionId: string): Promise<QuestionWordMeaningsResult> {
  const { user, question: q } = await getAuthenticatedQuestion(questionId);

  const wordIds = q.wordIds as number[];
  const relatedWordEntries = ((q.relatedWordEntries as Array<{ text: string; types: string[]; sourceWords: string[] }> | null) ?? [])
    .filter((entry: any) => !entry?._genOptions);

  const result: QuestionWordMeaning[] = [];

  const coreWords = await prisma.word.findMany({
    where: { id: { in: wordIds } },
  });

  const foundCoreIds = new Set(coreWords.map(w => w.id));
  const deletedWordCount = wordIds.filter(id => !foundCoreIds.has(id)).length;

  const coreWordTexts = new Set(coreWords.map(w => w.text.toLowerCase()));

  for (const word of coreWords) {
    result.push({
      text: word.text,
      meanings: normalizeMeanings(word.meanings),
      isRelatedWord: false,
      wordId: word.id,
    });
  }

  for (const relatedEntry of relatedWordEntries) {
    const existingWord = await prisma.word.findFirst({
      where: { userId: user.userId, text: { equals: relatedEntry.text, mode: 'insensitive' } },
    });

    if (existingWord) {
      if (!coreWordTexts.has(existingWord.text.toLowerCase())) {
        result.push({
          text: existingWord.text,
          meanings: normalizeMeanings(existingWord.meanings),
          isRelatedWord: true,
          sourceWords: relatedEntry.sourceWords,
          wordId: existingWord.id,
        });
      }
    } else {
      // 关联词不在用户词库中：使用其自身的词典释义，
      // 而不是来源词的释义（否则会把来源词的释义错误地标注在关联词上）
      const dictEntry = queryDict(relatedEntry.text);
      const dictMeanings: Meaning[] = dictEntry
        ? dictEntry.meaning.map((m) => ({ type: m.type, content: m.content }))
        : [];

      result.push({
        text: relatedEntry.text,
        meanings: dictMeanings,
        isRelatedWord: true,
        sourceWords: relatedEntry.sourceWords,
      });
    }
  }

  return { words: result, deletedWordCount };
}

/**
 * Reset an ANSWERED or GENERATED question back to GENERATED state for retry.
 * This allows users to re-attempt a question they've already answered.
 */
export async function resetQuestion(questionId: string) {
  const { question: q } = await getAuthenticatedQuestion(questionId);
  if (q.status !== 'ANSWERED' && q.status !== 'GRADING') {
    throw new Error('题目状态不允许重置');
  }

  const updated = await prisma.questionQueue.update({
    where: { id: questionId },
    data: { status: 'GENERATED', lastAnswer: null as any, answeredAt: null },
  });

  return {
    id: updated.id,
    questionType: updated.questionType as QuestionType,
    status: updated.status,
    wordIds: updated.wordIds,
  };
}
