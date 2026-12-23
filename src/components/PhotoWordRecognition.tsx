'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { Highlighter, Image as ImageIcon, LoaderCircle, Plus, TriangleAlert, Wand2, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { TagSelector } from '@/components/TagSelector';
import { PhotoWordResultList } from '@/components/PhotoWordResultList';
import type { PhotoWordEntry } from '@/components/PhotoWordResultList';
import { recognizeWordsFromImage } from '@/actions/image-recognition';
import type { RecognitionResult } from '@/actions/image-recognition';
import { queryWordForms } from '@/actions/query';
import { preparePhotoWordImage } from '@/lib/image-utils';
import { buildLemmaTargets } from '@/lib/photo-word-lemma';
import type { LemmaConvertibleEntry } from '@/lib/photo-word-lemma';
import type { PhotoWordOccurrence } from '@/lib/ocr';
import type { DictionaryEntry } from '@/types/dict';
import type { TagConfig, Word, WordTag } from '@/types/word';
import { saveWord as saveWordAction } from '@/actions/words';
import { useToast } from '@/hooks/use-toast';

interface PhotoWordRecognitionProps {
  isOpen: boolean;
  onClose: () => void;
  queryWord: (word: string) => Promise<DictionaryEntry | null>;
  allTagConfigs: Record<WordTag, TagConfig>;
  onTagsUpdate?: (newTagConfigs: Record<WordTag, TagConfig>) => void;
  allWords?: Word[];
  onWordAdded?: () => void;
  wordbookId?: number;
}

type Polygon = PhotoWordOccurrence['polygon'];

interface ScanEntry extends PhotoWordEntry, LemmaConvertibleEntry {
  polygons: Polygon[];
}

function phraseBox(polygons: Polygon[]): Polygon {
  const baseline = polygons.find(polygon => polygon.length > 1);
  if (!baseline) return [];
  const [[x0, y0], [x1, y1]] = baseline;
  const length = Math.hypot(x1 - x0, y1 - y0);
  const dx = length ? (x1 - x0) / length : 1;
  const dy = length ? (y1 - y0) / length : 0;
  const vertices = polygons.flat();
  const along = vertices.map(([x, y]) => x * dx + y * dy);
  const across = vertices.map(([x, y]) => y * dx - x * dy);
  const left = Math.min(...along);
  const right = Math.max(...along);
  const top = Math.min(...across);
  const bottom = Math.max(...across);
  return [[left, top], [right, top], [right, bottom], [left, bottom]]
    .map(([u, v]) => [u * dx - v * dy, u * dy + v * dx]);
}

function collectEntries(result: RecognitionResult): ScanEntry[] {
  const words = result.words.filter(word => word.occurrence?.decision !== 'confirm');
  const wordsById = new Map(words.flatMap(word =>
    word.occurrence ? [[word.occurrence.id, word] as const] : [],
  ));
  const consumed = new Set<string>();
  const phrases = new Map<string, ScanEntry>();

  for (const { source, entry, wordIds } of result.matchedPhrases ?? []) {
    const members = wordIds.flatMap(id => {
      const word = wordsById.get(id);
      return word?.occurrence ? [word.occurrence] : [];
    });
    if (members.length < 2 || members.length !== wordIds.length) continue;
    for (const id of wordIds) consumed.add(id);

    const key = entry.word.toLowerCase();
    const sourceText = members.map(word => word.text).join(' ') || source;
    const polygon = phraseBox(members.map(word => word.polygon));
    const previous = phrases.get(key);
    if (previous) {
      if (polygon.length) previous.polygons.push(polygon);
      continue;
    }
    phrases.set(key, {
      id: `phrase:${key}`,
      kind: 'phrase',
      text: entry.word,
      sourceText: sourceText.toLowerCase() === key ? undefined : sourceText,
      meanings: entry.meaning,
      selected: entry.meaning,
      polygons: polygon.length ? [polygon] : [],
    });
  }

  const remaining = words.flatMap(({ text, meanings, occurrence }, index): ScanEntry[] => {
    if (occurrence && consumed.has(occurrence.id)) return [];
    return [{
      id: `word:${occurrence?.id ?? index}`,
      kind: 'word',
      text,
      meanings,
      selected: meanings,
      polygons: occurrence?.polygon.length ? [occurrence.polygon] : [],
    }];
  });
  return [...phrases.values(), ...remaining];
}

