import * as fs from 'fs';
import { DictionaryEntry, FormType, Meaning } from '@/types/dict'

/** 由词典 exchange 列解析出的同义词形建议（原形 / 复数 / 现在分词 …），供拍照识词微调词形用 */
export interface WordForm {
    text: string;
    label: string;
}

/** 词形还原结果：把 went / children / better 这类变形词还原成 go / child / good */
export interface LemmaInfo {
    lemma: string;
    /** 变形类型；词典没标 1: 时可能缺失 */
    formType?: FormType;
    /** explicit = 词典 0: 显式标注；derived = 由原形自己的 exchange 反查得出 */
    source: 'explicit' | 'derived';
}

// ECDICT exchange 列的变形标记 → 中文标签
const EXCHANGE_LABELS: Record<string, string> = {
    '3': '第三人称单数',
    d: '过去分词',
    i: '现在分词',
    p: '过去式',
    r: '比较级',
    t: '最高级',
    s: '复数',
};

// exchange 列里表示「当前词是某种变形」的标记
const FORM_TYPE_SET = new Set<string>(['3', 'd', 'i', 'p', 'r', 't', 's']);

// --- 核心类实现 ---

export class DictCsv {
    // 内部存储：Key 为单词小写，Value 为整行 CSV 数据数组
    private dataMap: Map<string, string[]> = new Map();

    // 对应 Python 代码中的列索引（假设 stardict.py 生成的标准 CSV 布局）
    private readonly COL_WORD = 0;
    private readonly COL_PHONETIC = 1;
    private readonly COL_TRANSLATION = 3;
    private readonly COL_BNC = 8;
    private readonly COL_FRQ = 9;
    private readonly COL_EXCHANGE = 10;

    // 变形词 → 原形（加载时一次性建好，查词为纯 Map 查询）
    private lemmaIndex: Map<string, LemmaInfo> = new Map();

    constructor(csvPath: string) {
        this.loadCsv(csvPath);
        this.buildLemmaIndex();
    }

    /** 保留照片中的排版。词典没有原写法时，用普通撇号匹配单词和词组。 */
    private lookupKey(word: string): string {
        const key = word.trim().toLowerCase();
        return key.includes('’') && !this.dataMap.has(key) ? key.replaceAll('’', "'") : key;
    }

    /**
     * 解析并加载 CSV 文件到内存
     */
    private loadCsv(path: string) {
        if (!fs.existsSync(path)) return;
        
        const content = fs.readFileSync(path, 'utf-8');
        const lines = content.split(/\r?\n/);

        for (let i = 1; i < lines.length; i++) { // 跳过表头
            const line = lines[i].trim();
            if (!line) continue;

            const row = this.parseCsvLine(line);
            if (row.length > this.COL_TRANSLATION) {
                const word = row[this.COL_WORD].toLowerCase();
                // 如果有重复单词，可以按需决定覆盖或追加，这里采用保留第一个
                if (!this.dataMap.has(word)) {
                    this.dataMap.set(word, row);
                }
            }
        }
    }

    /**
     * 基础 CSV 解析逻辑（处理引号包裹的内容）
     */
    private parseCsvLine(line: string): string[] {
        const result: string[] = [];
        let cur = '';
        let inQuote = false;
        for (let i = 0; i < line.length; i++) {
            const char = line[i];
            if (char === '"') inQuote = !inQuote;
            else if (char === ',' && !inQuote) {
                result.push(cur);
                cur = '';
            } else {
                cur += char;
            }
        }
        result.push(cur);
        return result;
    }

    /**
     * 复刻 Python 版的 decode 函数，还原转义字符
     */
    private decode(text: string): string {
        if (!text) return '';
        return text
            .replace(/\\n/g, '\n')
            .replace(/\\r/g, '\r')
            .replace(/\\\\/g, '\\');
    }

    /**
     * 魔改后的查询函数
     * @param word 英文单词字符串
     */
    public query(word: string): DictionaryEntry | null {
        const key = this.lookupKey(word);
        const row = this.dataMap.get(key);

        if (!row) return null;

        const rawTranslation = this.decode(row[this.COL_TRANSLATION]);
        
        return {
            word: row[this.COL_WORD],
            // 音标：ECdict 的 phonetic 列（例如 hello → hә'lәu）
            pronunciation: row[this.COL_PHONETIC] || undefined,
            meaning: this.parseTranslationToMeanings(rawTranslation)
        };
    }

    public getVerbBase(word: string): string | undefined {
        const key = this.lookupKey(word);
        const exchange = this.dataMap.get(key)?.[this.COL_EXCHANGE]?.split('/');
        const base = exchange?.find(form => form.startsWith('0:'))?.slice(2).toLowerCase();
        if (!base || base === key || base.includes(' ')) return undefined;

        const forms = this.dataMap.get(base)?.[this.COL_EXCHANGE]?.split('/');
        const isVerbForm = forms?.some(form => /^[3dip]:/.test(form) && form.slice(2).toLowerCase() === key);
        return isVerbForm ? base : undefined;
    }

