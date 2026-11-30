import { Alert, Linking, Platform } from 'react-native';
import { showAlert } from '@/utils/alert';

/** Shown when a permission was permanently denied; the only fix is the Settings app (or browser site settings). */
export function promptOpenSettings(title: string, message: string) {
  if (Platform.OS === 'web') {
    // Browsers have no "open settings" API; tell the user where to look instead.
    showAlert(
      title,
      `${message}\n\nClick the lock icon in the address bar, allow the microphone for this site, then try again.`,
    );
    return;
  }
  Alert.alert(title, message, [
    { text: 'Not now', style: 'cancel' },
    { text: 'Open Settings', onPress: () => void Linking.openSettings() },
  ]);
}
