// E2E regression for 「自动播放单词读音」 word-card option (auto-play pronunciation on card front).
//
// Covers:
//  1. AI 复习 dialog: the「自动播放单词读音」checkbox exists, defaults OFF
//  2. checking it reveals the accent selector (英音 / 美音), default 美音
//  3. generate with it ON + 英音 -> questionContent.autoPlayAudio === true, accent === 'uk'
//  4. the card front fires a /api/pronunciation request with accent=uk (auto-play logic runs)
//  5. generate again with it OFF -> questionContent has no autoPlayAudio / accent
//
// Usage (repo root): E2E_BASE=http://localhost:3123 node scripts/e2e/wordcard-autoplay.mjs
// Credentials: GX_IDENT / GX_PASSWORD or scripts/e2e/creds.json.
import { chromium } from 'playwright';
import pg from 'pg';
import dotenv from 'dotenv';
import { BASE, creds, loginViaSso, newContextWithCookies, attachLogging } from './lib.mjs';

dotenv.config({ path: '.env' });

const EXEC = process.env.BROWSER_PATH || '/usr/bin/microsoft-edge';
const pool = new pg.Pool({ connectionString: process.env.DATABASE_URL });
const q = (sql, params) => pool.query(sql, params);

let failures = 0;
function check(ok, label, detail = '') {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  ' + detail : ''}`);
  if (!ok) failures++;
}
const norm = (t) => (t || '').replace(/\s+/g, ' ').trim();

const systemHost = new URL(BASE).host; // e.g. localhost:3123
const { identifier, password } = creds();
const { userId, cookies } = await loginViaSso({ identifier, password, system: systemHost });
console.log(`[e2e] user=${identifier} userId=${userId} base=${BASE}`);

// Set up a fresh wordbook + 2 words directly in the DB (SSO userId is what Wordbook/Word reference).
const BOOK_NAME = 'E2E-AutoPlay-' + Date.now();
const TEST_WORDS = [
  { text: 'grape', meanings: [{ type: 'n.', content: '葡萄' }] },
  { text: 'peach', meanings: [{ type: 'n.', content: '桃子' }] },
];
const insBook = await q(
  'INSERT INTO "Wordbook" ("userId", name, "createdAt", "updatedAt") VALUES ($1,$2,NOW(),NOW()) RETURNING id',
  [userId, BOOK_NAME]
);
const bookId = insBook.rows[0].id;
for (const w of TEST_WORDS) {
  await q(
    'INSERT INTO "Word" ("userId", text, meanings, "createdAt", "updatedAt") VALUES ($1,$2, ARRAY[$3::json], NOW(), NOW()) ON CONFLICT ("userId", text) DO NOTHING',
    [userId, w.text, JSON.stringify(w.meanings[0])]
  );
}
for (const w of TEST_WORDS) {
  const wr = await q('SELECT id FROM "Word" WHERE "userId"=$1 AND text=$2', [userId, w.text]);
  if (wr.rows.length) {
    await q('INSERT INTO "WordbookWord" ("wordbookId", "wordId") VALUES ($1,$2) ON CONFLICT DO NOTHING', [bookId, wr.rows[0].id]);
  }
}
console.log(`[e2e] created test wordbook ${bookId} "${BOOK_NAME}" (${TEST_WORDS.length} words) for userId=${userId}`);

