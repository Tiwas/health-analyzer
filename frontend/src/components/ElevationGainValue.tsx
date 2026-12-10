import { useI18n } from '../i18n';

interface ElevationGainValueProps {
  correctedGainM: number | null | undefined;
  rawGainM: number | null | undefined;
  rawTagFontSize?: number;
  rawTagMarginLeft?: number;
  rawTagFontWeight?: number;
}

export function ElevationGainValue({
  correctedGainM,
  rawGainM,
  rawTagFontSize = 10.5,
  rawTagMarginLeft = 4,
  rawTagFontWeight,
}: ElevationGainValueProps) {
  const { t } = useI18n();
  if (correctedGainM != null) {
    return (
      <>
        +{Math.round(correctedGainM)} {t.common.meterUnit}
      </>
    );
  }
  if (rawGainM != null) {
    return (
      <>
        +{Math.round(rawGainM)} {t.common.meterUnit}
        <span
          style={{
            fontSize: rawTagFontSize,
            color: 'var(--muted)',
            marginLeft: rawTagMarginLeft,
            ...(rawTagFontWeight != null ? { fontWeight: rawTagFontWeight } : {}),
          }}
        >
          ({t.route3d.rawPrefix})
        </span>
      </>
    );
  }
  return <>–</>;
}
