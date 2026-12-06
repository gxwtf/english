'use server';

import { connection } from 'next/server';
import { query as queryDict, queryWordForms as queryDictWordForms } from '@/lib/dict/query';
import type { WordForm } from '@/lib/dict/ecdict';
import { DictionaryEntry } from '@/types/dict';

/**
 * Server Action：查询单词
 * @param word 要查询的单词
 * @returns 返回字典条目，如果没找到返回 null
 */
export default async function queryWord(word: string): Promise<DictionaryEntry | null> {
    // 防止 Next.js 缓存 server action 结果，避免批量查询时返回前一次的结果
    connection();
    return queryDict(word);
}

/**
 * Server Action：查询同一个词的其它词形（原形 / 复数 / 现在分词 …）
 * 拍照识词时用来给「编辑」提供一键切换的词形建议。
 */
export async function queryWordForms(word: string): Promise<WordForm[]> {
    connection();
    return queryDictWordForms(word);
}
