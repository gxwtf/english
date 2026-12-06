import type { Meaning } from '@/types/dict';

/** 拍照识词结果里参与「转化为原型」的最小字段集合 */
export interface LemmaConvertibleEntry {
  id: string;
  kind: 'word' | 'phrase';
  text: string;
  /** 照片里的原始写法；转换后用它显示「原文 went」 */
  sourceText?: string;
  meanings: Meaning[];
  /** 用户勾选保留的释义 */
  selected: Meaning[];
  /** 当前词是变形时，词典还原出的原型 */
  lemma?: string;
  /** 原型自身的释义 */
  lemmaMeanings?: Meaning[];
  /** 用户手动改过这条的释义，转换时以用户的为准 */
  meaningsEdited?: boolean;
}

export interface LemmaConversionResult<T extends LemmaConvertibleEntry> {
  entries: T[];
  /** 被合并掉的条目数（变形词 + 重复词） */
  merged: number;
}

const keyOf = (text: string) => text.trim().toLowerCase();

function isConvertible(entry: LemmaConvertibleEntry): boolean {
  return entry.kind === 'word'
    && !!entry.lemma
    && (entry.meaningsEdited || (entry.lemmaMeanings?.length ?? 0) > 0)
    && keyOf(entry.lemma!) !== keyOf(entry.text);
}

/**
 * 把识别结果里的变形词统一换成原型：
 * 1. 本身就是原形的词条优先占位（避免 went 先出现时把真正的 go 顶掉）；
 * 2. 变形词换成原型后，如果原型已经在结果里，就把这条变形词移除；
 * 3. 相同的词只保留第一条。
 *
 * 只返回新数组，不修改入参——取消勾选时重新用原始结果跑一遍即可复原。
 */
export function applyLemmaConversion<T extends LemmaConvertibleEntry>(
  entries: T[],
): LemmaConversionResult<T> {
  const keptIds = new Set<string>();
  const seen = new Set<string>();

  for (const entry of entries) {
    if (isConvertible(entry)) continue;
    const key = keyOf(entry.text);
    if (seen.has(key)) continue;
    seen.add(key);
    keptIds.add(entry.id);
  }

  for (const entry of entries) {
    if (!isConvertible(entry)) continue;
    const key = keyOf(entry.lemma!);
    if (seen.has(key)) continue;
    seen.add(key);
    keptIds.add(entry.id);
  }

  const converted = entries.flatMap((entry): T[] => {
    if (!keptIds.has(entry.id)) return [];
    if (!isConvertible(entry)) return [entry];

    const meanings = entry.meaningsEdited ? entry.meanings : entry.lemmaMeanings!;
    const selected = entry.meaningsEdited ? entry.selected : meanings;
    return [{
      ...entry,
      text: entry.lemma!,
      meanings,
      selected,
      sourceText: entry.sourceText ?? entry.text,
      lemma: undefined,
      lemmaMeanings: undefined,
    }];
  });

  return { entries: converted, merged: entries.length - converted.length };
}
