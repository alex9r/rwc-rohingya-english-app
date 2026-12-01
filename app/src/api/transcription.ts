import { File, UploadType } from 'expo-file-system';
import { Platform } from 'react-native';
import type { Direction, TranslateResult } from './types';
import { translateText } from './translation';

/** Frontend adapter for backend-server POST /api/transcribe.
 * Configure EXPO_PUBLIC_API_BASE_URL to the reachable backend origin.
 */
export type TranscriptionResult = {
  text: string;
  confidence: number | null;
  isConfident: boolean;
  language: string | null;
  stub: boolean;
};

export class TranscriptionError extends Error {
  constructor(message: string, public readonly status?: number) {
    super(message);
    this.name = 'TranscriptionError';
  }
}

export async function transcribeRecording(audioUri: string, language?: 'en' | 'rhg'): Promise<TranscriptionResult> {
  const base = process.env.EXPO_PUBLIC_API_BASE_URL?.trim().replace(/\/+$/, '');
  if (!base) throw new TranscriptionError('Transcription server is not configured.');
  if (!audioUri) throw new TranscriptionError('Record audio before transcribing.');

  const targetUrl = `${base}/api/transcribe`;
  let status: number;
  let bodyText: string;

  try {
    console.log(`[transcribe] Uploading audio to ${targetUrl}, uri=${audioUri}, language=${language}`);
    if (Platform.OS === 'web') {
      const form = new FormData();
      const blob = await fetch(audioUri).then((r) => r.blob());
      form.append('audio', blob, 'recording.m4a');
      if (language) form.append('language', language);
      const res = await fetch(targetUrl, { method: 'POST', body: form });
      status = res.status;
      bodyText = await res.text();
    } else {
      const file = new File(audioUri);
      const res = await file.upload(targetUrl, {
        httpMethod: 'POST',
        uploadType: UploadType.MULTIPART,
        fieldName: 'audio',
        mimeType: 'audio/mp4',
        parameters: language ? { language } : undefined,
      });
      status = res.status;
      bodyText = res.body;
    }
    console.log(`[transcribe] Response status: ${status}, body: ${bodyText.slice(0, 100)}`);
  } catch (err: unknown) {
    const detail = err instanceof Error ? err.message : String(err);
    console.error(`[transcribe] Upload failed:`, detail);
    throw new TranscriptionError(`Cannot reach the transcription server (${detail}). Check your connection.`);
  }

  let payload: unknown = null;
  try {
    payload = JSON.parse(bodyText);
  } catch {
    payload = null;
  }

  if (status < 200 || status >= 300) {
    const outcome = payload && typeof payload === 'object' && 'status' in payload
      ? payload.status : null;
    const reason = outcome === 'no_speech'
      ? 'No voice was detected. Please speak again in a quieter place.'
      : outcome === 'too_short'
        ? 'The recording was too short. Please record a little longer.'
        : status === 503
          ? 'Speech recognition is temporarily unavailable.'
          : status === 422
            ? 'Could not understand this recording. Please try again.'
            : status === 400
              ? 'This recording or language is not supported.'
              : 'Transcription failed. Please try again.';
    throw new TranscriptionError(reason, status);
  }
  if (!payload || typeof payload !== 'object') throw new TranscriptionError('Invalid transcription response.');
  const data = payload as Record<string, unknown>;
  if (data.status !== 'ok' || typeof data.text !== 'string') {
    throw new TranscriptionError('No usable transcription was returned.');
  }
  if (data.stub === true) {
    throw new TranscriptionError('Speech recognition is not available yet (backend stub).');
  }
  if (!data.text.trim()) throw new TranscriptionError('No speech detected. Please record again.');
  const confidence = typeof data.confidence === 'number' && Number.isFinite(data.confidence)
    ? Math.min(1, Math.max(0, data.confidence)) : null;
  return {
    text: data.text.trim(),
    confidence,
    isConfident: data.is_confident === true,
    language: typeof data.language === 'string' ? data.language : null,
    stub: false,
  };
}

