import { createContext, useContext, useEffect, useState, type ReactNode } from 'react';
import { APP_CONFIG } from '../config/app';
import { en, type TranslationDict } from './locales/en';
import { nb } from './locales/nb';

export const LOCALES = {
  en: { label: 'English', intlLocale: 'en-US', dict: en },
  nb: { label: 'Norsk (Bokmål)', intlLocale: 'nb-NO', dict: nb },
} as const;

export type LocaleCode = keyof typeof LOCALES;

const STORAGE_KEY = 'garmin_analyzer_locale';

function resolveInitialLocale(): LocaleCode {
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved && hasOwnKey(LOCALES, saved)) return saved as LocaleCode;
    const browser = navigator.language.toLowerCase();
    if (browser.startsWith('nb') || browser.startsWith('nn') || browser.startsWith('no')) {
      return 'nb';
    }
    return 'en';
  } catch {
    return APP_CONFIG.defaultLocale;
  }
}

export type StructuredMessage =
  | string
  | { code: string; message?: string; params?: Record<string, string | number> };

export function interpolate(template: string, vars?: Record<string, string | number>): string {
  if (!vars) return template;
  return template.replace(/\{\{(\w+)\}\}/g, (_, k) => String(hasOwnKey(vars, k) ? (vars[k] ?? '') : ''));
}

export function hasOwnKey(obj: object, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

export function formatStructuredMessage(item: StructuredMessage, locale: LocaleCode): string {
  if (typeof item === 'string') return item;
  const dict = LOCALES[locale].dict;
  const msgMap = dict.messages as Record<string, string>;
  const errMap = dict.errors as Record<string, string>;
  const tpl = hasOwnKey(msgMap, item.code)
    ? msgMap[item.code]
    : hasOwnKey(errMap, item.code)
      ? errMap[item.code]
      : undefined;
  if (tpl) return interpolate(tpl, item.params);
  return item.message || item.code;
}

interface I18nContextValue {
  locale: LocaleCode;
  setLocale: (loc: LocaleCode) => void;
  t: TranslationDict;
  fmt: (template: string, vars?: Record<string, string | number>) => string;
}

const I18nContext = createContext<I18nContextValue>({
  locale: 'nb',
  setLocale: () => {},
  t: nb,
  fmt: interpolate,
});

export function I18nProvider({ children }: { children: ReactNode }) {
  const [locale, setLocaleState] = useState<LocaleCode>(resolveInitialLocale);

  const setLocale = (loc: LocaleCode) => {
    setLocaleState(loc);
    try {
      localStorage.setItem(STORAGE_KEY, loc);
    } catch {
      // ignore storage errors
    }
  };

  useEffect(() => {
    document.documentElement.lang = locale;
    document.title = `${APP_CONFIG.appName}`;
  }, [locale]);

  const dict = LOCALES[locale].dict;

  return (
    <I18nContext.Provider value={{ locale, setLocale, t: dict, fmt: interpolate }}>
      {children}
    </I18nContext.Provider>
  );
}

export function useI18n() {
  return useContext(I18nContext);
}
