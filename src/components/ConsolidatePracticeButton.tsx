'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { GraduationCap } from 'lucide-react';
import { AIQuestionTypeSelector, type QuestionGenerationOptions } from '@/components/AIQuestionTypeSelector';
import { Button } from '@/components/ui/button';
import { createStudyPractice } from '@/actions/study-queue';
import { getExistingWordIds } from '@/actions/words';
import { storePendingQuestion } from '@/lib/ai-question-client';

interface ConsolidatePracticeButtonProps {
  sourceQuestionId: string;
  wordIds: number[];
  relatedWordsCount: number;
}

export function ConsolidatePracticeButton({ sourceQuestionId, wordIds, relatedWordsCount }: ConsolidatePracticeButtonProps) {
  const router = useRouter();
  const [showSelector, setShowSelector] = useState(false);
  const [validWordCount, setValidWordCount] = useState(wordIds.length);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const openSelector = async () => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      const ids = await getExistingWordIds(wordIds);
      if (ids.length === 0) {
        setError('本次涉及的单词已被删除，无法继续练习。');
        return;
      }
      setValidWordCount(ids.length);
      setShowSelector(true);
    } catch (error) {
      console.error('加载可练习单词失败:', error);
      setError('加载失败，请稍后重试。');
    } finally {
      setBusy(false);
    }
  };

  const generate = async (options: QuestionGenerationOptions) => {
    if (busy) return;
    setBusy(true);
    setShowSelector(false);
    setError('');
    try {
      const result = await createStudyPractice({ sourceQuestionId }, options);
      if (!result.ok) {
        setError(result.message);
        return;
      }
      if (result.pending) storePendingQuestion(result.pending);
      router.push(`/practice/${result.id}`);
    } catch (error) {
      console.error('创建巩固练习失败:', error);
      setError('创建练习失败，请稍后重试。');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mt-6 space-y-3 border-t border-border pt-6">
      <p className="text-sm text-muted-foreground">换个题型，继续练习本次涉及的单词。</p>
      <Button
        onClick={openSelector}
        disabled={busy}
        className="h-auto w-full gap-2 rounded-xl bg-gradient-to-r from-brand-crimson to-brand-orange py-3 text-white"
      >
        <GraduationCap className="h-5 w-5" />
        巩固练习
      </Button>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      <AIQuestionTypeSelector
        isOpen={showSelector}
        onClose={() => setShowSelector(false)}
        onGenerate={generate}
        maxWords={validWordCount}
        relatedWordsCount={relatedWordsCount}
        studySource={{ sourceQuestionId }}
        queueEnabled={false}
      />
    </div>
  );
}