/**
 * Single-hop speech translation: uploads audio directly to POST /api/translate-speech,
 * avoiding the latency of two round-trips (transcribe -> client -> translate).
 * Automatically falls back to sequential transcribe + translate if the single-hop endpoint
 * is unavailable or returns 404.
 */
export async function translateSpeechRecording(
  audioUri: string,
  direction: Direction,
): Promise<TranslateResult> {
  const base = process.env.EXPO_PUBLIC_API_BASE_URL?.trim().replace(/\/+$/, '');
  if (!base) throw new TranscriptionError('Transcription server is not configured.');
  if (!audioUri) throw new TranscriptionError('Record audio before translating.');

  const targetUrl = `${base}/api/translate-speech`;
  let status: number;
  let bodyText: string;

  try {
    console.log(`[translate-speech] Uploading audio to ${targetUrl}, uri=${audioUri}, direction=${direction}`);
    if (Platform.OS === 'web') {
      const form = new FormData();
      const blob = await fetch(audioUri).then((r) => r.blob());
      form.append('audio', blob, 'recording.m4a');
      form.append('direction', direction);
      const res = await fetch(targetUrl, { method: 'POST', body: form });
      status = res.status;
      bodyText = await res.text();
    } else {
      const file = new File(audioUri);
      const res = await file.upload(targetUrl, {
        httpMethod: 'POST',
        uploadType: UploadType.MULTIPART,
        fieldName: 'audio',
        mimeType: 'audio/mp4',
        parameters: { direction },
      });
      status = res.status;
      bodyText = res.body;
    }
    console.log(`[translate-speech] Response status: ${status}, body: ${bodyText.slice(0, 100)}`);
  } catch (err: unknown) {
    const detail = err instanceof Error ? err.message : String(err);
    console.warn(`[translate-speech] Combined endpoint failed (${detail}), falling back to two-step pipeline`);
    const language = direction === 'rhg-en' ? 'rhg' : 'en';
    const transcription = await transcribeRecording(audioUri, language);
    const translation = await translateText(transcription.text, direction);
    return {
      ...translation,
      confidence: Math.min(translation.confidence, transcription.confidence ?? 0),
    };
  }

  // Gracefully fall back if the endpoint is not yet present on backend
  if (status === 404) {
    console.warn('[translate-speech] 404 Not Found, falling back to two-step pipeline');
    const language = direction === 'rhg-en' ? 'rhg' : 'en';
    const transcription = await transcribeRecording(audioUri, language);
    const translation = await translateText(transcription.text, direction);
    return {
      ...translation,
      confidence: Math.min(translation.confidence, transcription.confidence ?? 0),
    };
  }

  let payload: unknown = null;
  try {
    payload = JSON.parse(bodyText);
  } catch {
    payload = null;
  }

  if (status < 200 || status >= 300) {
    const reason =
      status === 503
        ? 'Speech recognition is temporarily unavailable.'
        : status === 422
          ? 'Could not understand this recording. Please try again.'
          : status === 400
            ? 'This recording or language is not supported.'
            : 'Speech translation failed. Please try again.';
    throw new TranscriptionError(reason, status);
  }

  if (!payload || typeof payload !== 'object') {
    throw new TranscriptionError('Invalid speech translation response.');
  }

  const data = payload as Record<string, unknown>;
  const sourceText = typeof data.sourceText === 'string' ? data.sourceText.trim() : '';
  if (!sourceText) {
    throw new TranscriptionError('No speech detected. Please record again.');
  }

  if (data.stub === true) {
    throw new TranscriptionError('Speech recognition is not available yet (backend stub).');
  }

  const translatedText =
    typeof data.translatedText === 'string' && data.translatedText.trim()
      ? data.translatedText.trim()
      : null;

  const rawConfidence = data.confidence;
  const confidence =
    typeof rawConfidence === 'number' && Number.isFinite(rawConfidence)
      ? Math.max(0, Math.min(1, rawConfidence))
      : 0;

  return {
    sourceText,
    translatedText,
    direction,
    confidence,
    status: translatedText ? 'translated' : 'pending_translation',
    audioUrl: typeof data.audioUrl === 'string' ? data.audioUrl : null,
  };
}
