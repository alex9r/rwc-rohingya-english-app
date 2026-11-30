import { Alert, Platform } from 'react-native';

/**
 * Cross-platform message box. react-native-web's `Alert.alert` is a no-op, so on
 * the web every error and confirmation would silently disappear.
 */
export function showAlert(title: string, message?: string) {
  if (Platform.OS === 'web') {
    if (typeof window !== 'undefined') window.alert(message ? `${title}\n\n${message}` : title);
    return;
  }
  Alert.alert(title, message);
}
