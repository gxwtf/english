'use client';

import { useEffect, useState, use, useCallback } from 'react';
import { useAuth } from '@/hooks/useAuth';
import { QuestionQueueItem, QUESTION_TYPE_LABELS } from '@/types/word';
import { loadQuestionById, retryQuestionsAndGenerate } from '@/actions/ai-question';
import { dispatchQuestionGeneration, takePendingQuestion } from '@/lib/ai-question-client';
import { getBatchReviewStates } from '@/actions/review';
import { FillBlankAnswer } from '@/components/FillBlankAnswer';
import { TranslateAnswer } from '@/components/TranslateAnswer';
import { MeaningSelectAnswer } from '@/components/MeaningSelectAnswer';
import { MeaningSelectEnAnswer } from '@/components/MeaningSelectEnAnswer';
import { DefinitionFillBlankAnswer } from '@/components/DefinitionFillBlankAnswer';
import { WordSelectTranslateAnswer } from '@/components/WordSelectTranslateAnswer';
import { WordCardAnswer } from '@/components/WordCardAnswer';
import { QuestionDisplay } from '@/components/QuestionDisplay';
import { UnauthenticatedPage } from '@/components/UnauthenticatedPage';
import { Navbar } from '@/components/Navbar';
import { ConsolidatePracticeButton } from '@/components/ConsolidatePracticeButton';
import { AIProgressDisplay } from '@/components/AIProgressDisplay';
import { useAIProgress } from '@/hooks/useAIProgress';
import { Loader2, RotateCcw } from 'lucide-react';
import Link from 'next/link';

type ReviewStateLite = {
  wordId: number;
  lastReviewedAt: Date | null;
  interval: number;
  errorCount: number;
  ef: number;
  repetitions: number;
};

