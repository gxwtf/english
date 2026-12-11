/**
 * 背词队列纯函数测试
 *
 * 运行：npx tsx --test src/lib/spaced-repetition/study-queue.test.ts
 */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_STUDY_QUEUE_SETTINGS,
  DAY_MS,
  advanceStudyQueue,
  elapsedRatio,
  pickStudyWords,
  removeWordsFromQueue,
  restoreWordsToQueue,
  sampleStudyWords,
  studyScope,
  type StudyCandidate,
  type StudyQueueEntry,
} from './study-queue';
import { fitStudyQuestion, requestedStudyCounts } from './study-question-counts';

/** 固定种子，保证抽样结果可复现 */
function seeded(seed = 42) {
  let state = seed;
  return () => {
    state = (state * 1664525 + 1013904223) % 4294967296;
    return state / 4294967296;
  };
}

const NOW = new Date('2026-12-06T00:00:00Z');
let tokenSeq = 0;
const makeToken = () => `t${++tokenSeq}`;

function queueOf(ids: number[], err = 2): StudyQueueEntry[] {
  return ids.map(wordId => ({ wordId, token: makeToken(), err, everWrong: false }));
}

function pool(n: number): StudyCandidate[] {
  return Array.from({ length: n }, (_, i) => ({ id: i + 1 }));
}

describe('studyScope', () => {
  it('无单词本时为 all，单个为 book:<id>，多个按升序拼接', () => {
    assert.equal(studyScope(), 'all');
    assert.equal(studyScope([]), 'all');
    assert.equal(studyScope([7]), 'book:7');
    assert.equal(studyScope([9, 3, 9]), 'books:3,9');
  });
});

describe('sampleStudyWords', () => {
  it('不重复且不超过源长度', () => {
    const picked = sampleStudyWords([1, 2, 3, 4, 5], 3, seeded());
    assert.equal(picked.length, 3);
    assert.equal(new Set(picked).size, 3);
    assert.deepEqual(sampleStudyWords([1, 2], 10, seeded()), [1, 2].sort((a) => a) as any);
  });
});

describe('elapsedRatio', () => {
  it('按复习间隔归一，未复习为 0', () => {
    assert.equal(elapsedRatio({ lastReviewedAt: null, interval: 6 }, NOW), 0);
    assert.equal(elapsedRatio({ lastReviewedAt: new Date(NOW.getTime() - 3 * DAY_MS), interval: 6 }, NOW), 0.5);
    assert.equal(elapsedRatio({ lastReviewedAt: new Date(NOW.getTime() - 12 * DAY_MS), interval: 6 }, NOW), 2);
    // 间隔被 clamp 到至少 1 天
    assert.equal(elapsedRatio({ lastReviewedAt: new Date(NOW.getTime() - 2 * DAY_MS), interval: 0 }, NOW), 2);
  });
});

