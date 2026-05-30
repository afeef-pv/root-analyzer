import express from 'express';
import cors from 'cors';
import helmet from 'helmet';
import morgan from 'morgan';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { z } from 'zod';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const PORT = Number(process.env.PORT || 3105);
const ANALYZER_URL = process.env.ANALYZER_URL || 'http://localhost:8005';
const REQUEST_TIMEOUT_MS = Number(process.env.REQUEST_TIMEOUT_MS || 15000);

const app = express();

app.use(helmet({ contentSecurityPolicy: false }));
app.use(cors());
app.use(express.json({ limit: '128kb' }));
app.use(morgan('tiny'));
app.use(express.static(path.join(__dirname, '..', 'public')));

const rootRequestSchema = z.object({
  word: z.string().trim().min(1, 'word is required').max(120, 'word is too long'),
  context: z.string().trim().max(2000).optional(),
  options: z
    .object({
      returnCandidates: z.boolean().optional(),
      strict: z.boolean().optional()
    })
    .optional()
});

const batchRequestSchema = z.object({
  words: z.array(z.string().trim().min(1).max(120)).min(1).max(50),
  context: z.string().trim().max(2000).optional(),
  options: z
    .object({
      returnCandidates: z.boolean().optional(),
      strict: z.boolean().optional()
    })
    .optional()
});

function timeoutSignal(ms) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), ms);
  return { signal: controller.signal, clear: () => clearTimeout(timer) };
}

async function postToAnalyzer(pathname, payload) {
  const { signal, clear } = timeoutSignal(REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(`${ANALYZER_URL}${pathname}`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
      signal
    });

    const text = await response.text();
    let body;
    try {
      body = text ? JSON.parse(text) : null;
    } catch {
      body = { raw: text };
    }

    if (!response.ok) {
      const message = body?.detail || body?.message || 'Analyzer service error';
      const error = new Error(message);
      error.status = response.status;
      error.payload = body;
      throw error;
    }

    return body;
  } finally {
    clear();
  }
}

app.get('/health', async (_req, res) => {
  const { signal, clear } = timeoutSignal(3105);
  try {
    const analyzerHealth = await fetch(`${ANALYZER_URL}/health`, { signal }).then(r => r.json());
    res.json({ ok: true, api: 'up', analyzer: analyzerHealth });
  } catch (error) {
    res.status(503).json({ ok: false, api: 'up', analyzer: 'down', error: error.message });
  } finally {
    clear();
  }
});

app.post('/api/root', async (req, res, next) => {
  try {
    const payload = rootRequestSchema.parse(req.body);
    const result = await postToAnalyzer('/analyze/root', payload);
    res.json(result);
  } catch (error) {
    next(error);
  }
});

app.post('/api/roots', async (req, res, next) => {
  try {
    const payload = batchRequestSchema.parse(req.body);
    const result = await postToAnalyzer('/analyze/roots', payload);
    res.json(result);
  } catch (error) {
    next(error);
  }
});

app.use((err, _req, res, _next) => {
  if (err instanceof z.ZodError) {
    return res.status(400).json({
      error: 'Invalid request',
      details: err.issues.map(issue => ({ path: issue.path, message: issue.message }))
    });
  }

  if (err.name === 'AbortError') {
    return res.status(504).json({ error: 'Analyzer request timed out' });
  }

  const status = err.status || 500;
  res.status(status).json({
    error: err.message || 'Internal server error',
    details: err.payload || undefined
  });
});

app.listen(PORT, () => {
  console.log(`Arabic root API listening on http://localhost:${PORT}`);
  console.log(`Analyzer URL: ${ANALYZER_URL}`);
});