export function PracticeQuestionPageContent({ params }: { params: Promise<{ questionId: string }> }) {
  const { questionId } = use(params);
  const { isLoggedIn, isClient, isLoading } = useAuth();
  const [question, setQuestion] = useState<QuestionQueueItem | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reviewStates, setReviewStates] = useState<ReviewStateLite[]>([]);
  const [retryingGeneration, setRetryingGeneration] = useState(false);
  const [retryGenerationError, setRetryGenerationError] = useState<string | null>(null);

  const reloadQuestionAndReviewStates = useCallback(async () => {
    try {
      const data = await loadQuestionById(questionId);
      setQuestion(data);
      if (data.status === 'ANSWERED' && data.wordIds.length > 0) {
        try {
          const states = await getBatchReviewStates(data.wordIds);
          setReviewStates(states as ReviewStateLite[]);
        } catch (e) {
          console.error('加载复习状态失败:', e);
        }
      }
    } catch (err) {
      console.error('重新加载题目失败:', err);
    }
  }, [questionId]);

  useEffect(() => {
    if (!isClient || !isLoggedIn) return;
    setLoading(true);
    // 如果该题目是一次新生成的请求，在此触发 AI 生成（不阻塞页面加载）
    const pending = takePendingQuestion(questionId);
    if (pending) {
      dispatchQuestionGeneration(pending);
    }
    reloadQuestionAndReviewStates()
      .catch((err: Error) => {
        setError(err.message || '加载题目失败');
      })
      .finally(() => setLoading(false));
  }, [questionId, isClient, isLoggedIn, reloadQuestionAndReviewStates]);

  // 生成中时轮询题目状态，生成完成后自动显示
  useEffect(() => {
    if (!isClient || !isLoggedIn) return;
    if (question?.status !== 'GENERATING') return;
    const interval = setInterval(() => {
      reloadQuestionAndReviewStates();
    }, 2500);
    return () => clearInterval(interval);
  }, [isClient, isLoggedIn, question?.status, reloadQuestionAndReviewStates]);

  // 答题提交后重新加载题目和复习状态
  const handleSubmitted = useCallback(() => {
    reloadQuestionAndReviewStates();
  }, [reloadQuestionAndReviewStates]);

  // 在答题页直接重试失败的题目生成
  const handleRetryGeneration = useCallback(async () => {
    setRetryingGeneration(true);
    setRetryGenerationError(null);
    // 乐观更新：立即进入"生成中"，配合实时进度展示
    setQuestion((prev) => (prev ? { ...prev, status: 'GENERATING' as QuestionQueueItem['status'] } : prev));
    try {
      const results = await retryQuestionsAndGenerate([questionId]);
      if (!results || results.length === 0) {
        setRetryGenerationError('重试失败，请稍后再试');
      }
    } catch (err) {
      console.error('重试生成失败:', err);
      setRetryGenerationError('重试失败，请稍后再试');
    } finally {
      setRetryingGeneration(false);
      reloadQuestionAndReviewStates();
    }
  }, [questionId, reloadQuestionAndReviewStates]);

  // AI 生成题目的实时进度
  const generationProgress = useAIProgress(questionId, question?.status === 'GENERATING');

  if (!isClient || isLoading || (isLoggedIn && loading)) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 dark:bg-background">
        <div className="text-muted-foreground">加载中...</div>
      </div>
    );
  }

  if (!isLoggedIn) {
    return <UnauthenticatedPage />;
  }

  if (error) {
    return (
      <div className="min-h-screen bg-gray-50 dark:bg-background">
        <div className="max-w-3xl mx-auto px-4 sm:px-6 lg:px-8 py-6 sm:py-8">
          <div className="text-center py-12">
            <p className="text-red-500 dark:text-red-400">{error}</p>
            <Link href="/practice" className="text-sm text-blue-500 dark:text-blue-400 mt-4 inline-block">
              返回题目列表
            </Link>
          </div>
        </div>
      </div>
    );
  }

  if (!question) return null;

  return (
    <div className="min-h-screen bg-gray-50 dark:bg-background">
      <Navbar currentPage="practice" />
      <div className="max-w-3xl mx-auto px-4 sm:px-6 lg:px-8 py-6 sm:py-8">
        <div className="mb-6">
          <Link href="/practice" className="text-sm text-muted-foreground hover:text-foreground">
            &larr; 返回题目列表
          </Link>
          <h1 className="text-xl font-bold text-gray-900 dark:text-white mt-2">
            {QUESTION_TYPE_LABELS[question.questionType]}
          </h1>
          <p className="text-xs text-muted-foreground/70 mt-1">
            创建于 {new Date(question.createdAt).toLocaleString('zh-CN')}
          </p>
        </div>

        {question.status === 'GENERATING' && (
          <AIProgressDisplay
            title="AI 正在生成题目"
            description="生成完成后将自动显示"
            progress={generationProgress}
            variant="blue"
          />
        )}

        {question.status === 'FAILED' && (
          <div className="p-6 bg-red-50 dark:bg-red-900/20 rounded-lg border border-red-200 dark:border-red-800 text-center">
            <p className="text-red-600 dark:text-red-300 font-medium">题目生成失败</p>
            <p className="mt-1 text-sm text-red-500 dark:text-red-400">
              AI 生成过程中遇到了错误，你可以直接在此重试。
            </p>
            {retryGenerationError && (
              <p className="mt-2 text-sm text-red-500 dark:text-red-400">{retryGenerationError}</p>
            )}
            <div className="mt-4 flex items-center justify-center gap-3">
              <Link
                href="/practice"
                className="px-5 py-2.5 text-sm font-semibold rounded-xl transition-all bg-muted text-gray-700 dark:text-gray-200 hover:bg-muted"
              >
                返回题目列表
              </Link>
              <button
                onClick={handleRetryGeneration}
                disabled={retryingGeneration}
                className="flex items-center gap-2 px-5 py-2.5 text-sm font-semibold rounded-xl transition-all shadow-md bg-gradient-to-r from-brand-crimson to-brand-deep-red hover:from-brand-red hover:to-brand-deep-red text-white disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {retryingGeneration ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin" />
                    重试中...
                  </>
                ) : (
                  <>
                    <RotateCcw className="w-4 h-4" />
                    重新生成
                  </>
                )}
              </button>
            </div>
          </div>
        )}

        {(question.status === 'GENERATED' || question.status === 'ANSWERED' || question.status === 'GRADING' || question.status === 'GRADING_FAILED') && question.questionContent ? (
          <div>
            {question.questionType === 'fill-blank' && question.questionContent.words ? (
              <FillBlankAnswer
                key={question.id}
                questionId={question.id}
                words={question.questionContent.words as string[]}
                questions={question.questionContent.questions as { sentence: string; answer: string }[]}
                thinking={question.questionContent.thinking as string | null ?? undefined}
                lastAnswer={question.lastAnswer}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : question.questionType === 'meaning-select' && question.questionContent.questions ? (
              <MeaningSelectAnswer
                key={question.id}
                questionId={question.id}
                questions={question.questionContent.questions as any[]}
                thinking={question.questionContent.thinking as string | null ?? undefined}
                lastAnswer={question.lastAnswer}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : question.questionType === 'meaning-select-en' && question.questionContent.questions ? (
              <MeaningSelectEnAnswer
                key={question.id}
                questionId={question.id}
                questions={question.questionContent.questions as any[]}
                thinking={question.questionContent.thinking as string | null ?? undefined}
                lastAnswer={question.lastAnswer}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : question.questionType === 'translate' ? (
              <TranslateAnswer
                key={question.id}
                questionId={question.id}
                questions={question.questionContent.questions as any[]}
                thinking={question.questionContent.thinking as string | null ?? undefined}
                lastAnswer={question.lastAnswer}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : question.questionType === 'definition-fill-blank' && question.questionContent.words ? (
              <DefinitionFillBlankAnswer
                key={question.id}
                questionId={question.id}
                words={question.questionContent.words as string[]}
                questions={question.questionContent.questions as { definition: string; answer: string }[]}
                thinking={question.questionContent.thinking as string | null ?? undefined}
                lastAnswer={question.lastAnswer}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : question.questionType === 'word-select-translate' && question.questionContent.questions ? (
              <WordSelectTranslateAnswer
                key={question.id}
                questionId={question.id}
                words={question.questionContent.words as string[]}
                questions={question.questionContent.questions as any[]}
                thinking={question.questionContent.thinking as string | null ?? undefined}
                lastAnswer={question.lastAnswer}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : question.questionType === 'word-card' && question.questionContent.cards ? (
              <WordCardAnswer
                key={question.id}
                questionId={question.id}
                cards={question.questionContent.cards as any[]}
                aiSentencesStatus={question.questionContent.aiSentencesStatus as any}
                aiSentencesFailedCount={question.questionContent.aiSentencesFailedCount as number | undefined}
                sentencesCollapsed={question.questionContent.sentencesCollapsed as boolean | undefined}
                sourceWordbookIds={question.questionContent.sourceWordbookIds as number[] | null | undefined}
                autoPlayAudio={question.questionContent.autoPlayAudio as boolean | undefined}
                accent={question.questionContent.accent as ('uk' | 'us') | undefined}
                status={question.status}
                onSubmitted={handleSubmitted}
              />
            ) : (
              <QuestionDisplay
                content={question.questionContent}
                questionId={question.id}
              />
            )}

            {/* 复习状态摘要 - 仅在题目已作答且有复习状态时显示 */}
            {question.status === 'ANSWERED' && reviewStates.length > 0 && (
              <div className="mt-4 p-3 bg-blue-50 dark:bg-blue-900/20 rounded-lg border border-blue-200 dark:border-blue-800 text-sm text-blue-800 dark:text-blue-200">
                已更新 {reviewStates.length} 个词的复习状态
                {(() => {
                  const nextDays = reviewStates
                    .map(s => {
                      if (!s.lastReviewedAt) return null;
                      const next = new Date(s.lastReviewedAt.getTime() + s.interval * 24 * 60 * 60 * 1000);
                      return Math.ceil((next.getTime() - Date.now()) / (1000 * 60 * 60 * 24));
                    })
                    .filter((d): d is number => d != null);
                  if (nextDays.length === 0) return null;
                  const avg = Math.round(nextDays.reduce((a, b) => a + b, 0) / nextDays.length);
                  const dueSoon = nextDays.filter(d => d <= 1).length;
                  return ` · 平均 ${avg} 天后到期` + (dueSoon > 0 ? ` · ${dueSoon} 个词即将到期` : '');
                })()}
              </div>
            )}

            {/* 巩固练习按钮 - 已作答的题目，以及单词卡片（无需批改，进入即可巩固） */}
            {(question.status === 'ANSWERED' || question.questionType === 'word-card') && question.wordIds.length > 0 && (
              <ConsolidatePracticeButton
                sourceQuestionId={question.id}
                wordIds={question.wordIds}
                relatedWordsCount={question.relatedWordEntries?.length ?? 0}
              />
            )}
          </div>
        ) : null}
      </div>
    </div>
  );
}
