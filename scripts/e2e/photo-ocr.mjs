// Test the deployed site with a project test account. No words are saved.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { BASE, creds, loginViaSso, newContextWithCookies } from './lib.mjs';

const python = process.env.OCR_TEST_PYTHON ||
  join(homedir(), 'gxenglish-ocr-runtime/current/ocr-cuda/venv/bin/python');
const cases = [
  ['highlight', 'highlight', 'garden', 1440],
  ['mixed', 'pen', 'garden', 390],
  ['circle', 'pen', 'garden', 390],
  ['thin-pen', 'pen', 'garden', 390],
  ['frame', 'pen', '', 1440],
  ['control', 'highlight', '', 390],
  ['phrase', 'highlight', 'at home', 1440],
  ['large-file', 'highlight', 'garden', 390],
  ['large-scan', 'highlight', 'garden', 390],
];

async function check(page, kind, mark, expected, width) {
  const buffer = execFileSync(python, ['-I', '-B', 'scripts/smoke-ocr.py', '--fixture', kind],
    { maxBuffer: 20 * 1024 * 1024 });
  if (kind === 'large-file') assert.ok(buffer.length > 8 * 1024 * 1024);
  if (kind === 'large-scan') assert.ok(buffer.length < 8 * 1024 * 1024);
  await page.setViewportSize({ width, height: width === 390 ? 844 : 960 });
  await page.goto(BASE + '/wordbooks/all', { waitUntil: 'domcontentloaded' });
  await page.getByRole('button', { name: /^添加(单词)?$/ }).first().click();
  await page.getByRole('button', { name: /拍照识别单词/ }).click();
  await page.locator('#photo-word-upload').setInputFiles({ name: kind + '.png', mimeType: 'image/png', buffer });
  await page.locator('#photo-mark-mode').selectOption(mark);
  const preview = await page.getByAltText('待识别照片').evaluate(async img => {
    await img.decode();
    return [img.naturalWidth, img.naturalHeight];
  });
  if (kind === 'large-scan') assert.deepEqual(preview, [3400, 1417]);
  await page.getByRole('button', { name: '开始识别' }).click();
  const result = page.getByRole('heading', { name: /识别结果/ });
  await result.waitFor();
  const dialog = page.getByRole('dialog').filter({ has: result });
  const terms = await dialog.locator('span[lang="en"]').allTextContents();
  assert.deepEqual(terms, expected ? [expected] : []);
  assert.equal(await dialog.getByAltText('整页识别原图').count(), 1);
  assert.equal(await dialog.locator('figure svg polygon').count(), expected ? 1 : 0);
  if (kind === 'phrase') assert.equal(await dialog.getByRole('button', { name: '编辑词组 at home' }).count(), 1);
  console.log(kind, 'OK', width, preview.join('x'));
}

async function main() {
  const { cookies } = await loginViaSso(creds());
  const browser = await chromium.launch({ executablePath: process.env.BROWSER_PATH || '/usr/bin/microsoft-edge' });
  try {
    const context = await newContextWithCookies(browser, cookies);
    const page = await context.newPage();
    page.setDefaultTimeout(20000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.name));
    page.on('response', r => {
      if (r.url().startsWith(BASE) && (r.status() >= 500 || [409, 413].includes(r.status()))) errors.push(r.status());
    });
    for (const entry of cases) await check(page, ...entry);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
}

await main();