    /**
     * 查询变形词的原形（went → go，children → child，better → good）。
     *
     * ECDICT 的原形信息分散在两处，两处都要用上：
     * 1. 变形词自己那行的 `0:xxx`（显式标注，最准）；
     * 2. 原形那行正向列出的 `p:took / s:teeth / r:better`（反查，能补上 0: 缺失的词条）。
     * 词典里 2,216 条 `0:` 指向自己（如 `abashed → abashed`），这些自环会被丢弃后改用反查结果。
     *
     * 两处候选冲突时按词频取更常见的那个：词典把 `does` 的 `0:` 标成了 `doe`，
     * 而反查同时给出 `do` 与 `doe`，按 BNC/当代语料库词频取 `do` 才是对的。
     */
    public getLemma(word: string): LemmaInfo | undefined {
        const key = this.lookupKey(word);
        if (!key || key.includes(' ')) return undefined;
        return this.lemmaIndex.get(key);
    }

    /** 建立「变形词 → 原形」索引（构造时执行一次） */
    private buildLemmaIndex() {
        // 显式标注：变形词那行的 0: 原形
        const explicit = new Map<string, { lemma: string; formType?: FormType }>();
        // 反查：原形那行的 p/d/i/3/r/t/s
        const derived = new Map<string, Map<string, FormType>>();

        for (const [base, row] of this.dataMap) {
            const parts = this.exchangeParts(row);
            if (!parts.length) continue;

            for (const part of parts) {
                const match = /^([3diprts]):(.+)$/.exec(part);
                if (!match) continue;
                const form = match[2].trim().toLowerCase();
                if (!form || form === base || form.includes(' ')) continue;
                let bucket = derived.get(form);
                if (!bucket) {
                    bucket = new Map();
                    derived.set(form, bucket);
                }
                if (!bucket.has(base)) bucket.set(base, match[1] as FormType);
            }

            const lemmaPart = parts.find(part => part.startsWith('0:'));
            if (!lemmaPart) continue;
            const lemma = lemmaPart.slice(2).trim().toLowerCase();
            // 自环（0: 指向自己）没有信息量，跳过
            if (!lemma || lemma === base || lemma.includes(' ')) continue;
            const typePart = parts.find(part => part.startsWith('1:'))?.slice(2).trim() ?? '';
            const formType = FORM_TYPE_SET.has(typePart[0]) ? (typePart[0] as FormType) : undefined;
            explicit.set(base, { lemma, formType });
        }

        const forms = new Set<string>([...explicit.keys(), ...derived.keys()]);
        for (const form of forms) {
            const explicitEntry = explicit.get(form);
            const derivedBucket = derived.get(form);

            const candidates = new Map<string, FormType | undefined>();
            if (explicitEntry) candidates.set(explicitEntry.lemma, explicitEntry.formType);
            for (const [lemma, formType] of derivedBucket ?? []) {
                if (!candidates.has(lemma)) candidates.set(lemma, formType);
            }

            let best: { lemma: string; formType?: FormType; frequency: number } | null = null;
            for (const [lemma, formType] of candidates) {
                // 原型本身也必须能在词典里查到，否则还原后拿不到释义
                if (!this.dataMap.has(lemma)) continue;
                const frequency = this.frequency(lemma);
                if (!best || frequency < best.frequency) best = { lemma, formType, frequency };
            }
            if (!best) continue;

            this.lemmaIndex.set(form, {
                lemma: best.lemma,
                formType: best.formType,
                source: explicitEntry?.lemma === best.lemma ? 'explicit' : 'derived',
            });
        }
    }

    /** 词频（BNC 与当代语料库取较小的排名；缺数据视为最罕见） */
    private frequency(word: string): number {
        const row = this.dataMap.get(word);
        if (!row) return Number.MAX_SAFE_INTEGER;
        const bnc = Number(row[this.COL_BNC]) || 0;
        const frq = Number(row[this.COL_FRQ]) || 0;
        return Math.min(bnc || Number.MAX_SAFE_INTEGER, frq || Number.MAX_SAFE_INTEGER);
    }