describe('pickStudyWords', () => {
  it('窗口为 ceil(k·n)，首次入队恰好填满窗口', () => {
    const result = pickStudyWords({
      queue: [], pool: pool(100), count: 5,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 2 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(),
    });
    assert.equal(result.queue.length, 10);
    assert.equal(result.window.length, 10);
    assert.equal(result.selected.length, 5);
    assert.deepEqual(new Set(result.selected.map(w => w.wordId)).size, 5);
    assert.ok(result.selected.every(entry => result.queue.some(word => word.wordId === entry.wordId)));
  });

  it('k 可以是小数，窗口向上取整且至少覆盖本题词数', () => {
    const result = pickStudyWords({
      queue: [], pool: pool(100), count: 3,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 1.2 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(7),
    });
    assert.equal(result.queue.length, 4);
    assert.equal(result.selected.length, 3);
  });

  it('池子不足窗口时整池入队', () => {
    const result = pickStudyWords({
      queue: [], pool: pool(4), count: 5,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 3 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(),
    });
    assert.equal(result.queue.length, 4);
    assert.equal(result.selected.length, 4);
  });

  it('已在队列里的词不会被重复补入', () => {
    const queue = queueOf([1, 2, 3]);
    const result = pickStudyWords({
      queue, pool: pool(50), count: 5,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 2 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(),
    });
    assert.equal(result.queue.length, 10);
    assert.equal(new Set(result.queue.map(entry => entry.wordId)).size, 10);
  });

  it('开启遗忘曲线时优先补到期词，未到期旧词不参与补充', () => {
    const candidates: StudyCandidate[] = [
      ...Array.from({ length: 4 }, (_, i) => ({
        id: i + 1, review: { lastReviewedAt: new Date(NOW.getTime() - 9 * DAY_MS), interval: 3 },
      })),
      ...Array.from({ length: 4 }, (_, i) => ({
        id: i + 5, review: { lastReviewedAt: new Date(NOW.getTime() - DAY_MS), interval: 30 },
      })),
      ...Array.from({ length: 8 }, (_, i) => ({ id: i + 9 })),
    ];
    const result = pickStudyWords({
      queue: [], pool: candidates, count: 3,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 1 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(3),
    });
    assert.equal(result.queue.length, 3);
    const ids = result.queue.map(entry => entry.wordId);
    assert.ok(ids.every(id => id <= 4), `应只补到期词，实际 ${ids.join(',')}`);
  });

  it('到期词不足本题数量时用未到期词补足，不因「没到期」少出题', () => {
    // 40 个词里只有 3 个到期，用户要 10 张卡片：剩余 7 个从未到期词里补，
    // 而不是只出 3 张（单词本里明明有 40 个词）。
    const candidates: StudyCandidate[] = [
      ...Array.from({ length: 3 }, (_, i) => ({
        id: i + 1, review: { lastReviewedAt: new Date(NOW.getTime() - 9 * DAY_MS), interval: 3 },
      })),
      ...Array.from({ length: 37 }, (_, i) => ({
        id: i + 4, review: { lastReviewedAt: new Date(NOW.getTime() - 1 * DAY_MS), interval: 30 },
      })),
    ];
    const result = pickStudyWords({
      queue: [], pool: candidates, count: 10,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 2 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(13),
    });
    assert.equal(result.selected.length, 10);
    const ids = result.selected.map(entry => entry.wordId);
    assert.deepEqual(ids.filter(id => id <= 3).sort((a, b) => a - b), [1, 2, 3], `到期词应全部入选，实际 ${ids.join(',')}`);
    assert.equal(new Set(ids).size, 10);
  });

  it('未到期词补足时按「越接近到期越优先」排序', () => {
    const candidates: StudyCandidate[] = [
      ...Array.from({ length: 2 }, (_, i) => ({
        id: i + 1, review: { lastReviewedAt: new Date(NOW.getTime() - 9 * DAY_MS), interval: 3 },
      })),
      { id: 10, review: { lastReviewedAt: new Date(NOW.getTime() - 20 * DAY_MS), interval: 30 } },
      { id: 11, review: { lastReviewedAt: new Date(NOW.getTime() - 5 * DAY_MS), interval: 30 } },
      { id: 12, review: { lastReviewedAt: new Date(NOW.getTime() - 1 * DAY_MS), interval: 30 } },
    ];
    const result = pickStudyWords({
      queue: [], pool: candidates, count: 4,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 1 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(17),
    });
    assert.equal(result.window.length, 4);
    assert.deepEqual(result.window.map(entry => entry.wordId).sort((a, b) => a - b), [1, 2, 10, 11]);
  });

  it('池子本身不够时补到池底，不重复也不凭空造词', () => {
    const result = pickStudyWords({
      queue: [], pool: pool(6), count: 20,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 2 }, useForgettingCurve: true,
      now: NOW, makeToken, random: seeded(19),
    });
    assert.equal(result.selected.length, 6);
    assert.equal(new Set(result.selected.map(entry => entry.wordId)).size, 6);
  });

  it('关闭遗忘曲线时任何词都可能被补入', () => {
    const result = pickStudyWords({
      queue: [], pool: pool(200), count: 10,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 3 }, useForgettingCurve: false,
      now: NOW, makeToken, random: seeded(11),
    });
    assert.equal(result.queue.length, 30);
  });

  it('换一批时优先避开上一批的词', () => {
    const previous = pool(20).map(word => word.id);
    const result = pickStudyWords({
      queue: [], pool: pool(20), count: 5,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 2 }, useForgettingCurve: false,
      now: NOW, makeToken, random: seeded(5), avoidWordIds: previous.slice(0, 10),
    });
    assert.equal(result.queue.length, 10);
    const fromPrevious = result.queue.filter(entry => previous.slice(0, 10).includes(entry.wordId));
    assert.equal(fromPrevious.length, 0, '池子里还有别的词时不应回到上一批');
  });

  it('避开上一批后仍不足窗口时用剩下的词补齐', () => {
    const result = pickStudyWords({
      queue: [], pool: pool(6), count: 5,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 2 }, useForgettingCurve: false,
      now: NOW, makeToken, random: seeded(9), avoidWordIds: [1, 2, 3, 4, 5, 6],
    });
    assert.equal(result.queue.length, 6);
  });

  it('窗口外的存量词不会饿死：队头毕业后依次进入窗口', () => {
    const queue = queueOf(Array.from({ length: 20 }, (_, i) => i + 1));
    const result = pickStudyWords({
      queue, pool: pool(20), count: 5,
      settings: { ...DEFAULT_STUDY_QUEUE_SETTINGS, k: 1 }, useForgettingCurve: false,
      now: NOW, makeToken, random: seeded(),
    });
    assert.equal(result.window.length, 5);
    assert.deepEqual(result.window.map(entry => entry.wordId), [1, 2, 3, 4, 5]);
    assert.equal(result.queue.length, 20);
  });
});

