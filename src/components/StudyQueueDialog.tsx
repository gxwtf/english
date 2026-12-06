'use client';

import { useCallback, useEffect, useState } from 'react';
import { ListChecks, Trash2, X } from 'lucide-react';
import {
  clearStudyQueue,
  loadStudyQueueWords,
  removeStudyQueueWords,
  resetStudyQueue,
  type StudyQueueWord,
} from '@/actions/study-queue';
import { Button } from '@/components/ui/button';
import { STUDY_QUEUE_DOC } from '@/lib/docs-links';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { ScrollArea } from '@/components/ui/scroll-area';
import type { StudyPracticeSource } from '@/types/study-practice';

/** 首字母 + 词性 + 释义的首条，一行说清这是哪个词 */
function describeMeanings(meanings: StudyQueueWord['meanings']) {
  const parts = meanings
    .slice(0, 3)
    .map(meaning => [meaning.type, meaning.content].filter(Boolean).join(' '))
    .filter(Boolean);
  return parts.join('；') || '';
}

export function StudyQueueDialog({ open, onOpenChange, source }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  source: StudyPracticeSource;
}) {
  const sourceKey = JSON.stringify(source);
  const [words, setWords] = useState<StudyQueueWord[]>([]);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const reload = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const data = await loadStudyQueueWords(JSON.parse(sourceKey));
      setWords(data.entries);
    } catch (err) {
      console.error('加载背词队列失败:', err);
      setError('加载队列失败，请稍后重试。');
    } finally {
      setLoading(false);
    }
  }, [sourceKey]);

  useEffect(() => {
    if (open) reload();
  }, [open, reload]);

  const remove = async (wordId: number) => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await removeStudyQueueWords(JSON.parse(sourceKey), [wordId]);
      setWords(prev => prev.filter(word => word.wordId !== wordId));
    } catch (err) {
      console.error('移出队列失败:', err);
      setError('移出失败，请稍后重试。');
    } finally {
      setBusy(false);
    }
  };

  const clear = async () => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await clearStudyQueue(JSON.parse(sourceKey));
      await reload();
    } catch (err) {
      console.error('清空队列失败:', err);
      setError('清空失败，请稍后重试。');
    } finally {
      setBusy(false);
    }
  };

  const replace = async () => {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await resetStudyQueue(JSON.parse(sourceKey));
      await reload();
    } catch (err) {
      console.error('换一批失败:', err);
      setError('换批失败，请稍后重试。');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>当前背词队列</DialogTitle>
          <DialogDescription>
            这一批词会连着出在好几道题里。每个词后面写着还要再答对几次：答错一次多加一次，答对一次减掉一次，减到 0 这次就不考它了。
          </DialogDescription>
        </DialogHeader>

        {error && <p role="alert" className="text-sm text-destructive">{error}</p>}

        {loading ? (
          <p className="py-6 text-center text-sm text-muted-foreground">正在读取队列…</p>
        ) : words.length === 0 ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            队列是空的。下次出题会先补到期词，再补新词。
          </p>
        ) : (
          <ScrollArea className="max-h-[50vh]">
            <ul className="divide-y divide-border">
              {words.map(word => (
                <li key={word.wordId} className="flex items-start gap-2 py-2">
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-sm font-medium text-foreground">{word.text}</p>
                    <p className="truncate text-xs text-muted-foreground">
                      {describeMeanings(word.meanings)}
                      {word.everWrong ? ' · 这轮错过' : ''}
                    </p>
                  </div>
                  <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-xs text-muted-foreground" title="答错一次会加回来一次">
                    再答对 {word.err} 次
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    aria-label={`把 ${word.text} 移出队列`}
                    disabled={busy}
                    onClick={() => remove(word.wordId)}
                  >
                    <X className="size-4" />
                  </Button>
                </li>
              ))}
            </ul>
          </ScrollArea>
        )}

        <p className="text-xs text-muted-foreground">
          这批词是怎么挑出来的、什么时候换成新的一批，
          <a href={STUDY_QUEUE_DOC} target="_blank" rel="noopener noreferrer" className="underline underline-offset-2 hover:text-foreground">
            看这里
          </a>
          。
        </p>

        <div className="flex flex-wrap justify-between gap-2 border-t border-border pt-3">
          <Button type="button" variant="outline" size="sm" disabled={busy || loading || !words.length} onClick={clear}>
            <Trash2 className="size-4" /> 清空队列
          </Button>
          <Button type="button" variant="outline" size="sm" disabled={busy || loading || !words.length} onClick={replace}>
            <ListChecks className="size-4" /> 换一批
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