    /**
     * 列出与该词相关的其它词形（原形、复数、第三人称单数、现在分词、过去式…）。
     *
     * 拍照识词的常见痛点：OCR 读到的是 apples / doing / took 这类变形，直接入库拿到的
     * 释义往往只是“苹果的复数形式”这种指针，用户需要改成原形。这里把词典里确实存在的
     * 同族词形列出来，让用户一点即可切换。
     *
     * 只返回词典里真实存在的词形，避免给出查不到释义的建议；
     * “某个词是另一个词的变形”一律用原形自己的 exchange 表反向校验，防止词典脏数据误判。
     */
    public getWordForms(word: string): WordForm[] {
        const key = this.lookupKey(word);
        if (!key || key.includes(' ')) return [];
        const row = this.dataMap.get(key);
        if (!row) return [];

        const inflections: WordForm[] = [];
        const bases: WordForm[] = [];
        const seen = new Set<string>([key]);
        const add = (into: WordForm[], text: string, label: string) => {
            const form = text.trim().toLowerCase();
            if (!form || form === key || form.includes(' ')) return;
            if (seen.has(form) || !this.dataMap.has(form)) return;
            seen.add(form);
            into.push({ text: form, label });
        };

        // 1) 当前词作为原型：取它自己的变形
        for (const part of this.exchangeParts(row)) {
            const match = /^([3diprts]):(.+)$/.exec(part);
            if (!match) continue;
            add(inflections, match[2], EXCHANGE_LABELS[match[1]] ?? '变形');
        }

        // 2) 当前词是某个词的变形：优先用词典的 0: 原型标记（再用原型变形表校验）
        const lemma = this.exchangeParts(row).find(part => part.startsWith('0:'))?.slice(2);
        if (lemma && this.isInflectionOf(lemma, key)) add(bases, lemma, '原形');

        // 3) 词典缺少 0: 标记时按常见词尾还原，同样用原型变形表校验后才采纳
        for (const candidate of this.baseFormCandidates(key)) {
            if (this.isInflectionOf(candidate, key)) add(bases, candidate, '原形');
        }

        // 已经是变形词时，用户要的几乎总是原形；它自己那些生僻变形（tooks、childrens）只会添乱
        return bases.length ? bases.slice(0, 3) : inflections.slice(0, 6);
    }

    /** 拆出 exchange 列（形如 `p:took/d:taken/i:taking/3:takes`） */
    private exchangeParts(row: string[]): string[] {
        return (row[this.COL_EXCHANGE] ?? '')
            .split('/')
            .map(part => part.trim())
            .filter(Boolean);
    }

    /** base 的变形表里是否确实列出了 form（用于校验“form 是 base 的变形”） */
    private isInflectionOf(base: string, form: string): boolean {
        const row = this.dataMap.get(base);
        if (!row) return false;
        return this.exchangeParts(row).some(part => {
            const match = /^[3diprts]:(.+)$/.exec(part);
            return !!match && match[1].trim().toLowerCase() === form;
        });
    }

    /** 按常见词尾还原出候选原形（候选仍需 isInflectionOf 校验，见调用方） */
    private baseFormCandidates(word: string): string[] {
        const candidates = new Set<string>();
        const add = (candidate: string) => {
            if (candidate.length > 1 && candidate !== word) candidates.add(candidate);
        };
        // 双写辅音（running → run、bigger → big）
        const addUndoubled = (stem: string) => {
            if (stem.length > 2 && stem[stem.length - 1] === stem[stem.length - 2]) {
                add(stem.slice(0, -1));
            }
        };

        if (word.endsWith('ies')) add(word.slice(0, -3) + 'y');
        if (word.endsWith('ied')) add(word.slice(0, -3) + 'y');
        if (word.endsWith('ves')) {
            add(word.slice(0, -3) + 'f');
            add(word.slice(0, -3) + 'fe');
        }
        if (word.endsWith('ying')) add(word.slice(0, -4) + 'ie');
        if (word.endsWith('ing')) {
            const stem = word.slice(0, -3);
            add(stem);
            add(stem + 'e');
            addUndoubled(stem);
        }
        if (word.endsWith('ed')) {
            const stem = word.slice(0, -2);
            add(stem);
            add(stem + 'e');
            addUndoubled(stem);
        }
        if (word.endsWith('est')) {
            const stem = word.slice(0, -3);
            add(stem);
            add(stem + 'e');
            addUndoubled(stem);
        }
        if (word.endsWith('er')) {
            const stem = word.slice(0, -2);
            add(stem);
            add(stem + 'e');
            addUndoubled(stem);
        }
        if (word.endsWith('es')) add(word.slice(0, -2));
        if (word.endsWith('s')) add(word.slice(0, -1));

        return [...candidates];
    }

    /**
     * 将原始翻译字符串拆解为 Meaning 数组
     * 逻辑：识别行首的词性标记 (如 "n.", "adj.")
     */
    private parseTranslationToMeanings(translation: string): Meaning[] {
        const meanings: Meaning[] = [];
        // 按换行符分割，每一行通常代表一种词性及其解释
        const lines = translation.split('\n');

        // 匹配词性前缀的正则：例如 "n. ", "vi. ", "prep. "
        // 规则：开头是小写字母组成的缩写加点号
        const posRegex = /^([a-z]+\.)\s*(.*)/i;

        for (const line of lines) {
            const trimmedLine = line.trim();
            if (!trimmedLine) continue;

            const match = trimmedLine.match(posRegex);

            if (match) {
                // 情况 A: 匹配到词性前缀
                meanings.push({
                    type: match[1],         // 例如 "n."
                    content: match[2].trim() // 例如 "苹果; 某种零件"
                });
            } else {
                // 情况 B: 没有明确词性前缀（归类为 "def." 或通用）
                meanings.push({
                    type: 'def.', 
                    content: trimmedLine
                });
            }
        }

        return meanings;
    }
}

// --- 使用演示 ---

/*
const dict = new DictCsv('./stardict.csv');
const result = dict.query('apple');

if (result) {
    console.log(JSON.stringify(result, null, 2));
}
*/
