'use client';

import { useEffect, useState } from 'react';
import { BookOpen, ListChecks } from 'lucide-react';
import { loadStudyQueueStatus, resetStudyQueue } from '@/actions/study-queue';
import { Button } from '@/components/ui/button';
import { StudyQueueDialog } from '@/components/StudyQueueDialog';
import { STUDY_QUEUE_DOC } from '@/lib/docs-links';
import type { StudyPracticeSource } from '@/types/study-practice';

/** 出题弹窗里的队列状态行：当前这一批多大、能不能换一批、去哪儿看文档 */
export function StudyQueueStatus({ source, active = true }: { source: StudyPracticeSource; active?: boolean }) {
  const scopeKey = JSON.stringify(source);
  const [status, setStatus] = useState<Awaited<ReturnType<typeof loadStudyQueueStatus>>>();
  const [resetting, setResetting] = useState(false);
  const [message, setMessage] = useState('');
  const [showQueue, setShowQueue] = useState(false);

  const load = () => {
    if (!active) return;
    setStatus(undefined);
    setMessage('');
    loadStudyQueueStatus(JSON.parse(scopeKey)).then(setStatus).catch(error => {
      console.error('加载背词队列失败:', error);
      setMessage('暂时无法读取队列进度。');
    });
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, active]);

  const replace = async () => {
    setResetting(true);
    setMessage('');
    try {
      await resetStudyQueue(source);
      setStatus(await loadStudyQueueStatus(source));
      setMessage('下次出题会优先换入其他合适的词。');
    } catch (error) {
      console.error('更换背词队列失败:', error);
      setMessage('换批失败，请稍后重试。');
    } finally {
      setResetting(false);
    }
  };

  // 这次没勾「智能挑选单词」就不走队列，状态栏和入口一起隐掉
  if (!active) return null;

  return (
    <div className="mb-3 rounded-md border border-border bg-background/60 px-3 py-2 text-xs text-muted-foreground">
      <div className="flex min-h-7 flex-wrap items-center justify-between gap-1">
        <p>{status ? `当前这批 ${status.size} 词，会连着考几道题` : (!message && '正在读取队列…')}</p>
        <div className="flex items-center gap-1">
          {status && (
            <>
              <Button type="button" size="sm" variant="ghost" onClick={() => setShowQueue(true)} title="查看并管理这一批词">
                <ListChecks className="size-4" /> 查看队列
              </Button>
              <Button type="button" size="sm" variant="ghost" disabled={!status.size || resetting} onClick={replace} title="更换队列，不影响长期复习记录">
                换一批
              </Button>
            </>
          )}
        </div>
      </div>
      <>
        <p className="mt-1">
          <a
            href={STUDY_QUEUE_DOC}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 underline underline-offset-2 hover:text-foreground"
          >
            <BookOpen className="size-3" />
            不懂「分批循环」怎么挑词？看这里
          </a>
        </p>
      </>
      {message && <p role="status">{message}</p>}
      {showQueue && (
        <StudyQueueDialog
          open={showQueue}
          onOpenChange={(open) => {
            setShowQueue(open);
            if (!open) load();
          }}
          source={source}
        />
      )}
    </div>
  );
}
