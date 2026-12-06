export interface Meaning {
  content: string;
  type: string;
  sentence?: string;
}

/** 词形变化的类型（对应 ECDICT exchange 列的类型标记） */
export type FormType = '3' | 'd' | 'i' | 'p' | 'r' | 't' | 's';

export interface DictionaryEntry {
  word: string;
  pronunciation?: string;
  meaning: Meaning[];
  /**
   * 当查询词是某个原形的变形时（went / children / better…），词典能还原出的原形。
   * 查询词本身就是原形时该字段不存在。
   */
  lemma?: string;
  /** 变形类型：过去式 / 过去分词 / 现在分词 / 三单 / 比较级 / 最高级 / 复数 */
  formType?: FormType;
  /**
   * 原形自身的释义。变形词的释义往往只是一条指针（例如 went →「go的过去式」），
   * 需要用这里的释义替换。
   */
  lemmaMeaning?: Meaning[];
}
