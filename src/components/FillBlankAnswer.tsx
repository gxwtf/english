'use client';

import { useState, useCallback, useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { submitAnswer, gradeFillBlankAnswerBatch, loadGradingResult, regradeMissingFeedback, GradeResult, resetQuestion as resetQuestionAction, markQuestionAsGradingFailed } from '@/actions/ai-question';
import { WordMeaningsDisplay } from '@/components/WordMeaningsDisplay';
import { AIProgressDisplay } from '@/components/AIProgressDisplay';
import { useAIProgress } from '@/hooks/useAIProgress';
import Link from 'next/link';

interface FillBlankQuestionItem {
  sentence: string;
  answer: string;
  originalWord?: string;
}

interface FillBlankAnswerProps {
  questionId: string;
  words: string[];
  questions: FillBlankQuestionItem[];
  thinking?: string;
  lastAnswer?: Record<string, unknown>;
  status?: string;
  onSubmitted?: () => void;
}

export function FillBlankAnswer({ questionId, words, questions, thinking, lastAnswer, status, onSubmitted }: FillBlankAnswerProps) {
  const router = useRouter();

  const [isReset, setIsReset] = useState(false);
  const currentStatus = isReset ? 'UNANSWERED' : status;

  const initialAnswers = currentStatus === 'ANSWERED' && lastAnswer
    ? questions.map((_, i) => (lastAnswer[i] as string) || '')
    : Array(questions.length).fill('');

  const [answers, setAnswers] = useState<string[]>(initialAnswers);
  const [gradingResults, setGradingResults] = useState<GradeResult[] | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [isResetting, setIsResetting] = useState(false);
  const [resetError, setResetError] = useState<string | null>(null);
  const [isLoadingGrading, setIsLoadingGrading] = useState(false);
  const [savedGradingResults, setSavedGradingResults] = useState<GradeResult[] | null>(null);
  const [isRetryingGrading, setIsRetryingGrading] = useState(false);
  const [savedAnswers, setSavedAnswers] = useState<string[]>(initialAnswers);
  const [usedWords, setUsedWords] = useState<Set<string>>(new Set());
  const [gradingTriggered, setGradingTriggered] = useState(false);

  const showGradingProgress =
    (currentStatus === 'GRADING' || gradingTriggered) && !gradingResults && !savedGradingResults;

  const gradingProgress = useAIProgress(`grade-${questionId}`, showGradingProgress);

  useEffect(() => {
    if (currentStatus === 'ANSWERED' && lastAnswer && !savedGradingResults && !isLoadingGrading) {
      setIsLoadingGrading(true);
      loadGradingResult(questionId)
        .then(cachedResults => {
          if (cachedResults && cachedResults.length > 0) {
            setGradingResults(cachedResults);
            setSavedGradingResults(cachedResults);
          } else {
            return gradeFillBlankAnswerBatch(questionId, initialAnswers.reduce((acc, ans, i) => {
              acc[i] = ans;
              return acc;
            }, {} as Record<number, string>))
              .then(results => {
                setGradingResults(results);
                setSavedGradingResults(results);
              });
          }
        })
        .catch(error => {
          console.error('加载批改结果失败:', error);
        })
        .finally(() => {
          setIsLoadingGrading(false);
        });
    }
  }, [currentStatus, lastAnswer, savedGradingResults, isLoadingGrading, questionId, initialAnswers]);

  useEffect(() => {
    if (currentStatus === 'GRADING' && lastAnswer && !savedGradingResults && !isLoadingGrading) {
      setIsLoadingGrading(true);
      const gradingAnswers = Object.fromEntries(
        Object.entries(lastAnswer).map(([key, value]) => [Number(key), value as string])
      );
      gradeFillBlankAnswerBatch(questionId, gradingAnswers)
        .then(results => {
          setGradingResults(results);
          setSavedGradingResults(results);
          router.refresh();
        })
        .catch(error => {
          console.error('批改失败:', error);
          markQuestionAsGradingFailed(questionId)
            .then(() => router.refresh())
            .catch(e => console.error('标记批改失败状态失败:', e));
        })
        .finally(() => {
          setIsLoadingGrading(false);
        });
    }
  }, [currentStatus, lastAnswer, savedGradingResults, isLoadingGrading, questionId, router]);

  const handleAnswerChange = useCallback((index: number, value: string) => {
    setAnswers(prev => {
      const next = [...prev];
      next[index] = value;
      return next;
    });
  }, []);

  const toggleWordUsed = useCallback((word: string) => {
    setUsedWords(prev => {
      const next = new Set(prev);
      if (next.has(word)) {
        next.delete(word);
      } else {
        next.add(word);
      }
      return next;
    });
  }, []);

  const handleSubmit = useCallback(async () => {
    if (answers.some(a => !a.trim())) {
      if (!confirm('还有未作答的题目，确定要提交吗？')) {
        return;
      }
    }

    setSubmitting(true);
    try {
      const answerMap: Record<number, string> = {};
      for (let i = 0; i < answers.length; i++) {
        answerMap[i] = answers[i];
      }
      await submitAnswer(questionId, answerMap);

      setSavedAnswers([...answers]);
      setSavedGradingResults(null);
      setGradingTriggered(true);

      setIsLoadingGrading(true);
      gradeFillBlankAnswerBatch(questionId, answerMap)
        .then(results => {
          setGradingResults(results);
          setSavedGradingResults(results);
          router.refresh();
        })
        .catch(error => {
          console.error('批改失败:', error);
          setGradingTriggered(false);
          markQuestionAsGradingFailed(questionId)
            .then(() => router.refresh())
            .catch(e => console.error('标记批改失败状态失败:', e));
        })
        .finally(() => {
          setIsLoadingGrading(false);
        });

      onSubmitted?.();
    } catch (error) {
      console.error('提交答案失败:', error);
      alert('提交答案失败，请重试');
    } finally {
      setSubmitting(false);
    }
  }, [answers, questionId, onSubmitted, router]);

  const handleReset = useCallback(async () => {
    setIsResetting(true);
    setResetError(null);
    try {
      await resetQuestionAction(questionId);
      setIsReset(true);
      setAnswers(Array(questions.length).fill(''));
      setSavedAnswers(Array(questions.length).fill(''));
      setGradingResults(null);
      setSavedGradingResults(null);
      // 必须复位「批改中」标记，否则重新作答后会卡在批改面板上，看不到答题表单
      setGradingTriggered(false);
      setIsLoadingGrading(false);
      setUsedWords(new Set());
      router.refresh();
      onSubmitted?.();
    } catch (error) {
      console.error('重置失败:', error);
      setResetError('重置失败，请稍后重试');
    } finally {
      setIsResetting(false);
    }
  }, [questionId, questions.length, onSubmitted, router]);

  const handleRetryGrading = useCallback(async () => {
    setIsRetryingGrading(true);
    try {
      await submitAnswer(questionId, lastAnswer || {});
      setSavedGradingResults(null);
      setGradingResults(null);
      setGradingTriggered(true);
      setIsLoadingGrading(true);
      
      const gradingAnswers = Object.fromEntries(
        Object.entries(lastAnswer || {}).map(([key, value]) => [Number(key), value as string])
      );
      
      gradeFillBlankAnswerBatch(questionId, gradingAnswers)
        .then(results => {
          setGradingResults(results);
          setSavedGradingResults(results);
          router.refresh();
        })
        .catch(error => {
          console.error('批改失败:', error);
          setGradingTriggered(false);
          markQuestionAsGradingFailed(questionId)
            .then(() => router.refresh())
            .catch(e => console.error('标记批改失败状态失败:', e));
        })
        .finally(() => {
          setIsLoadingGrading(false);
        });
    } catch (error) {
      console.error('重试批改失败:', error);
    } finally {
      setIsRetryingGrading(false);
    }
  }, [questionId, lastAnswer, router]);

  // 历史数据自愈：旧版本可能把空的 AI 点评写进 gradingResult，
  // 页面只显示题目不显示解析。这里检测到空点评时自动补生成一次。
  const requestedFeedbackBackfill = useRef(false);
  useEffect(() => {
    if (requestedFeedbackBackfill.current) return;
    const results = gradingResults || savedGradingResults;
    if (!results?.length) return;
    if (!results.some(r => !r.feedback || !String(r.feedback).trim())) return;
    requestedFeedbackBackfill.current = true;
    regradeMissingFeedback(questionId)
      .then(updated => {
        if (updated?.length) {
          setGradingResults(updated);
          setSavedGradingResults(updated);
        }
      })
      .catch(error => console.error('补生成 AI 点评失败:', error));
  }, [gradingResults, savedGradingResults, questionId]);

  const displayGradingResults = gradingResults || savedGradingResults;

  // 展示用答案：优先取本次提交的本地答案，服务端 lastAnswer 仅作兜底。
  // 提交后父页面刷新会被批改 Server Action 阻塞，此时 props 里的 lastAnswer 仍是提交前的值。
  const resolveAnswer = (index: number): string =>
    savedAnswers[index] || answers[index] || (lastAnswer ? ((lastAnswer[index] as string) || '') : '');

  return (
    <div className="space-y-6">
      {thinking && (currentStatus === 'ANSWERED' || currentStatus === 'GRADING' || currentStatus === 'GRADING_FAILED' || displayGradingResults) && (
        <details className="text-xs">
          <summary className="cursor-pointer text-amber-600 dark:text-amber-400 font-medium">
            查看 AI 思考过程
          </summary>
          <pre className="mt-2 p-3 bg-muted text-muted-foreground rounded-lg whitespace-pre-wrap text-xs overflow-auto max-h-48">
            {thinking}
          </pre>
        </details>
      )}

      {showGradingProgress ? (
        <>
          <AIProgressDisplay
            title="AI 正在批改"
            description="正在为您生成 AI 点评"
            progress={gradingProgress}
            variant="blue"
          />

          <div className="space-y-4">
            {questions.map((q, i) => {
              const userAnswer = resolveAnswer(i);
              return (
                <div key={i} className="p-4 bg-gray-50 dark:bg-card rounded-lg">
                  <p className="text-sm font-medium text-gray-900 dark:text-white mb-3">第 {i + 1} 题</p>
                  <p className="text-sm text-gray-800 dark:text-gray-200 mb-2">{q.sentence}</p>
                  <div className="mb-2">
                    <p className="text-xs text-muted-foreground mb-1">你的答案：</p>
                    <p className="text-sm bg-card p-2 rounded border border-gray-200 dark:border-border">
                      {userAnswer || '(未作答)'}
                    </p>
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex gap-3">
            <Link
              href="/practice"
              className="flex-1 text-center py-3 font-semibold rounded-xl transition-all shadow-md bg-muted text-gray-700 dark:text-gray-200 hover:bg-muted"
            >
              返回题目列表
            </Link>
          </div>
        </>
      ) : currentStatus === 'GRADING_FAILED' ? (
        <>
          <div className="p-6 bg-red-50 dark:bg-red-900/20 rounded-lg border border-red-200 dark:border-red-800">
            <h3 className="text-lg font-bold text-red-800 dark:text-red-200 mb-2">
              批改失败
            </h3>
            <p className="text-red-700 dark:text-red-300">
              AI 点评生成过程中遇到了错误，请重新尝试。
            </p>
          </div>

          <div className="space-y-4">
            {questions.map((q, i) => {
              const userAnswer = resolveAnswer(i);
              return (
                <div key={i} className="p-4 bg-gray-50 dark:bg-card rounded-lg">
                  <p className="text-sm font-medium text-gray-900 dark:text-white mb-3">第 {i + 1} 题</p>
                  <p className="text-sm text-gray-800 dark:text-gray-200 mb-2">{q.sentence}</p>
                  <div className="mb-2">
                    <p className="text-xs text-muted-foreground mb-1">你的答案：</p>
                    <p className="text-sm bg-card p-2 rounded border border-gray-200 dark:border-border">
                      {userAnswer || '(未作答)'}
                    </p>
                  </div>
                </div>
              );
            })}
          </div>

          <div className="flex gap-3">
            <Link
              href="/practice"
              className="flex-1 text-center py-3 font-semibold rounded-xl transition-all shadow-md bg-muted text-gray-700 dark:text-gray-200 hover:bg-muted"
            >
              返回题目列表
            </Link>
            <button
              onClick={handleRetryGrading}
              disabled={isRetryingGrading}
              className="flex-1 py-3 font-semibold rounded-xl transition-all shadow-md bg-gradient-to-r from-brand-crimson to-brand-deep-red hover:from-brand-red hover:to-brand-deep-red text-white disabled:opacity-50 disabled:cursor-not-allowed"
            >
              {isRetryingGrading ? '重试中...' : '重新批改'}
            </button>
          </div>
        </>
      ) : displayGradingResults || currentStatus === 'ANSWERED' ? (
        <>
          <div className="p-4 bg-green-50 dark:bg-green-900/20 rounded-lg border border-green-200 dark:border-green-800 mb-4">
            <p className="text-sm font-medium text-green-700 dark:text-green-300">
              {currentStatus === 'ANSWERED' && !gradingResults ? '正在加载批改结果...' : '答案已提交！评分结果如下：'}
            </p>
          </div>

          <div className="space-y-4">
            {questions.map((q, i) => {
              const userAnswer = resolveAnswer(i);
              const result = displayGradingResults?.find(r => r.questionId === i);
              // 批改结果里带了 AI 复核结论时以其为准（允许同一词根的其它合法词形）
              const isCorrect = typeof result?.isCorrect === 'boolean'
                ? result.isCorrect
                : userAnswer?.trim() === q.answer;

              return (
                <div key={i} className={`p-4 rounded-lg border ${
                  isCorrect
                    ? 'bg-green-50 dark:bg-green-900/20 border-green-200 dark:border-green-800'
                    : 'bg-red-50 dark:bg-red-900/20 border-red-200 dark:border-red-800'
                }`}>
                  <p className="text-sm font-medium text-gray-900 dark:text-white mb-3">第 {i + 1} 题</p>
                  <p className="text-sm text-gray-800 dark:text-gray-200 mb-2">{q.sentence}</p>
                  
                  <div className="mb-2">
                    <p className="text-xs text-muted-foreground mb-1">你的答案：</p>
                    <p className={`text-sm ${isCorrect ? 'text-green-600 dark:text-green-400' : userAnswer ? 'text-red-500 dark:text-red-400 line-through' : 'text-muted-foreground'}`}>
                      {userAnswer || '(未回答)'}
                    </p>
                  </div>

                  {!isCorrect && (
                    <div className="mb-2">
                      <p className="text-xs text-muted-foreground mb-1">正确答案：</p>
                      <p className="text-sm text-green-600 dark:text-green-400">
                        {q.answer}{q.originalWord && q.originalWord !== q.answer ? `（原词：${q.originalWord}）` : ''}
                      </p>
                    </div>
                  )}

                  {result?.feedback && (
                    <div className="mt-3 p-3 rounded-lg text-sm bg-card border border-gray-200 dark:border-border">
                      <p className="font-medium text-gray-700 dark:text-gray-300 mb-1">AI 点评：</p>
                      <p className="text-muted-foreground">{result.feedback}</p>
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="mt-8">
            <WordMeaningsDisplay questionId={questionId} status={currentStatus || ''} isShowingResults={!!displayGradingResults || currentStatus === 'ANSWERED'} />
          </div>

          {resetError && (
            <div className="p-4 bg-red-50 dark:bg-red-900/20 rounded-lg border border-red-200 dark:border-red-800 mb-4">
              <p className="text-sm text-red-700 dark:text-red-300">{resetError}</p>
            </div>
          )}

          <div className="flex gap-3">
            <Link
              href="/practice"
              className="flex-1 text-center py-3 font-semibold rounded-xl transition-all shadow-md bg-muted text-gray-700 dark:text-gray-200 hover:bg-muted"
            >
              返回题目列表
            </Link>
            <button
              onClick={handleReset}
              disabled={isResetting}
              className={`flex-1 py-3 font-semibold rounded-xl transition-all shadow-md text-white disabled:opacity-50 disabled:cursor-not-allowed ${
                currentStatus === 'ANSWERED'
                  ? 'bg-gradient-to-r from-blue-500 to-indigo-600 hover:from-blue-600 hover:to-indigo-700 dark:from-blue-600 dark:to-indigo-800 dark:hover:from-blue-500 dark:hover:to-indigo-700'
                  : 'bg-gradient-to-r from-brand-crimson to-brand-deep-red hover:from-brand-red hover:to-brand-deep-red'
              }`}
            >
              {isResetting ? '重置中...' : '重新作答'}
            </button>
          </div>
        </>
      ) : (
        <>
          <div>
            <p className="text-sm font-medium text-gray-900 dark:text-white mb-2">可选单词（点击可标记已用）：</p>
            <div className="flex flex-wrap gap-2">
              {[
                ...words.filter(w => !usedWords.has(w)),
                ...words.filter(w => usedWords.has(w))
              ].map((word, i) => {
                const isUsed = usedWords.has(word);
                return (
                  <button
                    key={`${word}-${i}`}
                    type="button"
                    onClick={() => toggleWordUsed(word)}
                    className={`text-sm px-3 py-1 rounded-full border transition-all ${
                      isUsed
                        ? 'bg-red-50 dark:bg-red-900/30 text-red-700 dark:text-red-300 border-red-200 dark:border-red-800 line-through decoration-2 decoration-red-400 dark:decoration-red-500'
                        : 'bg-green-50 dark:bg-green-900/30 text-green-700 dark:text-green-300 border-green-200 dark:border-green-800 hover:bg-green-100 dark:hover:bg-green-900/50'
                    }`}
                  >
                    {word}
                  </button>
                );
              })}
              {questions.some(q => q.originalWord) && (
                <span className="text-xs text-muted-foreground self-center ml-1">
                  (部分题目可能需要填写单词的不同形式)
                </span>
              )}
            </div>
          </div>

          <div className="space-y-4">
            {questions.map((q, i) => (
              <div key={i} className="p-4 bg-gray-50 dark:bg-card rounded-lg">
                <p className="text-sm font-medium text-gray-900 dark:text-white mb-3">第 {i + 1} 题</p>
                <BlankInput
                  sentence={q.sentence}
                  value={answers[i]}
                  onChange={(val) => handleAnswerChange(i, val)}
                  questionIndex={i}
                  disabled={false}
                />
              </div>
            ))}
          </div>

          <button
            onClick={handleSubmit}
            disabled={submitting}
            className={`w-full py-3 font-semibold rounded-xl transition-all shadow-md ${
              submitting
                ? 'bg-gray-300 dark:bg-secondary text-muted-foreground cursor-not-allowed'
                : 'bg-gradient-to-r from-brand-crimson to-brand-deep-red hover:from-brand-red hover:to-brand-deep-red text-white hover:shadow-lg'
            }`}
          >
            {submitting ? '提交中...' : `提交答案 (${answers.filter(a => a.trim()).length}/${answers.length})`}
          </button>
        </>
      )}
    </div>
  );
}

function BlankInput({
  sentence,
  value,
  onChange,
  questionIndex,
  disabled,
}: {
  sentence: string;
  value: string;
  onChange: (val: string) => void;
  questionIndex: number;
  disabled?: boolean;
}) {
  const parts = sentence.replace(/_+/g, '_').split('_');

  return (
    <p className="text-sm leading-relaxed text-gray-800 dark:text-gray-200">
      {parts.map((part, i) => (
        <span key={`q${questionIndex}-part${i}`}>
          {part}
          {i < parts.length - 1 && (
            <input
              key={`q${questionIndex}-blank${i}`}
              type="text"
              value={value}
              onChange={(e) => onChange(e.target.value)}
              disabled={disabled}
              className="inline-block min-w-[120px] border-b-2 text-center bg-transparent px-1 py-0.5 outline-none transition-colors border-dashed border-green-400 dark:border-green-600 focus:border-blue-500 dark:focus:border-blue-400"
              placeholder="填入单词"
            />
          )}
        </span>
      ))}
    </p>
  );
}
