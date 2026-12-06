'use client';

import { useEffect, useRef, useState } from 'react';
import { Check, Pencil, X } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import type { WordForm } from '@/lib/dict/ecdict';
import type { DictionaryEntry, Meaning } from '@/types/dict';

/** 识别结果里的一条待入库项（单词或词组） */
export interface PhotoWordEntry {
  id: string;
  kind: 'word' | 'phrase';
  text: string;
  /** 词组才有：照片里的原始写法（例如 `make up` 命中词典的 `make-up`） */
  sourceText?: string;
  meanings: Meaning[];
  /** 用户勾选保留的释义，默认等于 meanings */
  selected: Meaning[];
}

interface PhotoWordResultListProps {
  entries: PhotoWordEntry[];
  /** 正在添加的条目 id，或全部添加时的 `all` */
  saving?: string;
  /** 释义仍在查询中：单词的「添加」按钮暂不可用，避免把空释义存进去 */
  loadingDefinitions?: boolean;
  disabled?: boolean;
  onSave: (entry: PhotoWordEntry) => void;
  onUpdate: (id: string, patch: Pick<PhotoWordEntry, 'text' | 'meanings' | 'selected'>) => void;
  queryWord: (word: string) => Promise<DictionaryEntry | null>;
  queryWordForms: (word: string) => Promise<WordForm[]>;
}

const meaningKey = (meaning: Meaning) => `${meaning.type}\u0000${meaning.content}`;