const browser = await chromium.launch({ executablePath: EXEC, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
const ctx = await newContextWithCookies(browser, cookies);
const page = await ctx.newPage();
attachLogging(page);

const pronRequests = [];
page.on('request', (r) => {
  if (r.url().includes('/api/pronunciation')) pronRequests.push(r.url());
});

async function openSelector() {
  await page.goto(`${BASE}/wordbooks/${bookId}`, { waitUntil: 'domcontentloaded', timeout: 60000 });
  await page.waitForTimeout(4500);
  const btn = page.getByRole('button', { name: /AI 复习/ }).first();
  await btn.waitFor({ timeout: 30000 });
  await btn.click();
  await page.waitForTimeout(1200);
  const dialog = page.locator('[role="dialog"]').filter({ hasText: 'AI 复习' }).first();
  await dialog.waitFor({ timeout: 20000 });
  return dialog;
}

async function selectWordCard(dialog, cardCount = 1) {
  await dialog.getByRole('button', { name: /单词卡片\s+生成单词卡片/ }).first().click();
  await page.waitForTimeout(800);
  const inputs = dialog.locator('input[inputmode="numeric"]');
  const nInput = inputs.first();
  await nInput.click();
  await nInput.fill(String(cardCount));
  await page.waitForTimeout(300);
}

async function generateAndWait(dialog) {
  const gen = dialog.getByRole('button', { name: /^生成单词卡片（\d+ 张）$/ });
  await gen.click();
  await page.waitForURL(/\/practice\/[A-Za-z0-9]+$/, { timeout: 90000 });
  const qid = page.url().match(/\/practice\/([A-Za-z0-9]+)$/)[1];
  console.log(`[e2e] question id = ${qid}`);
  return qid;
}

async function questionContent(qid) {
  const r = await q('SELECT "questionContent" AS c FROM "QuestionQueue" WHERE id=$1', [qid]);
  return r.rows[0].c;
}

let pronRequestsSnapshot = 0;
let accentUkFired = false;

try {
  // ---------- PART 1: option UI ----------
  let dialog = await openSelector();
  await selectWordCard(dialog, 1);
  const autoCb = dialog.locator('#word-card-auto-play');
  check((await autoCb.count()) === 1, '「自动播放单词读音」checkbox present');
  const offState = await autoCb.getAttribute('data-state').catch(() => null);
  check(offState !== 'checked', '「自动播放单词读音」defaults to OFF', `state=${offState}`);
  // accent selector hidden while OFF
  check((await dialog.getByRole('button', { name: '英音' }).count()) === 0, 'accent selector hidden while OFF');
  check((await dialog.getByRole('button', { name: '美音' }).count()) === 0, 'accent selector hidden while OFF');

  // turn ON -> accent selector appears
  await autoCb.click();
  await page.waitForTimeout(300);
  const onState = await autoCb.getAttribute('data-state').catch(() => null);
  check(onState === 'checked', 'checkbox becomes checked after click', `state=${onState}`);
  check((await dialog.getByRole('button', { name: '英音' }).count()) === 1, '「英音」button appears');
  check((await dialog.getByRole('button', { name: '美音' }).count()) === 1, '「美音」button appears');

  // choose 英音, then generate
  await dialog.getByRole('button', { name: '英音' }).click();
  await page.waitForTimeout(300);
  const qid1 = await generateAndWait(dialog);

  const c1 = await questionContent(qid1);
  console.log(`[e2e] q${qid1} autoPlayAudio=${c1.autoPlayAudio} accent=${c1.accent}`);
  check(c1.autoPlayAudio === true, 'questionContent.autoPlayAudio === true (DB)', `got=${c1.autoPlayAudio}`);
  check(c1.accent === 'uk', 'questionContent.accent === "uk" (英音 selected)', `got=${c1.accent}`);

  // wait for the card front to render and auto-play to fire a pronunciation request with accent=uk
  await page.getByText('点击翻转查看释义').first().waitFor({ timeout: 60000 });
  await page.waitForTimeout(2500); // allow the auto-play request to fire
  pronRequestsSnapshot = pronRequests.length;
  accentUkFired = pronRequests.some((u) => u.includes('accent=uk'));
  console.log(`[e2e] pronunciation requests fired: ${pronRequests.map((u) => u.slice(0, 80)).join(', ') || '(none)'}`);
  check(pronRequests.length > 0, 'a /api/pronunciation request fired on card front (auto-play ran)');
  check(accentUkFired, 'pronunciation request uses accent=uk', pronRequests.some((u) => u.includes('accent=us')) ? ' (also saw accent=us)' : '');

  // ---------- PART 2: OFF mode ----------
  dialog = await openSelector();
  await selectWordCard(dialog, 1);
  const autoCb2 = dialog.locator('#word-card-auto-play');
  const st2 = await autoCb2.getAttribute('data-state').catch(() => null);
  console.log(`[e2e] persisted「自动播放」state on reopen: ${st2}`);
  if (st2 === 'checked') {
    await autoCb2.click(); // turn off
    await page.waitForTimeout(300);
  }
  check((await autoCb2.getAttribute('data-state')) !== 'checked', '「自动播放单词读音」is OFF for old-mode run');
  const qid2 = await generateAndWait(dialog);
  const c2 = await questionContent(qid2);
  console.log(`[e2e] q${qid2} autoPlayAudio=${c2.autoPlayAudio} accent=${c2.accent}`);
  check(!c2.autoPlayAudio, 'old mode: questionContent.autoPlayAudio is falsy', `got=${c2.autoPlayAudio}`);
  check(!c2.accent, 'old mode: questionContent.accent is falsy', `got=${c2.accent}`);
} catch (e) {
  failures++;
  console.log('ERROR during e2e:', e.message);
  try {
    await page.screenshot({ path: '/tmp/e2e-wordcard-autoplay-error.png', fullPage: true });
    console.log('--- url at failure ---');
    console.log(page.url());
    console.log('--- body at failure ---');
    console.log((await page.locator('body').innerText()).slice(0, 1500));
  } catch {}
} finally {
  await browser.close();
  await pool.end();
}

console.log(`\n[e2e] autoplay screenshot on failure: /tmp/e2e-wordcard-autoplay-error.png`);
console.log(failures === 0 ? 'RESULT: ALL CHECKS PASSED' : `RESULT: ${failures} CHECK(S) FAILED`);
process.exit(failures === 0 ? 0 : 1);
