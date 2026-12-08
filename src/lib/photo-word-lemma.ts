import type { Meaning } from '@/types/dict';

/** 拍照识词结果里参与「转化为原型」的最小字段集合 */
export interface LemmaConvertibleEntry {
  id: string;
  kind: 'word' | 'phrase';
  text: string;
  /** 照片里的原始写法 */
  sourceText?: string;
  meanings: Meaning[];
  /** 用户勾选保留的释义 */
  selected: Meaning[];
  /** 当前词是变形时，词典还原出的原型 */
  lemma?: string;
  /** 原型自身的释义 */
  lemmaMeanings?: Meaning[];
  /** 用户手动改过这条（词形或释义），以用户的为准 */
  meaningsEdited?: boolean;
}

/** 一条待入库的目标：能还原时 text 是原型，否则就是原词 */
export interface LemmaTarget<T extends LemmaConvertibleEntry> {
  entry: T;
  text: string;
  meanings: Meaning[];
  selected: Meaning[];
  /** 是否发生了「变形词 → 原型」的转换 */
  converted: boolean;
}

const keyOf = (text: string) => text.trim().toLowerCase();

function canConvert(entry: LemmaConvertibleEntry): boolean {
  return entry.kind === 'word'
    && !!entry.lemma
    && (entry.meaningsEdited || (entry.lemmaMeanings?.length ?? 0) > 0)
    && keyOf(entry.lemma!) !== keyOf(entry.text);
}

/**
 * 把识别结果整理成「要写进单词本」的清单：
 * 1. 只处理单词，词组不参与（词组本来就是词典的规范写法）；
 * 2. 能还原成原形的换成原形，释义也用原形的释义 —— 变形词自己的释义往往只是「go的过去式」这类指针；
 * 3. 自动去重：同一个原型只保留一条，优先保留本身就是原形的那条（否则 went 排在 go 前面会把 go 顶掉）；
 * 4. 还原不了（词典缺该原型）的词按原样入库。
 *
 * 返回的 entry 指向原始条目，调用方据此把它们从结果列表里移除。
 */
export function buildLemmaTargets<T extends LemmaConvertibleEntry>(
  entries: T[],
): LemmaTarget<T>[] {
  const seen = new Set<string>();
  const targets: LemmaTarget<T>[] = [];

  // 先让本身就是原形的词占位
  for (const entry of entries) {
    if (entry.kind !== 'word' || canConvert(entry)) continue;
    const key = keyOf(entry.text);
    if (seen.has(key)) continue;
    seen.add(key);
    targets.push({
      entry,
      text: entry.text.trim(),
      meanings: entry.meanings,
      selected: entry.selected,
      converted: false,
    });
  }

  // 再把变形词换成原型，原型已在清单里的直接跳过
  for (const entry of entries) {
    if (!canConvert(entry)) continue;
    const text = entry.lemma!.trim();
    const key = keyOf(text);
    if (seen.has(key)) continue;
    seen.add(key);
    const meanings = entry.meaningsEdited ? entry.meanings : entry.lemmaMeanings!;
    targets.push({
      entry,
      text,
      meanings,
      selected: entry.meaningsEdited ? entry.selected : meanings,
      converted: true,
    });
  }

  return targets;
}