export function PhotoWordResultList({
  entries,
  saving,
  loadingDefinitions = false,
  disabled = false,
  onSave,
  onUpdate,
  queryWord,
  queryWordForms,
}: PhotoWordResultListProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const editingEntry = entries.find(entry => entry.id === editingId);

  // 条目被添加后列表里就没有它了，编辑态要跟着关掉
  useEffect(() => {
    if (editingId && !entries.some(entry => entry.id === editingId)) setEditingId(null);
  }, [editingId, entries]);

  if (!entries.length) {
    return <p className="text-sm text-muted-foreground">没有可添加的单词或词组。</p>;
  }

  return (
    <>
      <p className="text-xs text-muted-foreground">
        每个词都可以先「编辑」：改成原形 / 单复数，或只保留需要的释义，再添加。
      </p>
      <ul className="divide-y rounded-md border">
        {entries.map(entry => {
          if (entry.id === editingId && editingEntry) {
            return (
              <li key={entry.id} className="p-3">
                <EntryEditor
                  entry={editingEntry}
                  entryLoading={loadingDefinitions && editingEntry.kind === 'word' && editingEntry.meanings.length === 0}
                  queryWord={queryWord}
                  queryWordForms={queryWordForms}
                  onCancel={() => setEditingId(null)}
                  onSave={patch => {
                    onUpdate(entry.id, patch);
                    setEditingId(null);
                  }}
                />
              </li>
            );
          }

          const picked = entry.selected.length;
          const total = entry.meanings.length;
          return (
            <li key={entry.id} className="flex flex-wrap items-start justify-between gap-3 p-3">
              <div className="min-w-0 flex-1 space-y-1 break-words text-sm">
                <p className="font-semibold">
                  <span lang="en">{entry.text}</span>
                  {entry.kind === 'phrase' && (
                    <span className="ml-2 rounded bg-violet-500/10 px-1.5 py-0.5 text-xs font-medium text-violet-700 dark:bg-violet-400/20 dark:text-violet-300">
                      词组
                    </span>
                  )}
                </p>
                {entry.sourceText && (
                  <p className="text-xs text-muted-foreground">
                    原文 <span lang="en">{entry.sourceText}</span>
                  </p>
                )}
                <p className="text-muted-foreground">
                  {picked > 0
                    ? entry.selected.map(meaning => meaning.content).join('；')
                    : total > 0
                      ? '未保留任何释义，无法添加'
                      : '词典中未找到释义'}
                </p>
                {total > 0 && picked !== total && (
                  <p className="text-xs text-muted-foreground">
                    保留 {picked}/{total} 个释义
                  </p>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={disabled || !!saving}
                  aria-label={`编辑${entry.kind === 'phrase' ? '词组' : '单词'} ${entry.text}`}
                  onClick={() => setEditingId(entry.id)}
                >
                  <Pencil />
                  编辑
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={
                    disabled ||
                    !!saving ||
                    (loadingDefinitions && entry.kind === 'word') ||
                    (total > 0 && picked === 0)
                  }
                  aria-label={`添加${entry.kind === 'phrase' ? '词组' : '单词'} ${entry.text}`}
                  onClick={() => onSave(entry)}
                >
                  {saving === entry.id ? '添加中' : '添加'}
                </Button>
              </div>
            </li>
          );
        })}
      </ul>
    </>
  );
}

interface EntryEditorProps {
  entry: PhotoWordEntry;
  /** 该词的首轮释义还在查询中（列表刚打开、词典还没返回） */
  entryLoading?: boolean;
  queryWord: (word: string) => Promise<DictionaryEntry | null>;
  queryWordForms: (word: string) => Promise<WordForm[]>;
  onCancel: () => void;
  onSave: (patch: Pick<PhotoWordEntry, 'text' | 'meanings' | 'selected'>) => void;
}

function EntryEditor({ entry, entryLoading = false, queryWord, queryWordForms, onCancel, onSave }: EntryEditorProps) {
  const [text, setText] = useState(entry.text);
  const [meanings, setMeanings] = useState<Meaning[]>(entry.meanings);
  const [selected, setSelected] = useState<Set<string>>(
    () => new Set(entry.selected.map(meaningKey)),
  );
  const [forms, setForms] = useState<WordForm[]>([]);
  const [loadingMeanings, setLoadingMeanings] = useState(false);
  const [loadingForms, setLoadingForms] = useState(false);
  const lookupRun = useRef(0);
  const inputId = `photo-word-edit-${entry.id.replace(/[^a-zA-Z0-9_-]/g, '-')}`;

  useEffect(() => {
    let cancelled = false;
    setLoadingForms(true);
    queryWordForms(entry.text)
      .then(list => {
        if (!cancelled) setForms(list);
      })
      .catch(err => {
        console.error('查询词形失败:', err);
        if (!cancelled) setForms([]);
      })
      .finally(() => {
        if (!cancelled) setLoadingForms(false);
      });
    return () => {
      cancelled = true;
    };
  }, [entry.text, queryWordForms]);

  // 改了拼写就按新词重新查释义（原形/单复数切换后释义会完全不同）
  useEffect(() => {
    const next = text.trim();
    if (!next) return;
    if (next.toLowerCase() === entry.text.trim().toLowerCase()) {
      setMeanings(entry.meanings);
      setSelected(new Set(entry.selected.map(meaningKey)));
      return;
    }

    const timer = setTimeout(async () => {
      const run = ++lookupRun.current;
      setLoadingMeanings(true);
      try {
        const [definition, nextForms] = await Promise.all([
          queryWord(next),
          queryWordForms(next),
        ]);
        if (run !== lookupRun.current) return;
        const found = definition?.meaning ?? [];
        setMeanings(found);
        setSelected(new Set(found.map(meaningKey)));
        setForms(nextForms);
      } catch (err) {
        console.error('查询释义失败:', err);
        if (run === lookupRun.current) {
          setMeanings([]);
          setSelected(new Set());
        }
      } finally {
        if (run === lookupRun.current) setLoadingMeanings(false);
      }
    }, 400);

    return () => clearTimeout(timer);
  }, [text, entry, queryWord, queryWordForms]);

  const toggleMeaning = (meaning: Meaning) => {
    setSelected(previous => {
      const next = new Set(previous);
      const key = meaningKey(meaning);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const waitingDefinitions = entryLoading && meanings.length === 0 && !loadingMeanings;
  const canSave = !!text.trim() && !loadingMeanings && !waitingDefinitions
    && (meanings.length === 0 || selected.size > 0);

  const submit = (event: React.FormEvent) => {
    event.preventDefault();
    if (!canSave) return;
    onSave({
      text: text.trim(),
      meanings,
      selected: meanings.filter(meaning => selected.has(meaningKey(meaning))),
    });
  };

  return (
    <form className="space-y-3 text-sm" onSubmit={submit}>
      <div className="space-y-1.5">
        <Label htmlFor={inputId} className="text-xs text-muted-foreground">
          单词 / 词组
        </Label>
        <Input
          id={inputId}
          value={text}
          lang="en"
          autoFocus
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          onChange={event => setText(event.target.value)}
          aria-describedby={`${inputId}-hint`}
        />
      </div>

      {(loadingForms || forms.length > 0) && (
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-xs text-muted-foreground">
            {loadingForms ? '正在查词形…' : '换词形'}
          </span>
          {forms.map(form => (
            <button
              key={`${form.label}:${form.text}`}
              type="button"
              onClick={() => setText(form.text)}
              className="rounded-full border px-2 py-0.5 text-xs transition-colors hover:bg-accent focus-visible:border-ring focus-visible:ring-ring/50 focus-visible:ring-[3px] outline-none"
            >
              <span lang="en" className="font-medium">
                {form.text}
              </span>
              <span className="ml-1 text-muted-foreground">{form.label}</span>
            </button>
          ))}
        </div>
      )}

      <div className="space-y-1.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs text-muted-foreground">
            保留哪些释义{meanings.length > 0 ? `（共 ${meanings.length} 个，已选 ${selected.size}）` : ''}
          </span>
          {meanings.length > 0 && (
            <div className="flex gap-2">
              <button
                type="button"
                className="text-xs text-primary underline-offset-2 hover:underline"
                onClick={() => setSelected(new Set(meanings.map(meaningKey)))}
              >
                全选
              </button>
              <button
                type="button"
                className="text-xs text-muted-foreground underline-offset-2 hover:underline"
                onClick={() => setSelected(new Set())}
              >
                全不选
              </button>
            </div>
          )}
        </div>

        {loadingMeanings || waitingDefinitions ? (
          <p role="status" className="text-xs text-muted-foreground">
            正在查询「{text.trim()}」的释义…
          </p>
        ) : meanings.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            {text.trim() ? '词典中未找到该词的释义，可按原样添加。' : '输入单词后会查询释义。'}
          </p>
        ) : (
          <ul className="max-h-56 space-y-1 overflow-y-auto pr-1">
            {meanings.map((meaning, index) => {
              const key = meaningKey(meaning);
              const checked = selected.has(key);
              return (
                <li key={`${index}:${key}`}>
                  <label className="flex cursor-pointer items-start gap-2 rounded-md px-2 py-1.5 hover:bg-accent">
                    <Checkbox
                      checked={checked}
                      onCheckedChange={() => toggleMeaning(meaning)}
                      className="mt-0.5"
                    />
                    <span className="min-w-0 break-words">
                      <Badge variant="secondary" className="mr-1.5">
                        {meaning.type}
                      </Badge>
                      <span>{meaning.content}</span>
                    </span>
                  </label>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2">
        <p id={`${inputId}-hint`} className="text-xs text-muted-foreground">
          {waitingDefinitions
            ? '释义查询完成后即可保存。'
            : meanings.length > 0 && selected.size === 0
              ? '至少保留一个释义才能添加。'
              : '改完点「保存」，列表里会按新词形和所选释义添加。'}
        </p>
        <div className="flex shrink-0 gap-2">
          <Button type="button" size="sm" variant="ghost" onClick={onCancel}>
            <X />
            取消
          </Button>
          <Button type="submit" size="sm" disabled={!canSave}>
            <Check />
            保存
          </Button>
        </div>
      </div>
    </form>
  );
}
