import { Ionicons } from '@expo/vector-icons';
import { useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { FlatList, Pressable, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { api } from '@/api/client';
import type { Category, QuickPhrase, Scenario } from '@/api/types';
import { categoryIcon } from '@/components/categoryIcon';
import { GradientScreen } from '@/components/GradientScreen';
import { ProgressBar } from '@/components/ProgressBar';
import { LoadState } from '@/components/LoadState';
import { Sheet } from '@/components/Sheet';
import { useAppState } from '@/state/AppState';
import { colors, fonts, radius, shadow, spacing, TAB_BAR_SPACE } from '@/theme';

/** Landing: pick a situation (category) before choosing a specific scenario. */
export default function ScenarioLanding() {
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { progress } = useAppState();
  const [categories, setCategories] = useState<Category[]>([]);
  const [phrases, setPhrases] = useState<QuickPhrase[]>([]);
  const [scenarios, setScenarios] = useState<Scenario[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [retryKey, setRetryKey] = useState(0);
  // Retry is a user event, so resetting request state here is safe under
  // react-hooks/set-state-in-effect and makes the loading indicator visible.
  const retryLoad = () => {
    setLoading(true);
    setLoadError(null);
    setRetryKey((n) => n + 1);
  };

  useEffect(() => {
    let live = true;
    Promise.all([api.getCategories(), api.getScenarios(), api.getQuickPhrases()])
      .then(([cats, items, quickPhrases]) => {
        if (live) { setCategories(cats); setScenarios(items); setPhrases(quickPhrases); setLoadError(null); }
      })
      .catch(() => { if (live) setLoadError('Could not load scenarios.'); })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [retryKey]);

  const withScenarios = categories.filter((c) => scenarios.some((s) => s.categoryId === c.id) || phrases.some((p) => p.categoryId === c.id));

  return (
    <GradientScreen>
      <View style={[styles.header, { paddingTop: insets.top + spacing.lg }]}>
        <Text style={styles.title}>Practice a situation</Text>
        <Text style={styles.sub}>Pick a topic, then talk it through.</Text>
      </View>
      <Sheet>
        {loading || loadError ? (
          <LoadState loading={loading} error={loadError} onRetry={retryLoad} message="Loading scenarios…" />
        ) : (
        <FlatList
          data={withScenarios}
          numColumns={2}
          keyExtractor={(c) => c.id}
          contentContainerStyle={[
            styles.grid,
            { paddingBottom: insets.bottom + TAB_BAR_SPACE + spacing.xl },
          ]}
          renderItem={({ item }) => {
            const total = scenarios.filter((s) => s.categoryId === item.id).length;
            const phraseCount = phrases.filter((phrase) => phrase.categoryId === item.id).length;
            const done =
              progress?.categories.find((c) => c.categoryId === item.id)?.scenariosDone ?? 0;
            return (
              <Pressable
                accessibilityRole="button"
                accessibilityLabel={`${item.name}, ${total} scenarios, ${phraseCount} quick phrases`}
                onPress={() => router.push(`/scenario/category/${item.id}`)}
                style={({ pressed }) => [styles.card, pressed && { opacity: 0.92 }]}
              >
                <View style={styles.icon}>
                  <Ionicons name={categoryIcon(item.id)} size={32} color={colors.primary} />
                </View>
                <Text style={styles.name}>{item.name}</Text>
                <Text style={styles.meta}>
                  {total ? `${total} ${total === 1 ? 'scenario' : 'scenarios'}` : `${phraseCount} quick phrases`}
                </Text>
                {total > 0 && <ProgressBar value={done / total} />}
              </Pressable>
            );
          }}
        />
        )}
      </Sheet>
    </GradientScreen>
  );
}

const styles = StyleSheet.create({
  header: { paddingHorizontal: spacing.xl, paddingBottom: spacing.xl, gap: spacing.sm },
  title: { fontSize: fonts.size.xl, fontWeight: fonts.weight.bold, color: '#FFFFFF' },
  sub: { fontSize: fonts.size.lg, fontWeight: fonts.weight.bold, color: '#FFFFFF', opacity: 0.9 },
  grid: { padding: spacing.md, paddingTop: spacing.xl },
  card: {
    flex: 1,
    margin: spacing.sm,
    padding: spacing.lg,
    gap: spacing.sm,
    alignItems: 'center',
    backgroundColor: colors.surface,
    borderRadius: radius.md,
    ...shadow.card,
  },
  icon: {
    width: 64,
    height: 64,
    borderRadius: 32,
    backgroundColor: colors.primarySoft,
    alignItems: 'center',
    justifyContent: 'center',
  },
  name: {
    fontSize: fonts.size.md,
    fontWeight: fonts.weight.bold,
    color: colors.text,
    textAlign: 'center',
  },
  meta: { fontSize: fonts.size.sm, color: colors.textMuted },
});