export const PhotoWordRecognition = ({
  isOpen,
  onClose,
  queryWord,
  allTagConfigs,
  onTagsUpdate,
  onWordAdded,
  wordbookId,
}: PhotoWordRecognitionProps) => {
  const [step, setStep] = useState<'idle' | 'preview' | 'recognizing' | 'results'>('idle');
  const [imageData, setImageData] = useState<string | null>(null);
  const [imageSize, setImageSize] = useState<RecognitionResult['imageSize']>();
  const [entries, setEntries] = useState<ScanEntry[]>([]);
  const [selectedTags, setSelectedTags] = useState<WordTag[]>([]);
  const [markMode, setMarkMode] = useState<'highlight' | 'pen'>('highlight');
  const [preparing, setPreparing] = useState(false);
  const [loadingDefinitions, setLoadingDefinitions] = useState(false);
  const [saving, setSaving] = useState<string>();
  const [error, setError] = useState<string | null>(null);
  const [confirmConvertOpen, setConfirmConvertOpen] = useState(false);
  const [converting, setConverting] = useState(false);
  const recognitionRun = useRef(0);
  const { toast } = useToast();

  useEffect(() => {
    if (!isOpen) return;
    setStep('idle');
    setImageData(null);
    setImageSize(undefined);
    setEntries([]);
    setSelectedTags([]);
    setMarkMode('highlight');
    setPreparing(false);
    setLoadingDefinitions(false);
    setSaving(undefined);
    setError(null);
    setConfirmConvertOpen(false);
    setConverting(false);
    return () => { recognitionRun.current += 1; };
  }, [isOpen]);

  const handleFileChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = '';
    if (!file) return;

    const run = ++recognitionRun.current;
    setPreparing(true);
    setLoadingDefinitions(false);
    setError(null);
    try {
      const { dataUrl } = await preparePhotoWordImage(file);
      if (run !== recognitionRun.current) return;
      setImageData(dataUrl);
      setImageSize(undefined);
      setEntries([]);
      setStep('preview');
    } catch (err) {
      console.error('图片处理失败:', err);
      if (run === recognitionRun.current) {
        setError(err instanceof Error && err.message.startsWith('图片') ? err.message : '图片处理失败，请重试');
      }
    } finally {
      if (run === recognitionRun.current) setPreparing(false);
    }
  };

  const handleRecognize = async () => {
    if (!imageData || preparing) return;

    const run = ++recognitionRun.current;
    setError(null);
    setStep('recognizing');
    let result: RecognitionResult;
    try {
      result = await recognizeWordsFromImage({ base64Image: imageData, markMode });
    } catch (err) {
      if (run !== recognitionRun.current) return;
      console.error('识别失败:', err);
      setError(err instanceof Error ? err.message : '识别失败，请重试');
      setStep('preview');
      return;
    }
    if (run !== recognitionRun.current) return;
    if (result.status === 'retake') {
      setError('没有在照片中读到清晰的印刷文字，请重拍');
      setStep('preview');
      return;
    }

    const results = collectEntries(result);
    const texts = [...new Set(results.filter(entry => entry.kind === 'word' && !entry.meanings.length)
      .map(entry => entry.text))];
    setImageSize(result.imageSize);
    setEntries(results);
    setLoadingDefinitions(texts.length > 0);
    setStep('results');
    if (!texts.length) return;

    const definitions = await Promise.allSettled(texts.map(async text => queryWord(text)));
    if (run !== recognitionRun.current) return;
    const infoByText = new Map(texts.map((text, index) => {
      const definition = definitions[index];
      const value = definition.status === 'fulfilled' ? definition.value : null;
      return [text, {
        meanings: value?.meaning ?? [],
        lemma: value?.lemma,
        lemmaMeanings: value?.lemmaMeaning,
      }] as const;
    }));
    setEntries(previous => previous.map(entry => {
      if (entry.kind !== 'word' || entry.meanings.length) return entry;
      const info = infoByText.get(entry.text);
      if (!info) return entry;
      return {
        ...entry,
        meanings: info.meanings,
        selected: info.meanings,
        lemma: info.lemma,
        lemmaMeanings: info.lemmaMeanings,
      };
    }));
    setLoadingDefinitions(false);
  };

  const handleSave = async (target?: PhotoWordEntry) => {
    if (saving || (loadingDefinitions && target?.kind !== 'phrase')) return;
    const targets = target ? [target] : entries;
    if (!targets.length) return;

    const run = recognitionRun.current;
    setSaving(target?.id ?? 'all');
    setError(null);
    const savedIds = new Set<string>();
    for (const entry of targets) {
      try {
        await saveWordAction({ text: entry.text, meanings: entry.selected, tags: selectedTags, wordbookId });
        savedIds.add(entry.id);
      } catch (err) {
        console.error(`保存 ${entry.text} 失败:`, err);
      }
    }

    if (run === recognitionRun.current) {
      setEntries(previous => previous.filter(entry => !savedIds.has(entry.id)));
    }

    try {
      if (savedIds.size) await onWordAdded?.();
    } catch (err) {
      console.error('刷新单词本失败:', err);
      if (run === recognitionRun.current) setError('结果已保存，暂时无法刷新单词本');
      return;
    } finally {
      if (run === recognitionRun.current) setSaving(undefined);
    }

    if (run !== recognitionRun.current) return;
    const failed = targets.length - savedIds.size;
    if (failed) {
      setError(`${failed} 项添加失败，请重试`);
    } else if (!target) {
      onClose();
    }
  };

  const updateEntry = (
    id: string,
    patch: Pick<PhotoWordEntry, 'text' | 'meanings' | 'selected'>,
  ) => {
    setEntries(previous => previous.map(entry => {
      if (entry.id !== id) return entry;
      // 手动改成别的词后，自动还原出的原形就不再适用，清掉以免又被覆盖回去
      const nextText = patch.text.trim().toLowerCase();
      const stillKnown = nextText === entry.text.trim().toLowerCase()
        || (!!entry.lemma && nextText === entry.lemma.trim().toLowerCase());
      return stillKnown
        ? { ...entry, ...patch, meaningsEdited: true }
        : { ...entry, ...patch, lemma: undefined, lemmaMeanings: undefined };
    }));
  };

  // 「转化为原型」：把能还原的词换成原型后一次性入库，同一个原型只入一条
  const lemmaTargets = useMemo(() => buildLemmaTargets(entries), [entries]);
  const convertibleCount = lemmaTargets.filter(target => target.converted).length;

  const handleConvertToLemma = async () => {
    if (converting || saving || loadingDefinitions || !lemmaTargets.length) return;

    const run = recognitionRun.current;
    setConverting(true);
    setError(null);
    const savedIds = new Set<string>();
    for (const target of lemmaTargets) {
      try {
        await saveWordAction({
          text: target.text,
          meanings: target.selected,
          tags: selectedTags,
          wordbookId,
        });
        savedIds.add(target.entry.id);
      } catch (err) {
        console.error(`保存 ${target.text} 失败:`, err);
      }
    }

    if (run === recognitionRun.current) {
      setEntries(previous => previous.filter(entry => !savedIds.has(entry.id)));
      setConverting(false);
      const failed = lemmaTargets.length - savedIds.size;
      if (failed) {
        setError(`${failed} 个单词添加失败，请重试`);
      } else {
        toast({
          variant: 'success',
          title: `已添加 ${savedIds.size} 个单词`,
          description: convertibleCount > 0
            ? `其中 ${convertibleCount} 个已转化为原型，重复的已自动合并`
            : '重复的单词已自动合并',
        });
      }
    }

    try {
      if (savedIds.size) await onWordAdded?.();
    } catch (err) {
      console.error('刷新单词本失败:', err);
      if (run === recognitionRun.current) setError('单词已添加，暂时无法刷新单词本');
    }

    if (run !== recognitionRun.current) return;
    setConfirmConvertOpen(false);
  };

  const isResults = step === 'results';
  const close = () => { if (!saving) onClose(); };

  return (
    <>
      <input id="photo-word-upload" type="file" accept="image/*" className="hidden" onChange={handleFileChange} />
      <Dialog open={isOpen} onOpenChange={open => { if (!open) close(); }}>
        <DialogContent
          aria-describedby={undefined}
          className={`grid-rows-[auto_minmax(0,1fr)] max-h-[90dvh] gap-0 overflow-hidden p-0 ${isResults ? 'sm:max-w-5xl' : 'sm:max-w-2xl'}`}
          showCloseButton={false}
        >
          <div className="flex items-center justify-between gap-3 border-b p-4 sm:p-5">
            <div className="flex min-w-0 items-center gap-2">
              <Highlighter aria-hidden="true" className="size-5 shrink-0 text-brand-crimson" />
              <DialogTitle className="leading-snug">拍照识别标记词</DialogTitle>
            </div>
            <Button size="icon-sm" variant="ghost" aria-label="关闭" disabled={!!saving} onClick={close}>
              <X />
            </Button>
          </div>

          <div className="min-h-0 space-y-4 overflow-y-auto p-4 sm:p-5">
            {error && <p role="alert" className="rounded-md bg-destructive/10 px-3 py-2 text-sm text-destructive">{error}</p>}
            {step === 'idle' && (
              <div className="flex flex-col items-center gap-3 py-12">
                <p className="text-sm text-muted-foreground">{preparing ? '正在处理图片…' : '选择一张带有标记的照片'}</p>
                <Button asChild>
                  <label htmlFor="photo-word-upload" className="cursor-pointer">
                    <ImageIcon />
                    选择图片
                  </label>
                </Button>
              </div>
            )}

            {step === 'preview' && imageData && (
              <div className="space-y-4">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src={imageData} alt="待识别照片" className="mx-auto block max-h-[45dvh] max-w-full rounded-md" />
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label className="flex items-center gap-2 text-sm">
                    标记方式
                    <select id="photo-mark-mode" className="rounded-md border bg-background px-2 py-1" value={markMode}
                      onChange={event => setMarkMode(event.target.value === 'pen' ? 'pen' : 'highlight')}>
                      <option value="highlight">荧光笔</option>
                      <option value="pen">荧光笔、红圈和红笔多划线</option>
                    </select>
                  </label>
                  <Button asChild size="sm" variant="outline">
                    <label htmlFor="photo-word-upload" className="cursor-pointer">重选图片</label>
                  </Button>
                </div>
                <TagSelector allTagConfigs={allTagConfigs} selectedTags={selectedTags}
                  onTagsChange={setSelectedTags} onTagsUpdate={onTagsUpdate} />
                <Button className="w-full" disabled={preparing} onClick={handleRecognize}>
                  {preparing ? '正在处理图片…' : '开始识别'}
                </Button>
              </div>
            )}

            {step === 'recognizing' && (
              <div role="status" className="flex items-center justify-center gap-2 py-12 text-sm">
                <LoaderCircle aria-hidden="true" className="size-4 motion-safe:animate-spin" />
                正在识别照片…
              </div>
            )}

            {isResults && (
              <div className="grid min-w-0 gap-5 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
                {imageData && (
                  <div className="min-w-0 lg:sticky lg:top-0 lg:self-start">
                    <figure className="relative mx-auto w-fit max-w-full overflow-hidden rounded-md ring-1 ring-border">
                      {/* eslint-disable-next-line @next/next/no-img-element */}
                      <img src={imageData} alt="整页识别原图" className="block h-auto max-h-[68dvh] w-auto max-w-full" />
                      {imageSize && (
                        <svg viewBox={`0 0 ${imageSize.width} ${imageSize.height}`} preserveAspectRatio="none"
                          aria-hidden="true" className="pointer-events-none absolute inset-0 h-full w-full">
                          {entries.flatMap(entry => entry.polygons.map((polygon, index) => (
                            <polygon key={`${entry.id}:${index}`}
                              points={polygon.map(point => point.join(',')).join(' ')}
                              className={entry.kind === 'phrase' ? 'fill-violet-500/20 stroke-violet-600 dark:fill-violet-400/25 dark:stroke-violet-400' : 'fill-blue-500/15 stroke-blue-600 dark:fill-blue-400/20 dark:stroke-blue-400'}
                              strokeWidth="2" vectorEffect="non-scaling-stroke" />
                          )))}
                        </svg>
                      )}
                    </figure>
                  </div>
                )}

                <section className="min-w-0 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="text-base font-semibold">识别结果 ({entries.length})</h3>
                    <div className="flex flex-wrap items-center gap-2">
                      {entries.length > 0 && (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={!!saving || converting || loadingDefinitions || !lemmaTargets.length}
                          onClick={() => setConfirmConvertOpen(true)}
                        >
                          <Wand2 />
                          转化为原型
                        </Button>
                      )}
                      {entries.length > 0 && (
                        <Button size="sm" disabled={!!saving || converting || loadingDefinitions} onClick={() => handleSave()}>
                          <Plus />
                          {saving === 'all' ? '正在添加…' : '全部添加'}
                        </Button>
                      )}
                    </div>
                  </div>
                  <TagSelector allTagConfigs={allTagConfigs} selectedTags={selectedTags}
                    onTagsChange={setSelectedTags} onTagsUpdate={onTagsUpdate} />
                  {loadingDefinitions && <p role="status" className="text-sm text-muted-foreground">正在查询单词释义…</p>}
                  <PhotoWordResultList
                    entries={entries}
                    saving={saving}
                    loadingDefinitions={loadingDefinitions}
                    disabled={!!saving}
                    onSave={entry => handleSave(entry)}
                    onUpdate={updateEntry}
                    queryWord={queryWord}
                    queryWordForms={queryWordForms}
                  />
                </section>
              </div>
            )}
          </div>
        </DialogContent>
      </Dialog>

      <Dialog open={confirmConvertOpen} onOpenChange={open => { if (!converting) setConfirmConvertOpen(open); }}>
        <DialogContent aria-describedby={undefined} className="sm:max-w-md" showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>转化为原型并添加？</DialogTitle>
            <DialogDescription>
              将把识别结果里的 {lemmaTargets.length} 个单词加入单词本
              {convertibleCount > 0 ? `，其中 ${convertibleCount} 个会换成原型` : ''}
              ，重复的会自动合并。
            </DialogDescription>
          </DialogHeader>

          <p
            role="note"
            className="flex items-start gap-2 rounded-md bg-destructive/10 px-3 py-2 text-sm text-destructive"
          >
            <TriangleAlert aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
            <span>添加后不能撤销。需要保留原词的，请先单独点「添加」，再执行转化。</span>
          </p>

          {convertibleCount > 0 && (
            <ul className="max-h-56 space-y-1 overflow-y-auto rounded-md border p-2 text-sm">
              {lemmaTargets.filter(target => target.converted).slice(0, 8).map(target => (
                <li key={target.entry.id} className="flex items-center gap-1.5">
                  <span lang="en" className="text-muted-foreground line-through">{target.entry.text}</span>
                  <span aria-hidden="true" className="text-muted-foreground">→</span>
                  <span lang="en" className="font-medium">{target.text}</span>
                </li>
              ))}
              {convertibleCount > 8 && (
                <li className="text-xs text-muted-foreground">还有 {convertibleCount - 8} 个…</li>
              )}
            </ul>
          )}

          <DialogFooter>
            <Button variant="ghost" disabled={converting} onClick={() => setConfirmConvertOpen(false)}>
              取消
            </Button>
            <Button disabled={converting} onClick={handleConvertToLemma}>
              <Wand2 />
              {converting ? '正在添加…' : '确认添加'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
};
