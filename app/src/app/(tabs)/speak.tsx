import { Ionicons } from '@expo/vector-icons';
import { useAudioPlayer } from 'expo-audio';
import { File, Paths } from 'expo-file-system';
import * as ImagePicker from 'expo-image-picker';
import { useRef, useState } from 'react';
import {
  ActivityIndicator,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { StatusBar } from 'expo-status-bar';
import { api } from '@/api/client';
import type { Direction, TranslateResult } from '@/api/types';
import { ConfidenceBadge, LOW_CONFIDENCE } from '@/components/ConfidenceBadge';
import { MicButton } from '@/components/MicButton';
import { useAppState } from '@/state/AppState';
import { usePlayAudio } from '@/hooks/usePlayAudio';
import { useRecorder } from '@/hooks/useRecorder';
import { colors, fonts, radius, shadow, spacing, TAB_BAR_SPACE } from '@/theme';
import type { TranscriptionResult } from '@/api/transcription';
import { LoadState } from '@/components/LoadState';
import { showAlert } from '@/utils/alert';
import { promptOpenSettings } from '@/utils/permissions';

const LABELS: Record<Direction, [string, string]> = {
  'rhg-en': ['Rohingya', 'English'],
  'en-rhg': ['English', 'Rohingya'],
};

export default function SpeakScreen() {
  const insets = useSafeAreaInsets();
  const [direction, setDirection] = useState<Direction>('rhg-en');
  const [result, setResult] = useState<TranslateResult | null>(null);
  const [transcript, setTranscript] = useState<TranscriptionResult | null>(null);
  const [recordingUri, setRecordingUri] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const micLock = useRef(false);
  const requestInFlight = useRef(false);
  const requestGeneration = useRef(0);
  const [recordingError, setRecordingError] = useState<string | null>(null);
  const [requestError, setRequestError] = useState<string | null>(null);
  const [retryJob, setRetryJob] = useState<((generation: number) => Promise<TranslateResult>) | null>(null);
  const { recording, toggleWithDuration } = useRecorder();
  const play = usePlayAudio();
  const replay = useAudioPlayer(null);

  const [savingTranslation, setSavingTranslation] = useState(false);
  const { saveTranslation, savedTranslations } = useAppState();
  const translationSaved = !!result?.translatedText && savedTranslations.some(
    (item) => item.sourceText === result.sourceText &&
      item.translatedText === result.translatedText && item.direction === result.direction,
  );
  const sourceText = transcript?.text ?? result?.sourceText;

  const speakResult = (r: TranslateResult) => {
    // Only read English. Do not synthesize a missing translation.
    const english = r.direction === 'rhg-en' ? r.translatedText : r.sourceText;
    if (!english?.trim()) return;
    play({
      url: null, // Backend does not identify audio language; use English TTS safely.
      fallbackText: english,
      language: 'en-US',
    });
  };

  const run = async (job: (generation: number) => Promise<TranslateResult>) => {
    if (requestInFlight.current) return;
    requestInFlight.current = true;
    const generation = ++requestGeneration.current;
    setBusy(true);
    setRequestError(null);
    setRetryJob(() => job);
    try {
      const r = await job(generation);
      if (generation !== requestGeneration.current) return;
      setResult(r);
      if (r.status === 'translated' && r.translatedText && r.confidence >= LOW_CONFIDENCE) speakResult(r);
    } catch (error) {
      if (generation !== requestGeneration.current) return;
      setResult(null);
      setRequestError(error instanceof Error ? error.message : 'Speech translation failed. Please try again.');
    } finally {
      requestInFlight.current = false;
      if (generation === requestGeneration.current) setBusy(false);
    }
  };

  const onMic = async () => {
    if (requestInFlight.current || micLock.current) return;
    micLock.current = true;
    try {
      const wasRecording = recording;
      const audio = await toggleWithDuration();
      if (!wasRecording) {
        // Do not discard previous work if permission was denied or recording failed.
        return;
      }
      if (!audio) {
        setRecordingError('Could not save recording. Please try again.');
        return;
      }
      setRecordingError(null);
      setRecordingUri(audio.uri);
      setResult(null);
      setRequestError(null);
      setRetryJob(null);
      setTranscript(null);
      if (audio.durationMillis < 500) {
        setRecordingError('The recording was shorter than 0.5 seconds. Please record longer and try again.');
        return;
      }
      let recognized: TranscriptionResult | undefined;
      await run(async (generation) => {
        recognized ??= await api.transcribeSpeech(audio.uri, direction);
        if (generation === requestGeneration.current) setTranscript(recognized);
        return api.translateTranscript(recognized, direction);
      });
    } catch (error) {
      setRecordingError(error instanceof Error ? error.message : 'Recording failed. Please try again.');
    } finally {
      micLock.current = false;
    }
  };

  const onCamera = async () => {
    if (requestInFlight.current || micLock.current || recording) return;
    setRecordingUri(null);
    setRecordingError(null);
    let perm = await ImagePicker.getCameraPermissionsAsync();
    if (!perm.granted) {
      if (!perm.canAskAgain) {
        return promptOpenSettings(
          'Camera needed',
          'Allow camera access to translate text in photos.',
        );
      }
      perm = await ImagePicker.requestCameraPermissionsAsync();
      if (!perm.granted) return;
    }
    const shot = await ImagePicker.launchCameraAsync({ mediaTypes: ['images'] });
    if (shot.canceled || requestInFlight.current || micLock.current) return;
    setTranscript(null);
    setResult(null);
    await run(() => api.translateImage(shot.assets[0].uri, direction));
  };

  const onReplay = () => {
    if (!recordingUri) return;
    try {
      replay.pause();
      replay.replace({ uri: recordingUri });
      replay.play();
    } catch {
      showAlert('Could not replay recording', 'Please try again.');
    }
  };

  const onSave = () => {
    if (!recordingUri) return;
    try {
      new File(recordingUri).copy(new File(Paths.document, `recording-${Date.now()}.m4a`));
      showAlert('Saved', 'Recording saved on this device.');
    } catch {
      showAlert('Could not save', 'Please try again.');
    }
  };

  const onSaveTranslation = async () => {
    if (!result || translationSaved) return;
    if (!result.translatedText) {
      showAlert('Could not save', 'This translation does not have translated text yet.');
      return;
    }

    setSavingTranslation(true);
    try {
      await saveTranslation(result);
      showAlert('Saved', 'Translation added to your Saved list.');
    } catch {
      showAlert('Could not save', 'Please check your device storage and try again.');
    } finally {
      setSavingTranslation(false);
    }
  };

  const swap = () => {
    if (requestInFlight.current || recording || micLock.current) return;
    ++requestGeneration.current;
    setDirection((d) => (d === 'rhg-en' ? 'en-rhg' : 'rhg-en'));
    setResult(null);
    setTranscript(null);
    setRecordingUri(null);
    setRecordingError(null);
    setRequestError(null);
    setRetryJob(null);
  };

  const [from, to] = LABELS[direction];
  const fromEnglish = direction === 'en-rhg';
  const micColor = fromEnglish ? colors.primary : colors.directionOrange;
  const dotColor = micColor;
  const ringColor = fromEnglish ? colors.primarySoft : colors.directionOrangeSoft;
  const ringBorderColor = fromEnglish ? colors.glassBorder : colors.directionOrangeBorder;

  return (
    <View style={styles.screen}>
      <StatusBar style="dark" />
      <ScrollView
        style={styles.flex}
        contentContainerStyle={[
          styles.content,
          {
            paddingTop: insets.top + spacing.md,
            paddingBottom: insets.bottom + TAB_BAR_SPACE + spacing.lg,
          },
        ]}
      >
        <View style={styles.header}>
          <Text style={styles.brand}>Rohingya Voice</Text>
          <Text style={styles.title}>Translate</Text>
        </View>

        <View style={styles.languageRow}>
          <View style={styles.languageSelector}>
            <View style={styles.languageSide}>
              <View style={[styles.languageDot, { backgroundColor: dotColor }]} />
              <Text style={styles.language}>{from}</Text>
            </View>
            <Pressable
              accessibilityRole="button"
              accessibilityLabel={`Swap languages. Now ${from} to ${to}`}
              onPress={swap}
              disabled={busy || recording}
              style={({ pressed }) => [styles.swap, pressed && styles.pressed]}
            >
              <Ionicons name="swap-horizontal" size={22} color={colors.primary} />
            </Pressable>
            <Text style={[styles.language, styles.languageRight]}>{to}</Text>
          </View>
          <Pressable
            accessibilityRole="button"
            accessibilityLabel="Translate text from a photo"
            accessibilityState={{ disabled: busy || recording }}
            onPress={onCamera}
            disabled={busy || recording}
            style={({ pressed }) => [
              styles.cameraButton,
              pressed && styles.pressed,
              (busy || recording) && styles.disabled,
            ]}
          >
            <Ionicons name="camera-outline" size={24} color={colors.primary} />
          </Pressable>
        </View>

        <View style={styles.main}>
          {busy && !sourceText && (
            <View style={styles.loading}>
              <ActivityIndicator size="large" color={colors.primary} />
              <Text style={styles.loadingText}>Transcribing…</Text>
            </View>
          )}
          {sourceText && (
            <View style={styles.result}>
              <Text style={styles.source} selectable>{sourceText}</Text>
              {busy ? <Text style={styles.loadingText}>Translating…</Text> : requestError ? (
                <LoadState error={requestError} onRetry={retryJob ? () => void run(retryJob) : undefined} />
              ) : <Text style={styles.translated} selectable>{result?.translatedText ?? 'Translation is not ready yet.'}</Text>}
              {result?.status === 'translated' && <ConfidenceBadge value={result.confidence} />}
              {result?.status === 'translated' && result.confidence < LOW_CONFIDENCE && (
                <View style={styles.notSure}>
                  <Ionicons name="alert-circle" size={22} color={colors.accent} />
                  <Text style={styles.notSureText}>Not sure. Please say that again.</Text>
                </View>
              )}
              <View style={styles.actions}>
                <ActionButton
                  name="volume-high"
                  label="Read aloud"
                  onPress={() => { if (result) speakResult(result); }}
                  disabled={!result || !(result.direction === 'rhg-en' ? result.translatedText : result.sourceText)}
                />
                <ActionButton
                  name="play"
                  label="Replay recording"
                  onPress={onReplay}
                  disabled={!recordingUri}
                />
                <ActionButton
                  name={translationSaved ? 'bookmark' : 'bookmark-outline'}
                  label={translationSaved ? 'Translation saved' : 'Save translation'}
                  onPress={onSaveTranslation}
                  active={translationSaved}
                  disabled={!result?.translatedText || savingTranslation || translationSaved}
                />
                <ActionButton name="download-outline" label="Save recording" onPress={onSave} disabled={!recordingUri} />
              </View>
            </View>
          )}
          {!busy && recordingError && (
            <View style={styles.errorResult}>
              <View style={styles.errorHeading}>
                <Ionicons name="alert-circle" size={24} color={colors.accent} />
                <Text style={styles.errorTitle}>Translation unavailable</Text>
              </View>
              <Text style={styles.notSureText}>{recordingError}</Text>
            </View>
          )}

          {!busy && !sourceText && requestError && (
            <LoadState error={requestError} onRetry={retryJob ? () => void run(retryJob) : undefined} />
          )}

          <View style={styles.micSection}>
            <View style={styles.micRings}>
              <View
                style={[
                  styles.outerRing,
                  { backgroundColor: ringColor, borderColor: ringBorderColor },
                ]}
              />
              <View
                style={[
                  styles.innerRing,
                  { backgroundColor: ringColor, borderColor: ringBorderColor },
                ]}
              />
              <MicButton
                recording={recording}
                onPress={onMic}
                size={160}
                color={micColor}
                recordingColor={colors.recording}
                disabled={busy}
              />
            </View>
            <Text style={styles.headline}>{recording ? 'Listening…' : `Speak ${from}`}</Text>
            <Text style={styles.hint}>
              {recording ? 'Tap the microphone to stop' : 'Tap the microphone to start'}
            </Text>
          </View>
        </View>
      </ScrollView>
    </View>
  );
}

function ActionButton({
  name,
  label,
  onPress,
  active = false,
  disabled = false,
}: {
  name: React.ComponentProps<typeof Ionicons>['name'];
  label: string;
  onPress: () => void;
  active?: boolean;
  disabled?: boolean;
}) {
  return (
    <Pressable
      accessibilityRole="button"
      accessibilityLabel={label}
      accessibilityState={{ disabled, selected: active }}
      onPress={onPress}
      disabled={disabled}
      style={({ pressed }) => [
        styles.actionButton,
        pressed && styles.pressed,
        disabled && !active && styles.disabled,
      ]}
    >
      <Ionicons name={name} size={22} color={colors.primary} />
    </Pressable>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: colors.background },
  flex: { flex: 1 },
  content: {
    flexGrow: 1,
    paddingHorizontal: spacing.lg,
    gap: spacing.lg,
  },
  header: { gap: spacing.xs },
  brand: { fontSize: fonts.size.sm, color: colors.textMuted, fontWeight: fonts.weight.bold },
  title: { fontSize: fonts.size.xl, fontWeight: fonts.weight.regular, color: colors.text },
  languageRow: { flexDirection: 'row', alignItems: 'center', gap: spacing.sm },
  languageSelector: {
    flex: 1,
    height: 56,
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: spacing.md,
    borderRadius: radius.pill,
    backgroundColor: colors.surface,
    ...shadow.card,
  },
  languageSide: { flex: 1, flexDirection: 'row', alignItems: 'center', gap: spacing.sm },
  languageDot: { width: 9, height: 9, borderRadius: 5, backgroundColor: colors.accent },
  language: { fontSize: fonts.size.sm, fontWeight: fonts.weight.bold, color: colors.text },
  languageRight: { flex: 1, textAlign: 'right' },
  swap: {
    width: 42,
    height: 42,
    borderRadius: 14,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: colors.background,
  },
  cameraButton: {
    width: 56,
    height: 56,
    borderRadius: radius.md,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: colors.surface,
    ...shadow.card,
  },
  main: { flex: 1, flexGrow: 1, minHeight: 340, justifyContent: 'center', gap: spacing.xl },
  loading: { alignItems: 'center', gap: spacing.sm },
  loadingText: { color: colors.textMuted, fontSize: fonts.size.md },
  micSection: { alignItems: 'center', gap: spacing.md },
  micRings: {
    width: 248,
    height: 248,
    alignItems: 'center',
    justifyContent: 'center',
  },
  outerRing: {
    ...StyleSheet.absoluteFill,
    borderRadius: 124,
    backgroundColor: colors.accentSoft,
    borderWidth: 1,
    borderColor: colors.accentBorder,
  },
  innerRing: {
    position: 'absolute',
    width: 204,
    height: 204,
    borderRadius: 102,
    backgroundColor: colors.accentSoft,
    borderWidth: 1,
    borderColor: colors.accentBorder,
  },
  headline: {
    fontSize: fonts.size.lg + 2,
    fontWeight: fonts.weight.regular,
    color: colors.text,
    textAlign: 'center',
  },
  hint: { fontSize: fonts.size.sm, color: colors.textMuted, textAlign: 'center' },
  result: {
    gap: spacing.md,
    padding: spacing.lg,
    borderRadius: radius.lg,
    backgroundColor: colors.surface,
    ...shadow.card,
  },
  errorResult: {
    gap: spacing.md,
    padding: spacing.lg,
    borderRadius: radius.lg,
    backgroundColor: colors.surface,
    ...shadow.card,
  },
  errorHeading: { flexDirection: 'row', alignItems: 'center', gap: spacing.sm },
  errorTitle: { fontSize: fonts.size.md, fontWeight: fonts.weight.bold, color: colors.text },
  source: {
    fontSize: fonts.size.md,
    color: colors.textMuted,
    fontWeight: fonts.weight.bold,
  },
  translated: { fontSize: fonts.size.lg, fontWeight: fonts.weight.bold, color: colors.text },
  notSure: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: spacing.sm,
    padding: spacing.md,
    borderRadius: radius.md,
    backgroundColor: colors.accentSoft,
  },
  notSureText: {
    flex: 1,
    fontSize: fonts.size.md,
    color: colors.text,
  },
  actions: { flexDirection: 'row', gap: spacing.sm },
  actionButton: {
    width: 48,
    height: 48,
    borderRadius: 24,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: colors.primarySoft,
  },
  pressed: { opacity: 0.8, transform: [{ scale: 0.97 }] },
  disabled: { opacity: 0.45 },
});