describe('advanceStudyQueue', () => {
  it('答对减 1、答错加 1，归零毕业', () => {
    const queue = queueOf([1, 2, 3], 2);
    const selections = queue.map(({ wordId, token }) => ({ wordId, token }));
    const first = advanceStudyQueue(queue, selections, [
      { wordId: 1, correct: true },
      { wordId: 2, correct: false },
      { wordId: 3, correct: true },
    ]);
    assert.deepEqual(first.graduated.map(entry => entry.wordId), []);
    assert.deepEqual(first.remaining.map(entry => [entry.wordId, entry.err]), [[1, 1], [2, 3], [3, 1]]);
    assert.deepEqual(first.remaining.find(entry => entry.wordId === 2)?.everWrong, true);

    const second = advanceStudyQueue(first.remaining, first.remaining.map(({ wordId, token }) => ({ wordId, token })), [
      { wordId: 1, correct: true },
      { wordId: 3, correct: true },
    ]);
    assert.deepEqual(second.graduated.map(entry => entry.wordId).sort(), [1, 3]);
    assert.deepEqual(second.remaining.map(entry => entry.wordId), [2]);
  });

  it('只统计本题出过的词，未作答的词保持原状', () => {
    const queue = queueOf([1, 2], 2);
    const selections = [{ wordId: 1, token: queue[0].token }];
    const result = advanceStudyQueue(queue, selections, [{ wordId: 1, correct: false }]);
    assert.deepEqual(result.remaining.map(entry => [entry.wordId, entry.err]), [[1, 3], [2, 2]]);
  });

  it('过期题目的旧 token 不会改动队列', () => {
    const queue = queueOf([1], 2);
    const result = advanceStudyQueue(queue, [{ wordId: 1, token: 'old' }], [{ wordId: 1, correct: true }]);
    assert.deepEqual(result.remaining.map(entry => entry.err), [2]);
    assert.equal(result.graduated.length, 0);
  });

  it('同一词出现两次时，错一次就算错', () => {
    const queue = queueOf([1], 2);
    const selections = [
      { wordId: 1, token: queue[0].token },
      { wordId: 1, token: queue[0].token },
    ];
    const result = advanceStudyQueue(queue, selections, [
      { wordId: 1, correct: true },
      { wordId: 1, correct: false },
    ]);
    assert.equal(result.remaining[0].err, 3);
  });
});

describe('removeWordsFromQueue / restoreWordsToQueue', () => {
  it('移除后保持其它词顺序，并记住原位置', () => {
    const queue = queueOf([1, 2, 3, 4], 2);
    const { remaining, removed } = removeWordsFromQueue(queue, new Set([2, 4]));
    assert.deepEqual(remaining.map(entry => entry.wordId), [1, 3]);
    assert.deepEqual(removed.map(item => [item.entry.wordId, item.index]), [[2, 1], [4, 3]]);
  });

  it('撤回时按原位置插回，顺序与删除前一致', () => {
    const queue = queueOf([1, 2, 3, 4], 2);
    const { remaining, removed } = removeWordsFromQueue(queue, new Set([2, 4]));
    const restored = restoreWordsToQueue(remaining, removed);
    assert.deepEqual(restored.map(entry => entry.wordId), [1, 2, 3, 4]);
  });

  it('撤回不会重复插入已在队列里的词', () => {
    const queue = queueOf([1, 2], 2);
    const restored = restoreWordsToQueue(queue, [{ entry: queue[0], index: 0 }]);
    assert.equal(restored.length, 2);
  });

  it('移除不存在的词时队列不变', () => {
    const queue = queueOf([1, 2], 2);
    const { remaining, removed } = removeWordsFromQueue(queue, new Set([99]));
    assert.equal(remaining.length, 2);
    assert.equal(removed.length, 0);
  });
});

describe('题目数量适配', () => {
  it('可练词不足时先减干扰词，再减题目数', () => {
    const options = { type: 'fill-blank' as const, fillBlank: { n: 5, m: 3 } };
    const counts = requestedStudyCounts(options, 100);
    assert.deepEqual(counts, { n: 5, m: 3 });
    assert.deepEqual(fitStudyQuestion(options, counts, 6).actual, { n: 5, m: 1 });
    assert.deepEqual(fitStudyQuestion(options, counts, 2).actual, { n: 2, m: 0 });
  });

  it('单词卡片数量不超过池子大小', () => {
    const options = { type: 'word-card' as const, wordCard: { n: 20 } };
    const counts = requestedStudyCounts(options, 8);
    assert.deepEqual(counts, { n: 8, m: 0 });
  });
});
