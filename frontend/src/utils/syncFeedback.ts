import { formatStructuredMessage, hasOwnKey, interpolate, LOCALES, type LocaleCode, type StructuredMessage } from '../i18n';

export interface SyncAllResult {
  synced_sources: string[];
  skipped_sources: string[];
  errors: StructuredMessage[];
  warnings?: StructuredMessage[];
  last_sync_at: string | null;
}

export interface SyncAllFeedback {
  kind: 'ok' | 'err';
  text: string;
}

export function formatSyncAllFeedback(res: SyncAllResult, locale: LocaleCode): SyncAllFeedback {
  const dict = LOCALES[locale].dict;
  const sourcesMap = dict.sources as Record<string, string>;
  const sourceLabel = (src: string) => (hasOwnKey(sourcesMap, src) ? sourcesMap[src] : src);

  const synced = res.synced_sources || [];
  const skipped = res.skipped_sources || [];
  const errors = (res.errors || []).map((item) => formatStructuredMessage(item, locale));
  const warnings = (res.warnings || []).map((item) => formatStructuredMessage(item, locale));

  if (synced.length === 0 && skipped.length === 0 && errors.length === 0 && warnings.length === 0) {
    return { kind: 'ok', text: dict.settings.syncAllNone };
  }

  const parts: string[] = [];
  if (synced.length > 0) {
    parts.push(interpolate(dict.settings.syncAllDone, { sources: synced.map(sourceLabel).join(', ') }));
  }
  if (skipped.length > 0) {
    parts.push(interpolate(dict.settings.syncAllSkipped, { sources: skipped.map(sourceLabel).join(', ') }));
  }
  const notices = [...warnings, ...errors];
  if (notices.length > 0) {
    parts.push(`(${notices.join(' | ')})`);
  }

  return {
    kind: errors.length > 0 ? 'err' : 'ok',
    text: parts.join(' '),
  };
}
