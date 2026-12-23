import { ensureOcrServiceReady, releaseOcrService } from '@/lib/ocr-service-manager';

export interface PhotoWordOccurrence {
  id: string;
  text: string;
  polygon: [number, number][];
  decision: 'auto' | 'confirm';
}

export interface PhotoPhraseOccurrence {
  wordIds: string[];
}

interface PhotoOcrV2Result {
  status: 'ok' | 'partial' | 'retake';
  width: number;
  height: number;
  words: (Omit<PhotoWordOccurrence, 'decision'> & { decision: 'auto' | 'confirm' | 'reject' })[];
  phrases?: PhotoPhraseOccurrence[];
  stagesMs: { prepare: number; mask: number; ocr: number; align: number; review: number };
  latencyMs: number;
}

export async function recognizePhotoV2(image: string, markMode: 'highlight' | 'mixed' = 'highlight'): Promise<PhotoOcrV2Result> {
  const ocrUrl = await ensureOcrServiceReady();
  try {
    const response = await fetch(`${ocrUrl.replace(/\/$/, '')}/v2`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ image, markMode }),
      signal: AbortSignal.timeout(10_000),
    });
    if (response.status === 400 || response.status === 413) {
      // Expected input failures should take the same path as an unreadable photo.
      return {
        status: 'retake', width: 0, height: 0, words: [], phrases: [], latencyMs: 0,
        stagesMs: { prepare: 0, mask: 0, ocr: 0, align: 0, review: 0 },
      };
    }
    if (!response.ok) throw new Error(`OCR v2 returned ${response.status}`);
    return await response.json() as PhotoOcrV2Result;
  } finally {
    releaseOcrService();
  }
}

export interface OCRWordResult {
  text: string;
  bbox: { x0: number; y0: number; x1: number; y1: number };
  polygon?: PhotoWordOccurrence['polygon'];
  confidence: number;
  isHighlighted: boolean;
  highlightRatio: number;
}

export interface OCRResult {
  words: OCRWordResult[];
  imageSize?: { width: number; height: number };
  highlightedWords: string[];
  fullText: string;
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
}

export async function recognizeHighlightedImage(imageBuffer: Buffer): Promise<OCRResult> {
  const base64Image = imageBuffer.toString('base64');

  // 懒加载：首次请求时按需启动本地 OCR 微服务（OpenCV + Unlimited-OCR-2），
  // 闲置后自动退出释放内存
  const ocrUrl = await ensureOcrServiceReady();

  try {
    // 重试机制：本地服务可能正在启动或短暂不可用
    const MAX_RETRIES = 3;
    const RETRY_DELAY_MS = 1000;
    let lastError: Error | null = null;
    let response: Response | undefined;

    for (let attempt = 1; attempt <= MAX_RETRIES; attempt++) {
      try {
        response = await fetch(ocrUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ image: base64Image }),
        });
        break;
      } catch (error) {
        lastError = error instanceof Error ? error : new Error(String(error));
        if (attempt < MAX_RETRIES) {
          console.warn(`[OCR] 第 ${attempt}/${MAX_RETRIES} 次调用 OCR 服务失败: ${lastError.message}，${RETRY_DELAY_MS}ms 后重试...`);
          await new Promise(resolve => setTimeout(resolve, RETRY_DELAY_MS));
        } else {
          const reason = lastError.message.includes('fetch failed')
            ? `OCR 服务不可用（${ocrUrl}），请检查服务是否已启动`
            : lastError.message;
          throw new Error(`OCR 请求失败（已重试 ${MAX_RETRIES} 次）: ${reason}`);
        }
      }
    }

    if (!response || !response.ok) {
      throw new Error(`OCR server returned ${response?.status ?? 'no response'}`);
    }

    const data = await response.json();
    if (data.error) {
      throw new Error(`OCR error: ${data.error}`);
    }

    // 过滤无效词
    const words: OCRWordResult[] = [];
    for (const w of data.words || []) {
      const text = (w.text || '').trim();
      if (!text || text.length < 2) continue;
      if (/^\d+|[=\-\[\](){}<>.,;:!?/\\|@#$%^&*~]+$/.test(text)) continue;
      if (!/[a-zA-Z]/.test(text)) continue;

      const cleaned = text.replace(/^[\[\(.,;:!?'"»«]+|[\]\).,;:!?'"»«]+$/g, '');
      if (cleaned.length < 2 || !/[a-zA-Z]/.test(cleaned)) continue;

      words.push({
        text: cleaned,
        bbox: w.bbox,
        polygon: w.polygon,
        confidence: w.confidence,
        isHighlighted: w.isHighlighted,
        highlightRatio: w.highlightRatio,
      });
    }

    // 重新计算高亮词列表（基于过滤后的结果）
    const highlightedWords = words.filter(w => w.isHighlighted).map(w => w.text);

    return {
      words,
      imageSize: data.width > 0 && data.height > 0 ? { width: data.width, height: data.height } : undefined,
      highlightedWords,
      fullText: data.fullText || '',
      timing: data.timing || {},
      stats: {
        totalWords: words.length,
        highlightedCount: highlightedWords.length,
      },
    };
  } finally {
    // 请求结束后结算；若该进程已处理超过上限，会在无在途请求时被回收以释放内存
    releaseOcrService();
  }
}
