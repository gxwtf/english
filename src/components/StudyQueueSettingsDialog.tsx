'use client';

import { useEffect, useState, type FormEvent } from 'react';
import { loadStudyQueueSettings, saveStudyQueueSettings } from '@/actions/study-queue';
import { DEFAULT_STUDY_QUEUE_SETTINGS } from '@/lib/spaced-repetition/study-queue';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { STUDY_QUEUE_SETTINGS_DOC } from '@/lib/docs-links';

export function StudyQueueSettingsDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [k, setK] = useState(String(DEFAULT_STUDY_QUEUE_SETTINGS.k));
  const [err, setErr] = useState(String(DEFAULT_STUDY_QUEUE_SETTINGS.err0));
  const [ready, setReady] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open) return;
    let active = true;
    setReady(false);
    setError('');
    loadStudyQueueSettings().then(settings => {
      if (!active) return;
      setK(String(settings.k));
      setErr(String(settings.err0));
      setReady(true);
    }).catch(error => {
      console.error('加载背单词设置失败:', error);
      if (active) setError('加载设置失败，请关闭后重试。');
    });
    return () => { active = false; };
  }, [open]);

  const kValue = Number(k), errValue = Number(err);
  const valid = kValue >= 1 && kValue <= 5 && Number.isInteger(errValue) && errValue >= 1 && errValue <= 5;
  const save = async (event: FormEvent) => {
    event.preventDefault();
    if (!ready || !valid || saving) return;
    setSaving(true);
    setError('');
    try {
      await saveStudyQueueSettings({ k: kValue, err0: errValue });
      onOpenChange(false);
    } catch (error) {
      console.error('保存背单词设置失败:', error);
      setError('保存失败，请稍后重试。');
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>背单词设置</DialogTitle>
          <DialogDescription>设置跟随账号，首页、单词本和巩固练习通用。要不要分批循环，在出题时勾「智能挑选单词」决定。</DialogDescription>
        </DialogHeader>
        <form onSubmit={save} className="space-y-4">
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1">
              <label htmlFor="study-k" className="text-sm font-medium">窗口倍数 k</label>
              <Input id="study-k" type="number" min={1} max={5} step="any" required value={k} onChange={e => setK(e.target.value)} disabled={!ready || saving} />
              <p className="text-xs text-muted-foreground">1–5，可填小数。下一题生效。</p>
            </div>
            <div className="space-y-1">
              <label htmlFor="study-err" className="text-sm font-medium">错误计数初值 err</label>
              <Input id="study-err" type="number" min={1} max={5} step={1} required value={err} onChange={e => setErr(e.target.value)} disabled={!ready || saving} />
              <p className="text-xs text-muted-foreground">1–5 的整数。仅影响之后入队的词。</p>
            </div>
          </div>
          <p className="text-sm text-muted-foreground">
            例如要抽 4 个词，k = 1.5 时就从队列最前面 6 个里挑 4 个。答错一次数字加 1，答对一次减 1，减到 0 这个词这次就不再考了。
            <a href={STUDY_QUEUE_SETTINGS_DOC} target="_blank" rel="noopener noreferrer" className="ml-1 underline underline-offset-2 hover:text-foreground">
              看详细说明
            </a>
          </p>
          {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
          <Button type="submit" disabled={!ready || !valid || saving} className="w-full">{saving ? '保存中…' : '保存设置'}</Button>
        </form>
      </DialogContent>
    </Dialog>
  );
}
