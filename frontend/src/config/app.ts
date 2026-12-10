const DEFAULT_APP_NAME = 'Health Analyzer';

export const APP_CONFIG = {
  appName: (typeof __APP_NAME__ !== 'undefined' && __APP_NAME__) || DEFAULT_APP_NAME,
  defaultLocale: 'nb' as const,
};
