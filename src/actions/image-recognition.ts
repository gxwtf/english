'use server';

import { recognizeHighlightedImage, recognizePhotoV2 } from '@/lib/ocr';
import type { OCRWordResult, PhotoPhraseOccurrence, PhotoWordOccurrence } from '@/lib/ocr';
import { queryPhrase } from '@/lib/dict/query';
import type { DictionaryEntry, Meaning } from '@/types/dict';
import { getAuthUser } from './auth';

export interface RecognizedWord {
  text: string;
  meanings: Meaning[];
  occurrence?: PhotoWordOccurrence;
}

export interface RecognizedPhrase {
  source: string;
  entry: DictionaryEntry;
  wordIds: string[];
}

export interface RecognitionResult {
  words: RecognizedWord[];
  phrases?: PhotoPhraseOccurrence[];
  matchedPhrases?: RecognizedPhrase[];
  thinking: string;
  timing: {
    transform: number;
    enhance: number;
    ocr: number;
    mask: number;
    total: number;
  };
  stats: {
    totalWords: number;
    highlightedCount: number;
  };
  imageSize?: { width: number; height: number };
  status?: 'ok' | 'partial' | 'retake';
}

function matchPhotoPhrases(words: RecognizedWord[], groups: PhotoPhraseOccurrence[] = []): RecognizedPhrase[] {
  const textById = new Map(words.flatMap(({ text, occurrence }) =>
    occurrence?.decision === 'auto' ? [[occurrence.id, text.trim()] as const] : [],
  ));
  const dictionary = new Map<string, DictionaryEntry | null>();
  return groups.flatMap(({ wordIds }) => {
    const best = new Array<{ covered: number; count: number; end: number; phrase?: RecognizedPhrase }>(wordIds.length + 1);
    best[wordIds.length] = { covered: 0, count: 0, end: wordIds.length };
    for (let start = wordIds.length - 1; start >= 0; start--) {
      const next = best[start + 1];
      best[start] = { covered: next.covered, count: next.count, end: start + 1 };
      let source = textById.get(wordIds[start]);
      if (!source) continue;
      for (let end = start + 2; end <= Math.min(wordIds.length, start + 8); end++) {
        const text = textById.get(wordIds[end - 1]);
        if (!text) break;
        source += ` ${text}`;
        if (source.length > 240) break;
        const key = source.toLowerCase();
        if (!dictionary.has(key)) dictionary.set(key, queryPhrase(key));
        const entry = dictionary.get(key);
        if (!entry?.meaning.length) continue;
        const covered = end - start + best[end].covered;
        const count = 1 + best[end].count;
        const current = best[start];
        if (covered > current.covered || (covered === current.covered && count <= current.count)) {
          best[start] = { covered, count, end, phrase: { source, entry, wordIds: wordIds.slice(start, end) } };
        }
      }
    }
    const matches: RecognizedPhrase[] = [];
    for (let index = 0; index < wordIds.length; index = best[index].end) {
      const phrase = best[index].phrase;
      if (phrase) matches.push(phrase);
    }
    return matches;
  });
}

function legacyPhotoResults(highlighted: OCRWordResult[]) {
  const ordered = [...highlighted].sort((a, b) => a.bbox.y0 - b.bbox.y0 || a.bbox.x0 - b.bbox.x0);
  const lines: OCRWordResult[][] = [];
  for (const word of ordered) {
    const line = lines.at(-1);
    const first = line?.[0].bbox;
    if (line && first && Math.abs(word.bbox.y0 - first.y0) <= (first.y1 - first.y0) * 0.3) line.push(word);
    else lines.push([word]);
  }
  const words: RecognizedWord[] = [];
  const groups: PhotoPhraseOccurrence[] = [];
  for (const line of lines) {
    let wordIds: string[] = [];
    let previous: OCRWordResult['bbox'] | undefined;
    for (const { text, bbox, polygon } of line.sort((a, b) => a.bbox.x0 - b.bbox.x0)) {
      const id = `legacy-${words.length}`;
      words.push({ text, meanings: [], occurrence: polygon ? { id, text, polygon, decision: 'auto' } : undefined });
      const height = bbox.y1 - bbox.y0;
      const gap = previous ? bbox.x0 - previous.x1 : 0;
      if (!polygon || gap < -0.2 * height || gap > 0.65 * height) {
        if (wordIds.length > 1) groups.push({ wordIds });
        wordIds = [];
      }
      if (polygon) wordIds.push(id);
      previous = bbox;
    }
    if (wordIds.length > 1) groups.push({ wordIds });
  }
  return { words, matchedPhrases: matchPhotoPhrases(words, groups) };
}

export async function recognizeWordsFromImage(
  { base64Image, markMode = 'highlight' }: { base64Image: string; markMode?: 'highlight' | 'pen' }
): Promise<RecognitionResult> {
  if (!await getAuthUser()) throw new Error('请登录后使用拍照识词');
  if (typeof base64Image !== 'string') throw new Error('请选择有效的图片');
  const image = base64Image.startsWith('data:') ? base64Image.slice(base64Image.indexOf(',') + 1) : base64Image;
  if (!image || image.length > 16 * 1024 * 1024) throw new Error('请选择 12 MB 以下的图片');

  if (process.env.PHOTO_WORD_OCR_V2 === '1') {
    try {
      const result = await recognizePhotoV2(image, markMode === 'pen' ? 'mixed' : 'highlight');
      const words = result.words.flatMap(({ id, text, polygon, decision }) => decision !== 'auto' ? [] : [{
        text, meanings: [], occurrence: { id, text, polygon, decision },
      }]);
      const autoCount = words.length;
      const { prepare, mask, ocr, align } = result.stagesMs;
      return {
        words,
        phrases: result.phrases,
        matchedPhrases: matchPhotoPhrases(words, result.phrases),
        imageSize: { width: result.width, height: result.height },
        status: result.status,
        stats: { totalWords: result.words.length, highlightedCount: autoCount },
        thinking: `找到 ${autoCount} 个标记词\n识别用时 ${(result.latencyMs / 1000).toFixed(2)} 秒`,
        timing: { transform: prepare / 1000, enhance: 0, ocr: ocr / 1000,
          mask: (mask + align) / 1000, total: result.latencyMs / 1000 },
      };
    } catch (error) {
      console.error('拍照识词 v2 失败:', error instanceof Error ? error.message : error);
      throw new Error('暂时无法识别这张照片，请重试');
    }
  }

  try {
    const result = await recognizeHighlightedImage(Buffer.from(image, 'base64'));

    const thinkingParts: string[] = [
      `OCR识别${result.stats.totalWords}个单词 → HSV高亮检测 → 标记${result.stats.highlightedCount}个`,
      `耗时: 透视变换${result.timing.transform}s + 光照归一化${result.timing.enhance}s + OCR${result.timing.ocr}s + 高亮检测${result.timing.mask}s = 总计${result.timing.total}s`,
    ];

    result.words.filter(w => w.isHighlighted).forEach(w => {
      thinkingParts.push(`✓ ${w.text}: 高亮占比=${(w.highlightRatio * 100).toFixed(0)}%`);
    });

    return {
      ...legacyPhotoResults(result.words.filter(w => w.isHighlighted)),
      imageSize: result.imageSize,
      thinking: thinkingParts.join('\n'),
      timing: result.timing,
      stats: result.stats,
    };
  } catch (error) {
    console.error('识别单词失败:', error instanceof Error ? error.message : error);
    throw new Error('识别单词失败，请重试');
  }
}
